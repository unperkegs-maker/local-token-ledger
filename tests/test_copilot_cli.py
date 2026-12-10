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
        self.assertEqual(len(rows), 2)
        call = next(row for row in rows if row.kind == "call")
        self.assertEqual(call.key, "store:1")
        self.assertEqual(call.workspace, "/project/same")
        self.assertEqual(call.output_tokens, 6)
        self.assertEqual(call.timestamp, "2026-07-21T04:22:01Z")
        self.assertEqual(call.input_tokens, 12)
        self.assertIsNone(call.cache_write_tokens)
        self.assertNotIn("secret text", repr(call))
        self.assertEqual(before, dbpath.read_bytes())
        self.assertEqual([f.name for f in dbpath.parent.glob("*.db-*")], [])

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
