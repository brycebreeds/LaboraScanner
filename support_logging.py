"""Shared logging setup for the support agent, tray supervisor and bootstrap.

Keeping this in one place means uncaught exceptions in the main thread and in
worker threads always reach the rotating log files, even when the process runs
under pythonw.exe with no console.
"""

import logging
import os
import platform
import sys
import threading
from logging.handlers import RotatingFileHandler

import support_common as sc

LOG_FORMAT = "%(asctime)s  %(levelname)-8s  [%(process)d:%(threadName)s]  %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(name, path, max_bytes=1_000_000, backup_count=3, console=True):
    """Configure a rotating file logger once and return it."""
    log = logging.getLogger(name)
    log.setLevel(logging.INFO)
    if any(isinstance(h, RotatingFileHandler) for h in log.handlers):
        return log

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)
    if console and sys.stderr is not None:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        log.addHandler(stream)
    try:
        file_handler = RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)
    except Exception as e:
        log.warning(f"Could not open {path}: {e}")
    return log


def install_excepthooks(log):
    """Log uncaught exceptions from the main thread and worker threads."""
    previous_hook = sys.excepthook

    def main_hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            previous_hook(exc_type, exc_value, exc_tb)
            return
        log.error("Uncaught exception in main thread",
                  exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = main_hook

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        log.error("Uncaught exception in thread '%s'",
                  getattr(args.thread, "name", "?"),
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = thread_hook


def log_startup_context(log, component, version=None, extra=None):
    log.info(
        "%s starting - version=%s pid=%s python=%s platform=%s dir=%s",
        component, version or "?", os.getpid(), platform.python_version(),
        platform.platform(), sc.SCRIPT_DIR,
    )
    if extra:
        log.info("%s context: %s", component, extra)


def tail_text(path, max_lines=40, max_chars=4000):
    """Return the last lines of a text file (best effort, never raises)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    lines = text.splitlines()[-max_lines:]
    return "\n".join(lines)[-max_chars:]
