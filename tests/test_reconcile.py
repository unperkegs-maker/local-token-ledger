import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from token_ledger.__main__ import _arguments, _paths
from token_ledger.core import Row, Stats
from token_ledger.reconcile import select_rows


class AccountingTests(unittest.TestCase):
    def select(self, *rows, view="auto"):
        self.stats = Stats()
        return select_rows(rows, view, self.stats)

    def test_different_claude_sessions_replay_one_call(self):
        common = dict(key="msg:1", input_tokens=0, output_tokens=13)
        rows = self.select(Row("claude-code", "original", workspace="/alpha/app", **common),
                           Row("claude-code", "fork", **common))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].workspace, rows[0].input_tokens), ("/alpha/app", 0))

    def test_conflicting_copies_only_null_the_conflicting_column(self):
        first = Row("codex", "s", "response:1", input_tokens=10, output_tokens=11)
        second = Row("codex", "s", "response:1", input_tokens=10, output_tokens=12)
        row, = self.select(first, second, second)
        self.assertEqual((row.input_tokens, row.output_tokens), (10, None))
        self.assertEqual(self.stats.conflicting_records, 1)

    def test_session_total_supplies_missing_columns_without_hiding_known_details(self):
        call = Row("copilot-cli", "s", "message:a", model="A", output_tokens=17)
        other = Row("copilot-cli", "s", "message:b", model="B", output_tokens=23)
        total = Row("copilot-cli", "s", "shutdown:A", kind="session_total", model="A",
                    input_tokens=200, output_tokens=17, cache_read_tokens=0)
        rows = self.select(call, other, total)
        self.assertEqual([(r.kind, r.input_tokens, r.output_tokens, r.cache_read_tokens,
                           r.aggregation_status) for r in rows],
                         [("call", None, 17, None, "counted"), ("call", None, 23, None, "counted"),
                          ("session_total", 200, None, 0, "counted"),
                          ("session_total", None, 17, None, "unresolved")])
        self.assertEqual(self.stats.partial_totals, 1)
        self.assertEqual([r.output_tokens for r in self.select(call, other, total, view="sessions")], [17])
        self.assertEqual([r.output_tokens for r in self.select(call, other, total, view="details")], [17, 23])

    def test_old_snapshot_does_not_hide_later_calls(self):
        total = Row("copilot-cli", "s", "shutdown:A", kind="session_total",
                    timestamp="2026-01-01T02:00:00Z", model="A", input_tokens=200)
        later = Row("copilot-cli", "s", "message:b", model="A",
                    timestamp="2026-01-01T04:00:00Z", input_tokens=10)
        self.assertEqual([r.input_tokens for r in self.select(later, total)], [200, 10])

    def test_copilot_cli_store_otel_and_chat_duplicates(self):
        common = dict(session="s", input_tokens=13)
        rows = self.select(Row("copilot-cli", key="store:1", **common),
                           Row("vscode-copilot", key="store:1", **common),
                           Row("vscode-copilot", key="otel:span", **common),
                           Row("vscode-copilot", key="chat:q", kind="request_total", **common))
        self.assertEqual({(r.key, r.aggregation_status) for r in rows},
                         {("store:1", "counted"), ("otel:span", "unresolved"), ("chat:q", "unresolved")})
        self.assertTrue(all(r.source == "vscode-copilot" and r.input_tokens == 13 for r in rows))
        self.assertEqual(self.stats.unresolved_details, 2)

    def test_missing_only_summary_preserved_and_later_copy_wins(self):
        unmeasured = Row("copilot-cli", "s1", "shutdown:A", kind="session_total")
        self.assertEqual(self.select(unmeasured), [unmeasured])
        earlier = Row("codex", "s2", "total", kind="session_total",
                      timestamp="2026-01-01T01:30:00+01:00", input_tokens=8)
        latest = Row("codex", "s2", "total", kind="session_total",
                     timestamp="2026-01-01T01:15:00Z", input_tokens=9)
        self.assertEqual([r.input_tokens for r in self.select(latest, earlier)], [9])

    def test_refuses_output_inside_inputs_or_with_log_suffix(self):
        with tempfile.TemporaryDirectory() as temp:
            logs = Path(temp)
            for output in (logs / "export.csv", logs / "events.jsonl"):
                with self.subTest(output=output):
                    parser = _arguments()
                    # Capture argparse's expected usage message.
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        _paths(parser.parse_args(["--codex", temp, "-o", str(output)]), parser)
