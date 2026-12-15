"""Google Drive-backed SQLite StorageBackend (`CE_TRACKER_STORAGE=gdrive`).

Syncs `tracker.db` and isolated `identities.json` inside a dedicated Google Drive folder
(default: `Cyclyst`, overridable via `CE_TRACKER_DRIVE_FOLDER`, e.g. `Cyclyst-Test` for
sandbox testing) using Antigravity's pre-authenticated `gdrive` CLI.

Safety & concurrency invariants:
- Read-only sessions (`connect(readonly=True)`) never invoke `gdrive mutate` and enforce
  SQLite `PRAGMA query_only = ON`.
- Write sessions check remote `md5Checksum` / `modifiedTime` / `version` before uploading
  (`gdrive mutate update`) and raise `DriveConflictError` instead of silently clobbering
  concurrent edits.
- Unchanged write sessions (identical SHA-256 before/after) skip uploading completely.
- Failed write sessions roll back SQLite and never upload to Drive.
- `DriveIdentityStore` is lazy: `identities.json` is never downloaded during routine
  `init()` or `connect()` turns—only when an audit PDF or explicit identity call requests it.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from . import db
from .storage import IdentityStore, StorageBackend

DEFAULT_DRIVE_FOLDER = "Cyclyst"
DB_FILENAME = "tracker.db"
IDENTITIES_FILENAME = "identities.json"
SUBFOLDERS = ("Inbox", "Evidence", "Reports", "Archives")


class DriveStorageError(RuntimeError):
    """Raised when a `gdrive` CLI command fails or returns malformed output."""


class DriveConflictError(DriveStorageError):
    """Raised when the remote Drive file changed between download and upload."""


import re


_MUTATE_ID_RE = re.compile(r"\(ID:\s*([^)\s]+)\)")


@dataclass(frozen=True)
class RemoteFingerprint:
    """Optimistic concurrency token derived from `gdrive readonly info --json`."""

    md5_checksum: str | None
    modified_time: str | None
    version: str | None
    size: str | None = None

    @classmethod
    def from_info(cls, info: dict[str, Any]) -> "RemoteFingerprint":
        return cls(
            md5_checksum=info.get("md5Checksum") or None,
            modified_time=info.get("modifiedTime") or None,
            version=str(info["version"]) if info.get("version") is not None else None,
            size=str(info["size"]) if info.get("size") is not None else None,
        )

    def matches(self, other: "RemoteFingerprint") -> bool:
        if self.md5_checksum and other.md5_checksum:
            if self.md5_checksum != other.md5_checksum:
                return False
        if self.version and other.version:
            if self.version != other.version:
                return False
        if self.modified_time and other.modified_time:
            if self.modified_time != other.modified_time:
                return False
        if self.size and other.size:
            if self.size != other.size:
                return False
        return True


def _default_gdrive_runner(args: Sequence[str]) -> str:
    """Execute the `gdrive` CLI and return stdout, raising DriveStorageError on failure."""
    proc = subprocess.run(
        ["gdrive", *args],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DriveStorageError(f"gdrive {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_mutate_result(raw: str, action: str) -> dict[str, Any]:
    """Parse `gdrive mutate mkdir/upload/update` output.

    The official `gdrive` CLI prints plain text such as
    `Created folder: Inbox (ID: 1abc...)` or `Uploaded: tracker.db (ID: 1abc...)`
    even when `--json` is passed. Supports both JSON (future-proof) and text format.
    """
    text = (raw or "").strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and data.get("id"):
                return data
        except json.JSONDecodeError:
            pass
    match = _MUTATE_ID_RE.search(text)
    if match:
        return {"id": match.group(1)}
    raise DriveStorageError(f"gdrive {action} did not return a file ID: {text!r}")


class GDriveClient:
    """Thin typed wrapper over the official `gdrive` CLI (injectable runner for tests)."""

    def __init__(self, runner: Callable[[Sequence[str]], str] | None = None):
        self._run = runner or _default_gdrive_runner

    def _run_json(self, args: Sequence[str]) -> Any:
        raw = self._run([*args, "--json"]).strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DriveStorageError(f"Invalid JSON from gdrive {' '.join(args)}: {exc}") from exc

    def find_exact(
        self,
        name: str,
        *,
        parent_id: str | None = None,
        file_type: str | None = None,
    ) -> dict[str, Any] | None:
        args = ["readonly", "search", "--name-exact", name, "--max", "10"]
        if parent_id:
            args.extend(["--parent-id", parent_id])
        if file_type:
            args.extend(["--type", file_type])
        items = self._run_json(args)
        if isinstance(items, dict):
            items = items.get("files", [])
        if not items:
            return None
        # Prefer exact name match (Drive search can return partial case variants).
        exact = [it for it in items if it.get("name") == name]
        return exact[0] if exact else items[0]

    def list_folder(self, folder_id: str, *, max_results: int = 100) -> list[dict[str, Any]]:
        items = self._run_json(["readonly", "ls", folder_id, "--max", str(max_results)])
        if isinstance(items, dict):
            return list(items.get("files", []))
        return list(items or [])

    def info(self, file_id: str) -> dict[str, Any]:
        data = self._run_json(["readonly", "info", file_id])
        if not isinstance(data, dict):
            raise DriveStorageError(f"Unexpected info response for {file_id}: {data!r}")
        return data

    def download(self, file_id: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._run(["readonly", "download", file_id, "--out", str(dest)])
        return dest

    def mkdir(self, name: str, *, parent_id: str | None = None) -> dict[str, Any]:
        args = ["mutate", "mkdir", name]
        if parent_id:
            args.extend(["--parent", parent_id])
        return _parse_mutate_result(self._run(args), f"mutate mkdir {name}")

    def ensure_folder(self, name: str, *, parent_id: str | None = None) -> str:
        existing = self.find_exact(name, parent_id=parent_id, file_type="folder")
        if existing and existing.get("id"):
            return str(existing["id"])
        created = self.mkdir(name, parent_id=parent_id)
        return str(created["id"])

    def upload(self, local_path: Path, *, parent_id: str, mime_type: str | None = None) -> dict[str, Any]:
        args = ["mutate", "upload", str(local_path), "--parent", parent_id]
        if mime_type:
            args.extend(["--mime-type", mime_type])
        return _parse_mutate_result(self._run(args), f"mutate upload {local_path.name}")

    def update(self, file_id: str, local_path: Path, *, mime_type: str | None = None) -> dict[str, Any]:
        args = ["mutate", "update", file_id, str(local_path)]
        if mime_type:
            args.extend(["--mime-type", mime_type])
        return _parse_mutate_result(self._run(args), f"mutate update {file_id}")

    def move(self, file_id: str, new_parent_id: str) -> None:
        self._run(["mutate", "mv", file_id, new_parent_id])


class DriveIdentityStore(IdentityStore):
    """Lazy Drive-backed isolated IdentityStore (`<root_folder>/identities.json`).

    Never touches Google Drive until a caller explicitly reads or updates issuer identities.
    Uses optimistic fingerprint checking before writing back to Drive.
    """

    def __init__(self, backend: "DriveSQLiteBackend", local_cache_path: Path):
        super().__init__(local_cache_path)
        self._backend = backend
        self._remote_file_id: str | None = None
        self._remote_fp: RemoteFingerprint | None = None

    def _pull_remote(self) -> None:
        folder_id = self._backend.resolve_root_folder_id(create=False)
        if not folder_id:
            return
        meta = self._backend.client.find_exact(IDENTITIES_FILENAME, parent_id=folder_id)
        if not meta or not meta.get("id"):
            self._remote_file_id = None
            self._remote_fp = None
            if self.path.exists():
                self.path.unlink()
            return
        file_id = str(meta["id"])
        info = self._backend.client.info(file_id)
        self._remote_file_id = file_id
        self._remote_fp = RemoteFingerprint.from_info(info)
        self._backend.client.download(file_id, self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def load_all(self) -> dict[str, dict[str, str | None]]:
        self._pull_remote()
        return super().load_all()

    def _write_all(self, data: dict[str, dict[str, str | None]]) -> None:
        super()._write_all(data)
        folder_id = self._backend.resolve_root_folder_id(create=True)
        if self._remote_file_id:
            latest_fp = RemoteFingerprint.from_info(self._backend.client.info(self._remote_file_id))
            if self._remote_fp and not self._remote_fp.matches(latest_fp):
                raise DriveConflictError(
                    "Remote identities.json changed on Google Drive since it was downloaded; "
                    "aborting upload to avoid overwriting concurrent changes."
                )
            self._backend.client.update(
                self._remote_file_id, self.path, mime_type="application/json"
            )
            self._remote_fp = RemoteFingerprint.from_info(
                self._backend.client.info(self._remote_file_id)
            )
        else:
            existing = self._backend.client.find_exact(IDENTITIES_FILENAME, parent_id=folder_id)
            if existing and existing.get("id"):
                raise DriveConflictError(
                    "Remote identities.json was created on Google Drive concurrently; "
                    "re-read before updating."
                )
            created = self._backend.client.upload(
                self.path, parent_id=folder_id, mime_type="application/json"
            )
            self._remote_file_id = str(created["id"])
            self._remote_fp = RemoteFingerprint.from_info(
                self._backend.client.info(self._remote_file_id)
            )


class DriveSQLiteBackend(StorageBackend):
    """Google Drive-backed SQLite storage backend with optimistic concurrency checks."""

    name = "gdrive"

    def __init__(
        self,
        *,
        folder_name: str | None = None,
        folder_id: str | None = None,
        cache_dir: Path | None = None,
        client: GDriveClient | None = None,
        runner: Callable[[Sequence[str]], str] | None = None,
    ):
        self.folder_name = (
            folder_name
            or os.environ.get("CE_TRACKER_DRIVE_FOLDER")
            or DEFAULT_DRIVE_FOLDER
        )
        self._root_folder_id = folder_id or os.environ.get("CE_TRACKER_DRIVE_FOLDER_ID") or None
        self.client = client or GDriveClient(runner=runner)

        if cache_dir is not None:
            self._cache_dir = Path(cache_dir)
        elif os.environ.get("CE_TRACKER_DRIVE_CACHE_DIR"):
            self._cache_dir = Path(os.environ["CE_TRACKER_DRIVE_CACHE_DIR"])
        else:
            slug = hashlib.sha256(f"{self.folder_name}:{self._root_folder_id or ''}".encode()).hexdigest()[:12]
            self._cache_dir = Path(tempfile.gettempdir()) / f"cyclyst-drive-{slug}"

        self._cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._cache_dir.chmod(0o700)
        except OSError:
            pass
        self._subfolder_ids: dict[str, str] = {}

    @property
    def local_db_path(self) -> Path:
        return self._cache_dir / DB_FILENAME

    def resolve_root_folder_id(self, *, create: bool = True) -> str | None:
        if self._root_folder_id:
            return self._root_folder_id
        if create:
            self._root_folder_id = self.client.ensure_folder(self.folder_name)
            return self._root_folder_id
        existing = self.client.find_exact(self.folder_name, file_type="folder")
        if existing and existing.get("id"):
            self._root_folder_id = str(existing["id"])
            return self._root_folder_id
        return None

    def ensure_subfolder(self, name: str) -> str:
        if name in self._subfolder_ids:
            return self._subfolder_ids[name]
        root_id = self.resolve_root_folder_id(create=True)
        assert root_id is not None
        folder_id = self.client.ensure_folder(name, parent_id=root_id)
        self._subfolder_ids[name] = folder_id
        return folder_id

    def _run_local_init_migrations(self) -> None:
        old_path = db.DB_PATH
        try:
            db.DB_PATH = self.local_db_path
            db.init_db()
        finally:
            db.DB_PATH = old_path

    def init(self) -> None:
        """Provision the Drive folder hierarchy and initialize/migrate `tracker.db`."""
        root_id = self.resolve_root_folder_id(create=True)
        assert root_id is not None
        for sub in SUBFOLDERS:
            self.ensure_subfolder(sub)

        meta = self.client.find_exact(DB_FILENAME, parent_id=root_id)
        if meta and meta.get("id"):
            file_id = str(meta["id"])
            before_fp = RemoteFingerprint.from_info(self.client.info(file_id))
            self.client.download(file_id, self.local_db_path)
            before_hash = _file_sha256(self.local_db_path)
            self._run_local_init_migrations()
            after_hash = _file_sha256(self.local_db_path)
            if after_hash != before_hash:
                self._upload_checked(file_id, before_fp)
        else:
            if self.local_db_path.exists():
                self.local_db_path.unlink()
            self._run_local_init_migrations()
            self.client.upload(
                self.local_db_path, parent_id=root_id, mime_type="application/x-sqlite3"
            )

    def _upload_checked(self, file_id: str, expected_fp: RemoteFingerprint) -> dict[str, Any]:
        latest_fp = RemoteFingerprint.from_info(self.client.info(file_id))
        if not expected_fp.matches(latest_fp):
            raise DriveConflictError(
                f"Remote {DB_FILENAME} (id={file_id}) changed on Google Drive since download "
                f"(expected {expected_fp}, found {latest_fp}). Local staged copy preserved at "
                f"{self.local_db_path}; re-run to merge safely."
            )
        return self.client.update(file_id, self.local_db_path, mime_type="application/x-sqlite3")

    @contextmanager
    def connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        root_id = self.resolve_root_folder_id(create=not readonly)
        file_id: str | None = None
        remote_fp: RemoteFingerprint | None = None

        if root_id:
            meta = self.client.find_exact(DB_FILENAME, parent_id=root_id)
            if meta and meta.get("id"):
                file_id = str(meta["id"])
                remote_fp = RemoteFingerprint.from_info(self.client.info(file_id))
                self.client.download(file_id, self.local_db_path)

        if file_id is None:
            if readonly:
                raise FileNotFoundError(
                    f"No {DB_FILENAME} found in Google Drive folder {self.folder_name!r}. "
                    "Run `python -m ce_tracker.agent_cli init-store` first."
                )
            if self.local_db_path.exists():
                self.local_db_path.unlink()
            self._run_local_init_migrations()

        before_hash = _file_sha256(self.local_db_path)
        conn = sqlite3.connect(self.local_db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
        else:
            # Keep all changes inside the single .db file (no -wal/-shm sidecars on upload).
            conn.execute("PRAGMA journal_mode = DELETE")

        committed = False
        try:
            yield conn
            if not readonly:
                conn.commit()
                committed = True
        except Exception:
            if not readonly:
                conn.rollback()
            raise
        finally:
            conn.close()

        if readonly or not committed:
            return

        after_hash = _file_sha256(self.local_db_path)
        if file_id is None:
            assert root_id is not None
            # Guard against a concurrent first-time creator before uploading.
            race = self.client.find_exact(DB_FILENAME, parent_id=root_id)
            if race and race.get("id"):
                raise DriveConflictError(
                    f"Remote {DB_FILENAME} was created concurrently in {self.folder_name!r}; "
                    "aborting initial upload."
                )
            self.client.upload(
                self.local_db_path, parent_id=root_id, mime_type="application/x-sqlite3"
            )
        elif after_hash != before_hash:
            assert remote_fp is not None
            self._upload_checked(file_id, remote_fp)

    def identity_store(self) -> DriveIdentityStore:
        return DriveIdentityStore(self, self._cache_dir / IDENTITIES_FILENAME)

    def archive_dir(self) -> Path:
        path = self._cache_dir / "archives"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_archive(self, local_csv_path: Path) -> str:
        archives_id = self.ensure_subfolder("Archives")
        uploaded = self.client.upload(
            Path(local_csv_path), parent_id=archives_id, mime_type="text/csv"
        )
        return f"https://drive.google.com/file/d/{uploaded['id']}/view"

    def save_report(self, filename: str, data: bytes) -> str:
        reports_dir = self._cache_dir / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        local_path = reports_dir / safe_name
        local_path.write_bytes(data)

        mime = "application/pdf" if safe_name.lower().endswith(".pdf") else "text/csv"
        reports_id = self.ensure_subfolder("Reports")
        existing = self.client.find_exact(safe_name, parent_id=reports_id)
        if existing and existing.get("id"):
            self.client.update(str(existing["id"]), local_path, mime_type=mime)
            file_id = str(existing["id"])
        else:
            uploaded = self.client.upload(local_path, parent_id=reports_id, mime_type=mime)
            file_id = str(uploaded["id"])
        return f"https://drive.google.com/file/d/{file_id}/view"

    def list_inbox(self) -> list[dict[str, Any]]:
        inbox_id = self.ensure_subfolder("Inbox")
        return self.client.list_folder(inbox_id)

    def download_inbox_file(self, file_id: str, filename: str) -> Path:
        inbox_dir = self._cache_dir / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        return self.client.download(file_id, inbox_dir / Path(filename).name)

    def move_to_evidence(self, file_id: str) -> None:
        evidence_id = self.ensure_subfolder("Evidence")
        self.client.move(file_id, evidence_id)
