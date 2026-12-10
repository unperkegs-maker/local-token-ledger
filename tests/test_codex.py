import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from token_ledger.codex import default_roots, parse, parse_many, zstd
from token_ledger.core import Stats


def at(second):
    return f"2026-12-01T12:00:{second}Z"


def record(tag, second, **payload):
    return {"type": tag, "timestamp": at(second), "payload": payload}


def meta(session="s", second="00", **extra):
    return record("session_meta", second, id=session, cwd="/first/app", **extra)


def legacy(second, last=None, total=None):
    info = {"last_token_usage": last, "total_token_usage": total}
    return record("event_msg", second, type="token_count", info=info)


def response(second, response_id, **usage):
    return record("token_usage_record", second, response_id=response_id, usage=usage)


class CodexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, *records):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf8")
        return full

    def read(self, *records):
        path = self.write("rollout-test.jsonl", *records)
        return list(parse(path, Stats()))

    def test_mixed_scopes_and_workspaces(self):
        first, second = {"input_tokens": 100, "output_tokens": 10}, {"output_tokens": 0}
        rows = self.read(meta(), record("turn_context", "01", model="first"),
                         legacy("02", first, first),
                         record("turn_context", "03", model="next", cwd="/other/app"),
                         legacy("04", second, {"input_tokens": 180, "output_tokens": 15}),
                         legacy("05", total={"input_tokens": 185, "output_tokens": 15}))
        self.assertEqual([r.kind for r in rows], ["call", "call", "session_total"])
        a, b, total = rows
        self.assertEqual((a.workspace, a.model, a.input_tokens), ("/first/app", "first", 100))
        self.assertEqual((b.workspace, b.model, b.input_tokens, b.output_tokens),
                         ("/other/app", "next", None, 0))
        self.assertEqual((total.model, total.workspace, total.input_tokens, total.timestamp),
                         (None, None, 185, at("05")))

    def test_only_measured_counters_and_latest_snapshot(self):
        rows = self.read(meta(), record("event_msg", "01", type="token_count", info=None),
                         record("event_msg", "02", type="user_message", message="private"),
                         legacy("03", total={"output_tokens": 10}),
                         legacy("04", total={"output_tokens": 20}))
        self.assertEqual(len(rows), 1)
        row, = rows
        self.assertEqual((row.kind, row.input_tokens, row.output_tokens, row.model),
                         ("session_total", None, 20, None))

    def test_responses_and_mirrors_in_mixed_rollout(self):
        usage = {"input_tokens": 12, "output_tokens": 3, "cached_input_tokens": 4,
                 "cache_write_input_tokens": 2}
        rows = self.read(meta(), legacy("01", {"input_tokens": 7}),
                         response("02", "resp1", **usage),
                         legacy("03", usage, {**usage, "total_tokens": 22}),
                         legacy("04", usage, {**usage, "total_tokens": 22}),
                         legacy("05", {"input_tokens": 6}, {"input_tokens": 25, "total_tokens": 28}),
                         legacy("06", {"input_tokens": 14}), response("06", "resp2", input_tokens=14))
        calls = [r for r in rows if r.kind == "call"]
        self.assertEqual([r.input_tokens for r in calls], [7, 12, 6, 14])
        self.assertEqual((calls[1].cache_read_tokens, calls[1].cache_write_tokens,
                          calls[1].input_basis), (4, 2, "includes_cache"))
        self.assertNotEqual(calls[0].key, calls[2].key)

    def test_compaction_zero_mirror_and_independent_legacy_usage(self):
        rows = self.read(meta(), response("01", "r1", input_tokens=100),
                         record("event_msg", "02", type="compacted"),
                         legacy("03", {"input_tokens": 0}, {"input_tokens": 0}),
                         response("04", "r2", input_tokens=10),
                         legacy("50", {"input_tokens": 33}, {"input_tokens": 43}))
        self.assertEqual([r.input_tokens for r in rows if r.kind == "call"], [100, 10, 33])

    def test_ambiguous_equal_usage_without_cumulative_and_real_replay(self):
        last = {"input_tokens": 12, "output_tokens": 0, "cached_input_tokens": False,
                "cache_write_input_tokens": -1}
        path = self.write("rollout-equal.jsonl", meta(), legacy("01", last),
                          legacy("01", last), legacy("02", last), legacy("03", last))
        stats = Stats()
        rows = list(parse(path, stats))
        self.assertEqual(len(rows), 1)
        self.assertEqual(stats.skipped, 2)
        self.assertIsNone(rows[0].cache_read_tokens)
        self.assertIsNone(rows[0].cache_write_tokens)
        self.assertEqual(rows[0].output_tokens, 0)

    def test_equal_usage_with_distinct_turns_and_response_ids(self):
        last = {"input_tokens": 12}
        rows = self.read(meta(), record("turn_context", "01", turn_id="turn-one"), legacy("02", last),
                         record("turn_context", "03", turn_id="turn-two"), legacy("04", last),
                         response("05", "r1", **last), response("06", "r2", **last))
        self.assertEqual([r.input_tokens for r in rows], [12, 12, 12, 12])
        self.assertEqual(len({r.key for r in rows}), 4)

    def test_distinct_legacy_response_ids_survive_equal_cumulative_totals(self):
        events = [legacy("02", {"output_tokens": 0}, {"total_tokens": 0}) for _ in range(2)]
        for e, response_id in zip(events, ("r1", "r2")):
            e["payload"]["response_id"] = response_id
        rows = self.read(meta(), *events)
        self.assertEqual([r.key for r in rows if r.kind == "call"], ["response:r1", "response:r2"])

    def test_fork_after_archiving_parent_and_nested_subagent_parent_reference(self):
        parent = self.write("archived_sessions/rollout-parent.jsonl", meta("parent"),
                            response("01", "r1", input_tokens=100))
        spawn = {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}
        child = self.write("sessions/2026/01/03/rollout-child.jsonl", meta("child", "05", source=spawn),
                           response("05.010", "r1", input_tokens=100),
                           response("05.020", "r2", input_tokens=10),
                           legacy("06", {"input_tokens": 10}, {"input_tokens": 110}))
        rows = list(parse_many([child, parent, parent.parent], Stats()))
        self.assertEqual(sorted((r.session, r.input_tokens) for r in rows),
                         [("child", 10), ("parent", 100)])

    def test_parent_unavailable_fork_starts_with_rewritten_copy(self):
        rows = self.read(meta("child", "05", forked_from_id="parent"),
                         response("05.100", "r1", input_tokens=100),
                         response("08.500", "r2", input_tokens=20))
        self.assertEqual([r.input_tokens for r in rows], [20])

    def test_reset_never_becomes_lifetime_total(self):
        rows = self.read(meta(), legacy("01", total={"input_tokens": 100}),
                         legacy("02", {"input_tokens": 5}, {"input_tokens": 5}))
        self.assertEqual([(r.kind, r.input_tokens) for r in rows], [("call", 5)])

    def test_compressed_rollout_and_plain_twin(self):
        # A standard single-segment Zstandard frame containing a raw block.
        raw = b'{"type":"session_meta","payload":{"id":"s"}}\n' + (
            b'{"type":"token_usage_record","payload":{"response_id":"r","usage":{"input_tokens":19}}}\n'
        )
        block = (len(raw) << 3 | 1).to_bytes(3, "little")
        frame = bytes.fromhex("28 b5 2f fd 20") + bytes([len(raw)]) + block + raw
        path = self.root / "rollout-cold.jsonl.zst"
        path.write_bytes(frame)
        stats = Stats()
        cold = list(parse_many([self.root], stats))
        if zstd is None:
            self.assertEqual(cold, [])
            self.assertEqual(stats.skipped, 1)
        else:
            self.assertEqual([r.input_tokens for r in cold], [19])
            self.assertEqual(stats.skipped, 0)
            path.write_bytes(frame[:-9])
            broken = Stats()
            self.assertEqual(list(parse(path, broken)), [])
            self.assertGreater(broken.skipped, 0)
        path.with_suffix("").write_bytes(raw)
        stats = Stats()
        self.assertEqual([r.input_tokens for r in parse(self.root, stats)], [19])
        self.assertEqual(stats.skipped, 0)

    def test_default_roots(self):
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            self.assertEqual(list(default_roots()), [self.root / "sessions", self.root / "archived_sessions"])
