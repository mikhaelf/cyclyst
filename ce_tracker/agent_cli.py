"""Deterministic JSON CLI for Antigravity agent skills (`python -m ce_tracker.agent_cli`).

Keeps compliance math (`progress.py`), duplicate scoring (`calendar_ingest.py`), portal ledger
queries (`portal_submit.py`), and audit PDF/CSV generation (`reports.py`) strictly in tested
Python rather than prose, while routing all persistence through `storage.get_backend()`.

PII isolation boundary:
- `dashboard-json`, `list-pending`, `stage-candidate`, `approve-pending`, and `dismiss-pending`
  NEVER touch `IdentityStore` and strip `member_id`/`cert_number` from all output.
- Only `export-report --format pdf` reads `IdentityStore` for the requested credential.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
from datetime import date
from typing import Any

from . import calendar_ingest, db, portal_submit, progress, reports, views
from .storage import StorageBackend, get_backend, strip_identity_fields

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _csv_safe(value: Any) -> str:
    text = str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def build_dashboard_payload(conn, *, today: date | None = None) -> dict[str, Any]:
    """Compute a complete, PII-stripped JSON snapshot of all credentials and queues."""
    today = today or date.today()
    active_rows = conn.execute(
        "SELECT * FROM credentials WHERE archived = 0 ORDER BY rowid"
    ).fetchall()
    archived_rows = conn.execute(
        "SELECT * FROM credentials WHERE archived = 1 ORDER BY rowid"
    ).fetchall()

    computed_by_id: dict[str, dict[str, Any]] = {}
    activities_by_id: dict[str, list[Any]] = {}
    categories_by_id: dict[str, list[Any]] = {}

    for row in active_rows:
        cid = row["id"]
        cats = views._fetch_categories(conn, cid)
        acts = views._fetch_applicable_activities(conn, cid)
        categories_by_id[cid] = cats
        activities_by_id[cid] = acts
        computed_by_id[cid] = progress.compute_progress(row, acts, cats, today=today)

    status_by_id = {cid: prog["status"] for cid, prog in computed_by_id.items()}
    for row in archived_rows:
        status_by_id[row["id"]] = "expired"

    credentials_out: list[dict[str, Any]] = []
    for row in active_rows:
        cid = row["id"]
        prog = computed_by_id[cid]
        final_status, cascade_note = progress.apply_dependency_cascade(
            row, prog["status"], status_by_id
        )
        safe_row = strip_identity_fields(row)
        ready = portal_submit.ready_to_submit(conn, cid) if row["renewal_type"] == "cpe_hours" else []
        pending_rec = (
            portal_submit.pending_reconciliation(conn, cid)
            if row["renewal_type"] == "cpe_hours"
            else []
        )

        credentials_out.append({
            "id": cid,
            "name": safe_row["name"],
            "issuer": safe_row["issuer"],
            "renewal_type": safe_row["renewal_type"],
            "cycle_label": views._cycle_label(row),
            "cycle_start_date": safe_row.get("cycle_start_date"),
            "cycle_end_date": safe_row.get("cycle_end_date"),
            "status": final_status,
            "status_label": views.STATUS_LABEL.get(final_status, final_status),
            "status_color": views.STATUS_COLOR.get(final_status, "#667085"),
            "pct": prog["pct"],
            "earned": prog["earned"],
            "earned_logged": prog["earned_logged"],
            "earned_adjustment": prog["earned_adjustment"],
            "carryover_earned": prog["carryover_earned"],
            "total": safe_row.get("total"),
            "unit": safe_row.get("unit"),
            "days_left": prog["days_left"],
            "grace_days_left": prog["grace_days_left"],
            "on_track": prog["on_track"],
            "annual_minimum": safe_row.get("annual_minimum"),
            "annual_minimum_type": safe_row.get("annual_minimum_type"),
            "annual_earned": prog["annual_earned"],
            "annual_label": views._annual_label(row, prog["annual_earned"]),
            "earned_label": views._earned_label(row, prog),
            "days_label": views._days_label(final_status, prog["days_left"], prog["grace_days_left"]),
            "cascade_note": cascade_note,
            "note": safe_row.get("note"),
            "badge_platform": safe_row.get("badge_platform"),
            "badge_url": safe_row.get("badge_url"),
            "categories": prog["category_results"],
            "ready_to_submit_count": len(ready),
            "pending_reconcile_count": len(pending_rec),
        })

    pending_rows = conn.execute(
        "SELECT id, date, provider, title, hours_guess, applies, source, flagged, "
        "category, duplicate_of, duplicate_confidence, breakdown "
        "FROM pending_activities WHERE status = 'pending' ORDER BY date DESC, id"
    ).fetchall()

    archived_out = [
        {
            "id": r["id"],
            "name": r["name"],
            "issuer": r["issuer"],
            "retired_label": r["retired_label"],
        }
        for r in archived_rows
    ]

    return {
        "generated_on": today.isoformat(),
        "credentials": credentials_out,
        "archived_credentials": archived_out,
        "pending_review": [dict(r) for r in pending_rows],
        "summary": {
            "active_count": len(credentials_out),
            "at_risk_count": sum(1 for c in credentials_out if c["status"] == "at-risk"),
            "grace_period_count": sum(1 for c in credentials_out if c["status"] == "grace-period"),
            "expired_count": sum(1 for c in credentials_out if c["status"] == "expired"),
            "pending_review_count": len(pending_rows),
            "total_ready_to_submit": sum(c["ready_to_submit_count"] for c in credentials_out),
        },
    }


def stage_single_candidate(
    conn,
    *,
    candidate_id: str,
    activity_date: str,
    title: str,
    source: str,
    provider: str | None = None,
    hours_guess: float | None = None,
    flagged: bool = True,
    breakdown: str | None = None,
) -> dict[str, Any]:
    """Stage one candidate into `pending_activities` with sticky dedup and duplicate scoring.

    Never writes to `activities` and never guesses `category` or `applies`.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO pending_activities "
        "(id, date, provider, title, hours_guess, applies, source, flagged, status, breakdown) "
        "VALUES (?,?,?,?,?,'',?,?,'pending',?)",
        (
            candidate_id,
            activity_date,
            provider,
            title,
            hours_guess,
            source,
            int(bool(flagged)),
            breakdown,
        ),
    )
    if cur.rowcount == 0:
        return {"staged": False, "id": candidate_id, "reason": "already_exists"}

    candidate = {
        "id": candidate_id,
        "date": activity_date,
        "provider": provider,
        "title": title,
        "hours_guess": hours_guess,
    }
    dup = calendar_ingest._find_duplicate(conn, candidate)
    dup_ref = None
    dup_score = None
    if dup:
        dup_ref, raw_score = dup
        dup_score = round(raw_score, 2)
        conn.execute(
            "UPDATE pending_activities SET duplicate_of = ?, duplicate_confidence = ? WHERE id = ?",
            (dup_ref, dup_score, candidate_id),
        )
    conn.commit()
    return {
        "staged": True,
        "id": candidate_id,
        "duplicate_of": dup_ref,
        "duplicate_confidence": dup_score,
    }


def approve_single_pending(
    conn,
    *,
    pending_id: str,
    applies: list[str],
    hours: float,
    category: str | None = None,
    activity_date: str | None = None,
    provider: str | None = None,
    title: str | None = None,
    status: str = "logged",
) -> dict[str, Any]:
    """Approve ONE human-reviewed pending item into `activities`."""
    row = conn.execute(
        "SELECT * FROM pending_activities WHERE id = ? AND status = 'pending'",
        (pending_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"No pending item found with id={pending_id!r}.")
    if hours <= 0:
        raise ValueError("hours must be greater than 0.")
    if status not in ("logged", "submitted"):
        raise ValueError("status must be 'logged' or 'submitted'.")

    valid_ids = {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM credentials WHERE archived = 0 AND renewal_type = 'cpe_hours'"
        ).fetchall()
    }
    clean_applies = [cid.strip() for cid in applies if cid.strip()]
    invalid = [cid for cid in clean_applies if cid not in valid_ids]
    if not clean_applies or invalid:
        raise ValueError(
            f"Invalid applies credential ids: {invalid or '(empty)'}. "
            f"Valid cpe_hours credentials: {sorted(valid_ids)}"
        )

    final_date = (activity_date or row["date"] or "").strip()
    final_title = (title or row["title"] or "").strip()
    final_provider = (provider if provider is not None else row["provider"]) or None
    final_category = (category or "").strip() or None
    if not final_date or not final_title:
        raise ValueError("date and title are required to approve a pending activity.")

    cur = conn.execute(
        "INSERT INTO activities (date, provider, title, hours, category, applies, status) "
        "VALUES (?,?,?,?,?,?,?)",
        (final_date, final_provider, final_title, hours, final_category, ",".join(clean_applies), status),
    )
    conn.execute(
        "UPDATE pending_activities SET status = 'approved' WHERE id = ?",
        (pending_id,),
    )
    conn.commit()
    return {
        "approved": True,
        "pending_id": pending_id,
        "activity_id": cur.lastrowid,
        "applies": clean_applies,
        "hours": hours,
    }


def dismiss_single_pending(conn, pending_id: str) -> dict[str, Any]:
    cur = conn.execute(
        "UPDATE pending_activities SET status = 'dismissed' WHERE id = ? AND status = 'pending'",
        (pending_id,),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise ValueError(f"No pending item found with id={pending_id!r}.")
    return {"dismissed": True, "pending_id": pending_id}


def export_credential_report(
    backend: StorageBackend,
    *,
    credential_id: str,
    fmt: str = "pdf",
    today: date | None = None,
) -> dict[str, Any]:
    """Generate an itemized audit PDF or CSV for one credential and persist via backend."""
    today = today or date.today()
    fmt = fmt.lower()
    if fmt not in ("pdf", "csv"):
        raise ValueError("format must be 'pdf' or 'csv'.")

    with backend.connect(readonly=True) as conn:
        row = conn.execute("SELECT * FROM credentials WHERE id = ?", (credential_id,)).fetchone()
        if not row:
            raise ValueError(f"Credential not found: {credential_id!r}.")
        categories = views._fetch_categories(conn, credential_id)
        activities = views._fetch_applicable_activities(conn, credential_id)
        start, end = row["cycle_start_date"], row["cycle_end_date"]
        in_cycle = [
            a for a in activities
            if (not start or a["date"] >= start) and (not end or a["date"] <= end)
        ]
        prog = progress.compute_progress(row, activities, categories, today=today)

    if fmt == "pdf":
        # IdentityStore is intentionally read ONLY for audit PDFs.
        identity = backend.identity_store().get(credential_id, fallback_row=row)
        data = reports.build_activity_report_pdf(
            row, in_cycle, prog["category_results"], prog["earned"] or 0, identity=identity
        )
        filename = f"{credential_id}-report-{today.isoformat()}.pdf"
    else:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Date", "Provider", "Title", "Hours", "Category", "Applies To", "Status"])
        for a in in_cycle:
            writer.writerow([
                a["date"],
                _csv_safe(a["provider"] or ""),
                _csv_safe(a["title"]),
                a["hours"],
                _csv_safe(a["category"] or ""),
                a["applies"],
                a["status"],
            ])
        data = buf.getvalue().encode("utf-8")
        filename = f"{credential_id}-activities-{today.isoformat()}.csv"

    location = backend.save_report(filename, data)
    return {
        "credential_id": credential_id,
        "format": fmt,
        "filename": filename,
        "bytes": len(data),
        "in_cycle_count": len(in_cycle),
        "location": location,
    }


def _backfill_demo_dates(conn) -> None:
    """Populate cycle_start_date/cycle_end_date/renewal_type on freshly seeded demo rows
    (db.seed_db inserts legacy display columns without dates because init_db already added
    the computed-progress columns on an empty database)."""
    from datetime import timedelta

    today = date.today()

    def years_from(iso_date: str, years: int) -> str:
        d = date.fromisoformat(iso_date)
        try:
            return d.replace(year=d.year + years).isoformat()
        except ValueError:
            return d.replace(year=d.year + years, day=28).isoformat()

    cissp_end = (today + timedelta(days=349)).isoformat()
    cisa_end = (today + timedelta(days=605)).isoformat()
    pmp_end = (today + timedelta(days=74)).isoformat()
    aigp_end = (today + timedelta(days=265)).isoformat()
    gcp_end = (today + timedelta(days=855)).isoformat()

    demo_rules = {
        "cissp": dict(
            renewal_type="cpe_hours", cycle_start_date=years_from(cissp_end, -3),
            cycle_end_date=cissp_end, reporting_calendar="cycle_anniversary",
            annual_minimum=40, annual_minimum_type="suggested", grace_period_days=90,
        ),
        "cisa": dict(
            renewal_type="cpe_hours", cycle_start_date=years_from(cisa_end, -3),
            cycle_end_date=cisa_end, reporting_calendar="calendar_year",
            annual_minimum=20, annual_minimum_type="mandatory", grace_period_days=None,
        ),
        "crisc": dict(
            renewal_type="cpe_hours", cycle_start_date=years_from(cisa_end, -3),
            cycle_end_date=cisa_end, reporting_calendar="calendar_year",
            annual_minimum=20, annual_minimum_type="mandatory", grace_period_days=None,
        ),
        "pmp": dict(
            renewal_type="cpe_hours", cycle_start_date=years_from(pmp_end, -3),
            cycle_end_date=pmp_end, reporting_calendar="cycle_anniversary",
            annual_minimum=None, annual_minimum_type=None, grace_period_days=None,
        ),
        "aigp": dict(
            renewal_type="cpe_hours", cycle_start_date=years_from(aigp_end, -2),
            cycle_end_date=aigp_end, reporting_calendar="cycle_anniversary",
            annual_minimum=None, annual_minimum_type=None, grace_period_days=None,
        ),
        "gcp": dict(
            renewal_type="exam", cycle_start_date=None, cycle_end_date=gcp_end,
            reporting_calendar=None, annual_minimum=None, annual_minimum_type=None,
            grace_period_days=None,
        ),
    }
    for cred_id, values in demo_rules.items():
        conn.execute(
            "UPDATE credentials SET renewal_type=:renewal_type, cycle_start_date=:cycle_start_date, "
            "cycle_end_date=:cycle_end_date, reporting_calendar=:reporting_calendar, "
            "annual_minimum=:annual_minimum, annual_minimum_type=:annual_minimum_type, "
            "grace_period_days=:grace_period_days "
            "WHERE id=:id AND cycle_end_date IS NULL",
            {**values, "id": cred_id},
        )
    conn.execute(
        "UPDATE credentials SET carryover_max_hours = 20, carryover_window_days = 365 "
        "WHERE id = 'pmp' AND carryover_max_hours IS NULL"
    )
    conn.commit()


def _seed_if_empty(backend: StorageBackend) -> bool:
    """Seed fictional demo data into an empty backend (refuses to touch populated DBs)."""
    with backend.connect() as conn:
        existing = conn.execute("SELECT COUNT(*) FROM credentials").fetchone()[0]
        if existing:
            return False

    if backend.name == "local":
        old_path = db.DB_PATH
        try:
            db.DB_PATH = backend.db_path  # type: ignore[attr-defined]
            db.seed_db()
        finally:
            db.DB_PATH = old_path
        with backend.connect() as conn:
            _backfill_demo_dates(conn)
        return True

    # For DriveSQLiteBackend, seed inside a checked write session so optimistic locking applies.
    with backend.connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM credentials").fetchone()[0]:
            return False
        local_path = backend.local_db_path  # type: ignore[attr-defined]
        old_path = db.DB_PATH
        try:
            db.DB_PATH = local_path
            db.seed_db()
        finally:
            db.DB_PATH = old_path
        _backfill_demo_dates(conn)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic JSON CLI for Cyclyst Antigravity skills."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init-store", help="Initialize the active storage backend (local or gdrive).")
    init_p.add_argument(
        "--demo",
        action="store_true",
        help="Seed fictional demo credentials if the database is empty (also honors CE_TRACKER_DEMO=1).",
    )

    sub.add_parser("dashboard-json", help="Print live computed progress & queues as PII-stripped JSON.")
    sub.add_parser("list-pending", help="Print pending review queue as JSON.")

    stage_p = sub.add_parser("stage-candidate", help="Stage one candidate activity into pending_activities.")
    stage_p.add_argument("--id", required=True, help="Sticky id (e.g. gmail:<msg_id>, inbox:<file_id>).")
    stage_p.add_argument("--date", required=True, help="Activity date (ISO YYYY-MM-DD).")
    stage_p.add_argument("--title", required=True, help="Activity title.")
    stage_p.add_argument("--source", required=True, help="Source label (e.g. gmail, inbox-pdf, transcript).")
    stage_p.add_argument("--provider", help="Provider / organizer name, if known.")
    stage_p.add_argument("--hours", type=float, help="Suggested hours (omit if uncertain).")
    stage_p.add_argument("--unflagged", action="store_true", help="Mark candidate unflagged (default: flagged).")
    stage_p.add_argument("--breakdown", help="Optional itemized session breakdown text.")

    approve_p = sub.add_parser(
        "approve-pending",
        help="Approve ONE human-confirmed pending item into activities (never batched).",
    )
    approve_p.add_argument("--id", required=True, help="pending_activities.id to approve.")
    approve_p.add_argument(
        "--applies",
        required=True,
        help="Comma-separated cpe_hours credential ids this activity applies to (e.g. cissp,aigp).",
    )
    approve_p.add_argument("--hours", type=float, required=True, help="Confirmed hours earned.")
    approve_p.add_argument("--category", help="Confirmed CE category.")
    approve_p.add_argument("--date", help="Override activity date (ISO YYYY-MM-DD).")
    approve_p.add_argument("--provider", help="Override provider name.")
    approve_p.add_argument("--title", help="Override activity title.")
    approve_p.add_argument("--status", default="logged", choices=["logged", "submitted"])

    dismiss_p = sub.add_parser("dismiss-pending", help="Permanently dismiss one pending item (sticky).")
    dismiss_p.add_argument("--id", required=True, help="pending_activities.id to dismiss.")

    export_p = sub.add_parser("export-report", help="Generate and save an audit PDF or CSV report.")
    export_p.add_argument("--credential", required=True, help="Credential id (e.g. cissp, pmp).")
    export_p.add_argument("--format", default="pdf", choices=["pdf", "csv"], help="Export format.")

    extract_p = sub.add_parser(
        "extract-identities",
        help="Migrate member_id/cert_number from SQLite credentials into isolated IdentityStore.",
    )
    extract_p.add_argument(
        "--scrub-db",
        action="store_true",
        help="NULL out member_id/cert_number in tracker.db after copying to IdentityStore.",
    )

    args = parser.parse_args(argv)
    backend = get_backend()

    if args.command == "init-store":
        backend.init()
        seeded = False
        if args.demo or os.environ.get("CE_TRACKER_DEMO") == "1":
            seeded = _seed_if_empty(backend)
        print(json.dumps({"backend": backend.name, "initialized": True, "demo_seeded": seeded}, indent=2))
        return 0

    if args.command == "dashboard-json":
        with backend.connect(readonly=True) as conn:
            payload = build_dashboard_payload(conn)
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "list-pending":
        with backend.connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT id, date, provider, title, hours_guess, applies, source, flagged, "
                "category, duplicate_of, duplicate_confidence, breakdown "
                "FROM pending_activities WHERE status = 'pending' ORDER BY date DESC, id"
            ).fetchall()
        print(json.dumps([dict(r) for r in rows], indent=2))
        return 0

    if args.command == "stage-candidate":
        with backend.connect() as conn:
            res = stage_single_candidate(
                conn,
                candidate_id=args.id,
                activity_date=args.date,
                title=args.title,
                source=args.source,
                provider=args.provider,
                hours_guess=args.hours,
                flagged=not args.unflagged,
                breakdown=args.breakdown,
            )
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "approve-pending":
        with backend.connect() as conn:
            res = approve_single_pending(
                conn,
                pending_id=args.id,
                applies=args.applies.split(","),
                hours=args.hours,
                category=args.category,
                activity_date=args.date,
                provider=args.provider,
                title=args.title,
                status=args.status,
            )
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "dismiss-pending":
        with backend.connect() as conn:
            res = dismiss_single_pending(conn, args.id)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "export-report":
        res = export_credential_report(backend, credential_id=args.credential, fmt=args.format)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "extract-identities":
        with backend.connect(readonly=not args.scrub_db) as conn:
            migrated = backend.identity_store().extract_from_db(conn, scrub_db=args.scrub_db)
        print(json.dumps({"migrated": migrated, "scrubbed_db": bool(args.scrub_db)}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
