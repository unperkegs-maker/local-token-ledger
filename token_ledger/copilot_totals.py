"""Reconcile measured Copilot calls with cumulative shutdown/checkpoint snapshots."""
import json
from collections import defaultdict
from dataclasses import replace

from .copilot_details import model_name, reported_models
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
    events = defaultdict(dict)
    for row in totals:
        if row.origin and row.position is not None and model_name(row.model):
            events[(row.session, row.origin, row.position)][row.model] = row
    return events


def _matching_bucket(call: Row, buckets) -> Row | None:
    """A single call can explain at most one bucket in a snapshot."""
    matches = set()
    for name in (call.model, call.response_model):
        # Prefer exact keys within this particular snapshot. Normalization
        # alone can collapse two explicitly different dated model names.
        if name in buckets:
            matches.add(name)
        elif normalized := model_name(name):
            matches.update(b for b in buckets if model_name(b) == normalized)
    return buckets[matches.pop()] if len(matches) == 1 else None


def _call_scope(calls, total, copies, partitions):
    """Keep possible overlaps, marking calls with known time and attribution."""
    buckets = partitions.get((total.session, total.origin, total.position), {total.model: total})
    siblings = defaultdict(list)
    for call in calls:
        included = _scope_time(call, copies)
        if included is False:
            continue
        bucket = _matching_bucket(call, buckets) if model_name(total.model) else None
        if included and bucket and bucket.model != total.model and reported_models(call):
            siblings[bucket].append(call)
        else:
            yield call, bool(included and bucket and bucket.model == total.model)

    # Disjointness needs a separate bucket in this event. If it cannot
    # contain all the calls attributed to it, their scope remains uncertain.
    for sibling, group in siblings.items():
        for field in METRICS:
            target = getattr(sibling, field)
            if target is None:
                continue
            observed = sum(getattr(call, field) for call in group
                           if getattr(call, field) is not None and _input_comparable(call, sibling, field))
            if observed > target:
                for call in group:
                    yield call, False
                break


def _project_total(row, covered, uncertain, stats):
    """Omit covered cells and keep disputed amounts outside the subtotal."""
    blocked = uncertain | covered
    if not blocked:
        yield row
        return
    kept = replace(row, **{f: None for f in blocked})
    if any(getattr(kept, f) is not None for f in METRICS):
        yield kept
    if uncertain:
        stats.partial_totals += 1
        yield replace(row, aggregation_status="unresolved",
                      **{f: None for f in METRICS if f not in uncertain})


def _disjoint_totals(totals: list[Row], sources, partitions, stats: Stats) -> list[Row]:
    """Compare forwarded snapshots only where their source-session scopes intersect."""
    # Distinct cumulative buckets must have been reported together. A later
    # checkpoint may use the served name for a previously requested model.
    siblings = defaultdict(set)
    for (session, _, _), buckets in partitions.items():
        for name in buckets:
            siblings[(session, name)].update(buckets.keys() - {name})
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
            if row.session == other.session and other.model in siblings[(row.session, row.model)]:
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
                        # Two names from different snapshots may denote
                        # the same bucket.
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
        result.extend(_project_total(row, covered[i], uncertain[i], stats))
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
        indices = {i for sid in _domains(total, sources) for i in call_indices[sid]}
        scope = list(_call_scope((details[i] for i in indices), total, copies, partitions))

        covered, uncertain = set(), set()
        for metric in METRICS:
            target = getattr(total, metric)
            if target is None:
                continue
            if not model_name(total.model) and metric in named[total.session]:
                uncertain.add(metric)
                continue
            observations = [(call, known) for call, known in scope if getattr(call, metric) is not None]
            if not observations:
                continue
            # Without a definite cutoff, attribution, and compatible units,
            # equal numbers alone cannot establish full coverage by the calls.
            matches = all(known and _input_comparable(call, total, metric) for call, known in observations)
            if matches and sum(getattr(call, metric) for call, _ in observations) == target:
                covered.add(metric)
            else:
                uncertain.add(metric)
        supplements.extend(_project_total(total, covered, uncertain, stats))
    return [*details, *_disjoint_totals(supplements, sources, partitions, stats)]
