---
name: cyclyst-dashboard
description: >-
  Compute live CE/CPE/PDU credential renewal progress and render an interactive
  Cyclyst dashboard artifact without starting a local server. Use when the user
  asks for their credential status, pace check, renewal deadlines, pending
  review count, or Cyclyst dashboard.
---

# Cyclyst Dashboard

Render a live, deterministic credential renewal dashboard from the active Cyclyst
storage backend (`CE_TRACKER_STORAGE=gdrive` or `local`) without loading sensitive
issuer IDs (`identities.json`) and without doing cycle math in prose.

## Prerequisites & Guardrails

- **Deterministic math only:** Never estimate percentages, days left, grace windows,
  carryover, or category pass/fail manually. Always run `ce_tracker.agent_cli dashboard-json`.
- **PII isolation:** `dashboard-json` automatically strips `member_id` and `cert_number`
  and never reads `identities.json`. Do not read `identities.json` for dashboard turns.
- **Sandbox testing:** For demo/sandbox runs, set `CE_TRACKER_STORAGE=gdrive`,
  `CE_TRACKER_DRIVE_FOLDER="Cyclyst-Test"`, and initialize once with
  `.venv/bin/python -m ce_tracker.agent_cli init-store --demo`.

## Procedure

1. **Fetch computed JSON state** (strictly read-only):

   ```bash
   .venv/bin/python -m ce_tracker.agent_cli dashboard-json
   ```

   If the backend has not been initialized yet and the user asks to bootstrap an empty
   (or demo) store, run:

   ```bash
   .venv/bin/python -m ce_tracker.agent_cli init-store [--demo]
   ```

2. **Render an interactive HTML dashboard artifact** (following the `generative_ui` skill):
   - Write a self-contained HTML artifact in `<Artifact Directory Path>/cyclyst_dashboard.html`
     with `UserFacing: true` and `RequestFeedback: false`.
   - Display:
     - **Summary header strip:** active credentials, `at-risk` / `grace-period` / `expired`
       counts, Pending Review queue count, and total activities Ready to Submit.
     - **Per-credential cards:** status badge (`status_label` + `status_color`), SVG progress
       ring (`pct`), `earned_label` (preserving transparency across logged + portal-adjusted +
       carryover hours), `days_label`, `annual_label`, nested `categories` bars (`depth`,
       `rule_type` min/max, pass/fail indicator), `cascade_note` warning callouts, and
       `ready_to_submit_count` / `pending_reconcile_count`.
     - **Pending Review preview tab/drawer:** list items in `pending_review` with duplicate
       warnings (`duplicate_of`, `duplicate_confidence`) and flagged badges—clearly marked
       read-only until approved via `cyclyst-ingest`.
     - **Archived credentials collapsible section.**

3. **Highlight actionable alerts concisely in chat:**
   - Call out any `expired`, `grace-period`, or `at-risk` credentials, upcoming calendar-year
     cutoffs, pending review items awaiting approval, or pending portal reconciliations.
