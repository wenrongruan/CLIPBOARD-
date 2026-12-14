"""剪贴板列表的刷新、滚动位置与导航回归测试。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
from pathlib import Path

import pytest
from unittest.mock import MagicMock
from PySide6.QtWidgets import QApplication, QWidget

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ui.controllers.clipboard_list_controller import ClipboardListController


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_controller_constructs(qapp):
    parent = QWidget()
    ctx = MagicMock()
    ctx.repository.get_items.return_value = ([], 0)
    c = ClipboardListController(parent, ctx)
    assert c is not None
    parent.close()
    parent.deleteLater()


@pytest.fixture
def history(qapp):
    from PySide6.QtWidgets import QLabel, QListWidget, QPushButton, QLineEdit
    from core.models import TextClipboardItem

    parent = QWidget()
    parent.list_widget = QListWidget(parent)
    parent.list_widget.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerItem)
    parent.list_widget.setSpacing(1)
    parent.list_widget.resize(410, 310)
    parent.page_label = QLabel(parent)
    parent.prev_btn = QPushButton(parent)
    parent.next_btn = QPushButton(parent)
    parent.search_input = QLineEdit(parent)
    parent.repository = MagicMock()
    rows = [TextClipboardItem(id=n, content_hash=str(n), text_content=f"record {n}")
            for n in range(20, 0, -1)]
    parent.repository.get_items.side_effect = lambda page, size, **kw: (
        rows[page * size:(page + 1) * size], len(rows)
    )
    controller = ClipboardListController(parent, None)
    controller._page_size = 10
    parent.show()
    controller.load_items()
    qapp.processEvents()
    yield controller, rows
    parent.close()
    parent.deleteLater()


def _first_visible(lw):
    for i in range(lw.count()):
        row = lw.item(i)
        rect = lw.visualItemRect(row)
        if rect.bottom() >= 0:
            return lw.itemWidget(row).item.id, rect.top()
    raise AssertionError("no visible history row")


@pytest.mark.parametrize("pixels", [False, True])
@pytest.mark.parametrize("local", [False, True])
def test_incoming_item_keeps_reading_position(history, qapp, pixels, local):
    from core.models import ImageClipboardItem

    controller, rows = history
    lw = controller._parent.list_widget
    if pixels:
        lw.setVerticalScrollMode(lw.ScrollMode.ScrollPerPixel)
    lw.verticalScrollBar().setValue(227 if pixels else 2)
    before = _first_visible(lw)
    assert before[0] != rows[0].id
    photo = ImageClipboardItem(id=21, content_hash="photo", preview="[图片]")
    rows.insert(0, photo)
    if local:
        controller.on_item_added(photo)
    else:
        controller.on_new_items([photo])
    qapp.processEvents()
    assert controller.items[0].id == photo.id
    assert _first_visible(lw) == before


def test_refresh_at_top_follows_latest_and_navigation_resets(history, qapp):
    from core.models import TextClipboardItem

    controller, rows = history
    lw = controller._parent.list_widget
    rows.insert(0, TextClipboardItem(id=21, content_hash="new", text_content="new"))
    controller.on_new_items(rows[:1])
    qapp.processEvents()
    assert _first_visible(lw)[0] == 21
    lw.verticalScrollBar().setValue(3)
    rows[3].is_starred = True
    controller.load_items()
    qapp.processEvents()
    assert _first_visible(lw)[0] == rows[3].id
    controller.next_page()
    qapp.processEvents()
    assert lw.verticalScrollBar().value() == 0
    lw.verticalScrollBar().setValue(2)
    controller._parent.search_input.setText("record")
    controller.repository.search_by_keyword.return_value = (rows[1:11], 20)
    controller.do_search()
    qapp.processEvents()
    assert lw.verticalScrollBar().value() == 0


@pytest.mark.parametrize("action", ["delete", "recopy", "replace_page"])
def test_missing_or_promoted_row_does_not_jump_to_top(history, qapp, action):
    controller, rows = history
    lw = controller._parent.list_widget
    lw.verticalScrollBar().setValue(3)
    if action == "recopy":
        controller.on_item_added(rows[3])
    else:
        if action == "delete":
            rows.pop(3)
        else:
            del rows[:10]
        controller.load_items()
    qapp.processEvents()
    assert lw.verticalScrollBar().value() == 3


def test_burst_of_cloud_refreshes_keeps_offset_and_allows_scrolling(history, qapp):
    from core.models import ImageClipboardItem

    controller, rows = history
    lw = controller._parent.list_widget
    lw.setVerticalScrollMode(lw.ScrollMode.ScrollPerPixel)
    lw.verticalScrollBar().setValue(227)
    before = _first_visible(lw)
    for n in range(21, 24):
        photo = ImageClipboardItem(id=n, content_hash=str(n))
        rows.insert(0, photo)
        controller.on_new_items([photo])
    controller.repository.get_cloud_ids_for_ids.return_value = {22: 100}
    controller.refresh_cloud_state()
    controller.refresh_row_sizes()
    qapp.processEvents()
    assert _first_visible(lw) == before
    controller.load_items()
    lw.verticalScrollBar().setValue(55)
    qapp.processEvents()
    assert lw.verticalScrollBar().value() == 55
