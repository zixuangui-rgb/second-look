from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE_CLAUDE = ROOT / "tests" / "fixtures" / "fake_claude.py"


class FakeClaudeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temporary_directory.name) / "state"
        self.plan_path = Path(self.temporary_directory.name) / "plan.json"
        self.environment = os.environ.copy()
        self.environment["FAKE_CLAUDE_STATE_DIR"] = str(self.state_dir)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def write_plan(self, value: dict[str, object]) -> None:
        self.plan_path.write_text(json.dumps(value), encoding="utf-8")
        self.environment["FAKE_CLAUDE_PLAN"] = str(self.plan_path)

    def run_fake(
        self, *arguments: str, stdin: str = "", timeout: float = 5
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(FAKE_CLAUDE), *arguments],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            env=self.environment,
            timeout=timeout,
            check=False,
        )

    def calls(self) -> list[sqlite3.Row]:
        connection = sqlite3.connect(self.state_dir / "calls.sqlite3")
        connection.row_factory = sqlite3.Row
        try:
            return list(connection.execute("SELECT * FROM calls ORDER BY id"))
        finally:
            connection.close()

    def wait_for_provider_calls(self, count: int, timeout: float = 3) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            database = self.state_dir / "calls.sqlite3"
            if database.exists():
                rows = [row for row in self.calls() if row["kind"] == "provider"]
                if len(rows) >= count:
                    return
            time.sleep(0.01)
        self.fail(f"Fake Claude did not record {count} provider call(s)")

    def test_version_help_and_auth_are_configurable_and_recorded(self) -> None:
        self.write_plan(
            {
                "version": "9.8.7 (configured fake)",
                "auth": {
                    "loggedIn": True,
                    "authMethod": "test-token",
                    "apiProvider": "test-provider",
                },
                "default": {"action": "success"},
            }
        )

        version = self.run_fake("--version")
        help_result = self.run_fake("--help")
        auth = self.run_fake("auth", "status", "--json")

        self.assertEqual(version.returncode, 0)
        self.assertEqual(version.stdout.strip(), "9.8.7 (configured fake)")
        self.assertIn("--session-id", help_result.stdout)
        self.assertIn("--resume", help_result.stdout)
        self.assertEqual(json.loads(auth.stdout)["loggedIn"], True)
        self.assertEqual(
            [row["kind"] for row in self.calls()], ["version", "help", "auth"]
        )
        self.assertTrue(all(row["stdin_bytes"] == 0 for row in self.calls()))

    def test_successful_initial_and_resume_share_exact_session(self) -> None:
        self.write_plan(
            {
                "steps": [
                    {"action": "success", "summary": "initial result"},
                    {"action": "success", "summary": "resumed result"},
                ]
            }
        )
        session_id = str(uuid.uuid4())
        first_secret = "PRIVATE-FIRST-INPUT"
        second_secret = "PRIVATE-RESUME-INPUT"

        initial = self.run_fake("-p", "--session-id", session_id, stdin=first_secret)
        resumed = self.run_fake("-p", "--resume", session_id, stdin=second_secret)

        self.assertEqual(initial.returncode, 0, initial.stderr)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        first_envelope = json.loads(initial.stdout)
        second_envelope = json.loads(resumed.stdout)
        self.assertEqual(first_envelope["session_id"], session_id)
        self.assertEqual(second_envelope["session_id"], session_id)
        self.assertEqual(
            second_envelope["structured_output"]["summary"], "resumed result"
        )

        calls = self.calls()
        self.assertEqual([row["step_index"] for row in calls], [0, 1])
        self.assertEqual([row["is_resume"] for row in calls], [0, 1])
        self.assertEqual([row["session_id"] for row in calls], [session_id, session_id])
        self.assertEqual(
            calls[0]["stdin_sha256"], hashlib.sha256(first_secret.encode()).hexdigest()
        )
        self.assertEqual(
            calls[1]["stdin_sha256"], hashlib.sha256(second_secret.encode()).hexdigest()
        )
        self.assertEqual(calls[0]["stdin_bytes"], len(first_secret.encode()))
        self.assertEqual(calls[1]["stdin_bytes"], len(second_secret.encode()))

        for path in self.state_dir.iterdir():
            if path.is_file():
                state = path.read_bytes()
                self.assertNotIn(first_secret.encode(), state)
                self.assertNotIn(second_secret.encode(), state)

    def test_malformed_then_success_sequence_supports_resume_testing(self) -> None:
        self.write_plan(
            {
                "steps": [
                    {"action": "malformed", "result": "{truncated"},
                    {"action": "success", "summary": "recovered on resume"},
                ]
            }
        )
        session_id = str(uuid.uuid4())

        malformed = self.run_fake("-p", "--session-id", session_id, stdin="packet")
        recovered = self.run_fake("-p", "--resume", session_id, stdin="continue")

        self.assertEqual(malformed.returncode, 0)
        self.assertEqual(json.loads(malformed.stdout)["result"], "{truncated")
        self.assertEqual(recovered.returncode, 0)
        self.assertEqual(
            json.loads(recovered.stdout)["structured_output"]["summary"],
            "recovered on resume",
        )
        self.assertEqual(
            [row["action"] for row in self.calls()], ["malformed", "success"]
        )

    def test_crash_is_configurable_and_still_leaves_an_atomic_call_record(self) -> None:
        self.write_plan(
            {"steps": [{"action": "crash", "exit_code": 73, "stderr": "planned crash"}]}
        )

        result = self.run_fake("-p", "--session-id", str(uuid.uuid4()), stdin="secret")

        self.assertEqual(result.returncode, 73)
        self.assertEqual(result.stdout, "")
        self.assertIn("planned crash", result.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["action"], "crash")
        self.assertEqual(calls[0]["exit_code"], 73)
        self.assertIsNotNone(calls[0]["completed_ns"])

    def test_hang_is_recorded_before_the_process_is_terminated(self) -> None:
        self.write_plan(
            {"steps": [{"action": "hang", "seconds": 30, "summary": "too late"}]}
        )
        process = subprocess.Popen(
            [
                str(FAKE_CLAUDE),
                "-p",
                "--session-id",
                str(uuid.uuid4()),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=self.environment,
        )
        try:
            assert process.stdin is not None
            process.stdin.write("hang input")
            process.stdin.close()
            self.wait_for_provider_calls(1)
            process.terminate()
            process.wait(timeout=3)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()

        call = self.calls()[0]
        self.assertEqual(call["action"], "hang")
        self.assertEqual(
            call["stdin_sha256"], hashlib.sha256(b"hang input").hexdigest()
        )
        self.assertIsNone(call["completed_ns"])
        self.assertIsNone(call["exit_code"])

    def test_unknown_resume_session_fails_without_echoing_stdin(self) -> None:
        self.write_plan({"default": {"action": "success"}})
        secret = "DO-NOT-ECHO-THIS"

        result = self.run_fake("-p", "--resume", str(uuid.uuid4()), stdin=secret)

        self.assertEqual(result.returncode, 72)
        self.assertNotIn(secret, result.stdout)
        self.assertNotIn(secret, result.stderr)
        call = self.calls()[0]
        self.assertEqual(call["is_resume"], 1)
        self.assertEqual(
            call["stdin_sha256"], hashlib.sha256(secret.encode()).hexdigest()
        )

    def test_concurrent_calls_claim_distinct_sequence_steps_atomically(self) -> None:
        self.write_plan(
            {
                "steps": [
                    {"action": "success", "summary": "step zero"},
                    {"action": "success", "summary": "step one"},
                ]
            }
        )
        processes = [
            subprocess.Popen(
                [
                    str(FAKE_CLAUDE),
                    "-p",
                    "--session-id",
                    str(uuid.uuid4()),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=self.environment,
            )
            for _ in range(2)
        ]
        results = [process.communicate("input", timeout=5) for process in processes]

        self.assertTrue(all(process.returncode == 0 for process in processes), results)
        calls = self.calls()
        self.assertEqual(sorted(row["step_index"] for row in calls), [0, 1])
        self.assertEqual({row["action"] for row in calls}, {"success"})


if __name__ == "__main__":
    unittest.main()
