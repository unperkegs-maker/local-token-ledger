"""Reconcile per-call evidence without treating an event time as an identity."""
import re
from collections import defaultdict
from dataclasses import dataclass, replace

from .core import METRICS, Row

# A receipt has the invocation's accounting figures. The other sources may
# supply missing measurements when a typed invocation identifier ties them.
FAMILIES = ("usage", "store", "otel", "message", "chat")
ID_TYPES = ("accounting_sequence", "usage_id", "service_request", "provider_call", "api_call")


def _family(row):
    return row.key.partition(":")[0]


def _priority(row):
    return FAMILIES.index(_family(row))


def _measured(row):
    return any(getattr(row, field) is not None for field in METRICS)


def _aliases(rows):
    ids = defaultdict(set)
    for row in rows:
        if row.kind == "call":
            for kind, value in row.call_ids:
                if kind in ID_TYPES:
                    ids[kind].add(value)
    return ids


def _linked_groups(rows):
    # Stronger receipt/service IDs disambiguate recycled apiCallIds. If one
    # shared alias points at two incompatible IDs, it cannot join the records.
    native = defaultdict(list)
    for row in rows:
        native[(row.session, row.kind, row.key)].append(row)
    groups = dict(enumerate(native.values()))
    for kind in ID_TYPES:
        matches = defaultdict(list)
        for group_id, members in groups.items():
            values = _aliases(members).get(kind, ())
            if len(values) == 1:
                matches[next(iter(values))].append(group_id)
        for group_ids in matches.values():
            if len(group_ids) < 2:
                continue
            combined = [r for i in group_ids for r in groups[i]]
            if any(len(values) != 1 for values in _aliases(combined).values()):
                continue
            # An apiCallId can recur on different receipts from one VS Code
            # turn. Its value alone cannot identify one of those receipts.
            if kind == "api_call":
                seen_streams = set()
                ambiguous = False
                for i in group_ids:
                    streams = _streams(groups[i])
                    # Different receipt envelopes remain separate even in
                    # different physical journals when only a weak ID matches.
                    if any(_family(r) == "usage" for r in groups[i]):
                        streams.add(("usage", ""))
                    if streams & seen_streams:
                        ambiguous = True
                        break
                    seen_streams.update(streams)
                models = [names for r in combined if (names := reported_models(r))]
                if ambiguous or (models and not set.intersection(*models)):
                    continue
            first, *rest = group_ids
            groups[first] = combined
            for i in rest:
                del groups[i]
    return list(groups.values())


def _coalesce(members, stats):
    if len(members) == 1:
        return members[0]
    ranked = sorted(members, key=lambda r: (_priority(r), r.origin, r.position or 0, r.key))
    first = ranked[0]
    primary = [r for r in ranked if _priority(r) == _priority(first)]
    # Only receipt metadata can place a receipt in a workspace or in time.
    # Use the actual source journal in preference to a forwarded copy.
    originals = [r for r in primary if not r.journal_session or r.journal_session == r.session]
    first = (originals or primary)[0]
    changes = {}
    for field in ("workspace", "timestamp"):
        observed = {getattr(r, field) for r in (originals or primary) if getattr(r, field) is not None}
        if len(observed) == 1:
            changes[field] = observed.pop()
        elif field == "workspace" and len(observed) > 1:
            changes[field] = None
    conflict = False
    for field in ("model", "response_model", *METRICS):
        # Model attribution belongs to the primary record; a selected model
        # from a lower-priority UI record cannot identify the receipt's model.
        sources = ranked if field in METRICS else primary
        measured = [r for r in sources if getattr(r, field) is not None]
        if not measured:
            continue
        values = {getattr(r, field) for r in measured}
        conflict |= len(values) > 1
        best = [r for r in measured if _priority(r) == _priority(measured[0])]
        strongest = {getattr(r, field) for r in best}
        changes[field] = strongest.pop() if len(strongest) == 1 else None
        if field == "input_tokens":
            bases = {r.input_basis for r in best}
            changes["input_basis"] = bases.pop() if len(bases) == 1 else "unknown"
    if conflict:
        stats.conflicting_records += 1
    ids = _aliases(ranked)
    return replace(first, **changes, call_ids=tuple(sorted((k, v) for k, values in ids.items() for v in values)))


def model_name(model):
    if not model:
        return None
    name = model.lower().removeprefix("copilot/")
    if name in {"auto", "copilot-auto", "unknown", "default"}:
        return None
    # An editor label may qualify the same model with a date or vendor.
    name = name.rsplit("/", 1)[-1]
    name = re.sub(r"[-@](?:\d{4}-\d{2}-\d{2}|\d{8}|latest)$", "", name)
    return name.replace(".", "-")


def reported_models(row):
    # Selected models carried across events and UI labels are not evidence
    # of which model handled a particular call.
    if _family(row) in {"usage", "store", "shutdown"} or row.reported_message_model:
        return {name for raw in (row.model, row.response_model) if (name := model_name(raw))}
    return set()


def _streams(members):
    return {(_family(r), r.origin) for r in members}


@dataclass
class Evidence:
    row: Row
    streams: set[tuple[str, str]]
    ids: dict[str, set[str]]


def _distinct(one, other):
    shared = one.ids.keys() & other.ids.keys()
    equal = {k for k in shared if one.ids[k] & other.ids[k]}
    different = shared - equal
    # A contested strong alias prevented a match. Conflicting evidence cannot
    # be used as proof of two calls, even if another identifier differs.
    if equal - {"api_call"}:
        return False
    if different:
        return True
    if equal:
        return False
    # A request and its response can have different model names. Only
    # separate records within one stream establish independence without IDs.
    return bool(one.streams & other.streams)


def _related_sessions(rows):
    # A forwarded receipt identifies both the session that incurred the usage
    # and the journal that carried it. Compare their stores even if the local
    # store/message row uses the parent session ID.
    parent = {}

    def root(session):
        while session in parent:
            session = parent[session]
        return session

    for row in rows:
        if row.journal_session:
            source, journal = root(row.session), root(row.journal_session)
            if source != journal:
                parent[source] = journal
    groups = defaultdict(list)
    for row in rows:
        groups[root(row.session)].append(row)
    return groups.values()


def _select_independent(candidates, stats):
    candidates.sort(key=lambda c: (not _measured(c.row), _priority(c.row), c.row.origin, c.row.key))
    counted = []
    missing = defaultdict(set)
    by_id = defaultdict(set)
    stream_counts = defaultdict(int)
    for candidate in candidates:
        # Focus comparisons on the narrowest comparable ID namespace. An
        # identical alias in ANY namespace must still be checked for conflicts.
        aliases = candidate.ids
        hits = {i for k, values in aliases.items() for v in values for i in by_id[k, v]}
        if any(stream_counts[s] == len(counted) for s in candidate.streams):
            possible = hits
        elif aliases:
            sparse = min(aliases, key=lambda k: len(missing[k]))
            possible = missing[sparse] | hits
        else:
            possible = range(len(counted))
        if all(_distinct(candidate, counted[i]) for i in possible):
            i = len(counted)
            counted.append(candidate)
            for stream in candidate.streams:
                stream_counts[stream] += 1
            for kind in ID_TYPES:
                values = aliases.get(kind, ())
                if not values:
                    missing[kind].add(i)
                for value in values:
                    by_id[kind, value].add(i)
            yield candidate.row
        else:
            stats.unresolved_details += 1
            yield replace(candidate.row, aggregation_status="unresolved")


def reconcile_details(rows, stats):
    eligible = []
    withheld = []
    for row in rows:
        if row.aggregation_status == "unresolved":
            withheld.append(row)
        else:
            eligible.append(row)
    # A mixed VS Code snapshot can already be known to overlap diagnostics
    # from the same UI request. Keep its raw figures for inspection only.
    for row in dict.fromkeys(withheld):
        stats.unresolved_details += 1
        yield row
    for related in _related_sessions(eligible):
        candidates = [Evidence(_coalesce(members, stats), _streams(members), _aliases(members))
                      for members in _linked_groups(related)]
        yield from _select_independent(candidates, stats)
