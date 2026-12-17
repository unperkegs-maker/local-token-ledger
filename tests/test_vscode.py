import json
import tempfile
import unittest
from pathlib import Path

from token_ledger import vscode
from token_ledger.core import Row, Stats
from token_ledger.reconcile import select_rows


class VSCodeChatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "User"
        self.stats = Stats()

    def journal(self, storage, session, entries, *, uri=None, filename=None):
        folder = self.root / "workspaceStorage" / storage
        chat = folder / "chatSessions"
        chat.mkdir(parents=True, exist_ok=True)
        if uri is not None:
            (folder / "workspace.json").write_text(json.dumps({"folder": uri}), encoding="utf-8")
        path = chat / (filename or f"{session}.jsonl")
        items = [{"kind": 0, "v": {"sessionId": session, "requests": []}}, *entries]
        path.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")
        return path

    def test_journal_keeps_only_usage_and_applies_splices_and_deletes(self):
        request = {"requestId": "r", "timestamp": 1735689600000, "result": {"metadata": {
            "resolvedModel": "M", "toolCallRounds": [{"arguments": "PRIVATE ARGUMENTS"}]}},
            "message": {"text": "PRIVATE QUESTION"}, "response": ["PRIVATE ANSWER"]}
        entries = [
            {"kind": 2, "k": ["requests"], "v": [request, {"requestId": "removed", "promptTokens": 91}]},
            {"kind": 1, "k": ["requests", 0, "result", "metadata", "promptTokens"], "v": 10},
            {"kind": 1, "k": ["requests", 0, "result", "metadata", "cachedTokens"], "v": 0},
            {"kind": 1, "k": ["requests", 0, "result", "metadata", "outputTokens"], "v": 3},
            {"kind": 3, "k": ["requests", 0, "result", "metadata", "outputTokens"]},
            {"kind": 2, "k": ["requests"], "i": 1},
            {"kind": 1, "k": ["requests", 0, "message", "text"], "v": "PRIVATE PATCH"},
        ]
        path = self.journal("storage1", "s", entries, uri="file:///one/repo")
        self.assertNotIn("PRIVATE", repr(vscode._session(path, self.stats)))
        row, = vscode.parse(path, self.stats)
        self.assertEqual((row.kind, row.model, row.input_tokens, row.cache_read_tokens), ("call", "M", 10, 0))
        self.assertIsNone(row.output_tokens)
        self.assertIsNone(row.cache_write_tokens)
        self.assertTrue(row.timestamp.startswith("2025-01-01"))
        self.assertEqual(row.workspace, "file:///one/repo")

    def test_model_totals_and_json_journal_mirrors(self):
        request = {"requestId": "r", "promptTokens": 1000, "completionTokens": 17, "modelTotals": [
            {"model": "A", "inputTokens": 20, "cachedTokens": 8, "outputTokens": 12},
            {"model": "B", "outputTokens": 5}]}
        path = self.journal("storageA", "s", [{"kind": 2, "v": [request]}])
        path.with_suffix(".json").write_text(json.dumps({"sessionId": "s", "requests": [
            {"requestId": "r", "promptTokens": 900, "completionTokens": 10}]}), encoding="utf-8")
        rows = list(vscode.parse(self.root, self.stats))
        self.assertEqual([(r.kind, r.model, r.input_tokens, r.output_tokens) for r in rows],
                         [("request_total", "A", 20, 12), ("request_total", "B", None, 5)])
        self.assertEqual(rows[0].cache_read_tokens, 8)
        self.assertIsNone(rows[1].cache_read_tokens)
        self.assertTrue(rows[0].workspace.startswith("vscode-storage:"))
        self.assertEqual(rows, list(vscode.parse_many([path.with_suffix(".json"), path], self.stats)))

    def test_legacy_json_preserves_disjoint_turn_and_last_call_counters(self):
        request = {"requestId": "r", "modelId": "copilot/auto", "promptTokens": 48, "completionTokens": 8,
                   "result": {"metadata": {"promptTokens": 48, "outputTokens": 2}}}
        chat = self.root / "globalStorage" / "emptyWindowChatSessions"
        chat.mkdir(parents=True)
        path = chat / "s.json"
        path.write_text(json.dumps({"requests": [request], "creationDate": 1735689600000}), encoding="utf-8")
        rollup, call = vscode.parse(self.root, self.stats)
        self.assertEqual((rollup.kind, rollup.input_tokens, rollup.output_tokens), ("request_total", None, 8))
        self.assertEqual((call.kind, call.input_tokens, call.output_tokens), ("call", 48, None))
        self.assertIsNone(call.model)
        self.assertIsNone(rollup.workspace)
        self.assertIsNone(call.timestamp)

    def test_equal_workspace_basenames_and_missing_measurements(self):
        request = {"requestId": "same", "promptTokens": "50", "completionTokens": None,
                   "message": "private", "result": {"metadata": {"outputTokens": -1}}}
        for directory in ["first", "second"]:
            self.journal(directory, directory, [{"kind": 2, "v": [request]}], uri=f"file:///{directory}/repo")
        rows = list(vscode.parse(self.root, self.stats))
        self.assertEqual({r.workspace for r in rows}, {"file:///first/repo", "file:///second/repo"})
        self.assertTrue(all(r.input_tokens is None and r.output_tokens is None for r in rows))
        self.assertNotIn("private", repr(rows))

    def test_user_and_narrower_storage_roots(self):
        first = self.journal("first", "s1", [{"kind": 2, "v": [{"requestId": "r", "promptTokens": 1}]}])
        self.journal("second", "s2", [{"kind": 2, "v": [{"requestId": "r", "promptTokens": 2}]}])
        scopes = ((self.root, [1, 2]), (self.root / "workspaceStorage", [1, 2]),
                  (first.parent.parent, [1]), (first.parent, [1]), (first, [1]))
        for scope, measurements in scopes:
            with self.subTest(scope=scope):
                self.assertEqual([r.input_tokens for r in vscode.parse(scope, self.stats)], measurements)

    def test_no_session_id_reused_in_another_directory(self):
        roots = []
        for directory in ("a/repo", "b/repo"):
            folder = self.root / directory
            folder.mkdir(parents=True)
            path = folder / "session.json"
            path.write_text(json.dumps({"requests": [{"requestId": "r", "promptTokens": 1}]}), encoding="utf-8")
            roots.append(path)
        rows = list(vscode.parse_many(roots, self.stats))
        self.assertEqual(len({r.session for r in rows}), 2)

    def test_opaque_workspace_scoped_to_storage_path(self):
        roots = []
        base = self.root
        for profile in ("one", "two"):
            self.root = base / profile / "User"
            roots.append(self.journal("same-hash", profile, [{"kind": 2, "v": [{"requestId": "r", "promptTokens": 2}]}]))
        workspaces = {r.workspace for r in vscode.parse_many(roots, self.stats)}
        self.assertEqual(len(workspaces), 2)
        self.assertTrue(all(value.startswith("vscode-storage:") for value in workspaces))

    def test_equal_rank_mirrors_with_conflicting_values(self):
        paths = []
        for folder, reported in [("first", 15), ("second", 28)]:
            paths.append(self.journal(folder, "same-session", [
                {"kind": 2, "v": [{"requestId": "r", "promptTokens": reported}]}
            ]))
        row, = select_rows(vscode.parse_many(paths, self.stats), "auto", self.stats)
        self.assertIsNone(row.input_tokens)
        self.assertIsNone(row.workspace)
        self.assertEqual(self.stats.conflicting_records, 1)

    def test_only_own_latest_diagnostic_may_carry_invocation_ids(self):
        diag = {"apiCallId": "api", "providerCallId": "github", "serviceRequestId": "service",
                "cacheWriteTokens": 3}
        requests = [
            {"requestId": "ui-own", "modelId": "parent-model", "latestModelCall": diag},
            {"requestId": "ui-mixed", "promptTokens": 52, "latestModelCall": diag},
            {"requestId": "ui-rollup", "completionTokens": 9, "latestModelCall": diag},
            {"requestId": "ui-model", "modelTotals": [{"inputTokens": 100}], "latestModelCall": diag},
        ]
        path = self.journal("ws", "session", [{"kind": 2, "v": requests}])
        own, *others = vscode.parse(path, self.stats)
        self.assertEqual(own.call_ids, (("service_request", "service"), ("provider_call", "github"),
                                       ("api_call", "api")))
        self.assertEqual(own.cache_write_tokens, 3)
        self.assertIsNone(own.model)
        self.assertTrue(all(row.call_ids == () for row in others))
        self.assertTrue(all(row.origin == str(path.resolve()) for row in [own, *others]))

    def test_mixed_diagnostics_require_verified_parent_identity(self):
        cases = [
            ("missing", {}, {}),
            ("ui-id-only", {}, {"serviceRequestId": "ui-id-only"}),
            ("different-namespaces", {"serviceRequestId": "x"}, {"providerCallId": "x"}),
            ("reused-completion-id", {"apiCallId": "x"}, {"apiCallId": "x"}),
            ("contradiction", {"serviceRequestId": "x", "providerCallId": "a"},
             {"serviceRequestId": "x", "providerCallId": "b"}),
        ]
        for name, parent_ids, latest_ids in cases:
            with self.subTest(case=name):
                request = {
                    "requestId": name, "modelId": "parent", "promptTokens": 19,
                    "result": {"metadata": {"cachedTokens": 0, **parent_ids}},
                    "latestModelCall": {"outputTokens": 0, "cacheWriteTokens": 6, **latest_ids},
                }
                path = self.journal("ws", name, [{"kind": 2, "v": [request]}])
                stats = Stats()
                rows = select_rows(vscode.parse(path, stats), "auto", stats)
                self.assertEqual(len(rows), 2)
                parent, = [r for r in rows if r.aggregation_status == "counted"]
                diagnostic, = [r for r in rows if r.aggregation_status == "unresolved"]
                self.assertEqual((parent.input_tokens, parent.output_tokens, parent.cache_read_tokens,
                                  parent.cache_write_tokens), (19, None, 0, None))
                self.assertEqual((diagnostic.model, diagnostic.input_tokens, diagnostic.output_tokens,
                                  diagnostic.cache_write_tokens), (None, None, 0, 6))
                self.assertEqual(stats.unresolved_details, 1)

    def test_matching_invocation_fills_only_missing_counters_in_legacy_json(self):
        chat = self.root / "globalStorage" / "emptyWindowChatSessions"
        chat.mkdir(parents=True)
        path = chat / "s.json"
        request = {"requestId": "ui", "promptTokens": 51, "result": {"usage": {
            "providerCallId": "parent", "cacheWriteTokens": 0}},
            "latestModelCall": {"providerCallId": "parent", "outputTokens": 8,
                                "cacheWriteTokens": 9, "inputTokens": 42, "cacheReadTokens": 0}}
        path.write_text(json.dumps({"sessionId": "s", "requests": [request]}), encoding="utf-8")
        row, = select_rows(vscode.parse(path, self.stats), "details", self.stats)
        self.assertEqual((row.input_tokens, row.output_tokens, row.cache_read_tokens,
                          row.cache_write_tokens, row.aggregation_status), (51, 8, 0, 0, "counted"))
        self.assertEqual(self.stats.unresolved_details, 0)

    def test_independent_call_survives_journal_patches_and_receipt_dedup(self):
        request = {"requestId": "ui", "modelId": "parent", "serviceRequestId": "p", "promptTokens": 31}
        path = self.journal("ws", "s", [
            {"kind": 2, "v": [request]},
            {"kind": 1, "k": ["requests", 0, "latestModelCall"],
             "v": {"serviceRequestId": "p", "outputTokens": 17}},
            {"kind": 1, "k": ["requests", 0, "latestModelCall", "serviceRequestId"], "v": "child"},
            {"kind": 1, "k": ["requests", 0, "latestModelCall", "cacheWriteTokens"], "v": 0},
        ])
        receipt = Row("copilot-cli", "s", "usage:1", call_ids=(("service_request", "child"),),
                      input_tokens=5, output_tokens=17, model="child")
        for extra in ([], [receipt]):
            with self.subTest(with_receipt=bool(extra)):
                rows = select_rows([*vscode.parse(path, self.stats), *extra], "auto", self.stats)
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(r.aggregation_status == "counted" for r in rows))
                parent, = [r for r in rows if r.model == "parent"]
                other, = [r for r in rows if r.model != "parent"]
                self.assertEqual((parent.input_tokens, parent.output_tokens, parent.cache_write_tokens),
                                 (31, None, None))
                self.assertEqual((other.output_tokens, other.cache_write_tokens), (17, 0))
                self.assertEqual(other.input_tokens, 5 if extra else None)

    def test_turn_output_can_include_a_different_model_call(self):
        path = self.journal("ws", "s", [{"kind": 2, "v": [{
            "requestId": "ui", "promptTokens": 31, "completionTokens": 21,
            "serviceRequestId": "parent",
            "latestModelCall": {"serviceRequestId": "child", "outputTokens": 7, "cacheWriteTokens": 5},
        }]}])
        rows = select_rows(vscode.parse(path, self.stats), "auto", self.stats)
        self.assertCountEqual(
            [(r.aggregation_status, r.kind, r.input_tokens, r.output_tokens, r.cache_write_tokens) for r in rows],
            [("counted", "request_total", None, 21, None), ("counted", "call", 31, None, None),
             ("unresolved", "call", None, 7, 5)],
        )

    def test_same_call_diagnostic_and_receipt_do_not_reintroduce_turn_output(self):
        request = {"requestId": "ui", "promptTokens": 31, "completionTokens": 21,
                   "serviceRequestId": "p", "latestModelCall": {
                       "serviceRequestId": "p", "outputTokens": 7, "cacheWriteTokens": 5}}
        path = self.journal("ws", "s", [{"kind": 2, "v": [request]}])
        rows = list(vscode.parse(path, self.stats))
        call, = [r for r in rows if r.kind == "call"]
        self.assertEqual((call.output_tokens, call.cache_write_tokens), (None, 5))
        receipt = Row("copilot-cli", "s", "usage:1", call_ids=(("service_request", "p"),),
                      output_tokens=7, input_tokens=31, cache_write_tokens=5)
        selected = select_rows([*rows, receipt], "auto", self.stats)
        self.assertEqual([r.output_tokens for r in selected if r.aggregation_status == "counted"], [7])
        self.assertTrue(any(r.output_tokens == 21 and r.aggregation_status == "unresolved" for r in selected))

    def test_duplicate_snapshots_cannot_fill_missing_with_conflicting_diagnostics(self):
        paths = []
        for folder, value in (("one", 13), ("two", 15)):
            request = {"requestId": "ui", "promptTokens": 61, "serviceRequestId": "same",
                       "latestModelCall": {"serviceRequestId": "same", "outputTokens": value}}
            paths.append(self.journal(folder, "s", [{"kind": 2, "v": [request]}], uri="file:///work"))
        row, = select_rows(vscode.parse_many(paths, self.stats), "auto", self.stats)
        self.assertEqual((row.input_tokens, row.output_tokens), (61, None))
        self.assertEqual(self.stats.conflicting_records, 1)

    def test_idless_requests_do_not_match_by_index_in_different_files(self):
        paths = [self.journal(folder, "shared", [{"kind": 2, "v": [{"promptTokens": 1}]}])
                 for folder in ("left", "right")]
        rows = list(vscode.parse_many(paths, self.stats))
        self.assertEqual(len({r.key for r in rows}), 2)
        self.assertEqual(len({r.origin for r in rows}), 2)

    def test_identified_latest_calls_survive_other_snapshots_of_same_request(self):
        def diagnostic(service, tokens):
            return {"requestId": "ui", "latestModelCall": {"serviceRequestId": service, "outputTokens": tokens}}

        new = self.journal("workspace", "s", [{"kind": 2, "v": [diagnostic("service-b", 5)]}])
        old = new.with_suffix(".json")
        old.write_text(json.dumps({"sessionId": "s", "requests": [diagnostic("service-a", 3)]}), encoding="utf-8")
        mirror = self.journal("copy", "s", [{"kind": 2, "v": [diagnostic("service-b", 5)]}])
        total = self.journal("totals", "s", [{"kind": 2, "v": [{"requestId": "ui", "modelTotals": [
            {"model": "M", "outputTokens": 12}]}]}])
        receipt = Row("copilot-cli", "s", "usage:r", input_tokens=10, output_tokens=5,
                      call_ids=(("service_request", "service-b"),), origin="usage-log")
        evidence = list(vscode.parse_many([new, old, total, mirror], self.stats))
        selected = select_rows([*evidence, receipt], "details", self.stats)
        counted = [r for r in selected if r.aggregation_status == "counted"]
        self.assertEqual(sorted(r.output_tokens for r in counted), [3, 5])
        self.assertEqual([r.input_tokens for r in counted if r.input_tokens is not None], [10])
        self.assertEqual([(r.kind, r.output_tokens) for r in selected if r.aggregation_status == "unresolved"],
                         [("request_total", 12)])
