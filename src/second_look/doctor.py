"""Zero-cost SecondLook installation diagnostics."""

from __future__ import annotations

import argparse
import json
import sqlite3
from typing import Any

from second_look import __version__
from second_look.claude import SecondLookError, preflight_claude
from second_look.receipts import ReceiptError, ReceiptStore


def diagnose() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    ok = True
    try:
        claude = preflight_claude()
        checks.append(
            {
                "name": "claude_code",
                "ok": True,
                "version": claude["version"],
                "path": claude["path"],
            }
        )
    except SecondLookError as exc:
        ok = False
        checks.append(
            {"name": "claude_code", "ok": False, "code": exc.code, "message": str(exc)}
        )

    try:
        store = ReceiptStore()
        connection = store._connect()
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        database_ok = integrity == "ok"
        ok = ok and database_ok
        checks.append(
            {
                "name": "receipt_store",
                "ok": database_ok,
                "path": str(store.root),
                "schema_version": version,
                "integrity": integrity,
            }
        )
    except (ReceiptError, sqlite3.Error, OSError) as exc:
        ok = False
        checks.append({"name": "receipt_store", "ok": False, "message": str(exc)})

    return {"ok": ok, "version": __version__, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit compact JSON")
    options = parser.parse_args(argv)
    result = diagnose()
    if options.json:
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    else:
        print(f"SecondLook {result['version']}: {'ok' if result['ok'] else 'failed'}")
        for check in result["checks"]:
            detail = (
                check.get("version")
                or check.get("integrity")
                or check.get("message", "")
            )
            print(
                f"- {check['name']}: {'ok' if check['ok'] else 'failed'} {detail}".rstrip()
            )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
