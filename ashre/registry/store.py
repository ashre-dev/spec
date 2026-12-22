"""SQLite persistence for registry v2 (PLAN §8)::

    vendors(vendor_id PK, manifest_json, status, verified_at, registered_at, updated_at,
            verification_error, health_json, catalog_json, pending_manifest_json)

``manifest_json`` is the manifest the registry serves. ``pending_manifest_json`` holds an update
submitted for an already-verified vendor; it is served only as ``pending_manifest`` (informational)
until a successful verification promotes it (PLAN §4.3, R0-01).

One connection guarded by an ``RLock``. ``VendorRecord.verified`` and ``manifest.verified`` are
always derived from ``status`` on read, so no stored or caller-supplied flag can claim verification.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any

from ..protocol.models import CatalogStats, HealthReport, VendorManifest, VendorRecord, VendorStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors (
    vendor_id          TEXT PRIMARY KEY,
    manifest_json      TEXT NOT NULL,
    status             TEXT NOT NULL,
    verified_at        TEXT,
    registered_at      TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    verification_error TEXT,
    health_json        TEXT,
    catalog_json       TEXT,
    pending_manifest_json TEXT
);
"""

_UNSET: Any = object()


def _dump(model: Any) -> str | None:
    return None if model is None else json.dumps(model.model_dump(mode="json"), sort_keys=True)


class RegistryStore:
    """Vendor records. Thread-safe."""

    def __init__(self, db_path: str = ":memory:") -> None:
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(vendors)")}
            if "pending_manifest_json" not in columns:  # files created before the R0 revision
                self._conn.execute("ALTER TABLE vendors ADD COLUMN pending_manifest_json TEXT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _record(row: sqlite3.Row) -> VendorRecord:
        status = VendorStatus(row["status"])
        verified = status == VendorStatus.VERIFIED
        manifest = VendorManifest.model_validate(json.loads(row["manifest_json"]))
        manifest = manifest.model_copy(update={"verified": verified})
        pending = None
        if row["pending_manifest_json"]:
            pending = VendorManifest.model_validate(json.loads(row["pending_manifest_json"]))
        return VendorRecord(
            vendor_id=row["vendor_id"], status=status, verified=verified, manifest=manifest,
            registered_at=row["registered_at"], updated_at=row["updated_at"], verified_at=row["verified_at"],
            verification_error=row["verification_error"],
            health=HealthReport.model_validate(json.loads(row["health_json"])) if row["health_json"] else None,
            catalog=CatalogStats.model_validate(json.loads(row["catalog_json"])) if row["catalog_json"] else None,
            pending_manifest=pending,
        )

    @staticmethod
    def pending_manifest(record: VendorRecord) -> VendorManifest | None:
        """The not-yet-verified update attached to ``record`` (an extra field on ``VendorRecord``)."""
        return getattr(record, "pending_manifest", None)

    def get(self, vendor_id: str) -> VendorRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM vendors WHERE vendor_id = ?", (vendor_id,)).fetchone()
        return self._record(row) if row else None

    def all(self) -> list[VendorRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vendors ORDER BY vendor_id").fetchall()
        return [self._record(r) for r in rows]

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM vendors").fetchone()[0])

    def insert(self, manifest: VendorManifest, now: str) -> VendorRecord:
        """Register a new vendor as ``pending``. Raises ``sqlite3.IntegrityError`` if it exists."""
        stored = manifest.model_copy(update={"verified": False})
        with self._lock:
            self._conn.execute(
                "INSERT INTO vendors(vendor_id, manifest_json, status, verified_at, registered_at, updated_at, "
                "verification_error, health_json, catalog_json, pending_manifest_json) "
                "VALUES (?, ?, ?, NULL, ?, ?, NULL, NULL, NULL, NULL)",
                (manifest.vendor_id, _dump(stored), VendorStatus.PENDING.value, now, now),
            )
            return self.get(manifest.vendor_id)  # type: ignore[return-value]

    def update(
        self,
        vendor_id: str,
        *,
        now: str | None = None,
        manifest: VendorManifest = _UNSET,
        status: VendorStatus = _UNSET,
        verified_at: str | None = _UNSET,
        verification_error: str | None = _UNSET,
        health: HealthReport | None = _UNSET,
        catalog: CatalogStats | None = _UNSET,
        pending_manifest: VendorManifest | None = _UNSET,
    ) -> VendorRecord:
        """Update the given columns. ``now`` (when given) bumps ``updated_at``."""
        sets: list[str] = []
        args: list[Any] = []
        if pending_manifest is not _UNSET:
            sets.append("pending_manifest_json = ?")
            args.append(None if pending_manifest is None else _dump(pending_manifest.model_copy(update={"verified": False})))
        if manifest is not _UNSET:
            sets.append("manifest_json = ?")
            args.append(_dump(manifest.model_copy(update={"verified": False})))
        if status is not _UNSET:
            sets.append("status = ?")
            args.append(VendorStatus(status).value)
        if verified_at is not _UNSET:
            sets.append("verified_at = ?")
            args.append(verified_at)
        if verification_error is not _UNSET:
            sets.append("verification_error = ?")
            args.append(verification_error)
        if health is not _UNSET:
            sets.append("health_json = ?")
            args.append(_dump(health))
        if catalog is not _UNSET:
            sets.append("catalog_json = ?")
            args.append(_dump(catalog))
        if now is not None:
            sets.append("updated_at = ?")
            args.append(now)
        with self._lock:
            if sets:
                self._conn.execute(f"UPDATE vendors SET {', '.join(sets)} WHERE vendor_id = ?", (*args, vendor_id))
            record = self.get(vendor_id)
        if record is None:
            raise KeyError(vendor_id)
        return record
