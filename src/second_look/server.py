"""Minimal durable MCP front end for SecondLook."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from second_look import __version__
from second_look.claude import SecondLookError, validate_request
from second_look.receipts import ReceiptError, ReceiptStore

SERVER_NAME = "second-look"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", PROTOCOL_VERSION})
MAX_STATUS_WAIT_SECONDS = 30
_PARSE_ERROR = object()
_DETACHED_WORKERS: set[subprocess.Popen[Any]] = set()
_DETACHED_WORKERS_LOCK = threading.Lock()


def _reap_detached_worker(process: subprocess.Popen[Any]) -> None:
    try:
        process.wait()
    finally:
        with _DETACHED_WORKERS_LOCK:
            _DETACHED_WORKERS.discard(process)


def _material_schema() -> dict[str, Any]:
    return {
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "text"},
                    "name": {"type": "string", "minLength": 1},
                    "content": {"type": "string", "minLength": 1},
                },
                "required": ["kind", "name", "content"],
            },
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "path"},
                    "path": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 1},
                },
                "required": ["kind", "path"],
            },
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "directory"},
                    "path": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 1},
                    "include": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 1},
                        "default": ["**/*"],
                    },
                    "exclude": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "default": [],
                    },
                    "must_review": {
                        "type": "boolean",
                        "default": False,
                        "description": "Require complete coverage in review mode.",
                    },
                },
                "required": ["kind", "path"],
            },
        ]
    }


INVOKE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "invocation_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Stable caller-generated idempotency key for this request.",
        },
        "mode": {
            "type": "string",
            "enum": ["review", "consult"],
            "description": "Review an existing artifact or consult on an open decision.",
        },
        "stance": {
            "type": "string",
            "enum": ["balanced", "adversarial"],
            "default": "balanced",
        },
        "objective": {"type": "string", "minLength": 1},
        "question": {"type": "string", "minLength": 1},
        "constraints": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "default": [],
        },
        "cwd": {
            "type": "string",
            "minLength": 1,
            "description": "Absolute project working directory Claude may inspect.",
        },
        "materials": {
            "type": "array",
            "minItems": 1,
            "maxItems": 64,
            "items": _material_schema(),
        },
    },
    "required": [
        "invocation_id",
        "mode",
        "objective",
        "question",
        "cwd",
        "materials",
    ],
}

TOOLS = [
    {
        "name": "invoke",
        "description": (
            "Start one durable Claude Code opinion. Claude runs in the supplied project cwd "
            "with Opus/max, plan mode, and its default tools. The same invocation_id and "
            "request return the existing receipt. The worker automatically resumes the exact "
            "Claude session at most three times after a recoverable bad turn."
        ),
        "inputSchema": INVOKE_SCHEMA,
    },
    {
        "name": "status",
        "description": (
            "Return small durable receipt metadata. It never includes the full answer. "
            "Optionally wait up to 30 seconds for a state change."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "receipt_id": {"type": "string"},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 30},
            },
            "required": ["receipt_id"],
        },
    },
    {
        "name": "read",
        "description": "Read a sealed answer in stable Unicode character chunks.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "receipt_id": {"type": "string"},
                "cursor": {"type": "integer", "minimum": 0, "default": 0},
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 32000,
                    "default": 20000,
                },
            },
            "required": ["receipt_id"],
        },
    },
    {
        "name": "cancel",
        "description": "Request durable cancellation of a running receipt. Idempotent.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"receipt_id": {"type": "string"}},
            "required": ["receipt_id"],
        },
    },
]


class Service:
    def __init__(self, store: ReceiptStore | None = None) -> None:
        self.store = store or ReceiptStore()

    def invoke(self, arguments: Any) -> dict[str, Any]:
        request = validate_request(arguments)
        receipt = self.store.reserve(
            request["invocation_id"],
            request,
            purpose=request["mode"],
            cwd=request["cwd"],
        )
        receipt.pop("created")
        if self.store.claim_dispatch(receipt["receipt_id"]):
            self._spawn_worker(receipt["receipt_id"])
        receipt = self.store.reconcile_stale(receipt["receipt_id"])
        receipt["next"] = (
            "Poll status with this receipt_id. When succeeded, call read from cursor 0."
        )
        return receipt

    def _spawn_worker(self, receipt_id: str) -> None:
        source_root = Path(__file__).resolve().parents[1]
        repository_root = Path(__file__).resolve().parents[2]
        environment = os.environ.copy()
        current_pythonpath = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            f"{source_root}{os.pathsep}{current_pythonpath}"
            if current_pythonpath
            else str(source_root)
        )
        log_path = self.store.receipts_root / receipt_id / "worker.log"
        descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "second_look.worker", receipt_id],
                stdin=subprocess.DEVNULL,
                stdout=descriptor,
                stderr=descriptor,
                cwd=str(repository_root),
                env=environment,
                close_fds=True,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            os.close(descriptor)
            self.store.transition(
                receipt_id,
                "failed",
                expected="starting",
                error_code="WORKER_SPAWN_FAILED",
                error_message=str(exc),
                retry_safe=True,
            )
            raise SecondLookError(
                f"Failed to start SecondLook worker: {exc}",
                code="WORKER_SPAWN_FAILED",
            ) from exc
        os.close(descriptor)
        if process.poll() is not None:
            status = self.store.reconcile_stale(receipt_id)
            if not status["done"]:
                self.store.transition(
                    receipt_id,
                    "indeterminate",
                    expected={"starting", "running", "recovering", "sealing"},
                    error_code="WORKER_EXITED",
                    error_message=(
                        f"Worker exited without a terminal result: {process.returncode}"
                    ),
                    retry_safe=False,
                )
            return
        # Reap normally while the MCP process is alive. If the host closes the
        # STDIO server first, the new session keeps running and the OS adopts it.
        with _DETACHED_WORKERS_LOCK:
            _DETACHED_WORKERS.add(process)
        threading.Thread(
            target=_reap_detached_worker,
            args=(process,),
            name=f"second-look-reaper-{receipt_id[:8]}",
            daemon=True,
        ).start()

    def status(self, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict) or set(arguments) - {
            "receipt_id",
            "wait_seconds",
        }:
            raise SecondLookError(
                "status accepts only receipt_id and wait_seconds",
                code="INVALID_REQUEST",
            )
        receipt_id = arguments.get("receipt_id")
        wait_seconds = arguments.get("wait_seconds", 0)
        if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, int):
            raise SecondLookError(
                "wait_seconds must be an integer", code="INVALID_REQUEST"
            )
        wait_seconds = max(0, min(wait_seconds, MAX_STATUS_WAIT_SECONDS))
        initial = self.store.reconcile_stale(receipt_id)
        if wait_seconds and not initial["done"]:
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(min(0.2, deadline - time.monotonic()))
                current = self.store.reconcile_stale(receipt_id)
                if current["done"] or current["updated_at"] != initial["updated_at"]:
                    return current
        return self.store.reconcile_stale(receipt_id)

    def read(self, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict) or set(arguments) - {
            "receipt_id",
            "cursor",
            "max_chars",
        }:
            raise SecondLookError(
                "read accepts only receipt_id, cursor, and max_chars",
                code="INVALID_REQUEST",
            )
        return self.store.read_answer(
            arguments.get("receipt_id"),
            cursor=arguments.get("cursor", 0),
            max_chars=arguments.get("max_chars", 20_000),
        )

    def cancel(self, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict) or set(arguments) != {"receipt_id"}:
            raise SecondLookError(
                "cancel requires only receipt_id", code="INVALID_REQUEST"
            )
        return self.store.request_cancel(arguments.get("receipt_id"))


@dataclass
class ProtocolSession:
    protocol_version: str = PROTOCOL_VERSION


def _tool_result(
    payload: dict[str, Any], protocol_version: str, *, is_error: bool = False
) -> dict[str, Any]:
    # Keep large chunks in text only. structuredContent carries only small routing metadata.
    text_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    result: dict[str, Any] = {"content": [{"type": "text", "text": text_payload}]}
    if protocol_version == PROTOCOL_VERSION:
        if "chunk" in payload:
            result["structuredContent"] = {
                key: value for key, value in payload.items() if key != "chunk"
            }
        else:
            result["structuredContent"] = payload
    if is_error:
        result["isError"] = True
    return result


def handle_request(
    request: Any,
    service: Service,
    session: ProtocolSession | None = None,
) -> dict[str, Any] | None:
    session = session or ProtocolSession()
    if not isinstance(request, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    request_id = request.get("id")
    method = request.get("method")
    if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    params = request.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "Invalid params"},
        }
    if request_id is None:
        return None
    if method == "initialize":
        requested = params.get("protocolVersion")
        session.protocol_version = (
            requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": session.protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": (
                    "Use invoke for one material review or consultation, then poll status and "
                    "read the sealed answer. Invoke is idempotent by invocation_id. Recovery "
                    "uses the same Claude session automatically, at most three times. Claude "
                    "advises; Codex must verify and adjudicate the result."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}
    if method == "resources/templates/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"resourceTemplates": []},
        }
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            if name == "invoke":
                payload = service.invoke(arguments)
            elif name == "status":
                payload = service.status(arguments)
            elif name == "read":
                payload = service.read(arguments)
            elif name == "cancel":
                payload = service.cancel(arguments)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
        except (SecondLookError, ReceiptError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _tool_result(
                    {
                        "error": {
                            "code": getattr(exc, "code", type(exc).__name__),
                            "message": str(exc),
                        }
                    },
                    session.protocol_version,
                    is_error=True,
                ),
            }
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": _tool_result(payload, session.protocol_version),
        }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method: {method}"},
    }


def read_message(stream: BinaryIO) -> tuple[Any | None, bool]:
    first = stream.readline()
    if not first:
        return None, False
    line = first.decode("utf-8").rstrip("\r\n")
    if line.lower().startswith("content-length:"):
        try:
            length = int(line.split(":", 1)[1].strip())
        except ValueError:
            return None, False
        while True:
            header = stream.readline()
            if not header:
                return None, False
            if header in {b"\r\n", b"\n"}:
                break
        try:
            return json.loads(stream.read(length).decode("utf-8")), False
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _PARSE_ERROR, False
    try:
        return json.loads(line), True
    except json.JSONDecodeError:
        return _PARSE_ERROR, True


def write_message(stream: BinaryIO, response: dict[str, Any], ndjson: bool) -> None:
    payload = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if ndjson:
        stream.write(payload + b"\n")
    else:
        stream.write(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
    stream.flush()


def serve(stdin: BinaryIO, stdout: BinaryIO, service: Service) -> None:
    session = ProtocolSession()
    while True:
        request, ndjson = read_message(stdin)
        if request is None:
            return
        if request is _PARSE_ERROR:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            response = handle_request(request, service, session)
        if response is not None:
            write_message(stdout, response, ndjson)


def main() -> None:
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    stdout = getattr(sys.stdout, "buffer", sys.stdout)
    serve(stdin, stdout, Service())


if __name__ == "__main__":
    main()
