"""Tests for .agents/scripts/guardrails.py (Antigravity PreToolUse safety hook). Run with:
    python -m unittest discover -s tests
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / ".agents" / "scripts" / "guardrails.py"
HOOKS_JSON = Path(__file__).resolve().parent.parent / ".agents" / "hooks.json"


def _run_hook(command_line: str) -> dict:
    payload = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_test",
            "name": "run_command",
            "args": {"CommandLine": command_line},
        },
    }
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


class AgentGuardrailsTests(unittest.TestCase):
    def test_hooks_json_is_valid_and_references_script(self):
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        self.assertIn("cyclyst-guardrails", config)
        hook_group = config["cyclyst-guardrails"]
        self.assertTrue(hook_group["enabled"])
        self.assertEqual(hook_group["PreToolUse"][0]["matcher"], "run_command")
        self.assertTrue(HOOK_SCRIPT.exists())

    def test_allows_normal_read_and_test_commands(self):
        for cmd in (
            ".venv/bin/python -m unittest discover -s tests",
            "python -m ce_tracker.portal_submit list-ready --credential cissp",
            "python -m ce_tracker.profile_sync diff --file badges.json",
            "git status -sb",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(_run_hook(cmd)["decision"], "allow")

    def test_force_asks_single_record_portal_and_profile_writes(self):
        for cmd in (
            "python -m ce_tracker.portal_submit record-submission --activity-id 42 --credential cissp --source automation",
            "python -m ce_tracker.portal_submit confirm-submission --activity-id 42 --credential cissp",
            "python -m ce_tracker.profile_sync apply --file badges.json",
            "python -m ce_tracker.agent_cli approve-pending --id p1 --applies cissp --hours 2",
        ):
            with self.subTest(cmd=cmd):
                result = _run_hook(cmd)
                self.assertEqual(result["decision"], "force_ask")
                self.assertIn("reason", result)

    def test_denies_batched_or_looped_portal_submissions(self):
        for cmd in (
            "for id in 1 2 3; do python -m ce_tracker.portal_submit record-submission --activity-id $id --credential cissp --source automation; done",
            "cat ids.txt | xargs -I{} python -m ce_tracker.portal_submit record-submission --activity-id {} --credential cissp --source automation",
            "python -m ce_tracker.portal_submit record-submission --activity-id 1 --credential cissp --source automation && python -m ce_tracker.portal_submit record-submission --activity-id 2 --credential cissp --source automation",
            "for id in p1 p2; do python -m ce_tracker.agent_cli approve-pending --id $id --applies cissp --hours 1; done",
            "python -m ce_tracker.agent_cli approve-pending --id p1 --applies cissp --hours 1 && python -m ce_tracker.agent_cli approve-pending --id p2 --applies cissp --hours 2",
        ):
            with self.subTest(cmd=cmd):
                result = _run_hook(cmd)
                self.assertEqual(result["decision"], "deny")

    def test_force_asks_direct_shell_access_to_identities_json(self):
        for cmd in (
            "cat data/identities.json",
            "jq . data/identities.json",
            "cp data/identities.json /tmp/out.json",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(_run_hook(cmd)["decision"], "force_ask")

    def test_denies_staging_private_data_files_in_git(self):
        for cmd in (
            "git add data/tracker.db",
            "git add data/secret_key",
            "git add identities.json",
            "git add data/",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(_run_hook(cmd)["decision"], "deny")

    def test_milestone_1_skills_have_valid_frontmatter(self):
        skills_root = Path(__file__).resolve().parent.parent / ".agents" / "skills"
        for name in ("cyclyst-dashboard", "cyclyst-ingest", "cyclyst-report"):
            skill_md = skills_root / name / "SKILL.md"
            self.assertTrue(skill_md.exists(), f"Missing {skill_md}")
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"))
            self.assertIn(f"name: {name}\n", text)
            self.assertIn("description:", text)


if __name__ == "__main__":
    unittest.main()
