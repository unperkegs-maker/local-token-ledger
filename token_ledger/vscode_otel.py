"""Read measured chat spans from the VS Code Copilot Chat local SQLite exporter."""

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path

from .core import Row, Stats, count, read_snapshot


_PARENT = "copilot_chat.parent_chat_session_id"
_SESSION = "copilot_chat.chat_session_id"
_CONVERSATION = "gen_ai.conversation.id"
_IDS = (_PARENT, _SESSION, _CONVERSATION)
_INPUT = "gen_ai.usage.input_tokens"
_OUTPUT = "gen_ai.usage.output_tokens"
_READ = "gen_ai.usage.cache_read.input_tokens"
_WRITE = "gen_ai.usage.cache_creation.input_tokens"
_RESPONSE = "gen_ai.response.model"
_REQUEST = "gen_ai.request.model"
_FIELDS = (*_IDS, _INPUT, _OUTPUT, _READ, _WRITE, _RESPONSE, _REQUEST)


def _workspaces(user_dir, stats):
    # A trace contains neither the local checkout path nor its workspaceStorage
    # directory. A matching chat session filename supplies that relationship.
    from .vscode import _chat_files, _workspace

    by_id = {}
    by_folder = {}
    for path in _chat_files(user_dir):
        if path.parent not in by_folder:
            by_folder[path.parent] = _workspace(path, stats)
        workspace = by_folder[path.parent]
        if workspace:
            by_id.setdefault(path.stem, set()).add(workspace)
    return by_id


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _number(value):
    # The extension stores attributes as SQLite TEXT (including explicit zero).
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        value = int(value)
    return count(value)


def _timestamp(ms):
    if type(ms) is not int or ms <= 0:
        return None
    try:
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return (epoch + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except OverflowError:
        return None


def _trace_sessions(db):
    # Some builds record the owning session only on an invoke_agent span.
    owners = defaultdict(lambda: defaultdict(set))
    for trace, key, value in db.execute("""
        SELECT DISTINCT s.trace_id, a.key, a.value
        FROM spans AS s JOIN span_attributes AS a ON s.span_id = a.span_id
        WHERE a.key IN (?, ?, ?)
    """, _IDS):
        if _text(trace) and _text(value):
            owners[trace][key].add(value)
    return owners


def _session(attrs, trace_ids):
    for key in _IDS:
        if _text(attrs.get(key)):
            return attrs[key]
        choices = trace_ids.get(key, set())
        if len(choices) == 1:
            return next(iter(choices))
    return None


def _rows(db, workspaces, origin, stats):
    traces = _trace_sessions(db)
    placeholders = ", ".join("?" for _ in _FIELDS)
    # The allowlist is in the join. Even when a chat span contains captured
    # message bodies, sqlite3 only returns known identity/model/count columns.
    data = db.execute(f"""
        SELECT s.span_id, s.trace_id, s.start_time_ms, s.response_model, a.key, a.value
        FROM spans AS s LEFT JOIN span_attributes AS a
          ON s.span_id = a.span_id AND a.key IN ({placeholders})
        WHERE s.operation_name = 'chat' ORDER BY s.span_id
    """, _FIELDS)
    for span, entries in groupby(data, key=lambda entry: entry[0]):
        attrs = {}
        for _, trace, start, response_model, key, value in entries:
            if key not in attrs:
                attrs[key] = value
            elif attrs[key] != value:
                attrs[key] = None
        session = _session(attrs, traces.get(trace, {}))
        if not _text(span) or not session:
            # Without a session id the span cannot be reconciled with journals.
            stats.skipped += 1
            continue
        workspace_candidates = workspaces.get(session, set())
        workspace = next(iter(workspace_candidates)) if len(workspace_candidates) == 1 else None
        inp, out, read, write = (_number(attrs.get(key)) for key in (_INPUT, _OUTPUT, _READ, _WRITE))
        basis = "includes_cache"
        if inp is not None and inp < sum(n for n in (read, write) if n is not None):
            basis = "unknown"
        # An OpenTelemetry invocation is identified by trace + span. API,
        # GitHub and Copilot service request IDs have distinct semantics from
        # the extension's gen_ai.response.id and transport-specific server ID.
        identity = ["trace", trace, span] if _text(trace) else ["database", origin, span]
        yield Row(
            "vscode-copilot", session, "otel:" + json.dumps(identity), origin=origin,
            timestamp=_timestamp(start), workspace=workspace,
            model=_text(attrs.get(_RESPONSE)) or _text(attrs.get(_REQUEST)) or _text(response_model),
            input_tokens=inp, output_tokens=out, cache_read_tokens=read,
            cache_write_tokens=write, input_basis=basis,
        )


def parse(root: Path, stats: Stats):
    if root.name == "agent-traces.db":
        path = root
        user_dir = root.parents[2] if root.parent.parent.name == "globalStorage" else None
    elif root.name == "globalStorage":
        path = root / "github.copilot-chat" / "agent-traces.db"
        user_dir = root.parent
    elif root.name == "github.copilot-chat" and root.parent.name == "globalStorage":
        path = root / "agent-traces.db"
        user_dir = root.parent.parent
    else:
        user_dir = root
        path = root / "globalStorage" / "github.copilot-chat" / "agent-traces.db"
    if path.is_symlink() or not path.is_file():
        return
    workspaces = _workspaces(user_dir, stats) if user_dir else {}
    origin = str(path.resolve())
    yield from read_snapshot(path, stats, lambda db: _rows(db, workspaces, origin, stats))
