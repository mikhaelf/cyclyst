"""Storage backend abstraction and isolated credential-identity store.

Decouples Cyclyst's persistence lifecycle from direct sqlite3.connect(DB_PATH) calls so the
same deterministic domain modules (progress.py, calendar_ingest.py, portal_submit.py,
profile_sync.py, retention.py, reports.py) can run unchanged across:

- LocalSQLiteBackend (default, CE_TRACKER_STORAGE=local): existing local data/tracker.db.
- DriveSQLiteBackend (Milestone 1, CE_TRACKER_STORAGE=gdrive): SQLite file synced to
  Google Drive with optimistic revision/checksum checks.

Sensitive issuer identifiers (`member_id`, `cert_number`) are isolated in IdentityStore
(`identities.json`, chmod 0600, gitignored) so routine agent queries (dashboard, calendar/Gmail
ingestion, badge sync) never pull real account/cert numbers into model context unless an audit
PDF or explicit identity edit requests them.
"""

from __future__ import annotations

import json
import os
import sqlite3
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import db

IDENTITY_FIELDS = ("member_id", "cert_number")


def _row_get(row: Any, key: str) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key] if key in row.keys() else None
    except (AttributeError, KeyError, IndexError, TypeError):
        return None


def strip_identity_fields(credential_row: Any) -> dict[str, Any]:
    """Return a plain dict copy of a credential row without sensitive issuer IDs.

    Intended for routine agentic dashboard/ingestion/sync queries so `member_id` and
    `cert_number` stay out of LLM context unless explicitly needed for audit exports.
    """
    data = dict(credential_row)
    for field in IDENTITY_FIELDS:
        data.pop(field, None)
    return data


class IdentityStore:
    """Isolated JSON store for sensitive issuer identifiers (`member_id`, `cert_number`).

    Stored outside the synced database (default: `data/identities.json`, mode 0600) so the main
    tracker database can be queried or synced without exposing real issuer account numbers on
    every routine turn.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def load_all(self) -> dict[str, dict[str, str | None]]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in identity store: {self.path}")
        result: dict[str, dict[str, str | None]] = {}
        for cred_id, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            result[str(cred_id)] = {
                "member_id": entry.get("member_id") or None,
                "cert_number": entry.get("cert_number") or None,
            }
        return result

    def _write_all(self, data: dict[str, dict[str, str | None]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            tmp_path.chmod(0o600)
        except OSError:
            pass  # best-effort on platforms without POSIX permissions
        tmp_path.replace(self.path)

    def get(self, credential_id: str, fallback_row: Any = None) -> dict[str, str | None]:
        """Return {'member_id': ..., 'cert_number': ...} for credential_id.

        Isolated store values take precedence; if a field is absent there and `fallback_row`
        (e.g. a legacy local SQLite credentials row) is provided, falls back gracefully so
        unmigrated local databases keep working without data loss.
        """
        entry = self.load_all().get(credential_id, {})
        return {
            "member_id": entry.get("member_id") or _row_get(fallback_row, "member_id") or None,
            "cert_number": entry.get("cert_number") or _row_get(fallback_row, "cert_number") or None,
        }

    def set(
        self,
        credential_id: str,
        member_id: str | None = None,
        cert_number: str | None = None,
    ) -> None:
        data = self.load_all()
        clean_member = (member_id or "").strip() or None
        clean_cert = (cert_number or "").strip() or None
        if clean_member is None and clean_cert is None:
            data.pop(credential_id, None)
        else:
            data[credential_id] = {"member_id": clean_member, "cert_number": clean_cert}
        self._write_all(data)

    def delete(self, credential_id: str) -> None:
        data = self.load_all()
        if credential_id in data:
            del data[credential_id]
            self._write_all(data)

    def extract_from_db(self, conn: sqlite3.Connection, *, scrub_db: bool = False) -> int:
        """Copy non-empty member_id/cert_number values from `credentials` into this store.

        When `scrub_db=True`, clears those columns in SQLite after persisting the isolated file
        so the database file itself carries zero sensitive issuer identifiers. Returns the number
        of credentials migrated.
        """
        rows = conn.execute(
            "SELECT id, member_id, cert_number FROM credentials "
            "WHERE member_id IS NOT NULL OR cert_number IS NOT NULL"
        ).fetchall()
        data = self.load_all()
        migrated = 0
        for row in rows:
            clean_member = (row["member_id"] or "").strip() or None
            clean_cert = (row["cert_number"] or "").strip() or None
            if clean_member is None and clean_cert is None:
                continue
            existing = data.get(row["id"], {})
            data[row["id"]] = {
                "member_id": existing.get("member_id") or clean_member,
                "cert_number": existing.get("cert_number") or clean_cert,
            }
            migrated += 1

        if migrated:
            self._write_all(data)

        if scrub_db and migrated:
            conn.execute(
                "UPDATE credentials SET member_id = NULL, cert_number = NULL "
                "WHERE member_id IS NOT NULL OR cert_number IS NOT NULL"
            )
            conn.commit()

        return migrated


class StorageBackend(ABC):
    """Abstract persistence contract implemented by local and cloud-synced backends."""

    name: str = "abstract"

    @abstractmethod
    def init(self) -> None:
        """Initialize the backing store and apply any pending schema migrations."""

    @abstractmethod
    @contextmanager
    def connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection.

        Read-only sessions enforce `PRAGMA query_only = ON` so accidental writes fail loudly.
        Write sessions commit and flush changes to the backing store on clean exit, and roll
        back without syncing if an exception is raised.
        """

    @abstractmethod
    def identity_store(self) -> IdentityStore:
        """Return the isolated IdentityStore for sensitive issuer IDs."""

    @abstractmethod
    def archive_dir(self) -> Path:
        """Local directory where CSV retention backups are written/staged."""

    @abstractmethod
    def save_archive(self, local_csv_path: Path) -> str:
        """Persist a retention archive CSV and return its durable location (path or Drive URI)."""

    @abstractmethod
    def save_report(self, filename: str, data: bytes) -> str:
        """Persist a generated PDF/CSV audit report and return its durable location."""


class LocalSQLiteBackend(StorageBackend):
    """Default local-first SQLite backend backed by `data/tracker.db`."""

    name = "local"

    def __init__(
        self,
        db_path: Path | None = None,
        identities_path: Path | None = None,
        reports_dir: Path | None = None,
    ):
        self._db_path = Path(db_path) if db_path is not None else None
        self._identities_path = Path(identities_path) if identities_path is not None else None
        self._reports_dir = Path(reports_dir) if reports_dir is not None else None

    @property
    def db_path(self) -> Path:
        return self._db_path if self._db_path is not None else db.DB_PATH

    def _resolve_identities_path(self) -> Path:
        if self._identities_path is not None:
            return self._identities_path
        env_path = os.environ.get("CE_TRACKER_IDENTITIES")
        if env_path:
            return Path(env_path)
        return self.db_path.parent / "identities.json"

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path is None:
            db.init_db()
            return
        old_path = db.DB_PATH
        try:
            db.DB_PATH = self._db_path
            db.init_db()
        finally:
            db.DB_PATH = old_path

    @contextmanager
    def connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
        try:
            yield conn
            if not readonly:
                conn.commit()
        except Exception:
            if not readonly:
                conn.rollback()
            raise
        finally:
            conn.close()

    def identity_store(self) -> IdentityStore:
        return IdentityStore(self._resolve_identities_path())

    def archive_dir(self) -> Path:
        return self.db_path.parent / "archives"

    def save_archive(self, local_csv_path: Path) -> str:
        return str(local_csv_path)

    def save_report(self, filename: str, data: bytes) -> str:
        target_dir = self._reports_dir if self._reports_dir is not None else self.db_path.parent / "reports"
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        target_path = target_dir / safe_name
        target_path.write_bytes(data)
        return str(target_path)


def get_backend(storage_mode: str | None = None) -> StorageBackend:
    """Resolve the active StorageBackend from `storage_mode` or `CE_TRACKER_STORAGE`."""
    mode = (storage_mode or os.environ.get("CE_TRACKER_STORAGE") or "local").strip().lower()
    if mode == "local":
        return LocalSQLiteBackend()
    if mode == "gdrive":
        raise NotImplementedError(
            "CE_TRACKER_STORAGE=gdrive (DriveSQLiteBackend) is planned for Milestone 1."
        )
    raise ValueError(f"Unsupported CE_TRACKER_STORAGE backend: {mode!r} (expected 'local' or 'gdrive').")
