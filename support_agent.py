import json
import os
import signal
import socket
import ssl
import subprocess
import threading
import time

import support_common as sc
import support_logging

try:
    import paho.mqtt.client as mqtt
except Exception as e:  # pragma: no cover
    mqtt = None
    _MQTT_IMPORT_ERROR = e
else:
    _MQTT_IMPORT_ERROR = None

AGENT_VERSION = "1.0.0"


log = support_logging.setup_logging(
    "support_agent", sc.SUPPORT_LOG_FILE, max_bytes=2_000_000, backup_count=3
)


def _tls_ca_bundle(configured=None):
    """CA bundle for WSS: explicit config first, then certifi.

    Some Windows installs (embedded Python or an incomplete system store)
    cannot verify the broker chain with the system CAs. requests already
    depends on certifi, so reuse that bundle as the fallback.
    """
    if configured:
        return configured
    try:
        import certifi
        return certifi.where()
    except Exception:
        return None


def _wait_for_mqtt(stop_event):
    """Wait until paho-mqtt is importable (the tray may be installing it).

    Returns the module, or None when the agent was asked to stop first.
    """
    global mqtt
    if mqtt is not None:
        return mqtt
    log.error(f"paho-mqtt is not installed ({_MQTT_IMPORT_ERROR}); waiting for dependency install")
    while not stop_event.wait(15):
        import importlib
        importlib.invalidate_caches()
        try:
            import paho.mqtt.client as candidate
        except Exception:
            continue
        mqtt = candidate
        log.info("paho-mqtt is now available")
        return mqtt
    return None


def git_current_hash(short=True):
    git_exe = os.environ.get("LABORA_GIT", "git")
    try:
        args = [git_exe, "-c", "safe.directory=*", "rev-parse", "--short=7" if short else "HEAD"]
        r = subprocess.run(
            args,
            cwd=sc.SCRIPT_DIR,
            capture_output=True,
            text=True,
            timeout=8,
            **sc.subprocess_no_window_kwargs(),
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        return None
    return None


class SingleInstanceLock:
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
        else:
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


def _sftp_connect_from_secrets():
    secrets = sc.load_secrets()
    sftp_cfg = secrets.get("sftp") if isinstance(secrets, dict) else None
    if not isinstance(sftp_cfg, dict) or not sftp_cfg.get("host"):
        raise RuntimeError("sftp_not_configured")
    import paramiko

    transport = paramiko.Transport((sftp_cfg["host"], int(sftp_cfg.get("port", 22))))
    transport.connect(username=sftp_cfg.get("username", ""), password=sftp_cfg.get("password", ""))
    sftp = paramiko.SFTPClient.from_transport(transport)
    return sftp_cfg, transport, sftp


def _sftp_makedirs(sftp, remote_dir):
    cur = ""
    for part in str(remote_dir).replace("\\", "/").strip("/").split("/"):
        if not part:
            continue
        cur += "/" + part
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            try:
                sftp.mkdir(cur)
            except Exception:
                pass
        except Exception:
            pass


def upload_artifact_to_sftp(local_bytes: bytes, remote_name: str, instance_id: str):
    sftp_cfg, transport, sftp = _sftp_connect_from_secrets()
    try:
        remote_base = str(sftp_cfg.get("remote_dir") or "/").rstrip("/")
        remote_dir = f"{remote_base}/support/artifacts/{instance_id}"
        remote_path = f"{remote_dir}/{remote_name}"
        _sftp_makedirs(sftp, remote_dir)
        import io

        bio = io.BytesIO(local_bytes)
        sftp.putfo(bio, remote_path)
        return {"remote_path": remote_path, "sftp_host": sftp_cfg.get("host")}
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        try:
            transport.close()
        except Exception:
            pass


def capture_screenshot(max_width=None, quality=None):
    max_width = int(max_width or sc.MAX_SCREENSHOT_WIDTH)
    quality = int(quality or sc.SCREENSHOT_JPEG_QUALITY)
    try:
        from PIL import ImageGrab
    except Exception as e:
        raise RuntimeError(f"pillow_unavailable: {e}")

    img = ImageGrab.grab(all_screens=True)
    try:
        if img.width > max_width:
            h = max(1, int(img.height * (max_width / float(img.width))))
            img = img.resize((max_width, h))
        import io

        out = io.BytesIO()
        # JPEG has no alpha
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue(), "image/jpeg", "jpg"
    finally:
        try:
            img.close()
        except Exception:
            pass


class SupportAgent:
    def __init__(self):
        self.instance_id = sc.get_or_create_instance_id(log)
        self.stop_event = threading.Event()
        self.connected = False
        self.client = None
        self.cfg = None
        self._seen_cmd_ids = {}  # cmd_id -> ts
        self._seen_lock = threading.Lock()
        self._status = {"instance_id": self.instance_id, "online": False}

    def _write_status(self, **extra):
        self._status.update(extra)
        self._status["ts"] = sc.utc_now()
        try:
            sc.atomic_write_json(sc.SUPPORT_STATUS_FILE, self._status)
        except Exception as e:
            log.debug(f"Could not write support status: {e}")

    def _log_audit(self, event, **fields):
        payload = {"ts": sc.utc_now(), "event": event, "instance_id": self.instance_id}
        payload.update(fields)
        log.info("AUDIT %s", sc.json_dumps_compact(payload))

    def _is_replay(self, cmd_id):
        if not cmd_id:
            return False
        now = time.time()
        with self._seen_lock:
            # prune
            old = [k for k, v in self._seen_cmd_ids.items() if now - v > sc.REPLAY_TTL_SECONDS]
            for k in old:
                self._seen_cmd_ids.pop(k, None)
            if cmd_id in self._seen_cmd_ids:
                return True
            self._seen_cmd_ids[cmd_id] = now
            return False

    def _topic(self, suffix):
        return sc.topic(self.cfg["topic_prefix"], self.instance_id, suffix)

    def _publish_json(self, topic_name, payload, retain=False, qos=1):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        res = self.client.publish(topic_name, payload=data, qos=qos, retain=retain)
        if res.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"mqtt_publish_failed rc={res.rc} topic={topic_name}")

    def _publish_status(self, online, reason=None):
        scanner = sc.get_scanner_app_status()
        payload = {
            "online": bool(online),  # agent reachability (backward-compatible)
            "agent_online": bool(online),
            "scanner_app_running": bool(scanner.get("scanner_app_running")),
            "instance_id": self.instance_id,
            "hostname": socket.gethostname(),
            "platform": os.name,
            "ts": sc.utc_now(),
        }
        if reason:
            payload["reason"] = reason
        # include a few useful scanner fields when present
        for k in ("scanner_session_user", "scanner_session_station", "pid", "app_version"):
            if scanner.get(k) is not None:
                payload[k] = scanner.get(k)
        self._publish_json(self._topic("status"), payload, retain=True, qos=1)
        self._write_status(online=bool(online), last_status_reason=reason, scanner_app_running=payload["scanner_app_running"])

    def _publish_heartbeat(self):
        payload = sc.get_app_info(self.instance_id, agent_version=AGENT_VERSION)
        payload["agent_version"] = AGENT_VERSION
        payload["app_git_hash"] = git_current_hash() or "unknown"
        payload["online"] = True  # agent reachability (backward-compatible)
        payload["agent_online"] = True
        self._publish_json(self._topic("heartbeat"), payload, retain=False, qos=0)
        # Also refresh retained status so scanner_app_running stays current.
        try:
            self._publish_status(True, reason="heartbeat")
        except Exception:
            pass
        self._write_status(online=True, last_heartbeat=payload["ts"], app_git_hash=payload["app_git_hash"], scanner_app_running=payload.get("scanner_app_running"))

    def _response(self, cmd, ok, data=None, error=None, message=None):
        return {
            "cmd_id": (cmd or {}).get("cmd_id"),
            "type": (cmd or {}).get("type"),
            "ok": bool(ok),
            "instance_id": self.instance_id,
            "ts": sc.utc_now(),
            "data": data,
            "error": error,
            "message": message,
        }

    def _send_response(self, cmd, ok, data=None, error=None, message=None):
        payload = self._response(cmd, ok=ok, data=data, error=error, message=message)
        self._publish_json(self._topic("resp"), payload, retain=False, qos=1)

    def _handle_command(self, cmd):
        cmd_type = str((cmd or {}).get("type") or "")
        cmd_id = (cmd or {}).get("cmd_id")
        self._log_audit("command_received", cmd_id=cmd_id, type=cmd_type)

        if self._is_replay(cmd_id):
            self._send_response(cmd, False, error="replay", message="Duplicate cmd_id")
            return

        ok_sig, sig_err = sc.verify_command_signature(self.cfg.get("command_secret"), cmd)
        if not ok_sig:
            self._log_audit("command_rejected", cmd_id=cmd_id, type=cmd_type, reason=sig_err)
            self._send_response(cmd, False, error=sig_err, message="Command signature verification failed")
            return

        args = cmd.get("args") if isinstance(cmd.get("args"), dict) else {}
        try:
            if cmd_type == "ping":
                data = {"pong": True, "ts": sc.utc_now()}
            elif cmd_type == "get_info":
                data = sc.get_app_info(self.instance_id, agent_version=AGENT_VERSION)
                data["app_git_hash"] = git_current_hash() or "unknown"
                data["capabilities"] = ["ping", "get_info", "list_files", "get_file", "screenshot"]
            elif cmd_type == "list_files":
                data = {"files": sc.list_allowed_files()}
            elif cmd_type == "get_file":
                name = args.get("name")
                result, err = sc.read_allowed_file(name)
                if err:
                    self._send_response(cmd, False, error=err, message=f"File not allowed/available: {name}")
                    self._log_audit("command_result", cmd_id=cmd_id, type=cmd_type, ok=False, error=err)
                    return
                raw = result["bytes"]
                meta = result["meta"]
                payload = {
                    "name": meta["name"],
                    "size": len(raw),
                    "sha256": sc.sha256_bytes(raw),
                    "mime": result["mime"],
                    "redacted": result.get("redacted", False),
                }
                if len(raw) <= sc.MAX_INLINE_FILE_BYTES:
                    payload["encoding"] = "base64"
                    payload["content_b64"] = sc.b64encode_bytes(raw)
                else:
                    remote_name = f"{int(time.time())}_{os.path.basename(meta['name']).replace('/', '_')}"
                    artifact = upload_artifact_to_sftp(raw, remote_name, self.instance_id)
                    payload["transport"] = "sftp_artifact"
                    payload["artifact"] = artifact
                data = payload
            elif cmd_type == "screenshot":
                img_bytes, mime, ext = capture_screenshot(args.get("max_width"), args.get("quality"))
                payload = {
                    "mime": mime,
                    "size": len(img_bytes),
                    "sha256": sc.sha256_bytes(img_bytes),
                    "width_hint_max": int(args.get("max_width") or sc.MAX_SCREENSHOT_WIDTH),
                }
                if len(img_bytes) <= sc.MAX_INLINE_SCREENSHOT_BYTES:
                    payload["encoding"] = "base64"
                    payload["image_b64"] = sc.b64encode_bytes(img_bytes)
                else:
                    remote_name = f"screenshot_{int(time.time())}.{ext}"
                    artifact = upload_artifact_to_sftp(img_bytes, remote_name, self.instance_id)
                    payload["transport"] = "sftp_artifact"
                    payload["artifact"] = artifact
                data = payload
            else:
                self._send_response(cmd, False, error="unknown_command", message=f"Unknown command: {cmd_type}")
                return

            self._send_response(cmd, True, data=data)
            self._log_audit("command_result", cmd_id=cmd_id, type=cmd_type, ok=True)
        except Exception as e:
            log.exception("Command handling failed")
            self._send_response(cmd, False, error="command_failed", message=str(e))
            self._log_audit("command_result", cmd_id=cmd_id, type=cmd_type, ok=False, error="command_failed")

    # MQTT callbacks
    def _on_connect(self, client, userdata, flags, rc, properties=None):
        # Compatible with paho-mqtt v1 (rc int) and v2 VERSION1 (rc int/ReasonCode)
        rc_code = int(rc) if not isinstance(rc, int) else rc
        if rc_code == 0:
            self.connected = True
            log.info("Connected to MQTT broker")
            self._write_status(connected=True, broker=self.cfg["broker_ws_url"])
            try:
                client.subscribe(self._topic("cmd"), qos=1)
                self._publish_status(True, reason="connect")
                self._publish_heartbeat()
            except Exception as e:
                log.error(f"Post-connect setup failed: {e}")
        else:
            self.connected = False
            log.warning(f"MQTT connect failed rc={rc}")
            self._write_status(connected=False, last_error=f"connect_rc_{rc}")

    def _on_disconnect(self, client, userdata, rc, properties=None):
        rc_code = int(rc) if not isinstance(rc, int) else rc
        self.connected = False
        log.warning(f"MQTT disconnected rc={rc}")
        self._write_status(connected=False, last_error=f"disconnect_rc_{rc_code}")

    def _on_message(self, client, userdata, msg):
        try:
            payload = msg.payload.decode("utf-8")
            cmd = json.loads(payload)
            if not isinstance(cmd, dict):
                raise ValueError("command must be a JSON object")
        except Exception as e:
            log.warning(f"Invalid command message: {e}")
            bad = {"cmd_id": None, "type": None}
            self._send_response(bad, False, error="invalid_command", message=str(e))
            return
        threading.Thread(target=self._handle_command, args=(cmd,), daemon=True).start()

    def run(self):
        if _wait_for_mqtt(self.stop_event) is None:
            log.info("Support agent stopped while waiting for paho-mqtt")
            return
        secrets = sc.load_secrets()
        cfg, err = sc.load_support_mqtt_config(secrets)
        if err:
            log.error(f"Support agent not configured: {err}")
            self._write_status(configured=False, online=False, last_error=f"not_configured: {err}")
            return
        self.cfg = cfg
        self._write_status(configured=True, broker=self.cfg["broker_ws_url"], topic_prefix=self.cfg["topic_prefix"])

        client_id = self.cfg.get("client_id") or f"labora-support-{self.instance_id}"
        # Prefer paho-mqtt v2 VERSION1 callback API for stable (client, userdata, flags, rc) signatures.
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id, protocol=mqtt.MQTTv311, transport="websockets")
        except AttributeError:
            # paho-mqtt v1.x
            client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311, transport="websockets")
        except TypeError:
            # fallback
            client = mqtt.Client(client_id=client_id, transport="websockets")
        self.client = client
        client.ws_set_options(path=self.cfg["path"])
        if self.cfg.get("username"):
            client.username_pw_set(self.cfg.get("username"), self.cfg.get("password"))

        if self.cfg["scheme"] == "wss":
            ca_cert = _tls_ca_bundle(self.cfg.get("ca_cert"))
            if ca_cert:
                client.tls_set(ca_certs=ca_cert)  # type: ignore[arg-type]
                log.info(f"TLS CA bundle: {ca_cert}")
            else:
                client.tls_set()  # system CA
                log.info("TLS CA bundle: system default")
            if self.cfg.get("tls_insecure"):
                client.tls_insecure_set(True)

        client.will_set(self._topic("status"), payload=json.dumps({
            "online": False,
            "instance_id": self.instance_id,
            "ts": sc.utc_now(),
            "reason": "lwt",
        }, ensure_ascii=False), qos=1, retain=True)

        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        def handle_stop(*_args):
            log.info("Stop signal received")
            self.stop_event.set()

        try:
            signal.signal(signal.SIGINT, handle_stop)
            signal.signal(signal.SIGTERM, handle_stop)
        except Exception:
            pass

        log.info(f"Starting support agent instance_id={self.instance_id} broker={self.cfg['broker_ws_url']}")
        keepalive = max(30, self.cfg["heartbeat_seconds"] * 2)
        while not self.stop_event.is_set():
            try:
                client.connect(self.cfg["host"], self.cfg["port"], keepalive=keepalive)
                break
            except Exception as e:
                log.warning(f"MQTT connect failed: {e}; retrying in 15s")
                self._write_status(connected=False, last_error=f"connect_failed: {e}")
                if self.stop_event.wait(15):
                    return
        if self.stop_event.is_set():
            return
        client.loop_start()

        next_heartbeat = 0
        try:
            while not self.stop_event.is_set():
                now = time.time()
                if self.connected and now >= next_heartbeat:
                    try:
                        self._publish_heartbeat()
                    except Exception as e:
                        log.warning(f"Heartbeat publish failed: {e}")
                        self._write_status(online=self.connected, last_error=str(e))
                    next_heartbeat = now + self.cfg["heartbeat_seconds"]
                time.sleep(1)
        finally:
            try:
                if self.connected:
                    self._publish_status(False, reason="shutdown")
                    time.sleep(0.2)
            except Exception:
                pass
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:
                pass
            self._write_status(online=False, connected=False, shutdown_ts=sc.utc_now())
            log.info("Support agent stopped")


def _record_crash(exc):
    """Merge the crash reason into the status file for the tray/console."""
    try:
        status = {}
        if sc.SUPPORT_STATUS_FILE.exists():
            status = json.loads(sc.SUPPORT_STATUS_FILE.read_text(encoding="utf-8"))
            if not isinstance(status, dict):
                status = {}
        status["last_error"] = f"{type(exc).__name__}: {exc}"
        status["last_error_ts"] = sc.utc_now()
        sc.atomic_write_json(sc.SUPPORT_STATUS_FILE, status)
    except Exception:
        pass


def main():
    lock = SingleInstanceLock(sc.SUPPORT_LOCK_FILE)
    if not lock.acquire():
        log.info("Support agent is already running for this install directory")
        return 0
    try:
        agent = SupportAgent()
        agent.run()
        return 0
    except Exception as e:
        log.exception("Support agent crashed")
        _record_crash(e)
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    support_logging.install_excepthooks(log)
    support_logging.log_startup_context(log, "support_agent", AGENT_VERSION)
    raise SystemExit(main())
