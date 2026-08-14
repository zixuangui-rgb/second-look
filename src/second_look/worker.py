"""Detached worker for one durable SecondLook receipt."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from second_look.claude import (
    SecondLookError,
    build_command,
    build_initial_prompt,
    build_resume_prompt,
    enumerate_directory_material,
    is_recoverable_failure,
    parse_output,
    preflight_claude,
)
from second_look.receipts import ReceiptError, ReceiptStore, ResumeLimitError

DEFAULT_TIMEOUT_SECONDS = 1800
HEARTBEAT_SECONDS = 1.0
POLL_SECONDS = 0.1


def _positive_timeout() -> float:
    raw = os.environ.get("SECOND_LOOK_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
    try:
        value = float(raw)
    except ValueError as exc:
        raise SecondLookError(
            "SECOND_LOOK_TIMEOUT_SECONDS must be a number", code="CONFIG_ERROR"
        ) from exc
    if value <= 0:
        raise SecondLookError(
            "SECOND_LOOK_TIMEOUT_SECONDS must be positive", code="CONFIG_ERROR"
        )
    return value


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=2)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        if process.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass


def _write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _copy_private(
    source: Path,
    destination: Path,
    store: ReceiptStore,
    receipt_id: str,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size_bytes = 0
    last_check = time.monotonic()
    source_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        source_flags |= os.O_NOFOLLOW
    source_descriptor = -1
    descriptor = -1
    try:
        source_descriptor = os.open(source, source_flags)
        if not stat.S_ISREG(os.fstat(source_descriptor).st_mode):
            raise OSError(f"Material is not a regular file: {source}")
        descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with (
            os.fdopen(source_descriptor, "rb") as input_stream,
            os.fdopen(descriptor, "wb") as output_stream,
        ):
            source_descriptor = -1
            descriptor = -1
            for chunk in iter(lambda: input_stream.read(1024 * 1024), b""):
                output_stream.write(chunk)
                digest.update(chunk)
                size_bytes += len(chunk)
                now = time.monotonic()
                if now - last_check >= HEARTBEAT_SECONDS:
                    if store.is_cancel_requested(receipt_id):
                        raise SecondLookError("Cancelled by caller", code="CANCELLED")
                    store.register_worker(receipt_id, os.getpid())
                    last_check = now
            output_stream.flush()
            os.fsync(output_stream.fileno())
    finally:
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if descriptor >= 0:
            os.close(descriptor)
    return size_bytes, digest.hexdigest()


def _snapshot_materials(
    store: ReceiptStore, receipt_id: str, request: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Freeze declared materials while leaving the workspace available for inspection."""
    inputs = store.receipts_root / receipt_id / "inputs"
    inputs.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        inputs.chmod(0o700)
    except OSError:
        pass
    prompt_materials: list[dict[str, Any]] = []
    add_dirs = {str(inputs)}
    for index, material in enumerate(request["materials"]):
        if material["kind"] == "directory":
            source_root = Path(material["path"])
            destination_root = inputs / f"{index:02d}"
            try:
                current = enumerate_directory_material(
                    source_root, material["include"], material["exclude"]
                )
                if any(
                    current[key] != material[key]
                    for key in ("files", "total_bytes", "manifest_sha256")
                ):
                    raise SecondLookError(
                        f"Directory material changed before review: {material['name']}",
                        code="MATERIAL_CHANGED",
                    )
                destination_root.mkdir(mode=0o700)
                for file in material["files"]:
                    relative_path = Path(*file["path"].split("/"))
                    destination = destination_root / relative_path
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    size_bytes, digest = _copy_private(
                        source_root / relative_path,
                        destination,
                        store,
                        receipt_id,
                    )
                    if size_bytes != file["size_bytes"] or digest != file["sha256"]:
                        raise SecondLookError(
                            f"Directory material changed before review: "
                            f"{material['name']}/{file['path']}",
                            code="MATERIAL_CHANGED",
                        )
                after_copy = enumerate_directory_material(
                    source_root, material["include"], material["exclude"]
                )
                if any(
                    after_copy[key] != material[key]
                    for key in ("files", "total_bytes", "manifest_sha256")
                ):
                    raise SecondLookError(
                        f"Directory material changed while it was being frozen: "
                        f"{material['name']}",
                        code="MATERIAL_CHANGED",
                    )
            except SecondLookError as exc:
                if exc.code == "MATERIAL_CHANGED":
                    raise
                raise SecondLookError(
                    f"Directory material changed or became unreadable before review: "
                    f"{material['name']}",
                    code="MATERIAL_CHANGED",
                ) from exc
            except OSError as exc:
                raise SecondLookError(
                    f"Directory material changed or became unreadable before review: "
                    f"{material['name']}",
                    code="MATERIAL_CHANGED",
                ) from exc
            if store.is_cancel_requested(receipt_id):
                raise SecondLookError("Cancelled by caller", code="CANCELLED")
            manifest_path = inputs / f"{index:02d}.manifest.json"
            manifest_document = {
                "name": material["name"],
                "snapshot_root": str(destination_root),
                "files": material["files"],
                "coverage_ids": [
                    f"{material['name']}/{file['path']}" for file in material["files"]
                ],
                "total_bytes": material["total_bytes"],
                "manifest_sha256": material["manifest_sha256"],
            }
            _write_private(
                manifest_path,
                json.dumps(
                    manifest_document,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8"),
            )
            prompt_materials.append(
                {
                    "name": material["name"],
                    "kind": "directory",
                    "snapshot_root": str(destination_root),
                    "include": material["include"],
                    "exclude": material["exclude"],
                    "must_review": material["must_review"],
                    "manifest_path": str(manifest_path),
                    "file_count": len(material["files"]),
                    "total_bytes": material["total_bytes"],
                    "manifest_sha256": material["manifest_sha256"],
                }
            )
            continue
        suffix = ""
        source: Path | None = None
        if material["kind"] == "path":
            source = Path(material["path"])
            suffix = source.suffix
        destination = inputs / f"{index:02d}{suffix}"
        try:
            if material["kind"] == "text":
                content = material["content"].encode("utf-8")
                _write_private(destination, content)
                size_bytes = len(content)
                digest = hashlib.sha256(content).hexdigest()
            else:
                assert source is not None
                size_bytes, digest = _copy_private(
                    source, destination, store, receipt_id
                )
        except OSError as exc:
            try:
                destination.unlink()
            except FileNotFoundError:
                pass
            raise SecondLookError(
                f"Material changed or became unreadable before review: {material['name']}",
                code="MATERIAL_CHANGED",
            ) from exc
        if store.is_cancel_requested(receipt_id):
            destination.unlink(missing_ok=True)
            raise SecondLookError("Cancelled by caller", code="CANCELLED")
        if size_bytes != material["size_bytes"] or digest != material["sha256"]:
            destination.unlink(missing_ok=True)
            raise SecondLookError(
                f"Material changed before review: {material['name']}",
                code="MATERIAL_CHANGED",
            )
        prompt_materials.append(
            {
                "name": material["name"],
                "kind": material["kind"],
                "snapshot_path": str(destination),
                "size_bytes": material["size_bytes"],
                "sha256": material["sha256"],
            }
        )
    return prompt_materials, sorted(add_dirs)


def _review_semantics(
    request: dict[str, Any], response: dict[str, Any]
) -> tuple[str, str | None, dict[str, Any]]:
    """Derive review completeness without altering Claude's raw response."""
    required_materials = [
        material
        for material in request["materials"]
        if material["kind"] == "directory" and material["must_review"]
    ]
    required = sorted(
        f"{material['name']}/{file['path']}"
        for material in required_materials
        for file in material["files"]
    )
    manifests = [
        {
            "name": material["name"],
            "files": len(material["files"]),
            "manifest_sha256": material["manifest_sha256"],
        }
        for material in required_materials
    ]
    if request["mode"] != "review" or not required_materials:
        return (
            "not_declared",
            response.get("conclusion") if request["mode"] == "review" else None,
            {
                "required": [],
                "reviewed": [],
                "missing": [],
                "unexpected": [],
                "complete": None,
                "manifests": [],
            },
        )

    coverage = response["coverage"]
    reported_reviewed = set(coverage["reviewed"])
    reported_not_reviewed = set(coverage["not_reviewed"])
    required_set = set(required)
    verified_reviewed = sorted(required_set & reported_reviewed - reported_not_reviewed)
    missing = sorted(required_set - set(verified_reviewed))
    unexpected = sorted((reported_reviewed | reported_not_reviewed) - required_set)
    complete = not missing and not unexpected
    return (
        "complete" if complete else "incomplete_review",
        response["conclusion"] if complete else "cannot_judge",
        {
            "required": required,
            "reviewed": verified_reviewed,
            "missing": missing,
            "unexpected": unexpected,
            "complete": complete,
            "manifests": manifests,
        },
    )


class Worker:
    def __init__(self, store: ReceiptStore, receipt_id: str) -> None:
        self.store = store
        self.receipt_id = receipt_id
        self._claude_version: str | None = None

    def run(self) -> int:
        receipt = self.store.load_receipt(self.receipt_id)
        request = receipt["request"]
        if receipt["state"] == "sealing":
            try:
                self.store.finalize_answer(self.receipt_id)
                return 0
            except ReceiptError as exc:
                self._terminal_from_store_error(exc)
                return 1
        if receipt["state"] != "starting" or receipt["attempt_no"] is not None:
            self._terminal_from_store_error(
                ReceiptError(
                    "Detached worker cannot safely recover an already-dispatched attempt"
                )
            )
            return 1
        try:
            self.store.register_worker(self.receipt_id, os.getpid())
        except ReceiptError as exc:
            self._terminal_from_store_error(exc)
            return 1
        if self.store.is_cancel_requested(self.receipt_id):
            self._finish_cancelled(0)
            return 0
        try:
            preflight = preflight_claude()
            self._claude_version = preflight["version"]
        except SecondLookError as exc:
            if self.store.is_cancel_requested(self.receipt_id):
                self._finish_cancelled(0)
                return 0
            self.store.transition(
                self.receipt_id,
                "failed",
                expected="starting",
                error_code=exc.code,
                error_message=str(exc),
                retry_safe=True,
            )
            return 1

        if self.store.is_cancel_requested(self.receipt_id):
            self._finish_cancelled(0)
            return 0
        try:
            prompt_materials, add_dirs = _snapshot_materials(
                self.store, self.receipt_id, request
            )
            timeout = _positive_timeout()
        except SecondLookError as exc:
            if self.store.is_cancel_requested(self.receipt_id):
                self._finish_cancelled(0)
                return 0
            self.store.transition(
                self.receipt_id,
                "failed",
                expected="starting",
                error_code=exc.code,
                error_message=str(exc),
                retry_safe=False,
            )
            return 1
        if self.store.is_cancel_requested(self.receipt_id):
            self._finish_cancelled(0)
            return 0
        initial_prompt = build_initial_prompt(request, prompt_materials)

        for attempt_no in range(4):
            kind = "initial" if attempt_no == 0 else "resume"
            try:
                attempt = self.store.begin_attempt(
                    self.receipt_id, kind, worker_pid=os.getpid()
                )
            except ResumeLimitError:
                self.store.transition(
                    self.receipt_id,
                    "failed",
                    expected={"running", "recovering", "starting"},
                    error_code="RESUME_EXHAUSTED",
                    error_message="Claude Code did not return a valid result after three resumes",
                    retry_safe=False,
                )
                return 1
            except ReceiptError as exc:
                if self.store.is_cancel_requested(self.receipt_id):
                    self._finish_cancelled(attempt_no)
                    return 0
                self._terminal_from_store_error(exc)
                return 1

            if self.store.is_cancel_requested(self.receipt_id):
                self._finish_cancelled(attempt_no)
                return 0

            prompt = (
                initial_prompt
                if attempt_no == 0
                else build_resume_prompt(request["mode"])
            )
            outcome = self._run_attempt(
                attempt,
                prompt,
                preflight["path"],
                request,
                receipt["claude_session_id"],
                add_dirs,
                timeout,
            )
            if outcome == "succeeded":
                return 0
            if outcome in {"cancelled", "timed_out", "terminal"}:
                return 1
            # A completed, recoverable bad turn continues with the next exact-session slot.

        self.store.transition(
            self.receipt_id,
            "failed",
            expected={"running", "recovering", "starting"},
            error_code="RESUME_EXHAUSTED",
            error_message="Claude Code did not return a valid result after three resumes",
            retry_safe=False,
        )
        return 1

    def _run_attempt(
        self,
        attempt: dict[str, Any],
        prompt: str,
        claude_bin: str,
        request: dict[str, Any],
        session_id: str,
        add_dirs: list[str],
        timeout: float,
    ) -> str:
        attempt_no = int(attempt["attempt_no"])
        events_path = self.store.root / attempt["events_path"]
        stderr_path = self.store.root / attempt["stderr_path"]
        command = build_command(
            claude_bin,
            mode=request["mode"],
            session_id=session_id,
            add_dirs=add_dirs,
            resume=attempt_no > 0,
        )
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=request["cwd"],
                shell=False,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            self.store.finish_attempt(
                self.receipt_id,
                attempt_no,
                "failed",
                error_code="CLAUDE_SPAWN_FAILED",
                error_message=str(exc),
            )
            self.store.transition(
                self.receipt_id,
                "failed",
                expected={"starting", "recovering"},
                error_code="CLAUDE_SPAWN_FAILED",
                error_message=str(exc),
                retry_safe=attempt_no == 0,
            )
            return "terminal"

        try:
            self.store.mark_attempt_running(
                self.receipt_id, attempt_no, claude_pid=process.pid
            )
        except ReceiptError:
            _kill_process_group(process)
            process.wait()
            if self.store.is_cancel_requested(self.receipt_id):
                self.store.finish_attempt(
                    self.receipt_id,
                    attempt_no,
                    "cancelled",
                    error_code="CANCELLED",
                    error_message="Cancelled by caller",
                )
                self._finish_cancelled(attempt_no)
                return "cancelled"
            raise
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        def drain(stream: Any, chunks: list[bytes]) -> None:
            try:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        return
                    chunks.append(chunk)
            finally:
                stream.close()

        assert process.stdout is not None and process.stderr is not None
        stdout_thread = threading.Thread(
            target=drain, args=(process.stdout, stdout_chunks), daemon=True
        )
        stderr_thread = threading.Thread(
            target=drain, args=(process.stderr, stderr_chunks), daemon=True
        )
        stdout_thread.start()
        stderr_thread.start()
        assert process.stdin is not None
        try:
            process.stdin.write(prompt.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            process.stdin.close()

        started = time.monotonic()
        last_heartbeat = 0.0
        while process.poll() is None:
            now = time.monotonic()
            if self.store.is_cancel_requested(self.receipt_id):
                _kill_process_group(process)
                stdout_thread.join(timeout=2)
                stderr_thread.join(timeout=2)
                self._persist_attempt_output(
                    events_path, stderr_path, stdout_chunks, stderr_chunks
                )
                self._finish_cancelled(attempt_no)
                return "cancelled"
            if now - started >= timeout:
                _kill_process_group(process)
                stdout_thread.join(timeout=2)
                stderr_thread.join(timeout=2)
                self._persist_attempt_output(
                    events_path, stderr_path, stdout_chunks, stderr_chunks
                )
                self.store.finish_attempt(
                    self.receipt_id,
                    attempt_no,
                    "timed_out",
                    error_code="CLAUDE_TIMEOUT",
                    error_message=f"Claude Code timed out after {timeout:g} seconds",
                )
                self.store.transition(
                    self.receipt_id,
                    "timed_out",
                    expected="running",
                    error_code="CLAUDE_TIMEOUT",
                    error_message=f"Claude Code timed out after {timeout:g} seconds",
                    retry_safe=False,
                )
                return "timed_out"
            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                self.store.heartbeat(self.receipt_id, attempt_no)
                last_heartbeat = now
            time.sleep(POLL_SECONDS)

        stdout_thread.join(timeout=2)
        stderr_thread.join(timeout=2)
        stdout = b"".join(stdout_chunks)
        stderr = b"".join(stderr_chunks)
        self._persist_attempt_output(events_path, stderr_path, [stdout], [stderr])
        stdout_text = stdout.decode("utf-8", errors="replace")
        stderr_text = stderr.decode("utf-8", errors="replace")

        try:
            answer, envelope = parse_output(
                stdout_text, process.returncode or 0, stderr_text, request["mode"]
            )
            observed_session = envelope.get("session_id")
            if observed_session != session_id:
                raise SecondLookError(
                    "Claude Code did not confirm the expected session ID",
                    code="SESSION_MISMATCH",
                )
        except SecondLookError as exc:
            recoverable = is_recoverable_failure(exc, stderr_text)
            self.store.finish_attempt(
                self.receipt_id,
                attempt_no,
                "failed",
                exit_code=process.returncode,
                error_code=exc.code,
                error_message=str(exc),
            )
            if recoverable and attempt_no < 3:
                self.store.transition(
                    self.receipt_id,
                    "recovering",
                    expected="running",
                    error_code=exc.code,
                    error_message=str(exc),
                    retry_safe=True,
                )
                return "recoverable"
            self.store.transition(
                self.receipt_id,
                "failed",
                expected="running",
                error_code=("RESUME_EXHAUSTED" if recoverable else exc.code),
                error_message=(
                    "Claude Code did not return a valid result after three resumes"
                    if recoverable and attempt_no >= 3
                    else str(exc)
                ),
                retry_safe=False,
            )
            return "terminal"

        review_outcome, effective_conclusion, verified_coverage = _review_semantics(
            request, answer
        )
        answer_document = {
            "mode": request["mode"],
            "review_outcome": review_outcome,
            "effective_conclusion": effective_conclusion,
            "verified_coverage": verified_coverage,
            "response": answer,
            "provenance": {
                "requested_model": "opus",
                "observed_models": sorted((envelope.get("modelUsage") or {}).keys()),
                "requested_effort": "max",
                "permission_mode": "plan",
                "tools": "default",
                "session_id": session_id,
                "resume_count": attempt_no,
                "claude_code_version": self._claude_version,
                "cwd": request["cwd"],
            },
        }
        self.store.finish_attempt(
            self.receipt_id,
            attempt_no,
            "succeeded",
            exit_code=process.returncode,
        )
        sealed = self.store.seal_answer(self.receipt_id, answer_document)
        return "succeeded" if sealed["state"] == "succeeded" else "cancelled"

    @staticmethod
    def _persist_attempt_output(
        events_path: Path,
        stderr_path: Path,
        stdout_chunks: list[bytes],
        stderr_chunks: list[bytes],
    ) -> None:
        events_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_private(events_path, b"".join(stdout_chunks))
        _write_private(stderr_path, b"".join(stderr_chunks)[-64_000:])

    def _finish_cancelled(self, attempt_no: int) -> None:
        try:
            self.store.finish_attempt(
                self.receipt_id,
                attempt_no,
                "cancelled",
                error_code="CANCELLED",
                error_message="Cancelled by caller",
            )
        except ReceiptError:
            pass
        status = self.store.status(self.receipt_id)
        if not status["done"]:
            self.store.transition(
                self.receipt_id,
                "cancelled",
                expected={"accepted", "starting", "running", "recovering"},
                error_code="CANCELLED",
                error_message="Cancelled by caller",
                retry_safe=False,
            )

    def _terminal_from_store_error(self, error: Exception) -> None:
        status = self.store.status(self.receipt_id)
        if status["done"]:
            return
        self.store.transition(
            self.receipt_id,
            "indeterminate",
            expected={"accepted", "starting", "running", "recovering", "sealing"},
            error_code="STORE_STATE_CONFLICT",
            error_message=str(error),
            retry_safe=False,
        )


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("usage: python -m second_look.worker RECEIPT_ID", file=sys.stderr)
        return 2
    try:
        return Worker(ReceiptStore(), arguments[0]).run()
    except Exception as exc:
        try:
            store = ReceiptStore()
            status = store.status(arguments[0])
            if not status["done"]:
                store.transition(
                    arguments[0],
                    "indeterminate",
                    expected={
                        "accepted",
                        "starting",
                        "running",
                        "recovering",
                        "sealing",
                    },
                    error_code="WORKER_CRASH",
                    error_message=f"{type(exc).__name__}: {exc}",
                    retry_safe=False,
                )
        except Exception:
            pass
        print(f"SecondLook worker failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
