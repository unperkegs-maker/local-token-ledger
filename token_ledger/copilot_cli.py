"""Read Copilot CLI event journals and its per-request SQLite usage store."""

import json
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from uuid import UUID

from .core import Row, Stats, count, objects, read_snapshot


def default_roots():
    configured = os.environ.get("COPILOT_HOME")
    return [Path(configured).expanduser() if configured else Path.home() / ".copilot"]


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _path(value):
    value = _text(value)
    if value and (value.startswith("/") or PureWindowsPath(value).is_absolute()):
        return value
    return None


def _metadata(path, stats):
    """Read flat scalar workspace.yaml metadata without interpreting arbitrary YAML."""
    metadata = {}
    if not path.is_file():
        return metadata
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                key, sep, value = line.partition(":")
                if not sep or key not in ("cwd", "client_name"):
                    continue
                value = value.strip()
                if value.startswith('"'):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        continue
                elif value.startswith("'") and value.endswith("'"):
                    value = value[1:-1].replace("''", "'")
                else:
                    value = value.split(" #", 1)[0].rstrip()
                metadata[key] = _text(value)
    except (OSError, UnicodeError):
        stats.skipped += 1
    return metadata


@dataclass
class _Session:
    session: str
    source: str
    workspace: str | None
    # workspace.yaml belongs to the whole session. A usage receipt can only
    # be attributed to the directory recorded for the active start/resume leg.
    leg_workspace: str | None = None
    model: str | None = None
    observed_workspaces: set[str | None] = field(default_factory=set)


def _usage(usage):
    cache_reported = usage.get("cacheDetailsReported") is not False
    return {
        "input_tokens": count(usage.get("inputTokens")),
        "output_tokens": count(usage.get("outputTokens")),
        "cache_read_tokens": count(usage.get("cacheReadTokens")) if cache_reported else None,
        "cache_write_tokens": count(usage.get("cacheWriteTokens")) if cache_reported else None,
    }


def _call_ids(data):
    ids = []
    for field, namespace in (("serviceRequestId", "service_request"),
                             ("providerCallId", "provider_call"), ("apiCallId", "api_call")):
        if value := _text(data.get(field)):
            ids.append((namespace, value))
    return ids


def _receipt(usage, event, state, origin, line):
    accounting = usage.get("accounting")
    accounting = accounting if isinstance(accounting, dict) else {}
    source_session = _text(accounting.get("sourceSessionId"))
    sequence = count(accounting.get("sequence"))
    ids = _call_ids(usage)
    if source_session and sequence is not None:
        ids.append(("accounting_sequence", json.dumps([source_session, sequence])))
    if value := _text(accounting.get("usageId")):
        ids.append(("usage_id", value))
    # apiCallId can be shared by several calls in a VS Code turn. A journal's
    # physical record remains distinct until equivalent evidence can be proven.
    event_id = _text(event.get("id"))
    identity = ["event", event_id] if event_id else ["line", origin, line]
    workspace = state.leg_workspace if source_session in (None, state.session) else None
    return Row(
        state.source, source_session or state.session, "usage:" + json.dumps(identity),
        timestamp=_text(event.get("timestamp")), workspace=workspace,
        model=_text(usage.get("model")), response_model=_text(usage.get("responseModel")),
        input_basis="includes_cache", **_usage(usage),
        call_ids=tuple(ids), origin=origin, position=line,
        journal_session=state.session if source_session and source_session != state.session else "",
    )


def _watermarks(data):
    values = data.get("usageAccountingWatermarks")
    if not isinstance(values, dict):
        return ()
    return tuple(sorted((sid, seq) for sid, seq in values.items()
                        if _text(sid) and count(seq) is not None))


def _model_metrics(data, category, stats):
    snapshot = data if category == "session.shutdown" else data.get("accountingSnapshot")
    if not isinstance(snapshot, dict):
        snapshot = {}
    if "modelMetrics" in snapshot:
        models = snapshot["modelMetrics"]
        return models if isinstance(models, dict) else {}
    # Current checkpoints may carry providerModelMetrics directly or within
    # their accounting snapshot. Each element has its own provider/model scope.
    entries = snapshot.get("providerModelMetrics", data.get("providerModelMetrics"))
    if not isinstance(entries, list):
        return {}
    by_model = defaultdict(list)
    for entry in entries:
        if isinstance(entry, dict):
            by_model[_text(entry.get("modelId"))].append(entry.get("metrics"))
    models = {}
    for model, candidates in by_model.items():
        if len(candidates) == 1 and (model or len(entries) == 1):
            models[model] = candidates[0]
        else:
            # Old or copied reports do not always identify provider partitions.
            # A blank model among multiple scopes is not a session-wide total.
            stats.skipped += len(candidates)
    return models


def _events(path, state, stats):
    # Shutdown events after resume are cumulative. Replacing each model's
    # snapshot avoids adding an older copy or assigning a delta to a call.
    snapshots = {}
    reset_models = set()
    compacted = False
    origin = str(path.resolve())
    for line, event in objects(path, stats):
        data = event.get("data")
        if not isinstance(data, dict) or event.get("checkpoint") is True:
            continue
        category = event.get("type")
        timestamp = _text(event.get("timestamp"))
        if category in ("session.start", "session.resume"):
            if category == "session.start":
                state.session = _text(data.get("sessionId")) or state.session
            context = data.get("context")
            state.leg_workspace = _path(context.get("cwd")) if isinstance(context, dict) else None
            state.workspace = state.leg_workspace
            state.observed_workspaces.add(state.workspace)
            if "selectedModel" in data:
                state.model = _text(data.get("selectedModel"))
        elif category == "session.model_change":
            state.model = _text(data.get("newModel"))
        elif category in ("session.usage_record", "session.usage-record"):
            usage = data.get("usage")
            if isinstance(usage, dict):
                yield _receipt(usage, event, state, origin, line)
            else:
                stats.skipped += 1
        elif category == "assistant.message":
            message_id = _text(data.get("messageId"))
            event_id = _text(event.get("id"))
            identity = ["line", origin, line]
            if message_id:
                identity = ["message", message_id]
            elif event_id:
                identity = ["event", event_id]
            # For chunks the SDK explicitly marks as belonging to one response,
            # outputTokens is repeated rather than split across message chunks.
            chunk_count = count(data.get("chunkCount"))
            api_id = _text(data.get("apiCallId"))
            service_id = _text(data.get("serviceRequestId"))
            if chunk_count and chunk_count > 1 and (service_id or api_id):
                identity = ["chunked_service", service_id] if service_id else ["chunked_api", api_id]
            model = _text(data.get("model")) or state.model
            yield Row(state.source, state.session, "message:" + json.dumps(identity),
                      timestamp=timestamp, workspace=state.workspace,
                      model=None if model == "auto" else model,
                      reported_message_model=bool(_text(data.get("model"))),
                      call_ids=tuple(_call_ids(data)), origin=origin, position=line,
                      output_tokens=count(data.get("outputTokens")))
        elif category == "session.compaction_complete" and data.get("success") is True:
            # Some CLI versions reset counters here, others keep counting.
            # A later rollup alone cannot establish lifetime usage.
            compacted = True
            stats.skipped += len(snapshots)
            snapshots.clear()
        elif category in ("session.shutdown", "session.usage_checkpoint"):
            metrics_map = _model_metrics(data, category, stats)
            if not metrics_map:
                continue
            if compacted:
                stats.skipped += 1
                continue
            for model, metrics in metrics_map.items():
                if (model is not None and not _text(model)) or not isinstance(metrics, dict):
                    continue
                usage = metrics.get("usage")
                if not isinstance(usage, dict) or model in reset_models:
                    continue
                values = _usage(usage)
                prev = snapshots.get(model)
                if prev and any(
                    value is not None and getattr(prev, name) is not None and value < getattr(prev, name)
                    for name, value in values.items()
                ):
                    reset_models.add(model)
                    del snapshots[model]
                    stats.skipped += 1
                    continue
                workspace = None if len(state.observed_workspaces) > 1 else state.workspace
                key = f"shutdown:{model or ''}"
                snapshots[model] = Row(
                    state.source, state.session, key, kind="session_total",
                    timestamp=timestamp, workspace=workspace, model=model,
                    input_basis="includes_cache", **values, origin=origin, position=line,
                    watermarks=_watermarks(data),
                )
    yield from snapshots.values()


def _table_columns(db, table):
    # Only the two fixed table names below are passed by this adapter.
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone():
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _store_rows(db, origin, stats):
    columns = _table_columns(db, "assistant_usage_events")
    if "session_id" not in columns:
        stats.skipped += 1
        return
    fields = ("model", "created_at", "input_tokens", "output_tokens",
              "cache_read_tokens", "cache_write_tokens", "api_call_id",
              "service_request_id", "provider_call_id", "usage_id")
    selected = [f"e.{field}" if field in columns else f"NULL AS {field}" for field in fields]
    select_cwd = {"id", "cwd"} <= _table_columns(db, "sessions")
    selected.append("s.cwd" if select_cwd else "NULL AS cwd")
    # This is an identity inside one physical DB only. A nullable or absent
    # application ID does not invalidate a measured row in a rowid table.
    primary_key = "e.rowid"
    try:
        db.execute("SELECT e.rowid FROM assistant_usage_events e LIMIT 0")
    except sqlite3.OperationalError:
        if "id" not in columns:
            stats.skipped += 1
            return
        primary_key = "e.id"  # WITHOUT ROWID tables with a declared ID.
    sql = f"SELECT {primary_key} AS identity, e.session_id, " + ", ".join(selected) + " FROM assistant_usage_events e"
    if select_cwd:
        sql += " LEFT JOIN sessions s ON s.id = e.session_id"
    for record in db.execute(sql):
        identity, session = record["identity"], record["session_id"]
        if not _text(session) or not isinstance(identity, (int, str)):
            stats.skipped += 1
            continue
        # SQLite CURRENT_TIMESTAMP is UTC and omits its offset.
        stamp = _text(record["created_at"])
        if stamp and len(stamp) >= 19 and stamp[10] == " ":
            rest = stamp[19:]
            if not rest or (rest.startswith(".") and rest[1:].isdigit()):
                stamp = stamp.replace(" ", "T", 1) + "Z"
        ids = tuple((namespace, record[column]) for column, namespace in (
            ("service_request_id", "service_request"), ("provider_call_id", "provider_call"),
            ("api_call_id", "api_call"), ("usage_id", "usage_id"),
        ) if _text(record[column]))
        yield Row(
            "copilot-cli", session, "store:" + json.dumps([origin, identity]), timestamp=stamp,
            workspace=_path(record["cwd"]), model=_text(record["model"]), input_basis="includes_cache",
            input_tokens=count(record["input_tokens"]), output_tokens=count(record["output_tokens"]),
            cache_read_tokens=count(record["cache_read_tokens"]),
            cache_write_tokens=count(record["cache_write_tokens"]), origin=origin, call_ids=ids,
        )


def _store(path, stats):
    by_session = defaultdict(list)
    origin = str(path.resolve())
    for row in read_snapshot(path, stats, lambda db: _store_rows(db, origin, stats)):
        by_session[row.session].append(row)
    return by_session


def parse(root: Path, stats: Stats):
    state_dir = root / "session-state" if (root / "session-state").is_dir() else root
    if root.is_file():
        files = [root] if root.suffix == ".jsonl" else []
        store = _store(root, stats) if root.suffix == ".db" else {}
    else:
        if (state_dir / "events.jsonl").is_file():
            files = [state_dir / "events.jsonl"]
        else:
            files = sorted(p for p in state_dir.glob("*/events.jsonl") if p.is_file())
        db_dir = state_dir.parent if state_dir.name == "session-state" else root
        store = _store(db_dir / "session-store.db", stats)

    workspace_evidence = defaultdict(set)
    vscode_sessions = set()
    for path in files:
        meta = _metadata(path.with_name("workspace.yaml"), stats)
        source = "vscode-copilot" if meta.get("client_name") == "vscode-agent-host" else "copilot-cli"
        session = path.parent.name
        if session not in store:
            try:
                UUID(session)
            except ValueError:
                # An arbitrarily named copy supplies no identity in another
                # directory. session.start overrides this fallback when present.
                session = str(path.resolve())
        state = _Session(session, source, _path(meta.get("cwd")))
        yield from _events(path, state, stats)
        workspace_evidence[state.session].update(state.observed_workspaces or {state.workspace})
        if state.source == "vscode-copilot":
            vscode_sessions.add(state.session)
    for session, rows in store.items():
        workspaces = workspace_evidence.get(session, set())
        for row in rows:
            if not workspaces or workspaces == {None}:
                workspace = row.workspace
            elif len(workspaces) == 1:
                workspace = next(iter(workspaces))
            else:
                workspace = None
            source = "vscode-copilot" if session in vscode_sessions else row.source
            yield replace(row, source=source, workspace=workspace)
