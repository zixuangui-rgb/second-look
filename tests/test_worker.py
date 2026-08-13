from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FAKE_CLAUDE = ROOT / "tests" / "fixtures" / "fake_claude.py"

import sys

sys.path.insert(0, str(SRC))

import second_look.worker as worker_module
from second_look.claude import validate_request
from second_look.receipts import ReceiptStore
from second_look.server import Service
from second_look.worker import Worker


def invoke_request(
    cwd: Path,
    invocation_id: str,
    *,
    mode: str = "review",
    content: str = "Inspect this exact material.",
) -> dict[str, object]:
    return {
        "invocation_id": invocation_id,
        "mode": mode,
        "stance": "balanced",
        "objective": "Obtain an independent opinion",
        "question": "What materially matters?",
        "constraints": ["Cite evidence"],
        "cwd": str(cwd),
        "materials": [{"kind": "text", "name": "artifact.md", "content": content}],
    }


class IntegrationHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data_dir = self.root / "second-look-data"
        self.fake_state = self.root / "fake-state"
        self.plan_path = self.root / "plan.json"
        pythonpath = str(SRC)
        inherited = os.environ.get("PYTHONPATH")
        if inherited:
            pythonpath = f"{pythonpath}{os.pathsep}{inherited}"
        self.environment_patch = patch.dict(
            os.environ,
            {
                "SECOND_LOOK_DATA_DIR": str(self.data_dir),
                "SECOND_LOOK_CLAUDE_BIN": str(FAKE_CLAUDE),
                "FAKE_CLAUDE_STATE_DIR": str(self.fake_state),
                "FAKE_CLAUDE_PLAN": str(self.plan_path),
                "PYTHONPATH": pythonpath,
            },
        )
        self.environment_patch.start()
        self.store = ReceiptStore(self.data_dir)

    def tearDown(self) -> None:
        self.environment_patch.stop()
        self.temporary_directory.cleanup()

    def write_plan(self, steps: list[dict[str, object]]) -> None:
        self.plan_path.write_text(json.dumps({"steps": steps}), encoding="utf-8")

    def reserve(
        self,
        invocation_id: str,
        *,
        mode: str = "review",
        content: str = "Inspect this exact material.",
    ) -> dict[str, object]:
        request = validate_request(
            invoke_request(self.project, invocation_id, mode=mode, content=content)
        )
        receipt = self.store.reserve(
            request["invocation_id"],
            request,
            purpose=request["mode"],
            cwd=request["cwd"],
        )
        self.assertTrue(self.store.claim_dispatch(receipt["receipt_id"]))
        return self.store.status(receipt["receipt_id"])

    def fake_calls(self, kind: str = "provider") -> list[sqlite3.Row]:
        database = self.fake_state / "calls.sqlite3"
        if not database.exists():
            return []
        connection = sqlite3.connect(database, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            return list(
                connection.execute(
                    "SELECT * FROM calls WHERE kind = ? ORDER BY id", (kind,)
                )
            )
        finally:
            connection.close()

    def wait_for_provider_calls(self, count: int, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if len(self.fake_calls()) >= count:
                    return
            except sqlite3.OperationalError:
                pass
            time.sleep(0.01)
        self.fail(f"Fake Claude did not record {count} provider calls")

    def wait_for_terminal(
        self, receipt_id: str, timeout: float = 10
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.store.status(receipt_id)
            if status["done"]:
                return status
            time.sleep(0.01)
        self.fail(f"Receipt {receipt_id} did not become terminal")


class WorkerIntegrationTests(IntegrationHarness):
    def test_cancel_before_initial_attempt_finishes_cancelled(self) -> None:
        self.write_plan([{"action": "success", "summary": "must not run"}])
        receipt = self.reserve("cancel-before-initial-attempt")

        self.store.request_cancel(receipt["receipt_id"])
        Worker(self.store, receipt["receipt_id"]).run()

        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "cancelled")
        self.assertTrue(status["done"])
        self.assertTrue(status["cancel_requested"])
        self.assertFalse(status["retry_safe"])
        self.assertEqual(self.store.attempts(receipt["receipt_id"]), [])
        self.assertEqual(self.fake_calls(), [])

    def test_changed_path_material_fails_closed_before_claude_runs(self) -> None:
        self.write_plan([{"action": "success", "summary": "must not run"}])
        material = self.project / "artifact.txt"
        material.write_text("before", encoding="utf-8")
        request = validate_request(
            {
                "invocation_id": "changed-path-material",
                "mode": "review",
                "stance": "balanced",
                "objective": "Review a stable artifact",
                "question": "Did this exact artifact pass review?",
                "constraints": [],
                "cwd": str(self.project),
                "materials": [{"kind": "path", "path": str(material)}],
            }
        )
        receipt = self.store.reserve(
            request["invocation_id"],
            request,
            purpose=request["mode"],
            cwd=request["cwd"],
        )
        self.assertTrue(self.store.claim_dispatch(receipt["receipt_id"]))

        # Keep the byte length constant so only a content-hash check catches it.
        material.write_text("after!", encoding="utf-8")
        Worker(self.store, receipt["receipt_id"]).run()

        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"]["code"], "MATERIAL_CHANGED")
        self.assertFalse(status["retry_safe"])
        self.assertEqual(self.store.attempts(receipt["receipt_id"]), [])
        self.assertEqual(self.fake_calls(), [])

    def test_external_path_material_does_not_expose_its_parent(self) -> None:
        self.write_plan([{"action": "success", "summary": "snapshot reviewed"}])
        external_directory = self.root / "external"
        external_directory.mkdir()
        material = external_directory / "artifact.txt"
        material.write_text("review me", encoding="utf-8")
        secret = external_directory / "unrelated-secret.txt"
        secret.write_text("do not expose", encoding="utf-8")
        request = validate_request(
            {
                "invocation_id": "external-path-material",
                "mode": "review",
                "stance": "balanced",
                "objective": "Review one external artifact",
                "question": "Does this artifact have material problems?",
                "constraints": [],
                "cwd": str(self.project),
                "materials": [{"kind": "path", "path": str(material)}],
            }
        )
        receipt = self.store.reserve(
            request["invocation_id"],
            request,
            purpose=request["mode"],
            cwd=request["cwd"],
        )
        self.assertTrue(self.store.claim_dispatch(receipt["receipt_id"]))

        Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(self.store.status(receipt["receipt_id"])["state"], "succeeded")
        argv = json.loads(self.fake_calls()[0]["argv_json"])
        add_dirs = [
            argv[index + 1]
            for index, argument in enumerate(argv)
            if argument == "--add-dir"
        ]
        expected_inputs = (
            self.data_dir / "receipts" / receipt["receipt_id"] / "inputs"
        ).resolve()
        self.assertEqual(add_dirs, [str(expected_inputs)])
        self.assertNotIn(str(external_directory.resolve()), argv)
        self.assertNotIn(str(secret.resolve()), argv)

    def test_review_success_seals_canonical_answer(self) -> None:
        self.write_plan([{"action": "success", "summary": "review complete"}])
        receipt = self.reserve("worker-review")

        return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 0)
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "succeeded")
        answer = json.loads(
            self.store.read_answer(receipt["receipt_id"], max_chars=32_000)["chunk"]
        )
        self.assertEqual(answer["mode"], "review")
        self.assertEqual(answer["response"]["summary"], "review complete")
        self.assertEqual(answer["provenance"]["permission_mode"], "plan")
        self.assertEqual(answer["provenance"]["tools"], "default")
        calls = self.fake_calls()
        self.assertEqual(len(calls), 1)
        argv = json.loads(calls[0]["argv_json"])
        self.assertNotIn("--tools", argv)
        self.assertIn("--session-id", argv)

    def test_consult_success_uses_consultation_schema(self) -> None:
        self.write_plan([{"action": "success", "summary": "consult complete"}])
        receipt = self.reserve("worker-consult", mode="consult")

        return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 0)
        answer = json.loads(
            self.store.read_answer(receipt["receipt_id"], max_chars=32_000)["chunk"]
        )
        self.assertEqual(answer["mode"], "consult")
        self.assertEqual(answer["response"]["summary"], "consult complete")
        self.assertIn("recommendation", answer["response"])

    def test_three_malformed_turns_then_third_resume_succeeds(self) -> None:
        self.write_plan(
            [
                {"action": "malformed"},
                {"action": "malformed"},
                {"action": "malformed"},
                {"action": "success", "summary": "third resume recovered"},
            ]
        )
        receipt = self.reserve("recover-on-third-resume")
        session_id = self.store.load_receipt(receipt["receipt_id"])["claude_session_id"]

        return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 0)
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "succeeded")
        self.assertEqual(status["resume_count"], 3)
        self.assertNotIn("error", status)
        self.assertFalse(status["retry_safe"])
        calls = self.fake_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual([row["is_resume"] for row in calls], [0, 1, 1, 1])
        self.assertEqual({row["session_id"] for row in calls}, {session_id})
        argv = [json.loads(row["argv_json"]) for row in calls]
        self.assertIn("--session-id", argv[0])
        self.assertTrue(all("--resume" in item for item in argv[1:]))
        self.assertTrue(all("--continue" not in item for item in argv))
        attempts = self.store.attempts(receipt["receipt_id"])
        self.assertEqual(
            [attempt["state"] for attempt in attempts],
            ["failed", "failed", "failed", "succeeded"],
        )

    def test_four_malformed_turns_stop_after_three_resumes(self) -> None:
        self.write_plan([{"action": "malformed"}] * 4)
        receipt = self.reserve("resume-exhausted")

        return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 1)
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["resume_count"], 3)
        self.assertEqual(status["error"]["code"], "RESUME_EXHAUSTED")
        self.assertFalse(status["retry_safe"])
        self.assertEqual(len(self.fake_calls()), 4)

    def test_cancel_stops_a_running_claude_without_resume(self) -> None:
        self.write_plan([{"action": "hang", "seconds": 30}])
        receipt = self.reserve("cancel-running")
        result: list[int] = []
        worker_thread = threading.Thread(
            target=lambda: result.append(
                Worker(self.store, receipt["receipt_id"]).run()
            )
        )
        worker_thread.start()
        self.wait_for_provider_calls(1)

        self.store.request_cancel(receipt["receipt_id"])
        worker_thread.join(timeout=5)

        self.assertFalse(worker_thread.is_alive())
        self.assertEqual(result, [1])
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "cancelled")
        self.assertTrue(status["cancel_requested"])
        self.assertEqual(len(self.fake_calls()), 1)

    def test_timeout_is_terminal_and_never_resumes(self) -> None:
        self.write_plan([{"action": "hang", "seconds": 30}])
        receipt = self.reserve("timeout-running")

        with patch.dict(os.environ, {"SECOND_LOOK_TIMEOUT_SECONDS": "0.2"}):
            return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 1)
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "timed_out")
        self.assertEqual(status["error"]["code"], "CLAUDE_TIMEOUT")
        self.assertFalse(status["retry_safe"])
        self.assertEqual(status["resume_count"], 0)
        self.assertEqual(len(self.fake_calls()), 1)

    def test_success_without_expected_session_id_is_never_accepted(self) -> None:
        self.write_plan([{"action": "success", "summary": "missing id"}] * 4)
        receipt = self.reserve("missing-session-id")
        original_parse = worker_module.parse_output

        def without_session(*args, **kwargs):
            answer, envelope = original_parse(*args, **kwargs)
            envelope.pop("session_id", None)
            return answer, envelope

        with patch("second_look.worker.parse_output", side_effect=without_session):
            return_code = Worker(self.store, receipt["receipt_id"]).run()

        self.assertEqual(return_code, 1)
        status = self.store.status(receipt["receipt_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"]["code"], "SESSION_MISMATCH")
        self.assertEqual(len(self.fake_calls()), 1)


class DetachedServiceTests(IntegrationHarness):
    def test_real_service_and_fake_claude_complete_after_detached_spawn(self) -> None:
        self.write_plan([{"action": "success", "summary": "detached success"}])
        service = Service(self.store)

        # The service intentionally drops the detached worker's Popen handle.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            receipt = service.invoke(
                invoke_request(self.project, "detached-service-success")
            )
        status = self.wait_for_terminal(receipt["receipt_id"])

        self.assertEqual(status["state"], "succeeded")
        answer = json.loads(
            service.read({"receipt_id": receipt["receipt_id"], "max_chars": 32_000})[
                "chunk"
            ]
        )
        self.assertEqual(answer["response"]["summary"], "detached success")
        self.assertEqual(len(self.fake_calls()), 1)


if __name__ == "__main__":
    unittest.main()
