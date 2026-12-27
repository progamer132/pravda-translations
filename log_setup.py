"""
log_setup.py - Rotating file logging and crash.log capture for Pravda Translations.
Captures Python exceptions and native faulthandler crashes even under pythonw.exe
or PyInstaller --noconsole executables.
"""

import os
import sys
import time
import logging
import threading
import traceback
import faulthandler
from logging.handlers import RotatingFileHandler

_CONFIGURED = False
_CRASH_INSTALLED = False
_FAULT_FILE = None


def _write_crash(log_path: str, header: str, body: str) -> None:
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n===== {stamp} | {header} =====\n")
            f.write(body)
            if not body.endswith("\n"):
                f.write("\n")
            f.flush()
    except Exception:
        pass


def install_crash_logger(log_dir: str = None) -> str:
    """Installs faulthandler + sys/threading excepthooks writing to crash.log."""
    global _CRASH_INSTALLED, _FAULT_FILE
    if log_dir is None:
        log_dir = os.path.dirname(os.path.abspath(__file__))
    crash_path = os.path.join(log_dir, "crash.log")
    if _CRASH_INSTALLED:
        return crash_path

    try:
        os.makedirs(log_dir, exist_ok=True)
        _FAULT_FILE = open(crash_path, "a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_FILE, all_threads=True)
    except Exception:
        pass

    prev_excepthook = sys.excepthook

    def _excepthook(exc_type, exc_value, exc_tb):
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _write_crash(crash_path, "UNHANDLED EXCEPTION", tb)
        logging.getLogger("crash").critical("Unhandled exception:\n%s", tb)
        try:
            prev_excepthook(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    sys.excepthook = _excepthook

    if hasattr(threading, "excepthook"):
        prev_thread_hook = threading.excepthook

        def _thread_excepthook(args):
            tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            tname = getattr(args.thread, "name", "unknown")
            _write_crash(crash_path, f"THREAD EXCEPTION ({tname})", tb)
            logging.getLogger("crash").critical("Unhandled thread exception (%s):\n%s", tname, tb)
            try:
                prev_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_excepthook

    _CRASH_INSTALLED = True
    return crash_path


def setup_logging(log_dir: str = None, level: int = logging.INFO) -> str:
    """Configures root logger with a rotating UTF-8 file handler (+ stderr when available)."""
    global _CONFIGURED
    if log_dir is None:
        log_dir = os.path.dirname(os.path.abspath(__file__))
    log_path = os.path.join(log_dir, "pravda.log")

    if _CONFIGURED:
        return log_path

    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s (%(threadName)s): %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=1_000_000,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except Exception:
        pass

    if getattr(sys, "stderr", None) is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(fmt)
        root.addHandler(stream_handler)

    _CONFIGURED = True
    return log_path
