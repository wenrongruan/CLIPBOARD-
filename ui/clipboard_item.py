from datetime import datetime

from PySide6.QtCore import QSize, Qt, Signal, QTimer
from PySide6.QtGui import QPixmap, QImage, QPixmapCache
import shiboken6
from PySide6.QtWidgets import (
    QWidget,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
)

from core.models import ClipboardItem, TextClipboardItem, ImageClipboardItem
from .icons import icon


class ClipboardItemWidget(QWidget):
    clicked = Signal(ClipboardItem)
    delete_clicked = Signal(ClipboardItem)
    star_clicked = Signal(ClipboardItem)
    save_clicked = Signal(ClipboardItem)
    cloud_delete_clicked = Signal(ClipboardItem)
    image_url_clicked = Signal(ClipboardItem)

    # 行高常量：controller 计算行高时必须引用这里，三处各写一遍魔法数字曾造成
    # "删除按钮被截一半"的 bug（改样式时三处不同步）。
    MIN_H_TEXT = 88   # 纯文本条目最小行高
    MIN_H_IMAGE = 100  # 图片条目最小行高
    ROW_EXTRA = 8     # item 边框/边距附加高度

    def __init__(self, item: ClipboardItem, parent=None):
        super().__init__(parent)
        self.item = item
        self.setObjectName("itemWidget")
        self._text_preview_label: QLabel | None = None
        # 样式已合并到 MAIN_STYLE，由父级 MainWindow 统一设置
        self.setCursor(Qt.PointingHandCursor)
        self._setup_ui()

    def hasHeightForWidth(self) -> bool:
        return self._text_preview_label is not None

    def heightForWidth(self, w: int) -> int:
        label = self._text_preview_label
        if label is None:
            return super().sizeHint().height()
        # 确保 stylesheet 字体已生效,否则 heightForWidth 用默认字体得到偏小高度
        self.ensurePolished()
        label.ensurePolished()
        m = self.layout().contentsMargins()
        spacing = self.layout().spacing()
        # 右侧固定按钮列 28px + spacing + 左右 margin
        avail = w - m.left() - m.right() - 28 - spacing
        if avail <= 0:
            return super().sizeHint().height()
        label_h = label.heightForWidth(avail)
        if label_h <= 0:
            label_h = label.sizeHint().height()
        # meta 行约 18px + content_layout 内 spacing 6
        content_h = label_h + 6 + 18
        # Why: 按钮列按 22px/个 + 2px spacing 垂直堆叠, 若比文字高则需取较大值,
        # 否则删除键(最后一个按钮)会被截掉一半。
        btn_count = 2  # star + delete
        if self.item.is_cloud_synced:
            btn_count += 1
        if self.item.is_image:
            # 没有缩略图的图片（如云端图片尚未补拉）也走文本布局，但按钮列仍是图片那一套
            btn_count += 2 if self.item.is_cloud_synced else 1  # save + 已同步时的 url
        buttons_h = btn_count * 22 + (btn_count - 1) * 2
        return m.top() + m.bottom() + max(content_h, buttons_h)

    def _setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 14, 12, 14)
        layout.setSpacing(10)

        # 左侧：内容预览
        content_layout = QVBoxLayout()
        content_layout.setSpacing(6)

        if isinstance(self.item, ImageClipboardItem) and self.item.image_thumbnail:
            image_label = QLabel()
            image_label.setObjectName("imageLabel")
            cache_key = self.item.content_hash
            image_label.setFixedSize(56, 56)
            cached = QPixmapCache.find(cache_key) if cache_key else None
            if cached is not None:
                # 命中缓存直接同步设置, 避免小图后台化开销
                image_label.setPixmap(cached)
            else:
                # 未命中: 占位 + 下一 tick 解码, 不阻塞首屏布局
                image_label.setPixmap(QPixmap())
                thumb_bytes = self.item.image_thumbnail
                def _decode_and_set(lbl=image_label, key=cache_key, data=thumb_bytes):
                    # Why 校验有效性：singleShot 若不绑定 context 对象，行在下一
                    # tick 前被销毁时闭包仍会执行，lbl.setPixmap 抛
                    # "Internal C++ object already deleted" 污染事件循环。
                    try:
                        if lbl is None or not shiboken6.isValid(lbl):
                            return
                    except Exception:
                        return
                    pixmap = QPixmap()
                    pixmap.loadFromData(data)
                    if pixmap.isNull():
                        return
                    scaled = pixmap.scaled(
                        56, 56, Qt.KeepAspectRatio, Qt.FastTransformation
                    )
                    if key:
                        QPixmapCache.insert(key, scaled)
                    lbl.setPixmap(scaled)
                # 绑定 context：image_label 销毁时定时器回调一并取消
                QTimer.singleShot(0, image_label, _decode_and_set)
            layout.addWidget(image_label)

            # 图片信息
            info_layout = QVBoxLayout()
            info_layout.setSpacing(3)

            preview_label = QLabel(self.item.preview)
            preview_label.setObjectName("previewLabel")
            preview_label.setTextFormat(Qt.PlainText)
            preview_label.setMinimumWidth(0)
            preview_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            info_layout.addWidget(preview_label)

            meta_row = QHBoxLayout()
            meta_row.setSpacing(4)
            meta_row.setContentsMargins(0, 0, 0, 0)
            src_icon = self._make_source_icon_label()
            if src_icon is not None:
                meta_row.addWidget(src_icon)
            meta_label = self._make_meta_label()
            meta_row.addWidget(meta_label, 1)
            info_layout.addLayout(meta_row)

            info_layout.addStretch()
            layout.addLayout(info_layout, 1)

        else:
            # 文本预览 - 保留换行显示，最多3行
            preview_text = self._get_multiline_preview(self.item, max_lines=3, max_chars=120)
            preview_label = QLabel(preview_text)
            preview_label.setObjectName("previewLabel")
            preview_label.setTextFormat(Qt.PlainText)
            preview_label.setWordWrap(True)
            preview_label.setMinimumWidth(0)
            preview_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._text_preview_label = preview_label
            content_layout.addWidget(preview_label)

            content_layout.addStretch()

            meta_row = QHBoxLayout()
            meta_row.setSpacing(4)
            meta_row.setContentsMargins(0, 0, 0, 0)
            src_icon = self._make_source_icon_label()
            if src_icon is not None:
                meta_row.addWidget(src_icon)
            meta_label = self._make_meta_label()
            meta_row.addWidget(meta_label, 1)
            content_layout.addLayout(meta_row)

            layout.addLayout(content_layout, 1)

        # 右侧：操作按钮 - 用 QWidget 包裹确保固定宽度
        button_container = QWidget()
        button_container.setFixedWidth(28)
        button_layout = QVBoxLayout(button_container)
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(2)
        button_layout.setAlignment(Qt.AlignTop)

        def _style_btn(btn: QPushButton):
            # Why: macOS 原生按钮 chrome 会在小尺寸下绘制成色块,且垂直堆叠多按钮时
            # 没有固定高度会被 layout 压扁。强制 flat + 固定尺寸保证清晰。
            btn.setFlat(True)
            btn.setFixedSize(24, 22)
            btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            btn.setIconSize(QSize(15, 15))
            btn.setAccessibleName(btn.toolTip())

        star_btn = QPushButton()
        star_btn.setIcon(icon("star", "accent" if self.item.is_starred else "muted", self.item.is_starred))
        star_btn.setObjectName("starButton")
        star_btn.setToolTip("收藏" if not self.item.is_starred else "取消收藏")
        star_btn.clicked.connect(lambda: self.star_clicked.emit(self.item))
        _style_btn(star_btn)
        button_layout.addWidget(star_btn)

        if self.item.is_cloud_synced:
            cloud_btn = QPushButton()
            cloud_btn.setIcon(icon("cloud", "accent"))
            cloud_btn.setObjectName("cloudButton")
            cloud_btn.setToolTip("已同步到云端\n点击删除云端副本")
            cloud_btn.clicked.connect(lambda: self.cloud_delete_clicked.emit(self.item))
            _style_btn(cloud_btn)
            button_layout.addWidget(cloud_btn)

        if self.item.is_image:
            if self.item.is_cloud_synced:
                url_btn = QPushButton()
                url_btn.setIcon(icon("link"))
                url_btn.setObjectName("urlButton")
                url_btn.setToolTip("复制图片链接")
                url_btn.clicked.connect(lambda: self.image_url_clicked.emit(self.item))
                _style_btn(url_btn)
                button_layout.addWidget(url_btn)

            save_btn = QPushButton()
            save_btn.setIcon(icon("download"))
            save_btn.setObjectName("saveButton")
            save_btn.setToolTip("保存图片")
            save_btn.clicked.connect(lambda: self.save_clicked.emit(self.item))
            _style_btn(save_btn)
            button_layout.addWidget(save_btn)

        delete_btn = QPushButton()
        delete_btn.setIcon(icon("trash", "muted"))
        delete_btn.setObjectName("deleteButton")
        delete_btn.setToolTip("删除")
        delete_btn.clicked.connect(lambda: self.delete_clicked.emit(self.item))
        _style_btn(delete_btn)
        button_layout.addWidget(delete_btn)

        button_layout.addStretch()
        layout.addWidget(button_container)

    def _make_meta_label(self) -> QLabel:
        meta_text = self._format_time(self.item.created_at)
        if self.item.device_name:
            meta_text += "  ·  " + self.item.device_name
        label = QLabel(meta_text)
        label.setTextFormat(Qt.PlainText)
        label.setObjectName("metaLabel")
        label.setToolTip(meta_text)
        label.setMinimumWidth(0)
        # Why: 长 device_name (如 "mangguodeairdeMacBook-Air.local (Darwin)")
        # 若保留默认 Preferred policy 会撑大行宽, 把右侧 28px 按钮列挤出可视区。
        label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        return label

    def _make_source_icon_label(self):
        """若 item 有 source_app，返回一个 16x16 的 QLabel；否则返回 None。
        图标从 SourceAppIconCache 懒加载，失败返回 None（不撑布局）。"""
        source_app = getattr(self.item, "source_app", "") or ""
        if not source_app:
            return None
        try:
            from .source_app_icons import SourceAppIconCache
            icon = SourceAppIconCache.instance().get(source_app, "")
            if icon is None or icon.isNull():
                return None
            pix = icon.pixmap(16, 16)
            if pix.isNull():
                return None
            lbl = QLabel()
            lbl.setFixedSize(16, 16)
            lbl.setPixmap(pix)
            lbl.setToolTip(source_app)
            return lbl
        except Exception:
            return None

    @staticmethod
    def _get_multiline_preview(item: ClipboardItem, max_lines: int = 3, max_chars: int = 120) -> str:
        """保留原始换行结构，取前几行，更自然地展示内容"""
        if not isinstance(item, TextClipboardItem) or not item.text_content:
            return item.preview or ""
        text = item.text_content
        result_lines: list[str] = []
        total_chars = 0
        start = 0
        while start < len(text) and len(result_lines) < max_lines and total_chars < max_chars:
            end = text.find("\n", start)
            if end == -1:
                end = len(text)
            stripped = text[start:end].strip()
            start = end + 1
            if not stripped and not result_lines:
                continue
            remaining = max_chars - total_chars
            if len(stripped) > remaining:
                stripped = stripped[:remaining] + "…"
            result_lines.append(stripped)
            total_chars += len(stripped)
        result = "\n".join(result_lines)
        if total_chars < len(text.strip()):
            if not result.endswith("…"):
                result += " …"
        return result or item.preview or ""

    def _format_time(self, timestamp_ms: int) -> str:
        try:
            dt = datetime.fromtimestamp(timestamp_ms / 1000)
        except (TypeError, OSError, ValueError, OverflowError):
            return ""
        now = datetime.now()

        if dt.date() == now.date():
            return dt.strftime("%H:%M")
        elif dt.year == now.year:
            return dt.strftime("%m-%d %H:%M")
        else:
            return dt.strftime("%Y-%m-%d")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.item)
        super().mousePressEvent(event)
