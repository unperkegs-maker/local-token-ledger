"""Local Codex rollout records. OpenAI input counters include cached tokens."""

import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath

from .core import Row, Stats, count, objects

try:
    from compression import zstd  # stdlib on Python 3.14+ with zstd support
except ImportError:
    zstd = None


def default_roots() -> Iterator[Path]:
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
    yield home / "sessions"
    yield home / "archived_sessions"


def _text(*values: object) -> str | None:
    return next((v for v in values if isinstance(v, str) and v.strip()), None)


def _cwd(value: object) -> str | None:
    path = _text(value)
    if path and (PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()):
        return path
    return None


def _time(value: str | None) -> datetime | None:
    if value:
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return instant if instant.utcoffset() is not None else None
        except ValueError:
            pass
    return None


@dataclass(frozen=True)
class Usage:
    input: int | None
    output: int | None
    read: int | None
    write: int | None
    total: int | None
    reasoning: int | None

    @classmethod
    def read_from(cls, obj: object) -> "Usage | None":
        if isinstance(obj, dict):
            values = [count(obj.get(name)) for name in (
                "input_tokens", "output_tokens", "cached_input_tokens",
                "cache_write_input_tokens", "total_tokens", "reasoning_output_tokens",
            )]
            if any(n is not None for n in values):
                return cls(*values)
        return None


@dataclass
class Event:
    line: int
    timestamp: str | None
    workspace: str | None
    model: str | None
    turn: str | None
    response: bool
    response_id: str | None
    last: Usage | None
    total: Usage | None
    replay_window: bool
    compacted_zero: bool

    def signature(self) -> tuple:
        if self.response:
            return ("response", self.response_id) if self.response_id else ("response", None, self.last)
        return ("snapshot", self.last, self.total)

    def row(self, session: str, key: str, usage: Usage, kind: str = "call") -> Row:
        return Row(
            "codex", session, key, kind=kind, timestamp=self.timestamp,
            workspace=self.workspace, model=self.model, input_basis="includes_cache",
            input_tokens=usage.input, output_tokens=usage.output,
            cache_read_tokens=usage.read, cache_write_tokens=usage.write,
        )


@dataclass
class Rollout:
    session: str
    parent: str | None
    start: datetime | None
    events: list[Event] = field(default_factory=list)


def _parent(meta: dict) -> str | None:
    source = meta.get("source")
    for name in ("subagent", "thread_spawn", "parent_thread_id"):
        source = source.get(name) if isinstance(source, dict) else None
    return _text(meta.get("forked_from_id"), meta.get("parent_thread_id"), source)


def _read(path: Path, stats: Stats, opener=Path.open) -> Rollout | None:
    records = objects(path, stats, opener)
    first = next(records, None)
    if first is None:
        return None
    _, entry = first
    meta = entry.get("payload")
    if entry.get("type") != "session_meta" or not isinstance(meta, dict):
        stats.skipped += 1
        return None
    result = Rollout(_text(meta.get("id"), meta.get("session_id")) or str(path.absolute()),
                     _parent(meta), _time(_text(entry.get("timestamp"), meta.get("timestamp"))))
    meta_workspace, meta_model = _cwd(meta.get("cwd")), _text(meta.get("model"))
    workspace, model, turn = meta_workspace, meta_model, None
    # Some forks retain parent timestamps; others rewrite history in a short
    # burst after session_meta. Track gaps using every event, including turns
    # without a usage record. Keep only attribution and accounting metadata.
    del first, meta
    replay_end = result.start if result.parent else None
    compacted = False
    for line, entry in records:
        tag = entry.get("type")
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        timestamp = _text(entry.get("timestamp"))
        in_window = False
        if replay_end is not None:
            at = _time(timestamp)
            if at is not None and (at - replay_end > timedelta(seconds=1)
                                   or at - result.start > timedelta(seconds=5)):
                replay_end = None
            else:
                in_window = True
                if at is not None:
                    replay_end = max(replay_end, at)
        if tag == "compacted" or (tag == "event_msg" and payload.get("type") == "compacted"):
            compacted = True
            continue
        if tag == "turn_context":
            workspace = _cwd(payload.get("cwd")) or meta_workspace
            model = _text(payload.get("model"), meta_model)
            turn = _text(payload.get("turn_id"))
            continue
        if tag == "event_msg" and payload.get("type") == "task_started":
            turn = _text(payload.get("turn_id"))
            continue
        is_response = tag == "token_usage_record"
        if is_response:
            info = {}
            last, total = Usage.read_from(payload.get("usage")), None
        elif tag == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                continue  # null info is a rate-limit ping, not a call
            last = Usage.read_from(info.get("last_token_usage"))
            total = Usage.read_from(info.get("total_token_usage"))
        else:
            continue
        if last is None and total is None:
            continue
        event_model = _text(payload.get("model"), payload.get("model_name"),
                            info.get("model"), info.get("model_name"), model)
        compacted_zero = compacted and last is not None and all(
            n in (None, 0) for n in (last.input, last.output, last.read, last.write, last.total, last.reasoning)
        )
        result.events.append(Event(line, timestamp, workspace, event_model, turn, is_response,
                                   _text(payload.get("response_id")), last, total, in_window, compacted_zero))
        compacted = False
    return result


def _fork_events(rollout: Rollout, parents: list[Rollout]) -> Iterator[Event]:
    if not rollout.parent:
        yield from rollout.events
        return
    # Include the parent's own copied history to handle multi-generation forks.
    inherited = set()
    for parent in parents:
        for event in parent.events:
            at = _time(event.timestamp)
            if rollout.start is None or at is None or at <= rollout.start:
                inherited.add(event.signature())
    anchored = False
    for event in rollout.events:
        at = _time(event.timestamp)
        if event.signature() in inherited:
            if event.replay_window or event.response_id or (at and rollout.start and at <= rollout.start):
                anchored = True
                continue
        if at and rollout.start and at < rollout.start:
            continue
        if (event.replay_window or rollout.start is None) and not anchored:
            # A missing parent (or unmatched initial burst) leaves ownership
            # indeterminate. Never turn these events into child usage.
            continue
        yield event


def _same_usage(a: Usage | None, b: Usage | None) -> bool:
    if a is None or b is None:
        return False
    shared = False
    for name in ("input", "output", "read", "write", "total", "reasoning"):
        left, right = getattr(a, name), getattr(b, name)
        if left is not None and right is not None:
            if left != right:
                return False
            shared = True
    return shared


def _twins(events: list[Event]) -> set[int]:
    """Prefer per-response usage over its paired legacy token_count."""
    responses = [e for e in events if e.response]
    by_id = {e.response_id: e for e in responses if e.response_id}
    by_time: dict[tuple, list[Event]] = {}
    for e in responses:
        if e.timestamp:
            by_time.setdefault((e.turn, e.timestamp), []).append(e)
    paired_responses, twins = set(), set()
    for e in events:
        if e.response:
            continue
        match = by_id.get(e.response_id)
        if match is None and not e.response_id:
            match = next((other for other in by_time.get((e.turn, e.timestamp), [])
                          if _same_usage(other.last, e.last)), None)
        if match:
            paired_responses.add(match.line)
            twins.add(e.line)
    # In the Codex rollout protocol token_usage_record is followed by a
    # token_count mirror, sometimes with a different timestamp or zero usage
    # after compaction. Limit handover to that pair; later legacy-only calls
    # can still carry independent measured usage.
    for response, legacy in zip(events, events[1:]):
        if (response.response and not legacy.response and response.turn == legacy.turn
                and response.line not in paired_responses and legacy.line not in twins):
            ids_differ = response.response_id and legacy.response_id and response.response_id != legacy.response_id
            if not ids_differ and (_same_usage(response.last, legacy.last) or legacy.compacted_zero):
                twins.add(legacy.line)
    return twins


def _rows(rollout: Rollout, parents: list[Rollout], stats: Stats) -> Iterator[Row]:
    events = list(_fork_events(rollout, parents))
    twins = _twins(events)
    previous = latest = None
    workspaces, models = set(), set()
    reset_epoch = 0
    occurrences: dict[tuple, int] = {}
    for e in events:
        workspaces.add(e.workspace)
        models.add(e.model)
        if e.total is not None:
            if latest is not None:
                # Counters can restart on compaction. Such a snapshot can no
                # longer be represented as a measured lifetime session total.
                for name in ("input", "output", "read", "write", "total", "reasoning"):
                    old, new = getattr(latest.total, name), getattr(e.total, name)
                    if old is not None and new is not None and new < old:
                        reset_epoch += 1
                        break
            latest = e
        key = "response:" + e.response_id if e.response_id else None
        if not e.response:
            cumulative = e.total.total if e.total is not None else None
            repeated = False
            if previous is not None:
                distinct_ids = e.response_id and previous.response_id and e.response_id != previous.response_id
                same_snapshot = (e.turn == previous.turn and e.model == previous.model
                                 and e.workspace == previous.workspace and e.signature() == previous.signature())
                same_time = e.timestamp is not None and e.timestamp == previous.timestamp
                same_total = (cumulative is not None and previous.total is not None
                              and cumulative == previous.total.total and previous.last is not None)
                ambiguous = (same_snapshot and e.total is None and not e.response_id
                             and not previous.response_id and not same_time)
                repeated = not distinct_ids and (same_total or (same_snapshot and same_time) or ambiguous)
                if ambiguous:
                    # Codex can re-emit the previous snapshot with a new
                    # timestamp. Without a call boundary this is not evidence
                    # for another request, even if both counters are valid.
                    stats.skipped += 1
            previous = e
            if repeated or e.line in twins:
                continue
            if key is None and cumulative is not None:
                key = f"cumulative:{reset_epoch}:{cumulative}"
        else:
            previous = None
        if e.last is None:
            continue
        if key is None:
            if e.timestamp is None:
                key = f"line:{e.line}"
            else:
                marker = (e.response, e.timestamp, e.turn)
                index = occurrences.get(marker, 0) + 1
                occurrences[marker] = index
                key = f"observed:{marker!r}:{index}"
        yield e.row(rollout.session, key, e.last)
    if latest is not None and not reset_epoch and not rollout.parent:
        summary = latest.row(rollout.session, "total", latest.total, "session_total")
        yield replace(summary, workspace=latest.workspace if len(workspaces) == 1 else None,
                      model=latest.model if len(models) == 1 else None)


def parse(root: Path, stats: Stats) -> Iterator[Row]:
    yield from parse_many([root], stats)


def parse_many(roots: Iterable[Path], stats: Stats) -> Iterator[Row]:
    paths = set()
    for root in roots:
        if root.is_dir():
            paths.update(p for p in root.rglob("rollout-*.jsonl*") if p.name.endswith((".jsonl", ".jsonl.zst")))
        elif root.name.endswith((".jsonl", ".jsonl.zst")) and root.is_file():
            paths.add(root)
    rollouts = []
    by_session: dict[str, list[Rollout]] = {}
    for path in sorted(paths):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name.endswith(".jsonl.zst"):
            plain = path.with_suffix("")
            if plain in paths and plain.is_file() and not plain.is_symlink():
                continue
            if zstd is None:
                stats.skipped += 1
                continue
            try:
                rollout = _read(path, stats, zstd.open)
            except (EOFError, zstd.ZstdError):
                stats.skipped += 1
                continue
        else:
            rollout = _read(path, stats)
        if rollout is not None:
            rollouts.append(rollout)
            by_session.setdefault(rollout.session, []).append(rollout)
    for rollout in rollouts:
        parents = by_session.get(rollout.parent, []) if rollout.parent else []
        yield from _rows(rollout, parents, stats)
