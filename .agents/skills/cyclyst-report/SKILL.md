---
name: cyclyst-report
description: >-
  Generate an audit-ready itemized PDF or CSV continuing-education report for a
  credential's current cycle and persist it to Google Drive Reports/ (or local
  data/reports/). Use when the user asks to export an audit report, renewal
  summary PDF, or activity CSV.
---

# Cyclyst Audit Report Export

Generate an itemized current-cycle PDF or CSV report for a single credential via
`ce_tracker.agent_cli export-report`.

## PII & Security Guardrails

- **Isolated Identity Boundary:** `export-report --format pdf` is the *only* routine
  export path that reads `IdentityStore` (`identities.json`) to render `member_id` and
  `cert_number` in the PDF header. Never print raw `member_id` or `cert_number` values
  into chat prose.
- **CSV Formula Injection Protection:** `export-report --format csv` automatically
  neutralizes leading `=`, `+`, `-`, `@` characters (CWE-1236) and excludes `member_id`
  and `cert_number`.
- **Sharing Reminder:** Always remind the user to review exported PDFs (which contain
  unmasked Member ID / Certification Number when set) before sharing externally.

## Procedure

1. Identify the target credential ID (e.g. `cissp`, `cisa`, `crisc`, `pmp`, `aigp`)
   and requested format (`pdf` default, or `csv`).
2. Run the deterministic exporter:

   ```bash
   .venv/bin/python -m ce_tracker.agent_cli export-report \
     --credential <credential_id> \
     --format <pdf|csv>
   ```

3. Report the output summary (`filename`, `in_cycle_count`, `bytes`, and `location`):
   - When `CE_TRACKER_STORAGE=gdrive`, the report is uploaded to `Drive/<folder>/Reports/`
     and `location` is its Google Drive URL—bookmark it as an actionable `.url.json`
     artifact (`UserFacing: true`) so the user can open and review it directly.
   - When `CE_TRACKER_STORAGE=local`, link to the local file under `data/reports/`.
