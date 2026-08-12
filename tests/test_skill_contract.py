from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "second-look"


class SkillContractTests(unittest.TestCase):
    def test_skill_is_explicit_only(self) -> None:
        metadata = (SKILL / "agents" / "openai.yaml").read_text(encoding="utf-8")
        self.assertIn("allow_implicit_invocation: false", metadata)
        instructions = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("SecondLook MCP `review_start`", instructions)

    def test_frontmatter_has_only_name_and_description(self) -> None:
        content = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
        self.assertIsNotNone(match)
        keys = [line.split(":", 1)[0] for line in match.group(1).splitlines()]
        self.assertEqual(keys, ["name", "description"])

    def test_skill_forbids_automatic_changes_and_blind_acceptance(self) -> None:
        content = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Do not change artifacts merely because", content)
        self.assertIn("Codex remains responsible for the final judgment", content)
        for decision in ("adopt", "adapt", "reject", "defer"):
            self.assertIn(f"`{decision}`", content)


if __name__ == "__main__":
    unittest.main()
