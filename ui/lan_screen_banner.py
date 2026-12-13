"""Receiver-side non-intrusive floating banner shown while the peer views this screen."""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QWidget

from config import settings
from i18n import t


class LanScreenBanner(QWidget):
    """Top-center translucent privacy indicator with a one-click Stop button."""

    def __init__(self, service, parent=None) -> None:
        super().__init__(
            parent,
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.service = service
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        if sys.platform == "darwin":
            # macOS NSPanel 默认 hidesOnDeactivate=YES，切到其他应用后隐私红条会立即消失
            self.setAttribute(Qt.WA_MacAlwaysShowToolWindow, True)

        container = QWidget(self)
        container.setObjectName("lanScreenBannerBox")
        container.setStyleSheet(
            "#lanScreenBannerBox {"
            "  background: rgba(24, 24, 28, 225);"
            "  border: 1px solid rgba(239, 68, 68, 190);"
            "  border-radius: 16px;"
            "}"
            "#lanScreenBannerBox QLabel { color: #f9fafb; font-size: 12px; }"
            "#lanScreenBannerBox QPushButton {"
            "  background: #dc2626; color: #ffffff; border: none;"
            "  border-radius: 10px; padding: 3px 10px; font-size: 12px; font-weight: bold;"
            "}"
            "#lanScreenBannerBox QPushButton:hover { background: #b91c1c; }"
        )

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)

        layout = QHBoxLayout(container)
        layout.setContentsMargins(14, 6, 10, 6)
        layout.setSpacing(10)

        self.dot = QLabel("●")
        self.dot.setStyleSheet("color: #ef4444; font-size: 12px;")
        self.label = QLabel()
        self.label.setTextFormat(Qt.PlainText)
        self.stop_btn = QPushButton(t("lan_stop_screen"))
        self.stop_btn.setFocusPolicy(Qt.NoFocus)
        self.stop_btn.clicked.connect(service.stop_screen_sharing)

        layout.addWidget(self.dot)
        layout.addWidget(self.label)
        layout.addWidget(self.stop_btn)
        self.refresh()

    def _reposition_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = avail.x() + (avail.width() - self.width()) // 2
            y = avail.y() + 10
            self.move(x, y)

    def refresh(self) -> None:
        s = settings()
        peer = s.lan_peer_name or s.lan_address or t("lan_remote")
        key = "lan_screen_banner_control" if self.service.window_active else "lan_screen_banner"
        self.label.setText(f"{peer} {t(key)}")
        self.stop_btn.setText(t("lan_stop_screen"))
        self.adjustSize()
        if self.isVisible():
            self._reposition_top_center()

    def show_top_center(self) -> None:
        self.refresh()
        self._reposition_top_center()
        self.show()
        self.raise_()
