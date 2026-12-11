"""Reconcile measured Copilot calls with cumulative shutdown/checkpoint snapshots."""
import json
from collections import defaultdict
from dataclasses import replace

from .copilot_details import distinct_models, model_name
from .core import METRICS, Row, Stats, utc_time


def _order(left: Row, right: Row) -> int | None:
    """Compare journal positions first, or timestamps when they establish order."""
    if left.origin and left.origin == right.origin and left.position is not None and right.position is not None:
        return (left.position > right.position) - (left.position < right.position)
    a, b = utc_time(left.timestamp), utc_time(right.timestamp)
    if a is not None and b is not None and a != b:
        return 1 if a > b else -1
    return None


def _sequences(row: Row):
    for kind, value in row.call_ids:
        if kind != "accounting_sequence":
            continue
        try:
            pair = json.loads(value)
        except (TypeError, ValueError, RecursionError):
            continue
        if (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                and type(pair[1]) is int and pair[1] >= 0):
            yield pair


def _included(call: Row, snapshot: Row) -> bool | None:
    """Whether the call belongs to the snapshot's time or sequence range."""
    limits = dict(snapshot.watermarks)
    decisions = {seq <= limits[sid] for sid, seq in _sequences(call) if sid in limits}
    if decisions:
        return next(iter(decisions)) if len(decisions) == 1 else None
    if call.session != snapshot.session:
        # A parent's receipt sequence can lag a child's journal. Wall clock
        # and line position in that other file do not prove a receipt cutoff.
        return None
    order = _order(call, snapshot)
    return order <= 0 if order is not None else None


def _same_snapshot(left: Row, right: Row) -> bool:
    if left.input_basis != right.input_basis or left.watermarks != right.watermarks:
        return False
    if any(getattr(left, f) != getattr(right, f) for f in METRICS):
        return False
    if left.origin and left.origin == right.origin and left.position is not None:
        return left.position == right.position
    stamp = utc_time(left.timestamp)
    return (stamp is not None and stamp == utc_time(right.timestamp)) or bool(left.watermarks)


def _snapshot_groups(totals: list[Row], stats: Stats):
    """Select the latest comparable snapshot, retaining cutoffs in duplicate journals."""
    scopes = defaultdict(list)
    for row in dict.fromkeys(totals):
        if row.aggregation_status == "counted":
            scopes[(row.session, row.model)].append(row)
        else:
            yield row, [row]
    for candidates in scopes.values():
        maxima = [r for r in candidates if not any(_order(r, other) == -1 for other in candidates)]
        if len(maxima) == 1:
            yield maxima[0], maxima
        elif maxima and all(_same_snapshot(maxima[0], other) for other in maxima[1:]):
            workspaces = {r.workspace for r in maxima if r.workspace is not None}
            workspace = next(iter(workspaces)) if len(workspaces) == 1 else None
            yield replace(maxima[0], workspace=workspace), maxima
        else:
            # Missing cutoffs or a conflicting tie cannot establish one latest
            # value. Retain the raw observations outside the counted subtotal.
            stats.partial_totals += 1
            for r in maxima or candidates:
                yield replace(r, aggregation_status="unresolved"), [r]


def latest_session_totals(totals: list[Row], stats: Stats, journal_links=()) -> list[Row]:
    sources = _journal_sources(journal_links)
    return _disjoint_totals([r for r, _ in _snapshot_groups(totals, stats)], sources, _model_partitions(totals), stats)


def _scope_time(call: Row, copies: list[Row]) -> bool | None:
    own_journal = [r for r in copies if r.origin and r.origin == call.origin and r.position is not None]
    decisions = {_included(call, r) for r in (own_journal or copies)}
    return next(iter(decisions)) if len(decisions) == 1 else None


def _input_comparable(a: Row, b: Row, metric: str) -> bool:
    return (metric != "input_tokens"
            or (a.input_basis != "unknown" and a.input_basis == b.input_basis))


def _journal_sources(links, details=()):
    sources = defaultdict(set)
    for journal, source in links:
        if journal and source and journal != source:
            sources[journal].add(source)
    for row in details:
        if row.journal_session and row.journal_session != row.session:
            sources[row.journal_session].add(row.session)
    return sources


def _domains(row: Row, sources) -> set[str]:
    sessions = {row.session, *dict(row.watermarks)}
    pending = list(sessions)
    while pending:
        extra = sources.get(pending.pop(), set()) - sessions
        sessions.update(extra)
        pending.extend(extra)
    return sessions


def _covers(parent: Row, child: Row, field: str, sources) -> bool:
    """Prove that every source of the child's cumulative amount is covered."""
    if (not model_name(parent.model) or model_name(parent.model) != model_name(child.model)
            or not _input_comparable(parent, child, field)
            or getattr(parent, field) < getattr(child, field)):
        return False
    limits, other = dict(parent.watermarks), dict(child.watermarks)
    # A child shutdown without its own watermark might include later calls.
    return bool(other) and all(s in other and s in limits and other[s] <= limits[s] for s in _domains(child, sources))


def _model_partitions(totals):
    # Different explicit modelMetrics buckets in one shutdown are independent
    # even if a display-name normalizer strips the distinguishing date suffix.
    events = defaultdict(set)
    for row in totals:
        if row.origin and row.position is not None and model_name(row.model):
            events[(row.session, row.origin, row.position)].add(row.model)
    partitions = defaultdict(set)
    for (session, _, _), names in events.items():
        if len(names) > 1:
            for name in names:
                partitions[(session, name)].update(names - {name})
    return partitions


def _distinct_scopes(a, b, partitions):
    if distinct_models(a, b):
        return True
    native = {"store", "usage", "shutdown"}
    return (a.session == b.session and a.key.partition(":")[0] in native and b.key.partition(":")[0] in native
            and b.model in partitions.get((a.session, a.model), ()))


def _disjoint_totals(totals: list[Row], sources, partitions, stats: Stats) -> list[Row]:
    """Compare forwarded snapshots only where their source-session scopes intersect."""
    in_domain = defaultdict(set)
    uncertain = defaultdict(set)
    covered = defaultdict(set)
    for idx, row in enumerate(totals):
        if row.aggregation_status != "counted":
            continue
        domains = _domains(row, sources)
        previous = {j for domain in domains for j in in_domain[domain]}
        for j in previous:
            other = totals[j]
            if _distinct_scopes(row, other, partitions):
                continue
            for f in METRICS:
                if getattr(row, f) is None or getattr(other, f) is None:
                    continue
                if row.session == other.session:
                    # A model-less bucket and a named bucket may overlap.
                    # Keep the named scope, leave the anonymous measurement
                    # available for review outside the counted subtotal.
                    if not model_name(row.model) and model_name(other.model):
                        uncertain[idx].add(f)
                    elif model_name(row.model) and not model_name(other.model):
                        uncertain[j].add(f)
                    else:
                        # Two similar model names from different snapshots
                        # may denote the same bucket. Their spelling alone
                        # establishes neither identity nor disjointness.
                        uncertain[idx].add(f)
                        uncertain[j].add(f)
                elif _covers(other, row, f, sources):
                    covered[idx].add(f)
                elif _covers(row, other, f, sources):
                    covered[j].add(f)
                else:
                    uncertain[j].add(f)
                    uncertain[idx].add(f)
        for domain in domains:
            in_domain[domain].add(idx)
    result = []
    for i, row in enumerate(totals):
        blocked = uncertain[i] | covered[i]
        if not blocked:
            result.append(row)
            continue
        kept = replace(row, **{f: None for f in blocked})
        if any(getattr(kept, f) is not None for f in METRICS):
            result.append(kept)
        if uncertain[i]:
            stats.partial_totals += 1
            result.append(replace(row, aggregation_status="unresolved",
                                  **{f: None for f in METRICS if f not in uncertain[i]}))
    return result


def with_session_totals(details: list[Row], totals: list[Row], stats: Stats, journal_links=()) -> list[Row]:
    """Supplement calls only in columns with no potentially overlapping measurement."""
    supplements = []
    sources = _journal_sources(journal_links, details)
    partitions = _model_partitions(totals)
    snapshots = list(_snapshot_groups(totals, stats))
    call_indices = defaultdict(set)
    for i, row in enumerate(details):
        if row.aggregation_status == "counted":
            call_indices[row.session].add(i)
            for sid, _ in _sequences(row):
                call_indices[sid].add(i)
    named = defaultdict(set)
    for snapshot, _ in snapshots:
        if model_name(snapshot.model) and snapshot.aggregation_status == "counted":
            named[snapshot.session].update(f for f in METRICS if getattr(snapshot, f) is not None)

    for total, copies in snapshots:
        if total.aggregation_status != "counted" or all(getattr(total, f) is None for f in METRICS):
            supplements.append(total)
            continue
        scope = []
        indices = {i for sid in _domains(total, sources) for i in call_indices[sid]}
        for i in indices:
            call = details[i]
            if _distinct_scopes(call, total, partitions):
                continue
            included = _scope_time(call, copies)
            if included is not False:
                scope.append((call, included))

        values, partial = {}, False
        for metric in METRICS:
            target = getattr(total, metric)
            if target is None:
                continue
            if not model_name(total.model) and metric in named[total.session]:
                values[metric] = None
                partial = True
                continue
            observations = [(call, included) for call, included in scope if getattr(call, metric) is not None]
            if not observations:
                continue
            values[metric] = None
            # Without a definite cutoff, attribution, and compatible units,
            # equal numbers alone cannot establish full coverage by the calls.
            matches = all(included is True and model_name(total.model)
                          and model_name(call.model) == model_name(total.model)
                          and _input_comparable(call, total, metric) for call, included in observations)
            if not matches or sum(getattr(call, metric) for call, _ in observations) != target:
                partial = True
        if partial:
            stats.partial_totals += 1
        supplement = replace(total, **values)
        if any(getattr(supplement, f) is not None for f in METRICS):
            supplements.append(supplement)
    return [*details, *_disjoint_totals(supplements, sources, partitions, stats)]
