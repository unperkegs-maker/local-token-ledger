import sqlite3
import json
import tempfile
import unittest
from pathlib import Path

from token_ledger.core import Stats
from token_ledger.vscode_otel import parse


class VSCodeOTelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "agent-traces.db")
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE spans (
                    span_id TEXT PRIMARY KEY, trace_id TEXT, operation_name TEXT,
                    start_time_ms INTEGER, response_model TEXT
                );
                CREATE TABLE span_attributes (span_id TEXT, key TEXT, value TEXT);
            """)
        db.close()

    def span(self, span, trace, operation, attrs, ms=1750000000123):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO spans VALUES (?,?,?,?,?)", (span, trace, operation, ms, None))
            db.executemany("INSERT INTO span_attributes VALUES (?,?,?)",
                           [(span, key, value) for key, value in attrs.items()])
        db.close()

    def test_only_chat_spans_with_allowlisted_attributes_and_exact_counts(self):
        self.span("root", "t", "invoke_agent", {"gen_ai.conversation.id": "session"})
        self.span("tool", "t", "execute_tool", {"gen_ai.tool.call.arguments": "do-not-export"})
        self.span("1", "t", "chat", {
            "gen_ai.request.model": "requested", "gen_ai.response.model": "used",
            "gen_ai.usage.input_tokens": "510", "gen_ai.usage.output_tokens": "0",
            "gen_ai.usage.cache_read.input_tokens": "500", "gen_ai.prompt": "do-not-export",
            "gen_ai.response.id": "client-or-transport-id", "copilot_chat.server_request_id": "transport-id",
        })
        self.span("2", "t", "chat", {
            "gen_ai.usage.cache_creation.input_tokens": "0",
            "gen_ai.usage.output_tokens": "-12", "gen_ai.usage.input_tokens": "2.5",
        }, ms=0)
        before = self.path.read_bytes()
        first, second = parse(self.path, Stats())
        self.assertEqual((first.session, first.model), ("session", "used"))
        self.assertEqual(json.loads(first.key.removeprefix("otel:")), ["trace", "t", "1"])
        self.assertEqual(first.origin, str(self.path.resolve()))
        self.assertEqual(first.call_ids, ())
        self.assertEqual(first.timestamp, "2025-06-15T15:06:40.123Z")
        self.assertEqual((first.input_tokens, first.output_tokens, first.cache_read_tokens,
                          first.cache_write_tokens, first.input_basis), (510, 0, 500, None, "includes_cache"))
        self.assertIsNone(second.timestamp)
        self.assertEqual((second.input_tokens, second.output_tokens, second.cache_write_tokens),
                         (None, None, 0))
        self.assertNotIn("do-not-export", repr(first))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_subagent_belongs_to_parent_session_and_cache_contradiction_is_unknown(self):
        self.span("s", "t", "chat", {
            "gen_ai.conversation.id": "request", "copilot_chat.chat_session_id": "invocation",
            "copilot_chat.parent_chat_session_id": "vscode-session",
            "gen_ai.usage.input_tokens": "23", "gen_ai.usage.cache_read.input_tokens": "30",
        })
        row, = parse(self.path, Stats())
        self.assertEqual((row.session, row.input_tokens, row.cache_read_tokens, row.input_basis),
                         ("vscode-session", 23, 30, "unknown"))

    def test_unknown_schema_and_missing_owner(self):
        self.span("s", "t", "chat", {"gen_ai.usage.output_tokens": 5})
        stats = Stats()
        self.assertEqual(list(parse(self.path, stats)), [])
        self.assertGreater(stats.skipped, 0)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE span_attributes")
        db.close()
        stats = Stats()
        self.assertEqual(list(parse(self.path, stats)), [])
        self.assertGreater(stats.skipped, 0)

    def test_matches_session_id_to_workspace_and_leaves_ambiguous_owner_blank(self):
        self.span("a", "t1", "chat", {"gen_ai.conversation.id": "r1", "copilot_chat.chat_session_id": "a"})
        self.span("b", "t2", "chat", {"gen_ai.conversation.id": "b"})
        self.span("c", "t3", "chat", {"gen_ai.conversation.id": "c"})
        root = self.path.parent / "User"
        for key, sessions in (("one", ("a", "c")), ("two", ("b", "c"))):
            chats = root / "workspaceStorage" / key / "chatSessions"
            chats.mkdir(parents=True)
            (chats.parent / "workspace.json").write_text('{"folder":"file:///work/' + key + '/app"}')
            for session in sessions:
                (chats / (session + ".jsonl")).touch()
        db_path = root / "globalStorage/github.copilot-chat/agent-traces.db"
        db_path.parent.mkdir(parents=True)
        self.path.rename(db_path)
        for selection in (root, db_path.parent.parent, db_path.parent, db_path):
            with self.subTest(selection=selection):
                rows = {row.session: row.workspace for row in parse(selection, Stats())}
                self.assertEqual(rows, {"a": "file:///work/one/app", "b": "file:///work/two/app", "c": None})

    def test_wal_is_skipped_without_new_files_or_checkpointing(self):
        with sqlite3.connect(self.path) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO spans VALUES ('1', 't', 'chat', 1, 'model')")
            writer.commit()
            before = {path.name: path.read_bytes() for path in self.path.parent.iterdir()}
            stats = Stats()
            self.assertEqual(list(parse(self.path, stats)), [])
            self.assertGreater(stats.busy_databases, 0)
            self.assertEqual(before, {path.name: path.read_bytes() for path in self.path.parent.iterdir()})
        writer.close()
