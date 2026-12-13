"""Controller-side Remote Desktop viewer window with direct mouse/keyboard control."""
from __future__ import annotations

import sys
import time
from typing import Optional

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QSize, QTimer
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from config import settings
from i18n import t


_IS_MAC = sys.platform == "darwin"
_IS_WIN = sys.platform == "win32"

_MAC_VK_MAP: Optional[dict[int, int]] = None


def _mac_vk_map() -> dict[int, int]:
    global _MAC_VK_MAP
    if _MAC_VK_MAP is None:
        try:
            from core.lan.mac import VK
            _MAC_VK_MAP = dict(VK)
        except Exception:
            _MAC_VK_MAP = {}
    return _MAC_VK_MAP


# Platform-neutral Qt.Key -> Windows Virtual Key (VK) fallback mapping.
_QT_KEY_TO_VK: dict[int, int] = {
    Qt.Key_Backspace: 8,
    Qt.Key_Tab: 9,
    Qt.Key_Backtab: 9,
    Qt.Key_Return: 13,
    Qt.Key_Enter: 13,
    Qt.Key_Pause: 19,
    Qt.Key_CapsLock: 20,
    Qt.Key_Escape: 27,
    Qt.Key_Space: 32,
    Qt.Key_PageUp: 33,
    Qt.Key_PageDown: 34,
    Qt.Key_End: 35,
    Qt.Key_Home: 36,
    Qt.Key_Left: 37,
    Qt.Key_Up: 38,
    Qt.Key_Right: 39,
    Qt.Key_Down: 40,
    Qt.Key_Insert: 45,
    Qt.Key_Delete: 46,
    Qt.Key_Shift: 160,
    Qt.Key_Alt: 164,
    Qt.Key_Control: 91 if _IS_MAC else 162,
    Qt.Key_Meta: 162 if _IS_MAC else 91,
    Qt.Key_Semicolon: 186,
    Qt.Key_Colon: 186,
    Qt.Key_Equal: 187,
    Qt.Key_Plus: 187,
    Qt.Key_Comma: 188,
    Qt.Key_Less: 188,
    Qt.Key_Minus: 189,
    Qt.Key_Underscore: 189,
    Qt.Key_Period: 190,
    Qt.Key_Greater: 190,
    Qt.Key_Slash: 191,
    Qt.Key_Question: 191,
    Qt.Key_QuoteLeft: 192,
    Qt.Key_AsciiTilde: 192,
    Qt.Key_BracketLeft: 219,
    Qt.Key_BraceLeft: 219,
    Qt.Key_Backslash: 220,
    Qt.Key_Bar: 220,
    Qt.Key_BracketRight: 221,
    Qt.Key_BraceRight: 221,
    Qt.Key_Apostrophe: 222,
    Qt.Key_QuoteDbl: 222,
}
for _i in range(26):
    _QT_KEY_TO_VK[Qt.Key_A + _i] = 65 + _i
for _i in range(10):
    _QT_KEY_TO_VK[Qt.Key_0 + _i] = 48 + _i
for _i in range(12):
    _QT_KEY_TO_VK[Qt.Key_F1 + _i] = 112 + _i
for _k, _v in (
    (Qt.Key_Exclam, 49),
    (Qt.Key_At, 50),
    (Qt.Key_NumberSign, 51),
    (Qt.Key_Dollar, 52),
    (Qt.Key_Percent, 53),
    (Qt.Key_AsciiCircum, 54),
    (Qt.Key_Ampersand, 55),
    (Qt.Key_Asterisk, 56),
    (Qt.Key_ParenLeft, 57),
    (Qt.Key_ParenRight, 48),
):
    _QT_KEY_TO_VK[_k] = _v

_WIN_GENERIC_MOD_VK = {16: 160, 17: 162, 18: 164}

_QT_MOUSE_BUTTON = {
    Qt.LeftButton: 0,
    Qt.RightButton: 1,
    Qt.MiddleButton: 2,
}


def qt_key_to_vk(event: QKeyEvent) -> int:
    """Convert a Qt QKeyEvent into the LAN wire protocol's Windows VK code (8..254)."""
    native = int(event.nativeVirtualKey() or 0)
    qt_key = int(event.key())
    if _IS_WIN and 8 <= native <= 254:
        return _WIN_GENERIC_MOD_VK.get(native, native)
    if _IS_MAC:
        # On macOS kVK_ANSI_A is 0, which collides with synthetic events where native == 0.
        if native > 0:
            mapped = _mac_vk_map().get(native, 0)
            if 8 <= mapped <= 254:
                return mapped
        else:
            if qt_key == Qt.Key_A:
                return 65
            fallback = _QT_KEY_TO_VK.get(qt_key, 0)
            if fallback:
                return fallback
            # 仅当事件文本明确对应 A/a 键时才映射为 kVK_ANSI_A(65)，
            # 避免将未知功能键/多媒体键误发送为字母 A。
            if event.spontaneous() and (event.text() or "").lower() == "a":
                return 65
    return _QT_KEY_TO_VK.get(qt_key, 0)


def compute_image_rect(widget_w: int, widget_h: int, img_w: int, img_h: int, scale_mode: str) -> QRectF:
    """Return the rendered image rectangle inside the canvas widget."""
    if widget_w <= 0 or widget_h <= 0 or img_w <= 0 or img_h <= 0:
        return QRectF()
    if scale_mode == "actual":
        x = max(0.0, (widget_w - img_w) / 2.0)
        y = max(0.0, (widget_h - img_h) / 2.0)
        return QRectF(x, y, float(img_w), float(img_h))
    scale = min(widget_w / img_w, widget_h / img_h)
    draw_w = img_w * scale
    draw_h = img_h * scale
    return QRectF((widget_w - draw_w) / 2.0, (widget_h - draw_h) / 2.0, draw_w, draw_h)


def map_point_to_normalized(
    pos: QPointF, rect: QRectF, *, clamp: bool = False
) -> Optional[tuple[float, float]]:
    """Map a widget coordinate to normalized [0.0, 1.0] coordinates inside rect."""
    if rect.isEmpty() or rect.width() <= 0 or rect.height() <= 0:
        return None
    if not clamp and not rect.contains(pos):
        return None
    nx = (pos.x() - rect.left()) / rect.width()
    ny = (pos.y() - rect.top()) / rect.height()
    return (min(1.0, max(0.0, nx)), min(1.0, max(0.0, ny)))


class ScreenCanvas(QWidget):
    """Interactive video surface for remote desktop viewing & input forwarding."""

    _MOVE_INTERVAL_S = 1.0 / 60.0

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self._image: Optional[QImage] = None
        self._scale_mode = "fit"
        self._interactive = True
        self._overlay_text = ""
        self._pressed_buttons: set[int] = set()
        self._last_move_sent = 0.0
        self._pending_norm: Optional[tuple[float, float]] = None
        self._move_timer = QTimer(self)
        self._move_timer.setSingleShot(True)
        self._move_timer.timeout.connect(self._flush_move)

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # Forward physical keystrokes directly to the remote OS's own IME.
        self.setAttribute(Qt.WA_InputMethodEnabled, False)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

    @property
    def interactive(self) -> bool:
        return self._interactive

    def set_interactive(self, enabled: bool) -> None:
        self._interactive = bool(enabled)
        if not self._interactive:
            self._move_timer.stop()
            self._pending_norm = None
            self._pressed_buttons.clear()
            self.service.window_leave()
        self.update()

    @property
    def scale_mode(self) -> str:
        return self._scale_mode

    def set_scale_mode(self, mode: str) -> None:
        self._scale_mode = "actual" if mode == "actual" else "fit"
        self._sync_fixed_size()
        self.update()

    def set_overlay_text(self, text: str) -> None:
        if self._overlay_text != text:
            self._overlay_text = text
            self.update()

    def set_frame(self, image: Optional[QImage]) -> None:
        old_size = self._image.size() if self._image is not None else QSize()
        self._image = image
        if image is not None and image.size() != old_size and self._scale_mode == "actual":
            self._sync_fixed_size()
        self.update()

    def _sync_fixed_size(self) -> None:
        if self._scale_mode == "actual" and self._image is not None and not self._image.isNull():
            self.setMinimumSize(self._image.size())
            self.resize(self._image.size())
        else:
            self.setMinimumSize(320, 200)

    def _can_control(self) -> bool:
        ctrl = self.service.control
        return bool(
            self._interactive
            and self.service.online
            and ctrl is not None
            and ctrl.controller
            and not ctrl.active
            and (ctrl.mouse or ctrl.keyboard)
            and self.service.screen_stream_state == "streaming"
        )

    def image_rect(self) -> QRectF:
        if self._image is None or self._image.isNull():
            return QRectF()
        return compute_image_rect(
            self.width(), self.height(),
            self._image.width(), self._image.height(),
            self._scale_mode,
        )

    def _flush_move(self) -> None:
        self._move_timer.stop()
        if self._pending_norm is not None:
            nx, ny = self._pending_norm
            self._pending_norm = None
            self._last_move_sent = time.monotonic()
            self.service.send_window_move(nx, ny)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#121212"))
        rect = self.image_rect()
        if self._image is not None and not self._image.isNull() and not rect.isEmpty():
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(rect, self._image)
            if self.service.window_active and self.hasFocus():
                pen = QPen(QColor("#3b82f6"), 2)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(rect.adjusted(1, 1, -1, -1))
        if self._overlay_text:
            painter.fillRect(self.rect(), QColor(18, 18, 18, 175))
            painter.setPen(QColor("#f3f4f6"))
            painter.drawText(
                self.rect().adjusted(32, 32, -32, -32),
                Qt.AlignCenter | Qt.TextWordWrap,
                self._overlay_text,
            )

    def event(self, ev):
        if ev.type() in (QEvent.KeyPress, QEvent.KeyRelease):
            if ev.key() in (Qt.Key_Tab, Qt.Key_Backtab) and self._can_control():
                if ev.type() == QEvent.KeyPress:
                    self.keyPressEvent(ev)
                else:
                    self.keyReleaseEvent(ev)
                return True
        return super().event(ev)

    def mouseMoveEvent(self, ev) -> None:
        if not self._can_control():
            return
        # 可见窗口未激活时禁止悬停劫持远端光标；同时尊重接收端刚夺权后的短暂冷却
        win = self.window()
        if win is not None and win.isVisible() and not win.isActiveWindow():
            return
        until = getattr(self.service, "_remote_leave_until", 0.0)
        if isinstance(until, (int, float)) and time.monotonic() < until:
            return
        norm = map_point_to_normalized(
            ev.position(), self.image_rect(), clamp=bool(self._pressed_buttons)
        )
        if norm is None:
            return
        if not self.service.window_enter():
            return
        now = time.monotonic()
        elapsed = now - self._last_move_sent
        if elapsed >= self._MOVE_INTERVAL_S:
            self._move_timer.stop()
            self._pending_norm = None
            self._last_move_sent = now
            self.service.send_window_move(norm[0], norm[1])
        else:
            self._pending_norm = norm
            if not self._move_timer.isActive():
                delay_ms = max(1, int((self._MOVE_INTERVAL_S - elapsed) * 1000))
                self._move_timer.start(delay_ms)

    def _handle_mouse_press(self, ev) -> None:
        if not self._can_control():
            return
        # 显式点击画面表示用户主动接管，清除接收端夺权冷却
        if hasattr(self.service, "_remote_leave_until"):
            self.service._remote_leave_until = 0.0
        btn = _QT_MOUSE_BUTTON.get(ev.button())
        if btn is None:
            return
        norm = map_point_to_normalized(ev.position(), self.image_rect(), clamp=False)
        if norm is None:
            return
        self.setFocus(Qt.MouseFocusReason)
        if not self.service.window_enter():
            return
        self._pending_norm = norm
        self._flush_move()
        self._pressed_buttons.add(btn)
        self.service.send_window_button(btn, True)

    def mousePressEvent(self, ev) -> None:
        self._handle_mouse_press(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        self._handle_mouse_press(ev)

    def mouseReleaseEvent(self, ev) -> None:
        btn = _QT_MOUSE_BUTTON.get(ev.button())
        if btn is None:
            return
        if btn not in self._pressed_buttons and not self._can_control():
            return
        self._pressed_buttons.discard(btn)
        norm = map_point_to_normalized(ev.position(), self.image_rect(), clamp=True)
        if norm is not None and self.service.window_active:
            self._pending_norm = norm
            self._flush_move()
        self.service.send_window_button(btn, False)

    def wheelEvent(self, ev) -> None:
        if not self._can_control():
            return
        norm = map_point_to_normalized(ev.position(), self.image_rect(), clamp=False)
        if norm is None:
            return
        if not self.service.window_enter():
            return
        self._pending_norm = norm
        self._flush_move()
        pixel = ev.pixelDelta()
        if not pixel.isNull():
            dx, dy = int(pixel.x()), int(pixel.y())
        else:
            angle = ev.angleDelta()
            dx, dy = round(angle.x() / 3), round(angle.y() / 3)
        if dx or dy:
            self.service.send_window_scroll(dx, dy)
            ev.accept()

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        if not self._can_control():
            super().keyPressEvent(ev)
            return
        vk = qt_key_to_vk(ev)
        if not vk:
            return
        if not self.service.window_enter():
            return
        self.service.send_window_key(vk, True)
        ev.accept()

    def keyReleaseEvent(self, ev: QKeyEvent) -> None:
        if not self.service.window_active:
            super().keyReleaseEvent(ev)
            return
        vk = qt_key_to_vk(ev)
        if not vk:
            return
        self.service.send_window_key(vk, False)
        ev.accept()

    def leaveEvent(self, ev) -> None:
        if not self._pressed_buttons:
            self._move_timer.stop()
            self._pending_norm = None
            # 若画布仍保有键盘焦点（例如鼠标移到工具栏但正在打字），延后至 focusOutEvent 才释放会话
            if not self.hasFocus():
                self.service.window_leave()
        super().leaveEvent(ev)

    def focusOutEvent(self, ev) -> None:
        self._move_timer.stop()
        self._pressed_buttons.clear()
        self._pending_norm = None
        self.service.window_leave()
        super().focusOutEvent(ev)


class LanScreenWindow(QMainWindow):
    """Top-level Remote Desktop window with toolbar and interactive canvas."""

    def __init__(self, service, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self._displays_sig: list[tuple] = []
        self._stats: dict = {}

        self.setWindowTitle(t("lan_screen_window_title"))
        self.resize(1120, 700)

        root = QWidget(self)
        self.setCentralWidget(root)
        vbox = QVBoxLayout(root)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        # Compact dark toolbar
        toolbar = QWidget(root)
        toolbar.setObjectName("lanScreenToolbar")
        toolbar.setStyleSheet(
            "#lanScreenToolbar { background: #1e1e22; border-bottom: 1px solid #2e2e34; }"
            "#lanScreenToolbar QLabel { color: #e5e7eb; font-size: 12px; }"
            "#lanScreenToolbar QPushButton, #lanScreenToolbar QComboBox {"
            "  background: #2b2b31; color: #f3f4f6; border: 1px solid #3f3f46;"
            "  border-radius: 4px; padding: 3px 8px; font-size: 12px;"
            "}"
            "#lanScreenToolbar QPushButton:hover { background: #36363e; }"
            "#lanScreenToolbar QPushButton:checked { background: #2563eb; border-color: #3b82f6; }"
        )
        tbar = QHBoxLayout(toolbar)
        tbar.setContentsMargins(10, 6, 10, 6)
        tbar.setSpacing(8)

        self.peer_label = QLabel()
        self.peer_label.setTextFormat(Qt.PlainText)
        self.stats_label = QLabel()
        self.stats_label.setTextFormat(Qt.PlainText)
        self.stats_label.setStyleSheet("color: #9ca3af; font-size: 11px;")

        self.display_combo = QComboBox()
        self.display_combo.setFocusPolicy(Qt.NoFocus)
        self.display_combo.activated.connect(self._on_display_selected)

        self.quality_combo = QComboBox()
        self.quality_combo.setFocusPolicy(Qt.NoFocus)
        for qkey in ("smooth", "balanced", "hd"):
            self.quality_combo.addItem(t("lan_quality_" + qkey), qkey)
        self.quality_combo.activated.connect(self._on_quality_selected)

        self.control_btn = QPushButton()
        self.control_btn.setCheckable(True)
        self.control_btn.setChecked(True)
        self.control_btn.setFocusPolicy(Qt.NoFocus)
        self.control_btn.toggled.connect(self._on_control_toggled)

        self.scale_btn = QPushButton()
        self.scale_btn.setFocusPolicy(Qt.NoFocus)
        self.scale_btn.clicked.connect(self._toggle_scale)

        self.fullscreen_btn = QPushButton()
        self.fullscreen_btn.setFocusPolicy(Qt.NoFocus)
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)

        tbar.addWidget(self.peer_label)
        tbar.addWidget(self.stats_label)
        tbar.addStretch(1)
        tbar.addWidget(self.display_combo)
        tbar.addWidget(self.quality_combo)
        tbar.addWidget(self.control_btn)
        tbar.addWidget(self.scale_btn)
        tbar.addWidget(self.fullscreen_btn)
        vbox.addWidget(toolbar)

        self.scroll = QScrollArea(root)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(Qt.AlignCenter)
        self.scroll.setStyleSheet("background: #121212;")
        self.canvas = ScreenCanvas(service, self.scroll)
        self.scroll.setWidget(self.canvas)
        vbox.addWidget(self.scroll, 1)

        service.screen_frame_ready.connect(self._on_frame_ready, Qt.QueuedConnection)
        service.screen_state_changed.connect(self.refresh_state, Qt.QueuedConnection)
        service.changed.connect(self.refresh_state, Qt.QueuedConnection)

        self._center_on_screen()
        self.refresh_state()

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        w = min(self.width(), max(640, avail.width() - 80))
        h = min(self.height(), max(420, avail.height() - 80))
        self.resize(w, h)
        self.move(avail.x() + (avail.width() - w) // 2, avail.y() + (avail.height() - h) // 2)

    def clear_frame(self) -> None:
        self._stats = {}
        self.canvas.set_frame(None)
        self._refresh_stats()

    def _on_frame_ready(self) -> None:
        img, stats = self.service.take_latest_screen_frame()
        if img is not None:
            self.canvas.set_frame(img)
        if stats:
            self._stats = stats
            self._refresh_stats()

    def _refresh_stats(self) -> None:
        meta = self.service.screen_meta or {}
        fps = self._stats.get("fps") or 0.0
        w = self._stats.get("width") or meta.get("enc_w") or 0
        h = self._stats.get("height") or meta.get("enc_h") or 0
        if w and h:
            fps_txt = f"{fps:.0f} fps · " if fps else ""
            self.stats_label.setText(f"{fps_txt}{w}×{h} · H.264")
        else:
            self.stats_label.setText("")

    def _on_display_selected(self, index: int) -> None:
        did = self.display_combo.itemData(index)
        if isinstance(did, str):
            self.service.set_screen_display(did)
        self.canvas.setFocus()

    def _on_quality_selected(self, index: int) -> None:
        qkey = self.quality_combo.itemData(index)
        if isinstance(qkey, str):
            self.service.set_screen_quality(qkey)
        self.canvas.setFocus()

    def _on_control_toggled(self, checked: bool) -> None:
        self.canvas.set_interactive(checked)
        self.refresh_state()
        if checked:
            self.canvas.setFocus()

    def _toggle_scale(self) -> None:
        actual = self.canvas.scale_mode != "actual"
        if actual:
            self.scroll.setWidgetResizable(False)
            self.canvas.set_scale_mode("actual")
        else:
            self.canvas.set_scale_mode("fit")
            self.scroll.setWidgetResizable(True)
        self.refresh_state()
        self.canvas.setFocus()

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
        self.refresh_state()
        self.canvas.setFocus()

    def refresh_state(self) -> None:
        s = settings()
        peer = s.lan_peer_name or s.lan_address or "Peer"
        self.setWindowTitle(f"{t('lan_screen_window_title')} — {peer}")
        dot = "●" if self.service.online else "○"
        self.peer_label.setText(f"{dot}  {peer}")

        # Sync quality combo without re-emitting user selection
        qidx = self.quality_combo.findData(self.service.screen_quality)
        if qidx >= 0 and self.quality_combo.currentIndex() != qidx:
            self.quality_combo.setCurrentIndex(qidx)

        # Sync displays combo
        displays = list(self.service.peer_displays)
        sig = [(d.id, d.width, d.height, d.primary) for d in displays]
        if sig != self._displays_sig:
            self._displays_sig = sig
            self.display_combo.clear()
            for i, d in enumerate(displays):
                suffix = f" ({t('lan_monitor_primary')})" if d.primary else ""
                label = f"{t('lan_monitor_label')} {i + 1}{suffix} · {d.width}×{d.height}"
                self.display_combo.addItem(label, d.id)
        self.display_combo.setVisible(len(displays) > 1)
        cur_did = self.service.screen_display_id
        if cur_did:
            didx = self.display_combo.findData(cur_did)
            if didx >= 0 and self.display_combo.currentIndex() != didx:
                self.display_combo.setCurrentIndex(didx)

        # Control button state
        ctrl = self.service.control
        has_input = bool(ctrl and ctrl.controller and (ctrl.mouse or ctrl.keyboard))
        edge_active = bool(ctrl and ctrl.active)
        can_toggle = self.service.online and has_input and not edge_active
        self.control_btn.setEnabled(can_toggle)
        self.control_btn.blockSignals(True)
        self.control_btn.setChecked(bool(can_toggle and self.canvas.interactive))
        self.control_btn.blockSignals(False)
        if edge_active:
            self.control_btn.setText(t("lan_view_only_edge"))
        elif has_input and self.canvas.interactive:
            self.control_btn.setText(t("lan_control_on"))
        else:
            self.control_btn.setText(t("lan_view_only"))

        self.scale_btn.setText(
            t("lan_scale_actual" if self.canvas.scale_mode == "actual" else "lan_scale_fit")
        )
        self.fullscreen_btn.setText(
            t("lan_exit_fullscreen" if self.isFullScreen() else "lan_fullscreen")
        )

        # Overlay message
        state = self.service.screen_stream_state
        reason = self.service.screen_stream_reason
        if not self.service.online:
            overlay = t("lan_screen_offline")
        elif state == "starting":
            overlay = t("lan_screen_waiting")
        elif state == "idle" and self.service.video_decoder is None:
            overlay = t(
                "lan_screen_waiting" if self.service.peer_screen_enabled else "lan_screen_disabled"
            )
        elif state == "paused" and reason == "locked":
            overlay = t("lan_screen_locked")
        elif state == "error":
            overlay = t({
                "permission": "lan_screen_permissions",
                "codec": "lan_screen_dependency",
                "disabled": "lan_screen_disabled",
            }.get(reason, "lan_failed"))
        elif state == "stopped":
            overlay = t(
                "lan_screen_stopped_by_peer" if reason == "receiver_stopped" else "lan_screen_disabled"
            )
        else:
            overlay = ""
        self.canvas.set_overlay_text(overlay)
        self._refresh_stats()

    def changeEvent(self, ev) -> None:
        if ev.type() == QEvent.ActivationChange and not self.isActiveWindow():
            self.service.window_leave()
        elif ev.type() == QEvent.WindowStateChange:
            self.refresh_state()
        super().changeEvent(ev)

    def closeEvent(self, ev) -> None:
        if self.isFullScreen():
            self.showNormal()
        if not self.service.stopping:
            self.service.close_screen_viewer(notify_peer=True)
        ev.accept()
