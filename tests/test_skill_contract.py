from __future__ import annotations

import inspect
import json
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "second-look"
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from second_look import (  # noqa: E402
    __version__,
    claude,
    receipts,
    server,
    worker,
)


class SkillContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.instructions = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        cls.metadata = (SKILL / "agents" / "openai.yaml").read_text(encoding="utf-8")
        cls.normalized = " ".join(cls.instructions.split())

    def test_frontmatter_has_only_name_and_description(self) -> None:
        match = re.match(r"^---\n(.*?)\n---", self.instructions, re.DOTALL)
        self.assertIsNotNone(match)
        keys = [line.split(":", 1)[0] for line in match.group(1).splitlines()]
        self.assertEqual(keys, ["name", "description"])

    def test_implicit_invocation_has_strict_positive_and_negative_gates(self) -> None:
        self.assertIn("allow_implicit_invocation: true", self.metadata)
        for phrase in (
            "user explicitly asks",
            "Invoke automatically only when all are true",
            "task is non-trivial",
            "genuine unresolved tradeoff",
            "focused, non-sensitive packet",
            "advice could change a material decision",
        ):
            self.assertIn(phrase, self.normalized)

        for phrase in (
            "Do not invoke for routine edits",
            "factual lookups",
            "deterministic checks",
            "cosmetic choices",
            "rubber-stamp",
            "Do not invoke after the user declines",
            "secrets, credentials, personal data",
        ):
            self.assertIn(phrase, self.normalized)

    def test_skill_and_mcp_expose_review_consult_and_four_tools(self) -> None:
        self.assertEqual(
            server.INVOKE_SCHEMA["properties"]["mode"]["enum"],
            ["review", "consult"],
        )
        self.assertEqual(
            [tool["name"] for tool in server.TOOLS],
            ["invoke", "status", "read", "cancel"],
        )
        for mode in ("review", "consult"):
            self.assertIn(f"`{mode}`", self.instructions)
        for tool in ("invoke", "status", "read", "cancel"):
            self.assertIn(f"`{tool}`", self.instructions)

    def test_worker_owns_same_session_recovery_and_caps_it_at_three(self) -> None:
        self.assertEqual(receipts.MAX_RESUMES, 3)
        self.assertNotIn("resume", server.INVOKE_SCHEMA["properties"])
        self.assertNotIn("session_id", server.INVOKE_SCHEMA["properties"])
        run_source = inspect.getsource(worker.Worker.run)
        self.assertIn("self.store.begin_attempt", run_source)
        self.assertIn("range(4)", run_source)
        self.assertIn("ResumeLimitError", run_source)
        self.assertIn("worker handles", self.instructions)
        self.assertIn("same session up to three times", self.instructions)
        self.assertIn("Do not start a fresh replacement", self.instructions)

        with tempfile.TemporaryDirectory() as temporary_root:
            store = receipts.ReceiptStore(temporary_root)
            receipt = store.reserve(
                "contract-recovery-limit",
                {"mode": "review"},
                purpose="review",
                cwd=str(ROOT),
            )
            receipt_id = receipt["receipt_id"]
            self.assertTrue(store.claim_dispatch(receipt_id))
            for attempt_no in range(receipts.MAX_RESUMES + 1):
                attempt = store.begin_attempt(
                    receipt_id,
                    "initial" if attempt_no == 0 else "resume",
                )
                self.assertEqual(attempt["attempt_no"], attempt_no)
                store.finish_attempt(receipt_id, attempt_no, "failed")
            with self.assertRaises(receipts.ResumeLimitError):
                store.begin_attempt(receipt_id, "resume")

    def test_reviewer_uses_project_cwd_plan_mode_and_default_tools(self) -> None:
        command = claude.build_command(
            "/fake/claude",
            mode="review",
            session_id="00000000-0000-4000-8000-000000000000",
            add_dirs=[],
            resume=False,
        )
        permission_index = command.index("--permission-mode")
        self.assertEqual(command[permission_index + 1], "plan")
        self.assertNotIn("--tools", command)
        self.assertNotIn("--safe-mode", command)
        self.assertIn(
            'cwd=request["cwd"]', inspect.getsource(worker.Worker._run_attempt)
        )

        for phrase in (
            "actual project `cwd`",
            "normal tools",
            "Plan mode prevents it from editing",
        ):
            self.assertIn(phrase, self.instructions)

    def test_codex_adjudicates_every_actionable_item(self) -> None:
        for decision in ("adopt", "adapt", "reject", "defer"):
            self.assertIn(f"`{decision}`", self.instructions)
        self.assertIn("Then state Codex's final conclusion", self.instructions)
        self.assertIn(
            "Codex remains responsible for the final judgment", self.normalized
        )
        self.assertIn("Do not change artifacts merely because", self.instructions)

    def test_skill_selects_scope_and_fails_closed_on_incomplete_review(self) -> None:
        for phrase in (
            "focused review of named files",
            "`text` or `path` materials",
            "entire directory, package, module",
            "one `directory` material",
            "`must_review: true`",
            "authoritative manifest",
            "top-level `review_outcome`",
            "`incomplete_review`",
            "`effective_conclusion: cannot_judge`",
            "defer every reviewer item",
            "legacy v0.2 answer",
            "exact ID from the frozen directory manifest",
        ):
            self.assertIn(phrase, self.normalized)

        variants = server.INVOKE_SCHEMA["properties"]["materials"]["items"]["oneOf"]
        directory = next(
            variant
            for variant in variants
            if variant["properties"]["kind"].get("const") == "directory"
        )
        self.assertEqual(directory["required"], ["kind", "path"])
        self.assertEqual(
            set(directory["properties"]),
            {"kind", "path", "label", "include", "exclude", "must_review"},
        )
        self.assertFalse(directory["properties"]["must_review"]["default"])

    def test_skill_requires_lossless_concision_without_public_budget_knobs(
        self,
    ) -> None:
        for phrase in (
            "lossless concision",
            "preserve every distinct, relevant finding",
            "remove repetition and compress wording only",
            "Completeness takes priority over brevity",
            "Do not set a top N, token target, `maxItems`, `maxLength`",
            "never narrow the input materials",
        ):
            self.assertIn(phrase, self.normalized)

        public_properties = server.INVOKE_SCHEMA["properties"]
        for unsupported_parameter in (
            "verbosity",
            "output_budget",
            "output_tokens",
            "max_output_tokens",
        ):
            self.assertNotIn(unsupported_parameter, public_properties)

        def assert_no_output_length_limit(value: object) -> None:
            if isinstance(value, dict):
                self.assertNotIn("maxItems", value)
                self.assertNotIn("maxLength", value)
                for nested in value.values():
                    assert_no_output_length_limit(nested)
            elif isinstance(value, list):
                for nested in value:
                    assert_no_output_length_limit(nested)

        assert_no_output_length_limit(claude.REVIEW_SCHEMA)
        assert_no_output_length_limit(claude.CONSULT_SCHEMA)

        policy = " ".join(claude.REVIEWER_POLICY.split())
        for phrase in (
            "Preserve every distinct, relevant",
            "Put the most important points first",
            "Remove repetition and compress wording only",
            "do not omit content for brevity",
            "Completeness takes priority over brevity",
        ):
            self.assertIn(phrase, policy)

    def test_plugin_manifest_and_mcp_paths_match_v030(self) -> None:
        manifest = json.loads(
            (ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        mcp_manifest = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertEqual(manifest["name"], "second-look")
        self.assertEqual(manifest["version"], "0.3.0")
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(manifest["version"], project["project"]["version"])
        self.assertEqual(manifest["skills"], "./skills/")
        self.assertEqual(manifest["mcpServers"], "./.mcp.json")
        self.assertTrue((ROOT / manifest["skills"]).is_dir())
        self.assertTrue((ROOT / manifest["mcpServers"]).is_file())

        self.assertEqual(set(mcp_manifest), {"mcpServers"})
        self.assertEqual(set(mcp_manifest["mcpServers"]), {"second-look"})
        config = mcp_manifest["mcpServers"]["second-look"]
        self.assertEqual(config["command"], "python3")
        self.assertEqual(config["args"], ["-m", "second_look.server"])
        self.assertEqual(config["cwd"], ".")
        self.assertEqual(
            config["env"],
            {
                "PYTHONPATH": "./src",
                "SECOND_LOOK_TIMEOUT_SECONDS": "1800",
            },
        )
        self.assertEqual(worker.DEFAULT_TIMEOUT_SECONDS, 1800)
        plugin_cwd = (ROOT / config["cwd"]).resolve()
        self.assertEqual(plugin_cwd, ROOT.resolve())
        self.assertTrue((plugin_cwd / config["env"]["PYTHONPATH"]).is_dir())
        self.assertIn('value: "second-look"', self.metadata)


if __name__ == "__main__":
    unittest.main()
