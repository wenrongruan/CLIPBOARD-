"""Live LAN controls. Never interpret a LAN-provided name as rich text."""
import sys

from PySide6.QtCore import Qt, QRect, Signal, QUrl, QTimer
from PySide6.QtGui import QPainter, QPalette, QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLabel, QMessageBox,
                               QPushButton, QScrollArea, QVBoxLayout, QWidget)

from config import settings
from i18n import t


def status_text(service):
    if service.active:
        return t("lan_controlling" if service.control.controller else "lan_controlled")
    if service.window_active:
        return t("lan_controlling" if service.control.controller else "lan_screen_controlling")
    if service.screen_streaming:
        return t("lan_screen_viewing")
    return t("lan_" + service.status)


class ScreenLayout(QWidget):
    selected = Signal(str)

    def __init__(self, edge):
        super().__init__()
        self.setFixedSize(255, 120)
        self.edge = edge
        self.dragging = False
        self.setCursor(Qt.OpenHandCursor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        x, y = {"top": (0, -40), "bottom": (0, 40),
                "left": (-84, 0), "right": (84, 0)}.get(self.edge, (84, 0))
        for dx, dy, label, fill, ink in [
            (0, 0, "local", QPalette.Midlight, QPalette.WindowText),
            (x, y, "remote", QPalette.Highlight, QPalette.HighlightedText),
        ]:
            rect = QRect(89 + dx, 43 + dy, 77, 34)
            painter.setPen(Qt.NoPen)
            painter.setBrush(self.palette().brush(fill))
            painter.drawRoundedRect(rect, 5, 5)
            painter.setPen(self.palette().color(ink))
            painter.drawText(rect, Qt.AlignCenter, t("lan_" + label))

    def mousePressEvent(self, event):
        self.dragging = event.button() == Qt.LeftButton

    def mouseMoveEvent(self, event):
        if self.dragging:
            delta = event.position() - self.rect().center()
            if abs(delta.x()) / 2 > abs(delta.y()):
                self.edge = "right" if delta.x() > 0 else "left"
            else:
                self.edge = "bottom" if delta.y() > 0 else "top"
            self.update()

    def mouseReleaseEvent(self, event):
        if self.dragging:
            self.dragging = False
            self.selected.emit(self.edge)


class LanTab(QScrollArea):
    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        self.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setSpacing(10)
        s = settings()

        def row(*elements):
            line = QHBoxLayout()
            for element in elements:
                line.addWidget(element)
            layout.addLayout(line)
            return line

        def label(text=""):
            widget = QLabel(text)
            widget.setTextFormat(Qt.PlainText)
            widget.setWordWrap(True)
            return widget

        self.enabled_box = QCheckBox(t("lan_enable"))
        self.enabled_box.setChecked(s.lan_enabled)
        self.state = label()
        self.pause = QPushButton()
        row(self.enabled_box, self.state, self.pause).setStretch(1, 1)
        layout.addWidget(label(t("lan_instant")))
        self.role = QComboBox()
        self.role.addItems([t("lan_controller"), t("lan_receiver")])
        self.role.setCurrentIndex(0 if s.lan_controller else 1)
        self.address = label()
        self.address.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row(label(t("lan_role")), self.role, self.address).setStretch(2, 1)
        self.help = label()
        layout.addWidget(self.help)
        self.peer = label()
        self.forget = QPushButton(t("lan_forget"))
        row(self.peer, self.forget).setStretch(0, 1)
        self.ip = QComboBox()
        self.ip.setEditable(True)
        self.ip.setInsertPolicy(QComboBox.NoInsert)
        self.ip.lineEdit().setPlaceholderText(t("lan_find"))
        self.ip.lineEdit().setMaxLength(100)
        self.ip.setEditText(s.lan_address)
        self.action = QPushButton()
        row(self.ip, self.action).setStretch(0, 1)
        self.feedback = label()
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.feedback_timer = QTimer(self, singleShot=True, interval=10000)
        self.feedback_timer.timeout.connect(self.feedback.hide)
        self.challenge = label(t("lan_code"))
        layout.addWidget(self.challenge)
        self.code = label()
        font = self.code.font()
        font.setPointSize(20)
        font.setBold(True)
        self.code.setFont(font)
        self.accept = QPushButton(t("lan_yes"))
        self.reject = QPushButton(t("lan_no"))
        row(self.code, self.accept, self.reject).setStretch(0, 1)
        self.checks = {}
        for key in ("mouse", "keyboard", "text", "images", "screen", "auto"):
            box = QCheckBox(t("lan_" + key))
            box.setChecked(getattr(s, "lan_" + key))
            if key == "screen":
                box.setToolTip(t("lan_screen_hint"))
            box.toggled.connect(lambda checked, k=key: service.configure(**{"lan_" + k: checked}))
            self.checks[key] = box
        row(*self.checks.values())
        self.screen_btn = QPushButton(t("lan_view_screen"))
        self.screen_btn.clicked.connect(self._screen_action)
        self.screen_hint = label()
        row(self.screen_btn, self.screen_hint).setStretch(1, 1)
        self.warning = label()
        layout.addWidget(self.warning)
        self.privacy_links = []
        if sys.platform == "darwin":
            for key, pane in (
                ("accessibility", "Accessibility"),
                ("listen", "ListenEvent"),
                ("screen_recording", "ScreenCapture"),
            ):
                button = QPushButton(t("lan_" + key))
                url = QUrl("x-apple.systempreferences:com.apple.preference.security?Privacy_" + pane)
                button.clicked.connect(lambda checked=False, link=url: QDesktopServices.openUrl(link))
                self.privacy_links.append((key, button))
            row(*(btn for _, btn in self.privacy_links))
        self.screens = ScreenLayout(s.lan_edge)
        self.edge = QComboBox()
        for side in ("right", "left", "top", "bottom"):
            self.edge.addItem(t("lan_" + side), side)
        self.edge.setCurrentIndex(max(0, self.edge.findData(s.lan_edge)))
        self.edge_title = label(t("lan_edge"))
        row(self.screens, self.edge_title, self.edge).setStretch(1, 1)
        layout.addWidget(label(t("lan_shortcuts")))
        layout.addWidget(label(t("lan_privacy")))
        layout.addStretch()
        self.enabled_box.clicked.connect(lambda on: service.configure(lan_enabled=on))
        self.role.activated.connect(lambda index: service.configure(lan_controller=index == 0))
        self.screens.selected.connect(lambda side: self.edge.setCurrentIndex(self.edge.findData(side)))
        self.edge.currentIndexChanged.connect(self._edge_changed)
        self.action.clicked.connect(self._action)
        self.pause.clicked.connect(service.pause)
        self.forget.clicked.connect(self._forget)
        self.accept.clicked.connect(lambda: service.confirm(True))
        self.reject.clicked.connect(lambda: service.confirm(False))
        service.changed.connect(self.refresh)
        service.screen_state_changed.connect(self.refresh)
        service.notice.connect(self._show_notice, Qt.QueuedConnection)
        self.refresh()

    def _screen_action(self):
        if settings().lan_controller:
            self.service.open_screen_viewer()
        else:
            self.service.stop_screen_sharing()

    def _show_notice(self, key):
        self.feedback.setText(t("lan_" + key))
        self.feedback.show()
        self.feedback_timer.start()

    def _edge_changed(self):
        self.screens.edge = self.edge.currentData()
        self.screens.update()
        self.service.configure(lan_edge=self.screens.edge)

    def _forget(self):
        if QMessageBox.question(self, t("lan_title"), t("lan_confirm_forget"),
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.ip.clearEditText()
            self.service.forget()

    def _action(self):
        self.feedback.hide()
        if self.service.status == "save_error":
            self.service.start()
            return
        if settings().lan_controller and (settings().lan_peer_cert or self.service.status in ("ready", "retry")):
            text = self.ip.currentText()
            selected = self.ip.currentIndex() >= 0 and self.ip.itemText(self.ip.currentIndex()) == text
            address = self.ip.currentData() if selected else text.strip()
            self.service.connect_to(address or settings().lan_address)
        else:
            self.service.start(manual=True)

    def refresh(self):
        service, s = self.service, settings()
        paired = bool(s.lan_peer_cert)
        self.enabled_box.setChecked(s.lan_enabled)
        self.state.setText(status_text(service))
        self.pause.setText(t("lan_resume" if service.paused else "lan_pause"))
        self.pause.setEnabled(s.lan_enabled)
        self.address.setText("   " + t("lan_address") + "  " + (", ".join(service.ips) or "—"))
        self.help.setVisible(not paired)
        self.help.setText(t("lan_help" if s.lan_controller else "lan_receive_help"))
        self.peer.setVisible(paired)
        self.peer.setText(t("lan_peer") + "   " + (s.lan_peer_name or s.lan_address))
        self.forget.setVisible(paired)
        self.ip.setVisible(s.lan_controller and not service.online)
        self._refresh_devices()
        if service.online:
            self.ip.setEditText(s.lan_address)
        self.action.setText(t("lan_connect" if paired else "lan_pair" if s.lan_controller else "lan_allow"))
        self.action.setEnabled(s.lan_enabled and not service.paused and service.status not in
                               ("starting", "connecting", "confirm", "confirming", "listening"))
        if service.status == "save_error":
            self.action.setText(t("lan_retry_save"))
            self.action.setEnabled(True)
        for widget in (self.accept, self.reject, self.challenge, self.code):
            widget.setVisible(bool(service.code))
        self.code.setText(service.code)
        self._refresh_screen_controls(s)
        for widget in (self.edge, self.edge_title, self.screens):
            widget.setVisible(s.lan_controller)
        self._refresh_warning(s)

    def _refresh_devices(self):
        devices = list(self.service.devices.items())
        if devices != getattr(self, "_devices", []):
            self._devices = devices
            current = self.ip.currentText()
            # Preserve the instance (even across address changes) or a manual edit.
            selected = None
            if self.ip.currentIndex() >= 0 and self.ip.itemText(self.ip.currentIndex()) == current:
                selected = self.ip.currentData(Qt.UserRole + 1)
            self.ip.clear()
            for index, (instance, (name, ip)) in enumerate(devices):
                self.ip.addItem(f"{name}   {ip}", ip)
                self.ip.setItemData(index, instance, Qt.UserRole + 1)
            self.ip.setCurrentIndex(self.ip.findData(selected, Qt.UserRole + 1) if selected else -1)
            if not selected:
                self.ip.setEditText(current)

    def _refresh_screen_controls(self, s):
        service = self.service
        screen_box = self.checks["screen"]
        screen_box.setVisible(not s.lan_controller)
        if screen_box.isChecked() != s.lan_screen:
            screen_box.blockSignals(True)
            screen_box.setChecked(s.lan_screen)
            screen_box.blockSignals(False)
        if s.lan_controller:
            self.screen_btn.setVisible(service.online)
            self.screen_btn.setText(t("lan_view_screen"))
            self.screen_btn.setEnabled(service.can_view_screen)
            if not service.online:
                hint = ""
            elif not service._codec_available():
                hint = t("lan_screen_dependency")
            elif not service.peer_screen_supported:
                hint = t("lan_screen_unsupported")
            elif not service.peer_screen_enabled:
                hint = t("lan_screen_disabled")
            else:
                hint = ""
            self.screen_hint.setText(hint)
            self.screen_hint.setVisible(bool(hint))
        else:
            self.screen_btn.setVisible(service.screen_streaming)
            self.screen_btn.setText(t("lan_stop_screen"))
            self.screen_btn.setEnabled(service.screen_streaming)
            self.screen_hint.setText(t("lan_screen_hint") if not service.screen_streaming else "")
            self.screen_hint.setVisible(not service.screen_streaming)

    def _refresh_warning(self, s):
        service = self.service
        input_warn = (s.lan_mouse or s.lan_keyboard) and service.online and not (
            service.control and (service.control.keyboard or service.control.mouse))
        screen_warn = (not s.lan_controller) and s.lan_screen and service.screen_permission_error
        self.warning.setVisible(input_warn or screen_warn)
        for key, button in self.privacy_links:
            if key == "screen_recording":
                button.setVisible(screen_warn)
            else:
                button.setVisible(input_warn and service.permission_error)
        if screen_warn and input_warn:
            input_msg = t("lan_permissions" if service.permission_error else "lan_no_input")
            self.warning.setText(f"{input_msg}\n{t('lan_screen_permissions')}")
        elif screen_warn:
            self.warning.setText(t("lan_screen_permissions"))
        else:
            self.warning.setText(t("lan_permissions" if service.permission_error else "lan_no_input"))

    def hideEvent(self, event):
        if self.service.code:
            self.service.confirm(False)
        super().hideEvent(event)
