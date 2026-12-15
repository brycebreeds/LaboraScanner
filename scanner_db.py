"""SQLite storage for scanner history, sync outbox, and export metadata.

The scanner UI still works with the historical JSON-shaped ``data`` dict. This
module keeps that compatibility layer while persisting every change as a
transactional SQLite row and queueing it for server synchronization.
"""

import csv
import json
import logging
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import support_common as sc

log = logging.getLogger("scanner_db")

SCHEMA_VERSION = 1
GMT2 = timezone(timedelta(hours=2))
UTC = timezone.utc

SCAN_COLUMNS = (
    "type", "event_at_utc", "local_date_gmt2", "local_time_gmt2",
    "user_name", "batch_id", "entity_id", "shoe", "size", "qty",
    "status_label", "status_value", "result", "attempts",
)
UPDATE_COLUMNS = ("time", "barcode", "commit_hash", "result")


def utc_now():
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_datetime(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def _iso_utc(dt):
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def _derive_scan_times(scan):
    """Return (UTC datetime, GMT+2 datetime) for a scan record."""
    event_dt = _parse_datetime(scan.get("event_at_utc"))
    if event_dt is None:
        date_value = str(scan.get("date") or "").strip()
        time_value = str(scan.get("time") or "").strip()
        if date_value and time_value:
            try:
                local_dt = datetime.strptime(
                    f"{date_value} {time_value}", "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=GMT2)
                event_dt = local_dt.astimezone(UTC)
            except ValueError:
                event_dt = None
    if event_dt is None:
        scan_id = str(scan.get("id") or "")
        if len(scan_id) >= 14 and scan_id[:14].isdigit():
            try:
                local_dt = datetime.strptime(scan_id[:14], "%Y%m%d%H%M%S").replace(tzinfo=GMT2)
                event_dt = local_dt.astimezone(UTC)
            except ValueError:
                event_dt = None
    if event_dt is None:
        event_dt = datetime.now(UTC)
    return event_dt, event_dt.astimezone(GMT2)


def normalise_scan(scan):
    """Add derived timestamp fields without removing existing JSON fields."""
    payload = dict(scan)
    event_dt, local_dt = _derive_scan_times(payload)
    payload["event_at_utc"] = _iso_utc(event_dt)
    payload["local_date_gmt2"] = local_dt.date().isoformat()
    payload["local_time_gmt2"] = local_dt.strftime("%H:%M:%S")
    return payload


def normalise_update(update):
    payload = dict(update)
    payload.setdefault("created_at", utc_now())
    if "commit" in payload and "commit_hash" not in payload:
        payload["commit_hash"] = payload["commit"]
    return payload


class ScannerStore:
    def __init__(self, path=None):
        self.path = Path(path or sc.DB_FILE)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()
        self._migrate_json_if_needed()
        self._migrate_backup_csvs_if_needed()

    def _configure(self):
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")

    @contextmanager
    def _transaction(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def _init_schema(self):
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scans (
                    id TEXT PRIMARY KEY,
                    position INTEGER NOT NULL DEFAULT 0,
                    type TEXT,
                    event_at_utc TEXT,
                    local_date_gmt2 TEXT,
                    local_time_gmt2 TEXT,
                    user_name TEXT,
                    batch_id TEXT,
                    entity_id TEXT,
                    shoe TEXT,
                    size TEXT,
                    qty TEXT,
                    status_label TEXT,
                    status_value TEXT,
                    result TEXT,
                    attempts INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scans_event ON scans(event_at_utc);
                CREATE INDEX IF NOT EXISTS idx_scans_date ON scans(local_date_gmt2);
                CREATE INDEX IF NOT EXISTS idx_scans_result ON scans(result);
                CREATE INDEX IF NOT EXISTS idx_scans_updated ON scans(updated_at);

                CREATE TABLE IF NOT EXISTS updates (
                    id TEXT PRIMARY KEY,
                    position INTEGER NOT NULL DEFAULT 0,
                    time TEXT,
                    barcode TEXT,
                    commit_hash TEXT,
                    result TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_updates_created ON updates(created_at);
                CREATE INDEX IF NOT EXISTS idx_updates_updated ON updates(updated_at);

                CREATE TABLE IF NOT EXISTS sync_outbox (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_sequence ON sync_outbox(sequence);

                CREATE TABLE IF NOT EXISTS artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    artifact_type TEXT NOT NULL,
                    artifact_date TEXT NOT NULL,
                    local_path TEXT,
                    filename TEXT NOT NULL,
                    sha256 TEXT,
                    size_bytes INTEGER,
                    row_counts_json TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    uploaded_at TEXT,
                    server_reference TEXT,
                    local_deleted_at TEXT,
                    last_error TEXT,
                    UNIQUE(artifact_type, artifact_date)
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_status ON artifacts(status, uploaded_at);
                """
            )
            self.conn.execute(
                "INSERT INTO metadata(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            self.conn.commit()

    def _metadata(self, key, default=None):
        row = self.conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _set_metadata(self, key, value):
        self.conn.execute(
            "INSERT INTO metadata(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def metadata_value(self, key, default=None):
        with self.lock:
            return self._metadata(key, default)

    def set_metadata_value(self, key, value):
        with self._transaction():
            self._set_metadata(key, value)

    def _migrate_json_if_needed(self):
        if self._metadata("json_migrated") == "1":
            return
        json_path = Path(sc.DATA_FILE)
        if not json_path.exists():
            with self._transaction() as conn:
                conn.execute("INSERT INTO metadata(key, value) VALUES('json_migrated', '1') "
                             "ON CONFLICT(key) DO UPDATE SET value='1'")
            return
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("scanner_data.json is not a JSON object")
        except Exception as e:
            log.error("Could not migrate scanner_data.json: %s", e)
            return

        try:
            backup = json_path.with_name(
                json_path.name + ".migrated-" + datetime.now(GMT2).strftime("%Y%m%d%H%M%S")
            )
            if not backup.exists():
                shutil.copy2(json_path, backup)
                log.info("Preserved JSON migration backup: %s", backup)
        except Exception as e:
            log.warning("Could not preserve scanner_data.json migration backup: %s", e)

        self.save_data(data)
        with self._transaction() as conn:
            conn.execute("INSERT INTO metadata(key, value) VALUES('json_migrated', '1') "
                         "ON CONFLICT(key) DO UPDATE SET value='1'")
        log.info("Migrated scanner_data.json into SQLite (%s scans, %s updates)",
                 len(data.get("scans") or []), len(data.get("updates") or []))

    def _migrate_backup_csvs_if_needed(self):
        """Import legacy backups/*.csv session snapshots exactly once.

        Rows are de-duplicated by scan id against the live database, keep their
        source filename, and are queued for server sync so MariaDB receives any
        history it has never seen. Existing ids are never resurrected.
        """
        if self._metadata("backup_csv_imported") == "1":
            return

        backup_dir = Path(sc.BACKUP_DIR)
        files = sorted(backup_dir.glob("*.csv")) if backup_dir.exists() else []
        if not files:
            self.set_metadata_value("backup_csv_imported", "1")
            return

        totals = {"files": 0, "imported": 0, "duplicates": 0, "invalid": 0, "failed": 0}
        for path in files:
            try:
                imported, duplicates, invalid = self._import_backup_csv(path)
            except Exception as e:
                totals["failed"] += 1
                log.warning("Backup CSV import failed for %s: %s", path.name, e)
                continue
            totals["files"] += 1
            totals["imported"] += imported
            totals["duplicates"] += duplicates
            totals["invalid"] += invalid
            log.info("Backup CSV imported: %s (%s new, %s duplicates, %s invalid)",
                     path.name, imported, duplicates, invalid)

        if totals["failed"] == 0:
            self.set_metadata_value("backup_csv_imported", "1")
        log.info(
            "Backup CSV migration %s - %s file(s), %s imported, %s duplicates, "
            "%s invalid, %s failed",
            "complete" if totals["failed"] == 0 else "incomplete (will retry)",
            totals["files"], totals["imported"], totals["duplicates"],
            totals["invalid"], totals["failed"],
        )

    @staticmethod
    def _normalise_csv_row(row):
        cleaned = {}
        for key, value in (row or {}).items():
            if key is None:
                continue
            cleaned[str(key).strip()] = "" if value is None else str(value)
        scan_id = cleaned.get("id", "").strip()
        if not scan_id:
            return None
        scan = {
            "id": scan_id,
            "date": cleaned.get("date", ""),
            "time": cleaned.get("time", ""),
            "user_name": cleaned.get("user_name", ""),
            "batch_id": cleaned.get("batch_id", ""),
            "entity_id": cleaned.get("entity_id", ""),
            "shoe": cleaned.get("shoe", ""),
            "size": cleaned.get("size", ""),
            "qty": cleaned.get("qty", ""),
            "status_label": cleaned.get("status_label", ""),
            "status_value": cleaned.get("status_value", ""),
            "result": cleaned.get("result", ""),
            "attempts": _safe_int(cleaned.get("attempts"), 0),
        }
        if cleaned.get("type"):
            scan["type"] = cleaned["type"]
        return scan

    def _import_backup_csv(self, path):
        imported = duplicates = invalid = 0
        now = utc_now()
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames = {(name or "").strip() for name in (reader.fieldnames or [])}
            if "id" not in fieldnames:
                # Older session snapshots have no id, so rows cannot be
                # de-duplicated safely against the database or server.
                # Skipping is deliberate; retrying would never succeed.
                log.warning(
                    "Backup CSV skipped (no id column, cannot de-duplicate): %s",
                    path.name,
                )
                return 0, 0, 0
            with self._transaction() as conn:
                for row in reader:
                    scan = self._normalise_csv_row(row)
                    if scan is None:
                        invalid += 1
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM scans WHERE id = ?", (scan["id"],)
                    ).fetchone()
                    if exists:
                        duplicates += 1
                        continue
                    self._insert_imported_scan(conn, scan, path.name, now)
                    imported += 1
        return imported, duplicates, invalid

    def _insert_imported_scan(self, conn, scan, source_name, now):
        payload = normalise_scan(scan)
        payload["origin"] = "backup_csv"
        payload["imported_from"] = source_name
        payload["imported_at"] = now
        payload_json = _canonical_json(payload)
        self._insert_row(
            conn, "scans", payload["id"], 0, payload, payload_json,
            now, now, None, 1,
        )
        self._enqueue(conn, "scan", payload["id"], "upsert", 1, payload, now)

    # -- JSON-compatible data access -----------------------------------------
    def load_data(self):
        with self.lock:
            scans = []
            # Chronological order keeps imported historical rows in the right
            # place in the UI (the log view renders this list newest-first).
            for row in self.conn.execute(
                "SELECT payload_json FROM scans WHERE deleted_at IS NULL "
                "ORDER BY event_at_utc, id"
            ):
                try:
                    scans.append(json.loads(row["payload_json"]))
                except Exception as e:
                    log.warning("Could not decode local scan row: %s", e)

            updates = []
            for row in self.conn.execute(
                "SELECT payload_json FROM updates WHERE deleted_at IS NULL "
                "ORDER BY position, id"
            ):
                try:
                    updates.append(json.loads(row["payload_json"]))
                except Exception as e:
                    log.warning("Could not decode local update row: %s", e)

            session_row = self.conn.execute(
                "SELECT payload_json FROM session WHERE singleton=1"
            ).fetchone()
            session = None
            if session_row:
                try:
                    session = json.loads(session_row["payload_json"])
                except Exception as e:
                    log.warning("Could not decode local session row: %s", e)

            return {"session": session, "scans": scans, "updates": updates}

    def save_data(self, data):
        if not isinstance(data, dict):
            raise ValueError("scanner data must be a dict")
        scans = data.get("scans") or []
        updates = data.get("updates") or []
        session = data.get("session")
        now = utc_now()

        with self._transaction() as conn:
            self._save_session(conn, session, now)
            self._save_collection(conn, "scan", scans, now)
            self._save_collection(conn, "update", updates, now)
            self._set_metadata("last_local_change", now)

    def _save_session(self, conn, session, now):
        if not isinstance(session, dict):
            conn.execute("DELETE FROM session WHERE singleton=1")
            return
        conn.execute(
            "INSERT INTO session(singleton, payload_json, updated_at) VALUES(1, ?, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET payload_json=excluded.payload_json, "
            "updated_at=excluded.updated_at",
            (_canonical_json(session), now),
        )

    def _save_collection(self, conn, entity_type, rows, now):
        table = "scans" if entity_type == "scan" else "updates"
        existing = {
            row["id"]: row
            for row in conn.execute(f"SELECT * FROM {table}")
        }
        seen = set()

        for position, item in enumerate(rows):
            if not isinstance(item, dict):
                continue
            row_id = str(item.get("id") or "").strip()
            if not row_id or row_id in seen:
                if row_id:
                    log.warning("Duplicate %s id ignored while saving: %s", entity_type, row_id)
                continue
            seen.add(row_id)

            payload = normalise_scan(item) if entity_type == "scan" else normalise_update(item)
            payload_json = _canonical_json(payload)
            old = existing.get(row_id)

            if old is None:
                revision = 1
                created_at = str(payload.get("created_at") or now)
                deleted_at = None
                self._insert_row(conn, table, row_id, position, payload, payload_json,
                                 created_at, now, deleted_at, revision)
                self._enqueue(conn, entity_type, row_id, "upsert", revision, payload, now)
                continue

            changed = old["payload_json"] != payload_json or old["deleted_at"] is not None
            if not changed:
                if old["position"] != position:
                    conn.execute(f"UPDATE {table} SET position=? WHERE id=?", (position, row_id))
                continue

            revision = int(old["revision"]) + 1
            created_at = old["created_at"]
            deleted_at = None
            self._update_row(conn, table, row_id, position, payload, payload_json,
                             created_at, now, deleted_at, revision)
            self._enqueue(conn, entity_type, row_id, "upsert", revision, payload, now)

        for row_id, old in existing.items():
            if row_id in seen or old["deleted_at"] is not None:
                continue
            revision = int(old["revision"]) + 1
            deleted_at = now
            conn.execute(
                f"UPDATE {table} SET deleted_at=?, updated_at=?, revision=? WHERE id=?",
                (deleted_at, now, revision, row_id),
            )
            try:
                payload = json.loads(old["payload_json"])
            except Exception:
                payload = {"id": row_id}
            self._enqueue(conn, entity_type, row_id, "delete", revision, payload, now,
                          deleted_at=deleted_at)

    def _insert_row(self, conn, table, row_id, position, payload, payload_json,
                    created_at, updated_at, deleted_at, revision):
        if table == "scans":
            conn.execute(
                """INSERT INTO scans(
                    id, position, type, event_at_utc, local_date_gmt2, local_time_gmt2,
                    user_name, batch_id, entity_id, shoe, size, qty, status_label,
                    status_value, result, attempts, created_at, updated_at, deleted_at,
                    revision, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row_id, position, payload.get("type"), payload.get("event_at_utc"),
                    payload.get("local_date_gmt2"), payload.get("local_time_gmt2"),
                    payload.get("user_name"), payload.get("batch_id"), payload.get("entity_id"),
                    payload.get("shoe"), payload.get("size"), payload.get("qty"),
                    payload.get("status_label"), payload.get("status_value"),
                    payload.get("result"), _safe_int(payload.get("attempts")),
                    created_at, updated_at, deleted_at, revision, payload_json,
                ),
            )
            return

        conn.execute(
            """INSERT INTO updates(
                id, position, time, barcode, commit_hash, result, created_at,
                updated_at, deleted_at, revision, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id, position, payload.get("time"), payload.get("barcode"),
                payload.get("commit_hash") or payload.get("commit"), payload.get("result"), created_at,
                updated_at, deleted_at, revision, payload_json,
            ),
        )

    def _update_row(self, conn, table, row_id, position, payload, payload_json,
                    created_at, updated_at, deleted_at, revision):
        if table == "scans":
            conn.execute(
                """UPDATE scans SET
                    position=?, type=?, event_at_utc=?, local_date_gmt2=?, local_time_gmt2=?,
                    user_name=?, batch_id=?, entity_id=?, shoe=?, size=?, qty=?,
                    status_label=?, status_value=?, result=?, attempts=?, created_at=?,
                    updated_at=?, deleted_at=?, revision=?, payload_json=?
                WHERE id=?""",
                (
                    position, payload.get("type"), payload.get("event_at_utc"),
                    payload.get("local_date_gmt2"), payload.get("local_time_gmt2"),
                    payload.get("user_name"), payload.get("batch_id"), payload.get("entity_id"),
                    payload.get("shoe"), payload.get("size"), payload.get("qty"),
                    payload.get("status_label"), payload.get("status_value"),
                    payload.get("result"), _safe_int(payload.get("attempts")), created_at,
                    updated_at, deleted_at, revision, payload_json, row_id,
                ),
            )
            return

        conn.execute(
            """UPDATE updates SET
                position=?, time=?, barcode=?, commit_hash=?, result=?, created_at=?,
                updated_at=?, deleted_at=?, revision=?, payload_json=?
            WHERE id=?""",
            (
                position, payload.get("time"), payload.get("barcode"),
                payload.get("commit_hash") or payload.get("commit"), payload.get("result"), created_at,
                updated_at, deleted_at, revision, payload_json, row_id,
            ),
        )

    def _enqueue(self, conn, entity_type, row_id, operation, revision, payload, now,
                 deleted_at=None):
        data = dict(payload)
        data["revision"] = revision
        data["updated_at"] = now
        if deleted_at:
            data["deleted_at"] = deleted_at
        else:
            data.pop("deleted_at", None)
        change = {
            "entity": entity_type,
            "id": row_id,
            "revision": revision,
            "operation": operation,
            "data": data,
        }
        conn.execute(
            """INSERT INTO sync_outbox(
                entity_type, entity_id, operation, revision, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (entity_type, row_id, operation, revision, _canonical_json(change), now),
        )

    # -- sync ------------------------------------------------------------------
    def pending_changes(self, limit=500):
        with self.lock:
            rows = self.conn.execute(
                "SELECT sequence, payload_json FROM sync_outbox ORDER BY sequence LIMIT ?",
                (int(limit),),
            ).fetchall()
        changes = []
        for row in rows:
            try:
                change = json.loads(row["payload_json"])
                change["sequence"] = int(row["sequence"])
                changes.append(change)
            except Exception as e:
                log.warning("Could not decode outbox row %s: %s", row["sequence"], e)
        return changes

    def mark_changes_synced(self, sequences, server_time=None):
        sequences = [int(s) for s in sequences]
        if not sequences:
            return
        placeholders = ",".join("?" for _ in sequences)
        with self._transaction() as conn:
            conn.execute(f"DELETE FROM sync_outbox WHERE sequence IN ({placeholders})", sequences)
            self._set_metadata("last_successful_sync", server_time or utc_now())
            self._set_metadata("last_sync_error", "")

    def record_sync_error(self, sequences, error):
        sequences = [int(s) for s in sequences]
        if not sequences:
            return
        placeholders = ",".join("?" for _ in sequences)
        with self._transaction() as conn:
            conn.execute(
                f"UPDATE sync_outbox SET attempts=attempts+1, last_error=? "
                f"WHERE sequence IN ({placeholders})",
                [str(error)[:2000], *sequences],
            )
            self._set_metadata("last_sync_error", str(error)[:2000])

    def sync_state(self):
        with self.lock:
            pending = self.conn.execute("SELECT COUNT(*) AS n FROM sync_outbox").fetchone()["n"]
            return {
                "pending_changes": int(pending),
                "last_successful_sync": self._metadata("last_successful_sync"),
                "last_sync_error": self._metadata("last_sync_error") or None,
                "last_local_change": self._metadata("last_local_change"),
            }

    # -- exports/artifacts -----------------------------------------------------
    def export_rows(self, start_utc, end_utc):
        """Return scans and updates whose event/created time is in the range."""
        with self.lock:
            scans = []
            for row in self.conn.execute(
                """SELECT id, revision, deleted_at, payload_json FROM scans
                   WHERE event_at_utc >= ? AND event_at_utc < ?
                   ORDER BY event_at_utc, id""",
                (start_utc, end_utc),
            ):
                try:
                    payload = json.loads(row["payload_json"])
                except Exception:
                    continue
                payload["id"] = row["id"]
                payload["revision"] = int(row["revision"])
                payload["deleted_at"] = row["deleted_at"]
                scans.append(payload)

            updates = []
            for row in self.conn.execute(
                """SELECT id, revision, deleted_at, payload_json FROM updates
                   WHERE created_at >= ? AND created_at < ?
                   ORDER BY created_at, id""",
                (start_utc, end_utc),
            ):
                try:
                    payload = json.loads(row["payload_json"])
                except Exception:
                    continue
                payload["id"] = row["id"]
                payload["revision"] = int(row["revision"])
                payload["deleted_at"] = row["deleted_at"]
                updates.append(payload)
        return scans, updates

    def artifact(self, artifact_type, artifact_date):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM artifacts WHERE artifact_type=? AND artifact_date=?",
                (artifact_type, artifact_date),
            ).fetchone()
            return dict(row) if row else None

    def artifact_dates(self, artifact_type):
        with self.lock:
            rows = self.conn.execute(
                "SELECT artifact_date FROM artifacts WHERE artifact_type=? "
                "AND status='uploaded' ORDER BY artifact_date",
                (artifact_type,),
            ).fetchall()
            return [str(row["artifact_date"]) for row in rows]

    def counts(self):
        with self.lock:
            scans = self.conn.execute("SELECT COUNT(*) AS n FROM scans").fetchone()["n"]
            updates = self.conn.execute("SELECT COUNT(*) AS n FROM updates").fetchone()["n"]
            deleted = self.conn.execute(
                "SELECT COUNT(*) AS n FROM scans WHERE deleted_at IS NOT NULL"
            ).fetchone()["n"]
            return {"scans": int(scans), "updates": int(updates), "deleted": int(deleted)}

    def save_artifact(self, artifact_type, artifact_date, local_path, filename,
                      sha256=None, size_bytes=None, row_counts=None, status="created",
                      last_error=None):
        now = utc_now()
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM artifacts WHERE artifact_type=? AND artifact_date=?",
                (artifact_type, artifact_date),
            ).fetchone()
            counts_json = _canonical_json(row_counts or {})
            if existing:
                conn.execute(
                    """UPDATE artifacts SET local_path=?, filename=?, sha256=?, size_bytes=?,
                       row_counts_json=?, status=?, last_error=? WHERE id=?""",
                    (str(local_path) if local_path else None, filename, sha256, size_bytes,
                     counts_json, status, last_error, existing["id"]),
                )
                return int(existing["id"])
            cursor = conn.execute(
                """INSERT INTO artifacts(
                    artifact_type, artifact_date, local_path, filename, sha256, size_bytes,
                    row_counts_json, status, created_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (artifact_type, artifact_date, str(local_path) if local_path else None,
                 filename, sha256, size_bytes, counts_json, status, now, last_error),
            )
            return int(cursor.lastrowid)

    def mark_artifact_uploaded(self, artifact_id, server_reference=None, uploaded_at=None):
        with self._transaction() as conn:
            conn.execute(
                """UPDATE artifacts SET status='uploaded', uploaded_at=?, server_reference=?,
                   last_error=NULL WHERE id=?""",
                (uploaded_at or utc_now(), server_reference, int(artifact_id)),
            )

    def mark_artifact_error(self, artifact_id, error):
        with self._transaction() as conn:
            conn.execute(
                "UPDATE artifacts SET status='failed', last_error=? WHERE id=?",
                (str(error)[:2000], int(artifact_id)),
            )

    def cleanup_candidates(self, cutoff_utc):
        with self.lock:
            rows = self.conn.execute(
                """SELECT * FROM artifacts
                   WHERE status='uploaded' AND local_deleted_at IS NULL
                   AND uploaded_at IS NOT NULL AND uploaded_at <= ?""",
                (cutoff_utc,),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_artifact_local_deleted(self, artifact_id):
        with self._transaction() as conn:
            conn.execute(
                "UPDATE artifacts SET local_deleted_at=?, local_path=NULL WHERE id=?",
                (utc_now(), int(artifact_id)),
            )

    def create_backup_snapshot(self, destination):
        """Create a consistent SQLite snapshot without the local session row."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            dest = sqlite3.connect(str(destination))
            try:
                self.conn.backup(dest)
                dest.execute("DELETE FROM session")
                dest.commit()
                dest.execute("VACUUM")
                dest.commit()
            finally:
                dest.close()
        return destination

    def close(self):
        with self.lock:
            self.conn.close()


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            _store = ScannerStore()
        return _store


def reset_store():
    """Close the process-local store; primarily useful for tests."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None


def load_data():
    return get_store().load_data()


def save_data(data):
    get_store().save_data(data)
