"""Exercise the public CLI with synthetic logs while denying sockets and DNS."""

import csv
import hashlib
import json
import os
from pathlib import Path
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


def snapshot(root):
    return {
        path.relative_to(root): (hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


class OfflineExportTest(unittest.TestCase):
    def test_cli_reads_all_four_sources_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "logs"
            create_logs(inputs)
            before = snapshot(inputs)
            guard_dir = root / "guard"
            guard_dir.mkdir()
            (guard_dir / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
            home = root / "home"
            home.mkdir()
            starts = guard_dir / "starts"
            attempts = guard_dir / "attempts"
            env = {
                **os.environ, "HOME": str(home), "USERPROFILE": str(home),
                "PYTHONPATH": os.pathsep.join(map(str, [guard_dir, PROJECT])),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
                "GUARD_STARTS": str(starts), "GUARD_EVENTS": str(attempts),
            }
            args = [sys.executable, "-m", "token_ledger"]
            for source in ("codex", "claude-code", "copilot-cli", "vscode-copilot"):
                args.extend([f"--{source}", str(inputs / source)])

            results = []
            for index in range(2):
                output = root / f"export-{index}.csv"
                proc = subprocess.run([*args, "-o", str(output)], env=env, cwd=root,
                                      capture_output=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
                data = output.read_bytes()
                for secret in SECRETS:
                    self.assertNotIn(secret.encode(), data + proc.stdout + proc.stderr)
                results.append(data)

            self.assertEqual(starts.read_text().splitlines(), ["started", "started"])
            self.assertFalse(attempts.exists(), "The CLI attempted networking or a child process")
            self.assertEqual(results[0], results[1])
            self.assertEqual(before, snapshot(inputs))
            self.assertFalse(any(path.is_file() for path in home.rglob("*")))
            with output.open(newline="", encoding="utf-8-sig") as stream:
                rows = list(csv.DictReader(stream))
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


if __name__ == "__main__":
    unittest.main()
