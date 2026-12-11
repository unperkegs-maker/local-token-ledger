"""Choose a single accounting representation for overlapping local evidence."""
from collections import defaultdict
from dataclasses import replace
from typing import Iterable

from .copilot_details import reconcile_details
from .copilot_totals import latest_session_totals, with_session_totals
from .core import METRICS, Row, Stats, utc_time


COPILOT = ("copilot-cli", "vscode-copilot")


def _measured(row):
    return any(getattr(row, field) is not None for field in METRICS)


def _unique(values):
    known = {value for value in values if value is not None}
    return next(iter(known)) if len(known) == 1 else None


def _merge(copies, stats):
    if len(copies) == 1:
        return copies[0]
    if copies[0].kind == "session_total" and all(row.timestamp for row in copies):
        latest = max(row.timestamp for row in copies)
        copies = [row for row in copies if row.timestamp == latest]
    fields = ("workspace", "model", *METRICS)
    merged = {field: _unique(getattr(row, field) for row in copies) for field in fields}
    if any(merged[f] is None and any(getattr(row, f) is not None for row in copies) for f in fields):
        stats.conflicting_records += 1
    times = [row.timestamp for row in copies if row.timestamp]
    basis = _unique(r.input_basis for r in copies if r.input_basis != "unknown")
    # A replay can carry another session ID. Select a reproducible owner.
    first = min(copies, key=lambda row: (row.timestamp is None, row.timestamp or "", row.session))
    return replace(first, **merged, timestamp=min(times, default=None), input_basis=basis or "unknown")


def _project_metrics(rows, fields):
    """Keep only measurements owned by this representation for this export."""
    for row in rows:
        masked = replace(row, **{f: None for f in METRICS if f not in fields})
        if _measured(masked):
            yield masked


def _auto_scope(details, totals):
    if not details:
        return totals
    if not any(_measured(r) for r in totals):
        return details
    if not any(_measured(r) for r in details):
        return totals
    # A resumed session can have calls after the last shutdown. For a common
    # recorded cutoff, those later calls are outside the checkpoint's coverage.
    cutoffs = {r.timestamp for r in totals}
    if len(cutoffs) == 1 and None not in cutoffs:
        cutoff = next(iter(cutoffs))
        after = [r for r in details if r.timestamp and r.timestamp > cutoff]
        if after:
            if any(r.timestamp is None for r in details):
                return details  # No reliable partition.
            before = [r for r in details if r.timestamp <= cutoff]
            return [*_auto_scope(before, totals), *after]
    elif any(r.timestamp and any(t.timestamp and r.timestamp > t.timestamp for t in totals)
             for r in details):
        return details

    # Choose counts column by column. Preserve the finer detail when it covers
    # the reported total. Never add or interpolate the difference between them.
    from_total = set()
    for field in METRICS:
        snapshot = [getattr(r, field) for r in totals]
        observed = [getattr(r, field) for r in details]
        logged = [n for n in observed if n is not None]
        targets = [n for n in snapshot if n is not None]
        if not targets:
            continue
        if not logged or sum(logged) < sum(targets):
            from_total.add(field)
        elif len(targets) == len(snapshot) and len(logged) < len(observed) and sum(logged) == sum(targets):
            from_total.add(field)
        elif field == "input_tokens":
            bases = {r.input_basis for r in [*details, *totals] if r.input_tokens is not None}
            if len(bases) > 1:
                from_total.add(field)
    if not from_total:
        return details
    return [*_project_metrics(details, set(METRICS) - from_total), *_project_metrics(totals, from_total)]


def _auto_rows(details, totals):
    # Compare named buckets independently when every observation has a model.
    if totals and all(row.model for row in [*details, *totals]):
        by_model = defaultdict(list)
        for row in [*details, *totals]:
            by_model[row.model].append(row)
        selected = []
        for group in by_model.values():
            selected.extend(_auto_scope([r for r in group if r.kind != "session_total"],
                                        [r for r in group if r.kind == "session_total"]))
        return selected
    return _auto_scope(details, totals)


def select_rows(rows: Iterable[Row], view: str, stats: Stats) -> list[Row]:
    copies = defaultdict(list)
    sessions = defaultdict(list)
    copilot_totals = []
    copilot_calls = []
    journal_links = set()
    editor_sessions = set()
    for row in rows:
        row = replace(row, timestamp=utc_time(row.timestamp))
        if row.source == "vscode-copilot":
            editor_sessions.add(row.session)
        if row.source in COPILOT:
            if row.journal_session and row.journal_session != row.session:
                journal_links.add((row.journal_session, row.session))
            if row.kind == "session_total":
                copilot_totals.append(row)
            elif view != "sessions":
                copilot_calls.append(row)
            continue
        # Claude message/request IDs can recur under a new session ID.
        session = None if row.source == "claude-code" else row.session
        copies[(row.source, session, row.kind, row.key)].append(row)

    for group in copies.values():
        row = _merge(group, stats)
        sessions[(row.source, row.session)].append(row)

    selected = []
    for records in sessions.values():
        details = [r for r in records if r.kind != "session_total"]
        totals = [r for r in records if r.kind == "session_total"]
        if view == "auto":
            selected.extend(_auto_rows(details, totals))
        elif view == "sessions":
            selected.extend(totals)
        else:
            selected.extend(details)
    copilot_totals = [replace(r, source="vscode-copilot") if r.session in editor_sessions else r
                      for r in copilot_totals]
    attributed = [replace(r, source="vscode-copilot") if r.session in editor_sessions else r for r in copilot_calls]
    copilot_calls = list(reconcile_details(attributed, stats))
    if view == "auto":
        selected.extend(with_session_totals(copilot_calls, copilot_totals, stats, journal_links))
    elif view == "sessions":
        selected.extend(latest_session_totals(copilot_totals, stats, journal_links))
    else:
        selected.extend(copilot_calls)
    return sorted(selected, key=lambda r: (r.timestamp is None, r.timestamp or "", r.source, r.session, r.kind, r.key))
