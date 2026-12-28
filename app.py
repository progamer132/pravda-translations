"""
app.py - Pravda Translations: live speech translation for one application or the whole PC.

Layout
  Header : brand, status, language pair, device badge, level meter, pin / settings / window controls
  Body   : "Choose source" page (computer sound or a single app) or the live transcript table
  Footer : status line and resize grip

Pipeline (unchanged in principle)
  capture thread (WASAPI loopback or per-process ProcTap) -> VAD -> audio queue
  -> TranscriberWorker (faster-whisper on CUDA, CPU fallback) -> Google translate -> UI
"""

import cuda_setup  # noqa: F401  (must be imported before ctranslate2 / faster-whisper)

import os
import re
import sys
import time
import logging
import ctypes
import threading
import subprocess
import webbrowser

import keyboard
import ctranslate2

from PyQt6.QtCore import Qt, pyqtSignal, QObject, QTimer, QSize, QRect, QRectF, QEvent, QPropertyAnimation, QEasingCurve
from PyQt6.QtGui import QColor, QPainter, QPen, QPainterPath, QFont, QBrush, QRadialGradient, QMovie, QIcon
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication, QWidget, QFrame, QHBoxLayout, QVBoxLayout, QLabel, QPushButton,
    QComboBox, QScrollArea, QStackedWidget, QLineEdit, QSlider, QGraphicsOpacityEffect,
)

from log_setup import setup_logging, install_crash_logger
from pipeline_sync import SentenceIdCounter, AudioPacketQueue
from config import (
    load_settings, save_settings, APP_DIR, BUNDLE_DIR, DATA_DIR,
    APP_VERSION, GITHUB_REPO, RELEASES_URL, IS_FROZEN, clamp_ui_scale,
)
from ui_components import (
    DragArea, LevelMeter, AppRow, SettingsDialog, TutorialOverlay, CaptionOverlayWindow,
    UpdateNotificationBanner, snap_target_geometry, make_font, IconButton, LogoButton,
)
from updater import UpdateCheckWorker
from loopback_capture import (
    get_wasapi_loopback_devices, get_default_input_device, get_input_devices, WASAPILoopbackCapture,
)
from app_audio_capture import get_active_audio_apps, ProcessLoopbackCapture
from transcriber import TranscriberWorker
from translators import make_translator
import tts

logger = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
RESIZE_BORDER_PX = 8


def hit_test_edges(x: float, y: float, width: float, height: float, border: int = RESIZE_BORDER_PX) -> Qt.Edge:
    """
    Pure border hit-test returning a Qt.Edge bitmask for all 4 edges and 4 corners.
    Returns Qt.Edge(0) when (x, y) is inside the window interior.
    """
    edges = Qt.Edge(0)
    if width <= 0 or height <= 0:
        return edges
    left = 0 <= x < border
    right = (width - border) <= x <= width
    top = 0 <= y < border
    bottom = (height - border) <= y <= height
    if left:
        edges |= Qt.Edge.LeftEdge
    elif right:
        edges |= Qt.Edge.RightEdge
    if top:
        edges |= Qt.Edge.TopEdge
    elif bottom:
        edges |= Qt.Edge.BottomEdge
    return edges


def _cursor_for_edges(edges: Qt.Edge):
    left = bool(edges & Qt.Edge.LeftEdge)
    right = bool(edges & Qt.Edge.RightEdge)
    top = bool(edges & Qt.Edge.TopEdge)
    bottom = bool(edges & Qt.Edge.BottomEdge)
    if (top and left) or (bottom and right):
        return Qt.CursorShape.SizeFDiagCursor
    if (top and right) or (bottom and left):
        return Qt.CursorShape.SizeBDiagCursor
    if left or right:
        return Qt.CursorShape.SizeHorCursor
    if top or bottom:
        return Qt.CursorShape.SizeVerCursor
    return None

SRC_LANGUAGES = [
    ("Auto-detect", "auto"), ("Russian", "ru"), ("Ukrainian", "uk"), ("English", "en"),
    ("Spanish", "es"), ("French", "fr"), ("German", "de"), ("Polish", "pl"),
    ("Filipino (Tagalog)", "tl"),
    ("Portuguese (Brazil)", "pt"),
    ("Japanese", "ja"), ("Chinese", "zh"),
]
TGT_LANGUAGES = [
    ("English", "en"), ("Russian", "ru"), ("Ukrainian", "uk"), ("Spanish", "es"),
    ("French", "fr"), ("German", "de"), ("Polish", "pl"), ("Chinese", "zh"),
    ("Filipino (Tagalog)", "tl"),
    ("Portuguese (Brazil)", "pt"),
]
LANG_NAMES = {code: name for name, code in SRC_LANGUAGES + TGT_LANGUAGES}

SINGLE_INSTANCE_NAME = "PravdaTranslations_SingleInstance_v1"
ASFW_ANY = -1


def try_notify_existing(name: str = SINGLE_INSTANCE_NAME, timeout_ms: int = 250) -> bool:
    """Connects to an already-running instance and sends SHOW so it raises to the front."""
    sock = QLocalSocket()
    sock.connectToServer(name)
    if not sock.waitForConnected(timeout_ms):
        sock.abort()
        return False
    if os.name == "nt":
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
        except Exception:
            pass
    try:
        sock.write(b"SHOW\n")
        sock.flush()
        sock.waitForBytesWritten(300)
    finally:
        sock.disconnectFromServer()
        sock.close()
    return True


class SingleInstanceGuard(QObject):
    """Named QLocalServer single-instance lock with clean stale-pipe recovery and --relaunch retry."""

    showRequested = pyqtSignal()

    def __init__(self, name: str = SINGLE_INSTANCE_NAME, parent=None):
        super().__init__(parent)
        self.name = name
        self._server = None
        self._clients = []

    def _probe_alive(self, timeout_ms: int = 150) -> bool:
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        alive = sock.waitForConnected(timeout_ms)
        sock.abort()
        sock.close()
        return bool(alive)

    def _try_listen(self) -> bool:
        QLocalServer.removeServer(self.name)
        server = QLocalServer(self)
        server.newConnection.connect(self._on_new_connection)
        if server.listen(self.name):
            self._server = server
            return True
        server.close()
        server.deleteLater()
        return False

    def acquire(self, is_relaunch: bool = False, retry_timeout_s: float = 3.0, retry_interval_ms: int = 150) -> bool:
        if self._server is not None:
            return True
        if is_relaunch:
            deadline = time.monotonic() + max(0.0, float(retry_timeout_s))
            while True:
                if not self._probe_alive(timeout_ms=150):
                    if self._try_listen():
                        return True
                if time.monotonic() >= deadline:
                    break
                time.sleep(max(0.01, retry_interval_ms / 1000.0))
            if try_notify_existing(self.name, timeout_ms=250):
                return False
            return self._try_listen()

        if try_notify_existing(self.name, timeout_ms=250):
            return False
        if self._try_listen():
            return True
        if try_notify_existing(self.name, timeout_ms=250):
            return False
        return False

    def _on_new_connection(self):
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                continue
            buf = bytearray()
            self._clients.append(sock)

            def _read(s=sock, b=buf):
                if s.bytesAvailable() > 0:
                    b.extend(bytes(s.readAll()))
                if b"SHOW" in b:
                    b.clear()
                    self.showRequested.emit()

            def _gone(s=sock, b=buf):
                if s.bytesAvailable() > 0:
                    _read(s, b)
                if s in self._clients:
                    self._clients.remove(s)
                s.deleteLater()

            sock.readyRead.connect(_read)
            sock.disconnected.connect(_gone)
            if sock.bytesAvailable() > 0:
                _read()

    def release(self):
        for sock in list(self._clients):
            try:
                sock.abort()
                sock.close()
                sock.deleteLater()
            except Exception:
                pass
        self._clients.clear()
        if self._server is not None:
            try:
                self._server.close()
                self._server.deleteLater()
            except Exception:
                pass
            self._server = None
            try:
                QLocalServer.removeServer(self.name)
            except Exception:
                pass


def build_relaunch_command(frozen: bool, executable: str, script_path: str, argv: list[str]) -> list[str]:
    """Builds the argv list to relaunch Pravda Translations cleanly after Apply & Restart."""
    extra = [a for a in (argv or []) if a and a not in ("--reset-scale", "--relaunch")]
    extra.append("--relaunch")
    if frozen:
        return [executable, *extra]
    return [executable, os.path.abspath(script_path), *extra]


def build_relaunch_env(base_env: dict) -> dict[str, str]:
    """Copies environment dict and strips QT_SCALE_FACTOR so 100% scale never inherits an old factor."""
    env = {str(k): str(v) for k, v in (base_env or {}).items()}
    env.pop("QT_SCALE_FACTOR", None)
    return env


# Error messages from capture threads that mean "go back to the source picker"
CAPTURE_ERROR_PREFIXES = ("Failed", "proc-tap not available", "No apps", "Error")

# Display-only standalone subtitle/caption credit filter (EN / RU / UK).
_SUBTITLE_EDGE_TRIM = " \t\r\n\"'“”‘’«»()[]{}—–-.,:;!?*•·"
_SUBTITLE_CREDIT_PATTERNS = [
    # Explicit hallucination signatures / credit community
    re.compile(r"dimatorzok", re.IGNORECASE),
    re.compile(r"\bamara\.org\b", re.IGNORECASE),
    # English standalone credit attributions
    re.compile(
        r"^(?:english\s+|russian\s+|ukrainian\s+|official\s+|auto[- ]generated\s+)?subtitl(?:es?|ing|ed)\s+by\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^subtitles?\s+(?:made|created|adjusted|provided|edited|translated|synced|synchronized|prepared|added|timed|produced)\s+by\b",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:closed\s+)?caption(?:s|ed)\s+by\b", re.IGNORECASE),
    re.compile(r"^translated\s+by\s+\S+(?:\s+\S+){0,6}$", re.IGNORECASE),
    # Russian standalone credit attributions
    re.compile(
        r"^субтитры\s+(?:сделал[аио]?|делал[аио]?|созда(?:вал[аио]?|л[аио]?)|подогнал[аио]?|добавил[аио]?|подготовил[аио]?|предоставил[аио]?|перев[её]л[аио]?|оформил[аио]?|редактировал[аио]?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^редактор\s+субтитров\b", re.IGNORECASE),
    re.compile(r"^корректор\s+[а-яёіїєґa-z.\s-]{1,60}$", re.IGNORECASE),
    re.compile(r"^перевод\s+субтитров\b", re.IGNORECASE),
    # Ukrainian standalone credit attributions
    re.compile(
        r"^субтитри\s+(?:зробив|зробила|робив|створив|створила|створював|підготував|підготувала|додав|додала|переклав|переклала|надав|надала|підігнав|підігнала|від)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^редактор\s+субтитрів\b", re.IGNORECASE),
    re.compile(r"^переклад\s+субтитрів\b", re.IGNORECASE),
    re.compile(r"^субтитри\s*:", re.IGNORECASE),
]


def is_subtitle_credit_text(text: str) -> bool:
    """
    Returns True when text is a standalone subtitle/caption credit hallucination
    (English, Russian, or Ukrainian) that should be hidden in the UI display only.
    Leaves real speech mentioning subtitles (e.g. 'Can you turn on subtitles?') visible.
    """
    if not text:
        return False
    cleaned = text.strip(_SUBTITLE_EDGE_TRIM)
    if not cleaned:
        return False
    lines = [ln.strip(_SUBTITLE_EDGE_TRIM) for ln in cleaned.splitlines() if ln.strip(_SUBTITLE_EDGE_TRIM)]
    if not lines:
        return False
    for pat in _SUBTITLE_CREDIT_PATTERNS:
        if pat.search(cleaned):
            return True
    # Check each individual line if multi-line output consists purely of credits
    if len(lines) > 1 and all(any(pat.search(ln) for pat in _SUBTITLE_CREDIT_PATTERNS) for ln in lines):
        return True
    return False


# ---------------------------------------------------------------- style

def build_stylesheet(s: dict) -> str:
    base = int(s.get("font_size", 15))
    small = max(10, base - 3)
    tiny = max(9, base - 4)
    bg, card, border = s["bg_color"], s["card_color"], s["border_color"]
    text, muted, accent, trans = s["text_color"], s["muted_color"], s["accent_color"], s["trans_color"]
    return f"""
    QWidget#root {{ background: transparent; }}
    QWidget {{ color: {text}; }}
    QLabel {{ background: transparent; }}
    QToolTip {{ background: {card}; color: {text}; border: 1px solid {border}; padding: 5px; border-radius: 6px; }}

    QLabel#brand {{ font-size: {base + 2}px; font-weight: 700; }}
    QLabel#muted, QLabel#subtitle {{ color: {muted}; font-size: {small}px; }}
    QLabel#heading {{ font-size: {base + 9}px; font-weight: 650; }}
    QLabel#sectionLabel {{ color: {muted}; font-size: {tiny}px; font-weight: 650; letter-spacing: 1px; }}
    QLabel#dialogTitle {{ font-size: {base + 5}px; font-weight: 650; }}
    QLabel#colTitle {{ color: {muted}; font-size: {tiny}px; font-weight: 650; letter-spacing: 1px; }}
    QLabel#colTitleTrans {{ color: {trans}; font-size: {tiny}px; font-weight: 650; letter-spacing: 1px; }}
    QLabel#status {{ color: {muted}; font-size: {small}px; }}
    QLabel#status[state="live"] {{ color: #34D399; font-weight: 600; }}
    QLabel#status[state="busy"] {{ color: {accent}; }}
    QLabel#status[state="error"] {{ color: #FF6B63; }}
    QLabel#badgeGpu {{ color: #34D399; background: rgba(52,211,153,0.12); border-radius: 8px; padding: 2px 8px; font-size: {tiny}px; font-weight: 650; }}
    QLabel#badgeCpu {{ color: #FBBF24; background: rgba(251,191,36,0.12); border-radius: 8px; padding: 2px 8px; font-size: {tiny}px; font-weight: 650; }}
    QLabel#lockBadge {{ color: {accent}; background: rgba(96,165,250,0.16); border: 1px solid {accent}; border-radius: 9px; padding: 2px 9px; font-size: {tiny}px; font-weight: 650; }}
    QLabel#pill {{ color: {muted}; background: rgba(255,255,255,0.06); border-radius: 9px; padding: 2px 9px; font-size: {tiny}px; }}

    QFrame#body {{ background: {card}; border: 1px solid {border}; border-radius: 16px; }}
    QFrame#card {{ background: rgba(255,255,255,0.03); border: 1px solid {border}; border-radius: 14px; }}
    QFrame#divider {{ background: {border}; border: none; max-width: 1px; min-width: 1px; }}
    QFrame#row {{ background: transparent; border: none; }}
    QFrame#rowSep {{ background: {border}; border: none; max-height: 1px; min-height: 1px; }}

    QLabel#orig {{ color: {text}; font-size: {base}px; }}
    QLabel#trans {{ color: {trans}; font-size: {base}px; font-weight: 500; }}
    QLabel#orig[draft="true"], QLabel#trans[draft="true"], QLabel#trans[placeholder="true"] {{ color: {muted}; font-style: italic; }}
    QLabel#emptyTitle {{ font-size: {base + 3}px; font-weight: 600; }}

    QPushButton {{ background: transparent; border: none; color: {text}; font-size: {small}px; }}
    QPushButton#ghost {{
        border: 1px solid {border}; border-radius: 15px; padding: 6px 14px; color: {text};
    }}
    QPushButton#ghost:hover {{ border-color: {accent}; color: {accent}; }}
    QPushButton#primary {{
        background: {accent}; color: {text}; border-radius: 6px; padding: 8px 16px; font-weight: 650;
    }}
    QPushButton#primary:hover {{ background: {"#C8402A" if accent.upper() == "#E5533D" else text}; color: #FFFFFF; }}
    QPushButton#danger {{
        background: rgba(255,95,87,0.14); color: #FF6B63; border: 1px solid rgba(255,95,87,0.35);
        border-radius: 15px; padding: 5px 13px; font-weight: 600;
    }}
    QPushButton#danger:hover {{ background: rgba(255,95,87,0.26); }}
    QPushButton#iconBtn {{ color: {muted}; border-radius: 10px; padding: 0px; min-width: 30px; min-height: 30px; max-width: 30px; max-height: 30px; font-size: {base}px; }}
    QPushButton#iconBtn:hover {{ background: rgba(255,255,255,0.08); color: {text}; }}
    QPushButton#iconBtn:checked {{ background: rgba(255,255,255,0.10); color: {accent}; }}
    QPushButton#copyBtn {{ color: {muted}; border: 1px solid {border}; border-radius: 12px; padding: 3px 10px; font-size: {tiny}px; }}
    QPushButton#copyBtn:hover {{ color: {text}; border-color: {accent}; }}

    QPushButton#sourceCard {{
        background: rgba(255,255,255,0.04); border: 1px solid {border}; border-radius: 14px;
        padding: 18px; text-align: left; font-size: {base}px;
    }}
    QPushButton#sourceCard:hover {{ border-color: {accent}; background: rgba(255,255,255,0.06); }}

    QPushButton#themeChip {{
        background: rgba(255,255,255,0.04); border: 1px solid {border}; border-radius: 10px;
        padding: 10px; color: {text}; font-size: {small}px;
    }}
    QPushButton#themeChip:hover {{ border-color: {accent}; }}
    QPushButton#themeChip:checked {{ border: 2px solid {accent}; background: rgba(255,255,255,0.08); }}

    QComboBox {{
        background: rgba(255,255,255,0.05); border: 1px solid {border}; border-radius: 10px;
        padding: 5px 30px 5px 12px; min-width: 120px; font-size: {small}px;
    }}
    QComboBox:hover {{ border-color: {accent}; }}
    QComboBox::drop-down {{ border: none; width: 24px; }}
    QComboBox QAbstractItemView {{
        background: {card}; border: 1px solid {border}; selection-background-color: {accent};
        selection-color: {bg}; outline: none; padding: 4px;
    }}

    QLineEdit#search {{
        background: rgba(255,255,255,0.05); border: 1px solid {border}; border-radius: 10px;
        padding: 7px 12px; font-size: {small}px;
    }}
    QLineEdit#search:focus {{ border-color: {accent}; }}

    QFrame#appRow {{ background: transparent; border: 1px solid transparent; border-radius: 10px; }}
    QFrame#appRow:hover {{ background: rgba(255,255,255,0.05); border-color: {border}; }}
    QLabel#appRowName {{ font-size: {small}px; font-weight: 600; }}
    QLabel#appRowSub {{ color: {muted}; font-size: {tiny}px; }}
    QLabel#appRowFallbackIcon {{ background: rgba(255,255,255,0.08); border-radius: 8px; font-weight: 650; }}
    QLabel#badgePlaying {{ color: #34D399; background: rgba(52,211,153,0.12); border-radius: 9px; padding: 3px 9px; font-size: {tiny}px; font-weight: 600; }}
    QLabel#badgeMuted {{ color: {muted}; background: rgba(255,255,255,0.05); border-radius: 9px; padding: 3px 9px; font-size: {tiny}px; }}

    QScrollArea {{ background: transparent; border: none; }}
    QWidget#rowsHost {{ background: transparent; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 4px 2px 4px 2px; }}
    QScrollBar::handle:vertical {{ background: rgba(255,255,255,0.14); border-radius: 4px; min-height: 36px; }}
    QScrollBar::handle:vertical:hover {{ background: rgba(255,255,255,0.26); }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}

    QSlider::groove:horizontal {{ height: 4px; background: {border}; border-radius: 2px; }}
    QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}
    QSlider::handle:horizontal {{ background: {text}; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}

    QSpinBox {{
        background: rgba(255,255,255,0.05); border: 1px solid {border}; border-radius: 10px;
        padding: 5px 10px; font-size: {small}px;
    }}
    QLineEdit {{
        background: rgba(255,255,255,0.05); border: 1px solid {border}; border-radius: 10px;
        padding: 5px 10px; font-size: {small}px;
    }}
    QLineEdit:focus {{ border-color: {accent}; }}
    QPushButton#hotkeyEdit {{
        background: rgba(255,255,255,0.05); border: 1px solid {border}; border-radius: 10px;
        padding: 5px 12px; color: {text}; font-size: {small}px; font-weight: 600; min-width: 150px;
    }}
    QPushButton#hotkeyEdit:hover {{ border-color: {accent}; }}
    QPushButton#hotkeyEdit[recording="true"] {{ border: 1px solid {accent}; color: {accent}; background: rgba(255,255,255,0.09); }}
    QCheckBox {{ spacing: 9px; font-size: {small}px; }}
    QCheckBox::indicator {{ width: 16px; height: 16px; border-radius: 5px; border: 1px solid {border}; background: rgba(255,255,255,0.05); }}
    QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; }}
    QDialog {{ background: {card}; }}
    QFrame#rail {{ background: {card}; border: 1px solid {border}; border-radius: 12px; }}
    QLabel#logo {{ background: {accent}; color: #FFFFFF; border-radius: 8px; font-size: 17px; font-weight: 700; }}
    QPushButton#railBtn {{ background: transparent; border: 1px solid transparent; border-radius: 8px; color: {muted}; font-size: 16px; min-width: 40px; max-width: 40px; min-height: 40px; max-height: 40px; padding: 0px; }}
    QPushButton#railBtn:hover {{ background: rgba(255,255,255,0.06); color: {text}; }}
    QPushButton#railBtn:checked {{ background: rgba(255,255,255,0.10); color: {text}; border: 1px solid {border}; }}
    QFrame#body {{ background: {card}; border: 1px solid {border}; border-radius: 12px; }}
    QFrame#row {{ background: rgba(255,255,255,0.025); border: 1px solid {border}; border-radius: 8px; }}
    QFrame#copyCell {{ background: transparent; border: 1px solid transparent; border-radius: 6px; }}
    QFrame#copyCell[hovered="true"] {{ background: rgba(255,255,255,0.03); border: 1px solid {border}; }}
    QFrame#copyCell[copied="true"] {{ border: 1px solid {accent}; background: rgba(229,83,61,0.12); }}
    QLabel#copyHintBadge {{
        background: #242424; color: {muted}; border: 1px solid {border};
        border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 600; letter-spacing: 0.4px;
    }}
    QFrame#toastPill {{
        background: {card}; border: 1px solid {accent}; border-radius: 6px;
    }}
    QLabel#toastCheck {{ color: {accent}; font-size: 12px; font-weight: 700; }}
    QLabel#toastText {{ color: {text}; font-size: 12px; font-weight: 600; letter-spacing: 0.4px; }}
    QFrame#appRow {{ border-radius: 8px; }}
    QPushButton#iconBtn {{ border-radius: 8px; }}
    """


def pick_font(family_list: str, size: int) -> QFont:
    return make_font(family_list, size)


# ---------------------------------------------------------------- bridge

class AppBridge(QObject):
    """Thread-safe signals: worker threads emit, the GUI thread receives."""
    orig_signal = pyqtSignal(int, str, bool)
    trans_signal = pyqtSignal(int, str, bool)
    trans_error_signal = pyqtSignal(str)
    status_signal = pyqtSignal(str)
    level_signal = pyqtSignal(float)
    device_signal = pyqtSignal(str)
    toggle_lock_signal = pyqtSignal()
    action_signal = pyqtSignal(str)
    restart_done_signal = pyqtSignal(int, object)
    pipe_pulse_signal = pyqtSignal(str)
    pipe_error_signal = pyqtSignal(str, str)


# ---------------------------------------------------------------- transcript

class ToastPill(QFrame):
    """Non-blocking matte Pravda toast anchored near the top-right corner of the app window."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("toastPill")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(6)
        self._check = QLabel("✓", self)
        self._check.setObjectName("toastCheck")
        self._lbl = QLabel("Copied", self)
        self._lbl.setObjectName("toastText")
        lay.addWidget(self._check)
        lay.addWidget(self._lbl)

        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)

        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._fade_out)

        self._anim = QPropertyAnimation(self._effect, b"opacity", self)
        self._anim.setDuration(280)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.finished.connect(self._on_anim_done)
        self.hide()

    def show_message(self, text: str = "Copied", hold_ms: int = 1050, show_check: bool = True):
        self._hold_timer.stop()
        self._anim.stop()
        self._check.setVisible(show_check)
        self._lbl.setText(text)
        self.adjustSize()
        self.reposition()
        self._effect.setOpacity(1.0)
        self.show()
        self.raise_()
        self._hold_timer.start(hold_ms)

    def reposition(self):
        par = self.parentWidget()
        if par is None:
            return
        header = getattr(par, "header", None)
        top_y = (header.geometry().bottom() + 8) if header is not None else 68
        x = max(12, par.width() - self.width() - 20)
        self.move(x, top_y)

    def _fade_out(self):
        self._anim.stop()
        self._anim.setStartValue(float(self._effect.opacity()))
        self._anim.setEndValue(0.0)
        self._anim.start()

    def _on_anim_done(self):
        if self._effect.opacity() <= 0.01:
            self.hide()


class CopyableCell(QFrame):
    """One side (original or translation) of a transcript row with hover 'Click to copy' badge."""

    clicked = pyqtSignal()

    def __init__(self, label: QLabel, parent=None):
        super().__init__(parent)
        self.label = label
        self.label.setParent(self)
        self._press_pos = None
        self._hovered = False
        self.setObjectName("copyCell")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(0)
        lay.addWidget(self.label, 1)

        self.hint_badge = QLabel("Click to copy", self)
        self.hint_badge.setObjectName("copyHintBadge")
        self.hint_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hint_badge.adjustSize()
        self.hint_badge.hide()

        self.label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.label.installEventFilter(self)

    def _has_copyable_text(self) -> bool:
        txt = (self.label.text() or "").strip()
        return bool(txt and txt != "…")

    def _position_badge(self):
        self.hint_badge.adjustSize()
        x = max(4, self.width() - self.hint_badge.width() - 6)
        y = max(4, self.height() - self.hint_badge.height() - 4)
        self.hint_badge.move(x, y)

    def _set_hovered(self, hovered: bool):
        show = bool(hovered) and self._has_copyable_text()
        if self._hovered != show:
            self._hovered = show
            self.setProperty("hovered", show)
            self.style().unpolish(self)
            self.style().polish(self)
        if show:
            self._position_badge()
            self.hint_badge.show()
            self.hint_badge.raise_()
        else:
            self.hint_badge.hide()

    def flash_copied(self):
        self.setProperty("copied", True)
        self.style().unpolish(self)
        self.style().polish(self)
        QTimer.singleShot(520, self._clear_copied)

    def _clear_copied(self):
        try:
            self.setProperty("copied", False)
            self.style().unpolish(self)
            self.style().polish(self)
        except RuntimeError:
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.hint_badge.isVisible():
            self._position_badge()

    def enterEvent(self, event):
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hovered(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            delta = (event.position().toPoint() - self._press_pos).manhattanLength()
            self._press_pos = None
            if delta < 6 and self._has_copyable_text():
                self.clicked.emit()
        super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event):
        if obj is self.label:
            et = event.type()
            if et == QEvent.Type.Enter:
                self._set_hovered(True)
            elif et == QEvent.Type.Leave:
                # Only hide if pointer actually left the outer cell too.
                if not self.rect().contains(self.mapFromGlobal(self.cursor().pos())):
                    self._set_hovered(False)
            elif et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._press_pos = self.label.mapTo(self, event.position().toPoint())
            elif et == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                if self._press_pos is not None:
                    cur = self.label.mapTo(self, event.position().toPoint())
                    delta = (cur - self._press_pos).manhattanLength()
                    self._press_pos = None
                    if delta < 6 and not self.label.hasSelectedText() and self._has_copyable_text():
                        self.clicked.emit()
        return super().eventFilter(obj, event)


class TranscriptView(QWidget):
    """
    Bilingual transcript: one row per sentence, original on the left, translation on the right.
    Hovering either side shows a subtle 'Click to copy' pill; clicking copies that side's text.
    """

    row_copied = pyqtSignal(str)

    def __init__(self, limit: int, parent=None):
        super().__init__(parent)
        self.limit = int(limit)
        self.rows = {}          # sid -> row dict
        self.floor = 0          # sentence ids <= floor were cleared or trimmed; ignored from now on
        self.max_sid = 0
        self.follow = True      # True while the user sits at the bottom

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.host = QWidget(self.scroll)
        self.host.setObjectName("rowsHost")
        self.host_layout = QVBoxLayout(self.host)
        self.host_layout.setContentsMargins(16, 14, 16, 14)
        self.host_layout.setSpacing(12)
        self.host_layout.addStretch(1)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll)

        sb = self.scroll.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll)
        sb.rangeChanged.connect(self._on_range)

        self.empty_hint = QLabel("Speech will appear here", self.host)
        self.empty_hint.setObjectName("muted")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.host_layout.insertWidget(0, self.empty_hint)

    # -- auto-scroll: keep the newest text in view unless the user scrolled up
    def _on_scroll(self, value: int):
        sb = self.scroll.verticalScrollBar()
        self.follow = value >= sb.maximum() - 6

    def _on_range(self, _lo: int, hi: int):
        if self.follow:
            self.scroll.verticalScrollBar().setValue(hi)

    # -- row construction
    def _make_label(self, object_name: str) -> QLabel:
        lbl = QLabel(self.host)
        lbl.setObjectName(object_name)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return lbl

    def _new_row(self, sid: int) -> dict:
        self.empty_hint.hide()
        widget = QFrame(self.host)
        widget.setObjectName("row")
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(8)

        orig = self._make_label("orig")
        trans = self._make_label("trans")
        trans.setText("…")
        trans.setProperty("placeholder", True)

        orig_cell = CopyableCell(orig, widget)
        trans_cell = CopyableCell(trans, widget)

        sep = QFrame(widget)
        sep.setObjectName("divider")
        sep.setFixedWidth(1)

        layout.addWidget(orig_cell, 1)
        layout.addWidget(sep)
        layout.addWidget(trans_cell, 1)

        # insert before the trailing stretch
        self.host_layout.insertWidget(self.host_layout.count() - 1, widget)
        row = {
            "widget": widget,
            "orig": orig,
            "trans": trans,
            "orig_cell": orig_cell,
            "trans_cell": trans_cell,
            "orig_final": False,
            "trans_final": False,
            "orig_text": "",
            "trans_text": "",
        }
        orig_cell.clicked.connect(lambda r=row: self._copy_cell(r, "orig"))
        trans_cell.clicked.connect(lambda r=row: self._copy_cell(r, "trans"))
        self.rows[sid] = row
        return row

    def _copy_cell(self, row: dict, kind: str):
        key = "orig_text" if kind == "orig" else "trans_text"
        text = (row.get(key) or "").strip()
        if not text or text == "…":
            return
        QApplication.clipboard().setText(text)
        cell_key = "orig_cell" if kind == "orig" else "trans_cell"
        row[cell_key].flash_copied()
        self.row_copied.emit(text)

    @staticmethod
    def _set_text(label: QLabel, text: str, draft: bool, placeholder: bool = False):
        label.setText(text)
        label.setProperty("draft", draft)
        label.setProperty("placeholder", placeholder)
        label.style().unpolish(label)
        label.style().polish(label)

    # -- public API
    def is_empty(self) -> bool:
        return not self.rows

    def upsert(self, kind: str, sid: int, text: str, is_final: bool):
        if not text or sid <= self.floor:
            return
        row = self.rows.get(sid)
        if row is None:
            row = self._new_row(sid)
            self.max_sid = max(self.max_sid, sid)

        if kind == "orig":
            if row["orig_final"]:
                return
            row["orig_text"] = text
            self._set_text(row["orig"], text, draft=not is_final)
            row["orig_final"] = is_final
        else:
            if row["trans_final"]:
                return
            row["trans_text"] = text
            self._set_text(row["trans"], text, draft=not is_final)
            row["trans_final"] = is_final

        self._trim()

    def set_limit(self, limit: int):
        self.limit = int(limit)
        self._trim()

    def _trim(self):
        if self.limit <= 0:
            return
        while len(self.rows) > self.limit:
            # Prefer removing the oldest finalized sentence first so the active line stays visible.
            evict_sid = next((sid for sid, r in self.rows.items() if r["orig_final"]), None)
            if evict_sid is None:
                # Never let abandoned unfinalized drafts block trimming indefinitely:
                # evict an older unfinalized draft (or the oldest row once past limit + 2).
                oldest_sid = next(iter(self.rows))
                if oldest_sid < self.max_sid or len(self.rows) > self.limit + 2:
                    evict_sid = oldest_sid
                else:
                    break
            self._remove_row(evict_sid)

    def _remove_row(self, sid: int):
        row = self.rows.pop(sid)
        self.host_layout.removeWidget(row["widget"])
        row["widget"].deleteLater()
        self.floor = max(self.floor, sid)

    def clear(self):
        for sid in list(self.rows):
            self._remove_row(sid)
        self.floor = max(self.floor, self.max_sid)
        self.follow = True
        self.empty_hint.show()

    def copy_text(self, kind: str) -> str:
        key = "orig_text" if kind == "orig" else "trans_text"
        return "\n".join(r[key] for r in self.rows.values() if r[key]).strip()

    def last_translation(self) -> str:
        for sid in reversed(list(self.rows)):
            if self.rows[sid]["trans_final"] and self.rows[sid]["trans_text"]:
                return self.rows[sid]["trans_text"]
        return ""


# ---------------------------------------------------------------- main window

class PravdaWindow(QWidget):
    RESIZE_MIN = QSize(760, 440)
    INFINITE_SLIDER_VAL = 101

    def __init__(self):
        super().__init__()
        self.settings = load_settings()
        self.is_locked = False
        self.capture_thread = None
        self.transcriber_thread = None
        self.active_source = None
        self.device_label = "CPU"
        self.sentence_counter = SentenceIdCounter()
        self.audio_queue = AudioPacketQueue(max_finals=40)
        self.capture_is_mic = False
        self._normal_geometry = None
        self._snap_state = None  # None | "max" | "left" | "right"
        self._hidden_sids = {}   # insertion-ordered bounded set (max 500)
        self._orig_by_sid = {}   # bounded original-line cache for CC overlay (max 100)
        self._last_cc_sid = None
        self._restarting = False
        self._instance_guard = None
        self._startup_update_worker = None
        self.tutorial = None
        self._selected_mic_device = None
        self._restart_lock = threading.Lock()
        self._restart_gen = 0
        self._restart_thread = None
        self.speaker = tts.Speaker()
        self._hotkey_handles = []
        self._hotkey_error = ""
        self._sync_speaker()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(350)
        self._save_timer.timeout.connect(lambda: save_settings(self.settings))

        self.bridge = AppBridge()

        self.setObjectName("root")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowTitle("Pravda Translations")
        scr = self.screen() or QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1280, 720)
        min_w = min(self.RESIZE_MIN.width(), max(540, avail.width() - 24))
        min_h = min(self.RESIZE_MIN.height(), max(360, avail.height() - 24))
        init_w = min(int(self.settings.get("window_width", 1120)), max(min_w, avail.width() - 24))
        init_h = min(int(self.settings.get("window_height", 640)), max(min_h, avail.height() - 24))
        self.setMinimumSize(min_w, min_h)
        self.resize(init_w, init_h)

        self._build_ui()
        self.caption_overlay = CaptionOverlayWindow(self.settings)
        self.caption_overlay.positionChanged.connect(self._on_cc_position_changed)
        self.toast = ToastPill(self)
        self.transcript.row_copied.connect(lambda _t: self.toast.show_message("Copied"))
        self.bridge.orig_signal.connect(self._on_orig)
        self.bridge.trans_signal.connect(self._on_trans)
        self.bridge.trans_error_signal.connect(self._on_trans_error)
        self.bridge.status_signal.connect(self._on_status)
        self.bridge.level_signal.connect(self.level_meter.set_level)
        self.bridge.device_signal.connect(self._set_device)
        self.bridge.toggle_lock_signal.connect(self._toggle_click_through)
        self.bridge.action_signal.connect(self._on_action)
        self.bridge.restart_done_signal.connect(self._on_restart_done)
        self._apply_style()
        self.setWindowOpacity(float(self.settings.get("opacity", 0.96)))
        if self.settings.get("always_on_top", False):
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            self.pin_btn.setChecked(True)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(5000)
        self._refresh_timer.timeout.connect(self._refresh_apps_if_changed)

        self._bind_hotkeys()

        self.setMouseTracking(True)
        self._resizing_cursor_active = False
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self)

        self._show_picker()
        src_init = self.src_combo.currentData() or "auto"
        tgt_init = self.tgt_combo.currentData() or "en"
        if src_init != "auto" and src_init == tgt_init:
            self._set_status("Source and target languages are the same", "error")
        else:
            self._set_status("Choose a sound source to start", "idle")
        self._set_device("CUDA" if self._cuda_available() else "CPU")

    # ------------------------------------------------------------ UI build
    @staticmethod
    def _cuda_available() -> bool:
        try:
            return ctranslate2.get_cuda_device_count() > 0
        except Exception:
            return False

    def _build_ui(self):
        outer = QHBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        outer.addWidget(self._build_rail())
        root = QVBoxLayout()
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        outer.addLayout(root, 1)

        # -- header (minimal: starts directly with language pair, no app title text)
        self.header = DragArea(self)
        self.header.setFixedHeight(60)
        h = QHBoxLayout(self.header)
        h.setContentsMargins(14, 6, 10, 6)
        h.setSpacing(10)

        self.src_combo = QComboBox(self.header)
        for name, code in SRC_LANGUAGES:
            self.src_combo.addItem(name, code)
        self._select_data(self.src_combo, self.settings.get("src_lang", "auto"))
        self.src_combo.currentIndexChanged.connect(self._on_language_changed)
        h.addWidget(self.src_combo)

        arrow = QLabel("→", self.header)
        arrow.setObjectName("muted")
        h.addWidget(arrow)

        self.tgt_combo = QComboBox(self.header)
        for name, code in TGT_LANGUAGES:
            self.tgt_combo.addItem(name, code)
        self._select_data(self.tgt_combo, self.settings.get("tgt_lang", "en"))
        self.tgt_combo.currentIndexChanged.connect(self._on_language_changed)
        h.addWidget(self.tgt_combo)

        h.addStretch(1)

        self.lock_badge = QLabel("Locked · click-through", self.header)
        self.lock_badge.setObjectName("lockBadge")
        self.lock_badge.hide()
        h.addWidget(self.lock_badge)

        self.level_meter = LevelMeter(self.settings["accent_color"], self.header)
        h.addWidget(self.level_meter)

        # Standard Windows button order: Pin · Minimize (—) · Maximize (□) · Close (×)
        self.pin_btn = IconButton("pin", self.header, checkable=True)
        self.pin_btn.setToolTip("Always on top")
        self.pin_btn.clicked.connect(self._toggle_always_on_top)
        h.addWidget(self.pin_btn)

        self.min_btn = IconButton("min", self.header)
        self.min_btn.setToolTip("Minimize")
        self.min_btn.clicked.connect(self.showMinimized)
        h.addWidget(self.min_btn)

        self.max_btn = IconButton("max", self.header)
        self.max_btn.setToolTip("Maximize / Restore")
        self.max_btn.clicked.connect(self._toggle_maximize)
        h.addWidget(self.max_btn)

        self.close_btn = IconButton("close", self.header)
        self.close_btn.setToolTip("Close")
        self.close_btn.clicked.connect(self.close)
        h.addWidget(self.close_btn)

        root.addWidget(self.header)

        # -- optional startup update banner (hidden by default; takes zero space when up to date)
        self.update_banner = UpdateNotificationBanner(self)
        self.update_banner.updateClicked.connect(self._on_update_banner_clicked)
        root.addWidget(self.update_banner)

        # -- body card
        self.body = QFrame(self)
        self.body.setObjectName("body")
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(14, 14, 14, 14)
        body_layout.setSpacing(0)

        self.stack = QStackedWidget(self.body)
        body_layout.addWidget(self.stack)
        root.addWidget(self.body, 1)

        self.picker_page = self._build_picker_page()
        self.live_page = self._build_live_page()
        self.stack.addWidget(self.picker_page)
        self.stack.addWidget(self.live_page)

        # -- footer: single minimal lower-left "Keep chats" slider (right-most tick = Infinite)
        footer = QHBoxLayout()
        footer.setContentsMargins(10, 6, 10, 4)
        footer.setSpacing(12)

        raw_limit = self.settings.get("history_limit", 20)
        limit_val = 0 if raw_limit in (None, 0) else max(0, int(raw_limit))
        slider_init = self.INFINITE_SLIDER_VAL if limit_val <= 0 else max(5, min(100, limit_val))
        self.footer_limit_lbl = QLabel(
            "Keep chats: Infinite" if limit_val <= 0 else f"Keep last {limit_val} chats", self
        )
        self.footer_limit_lbl.setObjectName("muted")
        footer.addWidget(self.footer_limit_lbl)

        self.history_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.history_slider.setRange(5, self.INFINITE_SLIDER_VAL)
        self.history_slider.setSingleStep(1)
        self.history_slider.setValue(slider_init)
        self.history_slider.setFixedWidth(136)
        self.history_slider.setToolTip("Keep last N chats (far right = Infinite)")
        self.history_slider.valueChanged.connect(self._on_history_slider_changed)
        footer.addWidget(self.history_slider)

        footer.addStretch(1)
        root.addLayout(footer)

    def _build_rail(self) -> QWidget:
        rail = QFrame(self)
        rail.setObjectName("rail")
        rail.setFixedWidth(68)
        v = QVBoxLayout(rail)
        v.setContentsMargins(0, 16, 0, 16)
        v.setSpacing(12)
        v.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        logo_path = os.path.join(BUNDLE_DIR, "assets", "Pravda Translations.png")
        self.rail_logo = LogoButton(logo_path, rail)
        self.rail_logo.clicked.connect(self._go_live)
        v.addWidget(self.rail_logo)
        v.addSpacing(10)
        self.rail_apps = IconButton("source", rail, checkable=True, size=40)
        self.rail_apps.setToolTip("Choose a sound source")
        self.rail_apps.clicked.connect(self._show_picker)
        v.addWidget(self.rail_apps)
        self.rail_cc = IconButton("cc", rail, checkable=True, size=40)
        self.rail_cc.setToolTip("Closed captions overlay (main display)")
        self.rail_cc.setChecked(bool(self.settings.get("cc_enabled", False)))
        self.rail_cc.clicked.connect(self._toggle_cc)
        v.addWidget(self.rail_cc)
        v.addStretch(1)
        self.rail_settings = IconButton("gear", rail, size=40)
        self.rail_settings.setToolTip("Settings")
        self.rail_settings.clicked.connect(self._open_settings)
        v.addWidget(self.rail_settings)
        return rail

    def _go_live(self):
        if self.transcript_active():
            self._show_live()
        else:
            self._show_picker()

    def transcript_active(self) -> bool:
        return self.capture_thread is not None or not self.transcript.is_empty()

    def _build_picker_page(self) -> QWidget:
        page = QWidget(self.stack)
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)

        # Left: whole computer + microphone selector
        left = QFrame(page)
        left.setObjectName("card")
        left.setFixedWidth(300)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(20, 20, 20, 20)
        lv.setSpacing(10)
        title = QLabel("Audio sources", left)
        title.setObjectName("emptyTitle")
        lv.addWidget(title)
        desc = QLabel("Translate all sound playing through your speakers or headphones, "
                      "or pick a microphone below.", left)
        desc.setObjectName("subtitle")
        desc.setWordWrap(True)
        lv.addWidget(desc)
        self.btn_desktop = QPushButton("Listen to computer sound", left)
        self.btn_desktop.setObjectName("primary")
        self.btn_desktop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_desktop.clicked.connect(self._start_desktop_loopback)
        lv.addWidget(self.btn_desktop)

        lv.addSpacing(8)
        mic_lbl = QLabel("MICROPHONE", left)
        mic_lbl.setObjectName("sectionLabel")
        lv.addWidget(mic_lbl)

        self.mic_combo = QComboBox(left)
        self.mic_combo.setToolTip("Select microphone input device")
        self.mic_combo.currentIndexChanged.connect(self._on_mic_combo_changed)
        lv.addWidget(self.mic_combo)

        self.btn_mic = QPushButton("🎙  Translate my voice", left)
        self.btn_mic.setObjectName("ghost")
        self.btn_mic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mic.setToolTip("Speech from the selected microphone, translated live")
        self.btn_mic.clicked.connect(self._start_mic)
        lv.addWidget(self.btn_mic)
        lv.addStretch(1)
        row.addWidget(left)

        # Right: one application
        right = QFrame(page)
        right.setObjectName("card")
        rv = QVBoxLayout(right)
        rv.setContentsMargins(20, 18, 16, 16)
        rv.setSpacing(10)

        head = QHBoxLayout()
        ttl = QVBoxLayout()
        ttl.setSpacing(2)
        t1 = QLabel("One application", right)
        t1.setObjectName("emptyTitle")
        t2 = QLabel("Only that app's audio is translated. Everything else is ignored.", right)
        t2.setObjectName("subtitle")
        ttl.addWidget(t1)
        ttl.addWidget(t2)
        head.addLayout(ttl, 1)
        self.btn_refresh = QPushButton("⟳  Refresh", right)
        self.btn_refresh.setObjectName("ghost")
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.clicked.connect(lambda: self._populate_apps(force=True))
        head.addWidget(self.btn_refresh, 0, Qt.AlignmentFlag.AlignTop)
        rv.addLayout(head)

        self.search = QLineEdit(right)
        self.search.setObjectName("search")
        self.search.setPlaceholderText("Search apps…")
        self.search.textChanged.connect(self._filter_apps)
        rv.addWidget(self.search)

        self.apps_scroll = QScrollArea(right)
        self.apps_scroll.setWidgetResizable(True)
        self.apps_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.apps_host = QWidget(self.apps_scroll)
        self.apps_host.setObjectName("rowsHost")
        self.apps_layout = QVBoxLayout(self.apps_host)
        self.apps_layout.setContentsMargins(0, 0, 4, 0)
        self.apps_layout.setSpacing(4)
        self.apps_layout.addStretch(1)
        self.apps_scroll.setWidget(self.apps_host)
        rv.addWidget(self.apps_scroll, 1)

        self.apps_empty = QLabel("", right)
        self.apps_empty.setObjectName("muted")
        self.apps_empty.setWordWrap(True)
        self.apps_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rv.addWidget(self.apps_empty)

        row.addWidget(right, 1)
        self._app_signature = None
        return page

    def _build_live_page(self) -> QWidget:
        page = QWidget(self.stack)
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)

        # Column headers
        head = QHBoxLayout()
        head.setContentsMargins(16, 0, 16, 0)
        head.setSpacing(18)
        self.col_orig = QLabel("ORIGINAL", page)
        self.col_orig.setObjectName("colTitle")
        self.col_trans = QLabel("TRANSLATION", page)
        self.col_trans.setObjectName("colTitleTrans")
        head.addWidget(self.col_orig, 1)
        head.addSpacing(1)
        head.addWidget(self.col_trans, 1)
        v.addLayout(head)

        raw_limit = self.settings.get("history_limit", 20)
        init_limit = 0 if raw_limit in (None, 0) else max(0, int(raw_limit))
        self.transcript = TranscriptView(init_limit, page)
        v.addWidget(self.transcript, 1)

        bar = QHBoxLayout()
        bar.setContentsMargins(12, 0, 12, 0)
        bar.setSpacing(8)
        bar.addStretch(1)

        self.clear_btn = QPushButton("Clear chat", page)
        self.clear_btn.setObjectName("ghost")
        self.clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_btn.clicked.connect(self._clear_chat)
        bar.addWidget(self.clear_btn)
        v.addLayout(bar)
        self._update_limit_label()
        return page

    # ------------------------------------------------------------ styling
    def _apply_style(self):
        self.setStyleSheet(build_stylesheet(self.settings))
        self.setFont(pick_font(self.settings.get("font_family", ""), int(self.settings.get("font_size", 15))))
        self.level_meter.set_accent(self.settings["accent_color"])
        for btn in self.findChildren(IconButton):
            btn.set_colors(self.settings["muted_color"], self.settings["accent_color"])
        self.rail_logo.set_colors(self.settings["muted_color"], self.settings["accent_color"])
        if hasattr(self, "caption_overlay"):
            self.caption_overlay.apply_theme(self.settings)
        if hasattr(self, "update_banner"):
            self.update_banner.apply_theme(self.settings)
        self._refresh_device_badge()
        self._update_limit_label()

    def set_instance_guard(self, guard: SingleInstanceGuard):
        self._instance_guard = guard
        if guard is not None:
            guard.showRequested.connect(self._bring_to_front)

    def _bring_to_front(self):
        self.setWindowState(
            (self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive
        )
        self.show()
        self.raise_()
        self.activateWindow()
        try:
            if os.name == "nt":
                ctypes.windll.user32.SetForegroundWindow(int(self.winId()))
        except Exception:
            pass

    def _cancel_startup_update_check(self):
        if self._startup_update_worker is not None:
            self._startup_update_worker.cancel()
            self._startup_update_worker = None

    def start_startup_update_check(self):
        if self._startup_update_worker is not None or self._restarting:
            return
        worker = UpdateCheckWorker(APP_VERSION, GITHUB_REPO, parent=self)
        worker.finished.connect(self._on_startup_update_check_done)
        self._startup_update_worker = worker
        worker.start()

    def _on_startup_update_check_done(self, result: dict):
        self._startup_update_worker = None
        if self._restarting or not hasattr(self, "update_banner"):
            return
        if result.get("status") == "update_available":
            self.update_banner.show_update(
                result.get("latest_version") or "",
                result.get("url") or RELEASES_URL,
            )

    def _on_update_banner_clicked(self, url: str):
        try:
            webbrowser.open(url or RELEASES_URL)
        except Exception as e:
            logger.warning("Could not open update URL %s: %s", url, e)
        if hasattr(self, "toast"):
            self.toast.show_message("Opening update page…", hold_ms=1800, show_check=False)

    def _on_cc_position_changed(self, x: int, y: int):
        self.settings["cc_custom_pos"] = True
        self.settings["cc_x"] = int(x)
        self.settings["cc_y"] = int(y)
        self._schedule_save()

    def _on_cc_drag_mode_changed(self, enabled: bool):
        if not hasattr(self, "caption_overlay"):
            return
        on = bool(enabled)
        if on and not self.caption_overlay.is_enabled():
            self.settings["cc_enabled"] = True
            self.rail_cc.setChecked(True)
            self.caption_overlay.set_enabled(True)
            self._schedule_save()
        self.caption_overlay.set_drag_mode(on)

    def _on_cc_reset_position(self):
        self.settings["cc_custom_pos"] = False
        self.settings["cc_x"] = None
        self.settings["cc_y"] = None
        if hasattr(self, "caption_overlay"):
            self.caption_overlay.apply_theme(self.settings)
        self._schedule_save()

    def restore_cc_state(self):
        """Activates the floating CC bar only after the splash screen has closed."""
        enabled = bool(self.settings.get("cc_enabled", False))
        self.rail_cc.setChecked(enabled)
        self.caption_overlay.set_enabled(enabled)

    def _toggle_cc(self):
        enabled = self.rail_cc.isChecked()
        self.settings["cc_enabled"] = enabled
        self.caption_overlay.set_enabled(enabled)
        self._schedule_save()

    def _update_limit_label(self):
        raw = self.settings.get("history_limit", 20)
        n = 0 if raw in (None, 0) else max(0, int(raw))
        txt = "Keep chats: Infinite" if n <= 0 else f"Keep last {n} chats"
        if hasattr(self, "footer_limit_lbl"):
            self.footer_limit_lbl.setText(txt)
        if hasattr(self, "history_slider"):
            target_slider = self.INFINITE_SLIDER_VAL if n <= 0 else max(5, min(100, n))
            if self.history_slider.value() != target_slider:
                self.history_slider.blockSignals(True)
                self.history_slider.setValue(target_slider)
                self.history_slider.blockSignals(False)

    def _on_history_slider_changed(self, value: int):
        slider_val = int(value)
        limit = 0 if slider_val >= self.INFINITE_SLIDER_VAL else slider_val
        self.settings["history_limit"] = limit
        self.transcript.set_limit(limit)
        self._update_limit_label()
        self._schedule_save()

    def _set_status(self, text: str, state: str = "idle"):
        if state == "error":
            logger.warning("Status error: %s", text)
            if hasattr(self, "toast"):
                self.toast.show_message(text, hold_ms=2200, show_check=False)
        else:
            logger.info("Status [%s]: %s", state, text)

    def _set_device(self, dev: str):
        self.device_label = "GPU" if "CUDA" in (dev or "").upper() else "CPU"
        self._refresh_device_badge()

    def _refresh_device_badge(self):
        pass

    def _effective_model_label(self) -> str:
        m = self.settings.get("whisper_model", "auto")
        if m != "auto":
            return m
        if self.transcriber_thread is not None and getattr(self.transcriber_thread, "loaded_model_name", None):
            return self.transcriber_thread.loaded_model_name
        return "large-v3-turbo" if self._cuda_available() else "small"

    @staticmethod
    def _select_data(combo: QComboBox, code: str):
        idx = combo.findData(code)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    # ------------------------------------------------------------ pages
    def _show_picker(self):
        self.stack.setCurrentWidget(self.picker_page)
        self.rail_apps.setChecked(True)
        self.rail_logo.set_active(False)
        self._populate_apps(force=True)
        self._refresh_timer.start()

    def _show_live(self):
        self._refresh_timer.stop()
        self.stack.setCurrentWidget(self.live_page)
        self.rail_logo.set_active(True)
        self.rail_apps.setChecked(False)
        self._update_column_titles()

    def _update_column_titles(self):
        self.col_orig.setText(f"ORIGINAL · {self.src_combo.currentText().upper()}")
        self.col_trans.setText(f"TRANSLATION · {self.tgt_combo.currentText().upper()}")

    def _populate_mics(self):
        if not hasattr(self, "mic_combo"):
            return
        prev_idx = self._selected_mic_device["index"] if isinstance(self._selected_mic_device, dict) else None
        try:
            mics = get_input_devices()
        except Exception as e:
            logger.warning("Could not enumerate microphones: %s", e)
            mics = []
        self.mic_combo.blockSignals(True)
        self.mic_combo.clear()
        self.mic_combo.addItem("Default microphone", None)
        select_pos = 0
        for mic in mics:
            label = f"{mic['name']} (default)" if mic.get("is_default") else mic["name"]
            self.mic_combo.addItem(label, mic)
            if prev_idx is not None and mic["index"] == prev_idx:
                select_pos = self.mic_combo.count() - 1
        self.mic_combo.setCurrentIndex(select_pos)
        self.mic_combo.blockSignals(False)
        self._selected_mic_device = self.mic_combo.currentData()

    def _on_mic_combo_changed(self):
        self._selected_mic_device = self.mic_combo.currentData()

    def _populate_apps(self, force: bool = False):
        if force:
            self._populate_mics()
        apps = get_active_audio_apps()
        signature = tuple((a["name"], tuple(a["pids"]), a["active"]) for a in apps)
        if not force and signature == self._app_signature:
            return
        self._app_signature = signature

        while self.apps_layout.count() > 1:
            item = self.apps_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for info in apps:
            row = AppRow(info, self.apps_host)
            row.clicked.connect(self._start_app_capture)
            self.apps_layout.insertWidget(self.apps_layout.count() - 1, row)

        self._filter_apps(self.search.text())

    def _refresh_apps_if_changed(self):
        if self.stack.currentWidget() is self.picker_page:
            self._populate_apps(force=False)

    def _filter_apps(self, text: str):
        q = (text or "").strip().lower()
        total = visible = 0
        for i in range(self.apps_layout.count()):
            w = self.apps_layout.itemAt(i).widget()
            if isinstance(w, AppRow):
                total += 1
                hay = f"{w.info['name']} {w.info.get('title', '')}".lower()
                show = (not q) or (q in hay)
                w.setVisible(show)
                visible += int(show)
        if total == 0:
            self.apps_empty.setText("No apps found. Start the app you want to translate, then press Refresh.")
        elif visible == 0:
            self.apps_empty.setText("No apps match your search.")
        else:
            self.apps_empty.setText("")
        self.apps_empty.setVisible(bool(self.apps_empty.text()))

    # ------------------------------------------------------------ capture
    RESTART_KEYS = ("whisper_model", "beam_size", "translator_backend", "local_ct2_model",
                    "deepseek_model", "api_keys", "openai_base_url", "openai_model",
                    "anthropic_model", "ui_scale")
    STYLE_KEYS = ("theme", "bg_color", "card_color", "border_color", "text_color",
                  "muted_color", "accent_color", "trans_color", "font_family",
                  "font_size", "history_limit", "silence_pause", "music_mode",
                  "cc_position", "cc_show_original", "cc_font_size", "cc_width", "cc_height",
                  "cc_custom_pos", "cc_x", "cc_y")

    def _schedule_save(self):
        self._save_timer.start()

    # ------------------------------------------------------------ transcriber
    def _create_transcriber(self, src: str, tgt: str, cfg_snapshot: dict = None) -> TranscriberWorker:
        cfg = cfg_snapshot if cfg_snapshot is not None else self.settings
        err_cb = lambda msg: self.bridge.trans_error_signal.emit(msg)
        return TranscriberWorker(
            audio_queue=self.audio_queue,
            orig_callback=lambda sid, t, f: self.bridge.orig_signal.emit(sid, t, f),
            trans_callback=lambda sid, t, f: self.bridge.trans_signal.emit(sid, t, f),
            status_callback=lambda s: self.bridge.status_signal.emit(s),
            device_callback=lambda d: self.bridge.device_signal.emit(d),
            error_callback=err_cb,
            source_lang=src,
            target_lang=tgt,
            model_name=cfg.get("whisper_model", "auto"),
            beam_size=int(cfg.get("beam_size", 2)),
            translator=make_translator(cfg, error_callback=err_cb),
            music_mode=bool(cfg.get("music_mode", False)),
            initial_prompt=cfg.get("initial_prompt", ""),
            context_assist=bool(cfg.get("context_assist", True)),
            context_window=int(cfg.get("context_window", 4)),
            stt_activity_callback=lambda: self.bridge.pipe_pulse_signal.emit("stt"),
            tl_activity_callback=lambda: self.bridge.pipe_pulse_signal.emit("tl"),
        )

    def _ensure_transcriber(self):
        src = self.src_combo.currentData() or self.settings.get("src_lang") or "auto"
        tgt = self.tgt_combo.currentData() or self.settings.get("tgt_lang") or "en"
        if self.transcriber_thread is None or not self.transcriber_thread.is_alive():
            self.audio_queue.reset_stop()
            self.transcriber_thread = self._create_transcriber(src, tgt)
            self.transcriber_thread.start()
        else:
            self.transcriber_thread.set_languages(src, tgt)
            self.transcriber_thread.set_music_mode(bool(self.settings.get("music_mode", False)))

    def _stop_transcriber(self):
        with self._restart_lock:
            self._restart_gen += 1
            t = self.transcriber_thread
            self.transcriber_thread = None
        if t is None:
            return
        t.stop()
        self.audio_queue.request_stop()
        t.join(timeout=8)

    def _restart_transcriber_async(self, listening: bool):
        """Restarts TranscriberWorker on a background thread so the Qt GUI never freezes."""
        with self._restart_lock:
            self._restart_gen += 1
            gen = self._restart_gen
            old_worker = self.transcriber_thread
            self.transcriber_thread = None

        src = self.src_combo.currentData() or self.settings.get("src_lang") or "auto"
        tgt = self.tgt_combo.currentData() or self.settings.get("tgt_lang") or "en"
        cfg_snapshot = dict(self.settings)
        cfg_snapshot["api_keys"] = dict(self.settings.get("api_keys", {}))
        logger.info("Restarting recognition engine...")

        def _worker_restart():
            if old_worker is not None:
                old_worker.stop()
                self.audio_queue.request_stop()
                old_worker.join(timeout=8)
            with self._restart_lock:
                if gen != self._restart_gen:
                    return
            new_worker = None
            if listening:
                self.audio_queue.reset_stop()
                new_worker = self._create_transcriber(src, tgt, cfg_snapshot=cfg_snapshot)
                new_worker.start()
            self.bridge.restart_done_signal.emit(gen, new_worker)

        t = threading.Thread(target=_worker_restart, name="TranscriberRestart", daemon=True)
        self._restart_thread = t
        t.start()

    def _on_restart_done(self, gen: int, new_worker):
        with self._restart_lock:
            if gen != self._restart_gen:
                if new_worker is not None:
                    new_worker.stop()
                return
            self.transcriber_thread = new_worker
        self._refresh_device_badge()

    # ------------------------------------------------------------ capture
    def _stop_capture(self):
        old = self.capture_thread
        self.capture_thread = None
        if old is not None:
            old.stop()
            old.join(timeout=2.0)
        self.audio_queue.flush()
        if self.transcriber_thread is not None and hasattr(self.transcriber_thread, "reset_context"):
            self.transcriber_thread.reset_context()
        self.active_source = None
        self.capture_is_mic = False

    def _stop_and_go_idle(self):
        self._stop_capture()
        self._set_status("Stopped. Choose a sound source", "idle")
        self.level_meter.set_level(0.0)
        self._show_picker()

    def _start_app_capture(self, info: dict):
        self._stop_capture()
        self._ensure_transcriber()
        self.active_source = info["name"].removesuffix(".exe")
        self.capture_thread = ProcessLoopbackCapture(
            selected_pids=info["pids"],
            audio_queue=self.audio_queue,
            status_callback=lambda s: self.bridge.status_signal.emit(s),
            level_callback=lambda rms: self.bridge.level_signal.emit(rms),
            silence_pause=float(self.settings.get("silence_pause", 0.5)),
            music_mode=bool(self.settings.get("music_mode", False)),
            app_name=info.get("name"),
            id_counter=self.sentence_counter,
            error_callback=lambda m: self.bridge.trans_error_signal.emit(m),
        )
        self.capture_thread.start()
        self._begin_live(f"Listening · {self.active_source}")

    def _start_desktop_loopback(self):
        self._stop_capture()
        devices, default_dev = get_wasapi_loopback_devices()
        dev = default_dev or (devices[0] if devices else None)
        if not dev:
            self._set_status("No output device found", "error")
            return
        self._ensure_transcriber()
        self.active_source = "Computer sound"
        self.capture_thread = WASAPILoopbackCapture(
            device_info=dev,
            audio_queue=self.audio_queue,
            status_callback=lambda s: self.bridge.status_signal.emit(s),
            level_callback=lambda rms: self.bridge.level_signal.emit(rms),
            silence_pause=float(self.settings.get("silence_pause", 0.5)),
            music_mode=bool(self.settings.get("music_mode", False)),
            id_counter=self.sentence_counter,
            error_callback=lambda m: self.bridge.trans_error_signal.emit(m),
        )
        self.capture_thread.start()
        self._begin_live("Listening · Computer sound")

    def _start_mic(self):
        self._stop_capture()
        dev = self._selected_mic_device
        if not isinstance(dev, dict):
            try:
                dev = get_default_input_device()
            except Exception as e:
                self._set_status(f"No microphone found: {e}", "error")
                return
        self._ensure_transcriber()
        self.active_source = f"Mic · {dev.get('name', 'Microphone')}"
        self.capture_is_mic = True
        self.capture_thread = WASAPILoopbackCapture(
            device_info=dev,
            audio_queue=self.audio_queue,
            status_callback=lambda s: self.bridge.status_signal.emit(s),
            level_callback=lambda rms: self.bridge.level_signal.emit(rms),
            silence_pause=float(self.settings.get("silence_pause", 0.5)),
            music_mode=bool(self.settings.get("music_mode", False)),
            id_counter=self.sentence_counter,
            error_callback=lambda m: self.bridge.trans_error_signal.emit(m),
        )
        self.capture_thread.start()
        self._begin_live("🎙 Translating my voice")

    def _toggle_mic(self):
        if self.capture_thread is not None and self.capture_is_mic:
            self._stop_and_go_idle()
        else:
            self._start_mic()

    def _begin_live(self, status: str):
        self._show_live()
        self._set_status("Live", "live")

    def _on_status(self, msg: str):
        if msg.startswith(CAPTURE_ERROR_PREFIXES):
            self._stop_capture()
            self._set_status(msg, "error")
            self._show_picker()
        elif msg.startswith("Load error"):
            self._set_status(msg, "error")
        else:
            logger.info("Worker status: %s", msg)

    def _on_trans_error(self, msg: str):
        self._set_status(msg, "error")

    def _hide_sid(self, sid: int):
        self._hidden_sids[sid] = None
        self._orig_by_sid.pop(sid, None)
        if self._last_cc_sid == sid:
            self._last_cc_sid = None
            if hasattr(self, "caption_overlay"):
                self.caption_overlay.clear()
        while len(self._hidden_sids) > 500:
            oldest = next(iter(self._hidden_sids))
            self._hidden_sids.pop(oldest, None)
        if sid in self.transcript.rows:
            self.transcript._remove_row(sid)
            if self.transcript.is_empty():
                self.transcript.empty_hint.show()

    def _on_orig(self, sid: int, text: str, is_final: bool):
        if sid in self._hidden_sids:
            return
        if is_subtitle_credit_text(text):
            logger.info("Hiding subtitle-credit line (orig sid=%s): %r", sid, text)
            self._hide_sid(sid)
            return
        self._orig_by_sid[sid] = text
        while len(self._orig_by_sid) > 100:
            oldest = next(iter(self._orig_by_sid))
            self._orig_by_sid.pop(oldest, None)
        self.transcript.upsert("orig", sid, text, is_final)

    def _on_trans(self, sid: int, text: str, is_final: bool):
        if sid in self._hidden_sids:
            return
        if is_subtitle_credit_text(text):
            logger.info("Hiding subtitle-credit line (trans sid=%s): %r", sid, text)
            self._hide_sid(sid)
            return
        self.transcript.upsert("trans", sid, text, is_final)
        if hasattr(self, "caption_overlay") and self.caption_overlay.is_enabled():
            self._last_cc_sid = sid
            self.caption_overlay.set_caption(text, self._orig_by_sid.get(sid, ""))
        if is_final and (
            bool(self.settings.get("tts_auto_read", False))
            or (self.capture_is_mic and bool(self.settings.get("tts_mic_auto", True)))
        ):
            self._speak(text)

    # ------------------------------------------------------------ transcript actions
    def _clear_chat(self):
        self._hidden_sids.clear()
        self._orig_by_sid.clear()
        self._last_cc_sid = None
        if hasattr(self, "caption_overlay"):
            self.caption_overlay.clear()
        self.transcript.clear()
        if self.transcriber_thread is not None and hasattr(self.transcriber_thread, "reset_context"):
            self.transcriber_thread.reset_context()

    # ------------------------------------------------------------ speech
    def _sync_speaker(self):
        self.speaker.enabled = bool(self.settings.get("tts_enabled", True)) or bool(self.settings.get("tts_auto_read", False))
        self.speaker.voice_name = self.settings.get("tts_voice", "auto")
        self.speaker.rate = int(self.settings.get("tts_rate", 0))

    def _speak(self, text: str, lang: str = None):
        """Queues text for reading aloud, after anything already being spoken."""
        self.speaker.speak(text, lang or self.tgt_combo.currentData() or "en")

    def _speak_now(self, text: str):
        """Cancels current speech and reads this message immediately (row buttons)."""
        self.speaker.stop()
        self._speak(text)

    def _speak_last(self):
        text = self.transcript.last_translation()
        if text:
            self._speak_now(text)

    # ------------------------------------------------------------ hotkeys
    def _bind_hotkeys(self):
        for handle in self._hotkey_handles:
            try:
                keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self._hotkey_handles = []
        errors = []
        for action, combo in (self.settings.get("hotkeys") or {}).items():
            if not combo:
                continue
            try:
                handle = keyboard.add_hotkey(combo, lambda a=action: self.bridge.action_signal.emit(a))
                self._hotkey_handles.append(handle)
            except Exception as e:
                errors.append(f"{action} ({combo}): {e}")
        self._hotkey_error = "; ".join(errors)
        if errors:
            logger.warning("Hotkey registration issues: %s", self._hotkey_error)

    def _on_action(self, name: str):
        if name == "toggle_click_through":
            self._toggle_click_through()
        elif name == "clear_chat":
            self._clear_chat()
        elif name == "stop":
            if self.capture_thread is not None:
                self._stop_and_go_idle()
        elif name == "voice_mic":
            self._toggle_mic()
        elif name == "speak_last":
            self._speak_last()

    # ------------------------------------------------------------ languages
    def _on_language_changed(self):
        src = self.src_combo.currentData() or "auto"
        tgt = self.tgt_combo.currentData() or "en"
        self.settings["src_lang"] = src
        self.settings["tgt_lang"] = tgt
        self._schedule_save()
        self._update_column_titles()
        if src != "auto" and src == tgt:
            self._set_status("Source and target languages are the same", "error")
        elif self.capture_thread is not None:
            self._set_status("Live", "live")
        if self.transcriber_thread and self.transcriber_thread.is_alive():
            self.transcriber_thread.set_languages(src, tgt)

    # ------------------------------------------------------------ settings
    def _open_settings(self):
        try:
            voices = tts.list_voices()
        except Exception:
            voices = []
        dialog = SettingsDialog(self.settings, voices=voices, parent=self, restart_keys=self.RESTART_KEYS)

        def on_live_change(changes: dict):
            self._apply_settings(changes, allow_restart=False)
            dialog.show_hotkey_error(f"Not registered: {self._hotkey_error}" if self._hotkey_error
                                     else "All hotkeys are active.")

        should_restart = {"flag": False}

        def on_apply_restart_keys(changes: dict):
            # Persist restart-requiring updates; relaunch happens cleanly after dialog.exec() returns.
            self._apply_settings(changes, allow_restart=False, immediate_save=True)
            should_restart["flag"] = True

        def _on_settings_tutorial_done():
            self.settings["has_seen_settings_tutorial"] = True
            self._save_timer.stop()
            save_settings(self.settings)

        dialog.settingsChanged.connect(on_live_change)
        dialog.applyRestartRequested.connect(on_apply_restart_keys)
        dialog.replayTutorialRequested.connect(lambda: QTimer.singleShot(80, self._launch_tutorial))
        dialog.settingsTutorialDone.connect(_on_settings_tutorial_done)
        dialog.ccDragModeChanged.connect(self._on_cc_drag_mode_changed)
        dialog.ccResetPositionRequested.connect(self._on_cc_reset_position)
        dialog.show_hotkey_error(f"Not registered: {self._hotkey_error}" if self._hotkey_error
                                 else "All hotkeys are active.")
        try:
            dialog.exec()
        finally:
            if hasattr(self, "caption_overlay"):
                self.caption_overlay.set_drag_mode(False)
        if should_restart["flag"]:
            QTimer.singleShot(0, self._restart_application)

    def _launch_tutorial(self):
        if self.tutorial is not None and self.tutorial.isVisible():
            return
        was_picker = self.stack.currentWidget() is self.picker_page

        def _ensure_picker():
            if self.stack.currentWidget() is not self.picker_page:
                self._show_picker()

        def _ensure_live():
            if self.stack.currentWidget() is not self.live_page:
                self._show_live()

        steps = [
            {
                "title": "Audio Source",
                "description": (
                    "Click here anytime to pick what Pravda listens to — all computer sound, "
                    "a single app like YouTube or Discord, or your microphone."
                ),
                "target": lambda: self.rail_apps,
                "prepare": _ensure_picker,
            },
            {
                "title": "Closed Captions (CC)",
                "description": (
                    "Show live captions as a clean floating subtitle bar on your main screen while "
                    "you watch videos or play games."
                ),
                "target": lambda: self.rail_cc,
            },
            {
                "title": "Languages",
                "description": (
                    "Pick the language being spoken on the left, and the language you want to read on the right."
                ),
                "target": lambda: [self.src_combo, self.tgt_combo],
            },
            {
                "title": "Live Captions",
                "description": (
                    "Live translations appear here automatically. Hover over any box and click it to copy the text."
                ),
                "target": lambda: self.transcript if self.live_page.isVisible() else self.body,
                "prepare": _ensure_live,
            },
            {
                "title": "Chat History",
                "description": (
                    "Choose how many past lines stay on screen. Slide all the way right for Infinite history."
                ),
                "target": lambda: self.history_slider,
            },
            {
                "title": "Clear Chat",
                "description": (
                    "Clears all messages on screen whenever you want a fresh start."
                ),
                "target": lambda: self.clear_btn,
                "prepare": _ensure_live,
            },
            {
                "title": "Pin & Window Controls",
                "description": (
                    "Click the Pin icon to keep Pravda above other windows. Drag the top bar to the top of your "
                    "screen to snap fullscreen."
                ),
                "target": lambda: [self.pin_btn, self.min_btn, self.max_btn, self.close_btn],
            },
            {
                "title": "Settings",
                "description": (
                    "Change text size, turn on Read Aloud, switch between Voice Chat and Music mode, "
                    "or replay this guide anytime."
                ),
                "target": lambda: self.rail_settings,
            },
        ]

        overlay = TutorialOverlay(self, steps)

        def _on_done(_completed: bool):
            self.settings["has_seen_tutorial"] = True
            self._save_timer.stop()
            save_settings(self.settings)
            if was_picker:
                self._show_picker()
            else:
                self._show_live()
            self.tutorial = None
            overlay.deleteLater()

        overlay.finished.connect(_on_done)
        self.tutorial = overlay
        overlay.start()

    def _apply_settings(self, changes: dict, allow_restart: bool = True, immediate_save: bool = False):
        for k, v in changes.items():
            if isinstance(v, dict) and isinstance(self.settings.get(k), dict):
                self.settings[k] = {**self.settings[k], **v}
            else:
                self.settings[k] = v
        if immediate_save:
            self._save_timer.stop()
            save_settings(self.settings)
        else:
            self._schedule_save()

        if "opacity" in changes:
            self.setWindowOpacity(float(changes["opacity"]))
        if "history_limit" in changes:
            raw = changes["history_limit"]
            lim = 0 if raw in (None, 0) else max(0, int(raw))
            self.transcript.set_limit(lim)
            self._update_limit_label()
        if "silence_pause" in changes:
            pause = float(changes["silence_pause"])
            if self.capture_thread is not None and hasattr(self.capture_thread, "set_silence_pause"):
                self.capture_thread.set_silence_pause(pause)
            self._refresh_device_badge()
        if "initial_prompt" in changes and self.transcriber_thread is not None:
            self.transcriber_thread.set_initial_prompt(str(changes["initial_prompt"]))
        if "context_assist" in changes and self.transcriber_thread is not None:
            self.transcriber_thread.set_context_assist(bool(changes["context_assist"]))
        if "context_window" in changes and self.transcriber_thread is not None:
            self.transcriber_thread.set_context_window(int(changes["context_window"]))
        if "music_mode" in changes:
            enabled = bool(changes["music_mode"])
            if self.capture_thread is not None and hasattr(self.capture_thread, "set_music_mode"):
                self.capture_thread.set_music_mode(enabled)
            if self.transcriber_thread is not None and hasattr(self.transcriber_thread, "set_music_mode"):
                self.transcriber_thread.set_music_mode(enabled)
            self._refresh_device_badge()
        if "hotkeys" in changes:
            self._bind_hotkeys()
        if any(k in changes for k in ("tts_enabled", "tts_auto_read", "tts_voice", "tts_rate")):
            self._sync_speaker()
        if any(k in changes for k in self.STYLE_KEYS):
            self._apply_style()

        if "cc_enabled" in changes:
            enabled = bool(changes["cc_enabled"])
            self.rail_cc.setChecked(enabled)
            if hasattr(self, "caption_overlay"):
                self.caption_overlay.set_enabled(enabled)
        if allow_restart and any(k in changes for k in self.RESTART_KEYS) and (
            self.transcriber_thread is not None or self._restart_thread is not None
        ):
            engine_keys = [k for k in self.RESTART_KEYS if k != "ui_scale"]
            if any(k in changes for k in engine_keys):
                listening = self.capture_thread is not None
                self._restart_transcriber_async(listening=listening)

    def _apply_snap_zone(self, zone: str, avail_rect: QRect, saved_normal: QRect = None):
        if zone == "max":
            if not self.isMaximized():
                if saved_normal is not None:
                    self._normal_geometry = QRect(saved_normal)
                elif self._snap_state is None:
                    self._normal_geometry = self.geometry()
                self._snap_state = "max"
                self.showMaximized()
                self.max_btn.set_icon("restore")
        elif zone in ("left", "right"):
            if saved_normal is not None:
                self._normal_geometry = QRect(saved_normal)
            elif self._snap_state is None and not self.isMaximized():
                self._normal_geometry = self.geometry()
            if self.isMaximized():
                self.showNormal()
            self._snap_state = zone
            self.setGeometry(snap_target_geometry(zone, avail_rect))
            self.max_btn.set_icon("max")
        if self.is_locked:
            self._set_click_through(True)

    def _restore_from_snap_for_drag(self, global_pt, old_geo: QRect, normal_geo: QRect):
        from ui_components import compute_tear_off_topleft

        self._snap_state = None
        if self.isMaximized():
            self.showNormal()
        nx, ny = compute_tear_off_topleft(
            global_pt.x(), global_pt.y(),
            old_geo.x(), old_geo.y(), old_geo.width(), normal_geo.width(),
        )
        self.setGeometry(nx, ny, normal_geo.width(), normal_geo.height())
        self.max_btn.set_icon("max")
        if self.is_locked:
            self._set_click_through(True)

    def _toggle_maximize(self):
        if self.isMaximized() or self._snap_state in ("max", "left", "right"):
            if self.isMaximized():
                self.showNormal()
            self._snap_state = None
            if self._normal_geometry is not None:
                self.setGeometry(self._normal_geometry)
            self.max_btn.set_icon("max")
        else:
            self._normal_geometry = self.geometry()
            self._snap_state = "max"
            self.showMaximized()
            self.max_btn.set_icon("restore")
        if self.is_locked:
            self._set_click_through(True)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "max_btn"):
            if self.isMaximized():
                self._snap_state = "max"
                self.max_btn.set_icon("restore")
            elif self._snap_state == "max":
                self._snap_state = None
                self.max_btn.set_icon("max")
        super().changeEvent(event)

    def _edges_at_global_pos(self, global_pt) -> Qt.Edge:
        if self.is_locked or self.isMaximized():
            return Qt.Edge(0)
        local = self.mapFromGlobal(global_pt)
        return hit_test_edges(local.x(), local.y(), self.width(), self.height(), RESIZE_BORDER_PX)

    def _clear_resize_cursor(self):
        if self._resizing_cursor_active:
            QApplication.restoreOverrideCursor()
            self._resizing_cursor_active = False

    def _set_resize_cursor(self, cursor_shape):
        if self._resizing_cursor_active:
            QApplication.changeOverrideCursor(cursor_shape)
        else:
            QApplication.setOverrideCursor(cursor_shape)
            self._resizing_cursor_active = True

    def eventFilter(self, obj, event):
        """
        Pure Qt all-edge/corner resize using startSystemResize(edges).
        Replaces WM_NCHITTEST nativeEvent which crashes QtCore.pyd on PyQt6 6.12 + Python 3.14.
        """
        etype = event.type()
        if etype in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress, QEvent.Type.Leave):
            if self.is_locked or self.isMaximized() or not self.isVisible():
                self._clear_resize_cursor()
                return False
            if not isinstance(obj, QWidget) or obj.window() is not self:
                return False
            if etype == QEvent.Type.Leave:
                if obj is self:
                    self._clear_resize_cursor()
                return False
            global_pt = event.globalPosition().toPoint()
            edges = self._edges_at_global_pos(global_pt)
            if etype == QEvent.Type.MouseMove:
                if event.buttons() == Qt.MouseButton.NoButton:
                    cur = _cursor_for_edges(edges)
                    if cur is not None:
                        self._set_resize_cursor(cur)
                    else:
                        self._clear_resize_cursor()
                return False
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                if edges != Qt.Edge(0):
                    win_handle = self.windowHandle()
                    if win_handle is not None:
                        self._clear_resize_cursor()
                        if win_handle.startSystemResize(edges):
                            return True
        return super().eventFilter(obj, event)

    def _toggle_always_on_top(self):
        on = self.pin_btn.isChecked()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on)
        self.settings["always_on_top"] = on
        self._schedule_save()
        self.show()
        # Re-apply WS_EX_TRANSPARENT because setWindowFlag recreates the native Win32 handle.
        if self.is_locked:
            self._set_click_through(True)

    # ------------------------------------------------------------ click-through
    def _set_click_through(self, locked: bool):
        self.is_locked = bool(locked)
        try:
            hwnd = int(self.winId())
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if self.is_locked:
                ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_TRANSPARENT | WS_EX_LAYERED)
            else:
                ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex & ~WS_EX_TRANSPARENT)
        except Exception as e:
            logger.warning("Click-through toggle error: %s", e)
        if hasattr(self, "lock_badge"):
            self.lock_badge.setVisible(self.is_locked)
        self.update()

    def _toggle_click_through(self):
        self._set_click_through(not self.is_locked)

    # ------------------------------------------------------------ window
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 14, 14)
        p.fillPath(path, QColor(self.settings["bg_color"]))
        # Matte editorial look: no neon glows; crisp subtle hairline border.
        if self.settings.get("theme") != "Pravda":
            p.save()
            p.setClipPath(path)
            w, h = rect.width(), rect.height()
            self._glow(p, rect, w * 1.0, -h * 0.15, max(w, h) * 0.55, QColor(249, 115, 22, 40))
            self._glow(p, rect, -w * 0.1, h * 1.1, max(w, h) * 0.6, QColor(59, 130, 246, 40))
            p.restore()
        border_color = QColor(self.settings["accent_color"] if self.is_locked else self.settings["border_color"])
        p.setPen(QPen(border_color, 1.5 if self.is_locked else 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()

    @staticmethod
    def _glow(p, rect, cx, cy, radius, color):
        grad = QRadialGradient(rect.x() + cx, rect.y() + cy, radius)
        clear = QColor(color)
        clear.setAlpha(0)
        grad.setColorAt(0.0, color)
        grad.setColorAt(1.0, clear)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(grad))
        p.drawRect(rect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "toast"):
            self.toast.reposition()
        if self.tutorial is not None and self.tutorial.isVisible():
            self.tutorial.reposition()
        if not self.isMaximized() and self._snap_state is None:
            self.settings["window_width"] = self.width()
            self.settings["window_height"] = self.height()

    def closeEvent(self, event):
        self._cancel_startup_update_check()
        self._clear_resize_cursor()
        if hasattr(self, "caption_overlay"):
            self.caption_overlay.set_drag_mode(False)
            self.caption_overlay.close()
        if hasattr(self, "header") and hasattr(self.header, "hide_snap_preview"):
            self.header.hide_snap_preview()
            if hasattr(self.header, "_preview"):
                self.header._preview.close()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.removeEventFilter(self)
        self._refresh_timer.stop()
        self._save_timer.stop()
        self._stop_capture()
        self._stop_transcriber()
        for handle in self._hotkey_handles:
            try:
                keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self.speaker.shutdown()
        save_settings(self.settings)
        if self._instance_guard is not None:
            self._instance_guard.release()
        super().closeEvent(event)

    def _restart_application(self):
        if getattr(self, "_restarting", False):
            return
        self._restarting = True
        self._cancel_startup_update_check()
        self._save_timer.stop()
        save_settings(self.settings)
        self._stop_capture()
        self._stop_transcriber()
        for handle in self._hotkey_handles:
            try:
                keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self._hotkey_handles = []
        self.speaker.shutdown()
        if hasattr(self, "caption_overlay"):
            self.caption_overlay.set_drag_mode(False)
            self.caption_overlay.close()
        self.hide()

        if self._instance_guard is not None:
            self._instance_guard.release()

        cmd = build_relaunch_command(
            frozen=IS_FROZEN,
            executable=sys.executable,
            script_path=os.path.abspath(__file__),
            argv=sys.argv[1:],
        )
        env = build_relaunch_env(os.environ)
        cwd = os.path.dirname(cmd[0]) if IS_FROZEN else APP_DIR
        logger.info("Relaunching Pravda Translations: %s (cwd=%s)", cmd, cwd)
        try:
            subprocess.Popen(
                cmd,
                env=env,
                cwd=cwd,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
            )
        except Exception as e:
            logger.exception("Failed to relaunch app: %s", e)
            self._restarting = False
            if self._instance_guard is not None:
                self._instance_guard.acquire(is_relaunch=False)
            self.show()
            if hasattr(self, "toast"):
                self.toast.show_message("Restart failed — please reopen manually", hold_ms=3000, show_check=False)
            return

        self.close()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.quit()


class PravdaSplashScreen(QWidget):
    """Frameless centered animated splash screen playing assets/Pravda loading screen.gif."""

    def __init__(self, gif_path: str, size: int = 420):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.SplashScreen
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedSize(size, size)
        self.setStyleSheet("background: #161616; border: 1px solid #2E2E2E;")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(1, 1, 1, 1)
        self._lbl = QLabel(self)
        self._lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl.setStyleSheet("background: #161616; border: none;")
        lay.addWidget(self._lbl)

        self._movie = None
        if gif_path and os.path.isfile(gif_path):
            self._movie = QMovie(gif_path)
            self._movie.setScaledSize(QSize(size - 2, size - 2))
            self._lbl.setMovie(self._movie)
            self._movie.start()
        else:
            self._lbl.setText("PRAVDA")
            self._lbl.setStyleSheet(
                "color: #F4F1EA; font-family: Georgia, serif; font-size: 36px; "
                "font-weight: 700; letter-spacing: 3px; background: #161616; border: none;"
            )

        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(
                geo.x() + (geo.width() - self.width()) // 2,
                geo.y() + (geo.height() - self.height()) // 2,
            )

    def stop_and_close(self):
        if self._movie is not None:
            self._movie.stop()
        self.close()


# ---------------------------------------------------------------- entry

def main():
    setup_logging(DATA_DIR)
    install_crash_logger(DATA_DIR)

    # Load settings BEFORE QApplication starts so QT_SCALE_FACTOR takes effect cleanly.
    boot_settings = load_settings()
    if "--reset-scale" in sys.argv:
        boot_settings["ui_scale"] = 1.0
        save_settings(boot_settings)
    scale = clamp_ui_scale(boot_settings.get("ui_scale", 1.0))
    if abs(scale - 1.0) > 1e-3:
        os.environ["QT_SCALE_FACTOR"] = f"{scale:.2f}"
    else:
        os.environ.pop("QT_SCALE_FACTOR", None)

    try:
        # Own taskbar identity so Windows shows the Pravda icon instead of Python's
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Pravda.Translations.App")
    except Exception:
        pass
    app = QApplication(sys.argv)
    icon_path = os.path.join(BUNDLE_DIR, "assets", "pravda.ico")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    app.setApplicationName("Pravda Translations")
    app.setApplicationVersion(APP_VERSION)

    # Single-instance guard before splash screen or loading Whisper/audio.
    is_relaunch = "--relaunch" in sys.argv
    guard = SingleInstanceGuard(SINGLE_INSTANCE_NAME, parent=app)
    if not guard.acquire(is_relaunch=is_relaunch):
        logger.info("Another Pravda Translations instance is already running; exiting.")
        sys.exit(0)

    gif_path = os.path.join(BUNDLE_DIR, "assets", "Pravda loading screen.gif")
    splash = PravdaSplashScreen(gif_path, size=420)
    splash.show()
    splash_start = time.monotonic()
    app.processEvents()

    window = PravdaWindow()
    window.set_instance_guard(guard)
    if os.path.exists(icon_path):
        window.setWindowIcon(QIcon(icon_path))

    # Keep the GIF animating smoothly for its full 1.0s duration with a hard fallback cap (4.0s).
    handed_off = {"done": False}

    def _finish_splash():
        if handed_off["done"]:
            return
        handed_off["done"] = True
        window.show()
        splash.stop_and_close()
        window.restore_cc_state()
        QTimer.singleShot(2000, window.start_startup_update_check)
        if not window.settings.get("has_seen_tutorial", False):
            QTimer.singleShot(350, window._launch_tutorial)

    remaining_ms = max(0, int((1.0 - (time.monotonic() - splash_start)) * 1000))
    QTimer.singleShot(remaining_ms, _finish_splash)
    QTimer.singleShot(4000, _finish_splash)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
