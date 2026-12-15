import platform
import tkinter as tk
from tkinter import ttk, messagebox
import json
import uuid
import csv
import io
import threading
import time
import re
import importlib.metadata
import queue
import logging
import subprocess
import sys
import os
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from UniAPI import UniAPI
import scanner_db
import scanner_sync

# -- Git setup -----------------------------------------------------------------
# The launcher sets LABORA_GIT to the bundled portable git exe on Windows.
# On Linux/macOS it is not set, so we fall back to whatever 'git' is in PATH.
_GIT_EXE = os.environ.get("LABORA_GIT", "git")

# Portable git on Windows has its own config scope and won't see the global
# ~/.gitconfig the launcher wrote. Pass safe.directory=* inline on every
# git call so ownership checks never block us regardless of config files.
_GIT_SAFE = ["-c", "safe.directory=*"]


def _hidden_subprocess_kwargs():
    """Hide console windows for helper commands launched by the GUI app."""
    try:
        import support_common as _support_common
        return _support_common.subprocess_no_window_kwargs()
    except Exception:
        return {}


def _check_git_available() -> bool:
    """Return True if git is present and usable."""
    try:
        r = subprocess.run([_GIT_EXE, "--version"], capture_output=True, timeout=5)
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False

GIT_AVAILABLE = _check_git_available()
if not GIT_AVAILABLE:
    logging.getLogger("scanner").warning(
        "git not found - UPD_ update barcodes will be disabled"
    )

# -- Connectivity debug patch ---------------------------------------------------
# We wrap the two low-level transport methods so that when DEBUG_CONNECTIVITY is
# True every API call fails exactly as it would during a real network outage.
_real_do_post = UniAPI.do_post
_real_do_get  = UniAPI.do_get

def _debug_do_post(self, url, data, timeout=10):
    if DEBUG_CONNECTIVITY:
        log.debug(f"[DEBUG_CON] Blocked POST -> {url}")
        return '{"http_code": 666, "detail": "simulated connectivity loss"}'
    return _real_do_post(self, url, data, timeout)

def _debug_do_get(self, url, data, timeout=10):
    if DEBUG_CONNECTIVITY:
        log.debug(f"[DEBUG_CON] Blocked GET  -> {url}")
        return '{"http_code": 666, "detail": "simulated connectivity loss"}'
    return _real_do_get(self, url, data, timeout)

UniAPI.do_post = _debug_do_post
UniAPI.do_get  = _debug_do_get

# -- Files ---------------------------------------------------------------------
# When launched via the LABORA launcher exe, LABORA_ROOT points to the install
# directory so settings/data files are always found next to the exe.
_labora_root = os.environ.get("LABORA_ROOT")
if _labora_root:
    SCRIPT_DIR = Path(_labora_root)
else:
    SCRIPT_DIR = Path(__file__).parent

SETTINGS_FILE  = SCRIPT_DIR / "settings.json"   # app-owned runtime config (instance_id, users) - untracked
SECRETS_FILE   = SCRIPT_DIR / "secrets.json"    # repo-managed shared config - updates overwrite local changes
INSTANCE_FILE  = SCRIPT_DIR / ".instance_id"    # per-machine identity - never copy between machines
DATA_FILE      = SCRIPT_DIR / "scanner_data.json"  # legacy JSON migration source
SCANNER_APP_STATUS_FILE = SCRIPT_DIR / "scanner_app_status.json"  # local runtime status for support agent
RETRY_INTERVAL = 30    # seconds
SYNC_INTERVAL_DEFAULT = 300  # seconds - default SFTP sync cadence (5 min)
SYNC_INTERVAL_MIN     = 60   # seconds - floor to protect the SFTP server
_sync_lock = threading.Lock()  # one SFTP sync at a time across all callers


def get_sync_interval(settings=None) -> int:
    """Return the configured SFTP sync interval in seconds.

    Read from settings["sync_interval_seconds"], clamped to SYNC_INTERVAL_MIN.
    Falls back to SYNC_INTERVAL_DEFAULT when unset or invalid.
    """
    raw = (settings or {}).get("sync_interval_seconds")
    if raw is None:
        return SYNC_INTERVAL_DEFAULT
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        log.warning(f"Invalid sync_interval_seconds={raw!r} - using {SYNC_INTERVAL_DEFAULT}s")
        return SYNC_INTERVAL_DEFAULT
    if seconds < SYNC_INTERVAL_MIN:
        log.warning(f"sync_interval_seconds={seconds} below minimum - using {SYNC_INTERVAL_MIN}s")
        return SYNC_INTERVAL_MIN
    return seconds

# -- Debug flags ---------------------------------------------------------------
DEBUG_CONNECTIVITY = False   # toggled by scanning DEBUG_CON

# -- Logging -------------------------------------------------------------------
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("scanner")
# Keep a persistent log next to the data files - console output is lost when
# the app runs from the launcher, which makes scan disputes impossible to trace.
try:
    _file_handler = RotatingFileHandler(
        SCRIPT_DIR / "scanner.log", maxBytes=5_000_000, backupCount=3,
        encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_file_handler)
except Exception as _log_err:
    log.warning(f"Could not open scanner.log: {_log_err}")

# The UI also triggers sync cycles; route those messages into scanner.log so
# scanner_sync.log stays owned by the single background worker process.
scanner_sync.use_logger(log)

# -- LABORA Theme --------------------------------------------------------------
RED         = "#C0181A"
RED_DARK    = "#9e1315"
RED_LIGHT   = "#fdeaea"
WHITE       = "#ffffff"
OFF_WHITE   = "#f7f7f8"
GRAY_50     = "#f2f2f4"
GRAY_100    = "#e5e5e9"
GRAY_200    = "#d0d0d6"
GRAY_400    = "#9898a6"
GRAY_600    = "#5a5a6e"
GRAY_800    = "#2a2a38"
BLACK       = "#111118"
SUCCESS     = "#1a7f4b"
DANGER      = "#c0181a"
WARNING     = "#b45309"

BG          = WHITE
SURFACE     = OFF_WHITE
SURFACE2    = GRAY_50
BORDER      = GRAY_200
TEXT        = BLACK
TEXT_DIM    = GRAY_600
TEXT_MUTED  = GRAY_400
ACCENT      = RED
ACCENT_DIM  = RED_DARK
ACCENT_BG   = RED_LIGHT

# Cross-platform fonts - Segoe UI is Windows only
_SYS = platform.system()
if _SYS == "Darwin":
    _UI_FONT   = "SF Pro Text"
    _MONO_FONT = "Menlo"
elif _SYS == "Linux":
    _UI_FONT   = "DejaVu Sans"
    _MONO_FONT = "DejaVu Sans Mono"
else:
    _UI_FONT   = "Segoe UI"
    _MONO_FONT = "Courier New"

FONT        = (_UI_FONT, 10)
FONT_BOLD   = (_UI_FONT, 10, "bold")
FONT_MONO   = (_MONO_FONT, 10)
FONT_LARGE  = (_UI_FONT, 15, "bold")
FONT_SM     = (_UI_FONT, 9)
FONT_XS     = (_UI_FONT, 8)

# -- Barcode patterns ----------------------------------------------------------
# Batch/update/select regexes are declared on ScannerApp (see _submit_scan).
NUMERIC_RE   = re.compile(r"^\d+$")
DEBUG_CON_RE = re.compile(r"^DEBUG_CON$",        re.IGNORECASE)
RUN_DAILY_RE = re.compile(r"^RUN_DAILY$",        re.IGNORECASE)

# -- Shoe-by-shoe scanning constants -------------------------------------------
SBSS_SETGROUP_ID  = "23"
SBSS_BARCODE_PROP = "SuborderClientBarcodeshoeByShoe"
SBSS_COUNT_PROP   = "SuborderCompletedShoeCount"
SBSS_MAX_ATTEMPTS = 120          # ~1 hour of 30s retries before giving up
SBSS_STATE_TTL = 60              # re-validate a cached order this often before rejecting
SBSS_WRITE_GRACE = 60            # wait this long before re-sending an unconfirmed write

FINISHING_PHASE        = "97"    # UnitProductionPhase value meaning Finishing
BATCH_COMPLETE_PHASE   = "307"   # UnitProductionPhase value meaning Batch Complete


# -- Secrets (user-owned, read-only) -------------------------------------------
_WRITE_LOCK = threading.Lock()   # serialises atomic JSON writes across threads

def _atomic_write(path, text, encoding="utf-8"):
    """Write text atomically: temp file in the same dir, then os.replace."""
    with _WRITE_LOCK:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, path)
    log.debug(f"Atomic write: {path.name}")


def _atomic_write_json(path, data):
    """Write JSON atomically via _atomic_write."""
    _atomic_write(path, json.dumps(data, indent=2), encoding="utf-8")

def load_secrets():
    """Read the repo-managed secrets.json (baseurl, sftp, support config)."""
    try:
        if SECRETS_FILE.exists():
            d = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
            log.warning("secrets.json invalid - ignoring it")
    except Exception as e:
        log.error(f"Could not read secrets.json: {e}")
    return {}


def _new_instance_id():
    return uuid.uuid4().hex[:12]


def get_or_create_instance_id():
    """Return this machine's instance ID, creating/persisting it if needed.

    The ID is stored in .instance_id (per-machine, untracked, never copied by
    update/rollback). settings.json may also contain instance_id for backward
    compatibility, but .instance_id is authoritative when present.

    If .instance_id is missing, a fresh ID is generated. We intentionally do
    not reuse settings.json instance_id in that case because copied settings.json
    files caused duplicate IDs across machines.
    """
    try:
        if INSTANCE_FILE.exists():
            value = INSTANCE_FILE.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-fA-F]{12,32}", value):
                return value.lower()
            log.warning(f"Ignoring invalid .instance_id value: {value!r}")
    except Exception as e:
        log.warning(f"Could not read .instance_id: {e}")

    # Do not migrate settings.json instance_id blindly: copied settings.json
    # caused duplicate IDs across machines. Generate a fresh per-machine ID when
    # .instance_id is missing. Existing installs get a new ID once; this is safer
    # than continuing to collide on the server.
    instance_id = _new_instance_id()
    try:
        _atomic_write(INSTANCE_FILE, instance_id)
        try:
            if os.name != "nt":
                os.chmod(INSTANCE_FILE, 0o600)
        except Exception:
            pass
        log.warning(f"Generated new per-machine instance_id (no .instance_id file found): {instance_id}")
    except Exception as e:
        log.error(f"Could not write .instance_id: {e}")
    return instance_id


# -- Settings ------------------------------------------------------------------
def load_settings():
    """
    Build the merged runtime settings dict:
      - secrets.json  (repo-managed, read-only to the app): baseurl, sftp
      - settings.json (app-owned, read/write):      instance_id, users
    """
    log.debug(f"Loading settings from: {SETTINGS_FILE}")
    if not SETTINGS_FILE.exists():
        log.error("settings.json not found")
        return None, "settings.json not found next to the script."
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        log.error(f"settings.json JSON error: {e}")
        return None, f"settings.json is invalid JSON:\n{e}"

    secrets = load_secrets()
    baseurl = secrets.get("baseurl")
    if not baseurl:
        log.error("secrets.json missing 'baseurl'")
        return None, 'secrets.json is missing "baseurl".'

    s["baseurl"] = secrets["baseurl"]
    sftp = secrets.get("sftp")
    if isinstance(sftp, dict) and sftp.get("host"):
        s["sftp"] = sftp

    if "users" not in s:
        s["users"] = []   # will be populated by fetch_users_from_api
    if not isinstance(s["users"], list):
        log.error("settings.json 'users' must be a list")
        return None, 'settings.json "users" must be a list.'
    for u in s["users"]:
        if not u.get("name") or not u.get("token"):
            log.warning(f"User entry missing name or token (will be refreshed from API): {u}")

    # Instance identity is per-machine, stored in .instance_id. Keep a copy in
    # settings for backward compatibility/visibility, but never treat settings as
    # authoritative because settings.json may be copied between machines.
    instance_id = get_or_create_instance_id()
    changed = False
    if str(s.get("instance_id", "")).strip().lower() != instance_id:
        s["instance_id"] = instance_id
        changed = True

    if changed:
        save_settings(s)

    log.info(f"Settings loaded - baseurl={s['baseurl']}  instance_id={s['instance_id']}  users={[u['name'] for u in s['users']]}")
    return s, None


# -- Runtime data --------------------------------------------------------------
def load_data():
    """Load the JSON-shaped scanner state from the SQLite backing store."""
    data = scanner_db.load_data()
    log.debug(
        f"Loaded scanner database - {len(data.get('scans', []))} scans, "
        f"{len(data.get('updates', []))} updates on record"
    )
    return data


def save_data(data):
    """Persist changed rows and queue them for the background sync worker."""
    scanner_db.save_data(data)
    log.debug("scanner database saved")


def save_settings(settings):
    """Persist only the app-owned keys to settings.json.

    baseurl/sftp live in repo-managed secrets.json and must never be written
    back into settings.json.
    """
    payload = {
        "instance_id": settings.get("instance_id"),
        "users":       settings.get("users", []),
    }
    if settings.get("sync_interval_seconds") is not None:
        payload["sync_interval_seconds"] = settings["sync_interval_seconds"]
    _atomic_write_json(SETTINGS_FILE, payload)
    log.debug("settings.json saved")


GMT2 = timezone(timedelta(hours=2))


def _now_gmt2():
    """Current time in the fixed GMT+2 business timezone."""
    return datetime.now(GMT2)


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_scanner_app_status(running, session=None, settings=None, reason=None, data=None):
    """Write local scanner UI status for the support agent (no secrets)."""
    sess = session if isinstance(session, dict) else {}
    payload = {
        "running": bool(running),
        "instance_id": (settings or {}).get("instance_id"),
        "pid": os.getpid(),
        "app": "LaboraScanner",
        "app_version": git_current_hash() or "unknown",
        "scanner_session_user": sess.get("user_name"),
        "scanner_session_station": sess.get("station"),
        "scanner_session_status_label": sess.get("status_label") or sess.get("status"),
        "ts": _utc_now_iso(),
    }
    if isinstance(data, dict):
        scans = data.get("scans") if isinstance(data.get("scans"), list) else []
        payload["scanner_scan_count"] = len(scans)
        last_scan = scans[-1] if scans else None
        if isinstance(last_scan, dict):
            payload["scanner_last_scan_time"] = last_scan.get("time")
    if reason:
        payload["reason"] = reason
    try:
        _atomic_write_json(SCANNER_APP_STATUS_FILE, payload)
    except Exception as e:
        log.debug(f"Could not write scanner_app_status.json: {e}")


def _clear_scanner_app_status(reason="shutdown", settings=None):
    try:
        _write_scanner_app_status(False, session=None, settings=settings, reason=reason)
    except Exception:
        pass



# -- SFTP helpers --------------------------------------------------------------
BACKUP_DIR = SCRIPT_DIR / "backups"

DAILY_CSV_COLUMNS = [
    "date", "time", "user_name",
    "batch_id", "entity_id",
    "shoe", "size", "qty",
    "status_label", "status_value",
    "result", "attempts", "id",
]


def _sftp_connect(sftp_cfg):
    """Open and return (transport, sftp). Caller must close both."""
    import paramiko
    transport = paramiko.Transport((sftp_cfg["host"], int(sftp_cfg.get("port", 22))))
    transport.connect(username=sftp_cfg.get("username", ""),
                      password=sftp_cfg.get("password", ""))
    return transport, paramiko.SFTPClient.from_transport(transport)


def _sftp_makedirs(sftp, remote_dir):
    """Create remote_dir recursively, tolerating permission errors on existing dirs."""
    cur = ""
    for part in remote_dir.rstrip("/").lstrip("/").split("/"):
        cur += "/" + part
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            try:
                sftp.mkdir(cur)
                log.debug(f"SFTP mkdir {cur}")
            except Exception as e:
                log.debug(f"SFTP mkdir({cur}) skipped: {e}")
        except Exception:
            log.debug(f"SFTP stat({cur}) failed - assuming exists")


def _scan_date(scan):
    """Return YYYYMMDD for a scan, preferring the stored GMT+2 event date."""
    local_date = str(scan.get("local_date_gmt2") or "").strip()
    if len(local_date) == 10 and local_date[4] == "-" and local_date[7] == "-":
        compact = local_date.replace("-", "")
        if compact.isdigit():
            return compact
    sid = scan.get("id", "")
    if len(sid) >= 8 and sid[:8].isdigit():
        return sid[:8]
    return _now_gmt2().strftime("%Y%m%d")


def build_daily_csv(scans, date_str):
    """Build CSV of all scans whose date == date_str, sorted chronologically."""
    day_scans = sorted(
        [s for s in scans if _scan_date(s) == date_str],
        key=lambda s: s.get("id", "")
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=DAILY_CSV_COLUMNS,
                            extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for scan in day_scans:
        row = {col: scan.get(col, "") for col in DAILY_CSV_COLUMNS}
        row["date"] = date_str[:4] + "-" + date_str[4:6] + "-" + date_str[6:]
        writer.writerow(row)
    return buf.getvalue(), len(day_scans)


def sftp_list_daily_files(settings):
    """
    Return a sorted list of dicts describing daily CSV files on the server
    that belong to this instance.
    Each dict: { name, remote_path, date_str, rows_approx }
    Returns [] on any failure.
    """
    sftp_cfg = settings.get("sftp")
    if not sftp_cfg or not sftp_cfg.get("host"):
        return []
    instance_id  = settings.get("instance_id", "")
    remote_base  = sftp_cfg.get("remote_dir", "/").rstrip("/")
    remote_daily = remote_base + "/daily"
    try:
        transport, sftp = _sftp_connect(sftp_cfg)
        try:
            entries = sftp.listdir_attr(remote_daily)
            files = []
            for e in entries:
                name = e.filename
                if instance_id and instance_id not in name:
                    continue
                if not name.endswith("_scans.csv"):
                    continue
                # filename: YYYYMMDD_<instance_id>_scans.csv
                date_str = name[:8] if name[:8].isdigit() else "*"
                files.append({
                    "name":        name,
                    "remote_path": remote_daily + "/" + name,
                    "date_str":    date_str,
                    "size":        e.st_size,
                })
            files.sort(key=lambda f: f["date_str"], reverse=True)
            return files
        finally:
            sftp.close()
            transport.close()
    except Exception as e:
        log.error(f"sftp_list_daily_files failed: {e}")
        return []


def sftp_download_csv(settings, remote_path):
    """
    Download a remote CSV and return a list of row dicts.
    Returns [] on failure.
    """
    sftp_cfg = settings.get("sftp")
    if not sftp_cfg or not sftp_cfg.get("host"):
        return []
    try:
        transport, sftp = _sftp_connect(sftp_cfg)
        try:
            buf = io.BytesIO()
            sftp.getfo(remote_path, buf)
            buf.seek(0)
            reader = csv.DictReader(io.TextIOWrapper(buf, encoding="utf-8"))
            return list(reader)
        finally:
            sftp.close()
            transport.close()
    except Exception as e:
        log.error(f"sftp_download_csv({remote_path}) failed: {e}")
        return []


def run_hourly_sync(data, settings, wait=False):
    """
    Runs every sync interval and once immediately on login.

    1. For every unique date in scanner_data.json, builds/replaces
       <remote_dir>/daily/<date>_<instance_id>_scans.csv.
    2. Uploads any local backups/*.csv not yet on the server.

    Only one sync runs at a time. With wait=False a call made while another
    sync is in progress is skipped (returns None); wait=True blocks until the
    other sync finishes so manual sign-out backups are never lost.
    """
    if not _sync_lock.acquire(blocking=wait):
        log.info("run_hourly_sync - another sync is in progress, skipping")
        return None
    try:
        return _run_hourly_sync_locked(data, settings)
    finally:
        _sync_lock.release()


def _run_hourly_sync_locked(data, settings):
    sftp_cfg = settings.get("sftp")
    if not sftp_cfg or not sftp_cfg.get("host"):
        log.debug("run_hourly_sync - no SFTP config, skipping")
        return False

    instance_id    = settings.get("instance_id", "unknown")
    remote_base    = sftp_cfg.get("remote_dir", "/").rstrip("/")
    remote_daily   = remote_base + "/daily"
    remote_backups = remote_base + "/backups"

    try:
        transport, sftp = _sftp_connect(sftp_cfg)
    except Exception as e:
        log.error(f"run_hourly_sync - SFTP connect failed: {e}")
        return False

    try:
        ok = True
        _sftp_makedirs(sftp, remote_daily)
        _sftp_makedirs(sftp, remote_backups)

        # -- Daily CSVs --------------------------------------------------------
        scans = data.get("scans", [])
        dates = sorted({_scan_date(s) for s in scans})
        if not dates:
            log.info("run_hourly_sync - no scans to export")
        for date_str in dates:
            csv_text, count = build_daily_csv(scans, date_str)
            remote_path = f"{remote_daily}/{date_str}_{instance_id}_scans.csv"
            try:
                sftp.putfo(io.BytesIO(csv_text.encode("utf-8")), remote_path)
                log.info(f"Daily CSV -> {date_str}_{instance_id}_scans.csv  ({count} rows)")
            except Exception as e:
                log.error(f"Daily CSV upload failed ({date_str}): {e}")
                ok = False

        # -- Backup sync -------------------------------------------------------
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        try:
            on_server = set(sftp.listdir(remote_backups))
        except Exception as e:
            log.warning(f"Could not list remote backups: {e}")
            on_server = set()
            ok = False

        uploaded = 0
        for f in sorted(BACKUP_DIR.glob("*.csv")):
            if f.name not in on_server:
                try:
                    sftp.putfo(io.BytesIO(f.read_bytes()), f"{remote_backups}/{f.name}")
                    log.info(f"Backup synced - {f.name}")
                    uploaded += 1
                except Exception as e:
                    log.error(f"Backup sync failed ({f.name}): {e}")
                    ok = False
            else:
                log.debug(f"Backup already on server - {f.name}")

        log.info(f"run_hourly_sync done - {len(dates)} daily, {uploaded} backups uploaded")
        return ok

    finally:
        try:
            sftp.close()
            transport.close()
        except Exception:
            pass


def export_session_snapshot(data, settings, progress_cb=None):
    """
    Saves a point-in-time snapshot of all scans to backups/ and syncs to SFTP.
    scanner_data.json is NOT cleared.
    """
    sess      = data.get("session") or {}
    user_name = sess.get("user_name", "unknown").replace(" ", "_")
    stamp     = _now_gmt2().strftime("%Y%m%d_%H%M%S")
    filename  = f"{stamp}_{user_name}.csv"

    if progress_cb:
        progress_cb("Building session snapshot...")

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=DAILY_CSV_COLUMNS,
                            extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for scan in sorted(data.get("scans", []), key=lambda s: s.get("id", "")):
        row = {col: scan.get(col, "") for col in DAILY_CSV_COLUMNS}
        ds  = _scan_date(scan)
        row["date"] = ds[:4] + "-" + ds[4:6] + "-" + ds[6:]
        writer.writerow(row)
    csv_text = buf.getvalue()

    count = len(data.get("scans", []))
    log.info(f"Session snapshot - {count} scan(s) -> {filename}")

    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        (BACKUP_DIR / filename).write_text(csv_text, encoding="utf-8")
        log.info(f"Snapshot saved: {BACKUP_DIR / filename}")
    except Exception as e:
        log.error(f"Could not save local snapshot: {e}")

    sftp_cfg = settings.get("sftp")
    if sftp_cfg and sftp_cfg.get("host"):
        if progress_cb:
            progress_cb("Syncing to SFTP...")
        try:
            run_hourly_sync(data, settings, wait=True)
        except Exception as e:
            log.error(f"SFTP sync during sign-out failed: {e}")
    else:
        log.info("No SFTP config - skipping upload")


# -- User list -----------------------------------------------------------------
USERS_ENTITY_ID    = "3"
USERS_SET_NAME     = "Factory Line User - Org"
USERS_SETGROUP     = "Factory Line User"
USERS_PROPERTIES   = [["id", "view", "id"], "name", ["userForceLogin", "view", "token"], "allowShoeByShoeScanning", "allowBoxScanning"]
USERS_DIRECTION    = "child"

def fetch_users_from_api(api, settings):
    """
    Pull the live user list from the API and merge/overwrite settings["users"].
    Each remote user has: id, name, forcelogin (used as the login token).
    Returns True on success, False on failure (callers keep the cached list).
    """
    log.info("Fetching user list from API ...")
    try:
        result = api.get_related_entity_data(
            USERS_ENTITY_ID,
            USERS_SET_NAME,
            USERS_SETGROUP,
            USERS_PROPERTIES,
            USERS_DIRECTION,
        )
    except Exception as e:
        log.error(f"fetch_users_from_api exception: {e}")
        return False

    if not result:
        log.warning("fetch_users_from_api - API returned empty/false result, keeping cached list")
        return False

    # The API returns a dict keyed by entity-id; values are property dicts.
    # Normalise into a flat list regardless of whether it comes back as a
    # list or a dict.
    raw_users = result if isinstance(result, list) else list(result.values())

    users = []
    for u in raw_users:
        uid   = str(u.get("id")        or u.get("Id")        or "").strip()
        name  = str(u.get("name")      or u.get("Name")      or "").strip()
        token = str(u.get("token")or u.get("Token")or "").strip()
        if not uid or not name or not token:
            log.warning(f"Skipping incomplete user record from API: {u}")
            continue
        raw_sbss = u.get("allowShoeByShoeScanning", "")
        allow_sbss = str(raw_sbss).strip().lower() in ("1", "true", "yes")
        raw_box = str(u.get("allowBoxScanning", "") or "").strip()
        allow_box = str(raw_box).strip().lower() in ("1", "true", "yes")
        users.append({"id": uid, "name": name, "token": token, "allowShoeByShoeScanning": allow_sbss, "allowBoxScanning": allow_box})

    if not users:
        log.warning("fetch_users_from_api - no valid users parsed from API response")
        return False

    settings["users"] = users
    try:
        save_settings(settings)
        log.info(f"settings.json updated - {len(users)} user(s): {[u['name'] for u in users]}")
    except Exception as e:
        log.error(f"Could not write settings.json: {e}")
    return True


# -- Git helpers ---------------------------------------------------------------
def git_current_hash(short=True):
    """Return current HEAD commit hash, or None if git is unavailable."""
    if not GIT_AVAILABLE:
        return None
    try:
        args = [_GIT_EXE] + _GIT_SAFE + (["rev-parse", "--short=7", "HEAD"] if short else ["rev-parse", "HEAD"])
        result = subprocess.run(args, cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception as e:
        log.warning(f"git_current_hash failed: {e}")
    return None


def git_remote_hash():
    """Return the remote HEAD commit hash without mutating local refs.

    Tries a fast read-only ls-remote first; falls back to fetch + rev-parse.
    Returns None if git is unavailable or every method fails.
    """
    if not GIT_AVAILABLE:
        return None
    try:
        result = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["ls-remote", "origin", "HEAD"],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=8
        )
        if result.returncode == 0:
            token = (result.stdout or "").split()
            if token and len(token[0]) >= 7:
                return token[0].strip()
    except Exception as e:
        log.warning(f"git ls-remote failed: {e}")
    try:
        subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["fetch", "origin"],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=8
        )
    except Exception as e:
        log.warning(f"git fetch failed: {e}")
        return None
    for ref in ("origin/HEAD", "origin/master", "origin/main"):
        try:
            result = subprocess.run(
                [_GIT_EXE] + _GIT_SAFE + ["rev-parse", ref],
                cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=8
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except Exception as e:
            log.warning(f"git_remote_hash({ref}) failed: {e}")
    return None


def git_make_secrets_repo_managed():
    """Clear index flags so Git may overwrite the tracked secrets.json file.

    Older installs marked secrets.json as skip-worktree to preserve local
    credentials. secrets.json is now intentionally repo-managed, so every
    install must clear that flag before an update can replace the file.
    """
    if not GIT_AVAILABLE:
        return False, "git is not available on this machine"
    try:
        hidden = _hidden_subprocess_kwargs()

        tracked = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["ls-files", "--error-unmatch", "--", "secrets.json"],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=10, **hidden
        )
        if tracked.returncode != 0:
            return True, "secrets.json is not tracked in this checkout"

        for flag in ("--no-skip-worktree", "--no-assume-unchanged"):
            result = subprocess.run(
                [_GIT_EXE] + _GIT_SAFE + ["update-index", flag, "--", "secrets.json"],
                cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=10, **hidden
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "unknown git error").strip()
                return False, f"could not clear {flag} for secrets.json: {detail}"

        return True, "secrets.json is repo-managed"
    except subprocess.TimeoutExpired:
        return False, "git index update timed out"
    except Exception as e:
        return False, str(e)


def git_checkout_and_pull(commit_hash):
    """
    Fetch from origin and checkout the specified commit hash.
    Returns (success: bool, message: str)
    """
    if not GIT_AVAILABLE:
        return False, "git is not available on this machine"
    try:
        managed_ok, managed_msg = git_make_secrets_repo_managed()
        if not managed_ok:
            return False, f"secrets.json could not be made repo-managed: {managed_msg}"

        hidden = _hidden_subprocess_kwargs()
        log.info(f"git fetch origin")
        fetch = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["fetch", "origin"],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=30, **hidden
        )
        log.debug(f"fetch stdout: {fetch.stdout}  stderr: {fetch.stderr}")
        if fetch.returncode != 0:
            return False, f"git fetch failed: {fetch.stderr.strip()}"

        # secrets.json is distributed by the update. Validate the target blob
        # before checkout so a missing/invalid file cannot break every device.
        target_secrets = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["show", f"{commit_hash}:secrets.json"],
            cwd=SCRIPT_DIR, capture_output=True, timeout=10, **hidden
        )
        if target_secrets.returncode != 0:
            return False, f"target commit {commit_hash} does not contain secrets.json"
        try:
            parsed_secrets = json.loads(target_secrets.stdout.decode("utf-8-sig"))
        except Exception as e:
            return False, f"target commit {commit_hash} has invalid secrets.json: {e}"
        if not isinstance(parsed_secrets, dict):
            return False, f"target commit {commit_hash} secrets.json must contain a JSON object"

        # Local/runtime files are excluded from checkout - they belong to the
        # site, not the repo, and must never be overwritten by an update.
        # settings.json may still exist in older commit trees, so skip-worktree
        # keeps a rollback from clobbering the local app-owned config.
        #
        # secrets.json is intentionally NOT protected: it is repo-managed and
        # `git checkout -f` must overwrite it on every device.
        runtime_files = [
            "scanner_data.json", "settings.json",
            ".instance_id", "launcher.log", ".deps_installed",
            "support_agent.log", "support_agent_status.json", "scanner_app_status.json",
            "support_tray.log", ".support_agent.lock", ".support_tray.lock",
            "scanner_data.db", "scanner_data.db-wal", "scanner_data.db-shm",
            "scanner_sync.log", "scanner_sync_status.json",
            ".scanner_sync.lock", ".scanner_sync_cycle.lock",
        ]
        for f in runtime_files:
            skip = subprocess.run(
                [_GIT_EXE] + _GIT_SAFE + ["update-index", "--skip-worktree", f],
                cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=10, **hidden
            )
            log.debug(f"skip-worktree {f}: {skip.returncode}")

        log.info(f"git checkout {commit_hash}")
        checkout = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["checkout", "-f", commit_hash],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=15, **hidden
        )
        log.debug(f"checkout stdout: {checkout.stdout}  stderr: {checkout.stderr}")
        if checkout.returncode != 0:
            return False, f"git checkout failed: {checkout.stderr.strip()}"

        return True, f"Checked out {commit_hash}"
    except subprocess.TimeoutExpired:
        return False, "git operation timed out"
    except Exception as e:
        return False, str(e)


def sync_secrets_from_git(ref="HEAD"):
    """Restore the tracked secrets.json from a Git revision.

    secrets.json is repo-managed. A checkout can still leave a stale local copy
    (for example when an older app version set skip-worktree), so startup and
    update compare the working file with the committed blob and restore it.

    Returns (success: bool, message: str). Never logs secret values.
    """
    if not GIT_AVAILABLE:
        return False, "git is not available on this machine"
    hidden = _hidden_subprocess_kwargs()
    try:
        tracked = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["ls-files", "--error-unmatch", "--", "secrets.json"],
            cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=10, **hidden
        )
        if tracked.returncode != 0:
            return True, "secrets.json is not tracked in this checkout"

        blob = subprocess.run(
            [_GIT_EXE] + _GIT_SAFE + ["show", f"{ref}:secrets.json"],
            cwd=SCRIPT_DIR, capture_output=True, timeout=10, **hidden
        )
        if blob.returncode != 0:
            return True, f"{ref} does not contain secrets.json"

        raw = blob.stdout or b""
        try:
            committed = json.loads(raw.decode("utf-8-sig"))
        except Exception as e:
            log.error(f"Committed secrets.json is invalid JSON - not restoring: {e}")
            return False, f"committed secrets.json is invalid: {e}"
        if not isinstance(committed, dict):
            log.error("Committed secrets.json is not a JSON object - not restoring")
            return False, "committed secrets.json is not a JSON object"

        # Compare semantically so line-ending differences alone never cause a
        # rewrite. When a restore is needed, write the exact committed bytes.
        current = None
        try:
            if SECRETS_FILE.exists():
                current = json.loads(SECRETS_FILE.read_text(encoding="utf-8-sig"))
        except Exception:
            current = None
        if isinstance(current, dict) and current == committed:
            return True, "secrets.json matches the committed version"

        tmp = SECRETS_FILE.with_name(SECRETS_FILE.name + ".tmp")
        tmp.write_bytes(raw)
        try:
            if os.name != "nt":
                os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, SECRETS_FILE)
        log.info(f"secrets.json restored from {ref} (local copy differed)")
        return True, f"secrets.json restored from {ref}"
    except subprocess.TimeoutExpired:
        return False, "git operation timed out"
    except Exception as e:
        return False, str(e)


def install_requirements():
    """Install/refresh Python dependencies from requirements.txt after an update.

    Returns (success: bool, message: str). Never raises: the caller logs the
    result and still restarts, so a device cannot get stuck half-updated.
    """
    req = SCRIPT_DIR / "requirements.txt"
    if not req.exists():
        return True, "requirements.txt not found - skipped"

    exe = sys.executable
    # The GUI runs under pythonw.exe, which has no console; pip behaves better
    # with the sibling console interpreter when it exists.
    if os.name == "nt" and Path(exe).name.lower() == "pythonw.exe":
        console = Path(exe).with_name("python.exe")
        if console.exists():
            exe = str(console)

    cmd = [exe, "-m", "pip", "install", "-r", str(req),
           "--disable-pip-version-check", "--no-input"]
    log.info("Installing requirements after update")
    try:
        r = subprocess.run(
            cmd, cwd=SCRIPT_DIR, capture_output=True, text=True, timeout=600,
            **_hidden_subprocess_kwargs()
        )
    except subprocess.TimeoutExpired:
        log.error("pip install timed out after 600s")
        return False, "pip install timed out after 600s"
    except Exception as e:
        log.error(f"pip install could not run: {e}")
        return False, str(e)

    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-5:]
        detail = " | ".join(tail) if tail else "unknown pip error"
        log.error(f"pip install failed rc={r.returncode}: {detail}")
        return False, detail
    log.info("Requirements installed successfully")
    return True, "requirements installed"


def _requirement_distribution_names():
    """Return distribution names declared in requirements.txt (best effort)."""
    req = SCRIPT_DIR / "requirements.txt"
    if not req.exists():
        return []
    try:
        lines = req.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    names = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if m:
            names.append(m.group(1))
    return names


def ensure_requirements_installed():
    """Install requirements only when a declared distribution is missing.

    This runs on startup, so the first launch of newly updated code can repair
    dependencies that the previous version did not know about (for example a
    newly added tray dependency).
    """
    names = _requirement_distribution_names()
    if not names:
        return True, "no requirements to check"

    missing = []
    for name in names:
        try:
            importlib.metadata.distribution(name)
        except Exception:
            missing.append(name)

    if not missing:
        return True, "all requirements are installed"

    log.warning(f"Missing Python package(s): {', '.join(missing)} - installing requirements")
    return install_requirements()


def restart_app():
    """Restart the application - works on Windows, Linux, and macOS."""
    log.info("Restarting app...")
    # os.execv is not reliable on Windows; use subprocess + exit instead.
    if platform.system() == "Windows":
        subprocess.Popen([sys.executable] + sys.argv)
        sys.exit(0)
    else:
        os.execv(sys.executable, [sys.executable] + sys.argv)


def _bootstrap_support_agent_async(reason="startup"):
    """Install/start the support agent in the background (no UI blocking)."""
    def run():
        try:
            # The first launch after an update can be running code whose new
            # dependencies the old version never installed.
            deps_ok, deps_msg = ensure_requirements_installed()
            log.info(f"Support dependency check: {'OK' if deps_ok else 'failed'} - {deps_msg}")
            import support_bootstrap
            ok, msg = support_bootstrap.bootstrap_support_agent(reason=reason, logger=log)
            if ok:
                log.info(f"Support agent bootstrap OK ({reason}): {msg}")
            else:
                log.info(f"Support agent bootstrap skipped/failed ({reason}): {msg}")
        except Exception as e:
            log.warning(f"Support agent bootstrap error ({reason}): {e}")
    threading.Thread(target=run, daemon=True, name="support-agent-bootstrap").start()



# -- App -----------------------------------------------------------------------
class ScannerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        # Locks must exist before any startup helper touches shared state.
        self._data_lock = threading.RLock()     # protects scanner_data.json mutations
        self._sbss_lock = threading.RLock()     # protects the SBSS state below
        self.title("LABORA - Barcode Scanner")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.minsize(700, 520)
        self.after(0, lambda: self.state("zoomed"))

        self.settings          = None
        self.data              = load_data()
        self._clear_expired_pending_scans()
        self.api               = None
        self.user_status       = None
        self.user_status_label = None
        self.running           = True
        self._pending_user_switch = None   # user dict awaiting confirm barcode
        self._clear_mode = False                # CLEAR barcode mode active
        self._pending_clear_scan = None         # scan awaiting YES/NO removal
        self._sbss_queue = queue.Queue()        # serialises SBSS attempts (FIFO)
        self._sbss_scheduled = set()            # scan ids queued or currently being attempted
        self._sbss_terminal = set()             # scan ids already finished (ok/fail)
        self._sbss_state = {}                   # barcode -> cached entity/qty/count state
        self._sbss_barcode_locks = {}           # barcode -> lock used while resolving/reserving
        self._sbss_batch_done = set()           # entity ids whose finishing batch was completed

        self._import_buffer = ""   # accumulates keystrokes for global IMPORT catch
        self._login_barcode_buffer = ""   # accumulates keystrokes on login screen
        self._git_version_lbl = None           # "latest / update available" indicator label
        self._git_version_check_started = False  # only fetch once per app run
        self._git_version_text = "... checking"    # cached indicator text
        self._git_version_fg = GRAY_400         # cached indicator color
        self._debug_banner  = None # connectivity debug mode banner widget
        self._net_icon      = None # topbar connectivity icon label
        self._net_pill      = None # coloured frame around the icon
        self._net_online    = None # True / False / None (unknown)
        self._topbar        = None # topbar frame ref for bg flash
        self._clear_banner  = None # clear-mode warning banner widget
        self._clear_confirm_overlay = None  # clear-mode YES/NO confirmation overlay
        self._sync_in_progress = False  # guards manual RUN_DAILY barcode
        self._style()
        self._boot()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_retry_loop()
        self._start_connectivity_poll()
        self._start_sbss_worker()
        self._start_app_status_heartbeat()
        self.bind_all("<Key>", self._global_import_intercept)

    # -- Boot ------------------------------------------------------------------
    def _start_app_status_heartbeat(self):
        def beat():
            if not self.running:
                return
            _write_scanner_app_status(True, session=self.data.get("session"),
                                      settings=self.settings, data=self.data)
            self.after(30000, beat)
        self.after(500, beat)

    def _boot(self):
        log.info("App booting")
        # Older installs protected secrets.json with skip-worktree. Clear that
        # local index flag so normal Git operations and UPD_ updates treat the
        # committed file as authoritative.
        managed_ok, managed_msg = git_make_secrets_repo_managed()
        if managed_ok:
            log.info(managed_msg)
        else:
            log.warning(f"Could not make secrets.json repo-managed: {managed_msg}")
        # Repo-managed secrets: a stale local copy (e.g. preserved by an older
        # app version) is replaced by the committed one before settings load.
        secrets_ok, secrets_msg = sync_secrets_from_git()
        if secrets_ok:
            log.info(secrets_msg)
        else:
            log.warning(f"Could not restore secrets.json from git: {secrets_msg}")
        try:
            self.title(f"LABORA Barcode Scanner - {self._display_instance_id()}")
        except Exception:
            pass
        # Bootstrap the support supervisor before settings validation: a bad or
        # missing baseurl must not prevent unattended support from starting.
        _bootstrap_support_agent_async("startup")
        current = git_current_hash()
        if current:
            log.info(f"Running at commit: {current}")
        settings, err = load_settings()
        if err:
            self._show_settings_error(err)
            return
        self.settings = settings
        sess = self.data.get("session")
        if sess and sess.get("token"):
            log.info(f"Found stored session for '{sess.get('user_name')}', attempting restore")
            self._try_restore_session(sess)
        else:
            log.info("No stored session - showing login")
            self._show_login()

    # -- Styling ---------------------------------------------------------------
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".",
            background=BG, foreground=TEXT, font=FONT,
            bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
        s.configure("TFrame",         background=BG)
        s.configure("Surface.TFrame", background=SURFACE)
        s.configure("TLabel",         background=BG,      foreground=TEXT,     font=FONT)
        s.configure("Dim.TLabel",     background=BG,      foreground=TEXT_DIM, font=FONT_SM)
        s.configure("Surface.TLabel", background=SURFACE, foreground=TEXT,     font=FONT)
        s.configure("TEntry",
            fieldbackground=WHITE, foreground=TEXT,
            insertcolor=TEXT, bordercolor=BORDER,
            lightcolor=BORDER, darkcolor=BORDER,
            selectbackground=ACCENT_BG, selectforeground=TEXT,
            font=FONT)
        s.map("TEntry",
            bordercolor=[("focus", ACCENT)],
            lightcolor=[("focus", ACCENT)],
            darkcolor=[("focus", ACCENT)])
        s.configure("TCombobox",
            fieldbackground=WHITE, foreground=TEXT,
            selectbackground=ACCENT_BG, selectforeground=TEXT,
            bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
            arrowcolor=GRAY_600, font=FONT)
        s.map("TCombobox",
            fieldbackground=[("readonly", WHITE)],
            bordercolor=[("focus", ACCENT)],
            lightcolor=[("focus", ACCENT)])
        s.configure("Accent.TButton",
            background=ACCENT, foreground=WHITE,
            font=FONT_BOLD, borderwidth=0,
            focuscolor=ACCENT_DIM, relief="flat",
            padding=(14, 7))
        s.map("Accent.TButton",
            background=[("active", ACCENT_DIM), ("pressed", ACCENT_DIM)])
        s.configure("Ghost.TButton",
            background=BG, foreground=TEXT_DIM,
            font=FONT_SM, borderwidth=1,
            relief="flat", padding=(8, 4))
        s.map("Ghost.TButton",
            background=[("active", GRAY_50)],
            foreground=[("active", TEXT)])
        s.configure("Treeview",
            background=WHITE, foreground=TEXT,
            fieldbackground=WHITE, rowheight=30,
            font=FONT, borderwidth=0)
        s.configure("Treeview.Heading",
            background=GRAY_50, foreground=TEXT_DIM,
            font=FONT_SM, relief="flat", borderwidth=0)
        s.map("Treeview",
            background=[("selected", ACCENT_BG)],
            foreground=[("selected", TEXT)])
        s.configure("TSeparator", background=BORDER)
        s.configure("TScrollbar",
            background=GRAY_100, troughcolor=GRAY_50,
            bordercolor=BORDER, arrowcolor=GRAY_400,
            relief="flat")

    # -- Instance identity display ---------------------------------------------
    def _display_instance_id(self):
        """Instance id for support, available even when settings failed."""
        iid = (getattr(self, "settings", None) or {}).get("instance_id")
        if iid:
            return str(iid)
        try:
            if INSTANCE_FILE.exists():
                value = INSTANCE_FILE.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except Exception:
            pass
        return "unknown"

    def _copy_instance_id(self, value):
        try:
            self.clipboard_clear()
            self.clipboard_append(value)
            log.info(f"Instance id copied to clipboard: {value}")
        except Exception as e:
            log.warning(f"Could not copy instance id: {e}")

    def _instance_id_label(self, parent, bg, fg, prefix="ID"):
        """Small click-to-copy instance id label."""
        iid = self._display_instance_id()
        text = f"{prefix}: {iid}"
        lbl = tk.Label(parent, text=text, font=FONT_XS, bg=bg, fg=fg, cursor="hand2")

        def on_click(_event=None):
            self._copy_instance_id(iid)
            try:
                lbl.config(text=f"{text} (copied)")
                self.after(1200, lambda: lbl.winfo_exists() and lbl.config(text=text))
            except Exception:
                pass

        lbl.bind("<Button-1>", on_click)
        return lbl

    # -- Settings error --------------------------------------------------------
    def _show_settings_error(self, msg):
        self._clear()
        self.geometry("480x230")
        f = tk.Frame(self, bg=WHITE, padx=32, pady=28)
        f.pack(expand=True, fill="both", padx=24, pady=24)
        f.configure(highlightbackground=BORDER, highlightthickness=1)
        tk.Label(f, text="Configuration error", font=FONT_BOLD,
                 bg=WHITE, fg=DANGER).pack(anchor="w", pady=(0, 8))
        tk.Label(f, text=msg, font=FONT_SM, bg=WHITE, fg=TEXT_DIM,
                 wraplength=400, justify="left").pack(anchor="w", pady=(0, 12))
        tk.Label(f, text=f"Expected: {SETTINGS_FILE}\nsecrets:  {SECRETS_FILE}",
                 font=FONT_XS, bg=WHITE, fg=TEXT_MUTED, justify="left").pack(anchor="w")
        self._instance_id_label(f, bg=WHITE, fg=TEXT_MUTED, prefix="instance").pack(anchor="w")

    # -- Login view ------------------------------------------------------------
    def _show_login(self):
        self._clear()
        _write_scanner_app_status(True, session=self.data.get("session"),
                                  settings=self.settings, data=self.data)
        self.geometry("420x300")
        log.debug("Rendering login screen")

        outer = tk.Frame(self, bg=BG)
        outer.pack(expand=True, fill="both")
        tk.Frame(outer, bg=ACCENT, height=4).pack(fill="x")

        card = tk.Frame(outer, bg=WHITE, padx=36, pady=32)
        card.pack(expand=True, padx=32, pady=24)
        card.configure(highlightbackground=BORDER, highlightthickness=1)

        logo_row = tk.Frame(card, bg=WHITE)
        logo_row.pack(anchor="w", pady=(0, 20))
        tk.Label(logo_row, text="LABORA", font=(_UI_FONT, 16, "bold"),
                 bg=WHITE, fg=ACCENT).pack(side="left")
        tk.Label(logo_row, text=" - Barcode Scanner", font=(_UI_FONT, 13),
                 bg=WHITE, fg=GRAY_400).pack(side="left", pady=(2, 0))

        tk.Label(card, text="Select user", font=FONT_SM,
                 bg=WHITE, fg=TEXT_DIM).pack(anchor="w")

        self._user_var    = tk.StringVar()
        self._login_combo = ttk.Combobox(card, textvariable=self._user_var,
                                         values=[], state="disabled", width=32)
        self._login_combo.pack(fill="x", pady=(4, 18))

        self._login_err = tk.Label(card, text="Loading users...", font=FONT_SM,
                                   bg=WHITE, fg=TEXT_DIM)
        self._login_err.pack(anchor="w", pady=(0, 8))

        self._login_btn = ttk.Button(card, text="Sign in", style="Accent.TButton",
                                     command=self._do_login, state="disabled")
        self._login_btn.pack(fill="x")

        self._instance_id_label(card, bg=WHITE, fg=TEXT_MUTED,
                                prefix="Instance").pack(anchor="w", pady=(12, 0))

        self._login_barcode_buffer = ""
        self.bind_all("<Key>", self._global_login_intercept)
        for sequence in ("<Return>", "<KP_Enter>"):
            self.bind(sequence, lambda e: self._do_login())

        # Populate immediately if users are cached, otherwise fetch in background;
        # always refresh from the API afterward so the user list stays accurate.
        if self.settings.get("users"):
            self._populate_login_combo()
        threading.Thread(target=self._fetch_users_for_login, daemon=True).start()

        self._login_combo.bind("<<ComboboxSelected>>",
                               lambda e: self._login_btn.config(
                                   state="normal" if self._user_var.get() else "disabled"))

    def _fetch_users_for_login(self):
        """Background fetch used when no users are cached (e.g. first run or sign-out)."""
        log.info("Login screen: fetching users before showing combo")
        try:
            seed_token = ""
            for u in (self.settings.get("users") or []):
                if u.get("token"):
                    seed_token = u["token"]
                    break
            tmp_api = UniAPI(self.settings["baseurl"], token=seed_token)
            fetch_users_from_api(tmp_api, self.settings)
        except Exception as e:
            log.error(f"_fetch_users_for_login failed: {e}")
        self.after(0, self._populate_login_combo)

    def _populate_login_combo(self):
        """Fill / refresh the login combo with whatever is now in settings['users']."""
        user_names = [u["name"] for u in self.settings.get("users", [])]
        if not user_names:
            log.warning("No users available for login combo")
            self._login_err.config(
                text="Could not load users. Check network / settings.json.", fg=DANGER)
            return
        last = (self.data.get("session") or {}).get("user_name", "")
        self._user_var.set(last if last in user_names else "")
        self._login_combo.config(values=user_names, state="readonly")
        self._login_btn.config(state="normal" if self._user_var.get() else "disabled")
        self._login_err.config(text="", fg=DANGER)
        self._login_combo.focus()
        log.debug(f"Login combo populated with {len(user_names)} user(s)")

    def _global_login_intercept(self, event):
        if not event.char or not event.char.isprintable():
            if event.keysym in ("Return", "KP_Enter"):
                raw = self._login_barcode_buffer
                self._login_barcode_buffer = ""
                if raw.upper() == "IMPORT":
                    self._open_import_screen()
                    return "break"
                if raw.upper().startswith("USR_"):
                    user_id = raw[4:]
                    self._login_err.config(text="Refreshing users...", fg=TEXT_DIM)
                    threading.Thread(target=self._login_by_badge, args=(user_id,), daemon=True).start()
                    return "break"
                if self._user_var.get():
                    self._do_login()
                else:
                    self._login_err.config(text="Select a user or scan a badge.", fg=DANGER)
                return "break"
            return
        self._login_barcode_buffer += event.char
        if len(self._login_barcode_buffer) > 64:
            self._login_barcode_buffer = self._login_barcode_buffer[-64:]
        return

    def _login_by_badge(self, user_id):
        try:
            seed_token = ""
            for u in (self.settings.get("users") or []):
                if u.get("token"):
                    seed_token = u["token"]
                    break
            tmp_api = UniAPI(self.settings["baseurl"], token=seed_token)
            fetch_users_from_api(tmp_api, self.settings)
        except Exception as e:
            log.warning(f"_login_by_badge refresh failed: {e}")
        user = next((u for u in (self.settings.get("users") or [])
                     if str(u.get("id", "")) == user_id), None)
        if not user:
            self.after(0, lambda: self._login_err.config(
                text=f"Unknown user ID: {user_id}", fg=DANGER))
            return
        def finish():
            self._user_var.set(user["name"])
            names = [u["name"] for u in (self.settings.get("users") or [])]
            self._login_combo.config(values=names, state="readonly")
            self._login_btn.config(state="normal")
            self._do_login()
        self.after(0, finish)

    def _do_login(self):
        name = self._user_var.get()
        if not name:
            self._login_err.config(text="Select a user or scan a badge.", fg=DANGER)
            return
        user = next((u for u in self.settings["users"] if u["name"] == name), None)
        if not user:
            log.warning(f"User '{name}' not found in settings")
            self._login_err.config(text="User not found in settings.")
            return

        log.info(f"Login attempt for user '{name}'")
        self._login_err.config(text="Signing in...", fg=TEXT_DIM)
        self.update()

        def attempt():
            try:
                api = UniAPI(self.settings["baseurl"], token=user["token"])
                log.debug(f"Calling flogin for '{name}' - baseurl={self.settings['baseurl']}")
                detail = api.flogin(user["token"])
                if detail:
                    log.info(f"flogin succeeded - entityID={api.entityID}  token={api.token[:12]}...")
                    self.api = api
                    fetch_users_from_api(api, self.settings)
                    props = api.get_entity_property(api.entityID, [
                        "PhaseToEnter",
                        ["PhaseToEnter", "view", "PhaseToEnterName"]
                    ])
                    log.debug(f"get_entity_property response: {props}")
                    status       = (props or {}).get("PhaseToEnter")
                    status_label = (props or {}).get("PhaseToEnterName") or status
                    log.info(f"User PhaseToEnter = '{status}'  label = '{status_label}'")
                    self.after(0, lambda: self._on_login_success(name, detail, status, status_label))
                else:
                    log.error(f"flogin failed for user '{name}'")
                    self.after(0, lambda: self._login_err.config(
                        text="Login failed. Check the token in settings.json.", fg=DANGER))
            except Exception as e:
                log.error(f"Login thread crashed for '{name}': {e}")
                self.after(0, lambda: self._login_err.config(
                    text=f"Login error: {e}", fg=DANGER))

        threading.Thread(target=attempt, daemon=True).start()

    def _on_login_success(self, user_name, detail, status, status_label=None):
        self.user_status       = status
        self.user_status_label = status_label or status
        self.data["session"] = {
            "user_name":    user_name,
            "token":        self.api.token,
            "entity_id":    self.api.entityID,
            "status":       status,
            "status_label": self.user_status_label,
        }
        save_data(self.data)
        _write_scanner_app_status(True, session=self.data.get("session"),
                                  settings=self.settings, data=self.data)
        log.info(f"Session saved for '{user_name}' (status='{status}'  label='{self.user_status_label}')")
        self._show_main()
        self._start_sync_loop()
        # Kick any pending scans from a previous session immediately
        threading.Thread(target=self._flush_pending_scans, daemon=True).start()

    # -- Session restore -------------------------------------------------------
    def _try_restore_session(self, sess):
        self._clear()
        self.geometry("400x160")
        f = tk.Frame(self, bg=BG)
        f.pack(expand=True)
        tk.Frame(self, bg=ACCENT, height=4).place(x=0, y=0, relwidth=1)
        tk.Label(f, text=f"Signing in as {sess.get('user_name', 'user')}...",
                 font=FONT, bg=BG, fg=TEXT_DIM).pack(pady=(24, 0))

        def attempt():
            user_name = sess.get("user_name", "")
            user = next((u for u in self.settings["users"] if u["name"] == user_name), None)
            token = user["token"] if user else sess.get("token", "")
            log.info(f"Restoring session for '{user_name}' - using token from settings.json")

            try:
                api = UniAPI(self.settings["baseurl"], token=token)
                detail = api.flogin(token)
                if detail:
                    log.info(f"Session restored - entityID={api.entityID}")
                    self.api = api
                    fetch_users_from_api(api, self.settings)
                    props = api.get_entity_property(api.entityID, [
                        "PhaseToEnter",
                        ["PhaseToEnter", "view", "PhaseToEnterName"]
                    ])
                    log.debug(f"get_entity_property response: {props}")
                    status       = (props or {}).get("PhaseToEnter")
                    status_label = (props or {}).get("PhaseToEnterName") or status
                    log.info(f"PhaseToEnter = '{status}'  label = '{status_label}'")
                    self.user_status       = status
                    self.user_status_label = status_label
                    self.data["session"].update({
                        "token":        api.token,
                        "entity_id":    api.entityID,
                        "status":       status,
                        "status_label": status_label,
                    })
                    save_data(self.data)
                    def finish_restore():
                        self._show_main()
                        self._start_sync_loop()
                        threading.Thread(target=self._flush_pending_scans,
                                         daemon=True).start()
                    self.after(0, finish_restore)
                else:
                    log.warning("Session restore failed - returning to login")
                    self.data["session"] = None
                    save_data(self.data)
                    self.after(0, self._show_login)
            except Exception as e:
                log.error(f"Session restore thread crashed for '{user_name}': {e}")
                self.after(0, self._show_login)

        threading.Thread(target=attempt, daemon=True).start()

    # -- Main view -------------------------------------------------------------
    def _show_main(self):
        self._clear()
        _write_scanner_app_status(True, session=self.data.get("session"),
                                  settings=self.settings, data=self.data)
        self.geometry("820x620")
        self.unbind("<Return>")
        log.debug("Rendering main scanner screen")

        sess           = self.data.get("session") or {}
        user_name      = sess.get("user_name", "User")
        status_display = self.user_status_label or self.user_status or "-"

        # -- Top red bar -------------------------------------------------------
        topbar = tk.Frame(self, bg=ACCENT, padx=16, pady=0)
        topbar.pack(fill="x")
        tk.Label(topbar, text="LABORA", font=(_UI_FONT, 11, "bold"),
                 bg=ACCENT, fg=WHITE).pack(side="left", pady=8)
        tk.Label(topbar, text=" - Barcode Scanner", font=(_UI_FONT, 10),
                 bg=ACCENT, fg="#f0a0a0").pack(side="left", pady=8)

        # Show current commit hash in topbar
        current_hash = git_current_hash()
        if current_hash:
            tk.Label(topbar, text=f"v{current_hash}", font=FONT_XS,
                     bg=ACCENT, fg="#f0a0a0").pack(side="left", padx=(12, 0), pady=9)
            self._git_version_lbl = tk.Label(topbar, text=self._git_version_text, font=FONT_XS,
                                            bg=ACCENT, fg=self._git_version_fg)
            self._git_version_lbl.pack(side="left", padx=(6, 0), pady=9)
            if not self._git_version_check_started:
                self._git_version_check_started = True
                threading.Thread(target=self._check_git_version_latest, daemon=True).start()

        # Instance id: support needs it to map a machine to its records.
        self._instance_id_label(topbar, bg=ACCENT, fg="#f0a0a0").pack(
            side="left", padx=(12, 0), pady=9)

        right_top = tk.Frame(topbar, bg=ACCENT)
        right_top.pack(side="right")

        # Connectivity pill - updated by the background poll loop.
        # _net_pill_frame holds a coloured bg; _net_icon is the label inside it.
        net_text, pill_bg, pill_fg = self._net_icon_state()
        self._net_pill = tk.Frame(right_top, bg=pill_bg, padx=8, pady=2)
        self._net_pill.pack(side="left", padx=(0, 10), pady=6)
        self._net_icon = tk.Label(self._net_pill, text=net_text,
                                  font=FONT_BOLD, bg=pill_bg, fg=pill_fg)
        self._net_icon.pack()

        # Keep a ref to topbar so we can flash its bg when offline
        self._topbar = topbar

        tk.Label(right_top, text=user_name, font=FONT_SM,
                 bg=ACCENT, fg="#fcdede").pack(side="left", padx=(0, 8), pady=8)
        ttk.Button(right_top, text="Sign out", style="Ghost.TButton",
                   command=self._sign_out).pack(side="left", pady=4)

        # -- Status pill bar ---------------------------------------------------
        status_bar = tk.Frame(self, bg=ACCENT_BG, padx=16, pady=8)
        status_bar.pack(fill="x")
        status_bar.configure(highlightbackground=BORDER, highlightthickness=1)
        tk.Label(status_bar, text="Scanning into phase:",
                 font=FONT_SM, bg=ACCENT_BG, fg=TEXT_DIM).pack(side="left")
        tk.Label(status_bar, text=f"  {status_display}  ",
                 font=FONT_BOLD, bg=ACCENT, fg=WHITE,
                 padx=8, pady=3).pack(side="left", padx=8)
        self._pending_lbl = tk.Label(status_bar, text="",
                                     font=FONT_SM, bg=ACCENT_BG, fg=WARNING)
        self._pending_lbl.pack(side="right")

        # -- Scan input --------------------------------------------------------
        scan_frame = tk.Frame(self, bg=BG, padx=20, pady=16)
        scan_frame.pack(fill="x")
        tk.Label(scan_frame, text="Scan barcode", font=FONT_BOLD,
                 bg=BG, fg=TEXT).pack(anchor="w", pady=(0, 6))
        input_row = tk.Frame(scan_frame, bg=BG)
        input_row.pack(fill="x")
        self._scan_var   = tk.StringVar()
        self._scan_entry = ttk.Entry(input_row, textvariable=self._scan_var,
                                     font=FONT_MONO, width=38)
        self._scan_entry.pack(side="left", fill="x", expand=True, ipady=5)
        self._scan_entry.focus()
        ttk.Button(input_row, text="Submit", style="Accent.TButton",
                   command=self._submit_scan).pack(side="left", padx=(10, 0))
        self._scan_msg = tk.Label(scan_frame, text="", font=FONT_SM,
                                  bg=BG, fg=TEXT_DIM)
        self._scan_msg.pack(anchor="w", pady=(6, 0))
        for sequence in ("<Return>", "<KP_Enter>"):
            self.bind(sequence, lambda e: self._submit_scan())
        self.bind_all("<Key>", self._global_keypress)

        # -- Divider -----------------------------------------------------------
        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=20)

        # -- Log header --------------------------------------------------------
        log_bar = tk.Frame(self, bg=BG, padx=20, pady=10)
        log_bar.pack(fill="x")
        tk.Label(log_bar, text="Scan log", font=FONT_BOLD,
                 bg=BG, fg=TEXT).pack(side="left")

        # -- Log table ---------------------------------------------------------
        cols      = ("time", "batch_id", "shoe", "size", "qty", "result")
        container = tk.Frame(self, bg=BG, padx=20)
        container.pack(fill="both", expand=True, pady=(0, 20))

        self._tree = ttk.Treeview(container, columns=cols,
                                  show="headings", selectmode="none")
        self._tree.heading("time",     text="Time")
        self._tree.heading("batch_id", text="Batch ID")
        self._tree.heading("shoe",     text="Shoe")
        self._tree.heading("size",     text="Size")
        self._tree.heading("qty",      text="QTY")
        self._tree.heading("result",   text="")
        self._tree.column("time",     width=75,  anchor="w", stretch=False)
        self._tree.column("batch_id", width=130, anchor="w", stretch=False)
        self._tree.column("shoe",     width=260, anchor="w")
        self._tree.column("size",     width=80,  anchor="w", stretch=False)
        self._tree.column("qty",      width=60,  anchor="center", stretch=False)
        self._tree.column("result",   width=40,  anchor="center", stretch=False)

        sb = ttk.Scrollbar(container, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self._tree.tag_configure("ok",      foreground=SUCCESS)
        self._tree.tag_configure("pending", foreground=WARNING)
        self._tree.tag_configure("fail",    foreground=DANGER)
        self._tree.tag_configure("update",  foreground=ACCENT)

        self._load_log()

        # Re-inject the debug banner if connectivity simulation is still active
        if DEBUG_CONNECTIVITY:
            self._show_debug_banner()
        # Re-inject the clear-mode banner if clear mode is still active
        if self._clear_mode:
            self._show_clear_banner()

    # -- Log helpers -----------------------------------------------------------
    RESULT_ICONS = {
        "ok":      "OK",
        "pending": "???",
        "fail":    "??-",
    }

    def _row_values(self, scan):
        icon = self.RESULT_ICONS.get(scan.get("result", "pending"), "???")
        return (
            scan["time"],
            scan.get("batch_id", scan.get("id", "")),
            scan.get("shoe", ""),
            scan.get("size", ""),
            scan.get("qty",  ""),
            icon,
        )

    def _load_log(self):
        pending_count = sum(1 for s in self.data.get("scans", []) if s.get("result") == "pending")
        log.debug(f"Loading scan log - {len(self.data.get('scans', []))} total, {pending_count} pending")
        for scan in reversed(self.data.get("scans", [])):
            self._insert_row(scan, prepend=False)
        # Also show update events in the log
        for upd in reversed(self.data.get("updates", [])):
            self._insert_update_row(upd, prepend=False)
        self._refresh_pending_label()

    def _insert_row(self, scan, prepend=True):
        tag = scan.get("result", "pending")
        if self._tree.exists(scan["id"]):
            self._tree.item(scan["id"], values=self._row_values(scan), tags=(tag,))
            return
        pos = 0 if prepend else "end"
        try:
            self._tree.insert("", pos, iid=scan["id"],
                              values=self._row_values(scan), tags=(tag,))
        except Exception:
            log.warning(f"Could not insert tree row for {scan['id']}")

    def _insert_update_row(self, upd, prepend=True):
        if self._tree.exists(upd["id"]):
            return
        pos = 0 if prepend else "end"
        icon = "OK" if upd.get("result") == "ok" else "??-"
        try:
            self._tree.insert("", pos, iid=upd["id"],
                              values=(upd["time"], upd["barcode"], "- App update -",
                                      upd.get("commit", ""), "", icon),
                              tags=("update",))
        except Exception:
            log.warning(f"Could not insert update row for {upd['id']}")

    def _update_row(self, scan):
        tag = scan.get("result", "pending")
        try:
            self._tree.item(scan["id"], values=self._row_values(scan), tags=(tag,))
        except Exception:
            pass

    def _refresh_pending_label(self):
        with self._data_lock:
            n = sum(1 for s in self.data.get("scans", []) if s.get("result") == "pending")
        self._pending_lbl.config(text=f"??? {n} pending retry" if n else "")

    # -- Global key capture ----------------------------------------------------
    def _global_keypress(self, event):
        if event.widget is self._scan_entry:
            return
        if event.keysym in ("Return", "KP_Enter"):
            self._submit_scan()
            return
        if event.char and event.char.isprintable() and not event.state & 0x4:
            current = self._scan_var.get()
            self._scan_var.set(current + event.char)
            self._scan_entry.focus()
            self._scan_entry.icursor(tk.END)

    # -- Scan dispatch ---------------------------------------------------------
    BARCODE_RE  = re.compile(r"^BAT_\d+$",         re.IGNORECASE)
    BOX_RE      = re.compile(r"^BOX_\d+$",         re.IGNORECASE)
    UPDATE_RE = re.compile(r"^UPD_[0-9a-f]{7,12}$", re.IGNORECASE)
    USER_RE     = re.compile(r"^USR_\d+$",          re.IGNORECASE)
    CONFIRM_RE  = re.compile(r"^YES$",       re.IGNORECASE)
    CANCEL_RE   = re.compile(r"^NO$",        re.IGNORECASE)
    SEL_RE      = re.compile(r"^SEL_(\d+)$",        re.IGNORECASE)
    CLEAR_RE    = re.compile(r"^CLEAR$",             re.IGNORECASE)
    CLR_PENDING_RE = re.compile(r"^CLR_PENDING$",     re.IGNORECASE)

    def _submit_scan(self):
        raw = self._scan_var.get().strip()
        if not raw:
            return
        self._scan_var.set("")
        self._scan_entry.focus()

        if DEBUG_CON_RE.match(raw):
            self._toggle_debug_connectivity()
        elif raw.upper() == "IMPORT":
            self._open_import_screen()
        elif self.CLEAR_RE.match(raw):
            self._toggle_clear_mode()
        elif self.CLR_PENDING_RE.match(raw):
            self._clear_pending_scans()
        elif RUN_DAILY_RE.match(raw):
            self._handle_run_daily_barcode()
        elif self.UPDATE_RE.match(raw):
            self._handle_update_barcode(raw)
        elif self.USER_RE.match(raw):
            self._handle_user_barcode(raw)
        elif self.CONFIRM_RE.match(raw):
            if self._pending_clear_scan:
                self._handle_clear_confirm()
            else:
                self._handle_user_confirm()
        elif self.CANCEL_RE.match(raw):
            if self._pending_clear_scan:
                self._dismiss_clear_confirm_overlay()
                self._scan_msg.config(
                    text="Removal cancelled.", fg=TEXT_DIM)
            else:
                self._handle_user_cancel()
        elif self.SEL_RE.match(raw):
            m = self.SEL_RE.match(raw)
            self._import_select(int(m.group(1)))
        elif self._clear_mode and self._is_scan_barcode(raw):
            self._handle_clear_barcode(raw)
        elif self.BARCODE_RE.match(raw):
            self._handle_batch_barcode(raw)
        elif self.BOX_RE.match(raw):
            if self._user_allows_box_scanning():
                self._handle_box_barcode(raw)
            else:
                log.warning(f"Box scan rejected - user lacks allowBoxScanning: '{raw}'")
                self._scan_msg.config(
                    text="You do not have box scanning permission.", fg=DANGER)
        elif NUMERIC_RE.match(raw) and self._user_allows_sbss():
            self._handle_sbss_barcode(raw)
        else:
            log.warning(f"Unrecognised barcode rejected: '{raw}'")
            self._scan_msg.config(
                text=f"Invalid barcode: {raw}", fg=DANGER)

    # -- Manual daily sync barcode ------------------------------------------------
    def _handle_run_daily_barcode(self):
        if self._sync_in_progress:
            log.info("RUN_DAILY sync ignored - sync already in progress")
            self._scan_msg.config(text="Data sync already running...", fg=WARNING)
            return

        config, error = scanner_sync.load_config()
        if config is None:
            log.warning(f"RUN_DAILY rejected - {error}")
            self._scan_msg.config(text=f"Data sync unavailable: {error}", fg=DANGER)
            return

        log.info("RUN_DAILY barcode scanned - starting manual data sync/export")
        self._sync_in_progress = True
        self._scan_msg.config(text="Running data sync and export...", fg=WARNING)

        def do_sync():
            try:
                success = scanner_sync.run_once()

                def finish(ok=success):
                    self._sync_in_progress = False
                    if ok:
                        self._scan_msg.config(text="Data sync/export complete", fg=SUCCESS)
                    else:
                        self._scan_msg.config(text="Data sync/export failed - check scanner_sync.log", fg=DANGER)
                self.after(0, finish)
            except Exception as e:
                log.error(f"Manual data sync failed: {e}")

                def finish_err():
                    self._sync_in_progress = False
                    self._scan_msg.config(text=f"Data sync error: {e}", fg=DANGER)
                self.after(0, finish_err)

        threading.Thread(target=do_sync, daemon=True).start()

    # -- Update barcode handling ---------------------------------------------------
    def _handle_update_barcode(self, raw):
        normalised = raw.upper()

        # Duplicate check against stored updates - only a successful (ok)
        # update blocks re-scanning; failed/pending attempts may be retried.
        already = next(
            (u for u in self.data.get("updates", [])
             if u.get("barcode", "").upper() == normalised
             and u.get("result") == "ok"),
            None
        )
        if already:
            log.warning(f"Update barcode already used: '{raw}' at {already['time']}")
            self._scan_msg.config(
                text=f"Update barcode already used (scanned at {already['time']})", fg=WARNING)
            return

        commit_hash = raw[4:].lower()  # strip UPD_
        log.info(f"Update barcode scanned - commit={commit_hash}")
        self._scan_msg.config(text=f"Updating to {commit_hash}...", fg=WARNING)

        # Record the attempt immediately
        upd = {
            "id":      f"UPD-{_now_gmt2().strftime('%Y%m%d%H%M%S%f')}",
            "time":    _now_gmt2().strftime("%H:%M:%S"),
            "barcode": raw,
            "commit":  commit_hash,
            "result":  "pending",
        }
        self.data.setdefault("updates", []).append(upd)
        save_data(self.data)
        self._insert_update_row(upd, prepend=True)

        def do_update():
            success, msg = git_checkout_and_pull(commit_hash)
            deps_msg = ""
            secrets_msg = ""
            bootstrap_msg = ""
            if success:
                secrets_ok, secrets_detail = sync_secrets_from_git()
                secrets_msg = f" Secrets: {'OK' if secrets_ok else 'FAILED'} - {secrets_detail}"
                deps_ok, deps_detail = install_requirements()
                deps_msg = f" Dependencies: {'OK' if deps_ok else 'FAILED'} - {deps_detail}"
                try:
                    import support_bootstrap
                    boot_ok, boot_msg = support_bootstrap.bootstrap_support_agent(
                        reason=f"update-{commit_hash}", logger=log)
                    bootstrap_msg = f" Support agent: {'OK' if boot_ok else 'skipped/failed'} - {boot_msg}"
                except Exception as e:
                    log.warning(f"Support agent bootstrap after update failed: {e}")
                    bootstrap_msg = f" Support agent: failed - {e}"
            upd["result"] = "ok" if success else "fail"
            self._persist_update(upd)
            if success:
                log.info(f"Update succeeded: {msg} - restarting{secrets_msg}{deps_msg}{bootstrap_msg}")
                self.after(0, lambda sm=secrets_msg, dm=deps_msg, bm=bootstrap_msg:
                           self._scan_msg.config(
                               text=f"Updated to {commit_hash} - restarting...{sm}{dm}{bm}",
                               fg=SUCCESS))
                self.after(1500, restart_app)
            else:
                log.error(f"Update failed: {msg}")
                self.after(0, lambda: self._scan_msg.config(
                    text=f"Update failed: {msg}", fg=DANGER))
            self.after(0, lambda u=upd: self._update_update_row(u))

        threading.Thread(target=do_update, daemon=True).start()

    def _persist_update(self, upd):
        for i, u in enumerate(self.data.get("updates", [])):
            if u["id"] == upd["id"]:
                self.data["updates"][i] = upd
                break
        save_data(self.data)

    def _update_update_row(self, upd):
        icon = "OK" if upd.get("result") == "ok" else "??-"
        tag  = "ok" if upd.get("result") == "ok" else "fail"
        try:
            self._tree.item(upd["id"],
                values=(upd["time"], upd["barcode"], "- App update -",
                        upd.get("commit", ""), "", icon),
                tags=(tag,))
        except Exception:
            pass

    # -- Batch barcode handling ------------------------------------------------
    def _handle_batch_barcode(self, raw):
        normalised = raw.upper()

        current_user = (self.data.get("session") or {}).get("user_name", "")
        already = next(
            (s for s in self.data.get("scans", [])
             if s.get("batch_id", "").upper() == normalised
             and s.get("user_name") == current_user),
            None
        )
        if already:
            log.warning(f"Duplicate batch barcode rejected: '{raw}' already scanned at {already['time']}")
            self._scan_msg.config(
                text=f"Already scanned: {raw}  (scanned at {already['time']})", fg=WARNING)
            return

        if not self.user_status:
            log.warning("Scan attempted but user has no PhaseToEnter value")
            self._scan_msg.config(
                text="No PhaseToEnter value on your account.", fg=DANGER)
            return

        entity_id    = normalised[4:].lstrip("0") or "0"
        status_label = self.user_status_label or self.user_status
        log.debug(f"Batch barcode '{raw}' -> entity_id='{entity_id}'")

        now  = _now_gmt2()
        scan = {
            "id":           f"{now.strftime('%Y%m%d%H%M%S%f')}-{entity_id}",
            "date":         now.strftime("%Y-%m-%d"),
            "time":         now.strftime("%H:%M:%S"),
            "user_name":    (self.data.get("session") or {}).get("user_name", ""),
            "batch_id":     raw,
            "entity_id":    entity_id,
            "status_label": status_label,
            "status_value": self.user_status,
            "shoe":         "...",
            "size":         "...",
            "qty":          "...",
            "result":       "pending",
            "attempts":     0,
        }

        log.info(f"Scan queued - batch={raw}  entity={entity_id}  phase={self.user_status}  label={status_label}")
        self.data.setdefault("scans", []).append(scan)
        save_data(self.data)
        self._insert_row(scan, prepend=True)
        self._refresh_pending_label()
        self._scan_msg.config(text=f"Queued: {raw}", fg=TEXT_DIM)

        threading.Thread(target=self._process_scan, args=(scan,), daemon=True).start()

    def _process_scan(self, scan):
        try:
            self._process_scan_impl(scan)
        except Exception as e:
            log.error(f"Scan worker crashed for entity={scan.get('entity_id')}: {e}")
            scan["result"] = "pending"
            self._persist_scan(scan)
            self.after(0, lambda s=scan: self._update_row(s))
            self.after(0, self._refresh_pending_label)
            self.after(0, lambda: self._scan_msg.config(
                text=f"Scan error, will retry: {scan.get('batch_id')}", fg=DANGER))

    def _process_scan_impl(self, scan):
        entity_id = scan["entity_id"]

        log.debug(f"Verifying entity exists: entity_id={entity_id}")
        exists_check = self.api.get_entity_property(entity_id, [["id", "view", "id"]])
        log.debug(f"Entity existence check response: {exists_check}")
        if exists_check is None or exists_check is False:
            log.warning(f"Entity check inconclusive (offline?) for entity_id={entity_id} - proceeding anyway")
        elif not exists_check.get("id"):
            log.error(f"Entity not found on system: entity_id={entity_id}")
            scan["result"] = "fail"
            scan["shoe"] = scan["size"] = scan["qty"] = "-"
            self._persist_scan(scan)
            self.after(0, lambda s=scan: self._update_row(s))
            self.after(0, self._refresh_pending_label)
            self.after(0, lambda: self._scan_msg.config(
                text=f"Entity not found: {scan['batch_id']}", fg=DANGER))
            return
        else:
            log.info(f"Entity confirmed - id={exists_check['id']}")

        log.debug(f"Fetching shoe info for entity={entity_id}")
        props = self.api.get_entity_property(entity_id, [
            ["BatchSuborderShoe", "view"],
            ["BatchSuborderSize", "view"],
            ["BatchQty", "view"],
        ])
        log.debug(f"Shoe info response: {props}")
        if props:
            scan["shoe"] = props.get("BatchSuborderShoe") or "-"
            scan["size"] = props.get("BatchSuborderSize") or "-"
            scan["qty"]  = props.get("BatchQty")          or "-"
            log.info(f"Shoe info - shoe='{scan['shoe']}'  size='{scan['size']}'  qty='{scan['qty']}'")
        else:
            scan["shoe"] = scan["size"] = scan["qty"] = "-"
            log.warning(f"Could not fetch shoe info for entity={entity_id}")

        self.after(0, lambda s=scan: self._update_row(s))
        self._push_scan(scan)

    def _populate_scan_details(self, scan):
        """Fetch shoe/size/qty for a batch scan if they are still placeholders
        (e.g. queued or failed while offline). Box and SBSS manage their own."""
        if scan.get("type") in ("sbss", "box"):
            return
        if not scan.get("entity_id"):
            return
        missing = any(scan.get(k) in ("...", "-", "", None)
                      for k in ("shoe", "size", "qty"))
        if not missing:
            return
        props = self.api.get_entity_property(scan["entity_id"], [
            ["BatchSuborderShoe", "view"],
            ["BatchSuborderSize", "view"],
            ["BatchQty", "view"],
        ])
        if props:
            scan["shoe"] = props.get("BatchSuborderShoe") or "-"
            scan["size"] = props.get("BatchSuborderSize") or "-"
            scan["qty"]  = props.get("BatchQty")          or "-"
            log.info(f"Populated details on retry - shoe='{scan['shoe']}' "
                     f"size='{scan['size']}' qty='{scan['qty']}'")
        else:
            log.debug(f"Details fetch failed during retry for entity={scan['entity_id']}")

    def _push_scan(self, scan):
        scan["attempts"] = scan.get("attempts", 0) + 1
        self._populate_scan_details(scan)
        api_value  = scan.get("status_value") or scan.get("status_label")
        phase_str  = str(scan.get("status_value") or "").strip()

        props = {}
        if phase_str in ("299", "301"):
            props["BatchUppersProductionPhase"] = api_value
            if phase_str == "299":
                props["UnitProductionPhase"] =  "303"
            if phase_str == "301":
                props["UnitProductionPhase"] =  "304"
        elif phase_str in ("302", "300"):
            props["BatchBottomsProductionPhase"] =  api_value
            if phase_str == "300":
                props["UnitProductionPhase"] =  "303"
            if phase_str == "302":
                props["UnitProductionPhase"] =  "304"
        else:
            props["UnitProductionPhase"] =  api_value

        if phase_str == "95":
            props["BatchUppersProductionPhase"] = ""
            props["BatchBottomsProductionPhase"] = ""
            props["UnitProductionPhase"] =  "95"

        try:
            result = self._push_scan_batch(scan, props)
            self._propagate_parent_phases(scan)
        except Exception as e:
            log.warning(f"_push_scan crashed for entity={scan.get('entity_id')}: {e}")
            result = None

        if result is not None:
            scan["result"] = "ok"
            msg, col = f"OK {scan['batch_id']} updated", SUCCESS
            log.info(f"Update succeeded - entity={scan['entity_id']}")
        else:
            scan["result"] = "pending"
            msg, col = f"??- {scan['batch_id']} failed - will retry", DANGER
            log.warning(f"Update failed - entity={scan['entity_id']}  will retry in {RETRY_INTERVAL}s")

        self._persist_scan(scan)
        self.after(0, lambda s=scan: self._update_row(s))
        self.after(0, self._refresh_pending_label)
        self.after(0, lambda m=msg, c=col: self._scan_msg.config(text=m, fg=c))

    def _push_scan_batch(self, scan, props):
        log.debug(
            f"Pushing update - entity={scan['entity_id']}  "
            f"phase_value={scan.get('status_value') or scan.get('status_label')}  "
            f"prop={props}  attempt={scan['attempts']}"
        )
        result = self.api.update_entity_property(scan["entity_id"], props)
        log.debug(f"update_entity_property response: {result}")
        return result

    def _propagate_parent_phases(self, scan):
        """Best-effort parent Sub-Order/Order propagation. Never raises."""
        try:
            sub_orders = self._normalise_related(
                self.api.get_related_entity_data(
                    scan["entity_id"], "Batch", "Sub-Order",
                    [["id", "view", "id"], "name"], "parent"))
            if not sub_orders:
                log.warning(f"No Sub-Order found for entity={scan['entity_id']} - skipping parent propagation")
                return
            sub_order = sub_orders[0]
            self.api.update_entity_property(
                sub_order["id"], {"SubOrderVrePhaseSelection": 297})

            orders = self._normalise_related(
                self.api.get_related_entity_data(
                    sub_order["id"], "Sub-Order", "Order",
                    [["id", "view", "id"], "name"], "parent"))
            if not orders:
                log.warning(f"No Order found for sub-order={sub_order['id']} - skipping Order status update")
                return
            self.api.update_entity_property(
                orders[0]["id"], {"OrderStatus": 294})
        except Exception as e:
            log.warning(f"Parent propagation failed for entity={scan['entity_id']}: {e}")

    @staticmethod
    def _normalise_related(raw):
        """get_related_entity_data may return a list or a dict keyed by entity id."""
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            return list(raw.values())
        return []

    # -- Box barcode scanning --------------------------------------------------
    def _handle_box_barcode(self, raw):
        normalised = raw.upper()
        current_user = (self.data.get("session") or {}).get("user_name", "")

        already = next(
            (s for s in self.data.get("scans", [])
             if s.get("batch_id", "").upper() == normalised
             and s.get("user_name") == current_user),
            None
        )
        if already:
            log.warning(f"Duplicate box barcode rejected: '{raw}' already scanned at {already['time']}")
            self._scan_msg.config(
                text=f"Already scanned: {raw}  (scanned at {already['time']})", fg=WARNING)
            return

        if not self.user_status:
            log.warning("Box scan attempted but user has no PhaseToEnter value")
            self._scan_msg.config(
                text="No PhaseToEnter value on your account.", fg=DANGER)
            return

        entity_id    = normalised[4:].lstrip("0") or "0"
        status_label = self.user_status_label or self.user_status
        log.debug(f"Box barcode '{raw}' -> entity_id='{entity_id}'")

        now  = _now_gmt2()
        scan = {
            "id":           f"{now.strftime('%Y%m%d%H%M%S%f')}-{entity_id}",
            "type":         "box",
            "date":         now.strftime("%Y-%m-%d"),
            "time":         now.strftime("%H:%M:%S"),
            "user_name":    current_user,
            "batch_id":     raw,
            "entity_id":    entity_id,
            "status_label": status_label,
            "status_value": self.user_status,
            "shoe":         "...",
            "size":         "...",
            "qty":          "...",
            "result":       "pending",
            "attempts":     0,
        }

        log.info(f"Box scan queued - barcode={raw}  entity={entity_id}  phase={self.user_status}  label={status_label}")
        self.data.setdefault("scans", []).append(scan)
        save_data(self.data)
        self._insert_row(scan, prepend=True)
        self._refresh_pending_label()
        self._scan_msg.config(text=f"Queued: {raw}", fg=TEXT_DIM)

        threading.Thread(target=self._process_box_scan, args=(scan,), daemon=True).start()

    def _process_box_scan(self, scan):
        try:
            self._process_box_scan_impl(scan)
        except Exception as e:
            log.error(f"Box scan worker crashed for entity={scan.get('entity_id')}: {e}")
            scan["result"] = "pending"
            self._persist_scan(scan)
            self.after(0, lambda s=scan: self._update_row(s))
            self.after(0, self._refresh_pending_label)
            self.after(0, lambda: self._scan_msg.config(
                text=f"Box scan error, will retry: {scan.get('batch_id')}", fg=DANGER))

    def _process_box_scan_impl(self, scan):
        entity_id = scan["entity_id"]

        log.debug(f"Verifying box entity exists: entity_id={entity_id}")
        exists_check = self.api.get_entity_property(entity_id, [["id", "view", "id"]])
        log.debug(f"Box entity existence check response: {exists_check}")
        if exists_check is None or exists_check is False:
            log.warning(f"Box entity check inconclusive (offline?) for entity_id={entity_id} - proceeding anyway")
        elif not exists_check.get("id"):
            log.error(f"Box entity not found on system: entity_id={entity_id}")
            scan["result"] = "fail"
            scan["shoe"] = scan["size"] = scan["qty"] = "-"
            self._persist_scan(scan)
            self.after(0, lambda s=scan: self._update_row(s))
            self.after(0, self._refresh_pending_label)
            self.after(0, lambda: self._scan_msg.config(
                text=f"Box not found: {scan['batch_id']}", fg=DANGER))
            return
        else:
            log.info(f"Box entity confirmed - id={exists_check['id']}")

        log.debug(f"Fetching shoe info for box entity={entity_id}")
        props = self.api.get_entity_property(entity_id, [
            ["BatchSuborderShoe", "view"],
            ["BatchSuborderSize", "view"],
            ["BatchQty", "view"],
        ])
        log.debug(f"Shoe info response: {props}")
        if props:
            scan["shoe"] = props.get("BatchSuborderShoe") or "-"
            scan["size"] = props.get("BatchSuborderSize") or "-"
            scan["qty"]  = props.get("BatchQty")          or "-"
            log.info(f"Box shoe info - shoe='{scan['shoe']}'  size='{scan['size']}'  qty='{scan['qty']}'")
        else:
            scan["shoe"] = scan["size"] = scan["qty"] = "-"
            log.warning(f"Could not fetch shoe info for box entity={entity_id}")

        self.after(0, lambda s=scan: self._update_row(s))
        self._push_box_scan(scan)

    def _push_box_scan(self, scan):
        scan["attempts"] = scan.get("attempts", 0) + 1
        api_value  = scan.get("status_value") or scan.get("status_label")
        props = {"UnitProductionPhase": api_value}
        log.debug(
            f"Pushing box update - entity={scan['entity_id']}  "
            f"phase_value={api_value}  prop={props}  attempt={scan['attempts']}"
        )

        try:
            result = self.api.update_entity_property(scan["entity_id"], props)
            log.debug(f"update_entity_property response: {result}")
        except Exception as e:
            log.warning(f"_push_box_scan crashed for entity={scan.get('entity_id')}: {e}")
            result = None

        if result is not None:
            scan["result"] = "ok"
            msg, col = f"OK {scan['batch_id']} updated", SUCCESS
            log.info(f"Box update succeeded - entity={scan['entity_id']}")
        else:
            scan["result"] = "pending"
            msg, col = f"??- {scan['batch_id']} failed - will retry", DANGER
            log.warning(f"Box update failed - entity={scan['entity_id']}  will retry in {RETRY_INTERVAL}s")

        self._persist_scan(scan)
        self.after(0, lambda s=scan: self._update_row(s))
        self.after(0, self._refresh_pending_label)
        self.after(0, lambda m=msg, c=col: self._scan_msg.config(text=m, fg=c))

    # -- Shoe-by-shoe scanning ------------------------------------------------
    def _user_allows_sbss(self):
        """Return True if the currently logged-in user has allowShoeByShoeScanning set."""
        user_name = (self.data.get("session") or {}).get("user_name", "")
        user = next((u for u in self.settings.get("users", []) if u["name"] == user_name), {})
        return bool(user.get("allowShoeByShoeScanning"))

    def _user_allows_box_scanning(self):
        """Return True if the currently logged-in user has allowBoxScanning set."""
        user_name = (self.data.get("session") or {}).get("user_name", "")
        user = next((u for u in self.settings.get("users", []) if u["name"] == user_name), {})
        return bool(user.get("allowBoxScanning"))

    def _handle_sbss_barcode(self, raw):
        log.info(f"Shoe-by-shoe barcode scanned: '{raw}'")
        self._scan_msg.config(text=f"Looking up {raw}...", fg=TEXT_DIM)
        threading.Thread(target=self._process_sbss_scan, args=(raw,), daemon=True).start()

    # -- SBSS cache / local reservation helpers --------------------------------
    @staticmethod
    def _sbss_today():
        return _now_gmt2().strftime("%Y%m%d")

    def _sbss_barcode_lock(self, barcode):
        """One lock per barcode so a burst of scans serialises resolution/reservation."""
        with self._sbss_lock:
            lock = self._sbss_barcode_locks.get(barcode)
            if lock is None:
                lock = threading.RLock()
                self._sbss_barcode_locks[barcode] = lock
            return lock

    @staticmethod
    def _sbss_parse_entity_ids(response):
        if isinstance(response, dict) and "list" in response:
            ids = [str(e).strip() for e in response["list"] if str(e).strip()]
        elif isinstance(response, dict):
            eid = str(response.get("id") or response.get("entityID") or "").strip()
            ids = [eid] if eid else []
        elif response:
            ids = [str(response).strip()]
        else:
            ids = []
        return [e for e in ids if e]

    @staticmethod
    def _sbss_parse_props(props):
        try:
            count = int(props.get(SBSS_COUNT_PROP) or 0)
        except (ValueError, TypeError):
            count = 0
        try:
            qty = int(props.get("OrderLineQty") or 0)
        except (ValueError, TypeError):
            qty = 0
        return count, qty

    @staticmethod
    def _sbss_values_match(actual, expected):
        try:
            return int(actual) == int(expected)
        except (ValueError, TypeError):
            return str(actual).strip() == str(expected).strip()

    def _sbss_fetch_state(self, barcode):
        """Look up the order and prime the local qty/count cache."""
        if not self.api:
            return None
        try:
            response = self.api.get_entity_id_from_unique_property_value(
                SBSS_SETGROUP_ID, SBSS_BARCODE_PROP, barcode)
        except Exception as e:
            log.warning(f"SBSS: pre-resolve lookup failed for '{barcode}': {e}")
            return None

        entity_ids = self._sbss_parse_entity_ids(response)
        if not entity_ids:
            return None

        entities = {}
        complete = True
        try:
            for entity_id in entity_ids:
                props = self.api.get_entity_property(
                    entity_id, [[SBSS_COUNT_PROP, "view"], ["OrderLineQty", "view"]])
                if props is False or props is None:
                    complete = False
                    continue
                count, qty = self._sbss_parse_props(props)
                entities[entity_id] = {"committed": count, "qty": qty}
        except Exception as e:
            complete = False
            log.warning(f"SBSS: pre-resolve properties failed for '{barcode}': {e}")

        if not entities:
            return None
        return {
            "date":       self._sbss_today(),
            "resolved":   True,
            "complete":   complete,
            "entity_ids": entity_ids,
            "entities":   entities,
            "updated_at": time.monotonic(),
        }

    def _sbss_get_state(self, barcode, resolve=True):
        today = self._sbss_today()
        with self._sbss_lock:
            state = self._sbss_state.get(barcode)
            if state and state.get("date") == today:
                return state

        if not resolve:
            return None

        with self._sbss_barcode_lock(barcode):
            with self._sbss_lock:
                state = self._sbss_state.get(barcode)
                if state and state.get("date") == today:
                    return state

            state = self._sbss_fetch_state(barcode)
            if state is None:
                # Let the scan through; the worker will resolve it and update
                # this state on its first successful attempt.
                state = {
                    "date":       today,
                    "resolved":   False,
                    "complete":   False,
                    "entity_ids": [],
                    "entities":   {},
                    "updated_at": time.monotonic(),
                }
                log.warning(f"SBSS: could not pre-resolve '{barcode}' - queueing without local cap")
            with self._sbss_lock:
                self._sbss_state[barcode] = state
            return state

    def _sbss_set_entities(self, barcode, entity_ids):
        today = self._sbss_today()
        with self._sbss_lock:
            state = self._sbss_state.get(barcode)
            if not state or state.get("date") != today:
                state = {
                    "date":       today,
                    "resolved":   True,
                    "complete":   False,
                    "entity_ids": [],
                    "entities":   {},
                    "updated_at": time.monotonic(),
                }
                self._sbss_state[barcode] = state
            state["entity_ids"] = list(dict.fromkeys(entity_ids))
            state["resolved"] = True
            state["complete"] = bool(state["entity_ids"]) and all(
                e in state["entities"] for e in state["entity_ids"])
            state["updated_at"] = time.monotonic()

    def _sbss_note_entity(self, barcode, entity_id, count, qty):
        """Record the latest server count/qty for an entity in the local cache."""
        today = self._sbss_today()
        with self._sbss_lock:
            state = self._sbss_state.get(barcode)
            if not state or state.get("date") != today:
                state = {
                    "date":       today,
                    "resolved":   True,
                    "complete":   False,
                    "entity_ids": [],
                    "entities":   {},
                    "updated_at": time.monotonic(),
                }
                self._sbss_state[barcode] = state
            if entity_id not in state["entity_ids"]:
                state["entity_ids"].append(entity_id)
            ent = state["entities"].setdefault(entity_id, {"committed": 0, "qty": 0})
            # Never let a stale/low read move the local counter backwards.
            ent["committed"] = max(int(ent.get("committed") or 0), int(count or 0))
            if qty and int(qty) > 0:
                ent["qty"] = int(qty)
            elif not ent.get("qty"):
                ent["qty"] = int(qty or 0)
            state["resolved"] = True
            state["complete"] = bool(state["entity_ids"]) and all(
                e in state["entities"] for e in state["entity_ids"])
            state["updated_at"] = time.monotonic()

    def _sbss_pending_count(self, barcode):
        with self._data_lock:
            scans = list(self.data.get("scans", []))
        ids = {s.get("id") for s in scans
               if s.get("type") == "sbss"
               and s.get("batch_id") == barcode
               and s.get("result") == "pending"}
        return len(ids)

    def _sbss_refresh_state(self, barcode):
        """Force a server re-read of the order (used before rejecting a scan)."""
        state = self._sbss_fetch_state(barcode)
        if state is None:
            with self._sbss_lock:
                return self._sbss_state.get(barcode)
        with self._sbss_lock:
            self._sbss_state[barcode] = state
        return state

    def _sbss_capacity(self, barcode, state):
        """Return (allowed, detail). Uses committed server count + local pending scans."""
        if not state or not state.get("resolved") or not state.get("complete"):
            return True, ""

        with self._sbss_lock:
            entities = list((state.get("entities") or {}).values())
            total_qty = 0
            total_committed = 0
            unlimited = False
            for ent in entities:
                qty = int(ent.get("qty") or 0)
                committed = int(ent.get("committed") or 0)
                if qty <= 0:
                    unlimited = True
                    continue
                total_qty += qty
                total_committed += min(max(committed, 0), qty)

        if unlimited and total_qty == 0:
            return True, ""
        if unlimited:
            # An entity with no known qty may still have room; don't reject.
            return True, f"{total_committed}/{total_qty} committed"

        remaining = max(0, total_qty - total_committed)
        pending = self._sbss_pending_count(barcode)
        detail = f"{total_committed}/{total_qty} committed, {pending} queued"
        return pending < remaining, detail

    def _sbss_enqueue(self, scan):
        """Queue a scan once; retries cannot add a second copy of the same scan."""
        sid = scan.get("id")
        if not sid:
            return False
        with self._sbss_lock:
            if sid in self._sbss_scheduled or sid in self._sbss_terminal:
                return False
            self._sbss_scheduled.add(sid)
        try:
            self._sbss_queue.put(scan)
        except Exception:
            with self._sbss_lock:
                self._sbss_scheduled.discard(sid)
            raise
        return True

    def _sbss_current_scan(self, scan):
        sid = scan.get("id")
        if not sid:
            return None
        with self._data_lock:
            return next((s for s in self.data.get("scans", []) if s.get("id") == sid), None)

    def _sbss_finish_scan(self, scan, result, message, fg):
        scan["result"] = result
        self._persist_scan(scan)
        self.after(0, lambda s=scan: self._update_row(s))
        self.after(0, self._refresh_pending_label)
        self.after(0, lambda m=message, c=fg: self._scan_msg.config(text=m, fg=c))

    def _sbss_complete_batches_async(self, entity_id, new_count, line_qty):
        """Move finishing batches after the last shoe, off the scan worker thread."""
        if line_qty > 0 and new_count < line_qty:
            return
        with self._sbss_lock:
            if entity_id in self._sbss_batch_done:
                return
            self._sbss_batch_done.add(entity_id)
        threading.Thread(
            target=self._complete_finishing_batches, args=(entity_id,), daemon=True
        ).start()

    def _sbss_confirm(self, scan, barcode, entity_id, count, line_qty):
        """Mark a scan ok once the server is known to hold its increment."""
        self._sbss_note_entity(barcode, entity_id, count, line_qty)
        scan["entity_id"] = entity_id
        scan["qty"]       = f"{count}/{line_qty}"
        self._sbss_finish_scan(
            scan, "ok", f"OK {barcode} - {count}/{line_qty}", SUCCESS)
        log.info(f"SBSS: confirmed - entity={entity_id}  {count}/{line_qty}")
        self._sbss_complete_batches_async(entity_id, count, line_qty)

    def _start_sbss_worker(self):
        """Drain the SBSS queue one scan at a time so counts/record order stay consistent."""
        def loop():
            while self.running:
                scan = self._sbss_queue.get()
                sid = scan.get("id")
                current = None
                try:
                    if not self.running:
                        break
                    current = self._sbss_current_scan(scan)
                    if current is None:
                        log.debug(f"SBSS: scan {sid} no longer exists - skipping")
                        continue
                    if current.get("result") != "pending":
                        with self._sbss_lock:
                            self._sbss_terminal.add(sid)
                        log.debug(f"SBSS: scan {sid} already {current.get('result')} - skipping")
                        continue
                    self._do_sbss_attempt(current)
                except Exception as e:
                    target = current or scan
                    log.error(f"SBSS worker crashed for barcode={target.get('batch_id')}: {e}")
                    try:
                        target["result"] = "pending"
                        self._persist_scan(target)
                    except Exception:
                        pass
                finally:
                    with self._sbss_lock:
                        self._sbss_scheduled.discard(sid)
                    self._sbss_queue.task_done()
        threading.Thread(target=loop, daemon=True).start()

    def _process_sbss_scan(self, barcode):
        now = _now_gmt2()
        try:
            with self._sbss_barcode_lock(barcode):
                state = self._sbss_get_state(barcode, resolve=True)
                allowed, detail = self._sbss_capacity(barcode, state)
                # A cached "full" order must not block forever if someone
                # raises the quantity or resets the count, so re-check first.
                if not allowed and state and time.monotonic() - state.get("updated_at", 0) > SBSS_STATE_TTL:
                    refreshed = self._sbss_refresh_state(barcode)
                    if refreshed is not None:
                        state = refreshed
                        allowed, detail = self._sbss_capacity(barcode, state)
                if not allowed:
                    log.warning(f"SBSS: rejected '{barcode}' locally - {detail}")
                    self.after(0, lambda b=barcode, d=detail: self._scan_msg.config(
                        text=f"??- {b} - order full ({d}); scan not accepted", fg=DANGER))
                    return

                scan = {
                    "id":        f"{now.strftime('%Y%m%d%H%M%S%f')}-SBSS-{barcode}",
                    "type":      "sbss",
                    "date":      now.strftime("%Y-%m-%d"),
                    "time":      now.strftime("%H:%M:%S"),
                    "user_name": (self.data.get("session") or {}).get("user_name", ""),
                    "batch_id":  barcode,
                    "entity_id": "",
                    "shoe":      "shoe-by-shoe",
                    "size":      "",
                    "qty":       "",
                    "result":    "pending",
                    "attempts":  0,
                }
                # Record immediately so the scan can never be lost, then queue the attempt.
                with self._data_lock:
                    self.data.setdefault("scans", []).append(scan)
                    save_data(self.data)
                self.after(0, lambda s=scan: self._insert_row(s, prepend=True))
                self.after(0, self._refresh_pending_label)
                msg = f"??? {barcode} queued" + (f" ({detail})" if detail else "")
                self.after(0, lambda m=msg: self._scan_msg.config(text=m, fg=WARNING))
                self._sbss_enqueue(scan)
        except Exception as e:
            log.error(f"SBSS: could not queue '{barcode}': {e}")
            self.after(0, lambda b=barcode: self._scan_msg.config(
                text=f"??- {b} - could not queue scan", fg=DANGER))

    def _do_sbss_attempt(self, scan):
        """Resolve entity list and increment the first entity with room. Safe to call on retry."""
        try:
            self._do_sbss_attempt_impl(scan)
        except Exception as e:
            log.error(f"SBSS worker crashed for barcode={scan.get('batch_id')}: {e}")
            self._sbss_finish_scan(
                scan, "pending",
                f"??? {scan.get('batch_id')} - error, will retry", WARNING)

    def _do_sbss_attempt_impl(self, scan):
        """Resolve entity list and increment the first entity with room. Safe to call on retry."""
        barcode = scan["batch_id"]
        scan["attempts"] = scan.get("attempts", 0) + 1
        log.debug(f"SBSS: attempt {scan['attempts']} for barcode='{barcode}'")

        if scan["attempts"] > SBSS_MAX_ATTEMPTS:
            log.warning(f"SBSS: giving up on '{barcode}' after {SBSS_MAX_ATTEMPTS} attempts")
            self._sbss_finish_scan(
                scan, "fail",
                f"??- {barcode} - gave up after {SBSS_MAX_ATTEMPTS} attempts", DANGER)
            return

        # Step 1 - use the cached entity list if the scan-time lookup succeeded.
        state = self._sbss_get_state(barcode, resolve=False)
        entity_ids = list(state.get("entity_ids") or []) if state and state.get("resolved") else []

        if not entity_ids:
            response = self.api.get_entity_id_from_unique_property_value(
                SBSS_SETGROUP_ID, SBSS_BARCODE_PROP, barcode)
            log.debug(f"SBSS: get_entity_id response={response}")

            if not response:
                log.warning(f"SBSS: lookup failed for '{barcode}' - will retry")
                self._sbss_finish_scan(
                    scan, "pending",
                    f"??? {barcode} - lookup failed, will retry", WARNING)
                return

            entity_ids = self._sbss_parse_entity_ids(response)
            if not entity_ids:
                log.error(f"SBSS: could not resolve any entity_id for barcode '{barcode}'")
                self._sbss_finish_scan(
                    scan, "fail",
                    f"Could not resolve entity for: {barcode}", DANGER)
                return
            self._sbss_set_entities(barcode, entity_ids)

        log.info(f"SBSS: resolved entity_ids={entity_ids}")

        # If a previous attempt already sent a write, resolve that entity
        # first so the scan can never write to a second entity before the
        # outstanding write is confirmed.
        sent_entity = str(scan.get("sent_entity") or "")
        if sent_entity and sent_entity in entity_ids:
            entity_ids = [sent_entity] + [e for e in entity_ids if e != sent_entity]

        # Step 2 - walk entities; increment the first one with room
        checked_any = False
        unreadable_entity = False
        for entity_id in entity_ids:
            props = self.api.get_entity_property(
                entity_id, [[SBSS_COUNT_PROP, "view"], ["OrderLineQty", "view"]])
            log.debug(f"SBSS: props for entity={entity_id}: {props}")

            if props is False or props is None:
                unreadable_entity = True
                log.warning(f"SBSS: could not fetch props for entity={entity_id}, skipping")
                continue

            checked_any = True
            current_count, line_qty = self._sbss_parse_props(props)
            self._sbss_note_entity(barcode, entity_id, current_count, line_qty)
            log.info(f"SBSS: entity={entity_id}  count={current_count}  qty={line_qty}")

            if line_qty > 0 and current_count >= line_qty:
                log.info(f"SBSS: entity={entity_id} full ({current_count}/{line_qty}), moving on")
                continue

            # If this scan already sent a write, never blindly send another
            # one: an ambiguous response may still have applied server-side.
            # Confirm the previous write first.
            sent_entity = str(scan.get("sent_entity") or "")
            try:
                sent_count = int(scan.get("sent_count") or 0)
            except (ValueError, TypeError):
                sent_count = 0
            if sent_entity == entity_id and sent_count > 0:
                if current_count >= sent_count:
                    log.info(
                        f"SBSS: previous write already on server - entity={entity_id} "
                        f"count={current_count} (sent {sent_count})")
                    self._sbss_confirm(scan, barcode, entity_id, current_count, line_qty)
                    return
                age = time.time() - float(scan.get("sent_at") or 0)
                if age < SBSS_WRITE_GRACE:
                    log.info(
                        f"SBSS: write for entity={entity_id} not confirmed yet "
                        f"(sent {sent_count}, server {current_count}, {int(age)}s ago) - waiting")
                    self._sbss_finish_scan(
                        scan, "pending",
                        f"??? {barcode} - confirming last write, will retry", WARNING)
                    return
                log.warning(
                    f"SBSS: write for entity={entity_id} did not land after "
                    f"{int(age)}s (sent {sent_count}, server {current_count}) - re-sending")

            if line_qty > 0 and current_count >= line_qty:
                log.info(f"SBSS: entity={entity_id} full ({current_count}/{line_qty}), moving on")
                continue

            new_count = current_count + 1
            # Record the exact value before sending it, so a crash or a lost
            # response makes the retry confirm instead of increment again.
            scan["entity_id"]   = entity_id
            scan["sent_entity"] = entity_id
            scan["sent_count"]  = new_count
            scan["sent_at"]     = time.time()
            self._persist_scan(scan)

            result = self.api.update_entity_property(
                entity_id, {SBSS_COUNT_PROP: str(new_count)})
            log.debug(f"SBSS: update_entity_property response={result}")

            # A matching echo means the write landed. Anything else (None,
            # failedProps, stale value) is only *ambiguous* - the endpoint has
            # echoed stale values while applying the write. Never rewrite on
            # that alone; read the entity back and decide from that.
            if (result is not None
                    and self._sbss_values_match(result.get(SBSS_COUNT_PROP), new_count)):
                self._sbss_confirm(scan, barcode, entity_id, new_count, line_qty)
                return

            echoed = None if result is None else result.get(SBSS_COUNT_PROP)
            failed = None if result is None else result.get("failedProps")
            log.warning(
                f"SBSS: ambiguous write response for entity={entity_id} "
                f"(sent {new_count}, echo {echoed!r}, failed={failed!r}) - reading back")
            props = self.api.get_entity_property(
                entity_id, [[SBSS_COUNT_PROP, "view"], ["OrderLineQty", "view"]])
            if props is False or props is None:
                log.warning(f"SBSS: read-back failed for entity={entity_id} - will retry")
                self._sbss_finish_scan(
                    scan, "pending",
                    f"??? {barcode} - verifying write, will retry", WARNING)
                return

            current_count, line_qty = self._sbss_parse_props(props)
            self._sbss_note_entity(barcode, entity_id, current_count, line_qty)
            log.info(f"SBSS: entity={entity_id} read-back count={current_count} qty={line_qty}")
            if current_count >= new_count:
                self._sbss_confirm(scan, barcode, entity_id, current_count, line_qty)
                return

            # The write is not visible yet. Leave the scan pending; the retry
            # confirms (or re-sends after SBSS_WRITE_GRACE), never doubles.
            log.warning(
                f"SBSS: write for entity={entity_id} count={new_count} not visible "
                f"(read {current_count}) - leaving pending")
            self._sbss_finish_scan(
                scan, "pending",
                f"??? {barcode} - write not confirmed, will retry", WARNING)
            return

        if checked_any and not unreadable_entity:
            log.warning(f"SBSS: all entities full for barcode '{barcode}'")
            self._sbss_finish_scan(
                scan, "fail",
                f"Order full for barcode: {barcode}", WARNING)
        else:
            log.warning(f"SBSS: could not read order for barcode '{barcode}' - will retry")
            self._sbss_finish_scan(
                scan, "pending",
                f"??? {barcode} - could not read order, will retry", WARNING)

    def _persist_scan(self, updated):
        with self._data_lock:
            for i, s in enumerate(self.data.get("scans", [])):
                if s["id"] == updated["id"]:
                    self.data["scans"][i] = updated
                    break
            save_data(self.data)
        if updated.get("type") == "sbss" and updated.get("result") in ("ok", "fail"):
            with self._sbss_lock:
                self._sbss_terminal.add(updated["id"])

    def _complete_finishing_batches(self, sub_order_id):
        """Best-effort: move any related Batch still in Finishing phase to
        Batch Complete (307). Never raises and never affects the scan result."""
        try:
            batches = self._normalise_related(
                self.api.get_related_entity_data(
                    sub_order_id, "Batch", "Batch",
                    [["id", "view", "id"], ["UnitProductionPhase", "data"]],
                    "child"))
            if not batches:
                log.warning(f"No Batch entities found for Sub-Order={sub_order_id} - skipping phase completion")
                return
            for batch in batches:
                phase = str(batch.get("UnitProductionPhase") or "").strip()
                if phase != FINISHING_PHASE:
                    continue
                result = self.api.update_entity_property(
                    batch["id"], {"UnitProductionPhase": BATCH_COMPLETE_PHASE})
                if result is not None:
                    log.info(f"Batch={batch['id']} moved from Finishing to Batch Complete ({BATCH_COMPLETE_PHASE})")
                else:
                    log.warning(f"Batch={batch['id']} phase completion update failed")
        except Exception as e:
            log.warning(f"Batch phase completion failed for Sub-Order={sub_order_id}: {e}")

    # -- Retry loop ------------------------------------------------------------
    def _flush_pending_scans(self):
        """Retry every scan still in 'pending' state. Safe from any thread."""
        self._clear_expired_pending_scans()
        if not self.api:
            log.debug("Flush pending - not logged in, skipping")
            return
        with self._data_lock:
            pending = [s for s in self.data.get("scans", [])
                       if s.get("result") == "pending"]
        if not pending:
            log.debug("Flush pending - no pending scans")
            return
        log.info(f"Flushing {len(pending)} pending scan(s)")
        for scan in pending:
            if scan.get("type") == "sbss":
                # _sbss_enqueue refuses IDs already queued, in-flight, or done.
                if not self._sbss_enqueue(scan):
                    log.debug(f"Jump scan {scan['id']} - already queued/in-flight/done")
            elif scan.get("type") == "box":
                self._process_box_scan(scan)
            else:
                self._push_scan(scan)

    def _clear_expired_pending_scans(self):
        try:
            cutoff = (_now_gmt2().date() - timedelta(days=7)).strftime("%Y%m%d")
        except Exception as e:
            log.warning("Could not compute pending-scan expiry cutoff: %s" % e)
            return
        with self._data_lock:
            scans = self.data.get("scans", [])
            expired_ids = {
                s.get("id") for s in scans
                if s.get("result") == "pending" and _scan_date(s) < cutoff
            }
            if not expired_ids:
                return
            self.data["scans"] = [
                s for s in scans if s.get("id") not in expired_ids
            ]
            save_data(self.data)
        log.info("Auto-cleared %d pending scan(s) older than 7 days" % len(expired_ids))
        if getattr(self, "_tree", None):
            self.after(0, self._refresh_scan_log_view)
            self.after(0, self._refresh_pending_label)

    def _start_retry_loop(self):
        log.debug(f"Retry loop started - interval={RETRY_INTERVAL}s")
        def loop():
            while self.running:
                time.sleep(RETRY_INTERVAL)
                if not self.running or not self.api:
                    continue
                if self._net_online is False:
                    log.debug("Retry loop - offline, skipping")
                    continue
                self._flush_pending_scans()

        threading.Thread(target=loop, daemon=True).start()

    # -- User-switch barcode handling ------------------------------------------
    def _handle_user_barcode(self, raw):
        user_id = raw[4:]  # strip USR_

        def resolve():
            # Refresh user list off the UI thread so a slow API never freezes
            # the scan screen (fetch_users_from_api can block on the network).
            if self.api:
                try:
                    fetch_users_from_api(self.api, self.settings)
                except Exception as e:
                    log.warning(f"User-list refresh failed for USR barcode: {e}")
            user = next(
                (u for u in self.settings["users"] if str(u.get("id", "")) == user_id),
                None)
            self.after(0, lambda: self._resolve_user_barcode(raw, user_id, user))

        threading.Thread(target=resolve, daemon=True).start()

    def _resolve_user_barcode(self, raw, user_id, user):
        if not user:
            log.warning(f"USR barcode '{raw}' - no user with id={user_id} in settings")
            self._scan_msg.config(text=f"Unknown user ID: {user_id}", fg=DANGER)
            return

        current_name = (self.data.get("session") or {}).get("user_name", "")
        if user["name"] == current_name:
            log.info(f"USR barcode scanned for already-logged-in user '{user['name']}' - ignoring")
            self._scan_msg.config(text=f"Already signed in as {user['name']}", fg=TEXT_DIM)
            return

        log.info(f"USR barcode - requesting switch to '{user['name']}'")
        self._pending_user_switch = user
        self._show_user_confirm_overlay(user)

    def _show_user_confirm_overlay(self, user):
        """Show a full-screen overlay with CONFIRM/CANCEL barcodes rendered as images."""
        # Dim overlay frame over the whole window
        overlay = tk.Frame(self, bg=GRAY_800)
        overlay.place(x=0, y=0, relwidth=1, relheight=1)
        self._user_confirm_overlay = overlay

        tk.Frame(overlay, bg=ACCENT, height=4).pack(fill="x")

        inner = tk.Frame(overlay, bg=GRAY_800, padx=40, pady=32)
        inner.pack(expand=True)

        tk.Label(inner, text="Switch user*", font=FONT_LARGE,
                 bg=GRAY_800, fg=WHITE).pack(pady=(0, 6))
        tk.Label(inner,
                 text=f"Scan CONFIRM to sign in as  {user['name']}\nor CANCEL to stay logged in.",
                 font=FONT, bg=GRAY_800, fg=GRAY_400,
                 justify="center").pack(pady=(0, 28))

        barcodes_row = tk.Frame(inner, bg=GRAY_800)
        barcodes_row.pack()
        self._make_yes_no_barcodes(barcodes_row, GRAY_800)

        log.debug("User-switch confirmation overlay shown")

    def _make_yes_no_barcodes(self, parent, bg):
        """Render YES/NO confirmation barcodes into parent and return it."""
        try:
            import barcode as bc
            from barcode.writer import ImageWriter
            from PIL import Image, ImageTk
            import io
            has_barcode_lib = True
        except ImportError:
            has_barcode_lib = False

        def make_barcode_image(value, label_text, col_bg):
            col = tk.Frame(parent, bg=col_bg, padx=20)
            col.pack(side="left", padx=16)
            tk.Label(col, text=label_text, font=FONT_BOLD,
                     bg=col_bg, fg=WHITE).pack(pady=(0, 8))
            if has_barcode_lib:
                try:
                    buf = io.BytesIO()
                    code = bc.get("code128", value, writer=ImageWriter())
                    code.write(buf, options={
                        "module_height": 18,
                        "text_distance": 4,
                        "font_size": 11,
                        "quiet_zone": 6,
                        "write_text": True,
                    })
                    buf.seek(0)
                    img = Image.open(buf).convert("RGB")
                    img = img.resize((260, 100), Image.LANCZOS)
                    photo = ImageTk.PhotoImage(img)
                    lbl = tk.Label(col, image=photo, bg=col_bg)
                    lbl.image = photo  # keep reference
                    lbl.pack()
                    return col
                except Exception as e:
                    log.warning(f"Barcode render failed for {value}: {e}")
            # Fallback: just show the text value
            tk.Label(col, text=value, font=FONT_MONO,
                     bg=col_bg, fg=WHITE,
                     relief="solid", padx=12, pady=10).pack()
            return col

        make_barcode_image("YES", "OK  CONFIRM", bg)
        make_barcode_image("NO", "??-  CANCEL", bg)
        return parent

    def _dismiss_user_confirm_overlay(self):
        if hasattr(self, "_user_confirm_overlay") and self._user_confirm_overlay:
            try:
                self._user_confirm_overlay.destroy()
            except Exception:
                pass
            self._user_confirm_overlay = None
        self._pending_user_switch = None


    def _handle_user_cancel(self):
        if not self._pending_user_switch:
            log.debug("USRCANCEL scanned but no pending switch - ignoring")
            return
        cancelled_name = self._pending_user_switch["name"]
        self._dismiss_user_confirm_overlay()
        log.info(f"User switch cancelled - staying as current user")
        self._scan_msg.config(text=f"Switch to {cancelled_name} cancelled", fg=TEXT_DIM)

    # -- Clear-mode (CLEAR barcode) -------------------------------------------
    def _is_scan_barcode(self, raw):
        """True if raw looks like a batch/box/shoe-by-shoe scan barcode."""
        return bool(self.BARCODE_RE.match(raw) or self.BOX_RE.match(raw)
                    or NUMERIC_RE.match(raw))

    def _toggle_clear_mode(self):
        self._clear_mode = not self._clear_mode
        state = "ON" if self._clear_mode else "OFF"
        log.warning(f"[CLEAR] Clear mode {state}")
        if self._clear_mode:
            self._show_clear_banner()
            self._scan_msg.config(
                text="??? CLEAR MODE - scan a barcode to remove its last scan",
                fg=WARNING)
        else:
            self._dismiss_clear_confirm_overlay()
            self._hide_clear_banner()
            self._scan_msg.config(
                text="OK Clear mode off - normal scanning resumed", fg=SUCCESS)

    def _show_clear_banner(self):
        if getattr(self, "_clear_banner", None):
            return  # already visible
        banner = tk.Frame(self, bg=WARNING, padx=16, pady=6)
        tk.Label(banner, text="???  CLEAR MODE ACTIVE - scanning removes scans  ???",
                 font=FONT_BOLD, bg=WARNING, fg=WHITE).pack(side="left")
        tk.Label(banner, text="Scan CLEAR to exit",
                 font=FONT_SM, bg=WARNING, fg="#fff8e1").pack(side="right")
        # Insert after the topbar (index 1 in the pack order)
        children = self.winfo_children()
        topbar   = children[0] if children else None
        banner.pack(fill="x", after=topbar) if topbar else banner.pack(fill="x")
        self._clear_banner = banner

    def _hide_clear_banner(self):
        if getattr(self, "_clear_banner", None):
            try:
                self._clear_banner.destroy()
            except Exception:
                pass
            self._clear_banner = None

    def _handle_clear_barcode(self, raw):
        normalised = raw.upper()
        scan = next(
            (s for s in reversed(self.data.get("scans", []))
             if s.get("batch_id", "").upper() == normalised),
            None
        )
        if not scan:
            log.warning(f"[CLEAR] No scan found for '{raw}'")
            self._scan_msg.config(
                text=f"No scan found to clear: {raw}", fg=DANGER)
            return
        log.info(f"[CLEAR] Matching scan found - id={scan['id']}  time={scan.get('time')}")
        self._dismiss_clear_confirm_overlay()
        self._pending_clear_scan = scan
        self._show_clear_confirm_overlay(scan)

    def _show_clear_confirm_overlay(self, scan):
        overlay = tk.Frame(self, bg=GRAY_800)
        overlay.place(x=0, y=0, relwidth=1, relheight=1)
        self._clear_confirm_overlay = overlay

        tk.Frame(overlay, bg=ACCENT, height=4).pack(fill="x")

        inner = tk.Frame(overlay, bg=GRAY_800, padx=40, pady=32)
        inner.pack(expand=True)

        tk.Label(inner, text="Remove this scan*", font=FONT_LARGE,
                 bg=GRAY_800, fg=WHITE).pack(pady=(0, 12))

        icon   = self.RESULT_ICONS.get(scan.get("result", "pending"), "???")
        detail = (f"{scan.get('time', '*')}   {scan.get('batch_id', '')}\n"
                  f"{scan.get('shoe', '')}   size {scan.get('size', '')}   "
                  f"qty {scan.get('qty', '')}\n"
                  f"result: {icon}")
        tk.Label(inner, text=detail, font=FONT, bg=GRAY_800, fg=GRAY_400,
                 justify="center").pack(pady=(0, 28))

        barcodes_row = tk.Frame(inner, bg=GRAY_800)
        barcodes_row.pack()
        self._make_yes_no_barcodes(barcodes_row, GRAY_800)

        log.debug("Clear-mode confirmation overlay shown")

    def _dismiss_clear_confirm_overlay(self):
        if getattr(self, "_clear_confirm_overlay", None):
            try:
                self._clear_confirm_overlay.destroy()
            except Exception:
                pass
            self._clear_confirm_overlay = None
        self._pending_clear_scan = None

    def _handle_clear_confirm(self):
        scan = self._pending_clear_scan
        if not scan:
            return
        scan_id = scan["id"]
        self._dismiss_clear_confirm_overlay()

        self.data["scans"] = [
            s for s in self.data.get("scans", []) if s["id"] != scan_id
        ]
        save_data(self.data)
        try:
            self._tree.delete(scan_id)
        except Exception:
            pass
        self._refresh_pending_label()
        log.warning(f"[CLEAR] Removed scan id={scan_id}  batch={scan.get('batch_id')}")
        self._scan_msg.config(
            text=f"Removed: {scan.get('batch_id')}  (from {scan.get('time', '?')})",
            fg=SUCCESS)

    # -- Global IMPORT intercept (works on any screen) ------------------------
    def _global_import_intercept(self, event):
        """Accumulate keypresses globally; trigger import screen on 'IMPORT\n'."""
        if not event.char or not event.char.isprintable():
            if event.keysym in ("Return", "KP_Enter") and self._import_buffer.upper() == "IMPORT":
                self._import_buffer = ""
                self._open_import_screen()
                return
            if event.keysym in ("Return", "KP_Enter"):
                self._import_buffer = ""
            return
        self._import_buffer += event.char
        # Keep buffer short - IMPORT is 6 chars
        if len(self._import_buffer) > 8:
            self._import_buffer = self._import_buffer[-8:]

    # -- Import screen ----------------------------------------------------------
    def _open_import_screen(self):
        log.info("Opening import screen")
        self._import_files       = []   # list of file dicts from server
        self._import_selected    = None # index into _import_files
        self._import_confirming  = False

        self._clear()
        self.geometry("820x620")
        self.unbind("<Return>")

        # -- Top bar -----------------------------------------------------------
        topbar = tk.Frame(self, bg=ACCENT, padx=16, pady=0)
        topbar.pack(fill="x")
        tk.Label(topbar, text="LABORA", font=(_UI_FONT, 11, "bold"),
                 bg=ACCENT, fg=WHITE).pack(side="left", pady=8)
        tk.Label(topbar, text=" - Restore from backup", font=(_UI_FONT, 10),
                 bg=ACCENT, fg="#f0a0a0").pack(side="left", pady=8)
        ttk.Button(topbar, text="<- Back", style="Ghost.TButton",
                   command=self._import_exit).pack(side="right", pady=4)

        # -- Status / instruction bar ------------------------------------------
        self._import_info_bar = tk.Frame(self, bg=ACCENT_BG, padx=16, pady=8)
        self._import_info_bar.pack(fill="x")
        self._import_info_bar.configure(highlightbackground=BORDER, highlightthickness=1)
        self._import_status_lbl = tk.Label(
            self._import_info_bar,
            text="Fetching file list from server...",
            font=FONT_SM, bg=ACCENT_BG, fg=TEXT_DIM)
        self._import_status_lbl.pack(side="left")

        # -- File list table ---------------------------------------------------
        cols      = ("sel", "filename", "date", "size")
        container = tk.Frame(self, bg=BG, padx=20, pady=12)
        container.pack(fill="both", expand=True)

        self._import_tree = ttk.Treeview(container, columns=cols,
                                         show="headings", selectmode="none")
        self._import_tree.heading("sel",      text="Scan")
        self._import_tree.heading("filename", text="Filename")
        self._import_tree.heading("date",     text="Date")
        self._import_tree.heading("size",     text="Size")
        self._import_tree.column("sel",      width=70,  anchor="center", stretch=False)
        self._import_tree.column("filename", width=400, anchor="w")
        self._import_tree.column("date",     width=100, anchor="center", stretch=False)
        self._import_tree.column("size",     width=90,  anchor="e",      stretch=False)

        sb = ttk.Scrollbar(container, orient="vertical",
                           command=self._import_tree.yview)
        self._import_tree.configure(yscrollcommand=sb.set)
        self._import_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self._import_tree.tag_configure("selected", foreground=ACCENT,
                                        background=ACCENT_BG)

        # -- Confirmation panel (hidden until a file is selected) --------------
        self._import_confirm_frame = tk.Frame(self, bg=SURFACE, padx=20, pady=14)
        self._import_confirm_frame.configure(
            highlightbackground=BORDER, highlightthickness=1)
        # Don't pack yet - shown after selection

        tk.Label(self._import_confirm_frame,
                 text="Confirm import*", font=FONT_BOLD,
                 bg=SURFACE, fg=TEXT).pack(anchor="w")
        self._import_confirm_lbl = tk.Label(
            self._import_confirm_frame, text="",
            font=FONT_SM, bg=SURFACE, fg=TEXT_DIM, justify="left")
        self._import_confirm_lbl.pack(anchor="w", pady=(4, 10))

        btn_row = tk.Frame(self._import_confirm_frame, bg=SURFACE)
        btn_row.pack(anchor="w")
        ttk.Button(btn_row, text="OK  YES - import",
                   style="Accent.TButton",
                   command=self._import_do_import).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="??-  NO - go back",
                   style="Ghost.TButton",
                   command=self._import_deselect).pack(side="left")
        tk.Label(self._import_confirm_frame,
                 text="Or scan  YES  /  NO",
                 font=FONT_XS, bg=SURFACE, fg=TEXT_MUTED).pack(anchor="w", pady=(8, 0))

        self._import_scan_var   = tk.StringVar()
        self._import_scan_entry = tk.Entry(self, textvariable=self._import_scan_var)
        # Hidden entry still captures barcode scanner input
        self._import_scan_entry.place(x=-500, y=-500)
        self._import_scan_entry.focus()
        self.bind_all("<Key>", self._import_key_capture)

        # Fetch file list in background
        threading.Thread(target=self._import_fetch_files, daemon=True).start()

    def _import_key_capture(self, event):
        """Handle the Enter that ends a barcode scan on the import screen.

        The hidden entry is focused, so scanned characters are inserted into
        _import_scan_var natively - they must NOT be appended again here.
        """
        if event.keysym in ("Return", "KP_Enter"):
            raw = self._import_scan_var.get().strip()
            self._import_scan_var.set("")
            if raw:
                self._import_handle_barcode(raw)

    def _import_handle_barcode(self, raw):
        if not raw:
            return
        log.debug(f"Import screen barcode: '{raw}'")
        upper = raw.upper()
        if upper == "EXIT" or upper == "IMPORT":
            self._import_exit()
        elif upper == "YES":
            self._import_do_import()
        elif upper == "NO":
            if self._import_confirming:
                self._import_deselect()
            else:
                self._import_exit()
        else:
            m = self.SEL_RE.match(raw)
            if m:
                self._import_select(int(m.group(1)))

    def _import_fetch_files(self):
        files = sftp_list_daily_files(self.settings)
        self.after(0, lambda: self._import_populate(files))

    def _import_populate(self, files):
        self._import_files = files
        self._import_tree.delete(*self._import_tree.get_children())

        if not files:
            self._import_status_lbl.config(
                text="No files found on server for this instance. Check SFTP config.",
                fg=DANGER)
            return

        for i, f in enumerate(files, start=1):
            date_display = (f["date_str"][:4] + "-" + f["date_str"][4:6] + "-" +
                            f["date_str"][6:]) if len(f["date_str"]) == 8 else f["date_str"]
            size_kb = f"{f['size'] / 1024:.1f} KB" if f.get("size") else "*"
            self._import_tree.insert("", "end", iid=str(i),
                values=(f"SEL_{i}", f["name"], date_display, size_kb))

        self._import_status_lbl.config(
            text=f"{len(files)} file(s) found - scan SEL_N to select, EXIT to go back.",
            fg=TEXT_DIM)

    def _import_select(self, n):
        if n < 1 or n > len(self._import_files):
            self._import_status_lbl.config(
                text=f"No file #{n} - choose between 1 and {len(self._import_files)}",
                fg=DANGER)
            return
        self._import_selected   = n - 1   # 0-indexed
        self._import_confirming = True
        f = self._import_files[self._import_selected]

        # Highlight row
        for iid in self._import_tree.get_children():
            self._import_tree.item(iid, tags=())
        self._import_tree.item(str(n), tags=("selected",))
        self._import_tree.see(str(n))

        date_display = (f["date_str"][:4] + "-" + f["date_str"][4:6] + "-" +
                        f["date_str"][6:]) if len(f["date_str"]) == 8 else f["date_str"]
        existing = len(self.data.get("scans", []))
        self._import_confirm_lbl.config(
            text=f"File:  {f['name']}\nDate:  {date_display}\n"
                 f"Current scans in memory:  {existing}\n"
                 f"Duplicates will be skipped.")
        self._import_confirm_frame.pack(fill="x", padx=20, pady=(0, 16))
        self._import_status_lbl.config(
            text="Scan YES to confirm import, NO to go back to the list.",
            fg=WARNING)
        log.info(f"Import: file #{n} selected - {f['name']}")

    def _import_deselect(self):
        self._import_selected   = None
        self._import_confirming = False
        self._import_confirm_frame.pack_forget()
        for iid in self._import_tree.get_children():
            self._import_tree.item(iid, tags=())
        self._import_status_lbl.config(
            text=f"{len(self._import_files)} file(s) - scan SEL_N to select, EXIT to go back.",
            fg=TEXT_DIM)

    def _import_do_import(self):
        if self._import_selected is None:
            return
        f = self._import_files[self._import_selected]
        log.info(f"Import confirmed - downloading {f['remote_path']}")
        self._import_status_lbl.config(text="Downloading...", fg=WARNING)
        self._import_confirm_frame.pack_forget()
        self.update()

        def do_download():
            rows = sftp_download_csv(self.settings, f["remote_path"])
            if not rows:
                self.after(0, lambda: self._import_status_lbl.config(
                    text="Download failed or file is empty.", fg=DANGER))
                return

            # Merge - skip duplicates by id
            existing_ids = {s["id"] for s in self.data.get("scans", [])}
            added = 0
            for row in rows:
                rid = row.get("id", "").strip()
                if not rid or rid in existing_ids:
                    continue
                # Normalise row into a scan dict
                scan = {
                    "id":           rid,
                    "date":         row.get("date", ""),
                    "time":         row.get("time", ""),
                    "user_name":    row.get("user_name", ""),
                    "batch_id":     row.get("batch_id", ""),
                    "entity_id":    row.get("entity_id", ""),
                    "shoe":         row.get("shoe", ""),
                    "size":         row.get("size", ""),
                    "qty":          row.get("qty", ""),
                    "status_label": row.get("status_label", ""),
                    "status_value": row.get("status_value", ""),
                    "result":       row.get("result", ""),
                    "attempts":     int(row.get("attempts") or 0),
                }
                self.data.setdefault("scans", []).append(scan)
                existing_ids.add(rid)
                added += 1

            save_data(self.data)
            log.info(f"Import complete - {added} new scan(s) added, "
                     f"{len(rows) - added} duplicate(s) skipped")

            def finish():
                self._import_exit(
                    status=f"OK Imported {added} scan(s) - {len(rows)-added} duplicate(s) skipped.")
            self.after(0, finish)

        threading.Thread(target=do_download, daemon=True).start()

    def _import_exit(self, status=None):
        log.info("Leaving import screen")
        self.unbind_all("<Key>")
        self.bind_all("<Key>", self._global_import_intercept)
        # Return to wherever we came from
        if self.data.get("session") and self.api:
            self._show_main()
            if status:
                self._scan_msg.config(text=status, fg=SUCCESS)
        else:
            self._show_login()

    def _check_git_version_latest(self):
        log.debug("Git version check started")
        try:
            if not GIT_AVAILABLE:
                self.after(0, lambda: self._update_git_version_indicator(
                    "* unavailable", GRAY_400))
                return
            local = git_current_hash(short=False)
            remote = git_remote_hash()
            if not remote or not local:
                self.after(0, lambda: self._update_git_version_indicator(
                    "* unknown", GRAY_400))
                return
            if remote == local:
                text, fg = "OK latest", "#a6f0b9"
            else:
                text, fg = "??? update available", "#fcd34d"
            log.info("Git version check done: local=%s remote=%s -> %s"
                     % (local[:8], (remote or '')[:8], text))
            self.after(0, lambda t=text, c=fg: self._update_git_version_indicator(t, c))
        except Exception as e:
            log.error("Git version check failed: %s" % e)
            self.after(0, lambda: self._update_git_version_indicator(
                "* unknown", GRAY_400))

    def _update_git_version_indicator(self, text, fg):
        self._git_version_text = text
        self._git_version_fg = fg
        if not self._git_version_lbl:
            return
        if not self._git_version_lbl.winfo_exists():
            log.debug("Git version indicator widget gone; cached result is %s" % text)
            return
        try:
            self._git_version_lbl.config(text=text, fg=fg)
            log.debug("Git version indicator updated: %s" % text)
        except Exception as e:
            log.warning("Could not update git version indicator: %s" % e)

    # -- Sync loop -------------------------------------------------------------
    def _start_sync_loop(self):
        # Data synchronization is handled by the independent scanner_sync.py
        # worker so it continues while the scanner UI is closed.
        log.debug("Legacy UI sync loop disabled - scanner_sync.py owns synchronization")

    def _clear_synced_scans(self, synced_ids):
        # History is retained indefinitely in SQLite and on the server. Older
        # callers must not physically remove successfully synced scans.
        log.debug("Ignoring legacy synced-scan cleanup for %s row(s)", len(synced_ids or []))

    def _refresh_scan_log_view(self):
        if not getattr(self, "_tree", None):
            return
        try:
            for item in self._tree.get_children():
                self._tree.delete(item)
            self._load_log()
        except Exception as e:
            log.warning(f"Could not refresh scan log view: {e}")

    # -- Export overlay ---------------------------------------------------------
    def _show_export_overlay(self, message="Working..."):
        if not getattr(self, "_export_overlay", None):
            overlay = tk.Frame(self, bg=GRAY_800)
            overlay.place(x=0, y=0, relwidth=1, relheight=1)
            overlay.lift()
            self._export_overlay = overlay
            tk.Frame(overlay, bg=ACCENT, height=4).pack(fill="x")
            inner = tk.Frame(overlay, bg=GRAY_800, padx=40, pady=40)
            inner.pack(expand=True)
            tk.Label(inner, text="LABORA", font=(_UI_FONT, 13, "bold"),
                     bg=GRAY_800, fg=ACCENT).pack()
            self._export_status_lbl = tk.Label(
                inner, text=message, font=FONT, bg=GRAY_800, fg=GRAY_400)
            self._export_status_lbl.pack(pady=(20, 0))
        else:
            try:
                self._export_status_lbl.config(text=message)
            except Exception:
                pass
        self.update()

    def _dismiss_export_overlay(self):
        if getattr(self, "_export_overlay", None):
            try:
                self._export_overlay.destroy()
            except Exception:
                pass
            self._export_overlay = None

    # -- Connectivity indicator -------------------------------------------------
    NET_POLL_INTERVAL = 10   # seconds between liveness checks

    def _net_icon_state(self):
        """Return (text, pill_bg, pill_fg) for the current connectivity state."""
        if DEBUG_CONNECTIVITY:
            return "??? NO CONNECTION (debug)", WARNING, WHITE
        if self._net_online is True:
            return "* online", SUCCESS, WHITE
        if self._net_online is False:
            return "??? NO CONNECTION", DANGER, WHITE
        return "* ...", GRAY_600, WHITE

    def _refresh_net_icon(self):
        """Push current state into the pill and topbar background (main-thread only)."""
        if not self._net_icon or not self._net_pill:
            return
        try:
            text, pill_bg, pill_fg = self._net_icon_state()
            self._net_pill.config(bg=pill_bg)
            self._net_icon.config(text=text, bg=pill_bg, fg=pill_fg)
            # Flash the entire topbar amber when offline so it's unmissable
            offline = (self._net_online is False) or DEBUG_CONNECTIVITY
            bar_bg  = WARNING if offline else ACCENT
            if self._topbar:
                self._topbar.config(bg=bar_bg)
                for child in self._topbar.winfo_children():
                    try:
                        child.config(bg=bar_bg)
                        for gc in child.winfo_children():
                            try:
                                # Don't recolour the pill itself
                                if gc is not self._net_pill and gc is not self._net_icon:
                                    gc.config(bg=bar_bg)
                            except Exception:
                                pass
                    except Exception:
                        pass
        except Exception:
            pass

    def _start_connectivity_poll(self):
        """Spawn a daemon thread that pings the baseurl every NET_POLL_INTERVAL seconds."""
        def poll():
            while self.running:
                self._check_connectivity()
                time.sleep(self.NET_POLL_INTERVAL)
        threading.Thread(target=poll, daemon=True).start()

    def _check_connectivity(self):
        """Probe baseurl with a short GET; update _net_online and the icon."""
        if DEBUG_CONNECTIVITY:
            online = False
        else:
            try:
                import requests as _req
                baseurl = (self.settings or {}).get("baseurl", "")
                if not baseurl:
                    online = False
                else:
                    r = _req.get(baseurl, timeout=5)
                    online = r.status_code < 500
            except Exception:
                online = False

        was_offline = self._net_online is False
        self._net_online = online
        # Always refresh so the icon appears on first paint too
        self.after(0, self._refresh_net_icon)

        if online and was_offline:
            log.info("Connectivity restored - flushing pending scans")
            threading.Thread(target=self._reconnect_work, daemon=True).start()

    def _reconnect_work(self):
        """Background job run once connectivity returns: retry pending + data sync."""
        self._flush_pending_scans()
        try:
            scanner_sync.run_once()
        except Exception as e:
            log.error(f"Reconnect data sync failed: {e}")

    # -- Connectivity debug mode ------------------------------------------------
    def _toggle_debug_connectivity(self):
        global DEBUG_CONNECTIVITY
        DEBUG_CONNECTIVITY = not DEBUG_CONNECTIVITY
        state = "ENABLED" if DEBUG_CONNECTIVITY else "DISABLED"
        log.warning(f"[DEBUG_CON] Connectivity simulation {state}")

        # Immediately re-probe (or simulate) so the icon reflects the new state
        threading.Thread(target=self._check_connectivity, daemon=True).start()

        if DEBUG_CONNECTIVITY:
            self._show_debug_banner()
            self._scan_msg.config(
                text="??? Connectivity debug ON - all API calls are now failing",
                fg=WARNING)
        else:
            self._hide_debug_banner()
            self._scan_msg.config(
                text="OK Connectivity debug OFF - normal operation resumed",
                fg=SUCCESS)

    def _show_debug_banner(self):
        """Inject a persistent warning banner just below the topbar."""
        if getattr(self, "_debug_banner", None):
            return  # already visible
        # Place the banner as the second widget (after the topbar)
        banner = tk.Frame(self, bg=WARNING, padx=16, pady=6)
        tk.Label(
            banner,
            text="???  CONNECTIVITY DEBUG MODE ACTIVE - all API calls are being blocked  ???",
            font=FONT_BOLD,
            bg=WARNING,
            fg=WHITE,
        ).pack(side="left")
        tk.Label(
            banner,
            text="Scan DEBUG_CON to disable",
            font=FONT_SM,
            bg=WARNING,
            fg="#fff8e1",
        ).pack(side="right")

        # Insert after the topbar (index 1 in the pack order)
        children = self.winfo_children()
        topbar   = children[0] if children else None
        banner.pack(fill="x", after=topbar) if topbar else banner.pack(fill="x")
        self._debug_banner = banner

    def _hide_debug_banner(self):
        if getattr(self, "_debug_banner", None):
            try:
                self._debug_banner.destroy()
            except Exception:
                pass
            self._debug_banner = None

    # -- Sign out ---------------------------------------------------------------
    def _sign_out(self):
        user_name = (self.data.get("session") or {}).get("user_name", "user")
        scans     = len(self.data.get("scans", []))
        if not messagebox.askyesno(
            "Sign out",
            f"Sign out as {user_name}?\n\n"
            f"{scans} scan(s) remain in the local database.\n"
            f"Pending changes will be synchronized."
        ):
            return

        log.info(f"User signing out: {user_name}")
        self.unbind("<Return>")

        def do_export():
            def progress(msg):
                self.after(0, lambda m=msg: self._show_export_overlay(m))
            self.after(0, lambda: self._show_export_overlay("Synchronizing data..."))
            try:
                scanner_sync.run_once()
            except Exception as e:
                log.warning(f"Session data sync/export failed: {e}")
            self.data["session"] = None
            save_data(self.data)
            self.api               = None
            self.user_status       = None
            self.user_status_label = None
            self.after(0, lambda: (self._dismiss_export_overlay(), self._show_login()))

        threading.Thread(target=do_export, daemon=True).start()

    # -- User-switch confirm ----------------------------------------------------
    def _handle_user_confirm(self):
        if not self._pending_user_switch:
            log.debug("USRCONFIRM scanned but no pending switch - ignoring")
            return
        user    = self._pending_user_switch
        old_api = self.api
        self._dismiss_user_confirm_overlay()
        log.info(f"User switch confirmed - logging in as '{user['name']}'")

        self.api               = None
        self.user_status       = None
        self.user_status_label = None

        def do_switch():
            def progress(msg):
                self.after(0, lambda m=msg: self._show_export_overlay(m))
            self.after(0, lambda: self._show_export_overlay(
                f"Synchronizing data before switching to {user['name']}..."))
            try:
                scanner_sync.run_once()
            except Exception as e:
                log.warning(f"Session data sync/export failed: {e}")
            self.data["session"] = None
            save_data(self.data)

            self.after(0, lambda: self._show_export_overlay(
                f"Signing in as {user['name']}..."))
            if old_api:
                fetch_users_from_api(old_api, self.settings)
            fresh_user = next(
                (u for u in self.settings["users"]
                 if str(u.get("id", "")) == str(user.get("id", ""))),
                user
            )
            api    = UniAPI(self.settings["baseurl"], token=fresh_user["token"])
            detail = api.flogin(fresh_user["token"])
            if detail:
                log.info(f"Switch login succeeded - entityID={api.entityID}")
                self.api = api
                props = api.get_entity_property(api.entityID, [
                    "PhaseToEnter",
                    ["PhaseToEnter", "view", "PhaseToEnterName"]
                ])
                status       = (props or {}).get("PhaseToEnter")
                status_label = (props or {}).get("PhaseToEnterName") or status
                def finish_ok(n=fresh_user["name"], d=detail, s=status, sl=status_label):
                    self._dismiss_export_overlay()
                    self._on_login_success(n, d, s, sl)
                self.after(0, finish_ok)
            else:
                log.error(f"Switch login failed for '{fresh_user['name']}'")
                def finish_fail():
                    self._dismiss_export_overlay()
                    self._show_login()
                self.after(0, finish_fail)

        threading.Thread(target=do_switch, daemon=True).start()

    def _clear_pending_scans(self):
        with self._data_lock:
            pending = [s for s in self.data.get("scans", [])
                       if s.get("result") == "pending"]
            if not pending:
                self._scan_msg.config(text="No pending scans to clear.", fg=TEXT_DIM)
                return
            self.data["scans"] = [s for s in self.data.get("scans", [])
                                  if s.get("result") != "pending"]
            save_data(self.data)
        self._refresh_scan_log_view()
        self._refresh_pending_label()
        log.warning("[CLR_PENDING] Removed %d pending scan(s)" % len(pending))
        self._scan_msg.config(
            text="Removed %d pending scan(s)" % len(pending), fg=SUCCESS)

    # -- Cleanup ---------------------------------------------------------------
    def _on_close(self):
        log.info("App closing")
        self.running = False
        try:
            save_data(self.data)
        except Exception as e:
            log.error(f"Final flush on close failed: {e}")
        try:
            _clear_scanner_app_status("shutdown", settings=self.settings)
        except Exception:
            pass
        self.destroy()

    def _clear(self):
        self.unbind_all("<Key>")
        for w in self.winfo_children():
            w.destroy()
        # Banner widget was destroyed above; reset the reference.
        # _show_main will re-inject it if the mode is still active.
        self._debug_banner = None
        self._clear_banner = None
        self._clear_confirm_overlay = None
        self._pending_clear_scan = None
        # Net icon widget is gone; the poll loop checks for None before updating.
        self._net_icon = None
        self._net_pill = None
        self._topbar   = None


# -- Entry point ---------------------------------------------------------------
if __name__ == "__main__":
    log.info("=== LABORA Barcode Scanner starting ===")
    app = ScannerApp()
    app.mainloop()
