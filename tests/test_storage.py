"""Tests for ce_tracker.storage (StorageBackend, LocalSQLiteBackend, IdentityStore)
and isolated-identity PDF export compatibility. Run with:
    python -m unittest discover -s tests
"""

import io
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pypdf import PdfReader

from ce_tracker import reports
from ce_tracker.storage import (
    IdentityStore,
    LocalSQLiteBackend,
    get_backend,
    strip_identity_fields,
)


class IdentityStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store_path = Path(self.tmpdir.name) / "identities.json"
        self.store = IdentityStore(self.store_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_empty_store_returns_nones_and_falls_back_to_row(self):
        self.assertEqual(self.store.get("cissp"), {"member_id": None, "cert_number": None})
        fallback = {"member_id": "M-12345", "cert_number": "C-999"}
        self.assertEqual(
            self.store.get("cissp", fallback_row=fallback),
            {"member_id": "M-12345", "cert_number": "C-999"},
        )

    def test_set_get_delete_and_file_permissions(self):
        self.store.set("pmp", member_id="900123", cert_number="PMP-456")
        self.assertEqual(
            self.store.get("pmp"),
            {"member_id": "900123", "cert_number": "PMP-456"},
        )
        # Isolated store takes precedence over any legacy DB fallback.
        self.assertEqual(
            self.store.get("pmp", fallback_row={"member_id": "OLD", "cert_number": "OLD"}),
            {"member_id": "900123", "cert_number": "PMP-456"},
        )
        mode = stat.S_IMODE(self.store_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        self.store.delete("pmp")
        self.assertEqual(self.store.get("pmp"), {"member_id": None, "cert_number": None})

    def test_set_blank_values_removes_entry(self):
        self.store.set("cissp", member_id="12345")
        self.store.set("cissp", member_id="  ", cert_number="")
        self.assertEqual(self.store.load_all(), {})

    def test_strip_identity_fields_omits_sensitive_ids(self):
        row = {"id": "cissp", "name": "CISSP", "member_id": "123456", "cert_number": "CERT-9"}
        stripped = strip_identity_fields(row)
        self.assertEqual(stripped, {"id": "cissp", "name": "CISSP"})
        self.assertNotIn("member_id", stripped)
        self.assertNotIn("cert_number", stripped)

    def test_extract_from_db_and_scrub_preserves_pdf_identity_output(self):
        db_path = Path(self.tmpdir.name) / "tracker.db"
        backend = LocalSQLiteBackend(db_path=db_path, identities_path=self.store_path)
        backend.init()

        with backend.connect() as conn:
            conn.execute(
                "INSERT INTO credentials (id, name, issuer, status, renewal_type, "
                "cycle_start_date, cycle_end_date, total, unit, member_id, cert_number) "
                "VALUES ('cissp', 'CISSP', 'ISC2', 'on-track', 'cpe_hours', "
                "'2024-01-01', '2026-12-31', 120, 'hrs', 'MEM-777888', 'CERT-444555')"
            )

        with backend.connect() as conn:
            migrated = backend.identity_store().extract_from_db(conn, scrub_db=True)
            self.assertEqual(migrated, 1)

        with backend.connect(readonly=True) as conn:
            row = conn.execute("SELECT * FROM credentials WHERE id = 'cissp'").fetchone()
            self.assertIsNone(row["member_id"])
            self.assertIsNone(row["cert_number"])

            identity = backend.identity_store().get("cissp", fallback_row=row)
            self.assertEqual(identity, {"member_id": "MEM-777888", "cert_number": "CERT-444555"})

            # Audit PDF still renders Member ID and Cert# from isolated IdentityStore.
            pdf_bytes = reports.build_activity_report_pdf(row, [], [], 0, identity=identity)
            text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
            self.assertIn("MEM-777888", text)
            self.assertIn("CERT-444555", text)

            # And a stripped credential dict with no identity renders cleanly without KeyError.
            pdf_stripped = reports.build_activity_report_pdf(strip_identity_fields(row), [], [], 0)
            stripped_text = "\n".join(
                p.extract_text() or "" for p in PdfReader(io.BytesIO(pdf_stripped)).pages
            )
            self.assertIn("CISSP", stripped_text)
            self.assertNotIn("MEM-777888", stripped_text)


class LocalSQLiteBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "tracker.db"
        self.backend = LocalSQLiteBackend(db_path=self.db_path)
        self.backend.init()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_readonly_session_blocks_writes(self):
        with self.backend.connect(readonly=True) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO credentials (id, name, issuer, status) "
                    "VALUES ('test', 'Test', 'Issuer', 'on-track')"
                )

    def test_write_session_commits_on_exit_and_rolls_back_on_error(self):
        with self.backend.connect() as conn:
            conn.execute(
                "INSERT INTO credentials (id, name, issuer, status) "
                "VALUES ('aigp', 'AIGP', 'IAPP', 'on-track')"
            )

        with self.assertRaises(RuntimeError):
            with self.backend.connect() as conn:
                conn.execute(
                    "INSERT INTO credentials (id, name, issuer, status) "
                    "VALUES ('bad', 'Bad', 'Issuer', 'on-track')"
                )
                raise RuntimeError("boom")

        with self.backend.connect(readonly=True) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM credentials").fetchall()]
            self.assertEqual(ids, ["aigp"])

    def test_save_report_writes_file_inside_reports_dir(self):
        out = Path(self.backend.save_report("nested/dir/cissp-report.pdf", b"%PDF-1.4"))
        self.assertTrue(out.exists())
        self.assertEqual(out.name, "cissp-report.pdf")
        self.assertEqual(out.parent, self.db_path.parent / "reports")
        self.assertEqual(out.read_bytes(), b"%PDF-1.4")

    def test_get_backend_selection(self):
        from ce_tracker.drive_storage import DriveSQLiteBackend

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CE_TRACKER_STORAGE", None)
            self.assertIsInstance(get_backend(), LocalSQLiteBackend)
        with mock.patch.dict(os.environ, {"CE_TRACKER_DRIVE_FOLDER": "Cyclyst-Test"}, clear=False):
            drive_backend = get_backend("gdrive")
            self.assertIsInstance(drive_backend, DriveSQLiteBackend)
            self.assertEqual(drive_backend.folder_name, "Cyclyst-Test")
        with self.assertRaises(ValueError):
            get_backend("s3")


if __name__ == "__main__":
    unittest.main()
