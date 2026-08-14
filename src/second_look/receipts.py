"""Durable receipts for detached SecondLook workers.

The store owns persistence and crash-safe state changes.  It deliberately does
not launch processes: an MCP server may reserve work and exit, while a worker
opens the same data root and continues from the durable receipt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_RESUMES = 3
MAX_READ_CHARS = 32_000
DEFAULT_STALE_SECONDS = 60
RECEIPT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

RECEIPT_STATES = frozenset(
    {
        "accepted",
        "starting",
        "running",
        "recovering",
        "sealing",
        "succeeded",
        "failed",
        "cancelled",
        "timed_out",
        "indeterminate",
    }
)
TERMINAL_RECEIPT_STATES = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "indeterminate"}
)
ATTEMPT_STATES = frozenset(
    {
        "starting",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "timed_out",
        "indeterminate",
    }
)
TERMINAL_ATTEMPT_STATES = ATTEMPT_STATES - {"starting", "running"}

_TRANSITIONS = {
    "accepted": {"starting", "cancelled", "failed", "indeterminate"},
    "starting": {
        "running",
        "recovering",
        "sealing",
        "cancelled",
        "failed",
        "timed_out",
        "indeterminate",
    },
    "running": {
        "recovering",
        "sealing",
        "cancelled",
        "failed",
        "timed_out",
        "indeterminate",
    },
    "recovering": {
        "starting",
        "running",
        "sealing",
        "cancelled",
        "failed",
        "timed_out",
        "indeterminate",
    },
    "sealing": {"succeeded", "cancelled", "failed", "indeterminate"},
}


class ReceiptError(RuntimeError):
    """Base class for durable receipt failures."""


class UnknownReceiptError(ReceiptError):
    """The requested receipt does not exist."""


class IdempotencyConflictError(ReceiptError):
    """An invocation id was reused for different input."""


class StateConflictError(ReceiptError):
    """A durable state no longer permits the requested operation."""


class ResumeLimitError(StateConflictError):
    """The three durable resume slots have already been consumed."""


class AnswerNotReadyError(StateConflictError):
    """No sealed answer is available for reading."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_data_root() -> Path:
    configured = os.environ.get("SECOND_LOOK_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home:
        return Path(state_home).expanduser() / "second-look"
    return Path.home() / ".local" / "state" / "second-look"


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ReceiptError(f"Value must be JSON serializable: {exc}") from exc


class ReceiptStore:
    """A small, multi-process-safe SQLite receipt store."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(root) if root is not None else default_data_root()
        self.root = self.root.expanduser().resolve()
        self.receipts_root = self.root / "receipts"
        self.database_path = self.root / "receipts.sqlite3"
        self._ensure_private_directory(self.root)
        self._ensure_private_directory(self.receipts_root)
        self._initialize_schema()

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.chmod(0o700)
        except OSError as exc:
            raise ReceiptError(f"Cannot secure data directory {path}: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize_schema(self) -> None:
        connection = self._connect()
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in {0, SCHEMA_VERSION}:
                raise ReceiptError(
                    f"Unsupported receipt schema version {version}; expected {SCHEMA_VERSION}"
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS receipts (
                    receipt_id TEXT PRIMARY KEY,
                    invocation_id TEXT NOT NULL UNIQUE,
                    request_hash TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN (
                        'accepted', 'starting', 'running', 'recovering', 'sealing',
                        'succeeded', 'failed', 'cancelled', 'timed_out', 'indeterminate'
                    )),
                    purpose TEXT NOT NULL CHECK (purpose IN ('review', 'consult')),
                    request_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    claude_session_id TEXT NOT NULL UNIQUE,
                    attempt_no INTEGER CHECK (attempt_no BETWEEN 0 AND 3),
                    resume_count INTEGER NOT NULL DEFAULT 0 CHECK (resume_count BETWEEN 0 AND 3),
                    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
                    retry_safe INTEGER NOT NULL DEFAULT 1 CHECK (retry_safe IN (0, 1)),
                    worker_pid INTEGER,
                    worker_started_at TEXT,
                    claude_pid INTEGER,
                    claude_started_at TEXT,
                    heartbeat_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    answer_path TEXT,
                    answer_chars INTEGER,
                    answer_sha256 TEXT,
                    error_code TEXT,
                    error_message TEXT
                );

                CREATE TABLE IF NOT EXISTS attempts (
                    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id) ON DELETE CASCADE,
                    attempt_no INTEGER NOT NULL CHECK (attempt_no BETWEEN 0 AND 3),
                    kind TEXT NOT NULL CHECK (kind IN ('initial', 'resume')),
                    state TEXT NOT NULL CHECK (state IN (
                        'starting', 'running', 'succeeded', 'failed',
                        'cancelled', 'timed_out', 'indeterminate'
                    )),
                    started_at TEXT NOT NULL,
                    heartbeat_at TEXT,
                    claude_started_at TEXT,
                    finished_at TEXT,
                    worker_pid INTEGER,
                    claude_pid INTEGER,
                    events_path TEXT NOT NULL,
                    stderr_path TEXT NOT NULL,
                    exit_code INTEGER,
                    error_code TEXT,
                    error_message TEXT,
                    PRIMARY KEY (receipt_id, attempt_no)
                );

                CREATE INDEX IF NOT EXISTS attempts_by_state
                    ON attempts(receipt_id, state);
                """
            )
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        finally:
            connection.close()
        try:
            self.database_path.chmod(0o600)
        except OSError as exc:
            raise ReceiptError(f"Cannot secure receipt database: {exc}") from exc

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _validate_receipt_id(receipt_id: Any) -> str:
        if not isinstance(receipt_id, str) or not RECEIPT_ID_RE.fullmatch(receipt_id):
            raise ReceiptError(
                "receipt_id must be a 32-character lowercase hex identifier"
            )
        return receipt_id

    @staticmethod
    def _validate_invocation_id(invocation_id: Any) -> str:
        if not isinstance(invocation_id, str) or not invocation_id.strip():
            raise ReceiptError("invocation_id must be a non-empty string")
        if len(invocation_id) > 200 or any(ord(char) < 32 for char in invocation_id):
            raise ReceiptError(
                "invocation_id must contain at most 200 printable characters"
            )
        return invocation_id

    @staticmethod
    def _normalize_session_id(session_id: str | None) -> str:
        if session_id is None:
            return str(uuid.uuid4())
        try:
            return str(uuid.UUID(session_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ReceiptError("claude_session_id must be a UUID") from exc

    def _receipt_directory(self, receipt_id: str, *, create: bool = False) -> Path:
        self._validate_receipt_id(receipt_id)
        path = self.receipts_root / receipt_id
        if create:
            self._ensure_private_directory(path)
            self._ensure_private_directory(path / "attempts")
        return path

    @staticmethod
    def _fetch_receipt(connection: sqlite3.Connection, receipt_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if row is None:
            raise UnknownReceiptError(f"Unknown receipt_id: {receipt_id}")
        return row

    def reserve(
        self,
        invocation_id: str,
        request: Mapping[str, Any],
        *,
        purpose: str,
        cwd: str | os.PathLike[str],
        claude_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Reserve an invocation, returning the original receipt on exact replay."""
        invocation_id = self._validate_invocation_id(invocation_id)
        if not isinstance(request, Mapping):
            raise ReceiptError("request must be a JSON object")
        if purpose not in {"review", "consult"}:
            raise ReceiptError("purpose must be 'review' or 'consult'")
        if not isinstance(cwd, (str, os.PathLike)) or not str(cwd):
            raise ReceiptError("cwd must be a non-empty path")

        normalized_cwd = str(Path(cwd).expanduser().resolve())
        request_json = _canonical_json(dict(request))
        hash_input = _canonical_json(
            {
                "purpose": purpose,
                "cwd": normalized_cwd,
                "request": json.loads(request_json),
            }
        ).encode("utf-8")
        request_hash = hashlib.sha256(hash_input).hexdigest()
        now = utc_now()
        created = False

        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM receipts WHERE invocation_id = ?", (invocation_id,)
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflictError(
                        "invocation_id is already reserved for different input"
                    )
                receipt_id = existing["receipt_id"]
            else:
                receipt_id = uuid.uuid4().hex
                session_id = self._normalize_session_id(claude_session_id)
                connection.execute(
                    """
                    INSERT INTO receipts (
                        receipt_id, invocation_id, request_hash, state, purpose,
                        request_json, cwd, claude_session_id, created_at, updated_at
                    ) VALUES (?, ?, ?, 'accepted', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        invocation_id,
                        request_hash,
                        purpose,
                        request_json,
                        normalized_cwd,
                        session_id,
                        now,
                        now,
                    ),
                )
                created = True

        self._receipt_directory(receipt_id, create=True)
        result = self.status(receipt_id)
        result["created"] = created
        return result

    def load_receipt(self, receipt_id: str) -> dict[str, Any]:
        """Return worker-only receipt fields, including the persisted request."""
        receipt_id = self._validate_receipt_id(receipt_id)
        connection = self._connect()
        try:
            row = self._fetch_receipt(connection, receipt_id)
            result = dict(row)
        finally:
            connection.close()
        result["request"] = json.loads(result.pop("request_json"))
        result["cancel_requested"] = bool(result["cancel_requested"])
        result["retry_safe"] = bool(result["retry_safe"])
        return result

    def status(self, receipt_id: str) -> dict[str, Any]:
        receipt_id = self._validate_receipt_id(receipt_id)
        connection = self._connect()
        try:
            row = self._fetch_receipt(connection, receipt_id)
        finally:
            connection.close()
        status = self._public_status(row)
        if row["state"] == "succeeded" and "answer" in status:
            try:
                document = self._verified_answer_document(row)
            except ReceiptError as exc:
                status["answer"]["available"] = False
                status["answer"]["integrity"] = "unavailable"
                status["answer"]["integrity_error_code"] = type(exc).__name__
                return status
            status["answer"]["available"] = True
            status["answer"]["integrity"] = "verified"
            outcome = document.get("review_outcome")
            effective = document.get("effective_conclusion")
            coverage = document.get("verified_coverage")
            if isinstance(outcome, str):
                status["answer"]["review_outcome"] = outcome
                status["answer"]["effective_conclusion"] = effective
            if isinstance(coverage, dict):
                required = coverage.get("required")
                reviewed = coverage.get("reviewed")
                missing = coverage.get("missing")
                unexpected = coverage.get("unexpected", [])
                if all(
                    isinstance(item, list)
                    for item in (required, reviewed, missing, unexpected)
                ):
                    status["answer"]["verified_coverage"] = {
                        "required": len(required),
                        "reviewed": len(reviewed),
                        "missing": len(missing),
                        "unexpected": len(unexpected),
                        "complete": coverage.get("complete"),
                    }
        return status

    def _verified_answer_document(self, row: sqlite3.Row) -> dict[str, Any]:
        answer_path = self._receipt_directory(row["receipt_id"]) / "answer.json"
        try:
            answer_bytes = answer_path.read_bytes()
            answer_text = answer_bytes.decode("utf-8")
            document = json.loads(answer_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReceiptError(f"cannot read sealed answer: {exc}") from exc
        if hashlib.sha256(answer_bytes).hexdigest() != row["answer_sha256"]:
            raise StateConflictError("sealed answer hash does not match the receipt")
        if len(answer_text) != row["answer_chars"]:
            raise StateConflictError("sealed answer length does not match the receipt")
        if not isinstance(document, dict):
            raise StateConflictError("sealed answer document is not an object")
        return document

    @staticmethod
    def _public_status(row: sqlite3.Row) -> dict[str, Any]:
        state = row["state"]
        result: dict[str, Any] = {
            "receipt_id": row["receipt_id"],
            "invocation_id": row["invocation_id"],
            "request_hash": row["request_hash"],
            "purpose": row["purpose"],
            "state": state,
            "done": state in TERMINAL_RECEIPT_STATES,
            "attempt_no": row["attempt_no"],
            "resume_count": row["resume_count"],
            "cancel_requested": bool(row["cancel_requested"]),
            "retry_safe": bool(row["retry_safe"]),
            "heartbeat_at": row["heartbeat_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }
        if row["answer_sha256"] is not None:
            result["answer"] = {
                "chars": row["answer_chars"],
                "sha256": row["answer_sha256"],
            }
        if row["error_code"] is not None or row["error_message"] is not None:
            result["error"] = {
                "code": row["error_code"],
                "message": row["error_message"],
            }
        return result

    def request_cancel(self, receipt_id: str) -> dict[str, Any]:
        """Durably request cancellation; the worker owns process termination."""
        receipt_id = self._validate_receipt_id(receipt_id)
        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] not in TERMINAL_RECEIPT_STATES:
                connection.execute(
                    """
                    UPDATE receipts
                    SET cancel_requested = 1, updated_at = ?
                    WHERE receipt_id = ?
                    """,
                    (utc_now(), receipt_id),
                )
            row = self._fetch_receipt(connection, receipt_id)
        return self._public_status(row)

    def claim_dispatch(self, receipt_id: str) -> bool:
        """Atomically record the one permitted detached-worker spawn intent.

        Returning false means another caller already recorded the intent. Once
        claimed, ambiguity is failed closed rather than launching a second
        worker automatically.
        """
        receipt_id = self._validate_receipt_id(receipt_id)
        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] != "accepted":
                return False
            if row["cancel_requested"]:
                return False
            now = utc_now()
            cursor = connection.execute(
                """
                UPDATE receipts
                SET state = 'starting', heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ? AND state = 'accepted'
                    AND cancel_requested = 0
                """,
                (now, now, receipt_id),
            )
            return cursor.rowcount == 1

    def register_worker(self, receipt_id: str, worker_pid: int) -> dict[str, Any]:
        """Bind the claimed receipt to its detached worker and refresh its heartbeat."""
        receipt_id = self._validate_receipt_id(receipt_id)
        if (
            isinstance(worker_pid, bool)
            or not isinstance(worker_pid, int)
            or worker_pid <= 0
        ):
            raise ReceiptError("worker_pid must be a positive integer")
        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] != "starting" or row["attempt_no"] is not None:
                raise StateConflictError(
                    "worker registration requires an unstarted receipt"
                )
            if row["worker_pid"] not in {None, worker_pid}:
                raise StateConflictError("receipt is already bound to another worker")
            now = utc_now()
            connection.execute(
                """
                UPDATE receipts
                SET worker_pid = ?, worker_started_at = COALESCE(worker_started_at, ?),
                    heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (worker_pid, now, now, now, receipt_id),
            )
            row = self._fetch_receipt(connection, receipt_id)
        return self._public_status(row)

    @staticmethod
    def _process_matches(pid: int | None, started_at: str | None) -> bool:
        if pid is None or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if sys.platform == "linux" and started_at:
            try:
                process_started = (
                    (Path("/proc") / str(pid) / "stat")
                    .read_text(encoding="utf-8")
                    .split()[21]
                )
                boot_time = next(
                    line.split()[1]
                    for line in Path("/proc/stat")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.startswith("btime ")
                )
                clock_ticks = os.sysconf("SC_CLK_TCK")
                actual = datetime.fromtimestamp(
                    int(boot_time) + int(process_started) / clock_ticks,
                    UTC,
                )
                expected = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                return abs((actual - expected).total_seconds()) < 5
            except (IndexError, OSError, StopIteration, ValueError):
                return False
        if sys.platform == "darwin" and started_at:
            try:
                result = subprocess.run(
                    ["ps", "-p", str(pid), "-o", "lstart="],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2,
                    check=False,
                )
                if result.returncode != 0 or not result.stdout.strip():
                    return False
                actual = (
                    datetime.strptime(
                        " ".join(result.stdout.split()), "%a %b %d %H:%M:%S %Y"
                    )
                    .replace(tzinfo=datetime.now().astimezone().tzinfo)
                    .astimezone(UTC)
                )
                expected = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                return abs((actual - expected).total_seconds()) < 30
            except (OSError, subprocess.TimeoutExpired, ValueError):
                return False
        return True

    def reconcile_stale(
        self,
        receipt_id: str,
        *,
        stale_after_seconds: int = DEFAULT_STALE_SECONDS,
    ) -> dict[str, Any]:
        """Close receipts whose detached worker disappeared without a terminal state."""
        receipt_id = self._validate_receipt_id(receipt_id)
        if stale_after_seconds <= 0:
            raise ReceiptError("stale_after_seconds must be positive")

        status = self.status(receipt_id)
        if status["state"] == "sealing":
            try:
                return self.finalize_answer(receipt_id)
            except AnswerNotReadyError:
                pass
        if status["done"] or status["state"] == "accepted":
            return status

        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] in TERMINAL_RECEIPT_STATES or row["state"] == "accepted":
                return self._public_status(row)
            timestamp = row["heartbeat_at"] or row["updated_at"]
            try:
                heartbeat = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except (AttributeError, ValueError) as exc:
                raise ReceiptError("receipt heartbeat is invalid") from exc
            age = (datetime.now(UTC) - heartbeat).total_seconds()
            worker_alive = self._process_matches(
                row["worker_pid"], row["worker_started_at"]
            )
            if worker_alive or 0 <= age < stale_after_seconds:
                return self._public_status(row)

            claude_pid = row["claude_pid"]
            claude_started_at = row["claude_started_at"]
            if self._process_matches(claude_pid, claude_started_at):
                self._terminate_process_group(claude_pid)

            now = utc_now()
            cancelled = bool(row["cancel_requested"])
            state = "cancelled" if cancelled else "indeterminate"
            error_code = "CANCELLED" if cancelled else "STALE_WORKER"
            error_message = (
                "Cancelled by caller"
                if cancelled
                else "The detached worker stopped without a terminal result"
            )
            connection.execute(
                """
                UPDATE receipts
                SET state = ?, retry_safe = 0, error_code = ?, error_message = ?,
                    updated_at = ?, finished_at = ?
                WHERE receipt_id = ?
                """,
                (state, error_code, error_message, now, now, receipt_id),
            )
            if row["attempt_no"] is not None:
                connection.execute(
                    """
                    UPDATE attempts
                    SET state = 'indeterminate', finished_at = ?, heartbeat_at = ?,
                        error_code = ?, error_message = ?
                    WHERE receipt_id = ? AND attempt_no = ?
                        AND state IN ('starting', 'running')
                    """,
                    (
                        now,
                        now,
                        error_code,
                        error_message,
                        receipt_id,
                        row["attempt_no"],
                    ),
                )
            row = self._fetch_receipt(connection, receipt_id)
        return self._public_status(row)

    @staticmethod
    def _terminate_process_group(pid: int) -> None:
        try:
            if os.name == "posix":
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except (PermissionError, ProcessLookupError):
            return

    def is_cancel_requested(self, receipt_id: str) -> bool:
        return bool(self.load_receipt(receipt_id)["cancel_requested"])

    def transition(
        self,
        receipt_id: str,
        state: str,
        *,
        expected: str | Collection[str] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        retry_safe: bool | None = None,
    ) -> dict[str, Any]:
        """Compare-and-set a receipt lifecycle state."""
        receipt_id = self._validate_receipt_id(receipt_id)
        if state not in RECEIPT_STATES:
            raise ReceiptError(f"Unknown receipt state: {state}")
        if isinstance(expected, str):
            expected_states = {expected}
        elif expected is None:
            expected_states = None
        else:
            expected_states = set(expected)
            if not expected_states <= RECEIPT_STATES:
                raise ReceiptError("expected contains an unknown receipt state")

        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            current = row["state"]
            if current == state:
                return self._public_status(row)
            if expected_states is not None and current not in expected_states:
                raise StateConflictError(
                    f"receipt is {current}, expected one of {sorted(expected_states)}"
                )
            if state not in _TRANSITIONS.get(current, set()):
                raise StateConflictError(
                    f"cannot transition receipt from {current} to {state}"
                )
            if row["cancel_requested"] and state in {
                "starting",
                "running",
                "recovering",
                "sealing",
            }:
                raise StateConflictError("cancellation was requested")

            now = utc_now()
            connection.execute(
                """
                UPDATE receipts
                SET state = ?, updated_at = ?,
                    finished_at = CASE WHEN ? THEN ? ELSE finished_at END,
                    error_code = COALESCE(?, error_code),
                    error_message = COALESCE(?, error_message),
                    retry_safe = COALESCE(?, retry_safe)
                WHERE receipt_id = ?
                """,
                (
                    state,
                    now,
                    int(state in TERMINAL_RECEIPT_STATES),
                    now,
                    error_code,
                    error_message,
                    None if retry_safe is None else int(retry_safe),
                    receipt_id,
                ),
            )
            row = self._fetch_receipt(connection, receipt_id)
        return self._public_status(row)

    def begin_attempt(
        self,
        receipt_id: str,
        kind: str,
        *,
        worker_pid: int | None = None,
    ) -> dict[str, Any]:
        """Consume an initial/resume slot before spawning Claude.

        A resume slot is never refunded.  This intentionally prefers a wasted
        retry after a worker crash over an accidental duplicate invocation.
        """
        receipt_id = self._validate_receipt_id(receipt_id)
        if kind not in {"initial", "resume"}:
            raise ReceiptError("attempt kind must be 'initial' or 'resume'")
        if worker_pid is not None and (
            isinstance(worker_pid, bool)
            or not isinstance(worker_pid, int)
            or worker_pid <= 0
        ):
            raise ReceiptError("worker_pid must be a positive integer")

        with self._transaction() as connection:
            receipt = self._fetch_receipt(connection, receipt_id)
            if receipt["state"] in TERMINAL_RECEIPT_STATES:
                raise StateConflictError(f"receipt is already {receipt['state']}")
            if receipt["cancel_requested"]:
                raise StateConflictError("cancellation was requested")

            previous = connection.execute(
                """
                SELECT * FROM attempts
                WHERE receipt_id = ? ORDER BY attempt_no DESC LIMIT 1
                """,
                (receipt_id,),
            ).fetchone()
            if kind == "initial":
                if previous is not None:
                    raise StateConflictError("the initial attempt is already reserved")
                if receipt["state"] != "starting":
                    raise StateConflictError(
                        "initial attempt requires a claimed worker dispatch"
                    )
                attempt_no = 0
                resume_count = 0
                receipt_state = "starting"
            else:
                if previous is None:
                    raise StateConflictError("cannot resume before the initial attempt")
                if previous["state"] not in TERMINAL_ATTEMPT_STATES:
                    raise StateConflictError("the previous attempt is still active")
                if previous["state"] != "failed" or not receipt["retry_safe"]:
                    raise StateConflictError(
                        "the previous attempt is not safe to resume"
                    )
                if receipt["resume_count"] >= MAX_RESUMES:
                    raise ResumeLimitError(
                        "all three automatic resume slots are consumed"
                    )
                resume_count = receipt["resume_count"] + 1
                attempt_no = resume_count
                receipt_state = "recovering"

            now = utc_now()
            relative_base = f"receipts/{receipt_id}/attempts/{attempt_no}"
            connection.execute(
                """
                INSERT INTO attempts (
                    receipt_id, attempt_no, kind, state, started_at, heartbeat_at,
                    worker_pid, events_path, stderr_path
                ) VALUES (?, ?, ?, 'starting', ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    attempt_no,
                    kind,
                    now,
                    now,
                    worker_pid,
                    f"{relative_base}.events.jsonl.part",
                    f"{relative_base}.stderr.log",
                ),
            )
            connection.execute(
                """
                UPDATE receipts
                SET state = ?, attempt_no = ?, resume_count = ?,
                    worker_pid = COALESCE(?, worker_pid),
                    worker_started_at = COALESCE(worker_started_at, ?),
                    claude_pid = NULL, claude_started_at = NULL,
                    heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (
                    receipt_state,
                    attempt_no,
                    resume_count,
                    worker_pid,
                    now,
                    now,
                    now,
                    receipt_id,
                ),
            )
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)

        self._receipt_directory(receipt_id, create=True)
        return self._attempt_dict(attempt)

    @staticmethod
    def _fetch_attempt(
        connection: sqlite3.Connection, receipt_id: str, attempt_no: int
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM attempts WHERE receipt_id = ? AND attempt_no = ?",
            (receipt_id, attempt_no),
        ).fetchone()
        if row is None:
            raise ReceiptError(f"Unknown attempt {attempt_no} for receipt {receipt_id}")
        return row

    @staticmethod
    def _attempt_dict(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    def mark_attempt_running(
        self, receipt_id: str, attempt_no: int, *, claude_pid: int
    ) -> dict[str, Any]:
        receipt_id = self._validate_receipt_id(receipt_id)
        if isinstance(attempt_no, bool) or attempt_no not in range(MAX_RESUMES + 1):
            raise ReceiptError("attempt_no must be between 0 and 3")
        if (
            isinstance(claude_pid, bool)
            or not isinstance(claude_pid, int)
            or claude_pid <= 0
        ):
            raise ReceiptError("claude_pid must be a positive integer")

        with self._transaction() as connection:
            receipt = self._fetch_receipt(connection, receipt_id)
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)
            if receipt["cancel_requested"]:
                raise StateConflictError("cancellation was requested")
            if receipt["attempt_no"] != attempt_no:
                raise StateConflictError("attempt is no longer current")
            if attempt["state"] == "running":
                if attempt["claude_pid"] != claude_pid:
                    raise StateConflictError(
                        "attempt is already owned by another Claude process"
                    )
                return self._attempt_dict(attempt)
            if attempt["state"] != "starting":
                raise StateConflictError(f"attempt is already {attempt['state']}")

            now = utc_now()
            connection.execute(
                """
                UPDATE attempts
                SET state = 'running', claude_pid = ?, claude_started_at = ?, heartbeat_at = ?
                WHERE receipt_id = ? AND attempt_no = ?
                """,
                (claude_pid, now, now, receipt_id, attempt_no),
            )
            connection.execute(
                """
                UPDATE receipts
                SET state = 'running', claude_pid = ?, claude_started_at = ?,
                    heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (claude_pid, now, now, now, receipt_id),
            )
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)
        return self._attempt_dict(attempt)

    def heartbeat(self, receipt_id: str, attempt_no: int) -> None:
        receipt_id = self._validate_receipt_id(receipt_id)
        if isinstance(attempt_no, bool) or attempt_no not in range(MAX_RESUMES + 1):
            raise ReceiptError("attempt_no must be between 0 and 3")
        with self._transaction() as connection:
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)
            if attempt["state"] not in {"starting", "running"}:
                raise StateConflictError(
                    f"cannot heartbeat an attempt that is {attempt['state']}"
                )
            now = utc_now()
            connection.execute(
                """
                UPDATE attempts SET heartbeat_at = ?
                WHERE receipt_id = ? AND attempt_no = ?
                """,
                (now, receipt_id, attempt_no),
            )
            connection.execute(
                """
                UPDATE receipts SET heartbeat_at = ?, updated_at = ?
                WHERE receipt_id = ? AND attempt_no = ?
                """,
                (now, now, receipt_id, attempt_no),
            )

    def finish_attempt(
        self,
        receipt_id: str,
        attempt_no: int,
        state: str,
        *,
        exit_code: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Finish an attempt without deciding the overall receipt outcome."""
        receipt_id = self._validate_receipt_id(receipt_id)
        if isinstance(attempt_no, bool) or attempt_no not in range(MAX_RESUMES + 1):
            raise ReceiptError("attempt_no must be between 0 and 3")
        if state not in TERMINAL_ATTEMPT_STATES:
            raise ReceiptError("attempt state must be terminal")
        with self._transaction() as connection:
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)
            if attempt["state"] in TERMINAL_ATTEMPT_STATES:
                if attempt["state"] != state:
                    raise StateConflictError(
                        f"attempt is already terminal as {attempt['state']}"
                    )
                return self._attempt_dict(attempt)
            now = utc_now()
            connection.execute(
                """
                UPDATE attempts
                SET state = ?, finished_at = ?, heartbeat_at = ?, exit_code = ?,
                    error_code = ?, error_message = ?
                WHERE receipt_id = ? AND attempt_no = ?
                """,
                (
                    state,
                    now,
                    now,
                    exit_code,
                    error_code,
                    error_message,
                    receipt_id,
                    attempt_no,
                ),
            )
            connection.execute(
                "UPDATE receipts SET heartbeat_at = ?, updated_at = ? WHERE receipt_id = ?",
                (now, now, receipt_id),
            )
            attempt = self._fetch_attempt(connection, receipt_id, attempt_no)
        return self._attempt_dict(attempt)

    def attempts(self, receipt_id: str) -> list[dict[str, Any]]:
        receipt_id = self._validate_receipt_id(receipt_id)
        connection = self._connect()
        try:
            self._fetch_receipt(connection, receipt_id)
            rows = connection.execute(
                "SELECT * FROM attempts WHERE receipt_id = ? ORDER BY attempt_no",
                (receipt_id,),
            ).fetchall()
        finally:
            connection.close()
        return [self._attempt_dict(row) for row in rows]

    def seal_answer(self, receipt_id: str, answer: Any) -> dict[str, Any]:
        """Atomically persist a JSON answer and mark its receipt succeeded."""
        receipt_id = self._validate_receipt_id(receipt_id)
        answer_text = _canonical_json(answer)
        answer_bytes = answer_text.encode("utf-8")
        answer_sha256 = hashlib.sha256(answer_bytes).hexdigest()
        answer_chars = len(answer_text)
        relative_path = f"receipts/{receipt_id}/answer.json"

        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] == "succeeded":
                if row["answer_sha256"] != answer_sha256:
                    raise StateConflictError(
                        "receipt already has a different sealed answer"
                    )
                return self._public_status(row)
            if row["state"] in TERMINAL_RECEIPT_STATES:
                raise StateConflictError(f"receipt is already {row['state']}")
            if row["cancel_requested"]:
                now = utc_now()
                connection.execute(
                    """
                    UPDATE receipts
                    SET state = 'cancelled', retry_safe = 0,
                        error_code = 'CANCELLED', error_message = 'Cancelled by caller',
                        updated_at = ?, finished_at = ?
                    WHERE receipt_id = ?
                    """,
                    (now, now, receipt_id),
                )
                row = self._fetch_receipt(connection, receipt_id)
                return self._public_status(row)
            if row["state"] == "sealing" and row["answer_sha256"] != answer_sha256:
                raise StateConflictError("a different answer is already being sealed")
            now = utc_now()
            connection.execute(
                """
                UPDATE receipts
                SET state = 'sealing', answer_path = ?, answer_chars = ?,
                    answer_sha256 = ?, updated_at = ?
                WHERE receipt_id = ?
                """,
                (relative_path, answer_chars, answer_sha256, now, receipt_id),
            )

        directory = self._receipt_directory(receipt_id, create=True)
        final_path = directory / "answer.json"
        if final_path.exists():
            existing = final_path.read_bytes()
            if hashlib.sha256(existing).hexdigest() != answer_sha256:
                raise StateConflictError(
                    "sealed answer file conflicts with the receipt"
                )
        else:
            part_path = directory / f"answer.json.part.{os.getpid()}.{uuid.uuid4().hex}"
            try:
                descriptor = os.open(
                    part_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(answer_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(part_path, final_path)
                self._fsync_directory(directory)
            finally:
                try:
                    part_path.unlink()
                except FileNotFoundError:
                    pass

        return self.finalize_answer(receipt_id)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name != "posix":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def finalize_answer(self, receipt_id: str) -> dict[str, Any]:
        """Finish a seal after a crash between file rename and DB commit."""
        receipt_id = self._validate_receipt_id(receipt_id)
        final_path = self._receipt_directory(receipt_id) / "answer.json"
        with self._transaction() as connection:
            row = self._fetch_receipt(connection, receipt_id)
            if row["state"] == "succeeded":
                return self._public_status(row)
            if row["state"] != "sealing":
                raise StateConflictError(f"receipt is {row['state']}, not sealing")
            if row["cancel_requested"]:
                now = utc_now()
                connection.execute(
                    """
                    UPDATE receipts
                    SET state = 'cancelled', retry_safe = 0,
                        error_code = 'CANCELLED', error_message = 'Cancelled by caller',
                        updated_at = ?, finished_at = ?
                    WHERE receipt_id = ?
                    """,
                    (now, now, receipt_id),
                )
                row = self._fetch_receipt(connection, receipt_id)
                return self._public_status(row)
            if not final_path.is_file():
                raise AnswerNotReadyError("sealed answer file is missing")
            answer_bytes = final_path.read_bytes()
            try:
                answer_text = answer_bytes.decode("utf-8")
                json.loads(answer_text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ReceiptError(
                    f"sealed answer is not valid UTF-8 JSON: {exc}"
                ) from exc
            if hashlib.sha256(answer_bytes).hexdigest() != row["answer_sha256"]:
                raise StateConflictError(
                    "sealed answer hash does not match the receipt"
                )
            if len(answer_text) != row["answer_chars"]:
                raise StateConflictError(
                    "sealed answer length does not match the receipt"
                )
            now = utc_now()
            connection.execute(
                """
                UPDATE receipts
                SET state = 'succeeded', retry_safe = 0,
                    error_code = NULL, error_message = NULL,
                    updated_at = ?, finished_at = ?
                WHERE receipt_id = ?
                """,
                (now, now, receipt_id),
            )
            row = self._fetch_receipt(connection, receipt_id)
        return self._public_status(row)

    def read_answer(
        self, receipt_id: str, *, cursor: int = 0, max_chars: int = 20_000
    ) -> dict[str, Any]:
        """Read a verified sealed answer using character offsets."""
        receipt_id = self._validate_receipt_id(receipt_id)
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ReceiptError("cursor must be a non-negative integer")
        if (
            isinstance(max_chars, bool)
            or not isinstance(max_chars, int)
            or not 1 <= max_chars <= MAX_READ_CHARS
        ):
            raise ReceiptError(f"max_chars must be between 1 and {MAX_READ_CHARS}")

        connection = self._connect()
        try:
            row = self._fetch_receipt(connection, receipt_id)
        finally:
            connection.close()
        if row["state"] != "succeeded":
            raise AnswerNotReadyError(f"answer is not ready; receipt is {row['state']}")

        answer_path = self._receipt_directory(receipt_id) / "answer.json"
        try:
            answer_bytes = answer_path.read_bytes()
            answer_text = answer_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ReceiptError(f"cannot read sealed answer: {exc}") from exc
        if hashlib.sha256(answer_bytes).hexdigest() != row["answer_sha256"]:
            raise StateConflictError("sealed answer hash does not match the receipt")
        if len(answer_text) != row["answer_chars"]:
            raise StateConflictError("sealed answer length does not match the receipt")
        if cursor > len(answer_text):
            raise ReceiptError("cursor is beyond the end of the answer")

        next_cursor = min(cursor + max_chars, len(answer_text))
        return {
            "receipt_id": receipt_id,
            "cursor": cursor,
            "chunk": answer_text[cursor:next_cursor],
            "next_cursor": next_cursor,
            "eof": next_cursor == len(answer_text),
            "total_chars": len(answer_text),
            "sha256": row["answer_sha256"],
        }
