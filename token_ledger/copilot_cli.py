"""Read Copilot CLI event journals and its per-request SQLite usage store."""

import json
import os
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
    model: str | None = None
    observed_workspaces: set[str] = field(default_factory=set)


def _usage(usage):
    return {
        "input_tokens": count(usage.get("inputTokens")),
        "output_tokens": count(usage.get("outputTokens")),
        "cache_read_tokens": count(usage.get("cacheReadTokens")),
        "cache_write_tokens": count(usage.get("cacheWriteTokens")),
    }


def _events(path, state, stats):
    # Shutdown events after resume are cumulative. Replacing each model's
    # snapshot avoids adding an older copy or assigning a delta to a call.
    snapshots = {}
    reset_models = set()
    compacted = False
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
            if isinstance(context, dict):
                state.workspace = _path(context.get("cwd")) or state.workspace
            if state.workspace:
                state.observed_workspaces.add(state.workspace)
            if "selectedModel" in data:
                state.model = _text(data.get("selectedModel"))
        elif category == "session.model_change":
            state.model = _text(data.get("newModel"))
        elif category == "assistant.message":
            # A response may produce multiple message chunks with the same
            # apiCallId. The output is the response's shared completion count.
            identity = (_text(data.get("apiCallId")) or _text(data.get("messageId"))
                        or _text(event.get("id")) or f"line:{line}")
            model = _text(data.get("model")) or state.model
            yield Row(state.source, state.session, f"message:{identity}",
                      timestamp=timestamp, workspace=state.workspace,
                      model=None if model == "auto" else model,
                      output_tokens=count(data.get("outputTokens")))
        elif category == "session.compaction_complete" and data.get("success") is True:
            # Some CLI versions reset counters here, others keep counting.
            # A later rollup alone cannot establish lifetime usage.
            compacted = True
            stats.skipped += len(snapshots)
            snapshots.clear()
        elif category in ("session.shutdown", "session.usage_checkpoint"):
            snapshot = data if category == "session.shutdown" else data.get("accountingSnapshot")
            metrics_map = snapshot.get("modelMetrics") if isinstance(snapshot, dict) else None
            if not isinstance(metrics_map, dict):
                continue
            if compacted:
                stats.skipped += 1
                continue
            for model, metrics in metrics_map.items():
                if not _text(model) or not isinstance(metrics, dict):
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
                snapshots[model] = Row(
                    state.source, state.session, f"shutdown:{model}", kind="session_total",
                    timestamp=timestamp, workspace=workspace, model=model,
                    input_basis="includes_cache", **values,
                )
    yield from snapshots.values()


def _table_columns(db, table):
    # Only the two fixed table names below are passed by this adapter.
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone():
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _store_rows(db, stats):
    columns = _table_columns(db, "assistant_usage_events")
    if not {"id", "session_id"} <= columns:
        stats.skipped += 1
        return
    fields = ("model", "created_at", "input_tokens", "output_tokens",
              "cache_read_tokens", "cache_write_tokens")
    selected = [f"e.{field}" if field in columns else "NULL" for field in fields]
    select_cwd = {"id", "cwd"} <= _table_columns(db, "sessions")
    selected.append("s.cwd" if select_cwd else "NULL")
    sql = "SELECT e.id, e.session_id, " + ", ".join(selected) + " FROM assistant_usage_events e"
    if select_cwd:
        sql += " LEFT JOIN sessions s ON s.id = e.session_id"
    for identity, session, model, timestamp, inp, out, read, write, cwd in db.execute(sql):
        if not _text(session) or identity is None:
            stats.skipped += 1
            continue
        numbers = [count(value) for value in (inp, out, read, write)]
        if all(value is None for value in numbers):
            continue
        # SQLite CURRENT_TIMESTAMP is UTC and omits its offset.
        stamp = _text(timestamp)
        if stamp and len(stamp) >= 19 and stamp[10] == " ":
            rest = stamp[19:]
            if not rest or (rest.startswith(".") and rest[1:].isdigit()):
                stamp = stamp.replace(" ", "T", 1) + "Z"
        yield Row(
            "copilot-cli", session, f"store:{identity}", timestamp=stamp,
            workspace=_path(cwd), model=_text(model), input_basis="includes_cache",
            input_tokens=numbers[0], output_tokens=numbers[1],
            cache_read_tokens=numbers[2], cache_write_tokens=numbers[3],
        )


def _store(path, stats):
    by_session = defaultdict(list)
    for row in read_snapshot(path, stats, lambda db: _store_rows(db, stats)):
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
        records = _events(path, state, stats)
        for record in records:
            if record.kind != "call" or record.session not in store:
                yield record
        # DB row IDs and message IDs are different namespaces. Emit just one
        # call source per session; the measured session snapshot stays separate.
        for row in store.pop(state.session, ()):
            workspace = None if len(state.observed_workspaces) > 1 else (state.workspace or row.workspace)
            yield replace(row, source=state.source, workspace=workspace)
    for rows in store.values():
        yield from rows
