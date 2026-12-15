"""Tests for ce_tracker.agent_cli (deterministic JSON dashboard, staging, single-record
approval/dismissal, and isolated-identity PDF/CSV report export). Run with:
    python -m unittest discover -s tests
"""

import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from pypdf import PdfReader

from ce_tracker import agent_cli, db
from ce_tracker.drive_storage import DriveSQLiteBackend, GDriveClient
from ce_tracker.storage import LocalSQLiteBackend
from tests.test_drive_storage import FakeGDrive


class AgentCliLocalTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "tracker.db"
        self.identities_path = Path(self.tmpdir.name) / "identities.json"
        self.backend = LocalSQLiteBackend(
            db_path=self.db_path, identities_path=self.identities_path
        )
        self.backend.init()
        agent_cli._seed_if_empty(self.backend)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_dashboard_json_strips_sensitive_ids_and_computes_progress(self):
        with self.backend.connect() as conn:
            conn.execute(
                "UPDATE credentials SET member_id='SECRET-MEM-99', cert_number='SECRET-CERT-88' "
                "WHERE id='cissp'"
            )

        with self.backend.connect(readonly=True) as conn:
            payload = agent_cli.build_dashboard_payload(conn, today=date(2026, 7, 1))

        dumped = json.dumps(payload)
        self.assertNotIn("SECRET-MEM-99", dumped)
        self.assertNotIn("SECRET-CERT-88", dumped)
        self.assertEqual(payload["summary"]["active_count"], 6)
        self.assertEqual(payload["summary"]["pending_review_count"], 3)
        cissp = next(c for c in payload["credentials"] if c["id"] == "cissp")
        self.assertNotIn("member_id", cissp)
        self.assertNotIn("cert_number", cissp)
        self.assertGreater(cissp["ready_to_submit_count"], 0)

    def test_stage_approve_and_dismiss_pending_workflow(self):
        with self.backend.connect() as conn:
            staged = agent_cli.stage_single_candidate(
                conn,
                candidate_id="gmail:msg-001",
                activity_date="2026-07-10",
                title="AI Risk Architecture Workshop",
                source="gmail",
                provider="Northbridge",
                hours_guess=2.0,
            )
            self.assertTrue(staged["staged"])

            # Sticky dedup: re-staging same id is ignored.
            again = agent_cli.stage_single_candidate(
                conn,
                candidate_id="gmail:msg-001",
                activity_date="2026-07-10",
                title="AI Risk Architecture Workshop",
                source="gmail",
            )
            self.assertFalse(again["staged"])

            # Exam-only credential ('gcp') must be rejected as an applies target.
            with self.assertRaises(ValueError):
                agent_cli.approve_single_pending(
                    conn, pending_id="gmail:msg-001", applies=["gcp"], hours=2.0
                )

            approved = agent_cli.approve_single_pending(
                conn,
                pending_id="gmail:msg-001",
                applies=["cissp", "aigp"],
                hours=2.0,
                category="Group A",
            )
            self.assertTrue(approved["approved"])
            self.assertIsNotNone(approved["activity_id"])

            # Dismiss one of the seeded pending items.
            dismissed = agent_cli.dismiss_single_pending(conn, "p3")
            self.assertTrue(dismissed["dismissed"])

            # Re-staging dismissed id stays sticky.
            resurfaced = agent_cli.stage_single_candidate(
                conn,
                candidate_id="p3",
                activity_date="2026-06-29",
                title="Book Club",
                source="calendar",
            )
            self.assertFalse(resurfaced["staged"])

    def test_export_report_pdf_uses_isolated_identity_and_csv_escapes_formulas(self):
        self.backend.identity_store().set("cissp", member_id="ISO-MEM-42", cert_number="ISO-CERT-7")
        with self.backend.connect() as conn:
            conn.execute(
                "INSERT INTO activities (date, provider, title, hours, category, applies, status) "
                "VALUES ('2026-06-01', '=CMD|evil', '+Formula Title', 1.5, 'Group A', 'cissp', 'logged')"
            )

        pdf_res = agent_cli.export_credential_report(
            self.backend, credential_id="cissp", fmt="pdf", today=date(2026, 7, 1)
        )
        pdf_bytes = Path(pdf_res["location"]).read_bytes()
        text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
        self.assertIn("ISO-MEM-42", text)
        self.assertIn("ISO-CERT-7", text)

        csv_res = agent_cli.export_credential_report(
            self.backend, credential_id="cissp", fmt="csv", today=date(2026, 7, 1)
        )
        csv_text = Path(csv_res["location"]).read_text(encoding="utf-8")
        self.assertIn("'=CMD|evil", csv_text)
        self.assertIn("'+Formula Title", csv_text)
        self.assertNotIn("ISO-MEM-42", csv_text)

    def test_init_store_demo_end_to_end_with_fake_drive_backend(self):
        fake_drive = FakeGDrive()
        drive_backend = DriveSQLiteBackend(
            folder_name="Cyclyst-Test",
            cache_dir=Path(self.tmpdir.name) / "drive_cache",
            client=GDriveClient(runner=fake_drive),
        )
        with mock.patch.object(agent_cli, "get_backend", return_value=drive_backend):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = agent_cli.main(["init-store", "--demo"])
            self.assertEqual(rc, 0)
            init_out = json.loads(buf.getvalue())
            self.assertTrue(init_out["initialized"])
            self.assertTrue(init_out["demo_seeded"])

            # Verify dashboard-json reads back seeded credentials from FakeGDrive.
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                rc2 = agent_cli.main(["dashboard-json"])
            self.assertEqual(rc2, 0)
            dash = json.loads(buf2.getvalue())
            self.assertEqual(dash["summary"]["active_count"], 6)


if __name__ == "__main__":
    unittest.main()
