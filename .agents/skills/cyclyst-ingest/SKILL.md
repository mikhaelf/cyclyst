---
name: cyclyst-ingest
description: >-
  Ingest candidate CE/CPE/PDU activities from personal Google Calendar, personal
  Gmail, or PDF/image documents dropped into Google Drive Inbox/, stage them into
  Pending Review with duplicate detection, and walk the user through explicit
  per-item approval or dismissal.
---

# Cyclyst Ingestion & Pending Review

Stage candidate continuing-education activities from **personal-account sources only**
into `pending_activities`, then guide the human through explicit per-item approval.

## Hard Guardrails

- **Single personal account only:** Never connect or query work/corporate Google
  Workspace accounts. Work-originating certificates or agendas enter only when the
  user explicitly drops an exported PDF/image into `Drive/<folder>/Inbox/`.
- **Stage only — never auto-approve:** Ingestion MUST only write to `pending_activities`.
  Never call `agent_cli approve-pending` without explicit human confirmation of the
  exact `applies`, `hours`, `category`, `date`, and `title` for that single item.
- **Never batch approvals:** Approve one item at a time (`guardrails.py` hard-blocks
  looped or batched `approve-pending` commands).
- **Never guess `category` or `applies`:** Leave both blank during staging; the user
  supplies them at approval time.
- **Read-only on Calendar & Gmail:** Use ONLY `gcalendar readonly ...` and
  `gmail readonly ...`. Never send, draft, trash, or modify emails or calendar events.

## Workflow 1 — Google Calendar Ingestion

1. Export recent personal Calendar events as JSON using `gcalendar` (default window:
   since the last `calendar_ingest_runs` watermark, or the last 30 days):

   ```bash
   gcalendar readonly events --start <ISO_START_RFC3339> --end <ISO_END_RFC3339> --max 100 --json > /tmp/cyclyst-events.json
   ```

2. Run Cyclyst's deterministic scorer & stager (works identically on `local` or `gdrive`
   storage via `CE_TRACKER_STORAGE`):

   ```bash
   .venv/bin/python -m ce_tracker.calendar_ingest --events-file /tmp/cyclyst-events.json
   rm -f /tmp/cyclyst-events.json
   ```

## Workflow 2 — Personal Gmail Ingestion

1. Search personal Gmail strictly read-only for CE completion emails, webinar receipts,
   and issuer confirmations (avoid piping to `grep`/`awk`; use Gmail query operators):

   ```bash
   gmail readonly search "(CPE OR PDU OR CEU OR \"certificate of completion\" OR webinar OR summit OR ISC2 OR ISACA OR PMI OR IAPP) newer_than:30d" --max 20
   ```

2. Read candidate messages (`gmail readonly read ... --max 5` or `gmail readonly get <ID>`)
   and, when a certificate/agenda PDF is attached, download it with
   `gmail readonly download-attachment` into a temporary directory for multimodal reading.
3. For each legitimate CE candidate, extract `date` (ISO `YYYY-MM-DD`), `provider`,
   `title`, and `hours` (omit `--hours` if uncertain; never fabricate hours) and stage
   with a sticky ID (`gmail:<message_id>`):

   ```bash
   .venv/bin/python -m ce_tracker.agent_cli stage-candidate \
     --id "gmail:<message_id>" \
     --date "YYYY-MM-DD" \
     --title "<Activity Title>" \
     --source "gmail" \
     --provider "<Provider>" \
     [--hours <N>]
   ```

## Workflow 3 — Google Drive `Inbox/` Multimodal Document Ingestion

Supports single certificates, *any* issuer's transcript PDF, and *any* multi-session
conference/retreat agenda (PDF or image) dropped into `Drive/<folder>/Inbox/`.

1. List `Inbox/` files using `DriveSQLiteBackend` (or `gdrive readonly ls <inbox_id> --json`).
2. Download each candidate file to a temporary directory and inspect it directly using
   multimodal file viewing (`view_file` on the PDF/image):
   - **Certificate (1 PDF → 1 candidate):** Extract `date`, `provider`, `title`, and
     stated `hours` (omit uncertain fields). Stage with `--id "inbox:<file_id>" --source "inbox-certificate"`.
   - **Issuer Transcript (multi-row PDF → 1 candidate per distinct activity):** Deduplicate
     repeated pool headings within the document, exclude rollover balance lines (note them
     to the user instead), and stage each activity with `--id "transcript:<file_id>:<index>" --source "inbox-transcript"`.
   - **Conference/Retreat Agenda (multi-session → 1 aggregate candidate):** Exclude
     hospitality/logistics blocks (meals, breaks, receptions, check-in, workouts), skip
     sessions with unknown end time (note them rather than guessing), sum qualifying hours,
     and pass an itemized `--breakdown` text with `--id "agenda:<file_id>" --source "inbox-agenda"`.
3. Only after staging succeeds, move the processed file from `Inbox/` to `Evidence/`
   via `DriveSQLiteBackend.move_to_evidence(file_id)`.

## Workflow 4 — Human-in-the-Loop Pending Review

1. Inspect the current Pending Review queue:

   ```bash
   .venv/bin/python -m ce_tracker.agent_cli list-pending
   ```

2. Present each pending item clearly (date, provider, title, suggested hours, source,
   `flagged` warning, `duplicate_of` / `duplicate_confidence`, and any agenda `breakdown`).
3. Ask the user for explicit approval or dismissal per item—including confirmed
   `applies` credential IDs, `hours`, and `category` for any item they choose to approve.
4. Execute **one single-record command per confirmed item**:

   ```bash
   # Approve (one item at a time; never batch/loop)
   .venv/bin/python -m ce_tracker.agent_cli approve-pending \
     --id "<pending_id>" \
     --applies "<cred1,cred2>" \
     --hours <N> \
     --category "<Category>"

   # Or dismiss permanently (sticky)
   .venv/bin/python -m ce_tracker.agent_cli dismiss-pending --id "<pending_id>"
   ```
