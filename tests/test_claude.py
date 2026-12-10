import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from token_ledger.claude import default_roots, parse, parse_many
from token_ledger.core import Stats
from token_ledger.reconcile import select_rows


def assistant(message_id, usage, **metadata):
    return {
        "type": "assistant",
        "sessionId": "s1",
        "timestamp": "2026-03-15T15:30:00Z",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": "claude-sonnet",
            "content": [
                {"type": "text", "text": "private-response"},
                {"type": "tool_use", "input": {"arg": "private-tool-argument"}},
            ],
            "usage": usage,
        },
        **metadata,
    }


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stats = Stats()

    def write(self, name, *events):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return path

    def test_stream_uses_last_usage_and_first_timestamp_without_content(self):
        path = self.write(
            "myproject/s1.jsonl",
            {"type": "user", "message": {"content": "private-question"}},
            assistant("a", {"input_tokens": 15, "output_tokens": 1}),
            assistant("a", {"input_tokens": 15, "output_tokens": 27}, timestamp="2026-03-15T15:30:03Z"),
        )
        initial = path.read_bytes()
        row, = parse(self.root, self.stats)
        self.assertEqual((row.input_tokens, row.output_tokens), (15, 27))
        self.assertEqual(row.input_basis, "excludes_cache")
        self.assertEqual(row.timestamp, "2026-03-15T15:30:00Z")
        self.assertEqual(path.read_bytes(), initial)
        self.assertNotIn("private-", repr(row))

    def test_subagents_and_same_basename_keep_distinct_workspaces(self):
        self.write("projects/one/s1.jsonl", assistant("m1", {}, cwd="/alpha/app"))
        self.write("projects/one/s1/subagents/agent-a.jsonl", assistant("m2", {}, cwd="/beta/app"))
        rows = list(parse(self.root, self.stats))
        self.assertEqual({r.workspace for r in rows}, {"/alpha/app", "/beta/app"})
        self.assertTrue(all(r.input_tokens is None for r in rows))

    def test_incomplete_stream_fragments_and_request_message_alias(self):
        path = self.write(
            "s1.jsonl",
            assistant(None, {"input_tokens": 19, "output_tokens": 2}, requestId="r1", cwd="/one/app"),
            assistant("m1", {"cache_read_input_tokens": 3}),
            assistant("m1", {"output_tokens": 0}, requestId="r1"),
            assistant(None, None, requestId="r1"),
        )
        row, = parse(path, self.stats)
        self.assertEqual((row.key, row.input_tokens, row.output_tokens), ("msg:m1", 19, 0))
        self.assertEqual((row.cache_read_tokens, row.workspace), (3, "/one/app"))

    def test_request_only_copy_links_to_message_in_a_separate_root(self):
        early = self.write("alpha/session.jsonl", assistant(None, {"output_tokens": 9}, requestId="r1"))
        later = self.write("beta/resume.jsonl", assistant("m1", {"output_tokens": 9}, requestId="r1", sessionId="s2"))
        rows = list(parse_many([early, later], self.stats))
        row, = select_rows(rows, "auto", self.stats)
        self.assertEqual((row.key, row.output_tokens), ("msg:m1", 9))

    def test_missing_values_and_real_zero(self):
        path = self.write(
            "s1.jsonl",
            assistant("m1", {"cache_read_input_tokens": 0, "cache_creation": {"ephemeral_5m_input_tokens": 9}}),
            assistant("m2", {"input_tokens": False, "output_tokens": -1}, cwd="relative"),
        )
        first, second = parse(path, self.stats)
        self.assertEqual(first.cache_read_tokens, 0)
        self.assertIsNone(first.cache_write_tokens)
        self.assertIsNone(first.input_tokens)
        self.assertIsNone(second.workspace)
        self.assertIsNone(second.input_tokens)
        self.assertIsNone(second.output_tokens)

    def test_advisor_iteration_and_split_write_usage(self):
        usage = {
            "input_tokens": 3,
            "output_tokens": 21,
            "cache_creation": {"ephemeral_5m_input_tokens": 12, "ephemeral_1h_input_tokens": 9},
            "iterations": [
                {"type": "message", "output_tokens": 10},
                {"type": "advisor_message", "model": "claude-opus", "output_tokens": 90},
                {"type": "message", "output_tokens": 11},
            ],
        }
        path = self.write("s1.jsonl", assistant("m1", usage), assistant("m1", usage))
        main, advisor = parse(path, self.stats)
        self.assertEqual((main.cache_write_tokens, main.output_tokens), (21, 21))
        self.assertEqual((advisor.model, advisor.output_tokens), ("claude-opus", 90))

    def test_missing_ids_partial_cache_and_malformed_records(self):
        # UUID identifies the transcript fragment, not the billed request.
        path = self.write("s1.jsonl", assistant(None, {"output_tokens": 4}, uuid="fragment"))
        with path.open("a", encoding="utf-8") as fout:
            fout.write("{broken\n")
            fout.write(json.dumps(assistant(None, {"cache_creation_input_tokens": 0}, requestId="r1")))
        row, = parse(path, self.stats)
        self.assertEqual(row.cache_write_tokens, 0)
        self.assertIsNone(row.output_tokens)
        self.assertGreaterEqual(self.stats.skipped, 2)

    def test_claude_config_dir(self):
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)}):
            self.assertEqual(list(default_roots()), [self.root / "projects"])
