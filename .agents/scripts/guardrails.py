#!/usr/bin/env python3
"""Antigravity PreToolUse guardrail hook for Cyclyst.

Reads the camelCase PreToolUse JSON payload from stdin and writes a strict protojson
decision object to stdout:
  - {"decision": "deny", "reason": "..."}      Hard block (batch portal writes, staging private files)
  - {"decision": "force_ask", "reason": "..."} Always prompt user (single-record mutations, PII store)
  - {"decision": "allow"}                      Permitted

Designed to stay stdlib-only and deterministic so it runs fast in any local or cloud sandbox.
"""

from __future__ import annotations

import json
import re
import sys

# Patterns that indicate looping/batching irreversible portal submission writes.
_LOOP_TOKENS_RE = re.compile(r"(?:\bfor\b|\bwhile\b|\bxargs\b|\bparallel\b)", re.I)

# Direct git staging of private/PII files (never allowed in this public repo).
_GIT_ADD_PRIVATE_RE = re.compile(
    r"\bgit\s+add\b[^\n;|&]*(?:(?:^|[\s/\"'])(?:data(?:/|\b)|tracker\.db\b|secret_key\b|identities\.json\b))",
    re.I,
)

# Direct shell inspection/copying of the isolated identities.json file.
_DIRECT_IDENTITY_ACCESS_RE = re.compile(
    r"(?:^|[;&|(\s])(?:cat|head|tail|less|more|grep|rg|jq|cp|mv|scp|curl|python3?\s+-c)\b[^\n;|&]*\bidentities\.json\b",
    re.I,
)

# Single-record irreversible ledger or credential writes that require explicit human confirmation.
_PORTAL_MUTATION_RE = re.compile(
    r"\bportal_submit\b[^\n;|&]*\b(?:record-submission|confirm-submission)\b",
    re.I,
)
_PROFILE_APPLY_RE = re.compile(r"\bprofile_sync\b[^\n;|&]*\bapply\b", re.I)
_APPROVE_PENDING_RE = re.compile(r"\bagent_cli\b[^\n;|&]*\bapprove-pending\b", re.I)


def evaluate_command(command_line: str) -> dict[str, str]:
    """Evaluate a shell CommandLine against Cyclyst's hard guardrails."""
    cmd = (command_line or "").strip()
    if not cmd:
        return {"decision": "allow"}

    # 1. Hard block: never stage private DB, CSRF secret, or isolated identities.json in git.
    if _GIT_ADD_PRIVATE_RE.search(cmd):
        return {
            "decision": "deny",
            "reason": (
                "Cyclyst privacy guardrail: never stage data/, tracker.db, secret_key, "
                "or identities.json in git."
            ),
        }

    # 2. Hard block: never batch or loop portal_submit mutations or pending-activity approvals.
    record_hits = len(re.findall(r"\brecord-submission\b", cmd, re.I))
    confirm_hits = len(re.findall(r"\bconfirm-submission\b", cmd, re.I))
    approve_hits = len(re.findall(r"\bapprove-pending\b", cmd, re.I))
    if record_hits > 1 or confirm_hits > 1:
        return {
            "decision": "deny",
            "reason": (
                "Cyclyst hard rule: batching multiple portal submission writes in one command "
                "is blocked. Record or confirm one human-approved activity at a time."
            ),
        }
    if approve_hits > 1:
        return {
            "decision": "deny",
            "reason": (
                "Cyclyst hard rule: batching multiple pending-activity approvals in one command "
                "is blocked. Approve one human-reviewed activity at a time."
            ),
        }
    if (record_hits or confirm_hits or approve_hits) and _LOOP_TOKENS_RE.search(cmd):
        return {
            "decision": "deny",
            "reason": (
                "Cyclyst hard rule: looped/batched activity approvals or portal submission writes "
                "are blocked. Confirm and record one activity at a time."
            ),
        }

    # 3. Force explicit user confirmation on single-record activity, ledger, or credential writes.
    if _PORTAL_MUTATION_RE.search(cmd):
        return {
            "decision": "force_ask",
            "reason": (
                "Cyclyst human-in-the-loop guardrail: confirm this single portal submission "
                "ledger update before writing."
            ),
        }
    if _APPROVE_PENDING_RE.search(cmd):
        return {
            "decision": "force_ask",
            "reason": (
                "Cyclyst human-in-the-loop guardrail: approving a pending item commits to "
                "activities and requires explicit human confirmation."
            ),
        }
    if _PROFILE_APPLY_RE.search(cmd):
        return {
            "decision": "force_ask",
            "reason": (
                "Cyclyst human-in-the-loop guardrail: profile_sync apply mutates the "
                "credentials table and requires explicit human supervision."
            ),
        }

    # 4. Force explicit user confirmation before directly reading/copying identities.json.
    if _DIRECT_IDENTITY_ACCESS_RE.search(cmd):
        return {
            "decision": "force_ask",
            "reason": (
                "Cyclyst PII guardrail: identities.json holds sensitive issuer member_id and "
                "cert_number values and should only be read for audit PDF exports or explicit edits."
            ),
        }

    return {"decision": "allow"}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        # Fail open with a valid protojson allow object if stdin is unexpectedly empty/malformed.
        print(json.dumps({"decision": "allow"}))
        return 0

    tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
    args = tool_call.get("args") if isinstance(tool_call, dict) else None
    command_line = ""
    if isinstance(args, dict):
        command_line = args.get("CommandLine") or args.get("commandLine") or args.get("command") or ""

    print(json.dumps(evaluate_command(command_line)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
