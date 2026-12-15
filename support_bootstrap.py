import importlib.metadata
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import support_common as sc

AGENT_SCRIPT_NAME = "support_agent.py"
TRAY_SCRIPT_NAME = "support_tray.py"
SYNC_SCRIPT_NAME = "scanner_sync.py"
TASK_NAME_WINDOWS = "LaboraScanner Support Agent"
SHORTCUT_NAME_WINDOWS = "LaboraScanner Support Agent.lnk"


def _run_hidden(args, **kwargs):
    """Run helper commands without flashing a Windows console window."""
    options = sc.subprocess_no_window_kwargs()
    options.update(kwargs)
    return subprocess.run(args, **options)


def _pythonw_executable():
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        cand = exe.with_name("pythonw.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def _console_executable():
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


def requirement_distribution_names():
    """Return distribution names declared in requirements.txt (best effort)."""
    req = sc.SCRIPT_DIR / "requirements.txt"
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


def install_requirements(logger=None):
    """Run pip install -r requirements.txt. Returns (ok, message)."""
    req = sc.SCRIPT_DIR / "requirements.txt"
    if not req.exists():
        return True, "requirements.txt not found - skipped"

    cmd = [_console_executable(), "-m", "pip", "install", "-r", str(req),
           "--disable-pip-version-check", "--no-input"]
    if logger:
        logger.info("Installing requirements")
    try:
        r = _run_hidden(cmd, cwd=str(sc.SCRIPT_DIR), capture_output=True,
                        text=True, timeout=600)
    except subprocess.TimeoutExpired:
        msg = "pip install timed out after 600s"
        if logger:
            logger.error(msg)
        return False, msg
    except Exception as e:
        if logger:
            logger.error(f"pip install could not run: {e}")
        return False, str(e)

    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-5:]
        detail = " | ".join(tail) if tail else "unknown pip error"
        if logger:
            logger.error(f"pip install failed rc={r.returncode}: {detail}")
        return False, detail
    if logger:
        logger.info("Requirements installed successfully")
    return True, "requirements installed"


def ensure_requirements_installed(logger=None):
    """Install requirements only when a declared distribution is missing."""
    names = requirement_distribution_names()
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

    if logger:
        logger.warning(f"Missing Python package(s): {', '.join(missing)} - installing requirements")
    return install_requirements(logger=logger)


def record_bootstrap_status(ok, message, **extra):
    """Persist the last bootstrap result for the support console."""
    payload = {
        "ts": sc.utc_now(),
        "ok": bool(ok),
        "message": str(message)[:1000],
        "python": sys.executable,
    }
    payload.update(extra)
    try:
        sc.atomic_write_json(sc.SUPPORT_BOOTSTRAP_STATUS_FILE, payload)
    except Exception:
        pass


def _startup_script_path():
    """Startup should launch the tray supervisor, with a bare-agent fallback."""
    tray = sc.SCRIPT_DIR / TRAY_SCRIPT_NAME
    if tray.exists():
        return tray.resolve()
    return (sc.SCRIPT_DIR / AGENT_SCRIPT_NAME).resolve()


def startup_command():
    return [_pythonw_executable(), str(_startup_script_path())]


def _agent_command():
    return [_pythonw_executable(), str((sc.SCRIPT_DIR / AGENT_SCRIPT_NAME).resolve())]


def _sync_command():
    return [_pythonw_executable(), str((sc.SCRIPT_DIR / SYNC_SCRIPT_NAME).resolve())]


def _kill_stale_lock_if_safe(path):
    if not path.exists():
        return
    try:
        pid_text = path.read_text(encoding="utf-8", errors="ignore").strip()
        pid = int(pid_text) if pid_text.isdigit() else None
    except Exception:
        pid = None
    if pid and sc._pid_is_running(pid):
        return
    try:
        path.unlink()
    except Exception:
        pass


def _kill_stale_locks_if_safe():
    _kill_stale_lock_if_safe(sc.SUPPORT_LOCK_FILE)
    _kill_stale_lock_if_safe(sc.SUPPORT_TRAY_LOCK_FILE)
    _kill_stale_lock_if_safe(sc.SYNC_LOCK_FILE)
    _kill_stale_lock_if_safe(sc.SYNC_LOCK_FILE.with_name(".scanner_sync_cycle.lock"))


def _process_pids_by_script(script_name):
    """Find PIDs whose command line references this install's script."""
    full = str((sc.SCRIPT_DIR / script_name).resolve()).lower()
    name = script_name.lower()
    me = os.getpid()
    pids = set()

    if os.name == "nt":
        try:
            ps = r"""
$full = '%s'
$name = '%s'
$self = $PID
Get-CimInstance Win32_Process | Where-Object {
  $_.ProcessId -ne $self -and
  $_.Name -match '^(python|pythonw|py)[0-9.]*\.exe$' -and
  $_.CommandLine -and
  $_.CommandLine -notmatch '(?i)(^|\s)-c(\s|$)' -and
  $_.CommandLine -notmatch '(?i)(^|\s)-m\s+(py_compile|compileall)(\s|$)' -and (
    $_.CommandLine.ToLower().Contains($full) -or $_.CommandLine.ToLower().Contains($name)
  )
} | ForEach-Object { $_.ProcessId }
""" % (
                full.replace("'", "''"),
                name.replace("'", "''"),
            )
            r = _run_hidden(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20)
            for line in (r.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit() and int(line) != me:
                    pids.add(int(line))
        except Exception:
            pass
    else:
        try:
            r = _run_hidden(["ps", "-eo", "pid=,comm=,args="], capture_output=True, text=True, timeout=10)
            for line in (r.stdout or "").splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3 or not parts[0].isdigit():
                    continue
                pid = int(parts[0])
                if pid == me:
                    continue
                comm = parts[1].lower()
                if not re.fullmatch(r"(python|py)[0-9.]*", comm):
                    continue
                args = parts[2]
                if re.search(r"(^|\s)-c(\s|$)", args) or re.search(
                    r"(^|\s)-m\s+(py_compile|compileall)(\s|$)", args, re.IGNORECASE
                ):
                    continue
                low = args.lower()
                if full in low or name in low:
                    pids.add(pid)
        except Exception:
            pass

    return sorted(pids)


def agent_pids():
    return _process_pids_by_script(AGENT_SCRIPT_NAME)


def supervisor_pids():
    return _process_pids_by_script(TRAY_SCRIPT_NAME)


def sync_worker_pids():
    return _process_pids_by_script(SYNC_SCRIPT_NAME)


def is_agent_running():
    return bool(agent_pids())


def is_supervisor_running():
    return bool(supervisor_pids())


def is_sync_worker_running():
    return bool(sync_worker_pids())


def _stop_pids(pids):
    stopped = 0
    for pid in pids:
        try:
            os.kill(pid, 15)
            stopped += 1
        except Exception:
            pass
    return stopped


def _wait_for_exit(pids, timeout=5.0):
    """Wait briefly so a replacement process does not lose the lock race."""
    deadline = time.monotonic() + timeout
    pending = {int(pid) for pid in pids}
    while pending and time.monotonic() < deadline:
        pending = {pid for pid in pending if sc._pid_is_running(pid)}
        if pending:
            time.sleep(0.1)
    return not pending


def stop_agent_processes():
    """Best-effort stop of running support agent processes for this install."""
    pids = agent_pids()
    stopped = _stop_pids(pids)
    _wait_for_exit(pids)
    _kill_stale_lock_if_safe(sc.SUPPORT_LOCK_FILE)
    return stopped


def stop_supervisor_processes():
    """Best-effort stop of running tray/headless supervisor processes."""
    pids = supervisor_pids()
    stopped = _stop_pids(pids)
    _wait_for_exit(pids)
    _kill_stale_lock_if_safe(sc.SUPPORT_TRAY_LOCK_FILE)
    return stopped


def stop_sync_worker_processes():
    """Best-effort stop of the independent scanner data-sync worker."""
    pids = sync_worker_pids()
    stopped = _stop_pids(pids)
    _wait_for_exit(pids)
    _kill_stale_lock_if_safe(sc.SYNC_LOCK_FILE)
    return stopped


def _spawn_detached(cmd, output_path=None):
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    env = os.environ.copy()
    env.setdefault("LABORA_ROOT", str(sc.SCRIPT_DIR))

    # Under pythonw there is no console, so an import-time traceback would be
    # lost unless stdout/stderr are redirected to a file.
    redirect = subprocess.DEVNULL
    handle = None
    if output_path:
        try:
            handle = open(output_path, "ab")
            redirect = handle
        except Exception:
            handle = None

    try:
        subprocess.Popen(cmd, cwd=str(sc.SCRIPT_DIR), env=env,
                         stdin=subprocess.DEVNULL, stdout=redirect, stderr=redirect,
                         creationflags=creationflags, startupinfo=startupinfo)
        return True, "started"
    except Exception as e:
        return False, str(e)
    finally:
        if handle is not None:
            handle.close()


def start_agent_now(output_path=None):
    if output_path is None:
        output_path = sc.SUPPORT_AGENT_STDERR_FILE
    ok, msg = _spawn_detached(_agent_command(), output_path=output_path)
    return ok, f"agent {msg}"


def start_sync_worker_now(output_path=None):
    if output_path is None:
        output_path = sc.SUPPORT_SYNC_STDERR_FILE
    ok, msg = _spawn_detached(_sync_command(), output_path=output_path)
    return ok, f"data sync worker {msg}"


def start_supervisor_now():
    ok, msg = _spawn_detached(startup_command())
    label = TRAY_SCRIPT_NAME if (sc.SCRIPT_DIR / TRAY_SCRIPT_NAME).exists() else AGENT_SCRIPT_NAME
    return ok, f"{label} {msg}"


def _windows_startup_shortcut_path():
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return startup_dir / SHORTCUT_NAME_WINDOWS


def _remove_windows_startup_shortcut():
    try:
        lnk = _windows_startup_shortcut_path()
        if lnk.exists():
            lnk.unlink()
            return True
    except Exception:
        pass
    return False


def install_startup_windows():
    pythonw, script = startup_command()
    task = TASK_NAME_WINDOWS
    # Try Task Scheduler first (no admin in most cases).
    tr = f'"{pythonw}" "{script}"'
    cmd = [
        "schtasks", "/Create",
        "/TN", task,
        "/SC", "ONLOGON",
        "/TR", tr,
        "/F",
    ]
    r = _run_hidden(cmd, capture_output=True, text=True, timeout=20)
    if r.returncode == 0:
        _remove_windows_startup_shortcut()
        return True, f"scheduled task installed: {task}"

    # Fallback: per-user Startup folder shortcut (no admin required).
    try:
        lnk = _windows_startup_shortcut_path()
        lnk.parent.mkdir(parents=True, exist_ok=True)
        ps = r"""
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut('%s')
$sc.TargetPath = '%s'
$sc.Arguments = '"%s"'
$sc.WorkingDirectory = '%s'
$sc.Description = 'LaboraScanner unattended support agent supervisor'
$sc.Save()
""" % (
            str(lnk).replace("'", "''"),
            pythonw.replace("'", "''"),
            script.replace("'", "''"),
            str(sc.SCRIPT_DIR).replace("'", "''"),
        )
        ps_r = _run_hidden(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20)
        if ps_r.returncode != 0:
            raise RuntimeError((ps_r.stderr or ps_r.stdout or "shortcut creation failed").strip())
        return True, f"startup shortcut installed: {lnk} (task failed: {(r.stderr or r.stdout or '').strip()})"
    except Exception as e:
        return False, f"schtasks failed: {(r.stderr or r.stdout or '').strip()}; startup shortcut failed: {e}"


def start_installed_agent():
    """Start the installed startup entry now (or direct-start its supervisor)."""
    sysname = platform.system()
    if sysname == "Windows":
        task = TASK_NAME_WINDOWS
        q = _run_hidden(["schtasks", "/Query", "/TN", task], capture_output=True, text=True, timeout=20)
        if q.returncode == 0:
            _run_hidden(["schtasks", "/End", "/TN", task], capture_output=True, text=True, timeout=20)
            r = _run_hidden(["schtasks", "/Run", "/TN", task], capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                return True, f"supervisor started via task: {task}"
        return start_supervisor_now()

    # Linux/macOS installers already start/enable; direct-start is fallback only.
    return start_supervisor_now()


def _wait_for_supervisor(timeout=10.0):
    """Return True when a supervisor process is present and survives briefly."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if supervisor_pids():
            time.sleep(1.0)  # an immediately crashing tray must not count
            return bool(supervisor_pids())
        time.sleep(0.5)
    return False


def ensure_supervisor_started(logger=None):
    """Start the tray supervisor and verify it is actually running.

    After an update the supervisor must run the new code, so a silent start
    failure (stale lock, crashed import) is retried once and reported.
    """
    ok, msg = start_installed_agent()
    if ok and _wait_for_supervisor():
        if logger:
            logger.info("Support supervisor verified running")
        return True, f"{msg} (verified)"

    if logger:
        logger.warning(f"Support supervisor not detected after start ({msg}) - retrying directly")
    ok2, msg2 = start_supervisor_now()
    if _wait_for_supervisor():
        if logger:
            logger.info("Support supervisor verified running after direct retry")
        return True, f"{msg}; retry {msg2} (verified)"
    return False, f"{msg}; retry {msg2} (supervisor not detected)"


def install_startup_linux():
    # Best-effort user service (only if systemd user is available).
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False, "systemctl not found"
    user_dir = Path.home() / ".config" / "systemd" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    service_path = user_dir / "labora-support-agent.service"
    python_exe, script = startup_command()
    content = f"""[Unit]
Description=Labora Support Agent Supervisor
After=network-online.target

[Service]
Type=simple
WorkingDirectory={sc.SCRIPT_DIR}
Environment=LABORA_ROOT={sc.SCRIPT_DIR}
ExecStart={python_exe} {script}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""
    service_path.write_text(content, encoding="utf-8")
    _run_hidden([systemctl, "--user", "daemon-reload"], capture_output=True, text=True, timeout=20)
    r = _run_hidden([systemctl, "--user", "enable", "--now", "labora-support-agent.service"], capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "systemctl enable failed").strip()
    return True, f"systemd user service installed: {service_path}"


def install_startup_macos():
    launch_agents = Path.home() / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True, exist_ok=True)
    plist = launch_agents / "com.labora.support-agent.plist"
    python_exe, script = startup_command()
    content = f"""<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\"><dict>
  <key>Label</key><string>com.labora.support-agent</string>
  <key>ProgramArguments</key><array><string>{python_exe}</string><string>{script}</string></array>
  <key>WorkingDirectory</key><string>{sc.SCRIPT_DIR}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
"""
    plist.write_text(content, encoding="utf-8")
    uid = os.getuid()
    _run_hidden(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True, text=True, timeout=20)
    r = _run_hidden(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "launchctl bootstrap failed").strip()
    return True, f"launchd agent installed: {plist}"


def ensure_startup_installed():
    sysname = platform.system()
    if sysname == "Windows":
        return install_startup_windows()
    if sysname == "Linux":
        return install_startup_linux()
    if sysname == "Darwin":
        return install_startup_macos()
    return False, f"unsupported platform: {sysname}"


def remove_startup():
    """Disable automatic startup (app startup/bootstrap will reinstall later)."""
    sysname = platform.system()
    notes = []
    if sysname == "Windows":
        try:
            if _remove_windows_startup_shortcut():
                notes.append("removed startup shortcut")
        except Exception as e:
            notes.append(f"shortcut removal failed: {e}")
        q = _run_hidden(["schtasks", "/Query", "/TN", TASK_NAME_WINDOWS], capture_output=True, text=True, timeout=20)
        if q.returncode == 0:
            r = _run_hidden(["schtasks", "/Delete", "/TN", TASK_NAME_WINDOWS, "/F"], capture_output=True, text=True, timeout=20)
            notes.append("removed scheduled task" if r.returncode == 0 else f"task removal failed: {(r.stderr or r.stdout or '').strip()}")
    elif sysname == "Linux":
        systemctl = shutil.which("systemctl")
        service_path = Path.home() / ".config" / "systemd" / "user" / "labora-support-agent.service"
        if systemctl:
            _run_hidden([systemctl, "--user", "disable", "--now", "labora-support-agent.service"], capture_output=True, text=True, timeout=20)
        try:
            if service_path.exists():
                service_path.unlink()
                notes.append("removed systemd user service")
        except Exception as e:
            notes.append(f"service removal failed: {e}")
    elif sysname == "Darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.labora.support-agent.plist"
        try:
            uid = os.getuid()
            _run_hidden(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True, text=True, timeout=20)
            if plist.exists():
                plist.unlink()
                notes.append("removed launchd agent")
        except Exception as e:
            notes.append(f"launchd removal failed: {e}")
    else:
        return False, f"unsupported platform: {sysname}"

    msg = "; ".join(notes) if notes else "no startup entry found"
    return True, msg


def bootstrap_support_agent(reason="manual", logger=None, stop_supervisor=True):
    """Install startup entry and start the supervisor/agent if enabled."""
    secrets = sc.load_secrets()
    cfg = secrets.get("support_mqtt") if isinstance(secrets, dict) else None
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        msg = "support_mqtt not enabled; skipping support agent bootstrap"
        if logger:
            logger.info(msg)
        record_bootstrap_status(False, msg, reason=reason, stage="disabled")
        return False, msg

    if not (sc.SCRIPT_DIR / AGENT_SCRIPT_NAME).exists():
        msg = f"{AGENT_SCRIPT_NAME} not found in {sc.SCRIPT_DIR}"
        if logger:
            logger.warning(msg)
        record_bootstrap_status(False, msg, reason=reason, stage="missing_agent")
        return False, msg

    if logger:
        logger.info(f"Bootstrapping support agent ({reason})")

    if (sc.SCRIPT_DIR / TRAY_SCRIPT_NAME).exists():
        try:
            missing = [name for name in ("pystray", "PIL")
                       if importlib.util.find_spec(name) is None]
        except Exception:
            missing = []
        if missing and logger:
            logger.warning(
                "Support tray dependencies missing (%s) - supervisor will run "
                "headless without a tray icon until the next dependency install",
                ", ".join(missing),
            )

    if stop_supervisor:
        stopped = stop_supervisor_processes()
        if logger and stopped:
            logger.info(f"Stopped {stopped} existing support supervisor process(es)")

    stopped = stop_sync_worker_processes()
    if logger and stopped:
        logger.info(f"Stopped {stopped} existing data sync worker process(es)")

    stopped = stop_agent_processes()
    if logger and stopped:
        logger.info(f"Stopped {stopped} existing support agent process(es)")

    _kill_stale_locks_if_safe()

    ok_install, install_msg = ensure_startup_installed()
    if logger:
        (logger.info if ok_install else logger.warning)(f"Support agent startup install: {install_msg}")
    if not ok_install:
        ok_start, start_msg = ensure_supervisor_started(logger=logger)
        if logger:
            (logger.info if ok_start else logger.warning)(f"Support agent direct start fallback: {start_msg}")
        record_bootstrap_status(
            ok_start, f"startup install failed: {install_msg}; {start_msg}",
            reason=reason, stage="start_fallback", startup_install=False,
        )
        return ok_start, f"startup install failed: {install_msg}; {start_msg}"

    ok_start, start_msg = ensure_supervisor_started(logger=logger)
    if logger:
        (logger.info if ok_start else logger.warning)(f"Support agent start: {start_msg}")
    record_bootstrap_status(
        ok_start, f"{install_msg}; {start_msg}",
        reason=reason, stage="started", startup_install=True,
    )
    return ok_start, f"{install_msg}; {start_msg}"
