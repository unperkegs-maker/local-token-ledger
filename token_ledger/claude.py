"""Read Claude Code project transcripts, including local subagent transcripts."""

import os
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath

from .core import METRICS, Row, Stats, count, objects


def default_roots() -> Iterator[Path]:
    config = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    yield Path(config).expanduser() / "projects"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _cwd(value: object) -> str | None:
    path = _text(value)
    if path and (PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()):
        return path
    return None


def _cache_writes(usage: dict) -> int | None:
    total = count(usage.get("cache_creation_input_tokens"))
    if total is not None:
        return total
    split = usage.get("cache_creation")
    if isinstance(split, dict):
        short = count(split.get("ephemeral_5m_input_tokens"))
        long = count(split.get("ephemeral_1h_input_tokens"))
        if short is not None and long is not None:
            return short + long
    return None


def _from_usage(header: Row, usage: dict) -> Row:
    return replace(
        header,
        input_tokens=count(usage.get("input_tokens")),
        output_tokens=count(usage.get("output_tokens")),
        cache_read_tokens=count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=_cache_writes(usage),
    )


def _snapshots(entry: dict, path: Path, stats: Stats, aliases: dict) -> Iterator[Row]:
    if entry.get("type") != "assistant":
        return
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        return
    model = _text(message.get("model"))
    if model == "<synthetic>" or entry.get("isApiErrorMessage") is True:
        return

    # A transcript UUID identifies a content block, which may be only one
    # fragment of a billable call. Never identify a call by its token values.
    message_id = _text(message.get("id"))
    request_id = _text(entry.get("requestId"))
    if message_id:
        key = "msg:" + message_id
        if request_id:
            request = "req:" + request_id
            if aliases.setdefault(request, key) != key:
                # An ambiguous request ID cannot identify a message by itself.
                aliases[request] = None
    elif request_id:
        key = "req:" + request_id
    else:
        stats.skipped += 1
        return

    header = Row(
        "claude-code",
        _text(entry.get("sessionId")) or str(path.absolute()),
        key,
        timestamp=_text(entry.get("timestamp")),
        workspace=_cwd(entry.get("cwd")),
        model=model,
        input_basis="excludes_cache",
    )
    usage = message.get("usage")
    if not isinstance(usage, dict):
        yield header
        return
    yield _from_usage(header, usage)
    # Main-model iteration counts overlap the top-level usage. Only advisor
    # iterations describe additional model calls outside those counters.
    iterations = usage.get("iterations")
    if isinstance(iterations, list):
        advisors = (it for it in iterations if isinstance(it, dict) and it.get("type") == "advisor_message")
        for index, advisor in enumerate(advisors):
            subcall = replace(header, key=f"advisor:{index}:{key}", model=_text(advisor.get("model")))
            yield _from_usage(subcall, advisor)


def _base_key(key: str) -> tuple[str, str]:
    if key.startswith("advisor:"):
        _, index, base = key.split(":", 2)
        return f"advisor:{index}:", base
    return "", key


def _merge_fragment(previous: Row, current: Row) -> Row:
    # Only explicitly observed values update a previous snapshot of the same
    # call. In particular a later zero is authoritative and an omission isn't.
    changes = {
        field: getattr(previous, field)
        for field in (*METRICS, "workspace", "model")
        if getattr(current, field) is None
    }
    return replace(current, timestamp=previous.timestamp or current.timestamp, **changes)


def _paths(roots: Iterable[Path]) -> Iterator[Path]:
    seen = set()
    for root in roots:
        paths = sorted(root.rglob("*.jsonl")) if root.is_dir() else [root]
        for path in paths:
            if path.suffix == ".jsonl" and not path.is_symlink() and path.is_file():
                path = path.resolve()
                if path not in seen:
                    seen.add(path)
                    yield path


def parse_many(roots: Iterable[Path], stats: Stats) -> Iterator[Row]:
    aliases: dict[str, str | None] = {}
    unresolved: list[Row] = []
    for path in _paths(roots):
        # Learn all request -> message links in this file before folding its
        # fragments. Store only projected metadata while reading the transcript.
        fragments = [
            row for _, entry in objects(path, stats)
            for row in _snapshots(entry, path, stats, aliases)
        ]
        calls: dict[str, Row] = {}
        for row in fragments:
            prefix, base = _base_key(row.key)
            canonical = aliases.get(base, base)
            if canonical is None:
                stats.skipped += 1
                continue
            row = replace(row, key=prefix + canonical)
            if row.key in calls:
                row = _merge_fragment(calls[row.key], row)
            calls[row.key] = row
        for row in calls.values():
            if _base_key(row.key)[1].startswith("req:"):
                unresolved.append(row)
            else:
                yield row
    # An archived/forked copy in another file or root may supply the link.
    for row in unresolved:
        prefix, base = _base_key(row.key)
        canonical = aliases.get(base, base)
        if canonical is None:
            stats.skipped += 1
        else:
            yield replace(row, key=prefix + canonical)


def parse(root: Path, stats: Stats) -> Iterator[Row]:
    yield from parse_many([root], stats)
