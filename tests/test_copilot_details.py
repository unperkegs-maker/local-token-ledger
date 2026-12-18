import unittest
from dataclasses import replace

from token_ledger.core import Row, Stats
from token_ledger.reconcile import select_rows


def call(key, ids=(), **changes):
    return Row("copilot-cli", "session", key, call_ids=ids, **changes)


class CopilotCallIdentityTests(unittest.TestCase):
    def read(self, *raw):
        self.stats = Stats()
        return select_rows(raw, "details", self.stats)

    def test_receipt_wins_on_verified_match_and_missing_fields_can_be_filled(self):
        receipt = call("usage:1", (("service_request", "abc"),), origin="events", position=3,
                       timestamp="2026-09-01T01:00:00Z", workspace="/a/project",
                       model="m", input_tokens=18, cache_read_tokens=0, input_basis="includes_cache")
        store = call("store:1", (("service_request", "abc"),), origin="store",
                     timestamp="2026-09-01T02:00:00Z", workspace="/b/project",
                     model="m", input_tokens=20, output_tokens=8, cache_read_tokens=12)
        row, = self.read(store, receipt)
        self.assertEqual((row.key, row.workspace, row.timestamp, row.aggregation_status),
                         ("usage:1", "/a/project", "2026-09-01T01:00:00.000000Z", "counted"))
        self.assertEqual((row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens),
                         (18, 8, 0, None))

    def test_alternative_id_namespace_and_ui_model_label_are_not_call_evidence(self):
        receipt = call("usage:1", (("service_request", "x"),), input_tokens=5, model="gpt-5")
        alternative = call("chat:1", (("api_call", "x"),), input_tokens=5, model="Fast model")
        rows = self.read(receipt, alternative)
        self.assertEqual({r.key: r.aggregation_status for r in rows},
                         {"usage:1": "counted", "chat:1": "unresolved"})
        self.assertEqual(self.stats.unresolved_details, 1)

    def test_response_model_is_compatible_with_store_but_does_not_identify_a_call(self):
        ids = (("api_call", "a"),)
        receipt = call("usage:a", ids, model="requested", response_model="served", input_tokens=120)
        store = call("store:1", ids, model="served", input_tokens=120, output_tokens=4)
        merged, = self.read(receipt, store)
        self.assertEqual((merged.model, merged.response_model, merged.input_tokens, merged.output_tokens),
                         ("requested", "served", 120, 4))
        ambiguous = replace(store, call_ids=())
        self.assertEqual(self.read(receipt, ambiguous),
                         [replace(ambiguous, aggregation_status="unresolved"), receipt])
        other = replace(store, call_ids=(("api_call", "b"),))
        self.assertEqual(self.read(receipt, other), [other, receipt])

    def test_response_model_survives_deduplication_of_partial_receipts(self):
        first = call("usage:a", (("usage_id", "1"),), model="requested", input_tokens=120)
        richer = replace(first, key="usage:b", response_model="served")
        merged, = self.read(first, richer)
        self.assertEqual((merged.model, merged.response_model), ("requested", "served"))
        self.assertEqual(self.stats.conflicting_records, 0)

    def test_explicit_and_selected_message_names_alone_do_not_prove_independence(self):
        receipt = call("usage:1", input_tokens=12, model="model-a")
        for reported in (True, False):
            message = call("message:x", output_tokens=2, model="model-b", reported_message_model=reported)
            self.assertEqual(self.read(receipt, message),
                             [replace(message, aggregation_status="unresolved"), receipt])
            self.assertEqual(self.stats.unresolved_details, 1)

    def test_ambiguous_shared_api_id_cannot_bridge_separate_receipts(self):
        a = call("usage:1", (("api_call", "shared"), ("service_request", "first")), input_tokens=5)
        b = call("usage:2", (("api_call", "shared"), ("service_request", "second")), input_tokens=6)
        msg = call("message:b", (("api_call", "shared"),), output_tokens=7)
        rows = self.read(a, b, msg)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r.input_tokens for r in rows if r.aggregation_status == "counted"], [5, 6])
        self.assertEqual(self.stats.unresolved_details, 1)
        # Without the two strong IDs the same recycled apiCallId proves neither
        # one call nor two. Retain both source observations and report partial.
        rows = self.read(replace(a, call_ids=msg.call_ids), replace(b, call_ids=msg.call_ids))
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(r.aggregation_status for r in rows), ["counted", "unresolved"])

    def test_contradictory_shared_strong_ids_are_not_counted_twice(self):
        a = call("usage:1", (("service_request", "shared"), ("provider_call", "p1")), input_tokens=2)
        b = call("store:2", (("service_request", "shared"), ("provider_call", "p2")), input_tokens=3)
        rows = self.read(b, a)
        self.assertEqual([r.input_tokens for r in rows if r.aggregation_status == "counted"], [2])
        self.assertEqual(self.stats.unresolved_details, 1)

    def test_forwarded_receipt_can_match_a_parent_store_call(self):
        ids = (("service_request", "x"), ("accounting_sequence", '["child", 1]'))
        receipt = replace(call("usage:e", ids, input_tokens=5), session="child",
                          journal_session="parent", origin="parent/events.jsonl")
        own = replace(receipt, key="usage:child", origin="child/events.jsonl",
                      journal_session="", workspace="/child")
        store = replace(call("store:1", (("service_request", "x"),), output_tokens=2), session="parent")
        other = replace(store, session="independent", output_tokens=10)
        rows = self.read(receipt, own, store, other)
        self.assertEqual([(r.session, r.workspace, r.input_tokens, r.output_tokens) for r in rows],
                         [("child", "/child", 5, 2), ("independent", None, None, 10)])

    def test_independent_anonymous_rows_same_stream_but_unproven_copy_is_visible(self):
        a = call("usage:line-a-1", origin="a", position=1, input_tokens=9)
        b = replace(a, key="usage:line-a-2", position=2)
        other = replace(a, key="usage:line-b-1", origin="b")
        rows = self.read(other, a, b)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(r.input_tokens for r in rows if r.aggregation_status == "counted"), 18)
        self.assertEqual(self.stats.unresolved_details, 1)
