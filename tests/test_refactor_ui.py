"""UI 重构的回归测试：插件反馈、云端标记行高、隐藏视图与列宽重算的开销。"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHeaderView, QLabel, QLineEdit, QPushButton, QTableView, QWidget

from core.file_models import CloudFile, FileSyncState
from core.models import ContentType, ImageClipboardItem, TextClipboardItem
from core.plugin_api import PluginResult, PluginResultAction
from ui.controllers.clipboard_list_controller import ClipboardListController
from ui.controllers.plugin_action_controller import PluginActionController
from ui.file_list_model import FileListModel, ProgressDelegate
from ui.main_window_helpers import build_clipboard_page


# ---- 插件反馈 ----

@pytest.fixture
def plugin_window(qapp):
    window = QWidget()
    window.copy_feedback_label = QLabel(window)
    window._feedback_timer = MagicMock()
    window._copy_executor = MagicMock()
    window.repository = MagicMock()
    window.plugin_manager = MagicMock()
    window.plugin_manager.get_plugin_name.return_value = "demo"
    window.clipboard_monitor = MagicMock()
    yield window
    window.deleteLater()


def test_image_plugin_action_reaches_worker(plugin_window):
    """曾因缺少 Qt 导入在反馈条处抛 NameError，图片插件根本不会执行。"""
    ctrl = PluginActionController(plugin_window, None)
    ctrl.run_plugin_action("demo", "act", ImageClipboardItem(id=1, content_hash="i"))
    plugin_window._copy_executor.submit.assert_called_once()


def test_plugin_feedback_shows_plain_text_result(plugin_window):
    ctrl = PluginActionController(plugin_window, None)
    label = plugin_window.copy_feedback_label

    ctrl.on_plugin_progress(30, "<b>30</b>")
    assert label.textFormat() == Qt.PlainText
    assert label.text() == "<b>30</b>  [✕]"
    assert not label.isHidden()

    ctrl.on_plugin_finished(
        PluginResult(success=True, action=PluginResultAction.COPY,
                     content_type=ContentType.TEXT, text_content="done"),
        None,
    )
    plugin_window.clipboard_monitor.copy_to_clipboard.assert_called_once()
    assert label.objectName() == "copyFeedbackSuccess"


# ---- 历史列表 ----

@pytest.fixture
def window(qapp):
    win = QWidget()
    win.resize(420, 600)
    win.space_service = None
    win.plugin_controller = MagicMock()
    win.search_input = QLineEdit(win)
    win.star_filter_btn = QPushButton(win)
    win.repository = MagicMock()
    win.list_controller = ClipboardListController(win, None)
    build_clipboard_page(win).setParent(win)
    yield win
    win.deleteLater()


@pytest.mark.parametrize("thumbnail", [b"thumb", None])
def test_cloud_mark_grows_image_row_to_fit_buttons(window, qapp, thumbnail):
    """图片上传完成后多出两个按钮，行高要跟着变，否则删除按钮被裁掉。

    没有缩略图的图片走文本布局，曾连整页重载后的行高都不够。
    """
    photo = ImageClipboardItem(id=1, content_hash="p", preview="[图片]",
                               image_thumbnail=thumbnail)
    window.repository.get_items.return_value = ([photo], 1)
    window.list_controller.load_items()
    qapp.processEvents()

    window.repository.get_cloud_ids_for_ids.return_value = {1: 99}
    window.list_controller.refresh_cloud_state()

    row = window.list_widget.item(0)
    widget = window.list_widget.itemWidget(row)
    assert widget.findChild(QPushButton, "urlButton") is not None
    assert row.sizeHint().height() >= widget.sizeHint().height()
    reloaded, _ = window.list_controller.make_list_item(photo)
    assert reloaded.sizeHint().height() >= widget.sizeHint().height()


def test_hidden_timeline_is_built_only_when_shown(window):
    items = [TextClipboardItem(id=1, content_hash="a", text_content="a", created_at=1)]
    window.repository.get_items.return_value = (items, 1)
    window.list_controller.load_items()
    assert window.timeline_view._items == []

    window.view_timeline_btn.click()
    assert window.timeline_view._items == items

    items = items + [TextClipboardItem(id=2, content_hash="b", text_content="b", created_at=2)]
    window.repository.get_items.return_value = (items, 2)
    window.list_controller.load_items()
    assert window.timeline_view._items == items


# ---- 文件表格 ----

@pytest.fixture
def file_table(qapp):
    calls = {"data": 0, "paint": 0}

    class _Model(FileListModel):
        def data(self, index, role=0):
            calls["data"] += 1
            return super().data(index, role)

    class _Delegate(ProgressDelegate):
        def paint(self, painter, option, index):
            calls["paint"] += 1
            super().paint(painter, option, index)

    table = QTableView()
    model = _Model(table)
    table.setModel(model)
    table.setItemDelegateForColumn(FileListModel.COL_STATE, _Delegate(table))
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    model.load([
        CloudFile(id=n, name=f"{n}.pdf", size_bytes=100, sync_state=FileSyncState.SYNCING.value)
        for n in range(1, 101)
    ])
    table.resize(700, 300)
    table.show()
    qapp.processEvents()
    yield table, model, calls
    table.close()
    table.deleteLater()


def test_progress_repaints_without_measuring_every_row(file_table, qapp):
    table, model, calls = file_table
    calls.update(data=0, paint=0)
    model.set_progress(1, 40, 100)
    qapp.processEvents()
    assert calls["paint"] >= 1
    assert calls["data"] < 100
    index = model.index(0, FileListModel.COL_STATE)
    assert index.data(Qt.UserRole + 1) == (True, 40, 100)


def test_upsert_still_resizes_columns_when_text_changes(file_table, qapp):
    table, model, _calls = file_table
    before = table.columnWidth(FileListModel.COL_DEVICE)
    model.upsert(CloudFile(id=1, name="1.pdf", size_bytes=100, device_name="很长的设备名称" * 5,
                           sync_state=FileSyncState.SYNCING.value))
    qapp.processEvents()
    widened = table.columnWidth(FileListModel.COL_DEVICE)
    assert widened > before

    # 删除流程会就地改模型里的同一个对象再 upsert，不能误判为“文字没变”。
    same = model.file_at(0)
    same.device_name = "短"
    model.upsert(same)
    qapp.processEvents()
    assert table.columnWidth(FileListModel.COL_DEVICE) < widened


# ---- 主题 / 侧栏 ----

def test_palette_filter_only_installed_when_scheme_unknown(qapp):
    from ui.theme import ThemeManager

    app = MagicMock()
    manager = SimpleNamespace(_app=app)
    ThemeManager._sync_palette_filter(manager, Qt.ColorScheme.Dark)
    app.installEventFilter.assert_not_called()
    app.removeEventFilter.assert_called_once_with(manager)
    ThemeManager._sync_palette_filter(manager, Qt.ColorScheme.Unknown)
    app.installEventFilter.assert_called_once_with(manager)


def test_sidebar_reads_login_token_once(qapp, monkeypatch):
    import config
    from ui.sidebar import Sidebar

    reads = []
    monkeypatch.setattr(config, "get_cloud_access_token", lambda: reads.append(1) or "")
    sidebar = Sidebar()
    sidebar.deleteLater()
    assert len(reads) == 1
