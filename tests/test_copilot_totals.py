import unittest
from dataclasses import replace

from token_ledger.core import Row, Stats
from token_ledger.copilot_totals import latest_session_totals, with_session_totals


def call(key, **values):
    return Row("copilot-cli", "session", key, **({"model": "m", "input_basis": "includes_cache"} | values))


def total(key="shutdown:m", **values):
    return call(key, kind="session_total", **values)


def unresolved(row, **changes):
    return replace(row, aggregation_status="unresolved", **changes)


class CopilotTotalsTest(unittest.TestCase):
    def setUp(self):
        self.stats = Stats()

    def auto(self, calls, totals):
        return with_session_totals(calls, totals, self.stats)

    def test_prefers_raw_measured_calls_and_reports_partial_column(self):
        before = call("one", origin="journal", position=1, input_tokens=8, output_tokens=4)
        after = call("two", origin="journal", position=3, input_tokens=6)
        summary = total(origin="journal", position=2, input_tokens=10, output_tokens=4, cache_read_tokens=3)
        rows = self.auto([before, after], [summary])
        self.assertEqual(rows, [before, after, replace(summary, input_tokens=None, output_tokens=None),
                                unresolved(summary, output_tokens=None, cache_read_tokens=None)])
        self.assertEqual(self.stats.partial_totals, 1)

    def test_receipt_matches_either_model_and_leaves_independent_bucket_counted(self):
        receipt = call("usage:a", model="requested", response_model="served",
                       origin="journal", position=1, input_tokens=120, cache_read_tokens=0)
        other = total(model="other", key="shutdown:other", origin="journal", position=2, input_tokens=19)
        for name in ("requested", "served"):
            with self.subTest(name=name):
                summary = total(model=name, origin="journal", position=2,
                                input_tokens=120, cache_read_tokens=0, output_tokens=6)
                self.assertEqual(self.auto([receipt], [summary, other]),
                                 [receipt, replace(summary, input_tokens=None, cache_read_tokens=None), other])
        self.assertEqual(self.stats.partial_totals, 0)

    def test_unmatched_names_alone_do_not_prove_separate_usage(self):
        receipt = call("usage:a", model="requested", response_model="served",
                       origin="journal", position=1, input_tokens=120)
        summary = total(model="other", origin="journal", position=2, input_tokens=120)
        for detail in (receipt, replace(receipt, response_model=None)):
            self.assertEqual(self.auto([detail], [summary]), [detail, unresolved(summary)])
        self.assertEqual(self.stats.partial_totals, 2)

    def test_both_names_in_one_shutdown_do_not_assign_one_call_to_two_buckets(self):
        receipt = call("usage:a", model="requested", response_model="served",
                       origin="journal", position=1, input_tokens=120)
        requested = total(model="requested", origin="journal", position=2, input_tokens=120)
        served = replace(requested, model="served", key="shutdown:served")
        self.assertEqual(self.auto([receipt], [requested, served]),
                         [receipt, unresolved(requested), unresolved(served)])
        self.assertEqual(self.stats.partial_totals, 2)

    def test_inconsistent_requested_bucket_cannot_prove_other_bucket_independent(self):
        receipt = call("usage:a", model="requested", origin="journal", position=1, input_tokens=120)
        requested = total(model="requested", origin="journal", position=2, input_tokens=60)
        served = replace(requested, model="served", key="shutdown:served", input_tokens=120)
        self.assertEqual(self.auto([receipt], [requested, served]),
                         [receipt, unresolved(requested), unresolved(served)])
        halves = [replace(receipt, key=f"usage:{i}", input_tokens=60) for i in (1, 2)]
        self.assertEqual(self.auto(halves, [requested, served]),
                         [*halves, unresolved(requested), unresolved(served)])
        self.assertEqual(self.stats.partial_totals, 4)

    def test_successive_snapshots_under_different_names_cannot_double_a_missing_column(self):
        receipt = call("usage:a", model="requested", response_model="served",
                       origin="journal", position=1, input_tokens=120)
        first = total(model="requested", origin="journal", position=2, input_tokens=120, output_tokens=7)
        second = replace(first, model="served", key="shutdown:served", position=3)
        self.assertEqual(self.auto([receipt], [first, second]),
                         [receipt, unresolved(first, input_tokens=None), unresolved(second, input_tokens=None)])
        self.assertEqual(self.stats.partial_totals, 2)

    def test_routing_is_per_call_and_watermark_excludes_later_call(self):
        first = call("usage:a", model="auto", response_model="served-a",
                     call_ids=(("accounting_sequence", '["session", 1]'),), input_tokens=120)
        second = replace(first, key="usage:b", response_model="served-b", input_tokens=17,
                         call_ids=(("accounting_sequence", '["session", 2]'),))
        later = replace(first, key="usage:c", call_ids=(("accounting_sequence", '["session", 3]'),))
        a = total(model="served-a", origin="journal", position=4, input_tokens=120,
                  watermarks=(("session", 2),))
        b = replace(a, key="shutdown:b", model="served-b", input_tokens=17)
        self.assertEqual(self.auto([first, second, later], [a, b]), [first, second, later])
        self.assertEqual(self.stats.partial_totals, 0)

    def test_same_origin_position_outweighs_timestamp_and_post_shutdown_is_preserved(self):
        for stamp in (None, "2026-12-01T00:00:00Z"):
            with self.subTest(stamp=stamp):
                a = call("a", origin="journal", position=1, timestamp=stamp)
                b = call("b", origin="journal", position=3, timestamp=stamp, output_tokens=10)
                s = total(origin="journal", position=2, timestamp=stamp, output_tokens=17)
                self.assertEqual(self.auto([a, b], [s]), [a, b, s])
        self.assertEqual(self.stats.partial_totals, 0)

    def test_nonjournal_ties_and_missing_times_cannot_verify_overlap(self):
        for stamp in (None, "2026-12-01T00:00:00Z"):
            d = call("other", origin="database", timestamp=stamp, input_tokens=20)
            s = total(origin="journal", position=2, timestamp=stamp, input_tokens=20)
            self.assertEqual(self.auto([d], [s]), [d, unresolved(s)])
        self.assertEqual(self.stats.partial_totals, 2)

    def test_watermark_identifies_delayed_receipt_and_totals_still_fill_other_columns(self):
        ids = (("accounting_sequence", '["source", 3]'),)
        receipt = call("remote", origin="journal", position=10, input_tokens=12, call_ids=ids)
        s = total(origin="journal", position=4, input_tokens=12, output_tokens=0,
                  watermarks=(("source", 3),))
        self.assertEqual(self.auto([receipt], [s]), [receipt, replace(s, input_tokens=None)])
        later = replace(receipt, call_ids=(("accounting_sequence", '["source", 4]'),))
        self.assertEqual(self.auto([later], [s]), [later, s])
        self.assertEqual(self.stats.partial_totals, 0)

    def test_different_or_missing_model_and_uncertain_input_basis(self):
        d = call("usage:a", origin="journal", position=1, input_tokens=10, input_basis="unknown")
        s = total(origin="journal", position=2, input_tokens=10)
        other = replace(s, key="shutdown:n", model="n", input_tokens=13)
        self.assertEqual(self.auto([d], [s, other]), [d, unresolved(s), other])
        self.assertEqual(self.stats.partial_totals, 1)
        unknown = replace(d, model=None)
        self.assertEqual(self.auto([unknown], [s, other]), [unknown, unresolved(s), unresolved(other)])
        self.assertEqual(self.stats.partial_totals, 3)

    def test_unresolved_raw_call_and_metadata_only_calls_stay_visible(self):
        ambiguous = call("unresolved", input_tokens=7, aggregation_status="unresolved")
        metadata = call("metadata")
        s = total(input_tokens=10)
        self.assertEqual(self.auto([ambiguous, metadata], [s]), [ambiguous, metadata, s])
        empty = replace(s, input_tokens=None)
        self.assertEqual(self.auto([metadata], [empty]), [metadata, empty])

    def test_latest_snapshot_and_disjoint_model_totals(self):
        old = total(origin="journal", position=3, input_tokens=10)
        latest = replace(old, position=8, input_tokens=21)
        other = replace(old, key="shutdown:n", model="n", input_tokens=5)
        self.assertEqual(self.auto([], [latest, old, other, latest]), [latest, other])
        self.assertEqual(self.stats.partial_totals, 0)

    def test_conflicting_unordered_snapshots_are_unresolved(self):
        a = total(origin="first", position=2, input_tokens=10)
        b = total(origin="second", position=5, input_tokens=12)
        rows = latest_session_totals([a, b], self.stats)
        self.assertEqual(rows, [replace(a, aggregation_status="unresolved"), replace(b, aggregation_status="unresolved")])
        self.assertEqual(self.stats.partial_totals, 1)

    def test_equal_snapshot_copies_use_cutoff_from_calls_own_log(self):
        a = total(origin="first", position=2, timestamp="2026-12-01T00:00:00Z", input_tokens=10)
        b = replace(a, origin="second", position=5)
        after = call("new", origin="second", position=6, input_tokens=7)
        self.assertEqual(self.auto([after], [a, b]), [after, a])

    def test_child_receipts_in_parent_shutdown_and_unrelated_sessions(self):
        receipt = replace(call("usage:a", call_ids=(("accounting_sequence", '["child", 2]'),),
                               input_tokens=10, model="copilot/gpt-5.4", origin="child", position=14),
                          session="child")
        later = replace(receipt, key="usage:b", position=15, input_tokens=3,
                        call_ids=(("accounting_sequence", '["child", 3]'),))
        unrelated = replace(receipt, session="unrelated", key="usage:c", call_ids=(), input_tokens=4)
        parent = total(origin="parent", position=4, input_tokens=10, output_tokens=7,
                       model="gpt-5-4", watermarks=(("child", 2),))
        self.assertEqual(self.auto([receipt, later, unrelated], [parent]),
                         [receipt, later, unrelated, replace(parent, input_tokens=None)])
        self.assertEqual(self.stats.partial_totals, 0)
        unsequenced = replace(receipt, call_ids=())
        self.assertEqual(self.auto([unsequenced], [parent]),
                         [unsequenced, replace(parent, input_tokens=None), unresolved(parent, output_tokens=None)])
        self.assertEqual(self.stats.partial_totals, 1)

    def test_forwarded_source_without_watermark_may_overlap_parent(self):
        receipt = replace(call("usage:child", input_tokens=10, origin="child-log", position=14),
                          session="child")
        parent = total(origin="parent-log", position=7, input_tokens=12)
        # Coalescence can choose the source journal's copy. The forwarding
        # relationship was collected before that duplicate was eliminated.
        self.assertEqual(with_session_totals([receipt], [parent], self.stats,
                                             journal_links=[("session", "child")]), [receipt, unresolved(parent)])
        forwarded = replace(receipt, journal_session="session", origin="parent-log", position=20)
        self.assertEqual(self.auto([forwarded], [parent]), [forwarded, unresolved(parent)])
        self.assertEqual(self.stats.partial_totals, 2)
        child = replace(total(input_tokens=10), session="child")
        rows = latest_session_totals([child, parent], self.stats, [("session", "child")])
        self.assertTrue(all(r.aggregation_status == "unresolved" for r in rows))
        self.assertEqual(self.stats.partial_totals, 4)

    def test_cross_session_rollups_only_sum_nonoverlapping_amounts(self):
        child = replace(total(input_tokens=10, watermarks=(("child", 2),)), session="child")
        parent = total(input_tokens=18, output_tokens=5, watermarks=(("session", 3), ("child", 2)))
        self.assertEqual(latest_session_totals([child, parent], self.stats), [parent])
        self.assertEqual(self.stats.partial_totals, 0)
        # Parent covers only part of the child. Neither total includes the
        # other, and their overlapping input column cannot be safely summed.
        earlier_parent = replace(parent, watermarks=(("session", 3), ("child", 1)))
        rows = self.auto([], [child, earlier_parent])
        self.assertEqual([r.output_tokens for r in rows if r.aggregation_status == "counted"], [5])
        self.assertEqual([r.input_tokens for r in rows if r.aggregation_status == "unresolved"], [10, 18])
        self.assertEqual(self.stats.partial_totals, 2)

    def test_two_explicit_dated_model_buckets_in_same_shutdown(self):
        a = total(model="model-20260101", origin="journal", position=4, input_tokens=13)
        b = replace(a, model="model-20261105", key="shutdown:b", input_tokens=8)
        self.assertEqual(latest_session_totals([a, b], self.stats), [a, b])
        measured = call("usage:a", model=a.model, origin=a.origin, position=1, input_tokens=13)
        self.assertEqual(self.auto([measured], [a, b]), [measured, b])
        self.assertEqual(self.stats.partial_totals, 0)
        # Separate snapshots with alias-like spellings are less definitive.
        later = replace(b, position=8)
        undecidable = latest_session_totals([a, later], self.stats)
        self.assertTrue(all(r.aggregation_status == "unresolved" for r in undecidable))

    def test_display_model_cannot_prove_disjointness(self):
        label = call("chat:1", model="Display", origin="other", input_tokens=22)
        s = total(model="m", input_tokens=10)
        self.assertEqual(self.auto([label], [s]), [label, unresolved(s)])
        self.assertEqual(self.stats.partial_totals, 1)

    def test_anonymous_snapshot_does_not_overlap_model_subtotals(self):
        named = total(input_tokens=12)
        anon = total(model=None, input_tokens=12, cache_read_tokens=0)
        self.assertEqual(self.auto([], [named, anon]), [named, replace(anon, input_tokens=None),
                                                       unresolved(anon, cache_read_tokens=None)])
        self.assertEqual(self.stats.partial_totals, 1)
