"""
ui_components.py - Reusable widgets for the Pravda Translations window.

- DragArea:        header strip that drags the frameless window
- LevelMeter:      animated audio-level bars
- AppRow:          clickable row for one application (icon, name, status)
- HotkeyEdit:      button that records a key combination when clicked
- SettingsDialog:  grouped settings sheet (theme, text, recognition, translation, voice, hotkeys)
"""

import os
import math
import copy
import ctypes
import webbrowser

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QFileInfo, QSize, QPoint, QRect, QRectF, QPointF, QPropertyAnimation, QEasingCurve
from PyQt6.QtGui import (
    QColor, QPainter, QBrush, QFont, QFontDatabase, QIcon, QKeySequence,
    QPen, QPainterPath, QPixmap, QFontMetrics, QGuiApplication,
)
from PyQt6.QtWidgets import (
    QWidget, QFrame, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QSlider,
    QDialog, QComboBox, QSpinBox, QFileIconProvider, QGridLayout, QLineEdit,
    QCheckBox, QScrollArea, QTabWidget, QAbstractButton, QGraphicsOpacityEffect,
    QSizePolicy,
)

from config import (
    THEMES, apply_theme, APP_VERSION, GITHUB_REPO, RELEASES_URL,
    clamp_ui_scale, clamp_cc_width, clamp_cc_height, clamp_cc_font_size,
    parse_optional_int,
)
from updater import UpdateCheckWorker


# ---------------------------------------------------------------- helpers

def make_font(family_list: str, size: int, bold: bool = False) -> QFont:
    """Returns a QFont for the first family in a comma-separated list that is installed."""
    installed = set(QFontDatabase.families())
    chosen = "Segoe UI"
    for name in [f.strip() for f in family_list.split(",") if f.strip()]:
        if name in installed:
            chosen = name
            break
    font = QFont(chosen, size)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


def app_icon_for_exe(exe_path: str) -> QIcon:
    """Uses Windows' own file icon for the executable (same icon as Explorer)."""
    if exe_path and os.path.exists(exe_path):
        try:
            return QFileIconProvider().icon(QFileInfo(exe_path))
        except Exception:
            pass
    return QIcon()


# Qt key -> keyboard-library key name, for keys whose names differ
_KEY_NAMES = {
    Qt.Key.Key_Space: "space", Qt.Key.Key_Return: "enter", Qt.Key.Key_Enter: "enter",
    Qt.Key.Key_Escape: "esc", Qt.Key.Key_Tab: "tab", Qt.Key.Key_Backspace: "backspace",
    Qt.Key.Key_Delete: "delete", Qt.Key.Key_Insert: "insert", Qt.Key.Key_Home: "home",
    Qt.Key.Key_End: "end", Qt.Key.Key_PageUp: "page up", Qt.Key.Key_PageDown: "page down",
    Qt.Key.Key_Left: "left", Qt.Key.Key_Right: "right", Qt.Key.Key_Up: "up", Qt.Key.Key_Down: "down",
}


def hotkey_text(key_name: str) -> str:
    """Human-readable form of 'ctrl+shift+x' -> 'Ctrl+Shift+X'."""
    return "+".join(p.strip().capitalize() if len(p) > 1 else p.upper() for p in key_name.split("+")) if key_name else "—"


# ---------------------------------------------------------------- widgets

SNAP_EDGE_PX = 10
TEAR_OFF_THRESHOLD_PX = 6


def compute_snap_zone(global_x: int, global_y: int, avail_rect: QRect, edge_px: int = SNAP_EDGE_PX):
    """Returns 'max', 'left', 'right', or None based on pointer proximity to screen edges."""
    if avail_rect is None or avail_rect.isEmpty():
        return None
    if global_y <= avail_rect.top() + edge_px:
        return "max"
    if global_x <= avail_rect.left() + edge_px:
        return "left"
    if global_x >= avail_rect.right() - edge_px:
        return "right"
    return None


def snap_target_geometry(zone: str, avail_rect: QRect) -> QRect:
    """Computes target window geometry for 'max', 'left', or 'right' inside availableGeometry()."""
    if zone == "max":
        return QRect(avail_rect)
    half_w = avail_rect.width() // 2
    if zone == "left":
        return QRect(avail_rect.x(), avail_rect.y(), half_w, avail_rect.height())
    if zone == "right":
        return QRect(avail_rect.x() + half_w, avail_rect.y(), avail_rect.width() - half_w, avail_rect.height())
    return QRect(avail_rect)


def compute_tear_off_topleft(
    cursor_gx: int,
    cursor_gy: int,
    old_win_left: int,
    old_win_top: int,
    old_width: int,
    normal_width: int,
) -> tuple[int, int]:
    """Anchors a restored window horizontally under the cursor using proportional drag ratio."""
    ratio = (cursor_gx - old_win_left) / float(max(1, old_width))
    ratio = max(0.0, min(1.0, ratio))
    new_x = int(round(cursor_gx - ratio * max(1, normal_width)))
    grab_y = max(8, min(36, cursor_gy - old_win_top))
    new_y = int(cursor_gy - grab_y)
    return new_x, new_y


class SnapPreviewOverlay(QWidget):
    """Lightweight frameless click-through overlay previewing top/left/right snap targets."""

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    def show_for_rect(self, rect: QRect):
        inset = rect.adjusted(4, 4, -4, -4)
        self.setGeometry(inset)
        if not self.isVisible():
            self.show()
        self.raise_()
        self.update()

    def hide_preview(self):
        if self.isVisible():
            self.hide()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setBrush(QColor(22, 22, 22, 115))
        p.setPen(QPen(QColor("#E5533D"), 2.0))
        p.drawRoundedRect(r, 8.0, 8.0)
        p.end()


class DragArea(QWidget):
    """
    Pure-Qt header drag strip supporting:
    - normal dragging,
    - multi-monitor edge snapping (top = Maximize, left/right = half screen),
    - smooth drag-down tear-off restore with proportional cursor anchoring,
    - double-click empty space to toggle maximize.
    Zero WM_NCHITTEST / nativeEvent usage.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._offset = None
        self._dragging = False
        self._press_global = None
        self._pre_drag_normal_geo = None
        self._torn_off = False
        self._snap_zone = None
        self._snap_avail = None
        self._preview = SnapPreviewOverlay()

    def _is_interactive_child(self, local_pos) -> bool:
        child = self.childAt(local_pos)
        while child is not None and child is not self:
            if isinstance(child, (QAbstractButton, QComboBox, QLineEdit, QSlider, QSpinBox)):
                return True
            child = child.parentWidget()
        return False

    def _screen_avail_at(self, global_pt) -> QRect:
        win = self.window()
        screen = QGuiApplication.screenAt(global_pt) or (win.screen() if win is not None else None) or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)

    def hide_snap_preview(self):
        self._preview.hide_preview()

    def _reset_drag(self):
        self._offset = None
        self._dragging = False
        self._press_global = None
        self._pre_drag_normal_geo = None
        self._torn_off = False
        self._snap_zone = None
        self._snap_avail = None
        self._preview.hide_preview()

    def mousePressEvent(self, event):
        win = self.window()
        if (
            event.button() == Qt.MouseButton.LeftButton
            and not getattr(win, "is_locked", False)
            and not self._is_interactive_child(event.position().toPoint())
        ):
            global_pt = event.globalPosition().toPoint()
            self._dragging = True
            self._torn_off = False
            self._snap_zone = None
            self._snap_avail = None
            self._press_global = global_pt
            snap_state = getattr(win, "_snap_state", None)
            if win.isMaximized() or snap_state in ("max", "left", "right"):
                saved = getattr(win, "_normal_geometry", None)
                self._pre_drag_normal_geo = QRect(saved) if saved is not None else QRect(
                    win.x(), win.y(),
                    int(getattr(win, "settings", {}).get("window_width", 1120)),
                    int(getattr(win, "settings", {}).get("window_height", 640)),
                )
            else:
                self._pre_drag_normal_geo = win.geometry()
            self._offset = global_pt - win.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not self._dragging or not (event.buttons() & Qt.MouseButton.LeftButton):
            super().mouseMoveEvent(event)
            return
        win = self.window()
        if getattr(win, "is_locked", False):
            self._reset_drag()
            return

        global_pt = event.globalPosition().toPoint()
        snap_state = getattr(win, "_snap_state", None)
        if not self._torn_off and (win.isMaximized() or snap_state in ("max", "left", "right")):
            if self._press_global is None or (global_pt - self._press_global).manhattanLength() < TEAR_OFF_THRESHOLD_PX:
                event.accept()
                return
            old_geo = win.geometry()
            normal_geo = self._pre_drag_normal_geo or old_geo
            if hasattr(win, "_restore_from_snap_for_drag"):
                win._restore_from_snap_for_drag(global_pt, old_geo, normal_geo)
            else:
                if win.isMaximized():
                    win.showNormal()
                nx, ny = compute_tear_off_topleft(
                    global_pt.x(), global_pt.y(),
                    old_geo.x(), old_geo.y(), old_geo.width(), normal_geo.width(),
                )
                win.setGeometry(nx, ny, normal_geo.width(), normal_geo.height())
            self._offset = global_pt - win.frameGeometry().topLeft()
            self._torn_off = True

        if self._offset is not None:
            win.move(global_pt - self._offset)

        avail = self._screen_avail_at(global_pt)
        zone = compute_snap_zone(global_pt.x(), global_pt.y(), avail)
        if zone != self._snap_zone or (zone is not None and avail != self._snap_avail):
            self._snap_zone = zone
            self._snap_avail = avail
            if zone is not None:
                self._preview.show_for_rect(snap_target_geometry(zone, avail))
            else:
                self._preview.hide_preview()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._dragging:
            zone = self._snap_zone
            avail = self._snap_avail
            saved_normal = self._pre_drag_normal_geo
            self._reset_drag()
            if zone is not None and avail is not None:
                win = self.window()
                if hasattr(win, "_apply_snap_zone"):
                    win._apply_snap_zone(zone, avail, saved_normal=saved_normal)
                elif zone == "max" and hasattr(win, "_toggle_maximize"):
                    win._toggle_maximize()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        win = self.window()
        if (
            event.button() == Qt.MouseButton.LeftButton
            and not getattr(win, "is_locked", False)
            and not self._is_interactive_child(event.position().toPoint())
        ):
            self._reset_drag()
            if hasattr(win, "_toggle_maximize"):
                win._toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def hideEvent(self, event):
        self._preview.hide_preview()
        super().hideEvent(event)


class LevelMeter(QWidget):
    """Wide live level meter (14 bars). Call set_level(rms) from the capture thread's signal."""

    BARS = 14

    def __init__(self, accent="#7C9CFF", parent=None):
        super().__init__(parent)
        self._color = QColor(accent)
        self._target = 0.0
        self._value = 0.0
        self._phase = 0.0
        self.setFixedSize(150, 28)
        self.setToolTip("Live audio level")
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def set_accent(self, color: str):
        self._color = QColor(color)
        self.update()

    def set_level(self, rms: float):
        self._target = max(0.0, min(1.0, float(rms) * 14.0))

    def _tick(self):
        self._value = 0.6 * self._value + 0.4 * self._target
        self._target *= 0.85
        self._phase += 0.28
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        bar_w, gap = 3.0, 3.6
        total = self.BARS * bar_w + (self.BARS - 1) * gap
        x0 = (self.width() - total) / 2
        active = self._value > 0.03
        shape_color = QColor(self._color) if active else QColor(120, 126, 145, 120)
        p.setBrush(QBrush(shape_color))
        for i in range(self.BARS):
            # each bar has its own shape so the meter reads as a waveform, not a flat row
            shape = 0.35 + 0.65 * abs(math.sin(i * 0.8 + self._phase * 0.5))
            wobble = 0.6 + 0.4 * math.sin(self._phase + i * 1.1)
            h = 3.0 + self._value * 24.0 * shape * wobble if active else 3.0 + 2.0 * shape
            h = min(h, self.height())
            x = x0 + i * (bar_w + gap)
            y = (self.height() - h) / 2
            p.drawRoundedRect(QRectF(x, y, bar_w, h), 1.5, 1.5)
        p.end()


# ---------------------------------------------------------------- icons (drawn, not emoji)

def _draw_icon(p: QPainter, name: str, rect: QRectF, color: QColor):
    """Draws a 24x24 line icon scaled into rect."""
    p.save()
    p.translate(rect.x(), rect.y())
    s = rect.width() / 24.0
    p.scale(s, s)
    pen = QPen(color, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    if name == "source":
        # speaker with two sound waves: the audio source picker
        body = QPainterPath()
        body.moveTo(3, 9.5)
        body.lineTo(6.5, 9.5)
        body.lineTo(11.5, 5.5)
        body.lineTo(11.5, 18.5)
        body.lineTo(6.5, 14.5)
        body.lineTo(3, 14.5)
        body.closeSubpath()
        p.drawPath(body)
        p.drawArc(QRectF(12.5, 8.0, 5.0, 8.0), -70 * 16, 140 * 16)
        p.drawArc(QRectF(14.5, 5.0, 9.0, 14.0), -60 * 16, 120 * 16)
    elif name == "gear":
        # cog: ring with eight teeth
        p.drawEllipse(QPointF(12, 12), 6.2, 6.2)
        p.drawEllipse(QPointF(12, 12), 2.6, 2.6)
        for i in range(8):
            ang = math.radians(i * 45)
            x1, y1 = 12 + 6.2 * math.cos(ang), 12 + 6.2 * math.sin(ang)
            x2, y2 = 12 + 9.4 * math.cos(ang), 12 + 9.4 * math.sin(ang)
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    elif name == "mic":
        p.drawRoundedRect(QRectF(9, 3, 6, 11), 3, 3)
        p.drawArc(QRectF(6, 8, 12, 10), 180 * 16, 180 * 16)
        p.drawLine(QPointF(12, 18), QPointF(12, 21))
        p.drawLine(QPointF(9, 21), QPointF(15, 21))
    elif name == "pin":
        p.drawEllipse(QPointF(12, 8.5), 3.6, 3.6)
        p.drawLine(QPointF(12, 12.1), QPointF(12, 20.5))
        p.drawLine(QPointF(8.8, 12.1), QPointF(15.2, 12.1))
    elif name == "min":
        p.drawLine(QPointF(6, 12), QPointF(18, 12))
    elif name == "max":
        p.drawRoundedRect(QRectF(6, 6, 12, 12), 2, 2)
    elif name == "restore":
        p.drawRoundedRect(QRectF(8.5, 5.5, 9.5, 9.5), 1.5, 1.5)
        p.drawRoundedRect(QRectF(5.5, 8.5, 9.5, 9.5), 1.5, 1.5)
    elif name == "close":
        p.drawLine(QPointF(7, 7), QPointF(17, 17))
        p.drawLine(QPointF(17, 7), QPointF(7, 17))
    elif name == "cc":
        p.drawRoundedRect(QRectF(2.5, 5.5, 19.0, 13.0), 2.5, 2.5)
        p.drawArc(QRectF(5.8, 9.0, 5.0, 6.0), 45 * 16, 270 * 16)
        p.drawArc(QRectF(13.0, 9.0, 5.0, 6.0), 45 * 16, 270 * 16)
    p.restore()


class IconButton(QPushButton):
    """Flat icon button with a soft hover / checked state. Icon colours follow the theme."""

    def __init__(self, icon: str, parent=None, checkable: bool = False, size: int = 34):
        super().__init__(parent)
        self._icon = icon
        self._muted = QColor("#8A90A3")
        self._accent = QColor("#60A5FA")
        self.setObjectName("iconBtnGlass")
        self.setCheckable(checkable)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_colors(self, muted: str, accent: str):
        self._muted = QColor(muted)
        self._accent = QColor(accent)
        self.update()

    def set_icon(self, icon: str):
        self._icon = icon
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        hover = self.underMouse()
        if self.isChecked() or hover:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 26 if self.isChecked() else 14))
            p.drawRoundedRect(r, 11, 11)
        if self.isChecked():
            color = self._accent
        elif hover:
            color = QColor(243, 245, 251)
        else:
            color = self._muted
        size = 18.0
        _draw_icon(p, self._icon, QRectF((self.width() - size) / 2, (self.height() - size) / 2, size, size), color)
        p.end()


class LogoButton(QPushButton):
    """The app logo. Shows a ring while the live transcript is the active page."""

    def __init__(self, image_path: str, parent=None):
        super().__init__(parent)
        self.setObjectName("logoBtn")
        self.setFixedSize(44, 44)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Live transcript")
        self._pix = QPixmap(image_path).scaled(
            36, 36, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self._active = False
        self._accent = QColor("#60A5FA")

    def set_active(self, active: bool):
        self._active = bool(active)
        self.update()

    def set_colors(self, muted: str, accent: str):
        self._accent = QColor(accent)
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._active:
            p.setPen(QPen(self._accent, 1.6))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 14, 14)
        p.drawPixmap(4, 4, self._pix)
        p.end()


class AppRow(QFrame):
    """One selectable application. Emits clicked(payload) with the app dict."""

    clicked = pyqtSignal(object)

    def __init__(self, info: dict, parent=None):
        super().__init__(parent)
        self.info = info
        self.setObjectName("appRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(52)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 14, 8)
        row.setSpacing(12)

        icon_lbl = QLabel(self)
        icon_lbl.setFixedSize(30, 30)
        icon = app_icon_for_exe(info.get("exe", ""))
        if not icon.isNull():
            icon_lbl.setPixmap(icon.pixmap(QSize(28, 28)))
        else:
            icon_lbl.setText(info["name"][:1].upper())
            icon_lbl.setObjectName("appRowFallbackIcon")
            icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(icon_lbl)

        text_box = QVBoxLayout()
        text_box.setSpacing(1)
        name = QLabel(info["name"].removesuffix(".exe"), self)
        name.setObjectName("appRowName")
        name.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        subtitle_text = info.get("title") or info.get("display", "")
        subtitle = QLabel(subtitle_text, self)
        subtitle.setObjectName("appRowSub")
        subtitle.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        subtitle.setMaximumWidth(520)
        text_box.addWidget(name)
        text_box.addWidget(subtitle)
        row.addLayout(text_box, 1)

        if info.get("active"):
            badge = QLabel("● Playing", self)
            badge.setObjectName("badgePlaying")
        elif info.get("has_audio"):
            badge = QLabel("Audio ready", self)
            badge.setObjectName("badgeMuted")
        else:
            badge = QLabel("Window", self)
            badge.setObjectName("badgeMuted")
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(badge)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit(self.info)
        super().mouseReleaseEvent(event)


class HotkeyEdit(QPushButton):
    """Click, then press a combination (e.g. Ctrl+Shift+X). Esc cancels, Backspace clears.
    Emits changed(str) with keyboard-library syntax such as 'ctrl+shift+x'."""

    changed = pyqtSignal(str)

    def __init__(self, value: str, parent=None):
        super().__init__(parent)
        self.value = value or ""
        self._recording = False
        self.setObjectName("hotkeyEdit")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(170)
        self.clicked.connect(self._start)
        self._refresh()

    def _refresh(self):
        if self._recording:
            self.setText("Press keys… (Esc cancels)")
        else:
            self.setText(hotkey_text(self.value))
        self.setProperty("recording", self._recording)
        self.style().unpolish(self)
        self.style().polish(self)

    def _start(self):
        self._recording = True
        self._refresh()
        self.setFocus()

    def focusOutEvent(self, event):
        if self._recording:
            self._recording = False
            self._refresh()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        if not self._recording:
            return super().keyPressEvent(event)
        key = event.key()
        if key in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
            return  # wait for the real key
        if key == Qt.Key.Key_Escape:
            self._recording = False
            self._refresh()
            return
        if key == Qt.Key.Key_Backspace:
            self._set("")
            return
        mods = event.modifiers()
        parts = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            parts.append("ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            parts.append("alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            parts.append("shift")
        name = _KEY_NAMES.get(Qt.Key(key))
        if name is None:
            seq = QKeySequence(key).toString(QKeySequence.SequenceFormat.PortableText).lower()
            name = seq or ""
        if not name:
            return
        parts.append(name)
        self._set("+".join(parts))

    def _set(self, value: str):
        self._recording = False
        self.value = value
        self._refresh()
        self.changed.emit(value)


class PipelineDots(QWidget):
    """
    Compact 4-stage pipeline health indicators for the footer: Audio · VAD · STT · TL.
    - idle: dim muted dot
    - ok/flash: green dot for ~750ms whenever data passes through that stage
    - error: red dot with tooltip showing the error message
    """

    STAGES = ("audio", "vad", "stt", "tl")
    LABELS = {"audio": "Audio", "vad": "VAD", "stt": "STT", "tl": "TL"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = {k: "idle" for k in self.STAGES}
        self._dots = {}
        self._timers = {}

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        for key in self.STAGES:
            wrap = QHBoxLayout()
            wrap.setSpacing(4)
            dot = QLabel("●", self)
            dot.setObjectName("pipeDot")
            dot.setToolTip(f"{self.LABELS[key]}: idle")
            lbl = QLabel(self.LABELS[key], self)
            lbl.setObjectName("pipeLabel")
            wrap.addWidget(dot)
            wrap.addWidget(lbl)
            layout.addLayout(wrap)
            self._dots[key] = dot

            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(750)
            t.timeout.connect(lambda k=key: self._set_idle_if_not_error(k))
            self._timers[key] = t
            self._apply(key, "idle")

    def _apply(self, stage: str, state: str, tip: str = None):
        dot = self._dots.get(stage)
        if dot is None:
            return
        self._state[stage] = state
        color = "#34D399" if state == "ok" else ("#FF6B63" if state == "error" else "rgba(125,133,153,0.45)")
        dot.setStyleSheet(f"color: {color}; font-size: 10px;")
        if tip:
            dot.setToolTip(f"{self.LABELS[stage]}: {tip}")
        elif state == "ok":
            dot.setToolTip(f"{self.LABELS[stage]}: active")
        elif state == "idle":
            dot.setToolTip(f"{self.LABELS[stage]}: idle")

    def _set_idle_if_not_error(self, stage: str):
        if self._state.get(stage) == "ok":
            self._apply(stage, "idle")

    def pulse(self, stage: str):
        if stage not in self._dots:
            return
        self._apply(stage, "ok")
        self._timers[stage].start()

    def set_error(self, stage: str, message: str):
        if stage not in self._dots:
            return
        self._timers[stage].stop()
        self._apply(stage, "error", message)

    def reset_all(self):
        for k in self.STAGES:
            self._timers[k].stop()
            self._apply(k, "idle")


class PravdaCheckBox(QCheckBox):
    """Custom checkbox that paints a crisp ivory checkmark inside the accent-filled box."""

    BOX_SIZE = 16
    GAP = 9

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._accent = QColor("#E5533D")
        self._box_bg = QColor("#242424")
        self._border = QColor("#2E2E2E")
        self._text_color = QColor("#F4F1EA")
        self._check_color = QColor("#F4F1EA")
        self._hovered = False

    def set_theme_colors(self, box_bg: str, border: str, text_color: str, accent: str):
        self._box_bg = QColor(box_bg)
        self._border = QColor(border)
        self._text_color = QColor(text_color)
        self._accent = QColor(accent)
        # Keep checkmark legible on both light and dark accent colors.
        lum = 0.299 * self._accent.red() + 0.587 * self._accent.green() + 0.114 * self._accent.blue()
        self._check_color = QColor("#161616") if lum > 175 else QColor("#F4F1EA")
        self.update()

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        w = self.BOX_SIZE + (self.GAP + fm.horizontalAdvance(self.text()) if self.text() else 0) + 4
        h = max(self.BOX_SIZE, fm.height()) + 4
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        box_y = (self.height() - self.BOX_SIZE) / 2.0
        box_rect = QRectF(0.5, box_y, self.BOX_SIZE - 1.0, self.BOX_SIZE - 1.0)
        checked = self.isChecked()
        enabled = self.isEnabled()

        if checked:
            fill = QColor(self._accent)
            border = QColor(self._accent)
        else:
            fill = QColor(self._box_bg)
            border = QColor(self._accent if (self._hovered or self.hasFocus()) else self._border)

        if not enabled:
            fill.setAlpha(110)
            border.setAlpha(110)

        p.setPen(QPen(border, 1.2))
        p.setBrush(QBrush(fill))
        p.drawRoundedRect(box_rect, 3.0, 3.0)

        if checked:
            chk_color = QColor(self._check_color)
            if not enabled:
                chk_color.setAlpha(140)
            pen = QPen(chk_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            bx, by, bs = box_rect.x(), box_rect.y(), box_rect.width()
            path = QPainterPath()
            path.moveTo(bx + bs * 0.22, by + bs * 0.52)
            path.lineTo(bx + bs * 0.43, by + bs * 0.74)
            path.lineTo(bx + bs * 0.80, by + bs * 0.28)
            p.drawPath(path)

        if self.text():
            txt_color = QColor(self._text_color)
            if not enabled:
                txt_color.setAlpha(120)
            p.setPen(txt_color)
            p.setFont(self.font())
            tx = int(self.BOX_SIZE + self.GAP)
            p.drawText(tx, 0, self.width() - tx, self.height(),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())

        p.end()


class _Chip(QPushButton):
    """Theme preset chip."""

    def __init__(self, name: str, parent=None):
        super().__init__(name, parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("themeChip")


class _NoWheelComboBox(QComboBox):
    """ComboBox that ignores mouse-wheel events when closed so scrolling never changes values."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        event.ignore()


class _NoWheelSlider(QSlider):
    """Slider that ignores mouse-wheel events so scrolling never nudges settings accidentally."""

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        event.ignore()


class _NoWheelSpinBox(QSpinBox):
    """SpinBox that ignores mouse-wheel events so scrolling never changes numbers accidentally."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        event.ignore()


def compute_cc_position(
    w: int,
    h: int,
    position: str,
    custom_pos: bool,
    cc_x,
    cc_y,
    screens=None,
) -> tuple[int, int, QRect]:
    """
    Computes multi-monitor safe (x, y, avail_rect) for CaptionOverlayWindow.
    When custom_pos is True and (cc_x, cc_y) is valid, picks the screen with the largest
    intersection area and clamps inside its availableGeometry(). Falls back to centered
    bottom/top preset on primaryScreen() if no screen intersects (e.g., monitor unplugged).
    """
    screens_list = list(screens) if screens is not None else list(QGuiApplication.screens())
    primary = QGuiApplication.primaryScreen()
    fallback_avail = primary.availableGeometry() if primary is not None else QRect(0, 0, 1920, 1080)

    cx = parse_optional_int(cc_x)
    cy = parse_optional_int(cc_y)
    if custom_pos and cx is not None and cy is not None and screens_list:
        target = QRect(cx, cy, w, h)
        best_avail = None
        best_area = 0
        for scr in screens_list:
            avail = scr.availableGeometry() if hasattr(scr, "availableGeometry") else scr
            inter = avail.intersected(target)
            if not inter.isEmpty():
                area = inter.width() * inter.height()
                if area > best_area:
                    best_area = area
                    best_avail = avail
        if best_avail is not None:
            max_x = max(best_avail.left(), best_avail.right() - w + 1)
            max_y = max(best_avail.top(), best_avail.bottom() - h + 1)
            x = max(best_avail.left(), min(cx, max_x))
            y = max(best_avail.top(), min(cy, max_y))
            return x, y, best_avail

    x = fallback_avail.x() + (fallback_avail.width() - w) // 2
    if position == "top":
        y = fallback_avail.y() + 32
    else:
        y = fallback_avail.y() + fallback_avail.height() - h - 48
    return x, y, fallback_avail


class UpdateNotificationBanner(QFrame):
    """
    Non-intrusive clickable update banner shown below the header bar only when a newer
    GitHub release is detected on startup. Hidden by default so it takes zero space.
    """

    updateClicked = pyqtSignal(str)
    dismissed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("updateBanner")
        self._url = RELEASES_URL
        self._version = ""

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 5, 8, 5)
        lay.setSpacing(8)

        self.dot = QFrame(self)
        self.dot.setFixedSize(7, 7)
        self.dot.setObjectName("updateBannerDot")
        lay.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.action_btn = QPushButton("", self)
        self.action_btn.setObjectName("updateBannerBtn")
        self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.action_btn.clicked.connect(self._on_clicked)
        lay.addWidget(self.action_btn, 1)

        self.dismiss_btn = QPushButton("×", self)
        self.dismiss_btn.setObjectName("updateBannerDismiss")
        self.dismiss_btn.setToolTip("Dismiss")
        self.dismiss_btn.setFixedSize(22, 22)
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self._on_dismiss)
        lay.addWidget(self.dismiss_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.apply_theme({})
        self.hide()

    def apply_theme(self, settings: dict):
        card = settings.get("card_color", "#242424")
        if card.upper() == "#1E1E1E":
            card = "#242424"
        accent = settings.get("accent_color", "#E5533D")
        text = settings.get("text_color", "#F4F1EA")
        muted = settings.get("muted_color", "#9E9A92")
        self.setStyleSheet(f"""
            QFrame#updateBanner {{
                background: {card};
                border: 1px solid {accent};
                border-radius: 6px;
            }}
            QFrame#updateBannerDot {{
                background: {accent};
                border-radius: 3px;
                border: none;
            }}
            QPushButton#updateBannerBtn {{
                background: transparent;
                border: none;
                color: {text};
                font-family: 'Segoe UI';
                font-size: 12px;
                font-weight: 600;
                text-align: left;
                padding: 2px 0px;
            }}
            QPushButton#updateBannerBtn:hover {{
                color: {accent};
            }}
            QPushButton#updateBannerDismiss {{
                background: transparent;
                border: none;
                border-radius: 4px;
                color: {muted};
                font-family: 'Segoe UI';
                font-size: 15px;
                font-weight: 600;
                padding: 0px;
            }}
            QPushButton#updateBannerDismiss:hover {{
                background: rgba(255, 255, 255, 0.08);
                color: {text};
            }}
        """)

    def show_update(self, version: str, url: str):
        clean_ver = str(version or "").lstrip("vV").strip()
        self._version = clean_ver
        self._url = str(url or RELEASES_URL).strip() or RELEASES_URL
        label = f"Update available (v{clean_ver}) — Click to update" if clean_ver else "Update available — Click to update"
        self.action_btn.setText(label)
        self.action_btn.setToolTip(self._url)
        self.show()

    def _on_clicked(self):
        self.updateClicked.emit(self._url)

    def _on_dismiss(self):
        self.hide()
        self.dismissed.emit()


class CaptionOverlayWindow(QWidget):
    """
    Persistent fixed-size floating click-through Closed Caption (CC) subtitle bar
    (parent=None so minimizing or unfocusing the main window never hides it).
    Uses a clean uniform rounded hairline border (no left accent bar), never resizes
    on incoming captions, and stays visible until CC is toggled OFF. Supports temporary
    unlocked drag mode for repositioning across monitors and locking back into click-through.
    """

    positionChanged = pyqtSignal(int, int)

    GWL_EXSTYLE = -20
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    PAD_X = 20
    PAD_Y = 8

    def __init__(self, settings: dict):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._enabled = False
        self._drag_mode = False
        self._dragging = False
        self._drag_offset = QPoint()
        self._position = str(settings.get("cc_position", "bottom"))
        self._custom_pos = bool(settings.get("cc_custom_pos", False))
        self._cc_x = parse_optional_int(settings.get("cc_x"))
        self._cc_y = parse_optional_int(settings.get("cc_y"))
        self._show_original = bool(settings.get("cc_show_original", False))
        self._font_size = clamp_cc_font_size(settings.get("cc_font_size", 22))
        self._cc_width = clamp_cc_width(settings.get("cc_width", 760))
        self._cc_height = clamp_cc_height(settings.get("cc_height", 96))
        self._bg_hex = settings.get("bg_color", "#161616")
        self._border_hex = settings.get("border_color", "#2E2E2E")
        self._text_hex = settings.get("text_color", "#F4F1EA")
        self._muted_hex = settings.get("muted_color", "#9E9A92")
        self._orig_text = ""
        self._trans_text = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.pill = QFrame(self)
        self.pill.setObjectName("ccPill")
        lay = QVBoxLayout(self.pill)
        lay.setContentsMargins(self.PAD_X, self.PAD_Y, self.PAD_X, self.PAD_Y)
        lay.setSpacing(3)

        self.orig_lbl = QLabel("", self.pill)
        self.orig_lbl.setObjectName("ccOrig")
        self.orig_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.orig_lbl.setWordWrap(False)
        self.orig_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.orig_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        lay.addWidget(self.orig_lbl, 0)

        self.trans_lbl = QLabel("", self.pill)
        self.trans_lbl.setObjectName("ccTrans")
        self.trans_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.trans_lbl.setWordWrap(True)
        self.trans_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.trans_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        lay.addWidget(self.trans_lbl, 1)

        outer.addWidget(self.pill)

        self._hook_primary_screen()
        self.apply_theme(settings)
        self.hide()

    def _hook_primary_screen(self):
        try:
            scr = QGuiApplication.primaryScreen()
            if scr is not None:
                scr.availableGeometryChanged.connect(lambda _r: self._apply_geometry())
        except Exception:
            pass

    def _apply_win32_styles(self):
        try:
            hwnd = int(self.winId())
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, self.GWL_EXSTYLE)
            if self._drag_mode:
                wanted = (ex | self.WS_EX_LAYERED) & ~(self.WS_EX_TRANSPARENT | self.WS_EX_NOACTIVATE)
            else:
                wanted = ex | self.WS_EX_NOACTIVATE | self.WS_EX_TRANSPARENT | self.WS_EX_LAYERED
            if wanted != ex:
                ctypes.windll.user32.SetWindowLongW(hwnd, self.GWL_EXSTYLE, wanted)
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_win32_styles()

    def _update_pill_stylesheet(self):
        bg = QColor(self._bg_hex)
        orig_px = max(11, self._font_size - 7)
        if self._drag_mode:
            border_css = "1.5px dashed #E5533D"
        else:
            border_css = f"1px solid {self._border_hex}"
        self.pill.setStyleSheet(f"""
            QFrame#ccPill {{
                background: rgba({bg.red()}, {bg.green()}, {bg.blue()}, 218);
                border: {border_css};
                border-radius: 8px;
            }}
            QLabel#ccOrig {{
                color: {self._muted_hex};
                font-family: 'Segoe UI Variable Text', 'Segoe UI';
                font-size: {orig_px}px;
                background: transparent;
            }}
            QLabel#ccTrans {{
                color: {self._text_hex};
                font-family: 'Segoe UI Variable Text', 'Segoe UI';
                font-size: {self._font_size}px;
                font-weight: 600;
                background: transparent;
            }}
        """)

    def set_drag_mode(self, enabled: bool):
        enabled = bool(enabled)
        if enabled == self._drag_mode:
            self._apply_win32_styles()
            return
        self._drag_mode = enabled
        self._dragging = False
        base_flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        if enabled:
            flags = base_flags
        else:
            flags = (
                base_flags
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
        was_visible = self.isVisible() or self._enabled
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not enabled)
        self.setWindowFlags(flags)
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not enabled)
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, not enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not enabled)
        cursor = Qt.CursorShape.SizeAllCursor if enabled else Qt.CursorShape.ArrowCursor
        self.setCursor(cursor)
        self.pill.setCursor(cursor)
        self.orig_lbl.setCursor(cursor)
        self.trans_lbl.setCursor(cursor)
        self._update_pill_stylesheet()
        if not self._trans_text:
            self._render_idle_state()
        if self._enabled and was_visible:
            self._apply_geometry()
            self.show()
            self._apply_win32_styles()
            self.raise_()
        else:
            self._apply_win32_styles()

    def is_drag_mode(self) -> bool:
        return self._drag_mode

    def mousePressEvent(self, event):
        if self._drag_mode and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_mode and self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_mode and self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._custom_pos = True
            self._cc_x = int(self.x())
            self._cc_y = int(self.y())
            self.positionChanged.emit(self._cc_x, self._cc_y)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @staticmethod
    def _clean_text(text: str) -> str:
        return " ".join((text or "").split())

    def _fit_tail_to_rect(self, label: QLabel, text: str, max_w: int, max_h: int) -> str:
        """
        Keeps the most recent words visible inside (max_w x max_h) when wrapped text overflows
        the fixed CC box height.
        """
        if not text:
            return ""
        fm = QFontMetrics(label.font())
        avail_w = max(40, int(max_w))
        avail_h = max(fm.height(), int(max_h))

        def _fits(candidate: str) -> bool:
            rect = fm.boundingRect(QRect(0, 0, avail_w, 10000), Qt.TextFlag.TextWordWrap, candidate)
            return rect.height() <= avail_h

        if _fits(text):
            return text

        words = text.split(" ")
        if len(words) <= 1:
            return fm.elidedText(text, Qt.TextElideMode.ElideLeft, avail_w)

        # Binary-search for the longest trailing suffix of words that fits cleanly with "… ".
        lo, hi = 1, len(words)
        best = "… " + words[-1]
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = "… " + " ".join(words[-mid:])
            if _fits(candidate):
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    def _render_caption_labels(self):
        inner_w = max(80, self.width() - (self.PAD_X * 2) - 4)
        inner_h = max(24, self.height() - (self.PAD_Y * 2) - 4)

        show_orig = self._show_original and bool(self._orig_text)
        orig_h = 0
        if show_orig:
            orig_fm = QFontMetrics(self.orig_lbl.font())
            orig_h = orig_fm.height() + 4
            self.orig_lbl.setFixedHeight(orig_h)
            elided_orig = orig_fm.elidedText(self._orig_text, Qt.TextElideMode.ElideLeft, inner_w)
            self.orig_lbl.setText(elided_orig)
            self.orig_lbl.show()
        else:
            self.orig_lbl.setText("")
            self.orig_lbl.hide()

        trans_max_h = max(18, inner_h - orig_h - (3 if show_orig else 0))
        fitted = self._fit_tail_to_rect(self.trans_lbl, self._trans_text, inner_w, trans_max_h)
        self.trans_lbl.setText(fitted)

    def apply_theme(self, settings: dict):
        self._bg_hex = settings.get("bg_color", "#161616")
        self._border_hex = settings.get("border_color", "#2E2E2E")
        self._text_hex = settings.get("text_color", "#F4F1EA")
        self._muted_hex = settings.get("muted_color", "#9E9A92")
        self._position = str(settings.get("cc_position", "bottom"))
        self._custom_pos = bool(settings.get("cc_custom_pos", False))
        self._cc_x = parse_optional_int(settings.get("cc_x"))
        self._cc_y = parse_optional_int(settings.get("cc_y"))
        self._show_original = bool(settings.get("cc_show_original", False))
        self._cc_width = clamp_cc_width(settings.get("cc_width", 760))
        self._cc_height = clamp_cc_height(settings.get("cc_height", 96))
        self._font_size = clamp_cc_font_size(settings.get("cc_font_size", 22))

        orig_px = max(11, self._font_size - 7)
        self._update_pill_stylesheet()
        orig_font = make_font("Segoe UI Variable Text, Segoe UI", orig_px)
        orig_font.setPixelSize(orig_px)
        trans_font = make_font("Segoe UI Variable Text, Segoe UI", self._font_size, bold=True)
        trans_font.setPixelSize(self._font_size)
        self.orig_lbl.setFont(orig_font)
        self.trans_lbl.setFont(trans_font)
        self._apply_geometry()
        if self._trans_text:
            self._render_caption_labels()
        else:
            self._render_idle_state()

    def _render_idle_state(self):
        orig_fm = QFontMetrics(self.orig_lbl.font())
        self.orig_lbl.setFixedHeight(orig_fm.height() + 4)
        self.orig_lbl.setText(
            "Drag to reposition — lock when done" if self._drag_mode else "Closed captions active"
        )
        self.orig_lbl.show()
        self.trans_lbl.setText("")

    def _ensure_shown(self):
        if not self.isVisible():
            self._apply_geometry()
            self.show()
        self._apply_win32_styles()
        self.raise_()

    def set_enabled(self, enabled: bool):
        self._enabled = bool(enabled)
        if self._enabled:
            if self._trans_text:
                self._render_caption_labels()
            else:
                self._render_idle_state()
            self._ensure_shown()
        else:
            self._orig_text = ""
            self._trans_text = ""
            self.orig_lbl.setText("")
            self.trans_lbl.setText("")
            self.orig_lbl.hide()
            if self.isVisible():
                self.hide()

    def is_enabled(self) -> bool:
        return self._enabled

    def set_caption(self, trans_text: str, orig_text: str = ""):
        if not self._enabled:
            return
        trans = self._clean_text(trans_text)
        orig = self._clean_text(orig_text)
        if not trans:
            return
        self._trans_text = trans
        self._orig_text = orig
        self._render_caption_labels()
        self._ensure_shown()

    def clear(self):
        self._orig_text = ""
        self._trans_text = ""
        if self._enabled:
            self._render_idle_state()
            self._ensure_shown()
        else:
            self.orig_lbl.setText("")
            self.trans_lbl.setText("")
            self.orig_lbl.hide()
            if self.isVisible():
                self.hide()

    def _apply_geometry(self):
        scr = QGuiApplication.primaryScreen()
        primary_avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1920, 1080)
        w = min(self._cc_width, max(240, primary_avail.width() - 32))
        h = min(self._cc_height, max(56, primary_avail.height() - 64))
        x, y, chosen_avail = compute_cc_position(
            w, h, self._position, self._custom_pos, self._cc_x, self._cc_y,
        )
        # Re-clamp size if positioned onto a smaller secondary monitor
        w = min(w, max(240, chosen_avail.width() - 32))
        h = min(h, max(56, chosen_avail.height() - 64))
        x, y, _ = compute_cc_position(
            w, h, self._position, self._custom_pos, self._cc_x, self._cc_y,
        )
        self.setFixedSize(w, h)
        self.pill.setFixedSize(w, h)
        self.move(x, y)


class SettingsDialog(QDialog):
    """
    Landscape horizontal tabbed Settings dialog styled in the matte Pravda editorial theme.
    - Non-restart settings emit settingsChanged(dict) for live preview.
    - Restart-requiring settings are staged against the snapshot taken on open:
      * No restart diffs -> primary button reads "Apply & Close", notice hidden.
      * Any restart diff -> primary button reads "Apply", left notice reads "Restart required to apply".
      * Reverting diffs back to initial values restores "Apply & Close".
    - Clicking Apply / Apply & Close saves all changes and closes cleanly without force-restarting.
    """

    settingsChanged = pyqtSignal(dict)
    applyRestartRequested = pyqtSignal(dict)
    replayTutorialRequested = pyqtSignal()
    settingsTutorialDone = pyqtSignal()
    ccDragModeChanged = pyqtSignal(bool)
    ccResetPositionRequested = pyqtSignal()

    RESTART_KEYS = (
        "whisper_model", "beam_size", "translator_backend", "local_ct2_model",
        "deepseek_model", "api_keys", "openai_base_url", "openai_model",
        "anthropic_model", "ui_scale",
    )

    UI_SCALES = [
        (0.75, "75%"),
        (0.85, "85%"),
        (0.90, "90%"),
        (1.00, "100% (Default)"),
        (1.10, "110%"),
        (1.25, "125%"),
        (1.35, "135%"),
        (1.50, "150%"),
    ]

    MODELS = [
        ("auto", "Auto (best for this PC)"),
        ("small", "small - fastest, lowest quality"),
        ("medium", "medium - balanced"),
        ("large-v3-turbo", "large-v3-turbo - fast and accurate (GPU)"),
        ("large-v3", "large-v3 - most accurate (GPU, slower)"),
    ]
    BACKENDS = [
        ("google", "Google Translate (free, no key)"),
        ("local_ct2", "Local (Offline CTranslate2 · NLLB-200)"),
        ("deepl", "DeepL API"),
        ("deepseek", "DeepSeek API"),
        ("openai", "OpenAI-compatible (OpenAI, OpenRouter, Groq, LM Studio, Ollama)"),
        ("anthropic", "Anthropic Claude API"),
    ]
    HOTKEYS = [
        ("voice_mic", "Translate my voice (toggle mic)"),
        ("clear_chat", "Clear chat"),
        ("stop", "Stop listening"),
        ("speak_last", "Read last translation aloud"),
        ("toggle_click_through", "Click-through on/off"),
    ]

    def __init__(self, settings: dict, voices=None, parent=None, restart_keys=None):
        super().__init__(parent)
        self.setWindowTitle("Pravda Translations — Settings")
        self.setModal(True)
        scr = (parent.screen() if parent is not None and parent.screen() is not None else QGuiApplication.primaryScreen())
        avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1280, 720)
        min_w = min(820, max(540, avail.width() - 24))
        min_h = min(465, max(360, avail.height() - 24))
        init_w = min(840, max(min_w, avail.width() - 24))
        init_h = min(505, max(min_h, avail.height() - 24))
        self.setMinimumSize(min_w, min_h)
        self.resize(init_w, init_h)
        if parent is not None and not parent.windowIcon().isNull():
            self.setWindowIcon(parent.windowIcon())
        self._restart_keys = tuple(restart_keys) if restart_keys is not None else self.RESTART_KEYS
        self.s = copy.deepcopy(settings)
        self.s.setdefault("hotkeys", {})
        self.s.setdefault("api_keys", {})
        self.s["ui_scale"] = clamp_ui_scale(self.s.get("ui_scale", 1.0))
        self._initial_restart_snapshot = self._extract_restart_snapshot(self.s)
        self._initial_settings_snapshot = self._extract_full_snapshot(self.s)
        self._pending_restart_keys = set()
        self._applied_on_accept = False
        self._checkboxes: list[PravdaCheckBox] = []
        self._update_worker = None
        self._update_url = RELEASES_URL
        self._update_status_full = f"v{APP_VERSION}"
        self._tutorial = None
        self._did_auto_guide = False

        self._apply_dialog_style()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 14, 20, 14)
        outer.setSpacing(10)

        # Editorial header: serif PRAVDA + SETTINGS | compact version/update controls + ? Guide
        header = QHBoxLayout()
        header.setSpacing(8)
        brand_lbl = QLabel("PRAVDA", self)
        brand_lbl.setObjectName("pravdaWordmark")
        sub_lbl = QLabel("SETTINGS", self)
        sub_lbl.setObjectName("pravdaSub")
        header.addWidget(brand_lbl)
        header.addWidget(sub_lbl, 0, Qt.AlignmentFlag.AlignBottom)
        header.addStretch(1)

        self.update_status_lbl = QLabel("", self)
        self.update_status_lbl.setObjectName("updateStatus")
        self.update_status_lbl.setMaximumWidth(165)
        self.update_status_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.update_status_lbl)

        self.download_update_btn = QPushButton("Download Update", self)
        self.download_update_btn.setObjectName("pravdaHeaderPrimary")
        self.download_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_update_btn.clicked.connect(self._on_download_update)
        self.download_update_btn.hide()
        header.addWidget(self.download_update_btn)

        self.check_update_btn = QPushButton("Check for Updates", self)
        self.check_update_btn.setObjectName("pravdaHeaderGhost")
        self.check_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.check_update_btn.clicked.connect(self._on_check_updates)
        header.addWidget(self.check_update_btn)

        self.guide_btn = QPushButton("?  Guide", self)
        self.guide_btn.setObjectName("pravdaHeaderGhost")
        self.guide_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.guide_btn.setToolTip("Walk through each Settings tab")
        self.guide_btn.clicked.connect(self._launch_settings_tutorial)
        header.addWidget(self.guide_btn)

        self._set_update_status(f"v{APP_VERSION}")
        outer.addLayout(header)

        rule = QFrame(self)
        rule.setObjectName("pravdaRule")
        rule.setFixedHeight(1)
        outer.addWidget(rule)

        # Horizontal top tab bar (no scroll buttons / overflow arrows)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("pravdaTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(False)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.addTab(self._build_appearance_tab(), "APPEARANCE")
        self.tabs.addTab(self._build_translation_tab(), "TRANSLATION")
        self.tabs.addTab(self._build_voice_tab(voices or []), "VOICE")
        self.tabs.addTab(self._build_hotkeys_tab(), "HOTKEYS")
        self.tabs.addTab(self._build_advanced_tab(), "ADVANCED")
        self.tabs.setCurrentIndex(0)
        outer.addWidget(self.tabs, 1)

        # Bottom horizontal action bar (buttons always stay compact right-aligned)
        bottom_rule = QFrame(self)
        bottom_rule.setObjectName("dialogHairline")
        bottom_rule.setFixedHeight(1)
        outer.addWidget(bottom_rule)

        self.footer_bar = QWidget(self)
        footer = QHBoxLayout(self.footer_bar)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(10)
        self.replay_tutorial_btn = QPushButton("Replay Tutorial", self.footer_bar)
        self.replay_tutorial_btn.setObjectName("pravdaGhost")
        self.replay_tutorial_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.replay_tutorial_btn.clicked.connect(self._on_replay_tutorial)
        footer.addWidget(self.replay_tutorial_btn)
        self.restart_notice = QLabel("Restart required to apply", self.footer_bar)
        self.restart_notice.setObjectName("restartNotice")
        self.restart_notice.hide()
        self.apply_status = self.restart_notice  # compat alias
        footer.addWidget(self.restart_notice)
        footer.addStretch(1)
        self.apply_btn = QPushButton("Apply && Close", self.footer_bar)
        self.apply_btn.setObjectName("pravdaPrimary")
        self.apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        self.apply_btn.hide()
        footer.addWidget(self.apply_btn)
        self.close_btn = QPushButton("Close", self.footer_bar)
        self.close_btn.setObjectName("pravdaGhost")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.close)
        footer.addWidget(self.close_btn)
        outer.addWidget(self.footer_bar)

        self._apply_dialog_style()
        self._refresh_apply_state()

    def _extract_restart_snapshot(self, cfg: dict) -> dict:
        snap = {}
        for k in self._restart_keys:
            val = cfg.get(k)
            if isinstance(val, dict):
                snap[k] = {str(dk): ("" if dv is None else str(dv)) for dk, dv in val.items()}
            else:
                snap[k] = val
        return snap

    def _extract_full_snapshot(self, cfg: dict) -> dict:
        snap = {}
        for k, val in cfg.items():
            if k == "has_seen_settings_tutorial":
                continue
            if isinstance(val, dict):
                snap[k] = {str(dk): ("" if dv is None else str(dv)) for dk, dv in val.items()}
            else:
                snap[k] = copy.deepcopy(val)
        return snap

    def _has_any_changes(self) -> bool:
        return self._extract_full_snapshot(self.s) != self._initial_settings_snapshot

    def _make_checkbox(self, text: str, parent, checked: bool, on_toggle) -> PravdaCheckBox:
        cb = PravdaCheckBox(text, parent)
        cb.setChecked(bool(checked))
        cb.toggled.connect(on_toggle)
        self._checkboxes.append(cb)
        return cb

    def _apply_dialog_style(self):
        bg = self.s.get("bg_color", "#161616")
        card = self.s.get("card_color", "#1E1E1E")
        elev = "#242424"
        border = self.s.get("border_color", "#2E2E2E")
        text = self.s.get("text_color", "#F4F1EA")
        muted = self.s.get("muted_color", "#9E9A92")
        accent = self.s.get("accent_color", "#E5533D")
        hover_accent = "#C8402A" if accent.upper() == "#E5533D" else accent
        self.setStyleSheet(f"""
        QDialog {{ background: {bg}; color: {text}; }}
        QLabel {{ background: transparent; color: {text}; font-size: 12px; }}
        QLabel#pravdaWordmark {{
            font-family: Georgia, 'Times New Roman', serif;
            font-size: 20px; font-weight: 700; letter-spacing: 2px; color: {text};
        }}
        QLabel#pravdaSub {{
            font-family: 'Segoe UI'; font-size: 10px; font-weight: 600;
            letter-spacing: 3px; color: {muted}; padding-bottom: 4px;
        }}
        QLabel#restartNotice {{
            color: {accent}; font-size: 11px; font-weight: 600; letter-spacing: 0.4px;
        }}
        QFrame#pravdaRule {{ background: {accent}; border: none; }}
        QFrame#dialogHairline {{ background: {border}; border: none; }}
        QFrame#settingsCard {{
            background: {card}; border: 1px solid {border}; border-radius: 6px;
        }}
        QLabel#sectionLabel {{
            color: {muted}; font-size: 10px; font-weight: 700; letter-spacing: 1.8px;
        }}
        QLabel#muted {{ color: {muted}; font-size: 11px; }}
        QTabWidget#pravdaTabs::pane {{
            border: none; background: transparent; padding-top: 10px;
        }}
        QTabWidget#pravdaTabs QTabBar::tab {{
            background: transparent; color: {muted}; border: none;
            border-bottom: 2px solid transparent;
            padding: 8px 12px; margin-right: 2px;
            font-family: 'Segoe UI'; font-size: 11px; font-weight: 600; letter-spacing: 1.3px;
        }}
        QTabWidget#pravdaTabs QTabBar::tab:hover {{ color: {text}; }}
        QTabWidget#pravdaTabs QTabBar::tab:selected {{
            color: {text}; border-bottom: 2px solid {accent};
        }}
        QLineEdit, QComboBox, QSpinBox {{
            background: {elev}; color: {text}; border: 1px solid {border};
            border-radius: 4px; padding: 5px 9px; font-size: 12px;
        }}
        QLineEdit:focus, QComboBox:hover, QSpinBox:hover {{ border-color: {accent}; }}
        QComboBox::drop-down {{ border: none; width: 20px; }}
        QComboBox QAbstractItemView {{
            background: {card}; color: {text}; border: 1px solid {border};
            selection-background-color: {accent}; selection-color: #FFFFFF; outline: none;
        }}
        QSlider::groove:horizontal {{ height: 3px; background: {border}; border-radius: 1px; }}
        QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 1px; }}
        QSlider::handle:horizontal {{
            background: {text}; width: 12px; height: 12px; margin: -5px 0; border-radius: 6px;
        }}
        QPushButton#modeSeg {{
            background: {elev}; color: {muted}; border: 1px solid {border};
            border-radius: 4px; padding: 6px 12px; font-size: 11px; font-weight: 600;
        }}
        QPushButton#modeSeg:hover {{ color: {text}; border-color: {accent}; }}
        QPushButton#modeSeg:checked {{
            background: {accent}; color: #F4F1EA; border-color: {accent};
        }}
        QPushButton#themeChip {{
            background: {elev}; border: 1px solid {border}; border-radius: 4px;
            padding: 6px 8px; color: {text}; font-size: 11px; font-weight: 600;
        }}
        QPushButton#themeChip:hover {{ border-color: {accent}; }}
        QPushButton#themeChip:checked {{
            border: 1px solid {accent}; background: {card}; color: {accent};
        }}
        QPushButton#hotkeyEdit {{
            background: {elev}; border: 1px solid {border}; border-radius: 4px;
            padding: 4px 10px; color: {text}; font-size: 11px; font-weight: 600; min-width: 132px;
        }}
        QPushButton#hotkeyEdit:hover {{ border-color: {accent}; }}
        QPushButton#hotkeyEdit[recording="true"] {{
            border: 1px solid {accent}; color: {accent};
        }}
        QPushButton#pravdaPrimary {{
            background: {accent}; color: #F4F1EA; border: none; border-radius: 4px;
            padding: 7px 16px; font-size: 11px; font-weight: 700; letter-spacing: 0.6px;
        }}
        QPushButton#pravdaPrimary:hover {{ background: {hover_accent}; }}
        QPushButton#pravdaGhost {{
            background: transparent; color: {text}; border: 1px solid {border};
            border-radius: 4px; padding: 7px 16px; font-size: 11px; font-weight: 600;
        }}
        QPushButton#pravdaGhost:hover {{ border-color: {accent}; color: {accent}; }}
        QLabel#updateStatus {{ color: {muted}; font-size: 11px; }}
        QPushButton#pravdaHeaderGhost {{
            background: transparent; color: {text}; border: 1px solid {border};
            border-radius: 4px; padding: 4px 10px; font-size: 11px; font-weight: 600;
        }}
        QPushButton#pravdaHeaderGhost:hover {{ border-color: {accent}; color: {accent}; }}
        QPushButton#pravdaHeaderGhost:disabled {{ color: {muted}; border-color: {border}; }}
        QPushButton#pravdaHeaderPrimary {{
            background: {accent}; color: #F4F1EA; border: none;
            border-radius: 4px; padding: 4px 10px; font-size: 11px; font-weight: 700;
        }}
        QPushButton#pravdaHeaderPrimary:hover {{ background: {hover_accent}; }}
        """)
        for cb in getattr(self, "_checkboxes", []):
            cb.set_theme_colors(elev, border, text, accent)
        if hasattr(self, "update_status_lbl"):
            self._set_update_status(self._update_status_full)

    # -- helpers
    def _section(self, text: str, parent) -> QLabel:
        lbl = QLabel(text.upper(), parent)
        lbl.setObjectName("sectionLabel")
        return lbl

    def _card(self, parent) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame(parent)
        card.setObjectName("settingsCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(9)
        return card, lay

    # -- tabs (2-column horizontal grid layout)
    def _build_advanced_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        grid = QGridLayout()
        grid.setSpacing(12)

        # Left card: Model & Timing
        c_left, lv = self._card(tab)
        self._tab4_left = c_left
        lv.addWidget(self._section("Recognition Engine", c_left))
        self.model_combo = self._combo_row(
            lv, c_left, "Whisper model", self.MODELS,
            self.s.get("whisper_model", "auto"),
            lambda v: self._stage("whisper_model", v), min_width=195,
        )
        self.beam_combo = self._combo_row(
            lv, c_left, "Decoding",
            [(1, "Fast (beam 1)"), (2, "Balanced (beam 2)"), (5, "Accurate (beam 5)")],
            int(self.s.get("beam_size", 2)),
            lambda v: self._stage("beam_size", v), min_width=195,
        )
        self._slider_row(
            lv, c_left, "Pause cut", 3, 15,
            int(round(float(self.s.get("silence_pause", 0.6)) * 10)),
            lambda v: f"{v / 10:.1f} s",
            lambda v: self._set("silence_pause", round(v / 10, 1)), slider_width=130,
        )
        lv.addStretch(1)

        # Right card: Audio Mode & Context (live, never restarts Whisper)
        c_right, rv = self._card(tab)
        self._tab4_right = c_right
        rv.addWidget(self._section("Audio Mode & Context", c_right))

        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        mode_row.addWidget(QLabel("Audio mode", c_right))
        mode_row.addStretch(1)
        self.voice_mode_btn = QPushButton("Voice Chat", c_right)
        self.voice_mode_btn.setObjectName("modeSeg")
        self.voice_mode_btn.setCheckable(True)
        self.voice_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.music_mode_btn = QPushButton("Music / Media", c_right)
        self.music_mode_btn.setObjectName("modeSeg")
        self.music_mode_btn.setCheckable(True)
        self.music_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)

        is_music = bool(self.s.get("music_mode", False))
        self.voice_mode_btn.setChecked(not is_music)
        self.music_mode_btn.setChecked(is_music)
        self.voice_mode_btn.clicked.connect(lambda: self._pick_audio_mode(False))
        self.music_mode_btn.clicked.connect(lambda: self._pick_audio_mode(True))
        mode_row.addWidget(self.voice_mode_btn)
        mode_row.addWidget(self.music_mode_btn)
        rv.addLayout(mode_row)

        ctx_check = self._make_checkbox(
            "Context guessing (infer unclear words)", c_right,
            bool(self.s.get("context_assist", True)),
            lambda v: self._set("context_assist", bool(v)),
        )
        rv.addWidget(ctx_check)

        self._slider_row(
            rv, c_right, "Context window", 1, 8, int(self.s.get("context_window", 4)),
            lambda v: f"{v} lines", lambda v: self._set("context_window", int(v)), slider_width=130,
        )
        prompt_edit = self._line_row(
            rv, c_right, "Initial prompt", self.s.get("initial_prompt", ""),
            lambda v: self._set("initial_prompt", v.strip()), min_width=195,
        )
        prompt_edit.setPlaceholderText("Optional vocabulary / callouts…")
        rv.addStretch(1)

        grid.addWidget(c_left, 0, 0)
        grid.addWidget(c_right, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid, 1)

        note = QLabel(
            "Defaults work automatically for most computers — only adjust these if you want custom speech-engine tuning.",
            tab,
        )
        note.setObjectName("muted")
        note.setWordWrap(True)
        root.addWidget(note)
        return tab

    def _build_translation_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        grid = QGridLayout()
        grid.setSpacing(12)
        keys = self.s.get("api_keys", {})

        # Left card: Provider, Local CT2, DeepL, DeepSeek
        c_left, lv = self._card(tab)
        self._tab1_left = c_left
        lv.addWidget(self._section("Engine & Providers", c_left))
        self.backend_combo = self._combo_row(
            lv, c_left, "Service", self.BACKENDS,
            self.s.get("translator_backend", "google"),
            lambda v: self._stage("translator_backend", v), min_width=205,
        )
        self._line_row(
            lv, c_left, "Local CT2 model", self.s.get("local_ct2_model", ""),
            lambda v: self._stage("local_ct2_model", v.strip()), min_width=205,
        )
        self._line_row(
            lv, c_left, "DeepL key", keys.get("deepl", ""),
            lambda v: self._stage_nested("api_keys", "deepl", v),
            secret=True, min_width=205,
        )
        self._line_row(
            lv, c_left, "DeepSeek key", keys.get("deepseek", ""),
            lambda v: self._stage_nested("api_keys", "deepseek", v),
            secret=True, min_width=205,
        )
        self._line_row(
            lv, c_left, "DeepSeek model", self.s.get("deepseek_model", "deepseek-chat"),
            lambda v: self._stage("deepseek_model", v.strip()), min_width=205,
        )
        lv.addStretch(1)

        # Right card: OpenAI-compatible & Anthropic
        c_right, rv = self._card(tab)
        rv.addWidget(self._section("OpenAI-Compatible & Anthropic", c_right))
        self._line_row(
            rv, c_right, "OpenAI key", keys.get("openai", ""),
            lambda v: self._stage_nested("api_keys", "openai", v),
            secret=True, min_width=205,
        )
        self._line_row(
            rv, c_right, "OpenAI URL", self.s.get("openai_base_url", ""),
            lambda v: self._stage("openai_base_url", v.strip()), min_width=205,
        )
        self._line_row(
            rv, c_right, "OpenAI model", self.s.get("openai_model", ""),
            lambda v: self._stage("openai_model", v.strip()), min_width=205,
        )
        self._line_row(
            rv, c_right, "Anthropic key", keys.get("anthropic", ""),
            lambda v: self._stage_nested("api_keys", "anthropic", v),
            secret=True, min_width=205,
        )
        self._line_row(
            rv, c_right, "Anthropic model", self.s.get("anthropic_model", ""),
            lambda v: self._stage("anthropic_model", v.strip()), min_width=205,
        )
        rv.addStretch(1)

        grid.addWidget(c_left, 0, 0)
        grid.addWidget(c_right, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid, 1)

        hint = QLabel(
            "Env vars DEEPL_API_KEY, DEEPSEEK_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY also work. "
            "Without a key the app falls back to Google. Keys are stored in settings.json.",
            tab,
        )
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        root.addWidget(hint)
        return tab

    def _build_appearance_tab(self) -> QWidget:
        tab = QWidget()
        grid = QGridLayout(tab)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(12)

        # Left card: Theme presets + Closed Captions (live, wrapped cleanly so no clipping at 125%-150%)
        c_left, lv = self._card(tab)
        lv.setSpacing(5)
        self._tab0_left = c_left
        lv.addWidget(self._section("Theme Presets", c_left))
        chips = QGridLayout()
        chips.setSpacing(5)
        self._chips = {}
        for i, name in enumerate(THEMES):
            chip = _Chip(name, c_left)
            chip.setChecked(name == self.s.get("theme"))
            chip.clicked.connect(lambda _=False, n=name: self._pick_theme(n))
            self._chips[name] = chip
            chips.addWidget(chip, i // 2, i % 2)
        lv.addLayout(chips)

        cc_rule = QFrame(c_left)
        cc_rule.setObjectName("dialogHairline")
        cc_rule.setFixedHeight(1)
        lv.addWidget(cc_rule)

        lv.addWidget(self._section("Closed Captions", c_left))
        self.cc_pos_combo = self._combo_row(
            lv, c_left, "Caption position",
            [("bottom", "Bottom"), ("top", "Top")],
            str(self.s.get("cc_position", "bottom")),
            self._on_cc_position_preset,
            fixed_width=130,
        )
        self.cc_font_slider = self._slider_row(
            lv, c_left, "Caption text size", 14, 38,
            clamp_cc_font_size(self.s.get("cc_font_size", 22)),
            lambda v: f"{v} px", lambda v: self._set("cc_font_size", clamp_cc_font_size(v)), slider_width=120,
        )
        # Integer step sliders: 18..70 * 20 = 360..1400 px; 14..60 * 4 = 56..240 px.
        cc_w_init = clamp_cc_width(self.s.get("cc_width", 760))
        self.cc_width_slider = self._slider_row(
            lv, c_left, "Caption width", 18, 70,
            max(18, min(70, round(cc_w_init / 20))),
            lambda v: f"{v * 20} px", lambda v: self._set("cc_width", int(v * 20)), slider_width=120,
        )
        cc_h_init = clamp_cc_height(self.s.get("cc_height", 96))
        self.cc_height_slider = self._slider_row(
            lv, c_left, "Caption height", 14, 60,
            max(14, min(60, round(cc_h_init / 4))),
            lambda v: f"{v * 4} px", lambda v: self._set("cc_height", int(v * 4)), slider_width=120,
        )
        self.cc_orig_check = self._make_checkbox(
            "Show original line", c_left,
            bool(self.s.get("cc_show_original", False)),
            lambda v: self._set("cc_show_original", bool(v)),
        )
        lv.addWidget(self.cc_orig_check)

        cc_pos_btns = QHBoxLayout()
        cc_pos_btns.setSpacing(6)
        self.cc_move_btn = QPushButton("Move CC Box", c_left)
        self.cc_move_btn.setObjectName("modeSeg")
        self.cc_move_btn.setCheckable(True)
        self.cc_move_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cc_move_btn.toggled.connect(self._on_cc_move_toggled)
        cc_pos_btns.addWidget(self.cc_move_btn, 1)

        self.cc_reset_pos_btn = QPushButton("Reset Position", c_left)
        self.cc_reset_pos_btn.setObjectName("pravdaGhost")
        self.cc_reset_pos_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cc_reset_pos_btn.clicked.connect(self._on_cc_reset_position)
        cc_pos_btns.addWidget(self.cc_reset_pos_btn, 1)
        lv.addLayout(cc_pos_btns)

        lv.addStretch(1)

        # Right card: Typography, Opacity, History, UI Scale
        c_right, rv = self._card(tab)
        self._tab0_right = c_right
        rv.addWidget(self._section("Display & Transcript", c_right))
        self._slider_row(
            rv, c_right, "Font size", 11, 26, int(self.s.get("font_size", 15)),
            lambda v: f"{v} px", lambda v: self._set("font_size", v), slider_width=150,
        )
        self._slider_row(
            rv, c_right, "Window opacity", 40, 100,
            int(round(float(self.s.get("opacity", 0.96)) * 100)),
            lambda v: f"{v}%", lambda v: self._set("opacity", round(v / 100.0, 2)), slider_width=150,
        )

        hist_row = QHBoxLayout()
        hist_row.addWidget(QLabel("Keep last N chats", c_right))
        hist_row.addStretch(1)
        spin = _NoWheelSpinBox(c_right)
        spin.setRange(0, 500)
        spin.setSpecialValueText("Infinite")
        spin.setValue(max(0, int(self.s.get("history_limit", 20) or 0)))
        spin.setFixedWidth(96)
        spin.valueChanged.connect(lambda v: self._set("history_limit", v))
        hist_row.addWidget(spin)
        rv.addLayout(hist_row)

        scale_rule = QFrame(c_right)
        scale_rule.setObjectName("dialogHairline")
        scale_rule.setFixedHeight(1)
        rv.addWidget(scale_rule)

        self.ui_scale_combo = self._combo_row(
            rv, c_right, "UI scale", self.UI_SCALES,
            clamp_ui_scale(self.s.get("ui_scale", 1.0)),
            lambda v: self._stage("ui_scale", clamp_ui_scale(v)),
            fixed_width=150,
        )
        scale_note = QLabel(
            "Scales the whole window, buttons, and menus (restart required). "
            "Multiplies on top of Windows Display Scaling.",
            c_right,
        )
        scale_note.setObjectName("muted")
        scale_note.setWordWrap(True)
        rv.addWidget(scale_note)
        rv.addStretch(1)

        grid.addWidget(c_left, 0, 0)
        grid.addWidget(c_right, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(0, 1)
        return tab

    def _build_voice_tab(self, voices) -> QWidget:
        tab = QWidget()
        grid = QGridLayout(tab)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(12)

        # Left card: Read Aloud Options
        c_left, lv = self._card(tab)
        self._tab2_card = c_left
        lv.addWidget(self._section("Read Aloud Options", c_left))
        auto_read_check = self._make_checkbox(
            "Read Aloud (speak incoming translations)", c_left,
            bool(self.s.get("tts_auto_read", False)),
            lambda v: self._set("tts_auto_read", bool(v)),
        )
        self.read_aloud_check = auto_read_check
        lv.addWidget(auto_read_check)

        tts_check = self._make_checkbox(
            "Enable read-aloud / hotkey playback", c_left,
            bool(self.s.get("tts_enabled", True)),
            lambda v: self._set("tts_enabled", bool(v)),
        )
        lv.addWidget(tts_check)

        mic_check = self._make_checkbox(
            "Auto-read my microphone translations", c_left,
            bool(self.s.get("tts_mic_auto", True)),
            lambda v: self._set("tts_mic_auto", bool(v)),
        )
        lv.addWidget(mic_check)
        lv.addStretch(1)

        # Right card: Voice & Speed
        c_right, rv = self._card(tab)
        rv.addWidget(self._section("Voice & Speed", c_right))
        options = [("auto", "Auto (voice for target language)")] + [(n, n) for n, _lcid in voices]
        self.voice_combo = self._combo_row(
            rv, c_right, "Voice", options,
            self.s.get("tts_voice", "auto"),
            lambda v: self._set("tts_voice", v), min_width=195,
        )
        self._slider_row(
            rv, c_right, "Speed", -5, 5, int(self.s.get("tts_rate", 0)),
            lambda v: f"{v:+d}", lambda v: self._set("tts_rate", int(v)), slider_width=140,
        )
        hint = QLabel("Install more voices in Windows Settings › Time & language › Speech.", c_right)
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        rv.addWidget(hint)
        rv.addStretch(1)

        grid.addWidget(c_left, 0, 0)
        grid.addWidget(c_right, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(0, 1)
        return tab

    def _build_hotkeys_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        card, rv = self._card(tab)
        self._tab3_card = card
        rv.addWidget(self._section("Global Hotkeys", card))
        hk = self.s.get("hotkeys", {})
        self._hotkey_edits = {}
        for key, label in self.HOTKEYS:
            row = QHBoxLayout()
            row.addWidget(QLabel(label, card))
            row.addStretch(1)
            edit = HotkeyEdit(hk.get(key, ""), card)
            edit.changed.connect(lambda v, k=key: self._set_nested("hotkeys", k, v))
            self._hotkey_edits[key] = edit
            row.addWidget(edit)
            rv.addLayout(row)
        self.hotkey_status = QLabel("", card)
        self.hotkey_status.setObjectName("muted")
        self.hotkey_status.setWordWrap(True)
        rv.addWidget(self.hotkey_status)
        rv.addStretch(1)
        root.addWidget(card, 1)

        helper = QLabel(
            "Click a box and press keys to bind. Press Esc to cancel or Backspace to disable a shortcut.",
            tab,
        )
        helper.setObjectName("muted")
        helper.setWordWrap(True)
        root.addWidget(helper)
        return tab

    # -- row builders
    def _slider_row(self, parent_layout, host, label, lo, hi, value, fmt, on_change, slider_width=140):
        row = QHBoxLayout()
        row.addWidget(QLabel(label, host))
        row.addStretch(1)
        value_lbl = QLabel(fmt(value), host)
        value_lbl.setObjectName("muted")
        value_lbl.setFixedWidth(54)
        value_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        slider = _NoWheelSlider(Qt.Orientation.Horizontal, host)
        slider.setRange(lo, hi)
        slider.setValue(value)
        slider.setFixedWidth(slider_width)

        def handle(v):
            value_lbl.setText(fmt(v))
            on_change(v)

        slider.valueChanged.connect(handle)
        row.addWidget(slider)
        row.addWidget(value_lbl)
        parent_layout.addLayout(row)
        return slider

    def _combo_row(self, parent_layout, host, label, options, current, on_change, min_width=200, fixed_width=None):
        row = QHBoxLayout()
        row.addWidget(QLabel(label, host))
        row.addStretch(1)
        combo = _NoWheelComboBox(host)
        combo.setFixedWidth(fixed_width if fixed_width is not None else max(min_width, 215))
        for value, text in options:
            combo.addItem(text, value)
        idx = combo.findData(current)
        combo.setCurrentIndex(max(0, idx))
        combo.currentIndexChanged.connect(lambda _: on_change(combo.currentData()))
        row.addWidget(combo)
        parent_layout.addLayout(row)
        return combo

    def _line_row(self, parent_layout, host, label, value, on_change, on_finished=None, secret=False, min_width=200):
        row = QHBoxLayout()
        row.addWidget(QLabel(label, host))
        row.addStretch(1)
        edit = QLineEdit(value, host)
        edit.setMinimumWidth(min_width)
        edit.setMaximumWidth(240)
        if secret:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setPlaceholderText("paste key…")
        edit.textChanged.connect(on_change)
        if on_finished is not None:
            edit.editingFinished.connect(on_finished)
        row.addWidget(edit)
        parent_layout.addLayout(row)
        return edit

    # -- actions
    def _set(self, key, value):
        self.s[key] = value
        self.settingsChanged.emit({key: value})
        self._refresh_apply_state()

    def _set_nested(self, parent_key, key, value):
        self.s.setdefault(parent_key, {})[key] = value
        self.settingsChanged.emit({parent_key: dict(self.s[parent_key])})
        self._refresh_apply_state()

    def _pick_audio_mode(self, music_mode: bool):
        music = bool(music_mode)
        self.voice_mode_btn.setChecked(not music)
        self.music_mode_btn.setChecked(music)
        self._set("music_mode", music)

    def _stage(self, key, value):
        self.s[key] = value
        self._recompute_pending_restart()

    def _stage_nested(self, parent_key, key, value):
        self.s.setdefault(parent_key, {})[key] = value
        self._recompute_pending_restart()

    def _recompute_pending_restart(self):
        current = self._extract_restart_snapshot(self.s)
        pending = {k for k in self._restart_keys if current.get(k) != self._initial_restart_snapshot.get(k)}
        self._pending_restart_keys = pending
        self._refresh_apply_state()

    def _refresh_apply_state(self):
        pending = bool(self._pending_restart_keys)
        dirty = pending or self._has_any_changes()
        self.restart_notice.setText("App will restart to apply changes")
        self.restart_notice.setVisible(pending)
        self.apply_btn.setText("Apply && Restart" if pending else "Apply && Close")
        self.apply_btn.setVisible(dirty)
        self.apply_btn.setEnabled(dirty)

    def _on_apply_clicked(self):
        self._applied_on_accept = True
        payload = {}
        if self._pending_restart_keys:
            for k in list(self._pending_restart_keys):
                val = self.s.get(k)
                payload[k] = copy.deepcopy(val)
            self._initial_restart_snapshot = self._extract_restart_snapshot(self.s)
            self._initial_settings_snapshot = self._extract_full_snapshot(self.s)
            self._pending_restart_keys.clear()
            self._refresh_apply_state()
            self.applyRestartRequested.emit(payload)
        else:
            self._initial_settings_snapshot = self._extract_full_snapshot(self.s)
            self._refresh_apply_state()
        self.accept()

    def _commit_restart_changes(self):
        """Compatibility helper: saves any staged restart keys without force-restarting."""
        if not self._pending_restart_keys:
            return
        payload = {k: copy.deepcopy(self.s.get(k)) for k in list(self._pending_restart_keys)}
        self._initial_restart_snapshot = self._extract_restart_snapshot(self.s)
        self._initial_settings_snapshot = self._extract_full_snapshot(self.s)
        self._pending_restart_keys.clear()
        self._refresh_apply_state()
        self.applyRestartRequested.emit(payload)

    def _cancel_update_worker(self):
        if self._update_worker is not None:
            self._update_worker.cancel()
            self._update_worker = None

    def showEvent(self, event):
        super().showEvent(event)
        if not self._did_auto_guide and not self.s.get("has_seen_settings_tutorial", False):
            self._did_auto_guide = True
            QTimer.singleShot(250, self._launch_settings_tutorial)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._tutorial is not None and self._tutorial.isVisible():
            self._tutorial.reposition()

    def _on_cc_position_preset(self, value: str):
        self.s["cc_position"] = str(value)
        self.s["cc_custom_pos"] = False
        self.s["cc_x"] = None
        self.s["cc_y"] = None
        self.settingsChanged.emit({
            "cc_position": self.s["cc_position"],
            "cc_custom_pos": False,
            "cc_x": None,
            "cc_y": None,
        })
        self._refresh_apply_state()

    def _on_cc_move_toggled(self, checked: bool):
        on = bool(checked)
        self.cc_move_btn.setText("Lock CC Position" if on else "Move CC Box")
        if on and not self.s.get("cc_enabled", False):
            self.s["cc_enabled"] = True
            self.settingsChanged.emit({"cc_enabled": True})
            self._refresh_apply_state()
        self.ccDragModeChanged.emit(on)

    def _on_cc_reset_position(self):
        self.s["cc_custom_pos"] = False
        self.s["cc_x"] = None
        self.s["cc_y"] = None
        self.settingsChanged.emit({"cc_custom_pos": False, "cc_x": None, "cc_y": None})
        self.ccResetPositionRequested.emit()
        self._refresh_apply_state()

    def _relock_cc_drag(self):
        if hasattr(self, "cc_move_btn") and self.cc_move_btn.isChecked():
            self.cc_move_btn.blockSignals(True)
            self.cc_move_btn.setChecked(False)
            self.cc_move_btn.setText("Move CC Box")
            self.cc_move_btn.blockSignals(False)
        self.ccDragModeChanged.emit(False)

    def accept(self):
        self._relock_cc_drag()
        super().accept()

    def reject(self):
        self._relock_cc_drag()
        self._cancel_update_worker()
        super().reject()

    def closeEvent(self, event):
        # Closing via X/Esc without clicking Apply leaves staged restart edits uncommitted.
        self._relock_cc_drag()
        self._cancel_update_worker()
        super().closeEvent(event)

    def _set_update_status(self, full_text: str):
        self._update_status_full = str(full_text or "")
        fm = QFontMetrics(self.update_status_lbl.font())
        max_w = max(80, self.update_status_lbl.maximumWidth() - 4)
        elided = fm.elidedText(self._update_status_full, Qt.TextElideMode.ElideRight, max_w)
        self.update_status_lbl.setText(elided)
        self.update_status_lbl.setToolTip(self._update_status_full)

    def _on_check_updates(self):
        if self._update_worker is not None:
            return
        self.check_update_btn.setEnabled(False)
        self.download_update_btn.hide()
        self._set_update_status("Checking…")
        worker = UpdateCheckWorker(APP_VERSION, GITHUB_REPO, parent=self)
        worker.finished.connect(self._on_update_check_done)
        self._update_worker = worker
        worker.start()

    def _on_update_check_done(self, result: dict):
        self._update_worker = None
        if not self.isVisible():
            return
        self.check_update_btn.setEnabled(True)
        status = result.get("status", "error")
        msg = result.get("message", "Update check failed.")
        self._update_url = result.get("url") or RELEASES_URL
        self._set_update_status(msg)
        if status == "update_available":
            self.download_update_btn.show()
            self.download_update_btn.setToolTip(self._update_url)
        else:
            self.download_update_btn.hide()

    def _on_download_update(self):
        try:
            webbrowser.open(self._update_url or RELEASES_URL)
        except Exception:
            pass

    def _launch_settings_tutorial(self):
        if self._tutorial is not None and self._tutorial.isVisible():
            return
        orig_tab = self.tabs.currentIndex()

        def _tab(idx: int):
            def _fn():
                if self.tabs.currentIndex() != idx:
                    self.tabs.setCurrentIndex(idx)
            return _fn

        steps = [
            {
                "title": "Five Sections",
                "description": (
                    "Switch between Appearance, Translation, Voice, Hotkeys, and Advanced using these tabs."
                ),
                "target": lambda: self.tabs.tabBar(),
            },
            {
                "title": "Themes & Closed Captions",
                "description": (
                    "Pick a color theme and adjust the floating CC subtitle box size, text size, position, and original line."
                ),
                "target": lambda: self._tab0_left,
                "before_step": _tab(0),
            },
            {
                "title": "Display & UI Scale",
                "description": (
                    "Adjust whole-app UI Scale (75%–150%), main transcript font size, window opacity, and history limit."
                ),
                "target": lambda: self._tab0_right,
                "before_step": _tab(0),
            },
            {
                "title": "Translation Provider",
                "description": (
                    "Free Google Translate works right out of the box. Optional DeepL, DeepSeek, OpenAI, or Claude keys live here."
                ),
                "target": lambda: self._tab1_left,
                "before_step": _tab(1),
            },
            {
                "title": "Voice / Read Aloud",
                "description": (
                    "Choose offline Windows text-to-speech voices, toggle Read Aloud, and adjust speaking speed."
                ),
                "target": lambda: self.tabs.widget(2),
                "before_step": _tab(2),
            },
            {
                "title": "Global Hotkeys",
                "description": (
                    "Set optional keyboard shortcuts that work inside games and other apps — Esc cancels, Backspace clears."
                ),
                "target": lambda: self._tab3_card,
                "before_step": _tab(3),
            },
            {
                "title": "Advanced & Recognition Engine",
                "description": (
                    "Keep Whisper model on Auto unless you want custom tuning for Voice Chat vs Music mode, pause timing, or context."
                ),
                "target": lambda: self.tabs.widget(4),
                "before_step": _tab(4),
            },
            {
                "title": "Close & Apply",
                "description": (
                    "Only Close shows until you change a setting. Live edits reveal Apply & Close; "
                    "settings that need a reload switch it to Apply & Restart and relaunch Pravda automatically."
                ),
                "target": lambda: self.footer_bar,
            },
        ]

        overlay = TutorialOverlay(self, steps, done_label="Done")

        def _on_done(_completed: bool):
            self.s["has_seen_settings_tutorial"] = True
            self.settingsTutorialDone.emit()
            if 0 <= orig_tab < self.tabs.count():
                self.tabs.setCurrentIndex(orig_tab)
            self._tutorial = None
            overlay.deleteLater()

        overlay.finished.connect(_on_done)
        self._tutorial = overlay
        overlay.start()

    def _pick_theme(self, name: str):
        for n, chip in self._chips.items():
            chip.setChecked(n == name)
        apply_theme(self.s, name)
        self._apply_dialog_style()
        self.settingsChanged.emit({k: self.s[k] for k in THEMES[name]} | {"theme": name})
        self._refresh_apply_state()

    def show_hotkey_error(self, text: str):
        self.hotkey_status.setText(text)

    def _on_replay_tutorial(self):
        self.replayTutorialRequested.emit()
        self.close()


class TutorialOverlay(QWidget):
    """
    First-time interactive spotlight tour rendered as a child overlay on PravdaWindow.
    Dims the app with a rounded transparent cutout + #E5533D highlight ring and a clamped
    floating card with Skip / Back / Next (Get Started on final step).
    """

    finished = pyqtSignal(bool)  # True = completed, False = skipped

    def __init__(self, parent: QWidget, steps: list[dict], done_label: str = "Get Started"):
        super().__init__(parent)
        self._steps = list(steps)
        self._index = 0
        self._target_rect = QRectF()
        self._closed = False
        self._done_label = done_label

        self.setObjectName("tutorialOverlay")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        # Floating Pravda card
        self.card = QFrame(self)
        self.card.setObjectName("tutorialCard")
        self.card.setFixedWidth(340)
        self.card.setStyleSheet("""
            QFrame#tutorialCard {
                background: #1E1E1E;
                border: 1px solid #2E2E2E;
                border-top: 2px solid #E5533D;
                border-radius: 6px;
            }
            QLabel#tutStep {
                color: #9E9A92;
                font-family: 'Segoe UI';
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 1.8px;
                background: transparent;
            }
            QLabel#tutTitle {
                color: #F4F1EA;
                font-family: 'Segoe UI';
                font-size: 15px;
                font-weight: 700;
                background: transparent;
            }
            QLabel#tutDesc {
                color: #D8D4CC;
                font-family: 'Segoe UI';
                font-size: 12px;
                background: transparent;
            }
            QPushButton#tutPrimary {
                background: #E5533D;
                color: #F4F1EA;
                border: none;
                border-radius: 4px;
                padding: 6px 14px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#tutPrimary:hover { background: #C8402A; }
            QPushButton#tutGhost {
                background: transparent;
                color: #F4F1EA;
                border: 1px solid #2E2E2E;
                border-radius: 4px;
                padding: 6px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#tutGhost:hover { border-color: #E5533D; color: #E5533D; }
            QPushButton#tutGhost:disabled { color: #5E5A54; border-color: #262626; }
            QPushButton#tutSkip {
                background: transparent;
                color: #9E9A92;
                border: none;
                padding: 6px 4px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#tutSkip:hover { color: #F4F1EA; }
        """)

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)

        self.step_lbl = QLabel("", self.card)
        self.step_lbl.setObjectName("tutStep")
        lay.addWidget(self.step_lbl)

        self.title_lbl = QLabel("", self.card)
        self.title_lbl.setObjectName("tutTitle")
        self.title_lbl.setWordWrap(True)
        lay.addWidget(self.title_lbl)

        self.desc_lbl = QLabel("", self.card)
        self.desc_lbl.setObjectName("tutDesc")
        self.desc_lbl.setWordWrap(True)
        lay.addWidget(self.desc_lbl)

        lay.addSpacing(4)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.skip_btn = QPushButton("Skip", self.card)
        self.skip_btn.setObjectName("tutSkip")
        self.skip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_btn.clicked.connect(self.skip)
        btn_row.addWidget(self.skip_btn)
        btn_row.addStretch(1)
        self.back_btn = QPushButton("Back", self.card)
        self.back_btn.setObjectName("tutGhost")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.prev_step)
        btn_row.addWidget(self.back_btn)
        self.next_btn = QPushButton("Next", self.card)
        self.next_btn.setObjectName("tutPrimary")
        self.next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_btn.clicked.connect(self.next_step)
        btn_row.addWidget(self.next_btn)
        lay.addLayout(btn_row)

        self.hide()

    @property
    def current_step_index(self) -> int:
        return self._index

    def start(self):
        self._closed = False
        self._index = 0
        self.reposition()
        self._apply_step()
        self.show()
        self.raise_()
        self.setFocus()

    def _compute_target_rect(self, step: dict) -> QRectF:
        target = step.get("target")
        par = self.parentWidget()
        if target is None or par is None:
            return QRectF()
        widgets = target() if callable(target) else target
        if isinstance(widgets, QRect):
            return QRectF(widgets)
        if isinstance(widgets, QWidget):
            widgets = [widgets]
        if not isinstance(widgets, (list, tuple)):
            return QRectF()
        union = QRect()
        for w in widgets:
            if w is None or not w.isVisible():
                continue
            tl = w.mapTo(par, QPoint(0, 0))
            r = QRect(tl, w.size())
            union = r if union.isNull() else union.united(r)
        if union.isNull():
            return QRectF()
        pad = int(step.get("pad", 6))
        padded = QRectF(union).adjusted(-pad, -pad, pad, pad)
        bounds = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        return padded.intersected(bounds)

    def _apply_step(self):
        if not self._steps:
            self.finish()
            return
        step = self._steps[self._index]
        prep = step.get("before_step") or step.get("prepare")
        if callable(prep):
            prep()
            par = self.parentWidget()
            if par is not None:
                if par.layout() is not None:
                    par.layout().activate()
                for tw in par.findChildren(QTabWidget):
                    cur = tw.currentWidget()
                    if cur is not None and cur.layout() is not None:
                        cur.layout().activate()
        total = len(self._steps)
        self.step_lbl.setText(f"STEP {self._index + 1} OF {total}")
        self.title_lbl.setText(step.get("title", ""))
        self.desc_lbl.setText(step.get("description", ""))
        self.back_btn.setEnabled(self._index > 0)
        self.next_btn.setText(self._done_label if self._index == total - 1 else "Next")
        self.card.adjustSize()
        self.reposition()

    def reposition(self):
        par = self.parentWidget()
        if par is None:
            return
        self.setGeometry(0, 0, par.width(), par.height())
        if not self._steps or self._index >= len(self._steps):
            return
        self._target_rect = self._compute_target_rect(self._steps[self._index])
        self._place_card()
        self.update()

    def _place_card(self):
        margin = 14
        gap = 14
        max_w = max(240, min(340, self.width() - margin * 2))
        if self.card.width() != max_w:
            self.card.setFixedWidth(max_w)
        self.card.adjustSize()
        cw, ch = self.card.width(), self.card.height()
        tr = self._target_rect

        if tr.isEmpty():
            x = (self.width() - cw) / 2.0
            y = (self.height() - ch) / 2.0
        elif self.height() - tr.bottom() >= ch + gap + margin:
            # Below target
            x = tr.center().x() - cw / 2.0
            y = tr.bottom() + gap
        elif tr.top() >= ch + gap + margin:
            # Above target
            x = tr.center().x() - cw / 2.0
            y = tr.top() - ch - gap
        elif self.width() - tr.right() >= cw + gap + margin:
            # Right of target
            x = tr.right() + gap
            y = tr.center().y() - ch / 2.0
        elif tr.left() >= cw + gap + margin:
            # Left of target
            x = tr.left() - cw - gap
            y = tr.center().y() - ch / 2.0
        else:
            x = (self.width() - cw) / 2.0
            y = (self.height() - ch) / 2.0

        cx = int(max(margin, min(self.width() - cw - margin, x)))
        cy = int(max(margin, min(self.height() - ch - margin, y)))
        self.card.move(cx, cy)
        self.card.raise_()

    def next_step(self):
        if self._index < len(self._steps) - 1:
            self._index += 1
            self._apply_step()
        else:
            self.finish()

    def prev_step(self):
        if self._index > 0:
            self._index -= 1
            self._apply_step()

    def skip(self):
        self._close(completed=False)

    def finish(self):
        self._close(completed=True)

    def _close(self, completed: bool):
        if self._closed:
            return
        self._closed = True
        self.hide()
        self.finished.emit(completed)

    def mousePressEvent(self, event):
        # Swallow clicks on the dark veil so background buttons aren't triggered mid-tour.
        event.accept()

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.skip()
            event.accept()
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.next_step()
            event.accept()
        elif key == Qt.Key.Key_Left:
            self.prev_step()
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 14, 14)
        if not self._target_rect.isEmpty():
            path.addRoundedRect(self._target_rect, 8.0, 8.0)
        p.fillPath(path, QColor(0, 0, 0, 184))
        if not self._target_rect.isEmpty():
            p.setPen(QPen(QColor("#E5533D"), 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(self._target_rect, 8.0, 8.0)
        p.end()
