import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from token_ledger.copilot_cli import parse
from token_ledger.core import Stats


def event(kind, data, ts=None, **extra):
    return {"type": kind, "timestamp": ts, "data": data, **extra}


def shutdown(usage, ts=None):
    return event("session.shutdown", {"modelMetrics": {
        model: {"usage": counts} for model, counts in usage.items()
    }}, ts)


class CopilotCliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.stats = Stats()

    def journal(self, session, records, metadata=None):
        folder = self.root / "session-state" / session
        folder.mkdir(parents=True)
        if metadata:
            (folder / "workspace.yaml").write_text(metadata, encoding="utf-8")
        path = folder / "events.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def usage_db(self):
        path = self.root / "session-store.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE sessions (id text, cwd text);
            INSERT INTO sessions VALUES ('ses', '/old/same');
            CREATE TABLE assistant_usage_events (
                id INTEGER PRIMARY KEY, session_id text, model text,
                input_tokens integer, cache_read_tokens integer, output_tokens integer,
                created_at text, private_text text
            );
            INSERT INTO assistant_usage_events VALUES
                (1, 'ses', 'm', 12, 0, 6, '2026-07-21 04:22:01', 'secret text');
        """)
        db.close()
        return path

    def test_per_call_preserves_zeros_and_missing(self):
        path = self.journal("s", [
            event("session.start", {"sessionId": "real-id", "context": {"cwd": "/project/same"}}),
            event("session.model_change", {"newModel": "m"}),
            event("assistant.message", {"messageId": "msg", "outputTokens": 0, "content": "private",
                                        "toolRequests": [{"arguments": "hidden"}]}),
            event("user.message", {"content": "private"}),
            event("assistant.message", {"messageId": "next", "outputTokens": -1}),
        ])
        first, second = parse(path, self.stats)
        self.assertEqual(first.session, "real-id")
        self.assertEqual(first.workspace, "/project/same")
        self.assertEqual(first.model, "m")
        self.assertEqual(first.output_tokens, 0)
        self.assertIsNone(first.input_tokens)
        self.assertIsNone(second.output_tokens)
        self.assertIsNone(second.timestamp)
        self.assertNotIn("private", repr(first))
        self.assertNotIn("hidden", repr(first))

    def test_separate_shutdown_snapshots_per_model(self):
        self.journal("s", [
            shutdown({"m": {"inputTokens": 100, "outputTokens": 8}}),
            event("assistant.message", {"model": "m", "outputTokens": 9, "messageId": "id"}),
            shutdown({"m": {"inputTokens": 120, "cacheReadTokens": 0},
                      "n": {"inputTokens": 5, "cacheWriteTokens": 2}}),
        ], metadata="client_name: vscode-agent-host\ncwd: '/a/same'\n")
        call, first, second = parse(self.root, self.stats)
        self.assertEqual(call.kind, "call")
        self.assertEqual(call.workspace, "/a/same")
        self.assertEqual(call.source, "vscode-copilot")
        self.assertEqual((first.kind, first.input_tokens, first.cache_read_tokens, first.output_tokens),
                         ("session_total", 120, 0, None))
        self.assertEqual(first.input_basis, "includes_cache")
        self.assertEqual((second.model, second.input_tokens, second.cache_write_tokens), ("n", 5, 2))

    def test_sqlite_optional_columns_and_journal_overlap(self):
        dbpath = self.usage_db()
        before = dbpath.read_bytes()
        self.journal("ses", [
            event("assistant.message", {"messageId": "msg", "model": "m", "outputTokens": 6}),
            shutdown({"m": {"inputTokens": 12, "outputTokens": 6}}),
        ], metadata='cwd: "/project/same"\n')
        rows = list(parse(self.root / "session-state", self.stats))
        self.assertEqual(len(rows), 3)
        self.assertEqual({row.key.partition(":")[0] for row in rows}, {"message", "store", "shutdown"})
        call = next(row for row in rows if row.key.startswith("store:"))
        self.assertEqual(call.origin, str(dbpath.resolve()))
        self.assertEqual(call.call_ids, ())
        self.assertEqual(call.workspace, "/project/same")
        self.assertEqual(call.output_tokens, 6)
        self.assertEqual(call.timestamp, "2026-07-21T04:22:01Z")
        self.assertEqual(call.input_tokens, 12)
        self.assertIsNone(call.cache_write_tokens)
        self.assertNotIn("secret text", repr(call))
        self.assertEqual(before, dbpath.read_bytes())
        self.assertEqual([f.name for f in dbpath.parent.glob("*.db-*")], [])

    def test_usage_record_uses_nested_usage_event_time_and_active_leg_only(self):
        stamp = "2026-10-02T11:00:00+09:00"
        details = {"model": "reported", "inputTokens": 100, "outputTokens": 8,
                   "cacheReadTokens": 0, "cacheWriteTokens": 15, "serviceRequestId": "service",
                   "providerCallId": "provider", "apiCallId": "response",
                   "accounting": {"sourceSessionId": "s", "sequence": 1, "usageId": "receipt"}}
        path = self.journal("a", [
            event("session.start", {"sessionId": "s", "context": {"cwd": "/one/project"},
                                    "selectedModel": "ignored"}),
            event("session.usage_record", {"usage": details, "model": "wrong",
                                           "content": "SECRET", "inputTokens": 999}, stamp, id="record"),
            event("session.resume", {"context": {"cwd": "/two/project"}}),
            event("session.usage-record", {"usage": {"outputTokens": 0}}, stamp),
            event("session.resume", {}),
            event("session.usage_record", {"usage": {"cacheDetailsReported": False,
                                                     "cacheReadTokens": 0}}, stamp),
        ], metadata="cwd: /stale/project\n")
        first, second, third = parse(path, self.stats)
        self.assertEqual((first.kind, first.model, first.input_tokens, first.output_tokens,
                          first.cache_read_tokens, first.cache_write_tokens, first.input_basis),
                         ("call", "reported", 100, 8, 0, 15, "includes_cache"))
        self.assertEqual((first.session, first.workspace, first.timestamp), ("s", "/one/project", stamp))
        self.assertEqual((first.origin, first.position), (str(path.resolve()), 2))
        self.assertEqual(dict(first.call_ids), {"api_call": "response", "service_request": "service",
                         "provider_call": "provider", "usage_id": "receipt",
                         "accounting_sequence": json.dumps(["s", 1])})
        self.assertNotIn("SECRET", repr(first))
        self.assertEqual(second.workspace, "/two/project")
        self.assertIsNone(second.model)
        self.assertEqual(second.output_tokens, 0)
        self.assertIsNone(second.input_tokens)
        self.assertIsNone(third.workspace)
        self.assertIsNone(third.cache_read_tokens)
        self.assertNotEqual(second.key, third.key)

    def test_receipts_without_ids_use_physical_record_not_time(self):
        stamp = "2026-07-01T00:00:00Z"
        receipt = event("session.usage_record", {"usage": {"outputTokens": 1}}, stamp)
        paths = [self.journal(name, [receipt, receipt], metadata="cwd: /unproven/project\n")
                 for name in ("mirror", "original")]
        rows = [row for path in paths for row in parse(path, self.stats)]
        self.assertEqual(len({row.key for row in rows}), 4)
        self.assertTrue(all(row.workspace is None and not row.call_ids for row in rows))

    def test_reused_api_response_id_is_not_a_receipt_primary_key(self):
        path = self.journal("s", [
            event("session.usage_record", {"usage": {
                "apiCallId": "shared", "serviceRequestId": native_id, "outputTokens": n
            }}, id=f"event-{native_id}") for n, native_id in [(1, "a"), (2, "b")]
        ])
        first, second = parse(path, self.stats)
        self.assertNotEqual(first.key, second.key)
        self.assertEqual(dict(first.call_ids)["api_call"], dict(second.call_ids)["api_call"])
        self.assertNotEqual(dict(first.call_ids)["service_request"], dict(second.call_ids)["service_request"])

    def test_snapshot_carries_physical_cutoff_and_valid_watermarks(self):
        total = shutdown({"m": {"inputTokens": 12}})
        total["data"]["usageAccountingWatermarks"] = {"child": 0, "s": 4, "bad": -1, "flag": True}
        path = self.journal("s", [
            event("session.start", {"sessionId": "parent", "context": {"cwd": "/parent/project"}}),
            total,
            event("session.usage_record", {"usage": {"model": "m", "outputTokens": 9,
                  "accounting": {"sourceSessionId": "original", "sequence": 0}}}),
        ])
        later, snapshot = parse(path, self.stats)
        self.assertEqual((snapshot.origin, snapshot.position), (str(path.resolve()), 2))
        self.assertEqual(snapshot.watermarks, (("child", 0), ("s", 4)))
        self.assertEqual((later.position, later.session, later.output_tokens), (3, "original", 9))
        self.assertEqual(later.journal_session, "parent")
        self.assertIn(("accounting_sequence", json.dumps(["original", 0])), later.call_ids)
        self.assertIsNone(later.workspace)

    def test_provider_snapshots_are_alternatives_to_model_metrics(self):
        path = self.journal("s", [
            event("session.usage_checkpoint", {"providerModelMetrics": [
                {"modelId": "m", "metrics": {"usage": {"inputTokens": 20}}},
                {"modelId": "duplicate", "metrics": {"usage": {"inputTokens": 10}}},
                {"modelId": "duplicate", "metrics": {"usage": {"inputTokens": 10}}},
            ]}),
            event("session.shutdown", {
                "modelMetrics": {"m": {"usage": {"inputTokens": 30}}},
                "providerModelMetrics": [{"modelId": "m", "metrics": {"usage": {"inputTokens": 999}}}],
            }),
        ])
        summary, = parse(path, self.stats)
        self.assertEqual((summary.model, summary.input_tokens, summary.position), ("m", 30, 2))
        self.assertEqual(self.stats.skipped, 2)
        path = self.journal("unknown", [
            event("session.shutdown", {"providerModelMetrics": [
                {"modelId": None, "metrics": {"usage": {"outputTokens": 0}}},
            ]}),
        ])
        summary, = parse(path, self.stats)
        self.assertIsNone(summary.model)
        self.assertEqual(summary.output_tokens, 0)
        self.assertIsNone(summary.input_tokens)

    def test_sqlite_row_identity_is_file_scoped_and_only_verified_aliases_are_exposed(self):
        paths = [self.root / "first.db", self.root / "second.db"]
        for path in paths:
            db = sqlite3.connect(path)
            db.executescript("""
              CREATE TABLE assistant_usage_events (
                  session_id TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER,
                  api_call_id TEXT, service_request_id TEXT, provider_call_id TEXT,
                  usage_id TEXT, interaction_id TEXT, turn_index INTEGER
              );
              INSERT INTO assistant_usage_events VALUES
                  ('ses','m',NULL,0,'api','service','provider','usage','turn-not-a-call',0);
            """)
            db.close()
        first, second = [next(parse(path, self.stats)) for path in paths]
        self.assertNotEqual(first.key, second.key)
        self.assertEqual((first.input_tokens, first.output_tokens), (None, 0))
        self.assertEqual(dict(first.call_ids), {"api_call": "api", "service_request": "service",
                                               "provider_call": "provider", "usage_id": "usage"})
        self.assertEqual(first.call_ids, second.call_ids)
        self.assertNotIn("turn-not-a-call", repr(first))

    def test_schema_without_any_usage_row_keeps_journal(self):
        db = sqlite3.connect(self.root / "session-store.db")
        db.execute("CREATE TABLE other(id integer)")
        db.close()
        self.journal("s", [event("assistant.message", {"messageId": "msg", "outputTokens": 4})])
        row, = parse(self.root, self.stats)
        self.assertEqual(row.output_tokens, 4)

    def test_reset_or_compaction_invalidates_session_totals_only(self):
        for sid, middle, latest in [
            ("counter-drop", [], 10),
            ("compacted", [event("session.compaction_complete", {"success": True})], 200),
        ]:
            with self.subTest(sid=sid):
                path = self.journal(sid, [
                    shutdown({"m": {"inputTokens": 15}}),
                    *middle,
                    event("assistant.message", {"outputTokens": 1, "messageId": "id"}),
                    shutdown({"m": {"inputTokens": latest}}),
                ])
                row, = parse(path, self.stats)
                self.assertEqual((row.kind, row.output_tokens), ("call", 1))

    def test_workspace_change_on_resume(self):
        path = self.journal("s", [
            event("session.start", {"context": {"cwd": "/old/repo"}}),
            event("assistant.message", {"messageId": "m1", "outputTokens": 1}),
            event("session.resume", {"context": {"cwd": "/new/repo"}}),
            event("assistant.message", {"messageId": "m2", "outputTokens": 2}),
            shutdown({"m": {"outputTokens": 3}}),
        ])
        first, second, summary = parse(path, self.stats)
        self.assertEqual((first.workspace, second.workspace), ("/old/repo", "/new/repo"))
        self.assertIsNone(summary.workspace)

    def test_checkpoint_is_replaced_by_shutdown_and_checkpoints_without_tokens_are_ignored(self):
        path = self.journal("s", [
            event("session.usage_checkpoint", {"totalPremiumRequests": 1}),
            event("session.usage_checkpoint", {"accountingSnapshot": {
                "modelMetrics": {"m": {"usage": {"inputTokens": 12}}}
            }}),
            shutdown({"m": {"inputTokens": 15}}),
        ])
        row, = parse(path, self.stats)
        self.assertEqual((row.kind, row.input_tokens), ("session_total", 15))

    def test_two_same_folder_names_keep_full_workspaces(self):
        for ident, cwd in [("a", "/A/same"), ("b", "/B/same")]:
            self.journal(ident, [shutdown({"m": {"outputTokens": 1}})], metadata=f"cwd: {cwd}\n")
        rows = list(parse(self.root, self.stats))
        self.assertEqual({row.workspace for row in rows}, {"/A/same", "/B/same"})
