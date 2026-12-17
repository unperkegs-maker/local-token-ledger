"""Read VS Code chat session snapshots and their append-only mutation journals."""

import hashlib
import json
import os
import sys
import uuid
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from .core import METRICS, Row, Stats, count, objects


def default_roots() -> Iterator[Path]:
    home = Path.home()
    if sys.platform == "win32":
        config = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        config = home / "Library" / "Application Support"
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    for editor in ("Code", "Code - Insiders", "VSCodium"):
        yield config / editor / "User"
    if sys.platform != "win32":
        for server in (".vscode-server", ".vscode-server-insiders"):
            yield home / server / "data" / "User"


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _timestamp(value):
    if type(value) is int:
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat(timespec="milliseconds")
        except (OSError, ValueError, OverflowError):
            return None
    return _text(value)


# Project before storing any journal state. In particular, request.message,
# response content, rendered contexts, and result.metadata.toolCallRounds are
# never visited by the reducer. Known leaves accept only their scalar type.
_INPUT = ("promptTokens", "inputTokens", "prompt_tokens", "input_tokens")
_OUTPUT = ("outputTokens", "completionTokens", "completion_tokens", "output_tokens")
_READ = ("cachedTokens", "cached_tokens", "cacheReadTokens", "cache_read_tokens")
_WRITE = ("cacheWriteTokens", "cacheCreationTokens", "cache_write_tokens", "cache_creation_tokens")
_USAGE = {k: count for k in (*_INPUT, *_OUTPUT, *_READ, *_WRITE)}
_TOTAL = {"model": _text, "inputTokens": count, "outputTokens": count,
          "cachedTokens": count, "cacheWriteTokens": count}
_CALL_IDS = {"serviceRequestId": "service_request", "providerCallId": "provider_call",
             "apiCallId": "api_call"}
_CALL_FIELDS = {**_USAGE, **dict.fromkeys(_CALL_IDS, _text)}
_PARENT_COUNTERS = (*_USAGE, "lastCallCompletionTokens")
_META = {**_CALL_FIELDS, "model": _text, "resolvedModel": _text}
_REQUEST = {
    **_CALL_FIELDS,
    "requestId": _text, "timestamp": _timestamp, "modelId": _text,
    "lastCallCompletionTokens": count, "modelTotals": [_TOTAL],
    "latestModelCall": _META,
    "result": {**_META, "metadata": _META, "usage": _CALL_FIELDS},
}
_SESSION = {"sessionId": _text, "requests": [_REQUEST]}


def _project(schema, value):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            return {}
        return {k: _project(spec, value[k]) for k, spec in schema.items() if k in value}
    if isinstance(schema, list):
        return [_project(schema[0], item) for item in value] if isinstance(value, list) else []
    return schema(value)


def _patch(node, schema, path, entry):
    """Replace, append/splice, or clear only paths in the accounting schema."""
    if not path:
        if entry["kind"] == 2 and isinstance(schema, list):
            node = node if isinstance(node, list) else []
            start = entry.get("i", len(node))
            if type(start) is int and 0 <= start <= len(node):
                node[start:] = _project(schema, entry.get("v"))
            return node
        return _project(schema, entry.get("v")) if entry["kind"] in (1, 3) else node
    key, *tail = path
    if isinstance(schema, dict) and isinstance(key, str) and key in schema:
        node = node if isinstance(node, dict) else {}
        node[key] = _patch(node.get(key), schema[key], tail, entry)
    elif isinstance(schema, list) and isinstance(node, list) and type(key) is int and 0 <= key < len(node):
        node[key] = _patch(node[key], schema[0], tail, entry)
    return node


def _read_json(path: Path, stats: Stats):
    try:
        with path.open("rb") as stream:
            return json.load(stream)
    except (OSError, ValueError, RecursionError):
        stats.skipped += 1
        return {}


def _session(path: Path, stats: Stats):
    if path.suffix == ".json":
        return _project(_SESSION, _read_json(path, stats))
    state = {}
    for _, entry in objects(path, stats):
        kind = entry.get("kind")
        if type(kind) is not int:
            continue
        if kind == 0:
            state = _project(_SESSION, entry.get("v"))
        elif kind in (1, 2, 3):
            keys = entry.get("k", ["requests"] if kind == 2 else None)
            if isinstance(keys, list):
                state = _patch(state, _SESSION, keys, entry)
    return state


def _chat_files(root: Path) -> Iterator[Path]:
    if root.is_file():
        if root.suffix in (".json", ".jsonl") and not root.is_symlink():
            yield root
        return
    if root.name == "workspaceStorage":
        folders = root.glob("*/chatSessions")
    elif root.parent.name == "workspaceStorage":
        folders = [root / "chatSessions"]
    elif root.name in ("chatSessions", "emptyWindowChatSessions"):
        folders = [root]
    elif root.name == "globalStorage":
        folders = [root / "emptyWindowChatSessions"]
    else:
        folders = [*root.glob("workspaceStorage/*/chatSessions"), root / "globalStorage" / "emptyWindowChatSessions"]
    for folder in sorted(folders):
        if folder.is_symlink() or folder.parent.is_symlink():
            continue
        for path in sorted(folder.glob("*.json*")):
            if path.suffix in (".jsonl", ".json") and not path.is_symlink() and path.is_file():
                yield path


def _workspace(chat_path: Path, stats: Stats):
    storage = chat_path.parent.parent
    if chat_path.parent.name != "chatSessions" or storage.parent.name != "workspaceStorage":
        return None
    metadata = storage / "workspace.json"
    if metadata.is_file() and not metadata.is_symlink():
        record = _read_json(metadata, stats)
        if isinstance(record, dict):
            for field in ("folder", "workspace"):
                value = _text(record.get(field))
                if value and ("://" in value or value.startswith("/") or PureWindowsPath(value).is_absolute()):
                    return value
    identity = str(storage.resolve()).encode("utf-8", errors="surrogatepass")
    return "vscode-storage:" + hashlib.sha256(identity).hexdigest()[:32]


def _first(objects, keys):
    for obj in objects:
        for key in keys:
            if obj.get(key) is not None:
                return obj[key]
    return None


def _measured_totals(totals):
    return any(total.get(field) is not None for total in totals for field in _TOTAL if field != "model")


def _call_ids(owners):
    # UI requestId and responseId identify chat objects, not model calls.
    ids = []
    for name, namespace in _CALL_IDS.items():
        values = {obj[name] for obj in owners if obj.get(name)}
        if len(values) > 1:
            return ()  # The parent metadata itself is inconsistent.
        if values:
            ids.append((namespace, values.pop()))
    return tuple(ids)


def _call_relation(parent_ids, diagnostic_ids):
    parent = dict(parent_ids)
    diagnostic = dict(diagnostic_ids)
    shared = parent.keys() & diagnostic.keys()
    equal = {k for k in shared if parent[k] == diagnostic[k]}
    if shared and not equal:
        return "distinct"
    # The provider completion ID can recur within a VS Code turn. Require
    # an uncontradicted service or provider request ID to fill missing fields.
    if equal == shared and equal & {"service_request", "provider_call"}:
        return "same"
    return "unresolved"


def _model(name):
    return None if name in ("auto", "copilot/auto", "copilot-auto") else name


def _diagnostic(request, header, index):
    diagnostic = request.get("latestModelCall", {})
    if not any(diagnostic.get(k) is not None for k in _USAGE):
        return None
    ids = _call_ids([diagnostic])
    identity = json.dumps([header.origin, index, ids], ensure_ascii=False)
    return replace(header, key="chat:diagnostic:" + identity, call_ids=ids,
                   model=_model(diagnostic.get("resolvedModel") or diagnostic.get("model")),
                   input_tokens=_first([diagnostic], _INPUT),
                   output_tokens=_first([diagnostic], _OUTPUT),
                   cache_read_tokens=_first([diagnostic], _READ),
                   cache_write_tokens=_first([diagnostic], _WRITE))


def _parent_rows(request, header, has_diagnostic):
    key = header.key
    totals = request.get("modelTotals", [])
    if _measured_totals(totals):
        for i, total in enumerate(totals):
            model_key = json.dumps(total.get("model"), ensure_ascii=False) if total.get("model") else f"index-{i}"
            yield replace(header, kind="request_total", key=f"{key}:model:{model_key}", model=total.get("model"),
                          input_tokens=total.get("inputTokens"), output_tokens=total.get("outputTokens"),
                          cache_read_tokens=total.get("cachedTokens"), cache_write_tokens=total.get("cacheWriteTokens"))
        return

    # completionTokens spans the whole request, including subagent calls.
    turn_output = request.get("completionTokens")
    if turn_output is not None:
        yield replace(header, kind="request_total", key=key + ":output", output_tokens=turn_output)
    result = request.get("result", {})
    meta = result.get("metadata", {})
    owners = (request, meta, result, result.get("usage", {}))
    ids = _call_ids(owners)
    if has_diagnostic and not ids and not any(field in obj for obj in owners for field in _PARENT_COUNTERS):
        return  # A diagnostic-only snapshot has no parent measurement.
    model = _first((meta, result), ("resolvedModel", "model")) or request.get("modelId")
    call = replace(header, key=key + ":latest", model=_model(model), call_ids=ids,
                   input_tokens=_first(owners, _INPUT),
                   output_tokens=_first(owners, ("lastCallCompletionTokens", *_OUTPUT)) if turn_output is None else None,
                   cache_read_tokens=_first(owners, _READ),
                   cache_write_tokens=_first(owners, _WRITE))
    if turn_output is None or any(getattr(call, f) is not None for f in METRICS):
        yield call


def _with_diagnostics(parents, diagnostics, stats):
    """Keep ambiguous latest calls outside the subtotal, including subagent calls."""
    parent_ids = {r.call_ids for r in parents if r.kind == "call"}
    has_total = any(r.kind == "request_total" for r in parents)
    matches = []
    for diagnostic in diagnostics:
        relations = {_call_relation(ids, diagnostic.call_ids) for ids in parent_ids}
        if relations == {"same"}:
            matches.append(diagnostic)
        elif relations == {"distinct"} and not has_total:
            yield diagnostic
        else:
            # An independent call can still be included in a whole-turn total.
            yield replace(diagnostic, aggregation_status="unresolved", call_ids=())

    supplements = {}
    if matches:
        for field in METRICS:
            if has_total and field == "output_tokens":
                continue
            values = {getattr(r, field) for r in matches if getattr(r, field) is not None}
            if len(values) == 1:
                supplements[field] = values.pop()
            elif values:
                stats.conflicting_records += 1

    for row in parents:
        if row.kind == "call":
            missing = {f: v for f, v in supplements.items() if getattr(row, f) is None}
            # If the request owns output, this is a partial call projection.
            # Joining it with a receipt could restore that same output twice.
            row = replace(row, call_ids=() if has_total else row.call_ids, **missing)
        yield row


def _session_id(state, path):
    if state.get("sessionId"):
        return state["sessionId"]
    try:
        uuid.UUID(path.stem)
    except ValueError:
        # Arbitrarily named exports do not establish a shared identity across
        # workspaces. A .json/.jsonl pair at the same location still matches.
        return str(path.absolute().with_suffix(""))
    return path.stem


def parse_many(roots, stats: Stats) -> Iterator[Row]:
    from . import vscode_otel

    # A session can be retained as legacy JSON and a newer mutation journal.
    # Reconcile their request snapshots separately from identified invocations.
    roots = tuple(roots)
    requests = {}
    diagnostics = defaultdict(list)
    mixed = set()
    for path in sorted({path for root in roots for path in _chat_files(root)}):
        state = _session(path, stats)
        session = _session_id(state, path)
        workspace = _workspace(path, stats)
        origin = str(path.resolve())
        for index, request in enumerate(state.get("requests", [])):
            if not request:
                continue
            request_id = request.get("requestId") or (origin, index)
            key = (session, request_id)
            header = Row("vscode-copilot", session, "chat:" + json.dumps(request_id, ensure_ascii=False),
                         timestamp=request.get("timestamp"), workspace=workspace, origin=origin)
            diagnostic = _diagnostic(request, header, index)
            rows = list(_parent_rows(request, header, diagnostic is not None))
            if diagnostic:
                diagnostics[key].append(diagnostic)
                if not rows:
                    continue
                mixed.add(key)
            measured = any(getattr(row, field) is not None for row in rows for field in METRICS)
            model_totals = _measured_totals(request.get("modelTotals", []))
            has_turn_output = request.get("completionTokens") is not None
            rank = (measured, path.suffix == ".jsonl", model_totals, has_turn_output)
            if key not in requests or rank > requests[key][0]:
                requests[key] = rank, [rows]
            elif rank == requests[key][0]:
                requests[key][1].append(rows)

    for key, calls in diagnostics.items():
        if key not in requests:
            yield from calls
    for key, (_, copies) in requests.items():
        session, request_id = key
        calls = diagnostics.get(key, [])
        parents = [row for rows in copies for row in rows]
        if calls and key not in mixed and all(c.call_ids for c in calls) and all(
            r.kind == "request_total" for r in parents
        ):
            # Separate diagnostic-only and aggregate-only snapshots retain
            # the existing preference for identified individual calls.
            yield from calls
            for row in parents:
                yield replace(row, aggregation_status="unresolved")
            continue
        shapes = {tuple(sorted((row.kind, row.key) for row in rows)) for rows in copies}
        if len(shapes) > 1:
            # Equally authoritative versions disagree about the model groups.
            stats.conflicting_records += 1
            row_key = "chat:" + json.dumps(request_id, ensure_ascii=False)
            parents = [Row("vscode-copilot", session, row_key, kind="request_total")]
        yield from _with_diagnostics(parents, calls, stats)
    for root in roots:
        yield from vscode_otel.parse(root, stats)


def parse(root: Path, stats: Stats) -> Iterator[Row]:
    yield from parse_many([root], stats)
