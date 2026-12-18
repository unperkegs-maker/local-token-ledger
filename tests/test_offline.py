"""Exercise the public CLI with synthetic logs while denying sockets and DNS."""

import csv
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
STAMP = "2026-10-01T01:00:01Z"
SECRETS = ("PRIVATE_QUESTION_X31", "PRIVATE_ANSWER_Y52", "PRIVATE_TOOL_ARGS_Z73")

# Python loads this before the CLI. Record even a caught/ignored attempt. Deny
# child processes too, so an external executable cannot bypass the socket guard.
GUARD = """
import os
import sys

def guard(event, args):
    if event.startswith("socket.") or event in {
        "subprocess.Popen", "os.system", "os.posix_spawn", "os.spawn", "os.exec"
    }:
        with open(os.environ["GUARD_EVENTS"], "a", encoding="ascii") as log:
            log.write(event + "\\n")
        raise PermissionError("offline test")

sys.addaudithook(guard)
with open(os.environ["GUARD_STARTS"], "a", encoding="ascii") as log:
    log.write("started\\n")
"""


def jsonl(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def create_logs(inputs):
    # Two real requests in different folders with the same leaf name. The
    # repeated assistant entry mirrors a transcript replay of the same message.
    for idx, (parent, output) in enumerate([("alpha", None), ("beta", 0)], start=1):
        session = f"b74f08e6-0abe-4709-b641-{idx:012d}"
        usage = {"input_tokens": idx * 10}
        if output is not None:
            usage["output_tokens"] = output
        response = {
            "type": "assistant", "sessionId": session, "uuid": f"uuid-{idx}",
            "timestamp": STAMP, "cwd": f"/work/{parent}/repo", "requestId": f"req-{idx}",
            "message": {
                "id": f"msg-{idx}", "role": "assistant", "type": "message",
                "model": "claude-sonnet-4-5", "usage": usage,
                "content": [
                    {"type": "text", "text": SECRETS[1]},
                    {"type": "tool_use", "name": "demo", "input": {"path": SECRETS[2]}},
                ],
            },
        }
        prompt = {
            "type": "user", "sessionId": session, "timestamp": STAMP,
            "message": {"role": "user", "content": SECRETS[0]},
        }
        jsonl(inputs / "claude-code" / parent / f"{session}.jsonl", [prompt, response, response])

    usage = {"input_tokens": 12, "output_tokens": 3, "cached_input_tokens": 0}
    jsonl(inputs / "codex/2026/10/01/rollout-example.jsonl", [
        {"type": "session_meta", "timestamp": STAMP, "payload": {"id": "s1", "cwd": "/work/codex"}},
        {"type": "turn_context", "payload": {"model": "gpt-5.3-codex"}},
        {"type": "event_msg", "timestamp": STAMP, "payload": {"type": "token_count", "info": {
            "last_token_usage": usage, "total_token_usage": {**usage, "total_tokens": 15},
        }}},
    ])

    jsonl(inputs / "copilot-cli/test-cli/events.jsonl", [
        {"type": "session.start", "timestamp": STAMP, "data": {
            "sessionId": "test-cli", "context": {"cwd": "/work/cli"},
        }},
        {"type": "session.shutdown", "timestamp": STAMP, "data": {
            "modelMetrics": {"gpt-5-mini": {"usage": {
                "inputTokens": 50, "outputTokens": 7, "cacheReadTokens": 10, "cacheWriteTokens": 1,
            }}},
        }},
    ])

    storage = inputs / "vscode-copilot/workspaceStorage/abc"
    jsonl(storage / "chatSessions/chat1.jsonl", [{"kind": 0, "v": {
        "sessionId": "chat1", "requests": [{
            "requestId": "r1", "timestamp": 1790816401000, "modelTotals": [{
                "model": "test-model", "inputTokens": 123, "cachedTokens": 60, "outputTokens": 7,
            }],
        }],
    }}])
    (storage / "workspace.json").write_text('{"folder":"file:///work/editor"}', encoding="utf-8")


def start_session(session):
    return {"type": "session.start", "timestamp": STAMP, "data": {
        "sessionId": session, "context": {"cwd": f"/work/{session}"}, "selectedModel": "model-a",
    }}


def receipt(usage, *, timestamp=STAMP, spelling="session.usage_record"):
    return {"type": spelling, "timestamp": timestamp, "data": {
        "usage": {"model": "model-a", **usage},
        "message": SECRETS[0], "content": SECRETS[1], "arguments": {"path": SECRETS[2]},
    }}


def snapshot(root):
    return {
        path.relative_to(root): (hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


class OfflineExportTest(unittest.TestCase):
    def export(self, root, inputs, args):
        before = snapshot(inputs)
        guard_dir = root / "guard"
        home = root / "home"
        guard_dir.mkdir(exist_ok=True)
        home.mkdir(exist_ok=True)
        (guard_dir / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
        starts = guard_dir / "starts"
        attempts = guard_dir / "attempts"
        starts.unlink(missing_ok=True)
        env = {
            **os.environ, "HOME": str(home), "USERPROFILE": str(home),
            "PYTHONPATH": os.pathsep.join(map(str, [guard_dir, PROJECT])),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONIOENCODING": "utf-8",
            "GUARD_STARTS": str(starts), "GUARD_EVENTS": str(attempts),
        }
        output = root / "export.csv"
        proc = subprocess.run(
            [sys.executable, "-m", "token_ledger", *args, "-o", str(output)],
            cwd=root, env=env, capture_output=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        data = output.read_bytes()
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), data + proc.stdout + proc.stderr)
        self.assertEqual(starts.read_text().splitlines(), ["started"])
        self.assertFalse(attempts.exists(), "The CLI attempted networking or a child process")
        self.assertEqual(before, snapshot(inputs))
        self.assertFalse(any(path.is_file() for path in home.rglob("*")))
        with output.open(newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        return rows, proc.stdout.decode(), proc.stderr.decode()

    def test_cli_reads_all_four_sources_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "logs"
            create_logs(inputs)
            args = []
            for source in ("codex", "claude-code", "copilot-cli", "vscode-copilot"):
                args.extend([f"--{source}", str(inputs / source)])
            rows, _, _ = self.export(root, inputs, args)
            data = (root / "export.csv").read_bytes()
            self.export(root, inputs, args)
            self.assertEqual(data, (root / "export.csv").read_bytes())
            self.assertEqual(len(rows), 5)
            claude = {r["workspace"]: r for r in rows if r["source"] == "claude-code"}
            self.assertEqual(set(claude), {"/work/alpha/repo", "/work/beta/repo"})
            self.assertEqual(claude["/work/alpha/repo"]["output_tokens"], "")
            self.assertEqual(claude["/work/beta/repo"]["output_tokens"], "0")
            others = {r["source"]: r for r in rows if r["source"] != "claude-code"}
            for source, expected in [
                ("codex", ("12", "3", "0", "")),
                ("copilot-cli", ("50", "7", "10", "1")),
                ("vscode-copilot", ("123", "7", "60", "")),
            ]:
                with self.subTest(source=source):
                    self.assertEqual(tuple(others[source][field] for field in (
                        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"
                    )), expected)
            self.assertEqual(others["copilot-cli"]["record_kind"], "session_total")
            self.assertEqual(others["codex"]["record_kind"], "call")

    def test_vscode_unlinked_latest_calls_leave_parent_fields_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "User"
            journal = inputs / "workspaceStorage/editor/chatSessions/session.jsonl"
            jsonl(journal, [{"kind": 0, "v": {"sessionId": "session", "requests": [
                {"requestId": "r1", "modelId": "copilot/test-model", "promptTokens": 127,
                 "message": {"text": SECRETS[0]},
                 "latestModelCall": {"serviceRequestId": "diagnostic-one", "outputTokens": 7,
                                     "cacheWriteTokens": 0, "arguments": {"path": SECRETS[2]}}},
                {"requestId": "r2", "result": {"response": SECRETS[1]},
                 "modelTotals": [{"model": "copilot/test-model", "outputTokens": 23}],
                 "latestModelCall": {"serviceRequestId": "diagnostic-two", "outputTokens": 13,
                                     "cacheWriteTokens": 4}},
            ]}}])
            for view in ("auto", "details"):
                with self.subTest(view=view):
                    rows, stdout, stderr = self.export(
                        root, inputs, ["--vscode-copilot", str(inputs), "--view", view])
                    self.assertCountEqual(
                        [(r["record_kind"], r["aggregation_status"], r["input_tokens"],
                          r["output_tokens"], r["cache_write_tokens"]) for r in rows],
                        [("call", "counted", "127", "", ""),
                         ("request_total", "counted", "", "23", ""),
                         ("call", "unresolved", "", "7", "0"),
                         ("call", "unresolved", "", "13", "4")],
                    )
                    self.assertIn("出力 23", stdout)
                    self.assertIn("キャッシュ書込 欠測", stdout)
                    self.assertIn("部分集計", stderr)

    def test_receipts_replay_anonymous_calls_and_distinct_api_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "logs"
            original = {"apiCallId": "api-a", "inputTokens": 13, "outputTokens": 4,
                        "cacheReadTokens": 0, "accounting": {
                            "sourceSessionId": "simple", "sequence": 1, "usageId": "receipt-a",
                        }}
            anonymous = receipt({"inputTokens": 6, "outputTokens": 1}, spelling="session.usage-record")
            jsonl(inputs / "simple/events.jsonl", [
                start_session("simple"), receipt(original), receipt(original),
                anonymous, anonymous,
            ])
            jsonl(inputs / "distinct/events.jsonl", [
                start_session("distinct"),
                receipt({"apiCallId": "api-a", "outputTokens": 3}),
                {"type": "assistant.message", "timestamp": STAMP, "data": {
                    "apiCallId": "api-b", "model": "model-a", "outputTokens": 7,
                    "content": SECRETS[1],
                }},
            ])
            rows, _, err = self.export(root, inputs, ["--copilot-cli", str(inputs)])
            self.assertNotIn("部分集計", err)
            self.assertTrue(all(r["aggregation_status"] == "counted" for r in rows))
            self.assertTrue(all(r["record_kind"] == "call" for r in rows))
            simple = [r for r in rows if r["workspace"] == "/work/simple"]
            self.assertCountEqual(
                [(r["input_tokens"], r["output_tokens"], r["cache_read_tokens"]) for r in simple],
                [("13", "4", "0"), ("6", "1", ""), ("6", "1", "")],
            )
            self.assertCountEqual([r["output_tokens"] for r in rows if r["workspace"] == "/work/distinct"],
                                  ["3", "7"])

    def test_shutdown_and_later_calls_have_disjoint_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "logs"
            jsonl(inputs / "resume/events.jsonl", [
                start_session("resume"),
                receipt({"apiCallId": "before", "inputTokens": 10, "outputTokens": 2}),
                {"type": "session.shutdown", "timestamp": "2026-10-01T01:01:00Z", "data": {
                    "modelMetrics": {"model-a": {"usage": {
                        "inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 9,
                    }}},
                }},
                {"type": "session.resume", "timestamp": "2026-10-01T02:00:00Z", "data": {}},
                receipt({"apiCallId": "after", "inputTokens": 20, "outputTokens": 5},
                        timestamp="2026-10-01T02:01:00Z"),
            ])
            rows, _, err = self.export(root, inputs, ["--copilot-cli", str(inputs)])
            self.assertNotIn("部分集計", err)
            self.assertCountEqual([
                (r["record_kind"], r["input_tokens"], r["output_tokens"], r["cache_read_tokens"])
                for r in rows if r["aggregation_status"] == "counted"
            ], [("call", "10", "2", ""), ("call", "20", "5", ""),
                ("session_total", "", "", "9")])

    def test_ambiguous_alternative_is_visible_but_excluded_from_subtotal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "logs"
            jsonl(inputs / "session-state/ambiguous/events.jsonl", [
                start_session("ambiguous"),
                receipt({"apiCallId": "api-a", "inputTokens": 101, "outputTokens": 8}),
            ])
            db = sqlite3.connect(inputs / "session-store.db")
            try:
                with db:
                    db.execute("""CREATE TABLE assistant_usage_events (
                        id TEXT, session_id TEXT, model TEXT, created_at TEXT,
                        input_tokens INTEGER, output_tokens INTEGER, private_text TEXT, api_call_id TEXT)""")
                    # This DB's local row ID has no relationship to the journal's apiCallId.
                    db.executemany("INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                        ("db-row-1", "ambiguous", "model-a", STAMP, 700, 8, SECRETS[1], None),
                        ("db-row-2", "ambiguous", "model-b", STAMP, 101, 8, SECRETS[1], None),
                        ("db-row-3", "ambiguous", "model-b", STAMP, None, 3, SECRETS[1], "api-b"),
                    ])
            finally:
                db.close()
            for view in ("auto", "details"):
                with self.subTest(view=view):
                    rows, stdout, stderr = self.export(
                        root, inputs, ["--copilot-cli", str(inputs), "--view", view])
                    self.assertIn("部分集計", stderr)
                    self.assertCountEqual(
                        [(r["model"], r["input_tokens"], r["output_tokens"], r["aggregation_status"])
                         for r in rows],
                        [("model-a", "101", "8", "counted"), ("model-a", "700", "8", "unresolved"),
                         ("model-b", "101", "8", "unresolved"),
                         ("model-b", "", "3", "counted")],
                    )
                    self.assertIn("入力 101", stdout)
                    self.assertIn("出力 11", stdout)
                    self.assertNotIn("入力 801", stdout)

    def test_response_model_shutdown_counts_only_disjoint_usage(self):
        call = receipt({"model": "requested-model", "responseModel": "served-model",
                        "apiCallId": "call-1", "inputTokens": 120})
        for case, total_input, resumed, expected_status, expected_sum in [
            ("same call", 120, False, None, 120),
            ("unexplained total", 150, False, "unresolved", 120),
            ("new call after shutdown", 17, True, "counted", 137),
        ]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                inputs = root / "logs"
                shutdown = {"type": "session.shutdown", "timestamp": STAMP, "data": {
                    "modelMetrics": {"served-model": {"usage": {"inputTokens": total_input}}},
                }}
                if resumed:
                    events = [shutdown, {"type": "session.resume", "timestamp": STAMP, "data": {}},
                              {**call, "timestamp": "2026-10-01T02:00:00Z"}]
                else:
                    events = [call, shutdown]
                jsonl(inputs / "routed/events.jsonl", [start_session("routed"), *events])
                rows, stdout, stderr = self.export(root, inputs, ["--copilot-cli", str(inputs)])

                expected = [("call", "requested-model", "120", "counted")]
                if expected_status:
                    expected.append(("session_total", "served-model", str(total_input), expected_status))
                self.assertCountEqual(
                    [(r["record_kind"], r["model"], r["input_tokens"], r["aggregation_status"])
                     for r in rows], expected)
                self.assertRegex(stdout, rf"入力 {expected_sum}(?![\d,])")
                self.assertEqual("部分集計" in stderr, expected_status == "unresolved")


if __name__ == "__main__":
    unittest.main()
