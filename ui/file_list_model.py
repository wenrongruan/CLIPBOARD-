"""文件列表的 QAbstractTableModel 与进度条 delegate。"""

from __future__ import annotations

from typing import List, Optional

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QRect, Qt,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QStyle, QStyledItemDelegate,
)

from core.file_models import CloudFile, FileSyncState
from .styles import COLORS


_HEADERS = ["名称", "大小", "修改时间", "状态", "设备"]

_STATE_DISPLAY = {
    FileSyncState.PENDING.value: "待上传",
    FileSyncState.SYNCING.value: "同步中",
    FileSyncState.SYNCED.value: "已同步",
    FileSyncState.ERROR.value: "失败",
    FileSyncState.REMOTE_ONLY.value: "仅云端",
}

# 只重绘、不触发列宽重算时发出的 role。
# Why：大小/时间/状态/设备列是 ResizeToContents，dataChanged 只要带上可能影响尺寸的
# role（含 DisplayRole 和任何自定义 role），QHeaderView 就会把最多 1000 行重新量一遍；
# 上传进度逐块上报，实测 1000 个文件时每次进度都要占主线程约 200ms。
_REPAINT_ONLY_ROLES = [Qt.ForegroundRole, Qt.ToolTipRole]

# Qt 以 int 传入 role。预先取整并先判 role：测列宽时每个单元格会查询 8 种 role，
# 逐次取 Qt.XxxRole 枚举再比较是 data() 的主要开销。
_DISPLAY_ROLE = int(Qt.DisplayRole)
_TOOLTIP_ROLE = int(Qt.ToolTipRole)
_FOREGROUND_ROLE = int(Qt.ForegroundRole)
_FILE_ROLE = int(Qt.UserRole)
_PROGRESS_ROLE = _FILE_ROLE + 1
_HANDLED_ROLES = frozenset(
    (_DISPLAY_ROLE, _TOOLTIP_ROLE, _FOREGROUND_ROLE, _FILE_ROLE, _PROGRESS_ROLE)
)


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1 << 20:
        return f"{n / 1024:.1f} KB"
    if n < 1 << 30:
        return f"{n / (1 << 20):.1f} MB"
    return f"{n / (1 << 30):.2f} GB"


def _fmt_ts(ms: int) -> str:
    import datetime as _dt
    if not ms:
        return "--"
    try:
        return _dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "--"


class FileListModel(QAbstractTableModel):
    """表格数据源。进度以 `progress` dict 按 local id 存 (done, total)。"""

    COL_NAME = 0
    COL_SIZE = 1
    COL_MTIME = 2
    COL_STATE = 3
    COL_DEVICE = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self._files: List[CloudFile] = []
        self._progress: dict[int, tuple[int, int]] = {}

    # ---- data ----
    def load(self, files: list) -> None:
        self.beginResetModel()
        self._files = list(files)
        self._progress.clear()
        self.endResetModel()

    def upsert(self, f: CloudFile) -> None:
        for i, existing in enumerate(self._files):
            if existing.id == f.id:
                self._files[i] = f
                top = self.index(i, 0)
                bot = self.index(i, self.columnCount() - 1)
                # 调用方可能就地修改了模型里的同一个对象，此时无从比较旧文字，按已变化处理。
                if existing is not f and self._row_texts(existing) == self._row_texts(f):
                    self.dataChanged.emit(top, bot, _REPAINT_ONLY_ROLES)
                else:
                    self.dataChanged.emit(top, bot)
                return
        self.beginInsertRows(QModelIndex(), 0, 0)
        self._files.insert(0, f)
        self.endInsertRows()

    def remove_by_local_id(self, local_id: int) -> None:
        for i, existing in enumerate(self._files):
            if existing.id == local_id:
                self.beginRemoveRows(QModelIndex(), i, i)
                self._files.pop(i)
                self.endRemoveRows()
                self._progress.pop(local_id, None)
                return

    def file_at(self, row: int) -> Optional[CloudFile]:
        if 0 <= row < len(self._files):
            return self._files[row]
        return None

    def set_progress(self, local_id: int, done: int, total: int) -> None:
        prev = self._progress.get(local_id)
        if prev == (done, total):
            return
        self._progress[local_id] = (done, total)
        for i, f in enumerate(self._files):
            if f.id == local_id:
                idx = self.index(i, self.COL_STATE)
                self.dataChanged.emit(idx, idx, _REPAINT_ONLY_ROLES)
                return

    def progress_for(self, local_id: int) -> tuple[int, int]:
        return self._progress.get(local_id, (0, 0))

    # ---- Qt interface ----
    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._files)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(_HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role=Qt.DisplayRole):
        if role != Qt.DisplayRole or orientation != Qt.Horizontal:
            return None
        if 0 <= section < len(_HEADERS):
            return _HEADERS[section]
        return None

    def _cell_text(self, f: CloudFile, col: int) -> Optional[str]:
        if col == self.COL_NAME:
            return f.name or "(未命名)"
        if col == self.COL_SIZE:
            return _fmt_size(f.size_bytes)
        if col == self.COL_MTIME:
            return _fmt_ts(f.mtime)
        if col == self.COL_STATE:
            if f.is_deleted:
                return "删除失败" if f.sync_state == FileSyncState.ERROR.value else "删除中"
            return _STATE_DISPLAY.get(f.sync_state, f.sync_state)
        if col == self.COL_DEVICE:
            return f.device_name or f.device_id or ""
        return None

    def _row_texts(self, f: CloudFile) -> list:
        return [self._cell_text(f, col) for col in range(len(_HEADERS))]

    def data(self, index: QModelIndex, role=_DISPLAY_ROLE):
        if role not in _HANDLED_ROLES or not index.isValid():
            return None
        f = self._files[index.row()]
        col = index.column()
        if role == _DISPLAY_ROLE:
            return self._cell_text(f, col)
        elif role == _TOOLTIP_ROLE:
            if col == self.COL_NAME:
                name = f.name or "(未命名)"
                return f"{name}\n{f.local_path}" if f.local_path else name
            if col == self.COL_STATE and f.last_error:
                return f.last_error
        elif role == _FOREGROUND_ROLE and col == self.COL_STATE:
            if f.sync_state == FileSyncState.ERROR.value:
                return QColor(COLORS["danger"])
            if f.sync_state == FileSyncState.SYNCED.value:
                return QColor(COLORS["accent"])
        elif role == _FILE_ROLE:
            return f
        elif role == _PROGRESS_ROLE and col == self.COL_STATE:
            # 返回 (is_syncing, done, total)
            if not f.is_deleted and f.sync_state == FileSyncState.SYNCING.value:
                done, total = self._progress.get(f.id or 0, (0, f.size_bytes))
                return (True, done, total or f.size_bytes or 1)
            return (False, 0, 0)
        return None


class ProgressDelegate(QStyledItemDelegate):
    """状态列：同步中时画进度条，其余画文字。"""

    # Why: macOS 原生 QStyle.CE_ProgressBar 在 progress=0 时会完全不渲染（没有槽也没有文字），
    # 0% → ~100% 的整个上传过程状态列看起来就是空白。自绘槽 + 填充 + 文字保证可见。

    def paint(self, painter, option, index):
        data = index.data(_PROGRESS_ROLE)
        if data and isinstance(data, tuple) and data[0]:
            done, total = data[1], max(1, data[2])
            pct = int(min(100, max(0, done * 100 / total)))
            if option.state & QStyle.State_Selected:
                painter.fillRect(option.rect, option.palette.highlight())
            bar_rect = option.rect.adjusted(4, 6, -4, -6)
            painter.save()
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(COLORS["subtle"]))
            painter.drawRoundedRect(bar_rect, 3, 3)
            if pct > 0:
                filled = QRect(bar_rect)
                filled.setWidth(int(bar_rect.width() * pct / 100))
                painter.setBrush(QColor(COLORS["accent"]))
                painter.drawRoundedRect(filled, 3, 3)
            painter.setPen(option.palette.text().color())
            painter.drawText(option.rect, Qt.AlignCenter, f"{pct}%")
            painter.restore()
        else:
            super().paint(painter, option, index)

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(max(size.height(), 24))
        return size
