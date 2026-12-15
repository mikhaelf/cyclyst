"""Contract tests for ce_tracker.drive_storage (DriveSQLiteBackend & DriveIdentityStore).

Uses an in-memory FakeGDrive CLI runner so every Drive sync, optimistic conflict check,
rollback, lazy identity fetch, report upload, and Inbox->Evidence move is verified
deterministically with zero network traffic. Run with:
    python -m unittest discover -s tests
"""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ce_tracker.drive_storage import (
    DriveConflictError,
    DriveSQLiteBackend,
    GDriveClient,
)


class FakeGDrive:
    """In-memory simulation of Antigravity's `gdrive` CLI (`readonly` / `mutate`)."""

    def __init__(self):
        self._next_id = 1
        self.files: dict[str, dict] = {}
        self.calls: list[list[str]] = []

    def _alloc_id(self, prefix="f") -> str:
        fid = f"{prefix}{self._next_id}"
        self._next_id += 1
        return fid

    def _md5(self, data: bytes) -> str:
        return hashlib.md5(data).hexdigest()

    def _meta(self, entry: dict) -> dict:
        out = {
            "id": entry["id"],
            "name": entry["name"],
            "mimeType": entry["mimeType"],
            "modifiedTime": f"2026-12-14T00:00:{entry['version']:02d}Z",
            "version": str(entry["version"]),
            "parents": [entry["parent"]] if entry["parent"] else [],
        }
        if entry["content"] is not None:
            out["md5Checksum"] = self._md5(entry["content"])
            out["size"] = str(len(entry["content"]))
        return out

    def mutate_remotely(self, file_id: str, new_bytes: bytes) -> None:
        """Simulate another session editing a file directly on Google Drive."""
        entry = self.files[file_id]
        entry["content"] = new_bytes
        entry["version"] += 1

    def __call__(self, args) -> str:
        argv = list(args)
        self.calls.append(argv)
        ns, cmd = argv[0], argv[1]
        rest = [a for a in argv[2:] if a != "--json"]

        if ns == "readonly" and cmd == "search":
            name_exact = None
            parent_id = None
            file_type = None
            i = 0
            while i < len(rest):
                if rest[i] == "--name-exact":
                    name_exact = rest[i + 1]
                    i += 2
                elif rest[i] == "--parent-id":
                    parent_id = rest[i + 1]
                    i += 2
                elif rest[i] == "--type":
                    file_type = rest[i + 1]
                    i += 2
                elif rest[i] == "--max":
                    i += 2
                else:
                    i += 1
            matches = []
            for entry in self.files.values():
                if name_exact is not None and entry["name"] != name_exact:
                    continue
                if parent_id is not None and entry["parent"] != parent_id:
                    continue
                if file_type == "folder" and entry["mimeType"] != "application/vnd.google-apps.folder":
                    continue
                matches.append(self._meta(entry))
            return json.dumps(matches)

        if ns == "readonly" and cmd == "ls":
            folder_id = rest[0]
            matches = [self._meta(e) for e in self.files.values() if e["parent"] == folder_id]
            return json.dumps(matches)

        if ns == "readonly" and cmd == "info":
            return json.dumps(self._meta(self.files[rest[0]]))

        if ns == "readonly" and cmd == "download":
            file_id = rest[0]
            out_idx = rest.index("--out") + 1
            Path(rest[out_idx]).write_bytes(self.files[file_id]["content"])
            return ""

        if ns == "mutate" and cmd == "mkdir":
            name = rest[0]
            parent = rest[rest.index("--parent") + 1] if "--parent" in rest else None
            fid = self._alloc_id("dir")
            self.files[fid] = {
                "id": fid,
                "name": name,
                "parent": parent,
                "mimeType": "application/vnd.google-apps.folder",
                "content": None,
                "version": 1,
            }
            return f"Created folder: {name} (ID: {fid})\n"

        if ns == "mutate" and cmd == "upload":
            local_path = Path(rest[0])
            parent = rest[rest.index("--parent") + 1]
            mime = rest[rest.index("--mime-type") + 1] if "--mime-type" in rest else "application/octet-stream"
            fid = self._alloc_id("file")
            self.files[fid] = {
                "id": fid,
                "name": local_path.name,
                "parent": parent,
                "mimeType": mime,
                "content": local_path.read_bytes(),
                "version": 1,
            }
            return f"Uploaded: {local_path.name} (ID: {fid})\n"

        if ns == "mutate" and cmd == "update":
            file_id = rest[0]
            local_path = Path(rest[1])
            entry = self.files[file_id]
            entry["content"] = local_path.read_bytes()
            entry["version"] += 1
            return f"Updated: {entry['name']} (ID: {file_id})\n"

        if ns == "mutate" and cmd == "mv":
            file_id, new_parent = rest[0], rest[1]
            self.files[file_id]["parent"] = new_parent
            return ""

        raise AssertionError(f"Unhandled FakeGDrive command: {argv}")


class DriveSQLiteBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.fake_drive = FakeGDrive()
        self.backend = DriveSQLiteBackend(
            folder_name="Cyclyst-Test",
            cache_dir=Path(self.tmpdir.name) / "cache",
            client=GDriveClient(runner=self.fake_drive),
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_init_provisions_folder_tree_and_db_idempotently(self):
        self.backend.init()
        names = {e["name"] for e in self.fake_drive.files.values()}
        self.assertEqual(names, {"Cyclyst-Test", "Inbox", "Evidence", "Reports", "Archives", "tracker.db"})

        # Second init should perform zero mutate calls.
        self.fake_drive.calls.clear()
        self.backend.init()
        mutate_calls = [c for c in self.fake_drive.calls if c[0] == "mutate"]
        self.assertEqual(mutate_calls, [])

    def test_readonly_session_blocks_writes_and_never_mutates_drive(self):
        self.backend.init()
        self.fake_drive.calls.clear()

        with self.backend.connect(readonly=True) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO credentials (id, name, issuer, status) "
                    "VALUES ('cissp', 'CISSP', 'ISC2', 'on-track')"
                )

        self.assertEqual([c for c in self.fake_drive.calls if c[0] == "mutate"], [])

    def test_write_session_uploads_on_change_and_skips_when_unchanged(self):
        self.backend.init()
        self.fake_drive.calls.clear()

        # No-op write session -> no upload.
        with self.backend.connect() as conn:
            conn.execute("SELECT COUNT(*) FROM credentials").fetchone()
        self.assertEqual([c for c in self.fake_drive.calls if c[0] == "mutate"], [])

        # Real write -> uploads once via mutate update.
        with self.backend.connect() as conn:
            conn.execute(
                "INSERT INTO credentials (id, name, issuer, status) "
                "VALUES ('cissp', 'CISSP', 'ISC2', 'on-track')"
            )
        update_calls = [c for c in self.fake_drive.calls if c[:2] == ["mutate", "update"]]
        self.assertEqual(len(update_calls), 1)

        # Fresh backend reading the same FakeGDrive sees the persisted row.
        other = DriveSQLiteBackend(
            folder_name="Cyclyst-Test",
            cache_dir=Path(self.tmpdir.name) / "cache2",
            client=GDriveClient(runner=self.fake_drive),
        )
        with other.connect(readonly=True) as conn:
            rows = [r["id"] for r in conn.execute("SELECT id FROM credentials").fetchall()]
        self.assertEqual(rows, ["cissp"])

    def test_optimistic_lock_raises_conflict_instead_of_clobbering_drive(self):
        self.backend.init()
        db_file_id = next(fid for fid, e in self.fake_drive.files.items() if e["name"] == "tracker.db")
        sentinel_bytes = b"concurrently-modified-remote-db"

        with self.assertRaises(DriveConflictError):
            with self.backend.connect() as conn:
                conn.execute(
                    "INSERT INTO credentials (id, name, issuer, status) "
                    "VALUES ('pmp', 'PMP', 'PMI', 'on-track')"
                )
                # Another session writes to Drive before this session commits/uploads.
                self.fake_drive.mutate_remotely(db_file_id, sentinel_bytes)

        # Remote Drive bytes remain untouched by the conflicting session.
        self.assertEqual(self.fake_drive.files[db_file_id]["content"], sentinel_bytes)

    def test_exception_inside_write_session_rolls_back_without_uploading(self):
        self.backend.init()
        self.fake_drive.calls.clear()

        with self.assertRaises(RuntimeError):
            with self.backend.connect() as conn:
                conn.execute(
                    "INSERT INTO credentials (id, name, issuer, status) "
                    "VALUES ('bad', 'Bad', 'Issuer', 'on-track')"
                )
                raise RuntimeError("abort")

        self.assertEqual([c for c in self.fake_drive.calls if c[0] == "mutate"], [])

    def test_identity_store_is_lazy_and_detects_conflicts(self):
        self.backend.init()
        # Routine init + connect must NEVER touch identities.json on Drive.
        with self.backend.connect(readonly=True) as conn:
            conn.execute("SELECT 1").fetchone()
        self.assertNotIn("identities.json", {e["name"] for e in self.fake_drive.files.values()})

        store = self.backend.identity_store()
        store.set("cissp", member_id="MEM-100200", cert_number="CERT-300400")
        self.assertEqual(
            store.get("cissp"),
            {"member_id": "MEM-100200", "cert_number": "CERT-300400"},
        )

        # Simulate concurrent remote modification to identities.json.
        id_file_id = next(fid for fid, e in self.fake_drive.files.items() if e["name"] == "identities.json")
        store2 = self.backend.identity_store()
        store2.load_all()
        self.fake_drive.mutate_remotely(id_file_id, b'{"cissp":{"member_id":"OTHER","cert_number":null}}')
        with self.assertRaises(DriveConflictError):
            store2._write_all({"cissp": {"member_id": "STALE", "cert_number": None}})

    def test_reports_archives_and_inbox_to_evidence_flow(self):
        self.backend.init()
        report_url = self.backend.save_report("cissp-report-2026-12-14.pdf", b"%PDF-1.4")
        self.assertTrue(report_url.startswith("https://drive.google.com/file/d/"))

        csv_path = self.backend.archive_dir() / "activities-archived-20261214.csv"
        csv_path.write_text("id,date,title\n1,2020-01-01,Old\n", encoding="utf-8")
        archive_url = self.backend.save_archive(csv_path)
        self.assertTrue(archive_url.startswith("https://drive.google.com/file/d/"))

        inbox_id = self.backend.ensure_subfolder("Inbox")
        sample_pdf = Path(self.tmpdir.name) / "cert.pdf"
        sample_pdf.write_bytes(b"%PDF-sample")
        uploaded = self.backend.client.upload(sample_pdf, parent_id=inbox_id, mime_type="application/pdf")

        inbox_items = self.backend.list_inbox()
        self.assertEqual([i["name"] for i in inbox_items], ["cert.pdf"])

        dl = self.backend.download_inbox_file(uploaded["id"], "cert.pdf")
        self.assertEqual(dl.read_bytes(), b"%PDF-sample")

        self.backend.move_to_evidence(uploaded["id"])
        self.assertEqual(self.backend.list_inbox(), [])
        evidence_id = self.backend.ensure_subfolder("Evidence")
        self.assertEqual(self.fake_drive.files[uploaded["id"]]["parent"], evidence_id)


if __name__ == "__main__":
    unittest.main()
