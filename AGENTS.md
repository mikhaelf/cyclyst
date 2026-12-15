# Cyclyst — Agent Rules & Hard Guardrails

Cyclyst is a personal CE/CPE/PDU credential renewal tracker (CISSP, CISA, CRISC, PMP, AIGP, etc.).
All agent sessions working in or with this repository MUST obey the invariants below.

## 1. Hard Human-in-the-Loop Invariants

- **Never commit activities autonomously.** Automated ingestion (Calendar, Gmail, Drive Inbox PDFs) may ONLY stage candidates into `pending_activities`. Moving an item into `activities` or modifying `credentials` requires explicit human approval per item.
- **Never auto-submit to issuer portals.** Portal submission (`cpe.isc2.org`, `ccrs.pmi.org`, ISACA, IAPP) is strictly one record at a time, with a live-portal duplicate check first and an explicit human go/no-go before every irreversible Submit click. Never batch or loop `portal_submit record-submission`.
- **The issuer's portal is the system of record.** Never guess categories, CPE/PDU types, domains, grace periods, or carryover caps. Leave uncertain mappings blank or flagged for human choice. Round ISC2 credits *down* to 0.25 increments (`portal_submit.isc2_credits`), never up.

## 2. Deterministic Math & State Integrity

- **Never compute compliance math in prose.** Always delegate cycle pace, annual floors, grace periods, nested category rollups, carryover scaling, and dependency cascades to `ce_tracker/progress.py`.
- **Always use the storage abstraction.** Open database sessions via `ce_tracker.storage.get_backend().connect(readonly=...)` rather than raw `sqlite3.connect(...)`. Pass `readonly=True` for queries, dashboards, and diffs.
- **Never delete activity history.** Retention (`ce_tracker/retention.py`) archives rows non-destructively only after writing a timestamped CSV backup.

## 3. Sensitive Issuer ID Isolation (PII Boundary)

- `member_id` and `cert_number` are real issuer account/credential numbers stored in the isolated `IdentityStore` (`data/identities.json`, mode `0600`).
- **Do not load `identities.json` during routine turns** (dashboard views, calendar/Gmail ingestion, badge sync). Use `ce_tracker.storage.strip_identity_fields()` when serializing credentials for agent context.
- Only read `IdentityStore` when explicitly generating an audit PDF (`ce_tracker/reports.py`) or when the user asks to view/update credential identity fields.
- **No personal/work account co-mingling:** Cyclyst runs strictly on a single **Personal Gmail + Paid Google AI Pro** account. Never suggest or configure connecting work/corporate Google Workspace OAuth plugins into a personal Antigravity session; anything originating from work enters only via explicit user-controlled exports dropped into Drive `Inbox/` or manual entry.
- **Never commit private data or real IDs to git** (`data/`, `tracker.db`, `secret_key`, `identities.json`, real badge UUIDs, or personal member/cert numbers).

## 4. Development & Verification

- Use the repo virtualenv at `.venv/bin/python` (provisioned automatically by `.agents/environment.json`).
- After any code change, run the full test suite before reporting done:
  ```bash
  .venv/bin/python -m unittest discover -s tests
  ```
- Preserve all existing comments and docstrings unrelated to your change.
