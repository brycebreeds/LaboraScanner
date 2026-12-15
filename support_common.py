import base64
import hashlib
import hmac
import json
import os
import platform
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Keep this module side-effect free (no logging config, no network, no git).
_labora_root = os.environ.get("LABORA_ROOT")
SCRIPT_DIR = Path(_labora_root) if _labora_root else Path(__file__).parent

SETTINGS_FILE = SCRIPT_DIR / "settings.json"
SECRETS_FILE = SCRIPT_DIR / "secrets.json"
INSTANCE_FILE = SCRIPT_DIR / ".instance_id"
DATA_FILE = SCRIPT_DIR / "scanner_data.json"
DB_FILE = SCRIPT_DIR / "scanner_data.db"
BACKUP_DIR = SCRIPT_DIR / "backups"
EXPORT_DIR = SCRIPT_DIR / "exports"
SUPPORT_LOG_FILE = SCRIPT_DIR / "support_agent.log"
SUPPORT_STATUS_FILE = SCRIPT_DIR / "support_agent_status.json"
SUPPORT_LOCK_FILE = SCRIPT_DIR / ".support_agent.lock"
SUPPORT_TRAY_LOG_FILE = SCRIPT_DIR / "support_tray.log"
SUPPORT_TRAY_LOCK_FILE = SCRIPT_DIR / ".support_tray.lock"
SUPPORT_BOOTSTRAP_STATUS_FILE = SCRIPT_DIR / "support_bootstrap_status.json"
SUPPORT_AGENT_STDERR_FILE = SCRIPT_DIR / "support_agent.stderr.log"
SUPPORT_SYNC_STDERR_FILE = SCRIPT_DIR / "scanner_sync.stderr.log"
SYNC_LOG_FILE = SCRIPT_DIR / "scanner_sync.log"
SYNC_STATUS_FILE = SCRIPT_DIR / "scanner_sync_status.json"
SYNC_LOCK_FILE = SCRIPT_DIR / ".scanner_sync.lock"
SCANNER_APP_STATUS_FILE = SCRIPT_DIR / "scanner_app_status.json"

DEFAULT_TOPIC_PREFIX = "labora/support"
DEFAULT_HEARTBEAT_SECONDS = 30
MIN_HEARTBEAT_SECONDS = 15
MAX_INLINE_FILE_BYTES = 256 * 1024
MAX_INLINE_SCREENSHOT_BYTES = 350 * 1024
MAX_SCREENSHOT_WIDTH = 1280
SCREENSHOT_JPEG_QUALITY = 70
COMMAND_MAX_SKEW_SECONDS = 300
REPLAY_TTL_SECONDS = 600
SCANNER_APP_STATUS_MAX_AGE_SECONDS = 90


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8"):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)


def atomic_write_json(path: Path, data):
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def load_secrets():
    try:
        if SECRETS_FILE.exists():
            d = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        return {}
    return {}


def _new_instance_id():
    return uuid.uuid4().hex[:12]


def get_or_create_instance_id(logger=None):
    try:
        if INSTANCE_FILE.exists():
            value = INSTANCE_FILE.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-fA-F]{12,32}", value):
                return value.lower()
    except Exception as e:
        if logger:
            logger.warning(f"Could not read .instance_id: {e}")

    instance_id = _new_instance_id()
    try:
        atomic_write_text(INSTANCE_FILE, instance_id)
        try:
            if os.name != "nt":
                os.chmod(INSTANCE_FILE, 0o600)
        except Exception:
            pass
        if logger:
            logger.warning(f"Generated new per-machine instance_id for support agent: {instance_id}")
    except Exception as e:
        if logger:
            logger.error(f"Could not write .instance_id: {e}")
    return instance_id


def load_support_mqtt_config(secrets=None):
    secrets = secrets if isinstance(secrets, dict) else load_secrets()
    cfg = secrets.get("support_mqtt")
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None, "support_mqtt.enabled is not true"

    broker_ws_url = str(cfg.get("broker_ws_url") or "").strip()
    if not broker_ws_url:
        host = str(cfg.get("host") or "").strip()
        port = int(cfg.get("port") or 8084)
        path = str(cfg.get("path") or "/mqtt")
        if not path.startswith("/"):
            path = "/" + path
        scheme = "ws" if (not cfg.get("use_tls", True)) else "wss"
        if host:
            broker_ws_url = f"{scheme}://{host}:{port}{path}"

    m = re.match(r"^(wss?|ws)://([^/:]+)(?::(\d+))?(\/.*)?$", broker_ws_url)
    if not m:
        return None, "support_mqtt.broker_ws_url is missing/invalid (expected ws:// or wss://)"

    scheme = m.group(1)
    host = m.group(2)
    port = int(m.group(3) or (443 if scheme == "wss" else 80))
    path = m.group(4) or "/mqtt"
    if not path.startswith("/"):
        path = "/" + path

    try:
        heartbeat = int(cfg.get("heartbeat_seconds") or DEFAULT_HEARTBEAT_SECONDS)
    except Exception:
        heartbeat = DEFAULT_HEARTBEAT_SECONDS
    heartbeat = max(MIN_HEARTBEAT_SECONDS, heartbeat)

    topic_prefix = str(cfg.get("topic_prefix") or DEFAULT_TOPIC_PREFIX).strip().strip("/")
    if not topic_prefix:
        topic_prefix = DEFAULT_TOPIC_PREFIX

    return {
        "enabled": True,
        "broker_ws_url": broker_ws_url,
        "scheme": scheme,
        "host": host,
        "port": port,
        "path": path,
        "username": cfg.get("username") or None,
        "password": cfg.get("password") or None,
        "topic_prefix": topic_prefix,
        "client_id": cfg.get("client_id") or None,
        "tls_insecure": bool(cfg.get("tls_insecure", False)),
        "ca_cert": cfg.get("ca_cert") or None,
        "command_secret": str(cfg.get("command_secret") or ""),
        "heartbeat_seconds": heartbeat,
    }, None


def topic(prefix, instance_id, suffix):
    return f"{prefix}/{instance_id}/{suffix}"


def json_dumps_compact(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _canonical_command_payload(cmd):
    data = {k: v for k, v in (cmd or {}).items() if k != "sig"}
    return json_dumps_compact(data).encode("utf-8")


def compute_command_sig(secret, cmd):
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), _canonical_command_payload(cmd), hashlib.sha256).hexdigest()


def verify_command_signature(secret, cmd):
    if not secret:
        return False, "command_secret_not_configured"
    sig = str((cmd or {}).get("sig") or "")
    if not sig:
        return False, "missing_signature"
    expected = compute_command_sig(secret, cmd)
    if not hmac.compare_digest(sig, expected):
        return False, "invalid_signature"

    ts = str((cmd or {}).get("ts") or "")
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        skew = abs((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
        if skew > COMMAND_MAX_SKEW_SECONDS:
            return False, "stale_command"
    except Exception:
        return False, "invalid_timestamp"
    return True, None


def sha256_bytes(data: bytes):
    return hashlib.sha256(data).hexdigest()


def redact_settings(data):
    if not isinstance(data, dict):
        return data
    out = json.loads(json.dumps(data))  # deep copy via JSON-safe values
    users = out.get("users")
    if isinstance(users, list):
        for u in users:
            if isinstance(u, dict) and "token" in u:
                u["token"] = "***REDACTED***"
    session = out.get("session")
    if isinstance(session, dict) and "token" in session:
        session["token"] = "***REDACTED***"
    return out


def redact_secrets(data):
    if not isinstance(data, dict):
        return data
    out = json.loads(json.dumps(data))
    sftp = out.get("sftp")
    if isinstance(sftp, dict):
        if "password" in sftp:
            sftp["password"] = "***REDACTED***"
        if "username" in sftp and sftp.get("username"):
            sftp["username"] = "***REDACTED***"
    sm = out.get("support_mqtt")
    if isinstance(sm, dict):
        for k in ("password", "command_secret"):
            if k in sm:
                sm[k] = "***REDACTED***"
    return out


def _is_within_base(path: Path, base: Path):
    try:
        path_r = path.resolve()
        base_r = base.resolve()
        return path_r == base_r or base_r in path_r.parents
    except Exception:
        return False


def list_allowed_files():
    files = []
    fixed = [
        ("scanner.log", SCRIPT_DIR / "scanner.log", True),
        ("boot.txt", SCRIPT_DIR / "boot.txt", False),
        (".instance_id", SCRIPT_DIR / ".instance_id", False),
        ("settings.json", SCRIPT_DIR / "settings.json", True),
        ("secrets.json", SCRIPT_DIR / "secrets.json", True),
        ("scanner_data.json", SCRIPT_DIR / "scanner_data.json", True),
        ("support_agent.log", SCRIPT_DIR / "support_agent.log", False),
        ("support_agent_status.json", SCRIPT_DIR / "support_agent_status.json", False),
        ("support_tray.log", SCRIPT_DIR / "support_tray.log", False),
        ("support_agent.stderr.log", SCRIPT_DIR / "support_agent.stderr.log", False),
        ("scanner_sync.stderr.log", SCRIPT_DIR / "scanner_sync.stderr.log", False),
        ("support_bootstrap_status.json", SCRIPT_DIR / "support_bootstrap_status.json", False),
        ("scanner_sync.log", SCRIPT_DIR / "scanner_sync.log", False),
        ("scanner_sync_status.json", SCRIPT_DIR / "scanner_sync_status.json", False),
        ("scanner_app_status.json", SCRIPT_DIR / "scanner_app_status.json", False),
    ]
    for name, path, redacted in fixed:
        if path.exists() and path.is_file():
            st = path.stat()
            files.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime), "redacted": redacted})

    for p in sorted(SCRIPT_DIR.glob("scanner.log.*")):
        if p.is_file():
            st = p.stat()
            files.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime), "redacted": False})

    if BACKUP_DIR.exists() and BACKUP_DIR.is_dir():
        for p in sorted(BACKUP_DIR.glob("*.csv")):
            if p.is_file():
                st = p.stat()
                files.append({"name": f"backups/{p.name}", "size": st.st_size, "mtime": int(st.st_mtime), "redacted": False})

    seen = set()
    out = []
    for f in files:
        if f["name"] in seen:
            continue
        seen.add(f["name"])
        out.append(f)
    return out


def resolve_allowed_file(name: str):
    if not isinstance(name, str) or not name or "\x00" in name:
        return None, "invalid_name"
    name = name.replace("\\", "/").strip()
    if name.startswith("/"):
        return None, "absolute_path_not_allowed"
    if re.match(r"^[A-Za-z]:", name):
        return None, "absolute_path_not_allowed"
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None, "path_traversal_not_allowed"
    normalized = "/".join(parts)

    if normalized.startswith("backups/"):
        if len(parts) != 2:
            return None, "not_allowlisted"
        filename = parts[1]
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.csv", filename):
            return None, "not_allowlisted"
        path = (BACKUP_DIR / filename).resolve()
        if not _is_within_base(path, BACKUP_DIR):
            return None, "not_allowlisted"
        return {"name": f"backups/{filename}", "path": path, "kind": "backup_csv"}, None

    fixed = {
        "scanner.log": SCRIPT_DIR / "scanner.log",
        "boot.txt": SCRIPT_DIR / "boot.txt",
        ".instance_id": SCRIPT_DIR / ".instance_id",
        "settings.json": SCRIPT_DIR / "settings.json",
        "secrets.json": SCRIPT_DIR / "secrets.json",
        "scanner_data.json": SCRIPT_DIR / "scanner_data.json",
        "support_agent.log": SCRIPT_DIR / "support_agent.log",
        "support_agent_status.json": SCRIPT_DIR / "support_agent_status.json",
        "support_tray.log": SCRIPT_DIR / "support_tray.log",
        "support_agent.stderr.log": SCRIPT_DIR / "support_agent.stderr.log",
        "scanner_sync.stderr.log": SCRIPT_DIR / "scanner_sync.stderr.log",
        "support_bootstrap_status.json": SCRIPT_DIR / "support_bootstrap_status.json",
        "scanner_sync.log": SCRIPT_DIR / "scanner_sync.log",
        "scanner_sync_status.json": SCRIPT_DIR / "scanner_sync_status.json",
        "scanner_app_status.json": SCRIPT_DIR / "scanner_app_status.json",
    }
    if normalized in fixed:
        path = fixed[normalized].resolve()
        if not _is_within_base(path, SCRIPT_DIR):
            return None, "not_allowlisted"
        return {"name": normalized, "path": path, "kind": "fixed"}, None

    if re.fullmatch(r"scanner\.log\.[A-Za-z0-9._-]+", normalized):
        path = (SCRIPT_DIR / normalized).resolve()
        if not _is_within_base(path, SCRIPT_DIR):
            return None, "not_allowlisted"
        return {"name": normalized, "path": path, "kind": "log"}, None

    return None, "not_allowlisted"


def read_allowed_file(name: str):
    meta, err = resolve_allowed_file(name)
    if err:
        return None, err
    path = meta["path"]
    if not path.exists() or not path.is_file():
        return None, "not_found"

    if meta["name"] == "settings.json":
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = (json.dumps(redact_settings(data), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        return {"meta": meta, "bytes": raw, "mime": "application/json", "redacted": True}, None
    if meta["name"] == "secrets.json":
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = (json.dumps(redact_secrets(data), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        return {"meta": meta, "bytes": raw, "mime": "application/json", "redacted": True}, None
    if meta["name"] == "scanner_data.json":
        data = json.loads(path.read_text(encoding="utf-8"))
        redacted = False
        if isinstance(data, dict) and isinstance(data.get("session"), dict) and "token" in data["session"]:
            data = json.loads(json.dumps(data))
            data["session"]["token"] = "***REDACTED***"
            redacted = True
        raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        return {"meta": meta, "bytes": raw, "mime": "application/json", "redacted": redacted}, None

    raw = path.read_bytes()
    mime = "text/csv" if meta["name"].lower().endswith(".csv") else "text/plain"
    return {"meta": meta, "bytes": raw, "mime": mime, "redacted": False}, None


def get_scanner_app_status():
    """Return local scanner UI status written by main.py (best effort)."""
    status = {
        "scanner_app_running": False,
        "scanner_app_status_source": "missing",
    }
    try:
        if not SCANNER_APP_STATUS_FILE.exists():
            return status
        d = json.loads(SCANNER_APP_STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            status["scanner_app_status_source"] = "invalid"
            return status
        status.update({k: v for k, v in d.items() if k != "token"})
        status["scanner_app_status_source"] = "file"
        running = bool(d.get("running"))
        ts = str(d.get("ts") or "")
        fresh = False
        if ts:
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                age = abs((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
                status["scanner_app_status_age_seconds"] = int(age)
                fresh = age <= SCANNER_APP_STATUS_MAX_AGE_SECONDS
            except Exception:
                fresh = False
        pid = d.get("pid")
        pid_alive = None
        if isinstance(pid, int) and pid > 0:
            pid_alive = _pid_is_running(pid)
            status["scanner_app_pid_alive"] = pid_alive
        # Prefer fresh heartbeat from the app; if pid is present and dead, treat as not running.
        if pid_alive is False:
            running = False
        status["scanner_app_running"] = bool(running and (fresh or pid_alive is True))
        return status
    except Exception:
        status["scanner_app_status_source"] = "error"
        return status


def subprocess_no_window_kwargs():
    """Windows options that prevent background child console windows."""
    if os.name != "nt":
        return {}
    import subprocess

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "startupinfo": startupinfo,
    }


def _pid_is_running(pid: int):
    try:
        if os.name == "nt":
            # Windows: os.kill(pid, 0) is unreliable; use OpenProcess.
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def get_support_bootstrap_status():
    """Last support bootstrap/dependency result, for remote diagnosis."""
    try:
        if SUPPORT_BOOTSTRAP_STATUS_FILE.exists():
            data = json.loads(SUPPORT_BOOTSTRAP_STATUS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def get_app_info(instance_id, agent_version=None):
    info = {
        "instance_id": instance_id,
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "os": platform.system(),
        "python": platform.python_version(),
        "script_dir": str(SCRIPT_DIR),
        "agent_version": agent_version,
        "ts": utc_now(),
    }
    scanner_status = get_scanner_app_status()
    scanner_status_ts = scanner_status.get("ts")
    info.update(scanner_status)
    if scanner_status_ts:
        info["scanner_app_status_ts"] = scanner_status_ts
    info["support_bootstrap"] = get_support_bootstrap_status()
    # The scanner app status file has its own `ts`; never let that overwrite
    # the support agent heartbeat timestamp.
    info["ts"] = utc_now()
    # scanner_data.json is now only a frozen migration source. Live session,
    # scan count and last-scan fields come from scanner_app_status.json via
    # the merge above; do not overwrite them with stale JSON values.
    return info


def b64encode_bytes(data: bytes):
    return base64.b64encode(data).decode("ascii")
