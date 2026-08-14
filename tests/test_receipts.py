from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from second_look.receipts import (
    AnswerNotReadyError,
    IdempotencyConflictError,
    ReceiptError,
    ReceiptStore,
    ResumeLimitError,
    StateConflictError,
)


class ReceiptStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "data"
        self.store = ReceiptStore(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def reserve(self, invocation_id: str = "invoke-1", **request):
        return self.store.reserve(
            invocation_id,
            request or {"question": "Check this"},
            purpose="review",
            cwd=self.temp.name,
            claude_session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        )

    def test_initializes_private_wal_database(self) -> None:
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store.database_path.stat().st_mode), 0o600)
        connection = self.store._connect()
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "wal"
            )
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
        finally:
            connection.close()

    def test_exact_invocation_replay_returns_original_receipt(self) -> None:
        first = self.reserve()
        second = self.reserve()
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["receipt_id"], second["receipt_id"])
        self.assertEqual(first["request_hash"], second["request_hash"])

    def test_invocation_replay_with_different_input_conflicts(self) -> None:
        self.reserve()
        with self.assertRaises(IdempotencyConflictError):
            self.reserve(question="A different question")

    def test_hash_covers_purpose_and_cwd(self) -> None:
        self.reserve()
        with self.assertRaises(IdempotencyConflictError):
            self.store.reserve(
                "invoke-1",
                {"question": "Check this"},
                purpose="consult",
                cwd=self.temp.name,
            )

    def test_load_receipt_keeps_request_out_of_public_status(self) -> None:
        receipt = self.reserve(secret="private material")
        status = self.store.status(receipt["receipt_id"])
        loaded = self.store.load_receipt(receipt["receipt_id"])
        self.assertNotIn("request", status)
        self.assertNotIn("cwd", status)
        self.assertEqual(loaded["request"], {"secret": "private material"})
        self.assertEqual(
            loaded["claude_session_id"], "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        )

    def test_cancel_flag_is_durable_and_idempotent(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        first = self.store.request_cancel(receipt_id)
        second = ReceiptStore(self.root).request_cancel(receipt_id)
        self.assertTrue(first["cancel_requested"])
        self.assertTrue(second["cancel_requested"])
        self.assertFalse(second["done"])
        with self.assertRaisesRegex(StateConflictError, "cancellation"):
            self.store.begin_attempt(receipt_id, "initial")

    def test_dispatch_claim_is_atomic_and_at_most_once(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.assertTrue(self.store.claim_dispatch(receipt_id))
        self.assertFalse(ReceiptStore(self.root).claim_dispatch(receipt_id))
        self.assertEqual(self.store.status(receipt_id)["state"], "starting")

    def test_attempt_lifecycle_and_three_durable_resume_slots(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.claim_dispatch(receipt_id)
        initial = self.store.begin_attempt(receipt_id, "initial", worker_pid=123)
        self.assertEqual((initial["attempt_no"], initial["kind"]), (0, "initial"))
        running = self.store.mark_attempt_running(receipt_id, 0, claude_pid=456)
        self.assertEqual(running["state"], "running")
        self.store.heartbeat(receipt_id, 0)
        self.store.finish_attempt(receipt_id, 0, "failed", exit_code=1)

        for expected_attempt in range(1, 4):
            attempt = self.store.begin_attempt(receipt_id, "resume", worker_pid=123)
            self.assertEqual(attempt["attempt_no"], expected_attempt)
            self.assertEqual(attempt["kind"], "resume")
            self.store.mark_attempt_running(
                receipt_id,
                expected_attempt,
                claude_pid=456 + expected_attempt,
            )
            self.store.finish_attempt(
                receipt_id, expected_attempt, "failed", exit_code=1
            )

        with self.assertRaises(ResumeLimitError):
            self.store.begin_attempt(receipt_id, "resume")
        status = self.store.status(receipt_id)
        self.assertEqual(status["resume_count"], 3)
        self.assertEqual(
            [item["attempt_no"] for item in self.store.attempts(receipt_id)],
            [0, 1, 2, 3],
        )

    def test_active_attempt_cannot_be_duplicated_or_resumed(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.claim_dispatch(receipt_id)
        self.store.begin_attempt(receipt_id, "initial")
        with self.assertRaisesRegex(StateConflictError, "initial"):
            self.store.begin_attempt(receipt_id, "initial")
        with self.assertRaisesRegex(StateConflictError, "still active"):
            self.store.begin_attempt(receipt_id, "resume")

    def test_completed_attempt_is_not_resumable(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.claim_dispatch(receipt_id)
        self.store.begin_attempt(receipt_id, "initial")
        self.store.finish_attempt(receipt_id, 0, "succeeded")
        with self.assertRaisesRegex(StateConflictError, "not safe"):
            self.store.begin_attempt(receipt_id, "resume")

    def test_transition_is_compare_and_set_and_terminal(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        started = self.store.transition(receipt_id, "starting", expected="accepted")
        self.assertEqual(started["state"], "starting")
        with self.assertRaisesRegex(StateConflictError, "expected"):
            self.store.transition(receipt_id, "running", expected="accepted")
        failed = self.store.transition(
            receipt_id,
            "failed",
            expected="starting",
            error_code="spawn_failed",
            error_message="Claude did not start",
            retry_safe=False,
        )
        self.assertTrue(failed["done"])
        self.assertEqual(failed["error"]["code"], "spawn_failed")
        self.assertFalse(failed["retry_safe"])
        with self.assertRaises(StateConflictError):
            self.store.transition(receipt_id, "running")

    def test_answer_is_atomically_sealed_and_read_in_unicode_chunks(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        answer = {"summary": "你好 Claude", "findings": []}
        status = self.store.seal_answer(receipt_id, answer)
        self.assertEqual(status["state"], "succeeded")
        answer_path = self.root / "receipts" / receipt_id / "answer.json"
        raw = answer_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), answer)
        self.assertEqual(
            status["answer"]["sha256"], hashlib.sha256(raw.encode()).hexdigest()
        )
        self.assertFalse(list(answer_path.parent.glob("answer.json.part.*")))

        chunks = []
        cursor = 0
        while True:
            result = self.store.read_answer(receipt_id, cursor=cursor, max_chars=4)
            chunks.append(result["chunk"])
            cursor = result["next_cursor"]
            if result["eof"]:
                break
        self.assertEqual("".join(chunks), raw)

    def test_status_exposes_sealed_review_semantics_without_schema_change(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.seal_answer(
            receipt_id,
            {
                "review_outcome": "incomplete_review",
                "effective_conclusion": "cannot_judge",
                "verified_coverage": {
                    "required": ["package/a.py", "package/b.py"],
                    "reviewed": ["package/a.py"],
                    "missing": ["package/b.py"],
                    "unexpected": ["package/b.py (unreadable)"],
                    "complete": False,
                },
                "response": {"conclusion": "concerns_found"},
            },
        )

        status = ReceiptStore(self.root).status(receipt_id)

        self.assertEqual(status["state"], "succeeded")
        self.assertTrue(status["answer"]["available"])
        self.assertEqual(status["answer"]["review_outcome"], "incomplete_review")
        self.assertEqual(status["answer"]["effective_conclusion"], "cannot_judge")
        self.assertEqual(
            status["answer"]["verified_coverage"],
            {
                "required": 2,
                "reviewed": 1,
                "missing": 1,
                "unexpected": 1,
                "complete": False,
            },
        )

    def test_status_survives_missing_answer_but_read_remains_strict(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.seal_answer(receipt_id, {"answer": "sealed"})
        answer_path = self.root / "receipts" / receipt_id / "answer.json"
        answer_path.unlink()

        status = self.store.status(receipt_id)

        self.assertEqual(status["state"], "succeeded")
        self.assertFalse(status["answer"]["available"])
        self.assertEqual(status["answer"]["integrity"], "unavailable")
        self.assertEqual(status["answer"]["integrity_error_code"], "ReceiptError")
        with self.assertRaisesRegex(ReceiptError, "cannot read sealed answer"):
            self.store.read_answer(receipt_id)
        replay = self.reserve()
        self.assertEqual(replay["receipt_id"], receipt_id)
        self.assertFalse(replay["created"])

    def test_seal_is_idempotent_but_rejects_different_answer(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        first = self.store.seal_answer(receipt_id, {"answer": 1})
        second = self.store.seal_answer(receipt_id, {"answer": 1})
        self.assertEqual(first["answer"], second["answer"])
        with self.assertRaisesRegex(StateConflictError, "different"):
            self.store.seal_answer(receipt_id, {"answer": 2})

    def test_finalize_recovers_rename_before_database_commit(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        answer = {"answer": "recovered"}
        raw = json.dumps(
            answer, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(raw.encode()).hexdigest()
        answer_path = self.root / "receipts" / receipt_id / "answer.json"
        answer_path.write_text(raw, encoding="utf-8")
        connection = sqlite3.connect(self.store.database_path)
        try:
            connection.execute(
                """
                UPDATE receipts SET state = 'sealing', answer_path = ?,
                    answer_chars = ?, answer_sha256 = ? WHERE receipt_id = ?
                """,
                (f"receipts/{receipt_id}/answer.json", len(raw), digest, receipt_id),
            )
            connection.commit()
        finally:
            connection.close()
        recovered = self.store.finalize_answer(receipt_id)
        self.assertEqual(recovered["state"], "succeeded")
        self.assertEqual(
            json.loads(self.store.read_answer(receipt_id)["chunk"]), answer
        )

    def test_cancel_during_seal_finishes_cancelled_instead_of_sticking(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        answer = {"answer": "sealed but cancelled"}
        raw = json.dumps(
            answer, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(raw.encode()).hexdigest()
        answer_path = self.root / "receipts" / receipt_id / "answer.json"
        answer_path.write_text(raw, encoding="utf-8")
        connection = sqlite3.connect(self.store.database_path)
        try:
            connection.execute(
                """
                UPDATE receipts SET state = 'sealing', cancel_requested = 1,
                    answer_path = ?, answer_chars = ?, answer_sha256 = ?
                WHERE receipt_id = ?
                """,
                (f"receipts/{receipt_id}/answer.json", len(raw), digest, receipt_id),
            )
            connection.commit()
        finally:
            connection.close()

        cancelled = self.store.finalize_answer(receipt_id)

        self.assertEqual(cancelled["state"], "cancelled")
        self.assertTrue(cancelled["done"])
        self.assertEqual(cancelled["error"]["code"], "CANCELLED")
        self.assertEqual(self.store.reconcile_stale(receipt_id)["state"], "cancelled")

    def test_cancel_immediately_before_seal_finishes_cancelled(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        self.store.claim_dispatch(receipt_id)
        self.store.begin_attempt(receipt_id, "initial")
        self.store.mark_attempt_running(receipt_id, 0, claude_pid=123)
        self.store.finish_attempt(receipt_id, 0, "succeeded", exit_code=0)
        self.store.request_cancel(receipt_id)

        cancelled = self.store.seal_answer(receipt_id, {"answer": "ready"})

        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["error"]["code"], "CANCELLED")
        self.assertFalse((self.root / "receipts" / receipt_id / "answer.json").exists())

    def test_read_rejects_unsealed_and_tampered_answers(self) -> None:
        receipt_id = self.reserve()["receipt_id"]
        with self.assertRaises(AnswerNotReadyError):
            self.store.read_answer(receipt_id)
        self.store.seal_answer(receipt_id, {"answer": "ok"})
        answer_path = self.root / "receipts" / receipt_id / "answer.json"
        answer_path.write_text('{"answer":"tampered"}', encoding="utf-8")
        with self.assertRaisesRegex(StateConflictError, "hash"):
            self.store.read_answer(receipt_id)

    def test_validates_ids_and_read_bounds(self) -> None:
        with self.assertRaisesRegex(ReceiptError, "receipt_id"):
            self.store.status("../../secret")
        receipt_id = self.reserve()["receipt_id"]
        self.store.seal_answer(receipt_id, {"ok": True})
        with self.assertRaisesRegex(ReceiptError, "cursor"):
            self.store.read_answer(receipt_id, cursor=-1)
        with self.assertRaisesRegex(ReceiptError, "max_chars"):
            self.store.read_answer(receipt_id, max_chars=0)


if __name__ == "__main__":
    unittest.main()
