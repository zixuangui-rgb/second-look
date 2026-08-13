from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FAKE_CLAUDE = ROOT / "tests" / "fixtures" / "fake_claude.py"


class MCPProcess:
    def __init__(self, environment: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "second_look.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="strict",
            cwd=ROOT,
            env=environment,
        )
        self.next_id = 1

    def request(
        self, method: str, params: dict[str, object] | None = None
    ) -> dict[str, object]:
        request_id = self.next_id
        self.next_id += 1
        message: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.process.stdin.flush()
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        if not line:
            stderr = ""
            if self.process.stderr is not None:
                stderr = self.process.stderr.read()
            raise AssertionError(
                f"MCP exited with {self.process.poll()} before replying: {stderr}"
            )
        response = json.loads(line)
        if response.get("id") != request_id:
            raise AssertionError(f"Unexpected MCP response id: {response}")
        return response

    def tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        result = response["result"]
        assert isinstance(result, dict)
        if result.get("isError"):
            raise AssertionError(result["content"])
        content = result["content"]
        assert isinstance(content, list)
        return json.loads(content[0]["text"])

    def close(self) -> int:
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        return_code = self.process.wait(timeout=5)
        if self.process.stdout is not None:
            self.process.stdout.close()
        if self.process.stderr is not None:
            self.process.stderr.close()
        return return_code

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


class StdioLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data_dir = self.root / "data"
        self.fake_state = self.root / "fake-state"
        self.plan_path = self.root / "plan.json"
        self.plan_path.write_text(
            json.dumps(
                {
                    "steps": [
                        {
                            "action": "hang",
                            "seconds": 1.0,
                            "summary": "survived MCP restart",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.environment = os.environ.copy()
        inherited = self.environment.get("PYTHONPATH")
        self.environment["PYTHONPATH"] = (
            f"{SRC}{os.pathsep}{inherited}" if inherited else str(SRC)
        )
        self.environment.update(
            {
                "SECOND_LOOK_DATA_DIR": str(self.data_dir),
                "SECOND_LOOK_CLAUDE_BIN": str(FAKE_CLAUDE),
                "FAKE_CLAUDE_STATE_DIR": str(self.fake_state),
                "FAKE_CLAUDE_PLAN": str(self.plan_path),
            }
        )
        self.processes: list[MCPProcess] = []

    def tearDown(self) -> None:
        for process in self.processes:
            process.kill()
        self.temporary_directory.cleanup()

    def start_mcp(self) -> MCPProcess:
        process = MCPProcess(self.environment)
        self.processes.append(process)
        initialized = process.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1"},
            },
        )
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "second-look")
        return process

    def wait_for_provider_start(self, timeout: float = 5) -> None:
        database = self.fake_state / "calls.sqlite3"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if database.exists():
                try:
                    connection = sqlite3.connect(database, timeout=1)
                    try:
                        count = connection.execute(
                            "SELECT COUNT(*) FROM calls WHERE kind = 'provider'"
                        ).fetchone()[0]
                    finally:
                        connection.close()
                    if count:
                        return
                except sqlite3.OperationalError:
                    pass
            time.sleep(0.01)
        self.fail("Detached worker never started fake Claude")

    def test_worker_survives_mcp_exit_and_new_mcp_reads_sealed_answer(self) -> None:
        first_mcp = self.start_mcp()
        invocation = {
            "invocation_id": "stdio-restart",
            "mode": "review",
            "stance": "balanced",
            "objective": "Check detached durability",
            "question": "Does the worker outlive the MCP process?",
            "constraints": [],
            "cwd": str(self.project),
            "materials": [
                {
                    "kind": "text",
                    "name": "target.md",
                    "content": "A stable test artifact.",
                }
            ],
        }

        receipt = first_mcp.tool("invoke", invocation)
        receipt_id = receipt["receipt_id"]
        self.wait_for_provider_start()
        self.assertEqual(first_mcp.close(), 0)

        second_mcp = self.start_mcp()
        deadline = time.monotonic() + 10
        while True:
            status = second_mcp.tool(
                "status", {"receipt_id": receipt_id, "wait_seconds": 2}
            )
            if status["done"]:
                break
            if time.monotonic() >= deadline:
                self.fail(f"Receipt did not finish after MCP restart: {status}")

        self.assertEqual(status["state"], "succeeded")
        self.assertNotIn("chunk", status)
        chunks: list[str] = []
        cursor = 0
        while True:
            result = second_mcp.tool(
                "read",
                {"receipt_id": receipt_id, "cursor": cursor, "max_chars": 17},
            )
            chunks.append(result["chunk"])
            cursor = result["next_cursor"]
            if result["eof"]:
                break
        answer_text = "".join(chunks)
        answer = json.loads(answer_text)
        self.assertEqual(answer["response"]["summary"], "survived MCP restart")
        self.assertEqual(result["sha256"], status["answer"]["sha256"])
        self.assertEqual(second_mcp.close(), 0)


if __name__ == "__main__":
    unittest.main()
