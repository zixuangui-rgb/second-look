#!/usr/bin/env python3
"""A deterministic Claude Code CLI fake for subprocess and restart tests.

The fake deliberately records only the SHA256 and byte length of stdin. Prompt
contents are never written to its state database.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

DEFAULT_VERSION = "2.1.229 (Fake Claude Code)"
HELP_TEXT = """\
Usage: claude [options] [command] [prompt]

Options:
  -p, --print
  --session-id <uuid>
  -r, --resume <session>
  --no-session-persistence
  --permission-mode <mode>
  --model <model>
  --effort <level>
  --output-format <format>
  --json-schema <schema>
  --system-prompt <prompt>
  --append-system-prompt <prompt>
  --add-dir <directories...>
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    step_index INTEGER,
    action TEXT,
    pid INTEGER NOT NULL,
    argv_json TEXT NOT NULL,
    session_id TEXT,
    is_resume INTEGER NOT NULL,
    stdin_sha256 TEXT NOT NULL,
    stdin_bytes INTEGER NOT NULL,
    started_ns INTEGER NOT NULL,
    completed_ns INTEGER,
    exit_code INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    turn_count INTEGER NOT NULL
);
"""


def _state_dir() -> Path:
    raw = os.environ.get("FAKE_CLAUDE_STATE_DIR")
    if not raw:
        raise RuntimeError("FAKE_CLAUDE_STATE_DIR is required")
    path = Path(raw)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def _connect() -> sqlite3.Connection:
    database = _state_dir() / "calls.sqlite3"
    connection = sqlite3.connect(database, timeout=10)
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.executescript(SCHEMA_SQL)
    connection.commit()
    try:
        database.chmod(0o600)
    except OSError:
        pass
    return connection


def _load_plan() -> dict[str, Any]:
    path = os.environ.get("FAKE_CLAUDE_PLAN")
    if not path:
        return {
            "version": DEFAULT_VERSION,
            "auth": {
                "loggedIn": True,
                "authMethod": "fake",
                "apiProvider": "fake",
            },
            "default": {"action": "success"},
        }
    with open(path, encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise RuntimeError("FAKE_CLAUDE_PLAN must contain a JSON object")
    return value


def _argument_value(arguments: list[str], *names: str) -> str | None:
    positions = [index for index, value in enumerate(arguments) if value in names]
    if not positions:
        return None
    index = positions[-1]
    if index + 1 >= len(arguments):
        raise RuntimeError(f"Missing value after {arguments[index]}")
    return arguments[index + 1]


def _stdin_fingerprint(data: bytes) -> tuple[str, int]:
    return hashlib.sha256(data).hexdigest(), len(data)


def _record_simple_call(
    kind: str, arguments: list[str], stdin: bytes, *, exit_code: int = 0
) -> int:
    digest, byte_count = _stdin_fingerprint(stdin)
    with _connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO calls (
                kind, step_index, action, pid, argv_json, session_id,
                is_resume, stdin_sha256, stdin_bytes, started_ns
            ) VALUES (?, NULL, NULL, ?, ?, NULL, 0, ?, ?, ?)
            """,
            (
                kind,
                os.getpid(),
                json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
                digest,
                byte_count,
                time.time_ns(),
            ),
        )
        call_id = int(cursor.lastrowid)
        connection.execute(
            "UPDATE calls SET completed_ns = ?, exit_code = ? WHERE id = ?",
            (time.time_ns(), exit_code, call_id),
        )
    return call_id


def _select_step(plan: dict[str, Any], index: int) -> dict[str, Any]:
    steps = plan.get("steps", [])
    if not isinstance(steps, list):
        raise RuntimeError("FAKE_CLAUDE_PLAN.steps must be an array")
    if index < len(steps):
        step = steps[index]
    elif plan.get("repeat_last") and steps:
        step = steps[-1]
    elif "default" in plan:
        step = plan["default"]
    else:
        step = {
            "action": "crash",
            "exit_code": 78,
            "stderr": f"No fake Claude step configured for index {index}",
        }
    if not isinstance(step, dict) or not isinstance(step.get("action"), str):
        raise RuntimeError(f"Invalid fake Claude step at index {index}")
    return step


def _claim_provider_call(
    plan: dict[str, Any], arguments: list[str], stdin: bytes
) -> tuple[int, int, dict[str, Any], str, bool, str | None]:
    requested_session = _argument_value(arguments, "--session-id")
    resumed_session = _argument_value(arguments, "--resume", "-r")
    if requested_session and resumed_session:
        raise RuntimeError("--session-id and --resume cannot be combined")
    if "--continue" in arguments or "-c" in arguments:
        raise RuntimeError("Fake Claude forbids ambiguous --continue")

    session_id = requested_session or resumed_session or str(uuid.uuid4())
    try:
        uuid.UUID(session_id)
    except ValueError as exc:
        raise RuntimeError("Fake Claude requires an exact UUID session ID") from exc

    is_resume = resumed_session is not None
    persistent = "--no-session-persistence" not in arguments
    digest, byte_count = _stdin_fingerprint(stdin)
    validation_error: str | None = None

    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT COALESCE(MAX(step_index), -1) + 1 "
            "FROM calls WHERE kind = 'provider'"
        ).fetchone()
        step_index = int(row[0])
        step = _select_step(plan, step_index)

        existing = connection.execute(
            "SELECT turn_count FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if is_resume:
            if not persistent:
                validation_error = "Cannot resume with --no-session-persistence"
            elif existing is None:
                validation_error = f"No fake Claude session found: {session_id}"
            else:
                connection.execute(
                    "UPDATE sessions SET turn_count = turn_count + 1 "
                    "WHERE session_id = ?",
                    (session_id,),
                )
        elif existing is not None:
            validation_error = f"Fake Claude session already exists: {session_id}"
        elif persistent:
            connection.execute(
                "INSERT INTO sessions (session_id, turn_count) VALUES (?, 1)",
                (session_id,),
            )

        cursor = connection.execute(
            """
            INSERT INTO calls (
                kind, step_index, action, pid, argv_json, session_id,
                is_resume, stdin_sha256, stdin_bytes, started_ns
            ) VALUES ('provider', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                step_index,
                step["action"],
                os.getpid(),
                json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
                session_id,
                int(is_resume),
                digest,
                byte_count,
                time.time_ns(),
            ),
        )
        call_id = int(cursor.lastrowid)
        connection.commit()
        return call_id, step_index, step, session_id, is_resume, validation_error
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _finish_call(call_id: int, exit_code: int) -> None:
    with _connect() as connection:
        connection.execute(
            "UPDATE calls SET completed_ns = ?, exit_code = ? WHERE id = ?",
            (time.time_ns(), exit_code, call_id),
        )


def _response(
    step: dict[str, Any], step_index: int, arguments: list[str]
) -> dict[str, Any]:
    summary = step.get("summary", f"Fake review step {step_index} completed.")
    if not isinstance(summary, str) or not summary:
        raise RuntimeError("success summary must be a non-empty string")
    repeat = step.get("summary_repeat", 1)
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        raise RuntimeError("summary_repeat must be a positive integer")
    summary *= repeat
    schema_text = _argument_value(arguments, "--json-schema") or ""
    try:
        schema = json.loads(schema_text)
    except json.JSONDecodeError:
        schema = {}
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    if "options" in properties:
        return {
            "summary": summary,
            "options": [],
            "recommendation": "Use the fake recommendation.",
            "assumptions": [],
            "risks": [],
            "uncertainties": [],
            "next_checks": [],
        }
    coverage = step.get("coverage", {"reviewed": ["fake-artifact"], "not_reviewed": []})
    if not isinstance(coverage, dict):
        raise TypeError("success coverage must be an object")
    return {
        "conclusion": step.get("conclusion", "no_material_concerns"),
        "summary": summary,
        "findings": [],
        "uncertainties": [],
        "coverage": coverage,
    }


def _write_result(session_id: str, review: dict[str, Any]) -> None:
    raw = json.dumps(review, ensure_ascii=False, separators=(",", ":"))
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": session_id,
        "result": raw,
        "structured_output": review,
        "modelUsage": {"claude-opus-fake": {}},
        "duration_ms": 1,
    }
    print(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")), flush=True)


def _run_provider(arguments: list[str], stdin: bytes, plan: dict[str, Any]) -> int:
    call_id, step_index, step, session_id, _, validation_error = _claim_provider_call(
        plan, arguments, stdin
    )
    if validation_error:
        print(validation_error, file=sys.stderr, flush=True)
        _finish_call(call_id, 72)
        return 72

    action = step["action"]
    if action == "success":
        _write_result(session_id, _response(step, step_index, arguments))
        _finish_call(call_id, 0)
        return 0
    if action == "malformed":
        envelope = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": session_id,
            "result": step.get("result", "{"),
        }
        print(json.dumps(envelope, separators=(",", ":")), flush=True)
        _finish_call(call_id, 0)
        return 0
    if action == "crash":
        exit_code = step.get("exit_code", 73)
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            raise RuntimeError("crash exit_code must be an integer")
        message = step.get("stderr", "Fake Claude crashed")
        print(str(message), file=sys.stderr, flush=True)
        _finish_call(call_id, exit_code)
        os._exit(exit_code)
    if action == "hang":
        seconds = step.get("seconds", 3600)
        if not isinstance(seconds, (int, float)) or seconds < 0:
            raise RuntimeError("hang seconds must be non-negative")
        if step.get("ignore_sigterm"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(seconds)
        _write_result(session_id, _response(step, step_index, arguments))
        _finish_call(call_id, 0)
        return 0

    print(f"Unknown fake Claude action: {action}", file=sys.stderr, flush=True)
    _finish_call(call_id, 74)
    return 74


def main() -> int:
    arguments = sys.argv[1:]
    plan = _load_plan()

    if "--version" in arguments or "-v" in arguments:
        _record_simple_call("version", arguments, b"")
        print(plan.get("version", DEFAULT_VERSION))
        return 0
    if "--help" in arguments or "-h" in arguments:
        _record_simple_call("help", arguments, b"")
        print(HELP_TEXT, end="")
        return 0
    if len(arguments) >= 2 and arguments[:2] == ["auth", "status"]:
        auth = plan.get(
            "auth",
            {"loggedIn": True, "authMethod": "fake", "apiProvider": "fake"},
        )
        if not isinstance(auth, dict):
            raise RuntimeError("FAKE_CLAUDE_PLAN.auth must be an object")
        exit_code = 0 if auth.get("loggedIn") is True else 1
        _record_simple_call("auth", arguments, b"", exit_code=exit_code)
        print(json.dumps(auth, separators=(",", ":")))
        return exit_code

    stdin = sys.stdin.buffer.read()
    return _run_provider(arguments, stdin, plan)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"fake claude configuration error: {exc}", file=sys.stderr)
        raise SystemExit(64) from None
