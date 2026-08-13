from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

import sys

sys.path.insert(0, str(ROOT / "src"))

from second_look import claude, server
from second_look.receipts import IdempotencyConflictError, ReceiptStore


def request_for(
    cwd: Path,
    *,
    invocation_id: str = "test-invocation",
    mode: str = "review",
    content: str = "Deploy in one reversible step.",
) -> dict[str, object]:
    return {
        "invocation_id": invocation_id,
        "mode": mode,
        "stance": "adversarial" if mode == "review" else "balanced",
        "objective": "Choose a safe release plan",
        "question": "What should change?",
        "constraints": ["No data loss"],
        "cwd": str(cwd),
        "materials": [{"kind": "text", "name": "plan.md", "content": content}],
    }


class RequestValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.cwd = Path(self.temporary_directory.name).resolve()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_validates_review_text_and_path_materials(self) -> None:
        evidence = self.cwd / "result.png"
        evidence.write_bytes(b"fake-image-bytes")
        arguments = request_for(self.cwd)
        arguments["materials"] = [
            {"kind": "text", "name": "plan.md", "content": "exact text"},
            {"kind": "path", "path": "result.png", "label": "plot"},
        ]

        request = claude.validate_request(arguments)

        self.assertEqual(request["mode"], "review")
        self.assertEqual(request["stance"], "adversarial")
        self.assertEqual(request["cwd"], str(self.cwd))
        text, path = request["materials"]
        self.assertEqual(text["size_bytes"], len(b"exact text"))
        self.assertEqual(text["sha256"], hashlib.sha256(b"exact text").hexdigest())
        self.assertEqual(path["path"], str(evidence))
        self.assertEqual(path["name"], "plot")
        self.assertEqual(
            path["sha256"], hashlib.sha256(b"fake-image-bytes").hexdigest()
        )

    def test_validates_consult_with_balanced_default(self) -> None:
        arguments = request_for(self.cwd, mode="consult")
        arguments.pop("stance")

        request = claude.validate_request(arguments)

        self.assertEqual(request["mode"], "consult")
        self.assertEqual(request["stance"], "balanced")

    def test_rejects_invalid_mode_duplicate_names_and_unknown_fields(self) -> None:
        invalid_mode = request_for(self.cwd)
        invalid_mode["mode"] = "debate"
        with self.assertRaisesRegex(claude.SecondLookError, "review.*consult"):
            claude.validate_request(invalid_mode)

        duplicates = request_for(self.cwd)
        duplicates["materials"] = [
            {"kind": "text", "name": "same", "content": "one"},
            {"kind": "text", "name": "same", "content": "two"},
        ]
        with self.assertRaisesRegex(claude.SecondLookError, "Duplicate material"):
            claude.validate_request(duplicates)

        unknown = request_for(self.cwd)
        unknown["preferred_answer"] = "approve"
        with self.assertRaisesRegex(claude.SecondLookError, "Unknown invoke fields"):
            claude.validate_request(unknown)

    def test_rejects_missing_path_and_oversized_input_without_truncation(self) -> None:
        missing = request_for(self.cwd)
        missing["materials"] = [{"kind": "path", "path": "missing.png"}]
        with self.assertRaisesRegex(claude.SecondLookError, "not a readable file"):
            claude.validate_request(missing)

        oversized = request_for(self.cwd, content="PRIVATE-END" + "x" * 2_000)
        with patch.dict("os.environ", {"SECOND_LOOK_MAX_INPUT_BYTES": "500"}):
            with self.assertRaisesRegex(claude.SecondLookError, "limit is 500"):
                claude.validate_request(oversized)


class CommandAndParsingTests(unittest.TestCase):
    def test_initial_command_uses_plan_default_tools_and_exact_session(self) -> None:
        session_id = str(uuid.uuid4())

        command = claude.build_command(
            "/fake/claude",
            mode="review",
            session_id=session_id,
            add_dirs=["/approved/evidence"],
            resume=False,
        )

        self.assertEqual(command[0], "/fake/claude")
        self.assertEqual(command[command.index("--permission-mode") + 1], "plan")
        self.assertEqual(command[command.index("--model") + 1], "opus")
        self.assertEqual(command[command.index("--effort") + 1], "max")
        self.assertEqual(command[command.index("--session-id") + 1], session_id)
        self.assertEqual(command[command.index("--add-dir") + 1], "/approved/evidence")
        self.assertNotIn("--resume", command)
        self.assertNotIn("--continue", command)
        self.assertNotIn("--tools", command)
        self.assertNotIn("--allowedTools", command)
        self.assertNotIn("--disallowedTools", command)
        self.assertNotIn("--safe-mode", command)

    def test_resume_command_uses_only_the_exact_session_id(self) -> None:
        session_id = str(uuid.uuid4())

        command = claude.build_command(
            "/fake/claude",
            mode="consult",
            session_id=session_id,
            add_dirs=[],
            resume=True,
        )

        self.assertEqual(command[command.index("--resume") + 1], session_id)
        self.assertNotIn("--session-id", command)
        self.assertNotIn("--continue", command)
        schema = json.loads(command[command.index("--json-schema") + 1])
        self.assertIn("options", schema["properties"])

    def test_parses_valid_review_and_consultation(self) -> None:
        review = {
            "conclusion": "concerns_found",
            "summary": "Rollback is missing.",
            "findings": [],
            "uncertainties": [],
            "coverage": {"reviewed": ["plan.md"], "not_reviewed": []},
        }
        consult = {
            "summary": "Two approaches remain.",
            "options": [],
            "recommendation": "Run the smaller experiment first.",
            "assumptions": [],
            "risks": [],
            "uncertainties": [],
            "next_checks": [],
        }
        for mode, response in (("review", review), ("consult", consult)):
            envelope = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "11111111-1111-4111-8111-111111111111",
                "structured_output": response,
            }
            parsed, parsed_envelope = claude.parse_output(
                json.dumps(envelope), 0, "", mode
            )
            self.assertEqual(parsed, response)
            self.assertEqual(parsed_envelope["type"], "result")


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.store = ReceiptStore(self.root / "data")
        self.service = server.Service(self.store)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_invoke_is_idempotent_and_spawns_only_once(self) -> None:
        arguments = request_for(self.cwd)
        with patch.object(self.service, "_spawn_worker") as spawn:
            first = self.service.invoke(arguments)
            second = self.service.invoke(arguments)

        self.assertEqual(first["receipt_id"], second["receipt_id"])
        self.assertEqual(first["request_hash"], second["request_hash"])
        spawn.assert_called_once_with(first["receipt_id"])

    def test_same_invocation_with_changed_request_conflicts(self) -> None:
        with patch.object(self.service, "_spawn_worker"):
            self.service.invoke(request_for(self.cwd))
            with self.assertRaises(IdempotencyConflictError):
                self.service.invoke(request_for(self.cwd, content="changed"))

    def test_concurrent_replay_and_lost_response_claim_one_dispatch(self) -> None:
        arguments = request_for(self.cwd, invocation_id="concurrent-invoke")
        barrier = threading.Barrier(8)
        results: list[dict[str, object]] = []
        errors: list[BaseException] = []

        def invoke() -> None:
            try:
                barrier.wait(timeout=3)
                results.append(self.service.invoke(arguments))
            except BaseException as exc:  # collected and asserted in the main thread
                errors.append(exc)

        with patch.object(self.service, "_spawn_worker") as spawn:
            threads = [threading.Thread(target=invoke) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            # Model a lost first response by replaying without inspecting it.
            replay = self.service.invoke(arguments)

        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 8)
        receipt_ids = {result["receipt_id"] for result in results}
        receipt_ids.add(replay["receipt_id"])
        self.assertEqual(len(receipt_ids), 1)
        spawn.assert_called_once_with(replay["receipt_id"])

    def test_status_is_small_and_never_contains_answer_or_request(self) -> None:
        secret = "STATUS-MUST-NOT-CONTAIN-THIS"
        receipt = self.store.reserve(
            "large-answer",
            {"secret": secret},
            purpose="review",
            cwd=self.cwd,
        )
        answer = {"summary": "z" * 100_000}
        self.store.seal_answer(receipt["receipt_id"], answer)

        status = self.service.status({"receipt_id": receipt["receipt_id"]})
        encoded = json.dumps(status)

        self.assertLess(len(encoded), 2_000)
        self.assertNotIn(secret, encoded)
        self.assertNotIn("z" * 100, encoded)
        canonical = json.dumps(answer, sort_keys=True, separators=(",", ":"))
        self.assertEqual(status["answer"]["chars"], len(canonical))

    def test_cancel_is_idempotent(self) -> None:
        receipt = self.store.reserve(
            "cancel-me", {"question": "stop"}, purpose="review", cwd=self.cwd
        )

        first = self.service.cancel({"receipt_id": receipt["receipt_id"]})
        second = self.service.cancel({"receipt_id": receipt["receipt_id"]})

        self.assertTrue(first["cancel_requested"])
        self.assertTrue(second["cancel_requested"])

    def test_stale_claim_becomes_terminal_instead_of_hanging_forever(self) -> None:
        arguments = request_for(self.cwd, invocation_id="stale-dispatch")
        with patch.object(self.service, "_spawn_worker"):
            receipt = self.service.invoke(arguments)

        connection = self.store._connect()
        try:
            connection.execute(
                """
                UPDATE receipts
                SET heartbeat_at = '2000-01-01T00:00:00.000Z',
                    updated_at = '2000-01-01T00:00:00.000Z'
                WHERE receipt_id = ?
                """,
                (receipt["receipt_id"],),
            )
        finally:
            connection.close()

        status = self.service.status({"receipt_id": receipt["receipt_id"]})

        self.assertEqual(status["state"], "indeterminate")
        self.assertTrue(status["done"])
        self.assertFalse(status["retry_safe"])
        self.assertEqual(status["error"]["code"], "STALE_WORKER")

    def test_future_heartbeat_without_live_worker_fails_closed(self) -> None:
        arguments = request_for(self.cwd, invocation_id="future-heartbeat")
        with patch.object(self.service, "_spawn_worker"):
            receipt = self.service.invoke(arguments)
        future = (
            (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        )
        connection = self.store._connect()
        try:
            connection.execute(
                """
                UPDATE receipts SET heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (future, future, receipt["receipt_id"]),
            )
        finally:
            connection.close()

        status = self.service.status({"receipt_id": receipt["receipt_id"]})

        self.assertEqual(status["state"], "indeterminate")
        self.assertEqual(status["error"]["code"], "STALE_WORKER")


class StubService:
    def invoke(self, arguments: dict[str, object]) -> dict[str, object]:
        return {"receipt_id": "a" * 32, "state": "accepted"}

    def status(self, arguments: dict[str, object]) -> dict[str, object]:
        return {
            "receipt_id": arguments["receipt_id"],
            "state": "running",
            "done": False,
        }

    def read(self, arguments: dict[str, object]) -> dict[str, object]:
        return {
            "receipt_id": arguments["receipt_id"],
            "cursor": 0,
            "chunk": "UNIQUE-LARGE-CHUNK",
            "next_cursor": 18,
            "eof": True,
            "total_chars": 18,
            "sha256": "f" * 64,
        }

    def cancel(self, arguments: dict[str, object]) -> dict[str, object]:
        return {"receipt_id": arguments["receipt_id"], "cancel_requested": True}


class ProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = StubService()

    def call(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        response = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            self.service,
        )
        assert response is not None
        return response

    def test_tools_list_exposes_exactly_four_v02_tools(self) -> None:
        response = server.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.service
        )
        assert response is not None
        self.assertEqual(
            [tool["name"] for tool in response["result"]["tools"]],
            ["invoke", "status", "read", "cancel"],
        )

    def test_all_four_tools_route_to_the_service(self) -> None:
        invoke = self.call("invoke", {})
        status = self.call("status", {"receipt_id": "a" * 32})
        read = self.call("read", {"receipt_id": "a" * 32})
        cancel = self.call("cancel", {"receipt_id": "a" * 32})

        self.assertEqual(
            json.loads(invoke["result"]["content"][0]["text"])["state"],
            "accepted",
        )
        self.assertEqual(
            json.loads(status["result"]["content"][0]["text"])["state"],
            "running",
        )
        self.assertIn("chunk", json.loads(read["result"]["content"][0]["text"]))
        self.assertTrue(
            json.loads(cancel["result"]["content"][0]["text"])["cancel_requested"]
        )

    def test_read_chunk_occurs_once_on_the_mcp_wire(self) -> None:
        response = self.call("read", {"receipt_id": "a" * 32})

        result = response["result"]
        self.assertNotIn("chunk", result["structuredContent"])
        wire = json.dumps(response, separators=(",", ":"))
        self.assertEqual(wire.count("UNIQUE-LARGE-CHUNK"), 1)

    def test_status_response_has_no_answer_chunk(self) -> None:
        response = self.call("status", {"receipt_id": "a" * 32})

        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertNotIn("chunk", payload)
        self.assertLess(len(json.dumps(response)), 2_000)

    def test_initialize_and_legacy_protocol(self) -> None:
        session = server.ProtocolSession()
        initialized = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            self.service,
            session,
        )
        assert initialized is not None
        self.assertEqual(initialized["result"]["protocolVersion"], "2024-11-05")
        response = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "status",
                    "arguments": {"receipt_id": "a" * 32},
                },
            },
            self.service,
            session,
        )
        assert response is not None
        self.assertNotIn("structuredContent", response["result"])

    def test_non_object_request_and_params_return_jsonrpc_errors(self) -> None:
        invalid_request = server.handle_request(["not", "an", "object"], self.service)
        self.assertIsNotNone(invalid_request)
        self.assertEqual(invalid_request["error"]["code"], -32600)

        invalid_params = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": ["not", "an", "object"],
            },
            self.service,
        )
        self.assertIsNotNone(invalid_params)
        self.assertEqual(invalid_params["id"], 7)
        self.assertEqual(invalid_params["error"]["code"], -32602)

        for request in (
            {"jsonrpc": "1.0", "id": 8, "method": "ping"},
            {"id": 9, "method": "ping"},
            {"jsonrpc": "2.0", "id": 10, "method": 42},
        ):
            invalid_envelope = server.handle_request(request, self.service)
            self.assertIsNotNone(invalid_envelope)
            self.assertEqual(invalid_envelope["error"]["code"], -32600)

    def test_invalid_jsonrpc_message_does_not_stop_stdio_server(self) -> None:
        ping = {"jsonrpc": "2.0", "id": 9, "method": "ping"}
        stdin = io.BytesIO(
            b'["not","an","object"]\n'
            + json.dumps(ping, separators=(",", ":")).encode("utf-8")
            + b"\n"
        )
        stdout = io.BytesIO()

        server.serve(stdin, stdout, self.service)

        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"]["code"], -32600)
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_read_and_write_both_mcp_framings(self) -> None:
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        ndjson = io.BytesIO((json.dumps(request) + "\n").encode())
        parsed, is_ndjson = server.read_message(ndjson)
        self.assertEqual(parsed, request)
        self.assertTrue(is_ndjson)

        body = json.dumps(request).encode()
        framed = io.BytesIO(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        parsed, is_ndjson = server.read_message(framed)
        self.assertEqual(parsed, request)
        self.assertFalse(is_ndjson)

        output = io.BytesIO()
        server.write_message(output, {"ok": True}, False)
        self.assertTrue(output.getvalue().startswith(b"Content-Length:"))


if __name__ == "__main__":
    unittest.main()
