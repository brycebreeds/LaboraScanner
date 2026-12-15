import json
import os
import platform
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import support_common as sc
import support_logging


# Logging is configured before the optional imports so that an import failure
# on an unattended (pythonw) install is still recorded in support_tray.log.
log = support_logging.setup_logging("support_tray", sc.SUPPORT_TRAY_LOG_FILE)

try:
    import scanner_sync
except Exception as exc:
    scanner_sync = None
    log.exception("Could not import scanner_sync: %s", exc)

try:
    import support_bootstrap as bootstrap
except Exception as exc:
    bootstrap = None
    log.exception("Could not import support_bootstrap: %s", exc)

try:
    import pystray
except Exception as exc:  # pragma: no cover - depends on optional install
    pystray = None
    _PYSTRAY_ERROR = exc
else:
    _PYSTRAY_ERROR = None

try:
    from PIL import Image, ImageDraw
except Exception as exc:  # pragma: no cover - Pillow is normally installed
    Image = None
    ImageDraw = None
    _PIL_ERROR = exc
else:
    _PIL_ERROR = None


class TrayLock:
    """Single-instance guard for the tray/headless supervisor."""

    def __init__(self, path):
        self.path = path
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


def _parse_age(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return int(abs((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()))
    except Exception:
        return None


def _read_support_status():
    try:
        if not sc.SUPPORT_STATUS_FILE.exists():
            return {}
        d = json.loads(sc.SUPPORT_STATUS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _read_sync_status():
    try:
        if not sc.SYNC_STATUS_FILE.exists():
            return {}
        d = json.loads(sc.SYNC_STATUS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _open_path(path):
    path = Path(path)
    if not path.exists():
        return False, f"not found: {path}"
    try:
        sysname = platform.system()
        if sysname == "Windows":
            os.startfile(str(path))  # noqa: S606 - opening a local log file
        elif sysname == "Darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
        return True, f"opened {path}"
    except Exception as e:
        return False, str(e)


def create_icon(state):
    if Image is None or ImageDraw is None:
        return None
    colors = {
        "online": (30, 170, 90, 255),
        "offline": (220, 160, 40, 255),
        "stopped": (190, 60, 60, 255),
        "disabled": (120, 120, 120, 255),
    }
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=colors.get(state, colors["stopped"]))
    draw.text((26, 22), "S", fill=(255, 255, 255, 255))
    return img


class TrayController:
    def __init__(self):
        self.stop_event = threading.Event()
        self.icon = None
        self._snapshot_cache = None
        self._snapshot_lock = threading.Lock()
        self.agent_stop_requested = False
        self._next_restart_at = 0.0
        self.sync_stop_requested = False
        self._next_sync_restart_at = 0.0

    # -- status ----------------------------------------------------------------
    def _snapshot(self, refresh=False):
        if not refresh:
            with self._snapshot_lock:
                if self._snapshot_cache is not None:
                    return self._snapshot_cache

        cfg, _err = sc.load_support_mqtt_config()
        enabled = cfg is not None
        st = _read_support_status()
        pids = bootstrap.agent_pids() if bootstrap else []
        running = bool(pids)
        age = _parse_age(st.get("last_heartbeat") or st.get("ts"))
        connected = bool(
            st.get("connected")
            and st.get("online")
            and (age is None or age <= 120)
        )

        if not enabled:
            state = "disabled"
        elif not running:
            state = "stopped"
        elif connected:
            state = "online"
        else:
            state = "offline"

        scanner = sc.get_scanner_app_status().get("scanner_app_running")
        if scanner_sync is not None:
            sync_config, sync_error = scanner_sync.load_config()
        else:
            sync_config, sync_error = None, "scanner_sync could not be imported"
        sync_pids = bootstrap.sync_worker_pids() if bootstrap else []
        snapshot = {
            "state": state,
            "enabled": enabled,
            "running": running,
            "connected": connected,
            "status": st,
            "age": age,
            "scanner_running": scanner,
            "pids": pids,
            "sync": {
                "enabled": sync_config is not None,
                "error": sync_error,
                "running": bool(sync_pids),
                "pids": sync_pids,
                "status": _read_sync_status(),
            },
        }
        with self._snapshot_lock:
            self._snapshot_cache = snapshot
        return snapshot

    def _refresh_status(self):
        try:
            self._snapshot(refresh=True)
        except Exception as e:
            log.debug(f"Status refresh failed: {e}")

    def _notify(self, message, title="LaboraScanner Support"):
        if self.icon is None:
            return
        try:
            self.icon.notify(message, title)
        except Exception:
            pass

    def _status_text(self):
        s = self._snapshot()
        labels = {
            "online": "Agent: online (MQTT connected)",
            "offline": "Agent: running (MQTT offline)",
            "stopped": "Agent: stopped",
            "disabled": "Agent: disabled in secrets.json",
        }
        return labels.get(s["state"], "Agent: unknown")

    def _mqtt_text(self):
        s = self._snapshot()
        st = s["status"]
        broker = str(st.get("broker") or "")
        if s["connected"]:
            return f"MQTT: connected ({broker or 'configured'})"
        if not s["enabled"]:
            return "MQTT: not configured/enabled"
        return f"MQTT: offline ({broker or 'configured'})"

    def _scanner_text(self):
        s = self._snapshot()
        if s["scanner_running"] is True:
            return "Scanner app: running"
        if s["scanner_running"] is False:
            return "Scanner app: closed"
        return "Scanner app: unknown"

    def _heartbeat_text(self):
        s = self._snapshot()
        if s["age"] is None:
            return "Last heartbeat: unknown"
        if s["age"] < 60:
            return f"Last heartbeat: {s['age']}s ago"
        if s["age"] < 3600:
            return f"Last heartbeat: {s['age'] // 60}m ago"
        return f"Last heartbeat: {s['age'] // 3600}h ago"

    def _instance_text(self):
        st = self._snapshot()["status"]
        return f"Instance: {st.get('instance_id') or '-'}"

    def _sync_text(self):
        sync = self._snapshot()["sync"]
        if not sync["enabled"]:
            return f"Data sync: disabled ({sync.get('error') or 'not configured'})"
        if sync["running"]:
            pending = sync["status"].get("pending_changes")
            if pending is None:
                return "Data sync: running"
            return f"Data sync: running ({pending} pending)"
        return "Data sync: stopped"

    def _bootstrap_text(self):
        status = sc.get_support_bootstrap_status()
        if not status:
            return "Bootstrap: no result yet"
        state = "OK" if status.get("ok") else "FAILED"
        return f"Bootstrap: {state} - {status.get('stage') or '?'}"

    def _last_error_text(self):
        error = self._snapshot()["status"].get("last_error")
        if not error:
            return "Last error: none"
        text = str(error).replace("\n", " ")
        if len(text) > 80:
            text = text[:77] + "..."
        return f"Last error: {text}"

    # -- callbacks -------------------------------------------------------------
    def _on_start(self, _icon, _item):
        try:
            self.agent_stop_requested = False
            if bootstrap.is_agent_running():
                self._notify("Agent is already running")
                return
            ok, msg = bootstrap.start_agent_now()
            self._next_restart_at = time.monotonic() + 10
            log.info(f"Tray start agent: {ok} - {msg}")
            self._refresh_status()
            self._notify(msg, "Start agent")
        except Exception as e:
            log.warning(f"Tray start failed: {e}")
            self._notify(str(e), "Start agent failed")

    def _on_stop(self, _icon, _item):
        try:
            # Keep the supervisor from treating this deliberate stop as a crash.
            self.agent_stop_requested = True
            stopped = bootstrap.stop_agent_processes()
            msg = f"Stopped {stopped} agent process(es)"
            log.info(f"Tray stop agent: {msg}")
            self._refresh_status()
            self._notify(msg, "Stop agent")
        except Exception as e:
            log.warning(f"Tray stop failed: {e}")
            self._notify(str(e), "Stop agent failed")

    def _on_restart(self, _icon, _item):
        try:
            self.agent_stop_requested = False
            stopped = bootstrap.stop_agent_processes()
            time.sleep(0.5)
            ok, msg = bootstrap.start_agent_now()
            self._next_restart_at = time.monotonic() + 10
            msg = f"Stopped {stopped}; {msg}"
            log.info(f"Tray restart agent: {ok} - {msg}")
            self._refresh_status()
            self._notify(msg, "Restart agent")
        except Exception as e:
            log.warning(f"Tray restart failed: {e}")
            self._notify(str(e), "Restart agent failed")

    def _on_sync_start(self, _icon, _item):
        try:
            self.sync_stop_requested = False
            if scanner_sync is None:
                self._notify("scanner_sync could not be imported", "Data sync unavailable")
                return
            config, error = scanner_sync.load_config()
            if config is None:
                self._notify(error, "Data sync unavailable")
                return
            if bootstrap.is_sync_worker_running():
                self._notify("Data sync worker is already running")
                return
            ok, msg = bootstrap.start_sync_worker_now()
            self._next_sync_restart_at = time.monotonic() + 10
            log.info(f"Tray start data sync: {ok} - {msg}")
            self._refresh_status()
            self._notify(msg, "Start data sync")
        except Exception as e:
            log.warning(f"Tray data sync start failed: {e}")
            self._notify(str(e), "Start data sync failed")

    def _on_sync_stop(self, _icon, _item):
        try:
            self.sync_stop_requested = True
            stopped = bootstrap.stop_sync_worker_processes()
            msg = f"Stopped {stopped} data sync process(es)"
            log.info(f"Tray stop data sync: {msg}")
            self._refresh_status()
            self._notify(msg, "Stop data sync")
        except Exception as e:
            log.warning(f"Tray data sync stop failed: {e}")
            self._notify(str(e), "Stop data sync failed")

    def _on_sync_restart(self, _icon, _item):
        try:
            self.sync_stop_requested = False
            stopped = bootstrap.stop_sync_worker_processes()
            time.sleep(0.5)
            ok, msg = bootstrap.start_sync_worker_now()
            self._next_sync_restart_at = time.monotonic() + 10
            msg = f"Stopped {stopped}; {msg}"
            log.info(f"Tray restart data sync: {ok} - {msg}")
            self._refresh_status()
            self._notify(msg, "Restart data sync")
        except Exception as e:
            log.warning(f"Tray data sync restart failed: {e}")
            self._notify(str(e), "Restart data sync failed")

    def _on_reinstall(self, _icon, _item):
        try:
            ok, msg = bootstrap.ensure_startup_installed()
            log.info(f"Tray reinstall startup: {ok} - {msg}")
            self._notify(msg, "Startup install")
        except Exception as e:
            log.warning(f"Tray reinstall failed: {e}")
            self._notify(str(e), "Startup install failed")

    def _on_open_log(self, _icon, _item):
        ok, msg = _open_path(sc.SUPPORT_LOG_FILE)
        if not ok:
            log.warning(f"Open support log failed: {msg}")
            self._notify(msg, "Open log failed")

    def _on_open_status(self, _icon, _item):
        ok, msg = _open_path(sc.SUPPORT_STATUS_FILE)
        if not ok:
            log.warning(f"Open status failed: {msg}")
            self._notify(msg, "Open status failed")

    def _open_log_file(self, path, label):
        ok, msg = _open_path(path)
        if not ok:
            log.warning(f"Open {label} failed: {msg}")
            self._notify(msg, f"Open {label} failed")

    def _on_open_tray_log(self, _icon, _item):
        self._open_log_file(sc.SUPPORT_TRAY_LOG_FILE, "tray log")

    def _on_open_agent_stderr(self, _icon, _item):
        self._open_log_file(sc.SUPPORT_AGENT_STDERR_FILE, "agent stderr log")

    def _on_open_log_folder(self, _icon, _item):
        ok, msg = _open_path(sc.SCRIPT_DIR)
        if not ok:
            log.warning(f"Open log folder failed: {msg}")
            self._notify(msg, "Open log folder failed")

    def _on_quit(self, icon, _item):
        # Deliberately leave the support agent and data-sync worker running.
        log.info("Tray controller closed; support agent and data sync left running")
        self.stop_event.set()
        icon.stop()

    # -- run loops -------------------------------------------------------------
    def _ensure_agent_running(self):
        if bootstrap is None:
            log.error("Support bootstrap unavailable - cannot start the agent")
            return
        cfg, err = sc.load_support_mqtt_config()
        if cfg is None:
            log.info(f"Support agent will not start: {err}")
            return
        if bootstrap.is_agent_running():
            log.info("Support agent is already running")
            return
        ok, msg = bootstrap.start_agent_now()
        self._next_restart_at = time.monotonic() + 10
        (log.info if ok else log.warning)(f"Initial support agent start: {ok} - {msg}")

    def _ensure_sync_worker_running(self):
        if scanner_sync is None or bootstrap is None:
            log.info("Data sync worker unavailable - scanner_sync or bootstrap not importable")
            return
        config, error = scanner_sync.load_config()
        if config is None:
            log.info(f"Data sync worker will not start: {error}")
            return
        if bootstrap.is_sync_worker_running():
            log.info("Data sync worker is already running")
            return
        ok, msg = bootstrap.start_sync_worker_now()
        self._next_sync_restart_at = time.monotonic() + 10
        (log.info if ok else log.warning)(f"Initial data sync worker start: {ok} - {msg}")

    def _restart_sync_worker_if_needed(self, snapshot):
        sync = snapshot["sync"]
        if bootstrap is None:
            return
        if not sync["enabled"] or sync["running"] or self.sync_stop_requested:
            return
        now = time.monotonic()
        if now < self._next_sync_restart_at:
            return
        self._next_sync_restart_at = now + 10
        ok, msg = bootstrap.start_sync_worker_now()
        (log.info if ok else log.warning)(
            f"Data sync worker was not running; supervisor restart: {ok} - {msg}"
        )

    def _build_menu(self):
        return pystray.Menu(
            pystray.MenuItem(lambda _item: self._status_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._mqtt_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._scanner_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._heartbeat_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._instance_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._sync_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._bootstrap_text(), None, enabled=False),
            pystray.MenuItem(lambda _item: self._last_error_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Start agent", self._on_start),
            pystray.MenuItem("Stop agent", self._on_stop),
            pystray.MenuItem("Restart agent", self._on_restart),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Start data sync", self._on_sync_start),
            pystray.MenuItem("Stop data sync", self._on_sync_stop),
            pystray.MenuItem("Restart data sync", self._on_sync_restart),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Reinstall startup entry", self._on_reinstall),
            pystray.MenuItem("Open support log", self._on_open_log),
            pystray.MenuItem("Open tray log", self._on_open_tray_log),
            pystray.MenuItem("Open agent stderr log", self._on_open_agent_stderr),
            pystray.MenuItem("Open log folder", self._on_open_log_folder),
            pystray.MenuItem("Open status file", self._on_open_status),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit tray only (agent keeps running)", self._on_quit),
        )

    def _restart_agent_if_needed(self, snapshot):
        if bootstrap is None:
            return
        if not snapshot["enabled"] or snapshot["running"] or self.agent_stop_requested:
            return
        now = time.monotonic()
        if now < self._next_restart_at:
            return
        self._next_restart_at = now + 10
        ok, msg = bootstrap.start_agent_now()
        (log.info if ok else log.warning)(
            f"Support agent was not running; supervisor restart: {ok} - {msg}"
        )

    def _poll_icon(self):
        while not self.stop_event.wait(5):
            try:
                snapshot = self._snapshot(refresh=True)
                self._restart_agent_if_needed(snapshot)
                self._restart_sync_worker_if_needed(snapshot)
                if self.icon is not None:
                    self.icon.icon = create_icon(snapshot["state"])
            except Exception as e:
                log.debug(f"Tray icon refresh failed: {e}")

    def run(self):
        """Run the tray icon. Returns False when a headless fallback is needed."""
        if pystray is None:
            log.warning(f"pystray unavailable; running headless supervisor: {_PYSTRAY_ERROR}")
            return False
        if Image is None:
            log.warning(f"Pillow unavailable; running headless supervisor: {_PIL_ERROR}")
            return False

        try:
            self.icon = pystray.Icon(
                "laborascanner_support",
                create_icon(self._snapshot(refresh=True)["state"]),
                "LaboraScanner Support",
                menu=self._build_menu(),
            )
            threading.Thread(target=self._poll_icon, daemon=True, name="support-tray-poll").start()
            log.info("Support tray icon started")
            self.icon.run()
            return True
        except Exception as e:
            if self.stop_event.is_set():
                return True
            log.warning(f"Tray icon failed; switching to headless supervisor: {e}")
            return False

    def headless_loop(self):
        log.info("Running headless support supervisor")
        while not self.stop_event.wait(10):
            try:
                cfg, err = sc.load_support_mqtt_config()
                if (bootstrap is not None and cfg is not None
                        and not self.agent_stop_requested
                        and not bootstrap.is_agent_running()):
                    ok, msg = bootstrap.start_agent_now()
                    (log.info if ok else log.warning)(f"Headless agent restart: {ok} - {msg}")
                elif cfg is None:
                    log.debug(f"Support disabled: {err}")

                if scanner_sync is None or bootstrap is None:
                    continue
                sync_cfg, sync_err = scanner_sync.load_config()
                if sync_cfg is not None and not self.sync_stop_requested and not bootstrap.is_sync_worker_running():
                    ok, msg = bootstrap.start_sync_worker_now()
                    (log.info if ok else log.warning)(f"Headless data sync restart: {ok} - {msg}")
                elif sync_cfg is None:
                    log.debug(f"Data sync disabled: {sync_err}")
            except Exception as e:
                log.warning(f"Headless supervisor tick failed: {e}")


def main():
    if bootstrap is None:
        log.error("Support bootstrap could not be imported - supervisor cannot start")
        return 1
    bootstrap._kill_stale_lock_if_safe(sc.SUPPORT_TRAY_LOCK_FILE)
    lock = TrayLock(sc.SUPPORT_TRAY_LOCK_FILE)
    if not lock.acquire():
        log.info("Support tray supervisor is already running for this install")
        return 0

    controller = TrayController()
    try:
        # The tray starts at logon, independently of the scanner UI, so it must
        # repair its own dependencies before launching the agent.
        deps_ok, deps_msg = bootstrap.ensure_requirements_installed(logger=log)
        (log.info if deps_ok else log.warning)(f"Support dependency check: {deps_msg}")
        bootstrap.record_bootstrap_status(
            deps_ok, deps_msg, reason="tray-startup", stage="dependencies")
        controller._ensure_agent_running()
        controller._ensure_sync_worker_running()
        if not controller.run():
            controller.headless_loop()
    except KeyboardInterrupt:
        log.info("Support tray supervisor stopped by user")
    finally:
        controller.stop_event.set()
        lock.release()
    return 0


if __name__ == "__main__":
    support_logging.install_excepthooks(log)
    support_logging.log_startup_context(log, "support_tray")
    sys.exit(main())
