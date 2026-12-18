"""Metadata shared by the local log readers."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


METRICS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass(frozen=True)
class Row:
    source: str
    session: str
    key: str
    kind: str = "call"
    timestamp: str | None = None
    workspace: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    input_basis: str = "unknown"
    # Copilot identity and coverage metadata. None of these identifiers or
    # local journal paths are written to the CSV.
    call_ids: tuple[tuple[str, str], ...] = ()
    reported_message_model: bool = False
    journal_session: str = ""
    origin: str = ""
    position: int | None = None
    watermarks: tuple[tuple[str, int], ...] = ()
    aggregation_status: str = "counted"
    # A Copilot receipt can name the served model separately from the
    # requested model. Keep it local to this call and out of the CSV.
    response_model: str | None = None


@dataclass
class Stats:
    skipped: int = 0
    busy_databases: int = 0
    conflicting_records: int = 0
    unresolved_details: int = 0
    partial_totals: int = 0


def count(value):
    """Only nonnegative JSON/SQLite integers, including a reported zero."""
    return value if type(value) is int and value >= 0 else None


def utc_time(value):
    """Normalize explicitly zoned times without using the machine's timezone."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        pass
    return None


def objects(path, stats, opener=Path.open):
    """Stream JSONL. A broken line must not suppress the valid records after it."""
    try:
        with opener(path, "rb") as stream:
            for index, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        yield index, obj
                        continue
                except (ValueError, UnicodeError, RecursionError):
                    pass
                stats.skipped += 1
    except OSError:
        stats.skipped += 1


def _snapshot_state(path):
    for suffix in ("-wal", "-journal"):
        try:
            size = Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:
            continue
        if size:
            return None
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def read_snapshot(path, stats, reader):
    """Publish a complete read from a stable, checkpointed SQLite main file."""
    try:
        if not path.is_file():
            return []
        before = _snapshot_state(path)
        if before is not None:
            uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
            # Immutable mode avoids creating shared-memory/lock files. It also
            # disables SQLite's locking, so validate before releasing any rows.
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA temp_store=MEMORY")
                rows = list(reader(db))
            if _snapshot_state(path) == before:
                return rows
        stats.busy_databases += 1
    except (OSError, sqlite3.Error):
        pass
    stats.skipped += 1
    return []
