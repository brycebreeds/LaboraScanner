"""Background scanner data synchronization and daily artifact worker.

This process is intentionally independent of the Tkinter UI. It reads the local
SQLite database, sends incremental changes to the PHP API, creates the daily
previous-day export and full database backup, uploads both through SFTP, and
removes local artifact files after the configured retention period.
"""

import argparse
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

import scanner_db
import support_common as sc

try:
    import paramiko
except Exception as exc:  # pragma: no cover - dependency is in requirements
    paramiko = None
    _PARAMIKO_ERROR = exc
else:
    _PARAMIKO_ERROR = None


DEFAULT_INTERVAL_SECONDS = 120
DEFAULT_TIMEZONE_OFFSET_HOURS = 2
DEFAULT_RETENTION_HOURS = 48
DEFAULT_MAX_BATCH_CHANGES = 500
MAX_EXPORT_DATES_PER_RUN = 7
MAX_SYNC_BATCHES_PER_CYCLE = 20

# Event-driven cadence: poll the local outbox often (no network), debounce a
# burst of scans, and run the daily/backup work on a slower cadence.
POLL_SECONDS = 5
DEBOUNCE_SECONDS = 3
ARTIFACT_INTERVAL_SECONDS = 60
CONFIG_RELOAD_SECONDS = 60
BACKOFF_STEPS_SECONDS = (30, 60, 120, 300)

SCAN_EXPORT_FIELDS = [
    "id", "type", "event_at_utc", "local_date_gmt2", "local_time_gmt2",
    "date", "time", "user_name", "batch_id", "entity_id", "shoe", "size",
    "qty", "status_label", "status_value", "result", "attempts",
    "sent_entity", "sent_count", "sent_at", "revision", "deleted_at",
]
UPDATE_EXPORT_FIELDS = [
    "id", "time", "barcode", "commit", "commit_hash", "result",
    "created_at", "revision", "deleted_at",
]


log = logging.getLogger("scanner_sync")
log.addHandler(logging.NullHandler())


def setup_logging():
    """Attach console/file logging for the dedicated worker process.

    Only the standalone worker calls this, so exactly one process holds
    scanner_sync.log open (RotatingFileHandler cannot rotate a file another
    process has open on Windows).
    """
    log.setLevel(logging.INFO)
    if any(isinstance(h, RotatingFileHandler) for h in log.handlers):
        return log
    fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s",
                           datefmt="%Y-%m-%d %H:%M:%S")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    log.addHandler(stream)
    try:
        file_handler = RotatingFileHandler(
            sc.SYNC_LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
    except Exception as e:
        log.warning(f"Could not open scanner_sync.log: {e}")
    return log


def use_logger(logger):
    """Route sync messages to another logger (for calls from the scanner UI)."""
    global log
    log = logger


class SyncLock:
    def __init__(self, path):
        self.path = Path(path)
        self.fd = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import msvcrt

            fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.close(fd)
                return False
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            self.fd = fd
            return True

        import fcntl

        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("utf-8"))
        self.fd = fd
        return True

    def release(self):
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                try:
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
                except Exception:
                    pass
            os.close(self.fd)
        finally:
            self.fd = None


def _clamp_int(value, minimum, maximum, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def load_config():
    secrets = sc.load_secrets()
    raw = secrets.get("scanner_sync")
    if not isinstance(raw, dict):
        raw = secrets.get("sync_api")
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None, "scanner_sync.enabled is not true"

    api_url = str(raw.get("api_url") or raw.get("url") or "").strip()
    secret = str(raw.get("secret") or raw.get("sync_secret") or "")
    if not api_url:
        return None, "scanner_sync.api_url is missing"
    if not secret:
        return None, "scanner_sync.secret is missing"

    sftp_cfg = secrets.get("sftp") if isinstance(secrets.get("sftp"), dict) else {}
    if not sftp_cfg.get("host"):
        return None, "sftp is not configured"

    try:
        interval = int(raw.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS)
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_SECONDS
    interval = max(30, interval)

    try:
        offset_hours = float(raw.get("timezone_offset_hours", DEFAULT_TIMEZONE_OFFSET_HOURS))
    except (TypeError, ValueError):
        offset_hours = DEFAULT_TIMEZONE_OFFSET_HOURS

    try:
        retention_hours = int(raw.get("local_artifact_retention_hours", DEFAULT_RETENTION_HOURS))
    except (TypeError, ValueError):
        retention_hours = DEFAULT_RETENTION_HOURS
    retention_hours = max(1, retention_hours)

    try:
        max_batch = int(raw.get("max_batch_changes") or DEFAULT_MAX_BATCH_CHANGES)
    except (TypeError, ValueError):
        max_batch = DEFAULT_MAX_BATCH_CHANGES
    max_batch = max(1, min(max_batch, 5000))

    return {
        "api_url": api_url,
        "secret": secret,
        # Legacy setting, now used as the retry backoff cap.
        "interval_seconds": interval,
        "poll_seconds": _clamp_int(raw.get("poll_seconds"), 2, 60, POLL_SECONDS),
        "debounce_seconds": _clamp_int(raw.get("debounce_seconds"), 0, 60, DEBOUNCE_SECONDS),
        "artifact_interval_seconds": _clamp_int(
            raw.get("artifact_interval_seconds"), 30, 3600, ARTIFACT_INTERVAL_SECONDS
        ),
        "timezone": timezone(timedelta(hours=offset_hours)),
        "timezone_offset_hours": offset_hours,
        "retention_hours": retention_hours,
        "max_batch_changes": max_batch,
        "timeout_seconds": int(raw.get("timeout_seconds") or 30),
        "sftp": sftp_cfg,
        "remote_dir": str(sftp_cfg.get("remote_dir") or "/").rstrip("/") or "",
    }, None


def _action_url(base_url, action):
    parts = urlsplit(base_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["action"] = action
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _signed_headers(instance_id, action, body, secret):
    timestamp = str(int(time.time()))
    nonce = uuid.uuid4().hex
    canonical = "\n".join(["POST", action, timestamp, nonce, body.decode("utf-8")])
    signature = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Scanner-Instance": instance_id,
        "X-Scanner-Timestamp": timestamp,
        "X-Scanner-Nonce": nonce,
        "X-Scanner-Signature": signature,
    }


def _post_api(config, instance_id, action, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    response = requests.post(
        _action_url(config["api_url"], action),
        data=body,
        headers=_signed_headers(instance_id, action, body, config["secret"]),
        timeout=config["timeout_seconds"],
    )
    try:
        result = response.json()
    except Exception:
        result = {"ok": False, "message": response.text[:1000]}
    if response.status_code < 200 or response.status_code >= 300 or not result.get("ok"):
        message = result.get("message") or result.get("error") or f"HTTP {response.status_code}"
        raise RuntimeError(f"{action} API failed: {message}")
    return result


def _write_status(**fields):
    status = {
        "running": True,
        "configured": False,
        "ts": scanner_db.utc_now(),
    }
    try:
        if sc.SYNC_STATUS_FILE.exists():
            existing = json.loads(sc.SYNC_STATUS_FILE.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                status.update(existing)
    except Exception:
        pass
    status.update(fields)
    status["ts"] = scanner_db.utc_now()
    try:
        sc.atomic_write_json(sc.SYNC_STATUS_FILE, status)
    except Exception as e:
        log.debug(f"Could not write scanner sync status: {e}")


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _write_csv(rows, preferred_fields):
    fields = list(preferred_fields)
    seen = set(fields)
    for row in rows:
        for key in row.keys():
            if key not in seen:
                fields.append(key)
                seen.add(key)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({field: _csv_value(row.get(field)) for field in fields})
    return buf.getvalue()


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_filename(value):
    name = Path(str(value)).name
    if not name or name in (".", ".."):
        raise ValueError("invalid artifact filename")
    return name


def _sftp_connect(sftp_cfg):
    if paramiko is None:
        raise RuntimeError(f"paramiko unavailable: {_PARAMIKO_ERROR}")
    transport = paramiko.Transport((sftp_cfg["host"], int(sftp_cfg.get("port", 22))))
    transport.connect(username=sftp_cfg.get("username", ""), password=sftp_cfg.get("password", ""))
    return transport, paramiko.SFTPClient.from_transport(transport)


def _sftp_makedirs(sftp, remote_dir):
    current = ""
    for part in str(remote_dir).replace("\\", "/").strip("/").split("/"):
        current += "/" + part
        try:
            sftp.stat(current)
        except FileNotFoundError:
            try:
                sftp.mkdir(current)
            except Exception as e:
                log.debug(f"SFTP mkdir {current} failed: {e}")
        except Exception as e:
            log.debug(f"SFTP stat {current} failed: {e}")


def _upload_file(config, local_path, remote_subdir, filename):
    remote_dir = f"{config['remote_dir']}/{remote_subdir}".replace("//", "/")
    remote_path = f"{remote_dir}/{filename}"
    temporary_path = remote_path + ".part"
    transport, sftp = _sftp_connect(config["sftp"])
    try:
        _sftp_makedirs(sftp, remote_dir)
        with open(local_path, "rb") as handle:
            sftp.putfo(handle, temporary_path)
        try:
            sftp.remove(remote_path)
        except Exception:
            pass
        sftp.rename(temporary_path, remote_path)
        remote_stat = sftp.stat(remote_path)
        # The API receives a path relative to the configured SFTP root.
        return f"{remote_subdir}/{filename}", int(remote_stat.st_size)
    finally:
        try:
            sftp.close()
        finally:
            transport.close()


def _register_artifact(config, instance_id, artifact_type, artifact_date,
                       filename, remote_path, sha256, size_bytes, row_counts):
    return _post_api(config, instance_id, "artifact", {
        "instance_id": instance_id,
        "artifact_type": artifact_type,
        "artifact_date": artifact_date,
        "filename": filename,
        "remote_path": remote_path,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "row_counts": row_counts,
        "schema_version": scanner_db.SCHEMA_VERSION,
    })


def _artifact_paths(artifact_type, artifact_date, instance_id):
    compact_date = artifact_date.replace("-", "")
    if artifact_type == "daily_export":
        directory = sc.EXPORT_DIR
        filename = f"{compact_date}_{instance_id}_export.zip"
        remote_subdir = "daily"
    else:
        directory = sc.BACKUP_DIR
        filename = f"{compact_date}_{instance_id}_full_backup.zip"
        remote_subdir = "backups"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / filename, filename, remote_subdir


def _create_daily_export(store, config, instance_id, export_date):
    artifact_type = "daily_export"
    date_text = export_date.isoformat()
    local_path, filename, remote_subdir = _artifact_paths(artifact_type, date_text, instance_id)
    start_local = datetime.combine(export_date, datetime.min.time(), tzinfo=config["timezone"])
    end_local = start_local + timedelta(days=1)
    start_utc = scanner_db._iso_utc(start_local.astimezone(scanner_db.UTC))
    end_utc = scanner_db._iso_utc(end_local.astimezone(scanner_db.UTC))
    scans, updates = store.export_rows(start_utc, end_utc)
    if not scans and not updates:
        # Nothing happened that day: advance the watermark without creating
        # an empty artifact (a month offline would otherwise upload dozens).
        return None
    row_counts = {
        "scans": len(scans),
        "updates": len(updates),
        "deleted": sum(1 for row in scans + updates if row.get("deleted_at")),
    }
    manifest = {
        "instance_id": instance_id,
        "artifact_type": artifact_type,
        "artifact_date": date_text,
        "timezone": f"GMT{config['timezone_offset_hours']:+g}",
        "schema_version": scanner_db.SCHEMA_VERSION,
        "created_at": scanner_db.utc_now(),
        "range_start_utc": start_utc,
        "range_end_utc": end_utc,
        "row_counts": row_counts,
        "files": ["scans.csv", "updates.csv", "manifest.json"],
    }
    with zipfile.ZipFile(local_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("scans.csv", _write_csv(scans, SCAN_EXPORT_FIELDS))
        archive.writestr("updates.csv", _write_csv(updates, UPDATE_EXPORT_FIELDS))
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    sha256 = _sha256_file(local_path)
    size_bytes = local_path.stat().st_size
    artifact_id = store.save_artifact(
        artifact_type, date_text, local_path, filename, sha256, size_bytes, row_counts
    )
    return artifact_id, local_path, filename, remote_subdir, sha256, size_bytes, row_counts


def _create_full_backup(store, config, instance_id, backup_date):
    artifact_type = "full_backup"
    date_text = backup_date.isoformat()
    local_path, filename, remote_subdir = _artifact_paths(artifact_type, date_text, instance_id)
    snapshot_path = local_path.with_suffix(".sqlite")
    try:
        store.create_backup_snapshot(snapshot_path)
        row_counts = store.counts()
        manifest = {
            "instance_id": instance_id,
            "artifact_type": artifact_type,
            "artifact_date": date_text,
            "timezone": f"GMT{config['timezone_offset_hours']:+g}",
            "schema_version": scanner_db.SCHEMA_VERSION,
            "created_at": scanner_db.utc_now(),
            "row_counts": row_counts,
            "files": ["scanner_data.db", "manifest.json"],
            "session_excluded": True,
        }
        with zipfile.ZipFile(local_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot_path, arcname="scanner_data.db")
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    finally:
        try:
            snapshot_path.unlink()
        except Exception:
            pass
    sha256 = _sha256_file(local_path)
    size_bytes = local_path.stat().st_size
    artifact_id = store.save_artifact(
        artifact_type, date_text, local_path, filename, sha256, size_bytes, row_counts
    )
    return artifact_id, local_path, filename, remote_subdir, sha256, size_bytes, row_counts


def _upload_and_register(store, config, instance_id, artifact_id, artifact_type,
                         artifact_date, local_path, filename, remote_subdir,
                         sha256, size_bytes, row_counts):
    remote_path, remote_size = _upload_file(config, local_path, remote_subdir, filename)
    if remote_size != int(size_bytes):
        raise RuntimeError(f"remote size mismatch for {filename}: {remote_size} != {size_bytes}")
    result = _register_artifact(
        config, instance_id, artifact_type, artifact_date, filename,
        remote_path, sha256, size_bytes, row_counts,
    )
    artifact_meta = result.get("artifact") if isinstance(result.get("artifact"), dict) else {}
    store.mark_artifact_uploaded(
        artifact_id,
        server_reference=(artifact_meta.get("server_ref")
                          or result.get("server_reference")
                          or result.get("artifact_id")),
        uploaded_at=result.get("server_time") or scanner_db.utc_now(),
    )
    return remote_path


def _process_daily_exports(store, config, instance_id):
    today = datetime.now(config["timezone"]).date()
    yesterday = today - timedelta(days=1)
    checked = store.metadata_value("daily_export_checked_date")
    if checked:
        try:
            start_date = date.fromisoformat(str(checked)) + timedelta(days=1)
        except ValueError:
            start_date = yesterday
    else:
        start_date = yesterday
    if start_date > yesterday:
        return True

    ok = True
    dates = []
    cursor = start_date
    while cursor <= yesterday and len(dates) < MAX_EXPORT_DATES_PER_RUN:
        dates.append(cursor)
        cursor += timedelta(days=1)

    for export_date in dates:
        date_text = export_date.isoformat()
        existing = store.artifact("daily_export", date_text)
        if existing and existing.get("status") == "uploaded":
            store.set_metadata_value("daily_export_checked_date", date_text)
            continue
        artifact_id = None
        try:
            created = _create_daily_export(store, config, instance_id, export_date)
            if created is None:
                store.set_metadata_value("daily_export_checked_date", date_text)
                log.debug("Daily export skipped for empty day: %s", date_text)
                continue
            artifact_id, local_path, filename, remote_subdir, sha256, size_bytes, row_counts = created
            _upload_and_register(
                store, config, instance_id, artifact_id, "daily_export", date_text,
                local_path, filename, remote_subdir, sha256, size_bytes, row_counts,
            )
            store.set_metadata_value("daily_export_checked_date", date_text)
            log.info("Daily export uploaded: %s", filename)
        except Exception as e:
            ok = False
            log.error("Daily export failed for %s: %s", date_text, e)
            if artifact_id is not None:
                store.mark_artifact_error(artifact_id, e)
            elif existing:
                store.mark_artifact_error(existing["id"], e)
            break
    return ok


def _process_full_backup(store, config, instance_id):
    backup_date = datetime.now(config["timezone"]).date()
    date_text = backup_date.isoformat()
    existing = store.artifact("full_backup", date_text)
    if existing and existing.get("status") == "uploaded":
        return True
    artifact_id = None
    try:
        created = _create_full_backup(store, config, instance_id, backup_date)
        artifact_id, local_path, filename, remote_subdir, sha256, size_bytes, row_counts = created
        _upload_and_register(
            store, config, instance_id, artifact_id, "full_backup", date_text,
            local_path, filename, remote_subdir, sha256, size_bytes, row_counts,
        )
        log.info("Full database backup uploaded: %s", filename)
        return True
    except Exception as e:
        log.error("Full database backup failed for %s: %s", date_text, e)
        if artifact_id is not None:
            store.mark_artifact_error(artifact_id, e)
        elif existing:
            store.mark_artifact_error(existing["id"], e)
        return False


def _cleanup_local_artifacts(store, config):
    cutoff = datetime.now(scanner_db.UTC) - timedelta(hours=config["retention_hours"])
    cutoff_text = scanner_db._iso_utc(cutoff)
    for artifact in store.cleanup_candidates(cutoff_text):
        local_path = artifact.get("local_path")
        try:
            if local_path:
                Path(local_path).unlink(missing_ok=True)
            store.mark_artifact_local_deleted(artifact["id"])
            log.info("Removed local artifact after retention: %s", artifact.get("filename"))
        except Exception as e:
            log.warning("Could not remove local artifact %s: %s", local_path, e)


def sync_changes(store, config, instance_id):
    changes = store.pending_changes(config["max_batch_changes"])
    if not changes:
        return True
    batch_id = str(uuid.uuid4())
    payload = {
        "instance_id": instance_id,
        "schema_version": scanner_db.SCHEMA_VERSION,
        "batch_id": batch_id,
        "hostname": socket.gethostname(),
        "changes": changes,
    }
    sequences = [int(change["sequence"]) for change in changes]
    try:
        result = _post_api(config, instance_id, "sync", payload)
        ack = result.get("acknowledged_sequence", result.get("ack_sequence"))
        if ack is None:
            ack = max(sequences)
        ack = int(ack)
        synced = [sequence for sequence in sequences if sequence <= ack]
        store.mark_changes_synced(synced, result.get("server_time"))
        log.info("Synced %s change(s), acknowledged through %s", len(synced), ack)
        return len(synced) == len(sequences)
    except Exception as e:
        store.record_sync_error(sequences, e)
        log.warning("Data sync failed: %s", e)
        return False


def _sync_drain(store, config, instance_id):
    """Send every pending batch, bounded per call.

    An import or a long offline period can leave thousands of rows; draining
    several batches per call clears them quickly without unbounded work.
    """
    ok = True
    for _ in range(MAX_SYNC_BATCHES_PER_CYCLE):
        if not store.pending_changes(1):
            break
        if not sync_changes(store, config, instance_id):
            ok = False
            break
    return ok


def _artifact_work(store, config, instance_id):
    """Create/upload missing daily exports and today's full backup."""
    export_ok = _process_daily_exports(store, config, instance_id)
    backup_ok = _process_full_backup(store, config, instance_id)
    _cleanup_local_artifacts(store, config)
    return bool(export_ok and backup_ok)


def _try_cycle(fn):
    """Run fn while holding the cross-process cycle lock.

    Returns None when another process (for example the UI's manual sync) is
    already running a cycle.
    """
    cycle_lock = SyncLock(sc.SYNC_LOCK_FILE.with_name(".scanner_sync_cycle.lock"))
    if not cycle_lock.acquire():
        return None
    try:
        return fn()
    finally:
        cycle_lock.release()


def _write_runtime_status(store, instance_id, sync_ok=None, artifact_ok=None):
    state = store.sync_state()
    fields = {
        "configured": True,
        "running": True,
        "instance_id": instance_id,
        "pending_changes": state["pending_changes"],
        "last_successful_sync": state["last_successful_sync"],
        "last_sync_error": state["last_sync_error"],
    }
    if sync_ok is not None:
        fields["last_run_ok"] = bool(sync_ok)
    if artifact_ok is not None:
        fields["last_artifact_error"] = None if artifact_ok else "artifact upload failed"
    _write_status(**fields)


def run_once():
    result = _try_cycle(_run_once_locked)
    if result is None:
        log.info("Another scanner sync cycle is already running")
        return False
    return result


def _run_once_locked():
    config, error = load_config()
    if config is None:
        _write_status(configured=False, running=False, last_error=error)
        log.info("Scanner sync disabled: %s", error)
        return False

    instance_id = sc.get_or_create_instance_id(log)
    store = scanner_db.get_store()
    sync_ok = _sync_drain(store, config, instance_id)
    artifact_ok = _artifact_work(store, config, instance_id)
    _write_runtime_status(store, instance_id, sync_ok=sync_ok, artifact_ok=artifact_ok)
    return bool(sync_ok and artifact_ok)


def main():
    setup_logging()
    parser = argparse.ArgumentParser(description="LaboraScanner data sync worker")
    parser.add_argument("--once", action="store_true", help="Run one sync cycle and exit")
    args = parser.parse_args()

    lock = SyncLock(sc.SYNC_LOCK_FILE)
    if not lock.acquire():
        log.info("Scanner sync worker is already running")
        return 0

    stop_event = threading.Event()

    def handle_stop(*_args):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_stop)
        except Exception:
            pass

    try:
        config, error = load_config()
        if config is None:
            _write_status(configured=False, running=False, last_error=error)
            log.info("Scanner sync disabled: %s", error)
            return 0

        if args.once:
            run_once()
            return 0

        store = scanner_db.get_store()
        instance_id = sc.get_or_create_instance_id(log)
        pending_since = None
        next_sync_at = 0.0
        next_artifact_at = 0.0
        next_config_reload = 0.0
        backoff_index = 0

        log.info(
            "Data sync worker started - poll=%ss debounce=%ss artifacts=%ss",
            config["poll_seconds"], config["debounce_seconds"],
            config["artifact_interval_seconds"],
        )

        while not stop_event.is_set():
            now = time.monotonic()

            if now >= next_config_reload:
                fresh, _fresh_err = load_config()
                if fresh is not None:
                    config = fresh
                next_config_reload = now + CONFIG_RELOAD_SECONDS

            try:
                pending = bool(store.pending_changes(1))
            except Exception as e:
                log.warning(f"Could not read local outbox: {e}")
                pending = False

            if pending:
                if pending_since is None:
                    pending_since = now
            else:
                pending_since = None
                next_sync_at = 0.0
                backoff_index = 0

            if (pending and now >= next_sync_at
                    and (now - pending_since) >= config["debounce_seconds"]):
                result = _try_cycle(lambda: _sync_drain(store, config, instance_id))
                if result is None:
                    # The UI holds the cycle lock; retry on the next poll.
                    next_sync_at = now + config["poll_seconds"]
                elif result:
                    backoff_index = 0
                    next_sync_at = 0.0
                    _write_runtime_status(store, instance_id, sync_ok=True)
                else:
                    delay = min(
                        BACKOFF_STEPS_SECONDS[min(backoff_index, len(BACKOFF_STEPS_SECONDS) - 1)],
                        max(BACKOFF_STEPS_SECONDS[0], int(config["interval_seconds"])),
                    )
                    backoff_index += 1
                    next_sync_at = now + delay
                    log.warning(f"Data sync failed; retrying in {delay}s")
                    _write_runtime_status(store, instance_id, sync_ok=False)

            if now >= next_artifact_at:
                result = _try_cycle(lambda: _artifact_work(store, config, instance_id))
                if result is None:
                    next_artifact_at = now + config["poll_seconds"]
                else:
                    _write_runtime_status(store, instance_id, artifact_ok=result)
                    next_artifact_at = now + config["artifact_interval_seconds"]

            stop_event.wait(config["poll_seconds"])
    finally:
        _write_status(running=False)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
