"""使用真实剪贴板页和临时 SQLite 库验证类型筛选。"""
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QLineEdit, QPushButton, QWidget

from core.database import DatabaseManager
from core.models import ImageClipboardItem, TextClipboardItem
from core.repository import ClipboardRepository
from i18n import t
from ui.controllers.clipboard_list_controller import ClipboardListController
from ui.main_window_helpers import build_clipboard_page


@pytest.fixture
def window(qapp, tmp_path):
    db = DatabaseManager(str(tmp_path / "history.db"))
    win = QWidget()
    win.repository = ClipboardRepository(db)
    win.space_service = None
    win.plugin_controller = MagicMock()
    win.search_input = QLineEdit(win)
    win.star_filter_btn = QPushButton(win)
    win.list_controller = ClipboardListController(win, None)
    win.list_controller._page_size = 2
    win.search_input.textChanged.connect(win.list_controller.on_search_changed)
    page = build_clipboard_page(win)
    page.setParent(win)
    try:
        yield win
    finally:
        win.deleteLater()
        db.close()


def test_filter_before_pagination_and_keep_filter_on_new_records(window):
    ctrl = window.list_controller
    repo = window.repository
    for i in range(3):
        repo.add_item(ImageClipboardItem(content_hash=f"photo{i}", created_at=i + 1))
    for i in range(2):
        repo.add_item(TextClipboardItem(content_hash=f"text{i}", created_at=i + 4))
    ctrl.load_items()
    all_btn, text_btn, image_btn = window._type_group.buttons()
    assert all_btn.isChecked()
    assert all(item.is_text for item in ctrl.items)
    window.next_btn.click()
    image_btn.click()
    assert image_btn.isChecked() and not all_btn.isChecked()
    assert window.page_label.text() == "1 / 2"
    assert [item.content_hash for item in ctrl.items] == ["photo2", "photo1"]
    window.next_btn.click()
    assert [item.content_hash for item in ctrl.items] == ["photo0"]
    window.prev_btn.click()

    new_text = TextClipboardItem(content_hash="new")
    new_text.id = repo.add_item(new_text)
    ctrl.on_item_added(new_text)
    assert all(item.is_image for item in ctrl.items)
    window.view_timeline_btn.click()
    photo = ImageClipboardItem(content_hash="remote")
    photo.id = repo.add_item(photo)
    ctrl.on_new_items([photo])
    assert [item.content_hash for item in window.timeline_view._items] == ["remote", "photo2"]
    text_btn.click()
    assert [item.content_hash for item in window.timeline_view._items] == ["new", "text1"]
    window.view_list_btn.click()
    all_btn.click()
    assert [item.id for item in ctrl.items] == [photo.id, new_text.id]
    assert window.page_label.text() == "1 / 4"


def test_type_combines_with_pending_search_tag_and_starred(window):
    ctrl = window.list_controller
    repo = window.repository
    tag = repo.tag_service.create_tag("", "work")
    for kind, name, starred, tagged in (
        (ImageClipboardItem, "match", True, True),
        (ImageClipboardItem, "match unstarred", False, True),
        (ImageClipboardItem, "match untagged", True, False),
        (ImageClipboardItem, "other", True, True),
        (TextClipboardItem, "match text", True, True),
    ):
        item_id = repo.add_item(kind(content_hash=name, preview=name, is_starred=starred))
        if tagged:
            repo.add_tags_to_item(item_id, [tag.id])
    ctrl.on_sidebar_tag_changed(tag.id)
    ctrl.toggle_starred_filter()
    window.search_input.setText("match")
    all_btn, text_btn, image_btn = window._type_group.buttons()
    image_btn.click()
    assert not ctrl._search_timer.isActive()
    assert [item.preview for item in ctrl.items] == ["match"]
    all_btn.click()
    assert window.search_input.text() == "match"
    assert {item.preview for item in ctrl.items} == {"match", "match text"}
    window.search_input.setText("is:image")
    text_btn.click()
    assert not ctrl.items
    assert not window.empty_state.isHidden()
    assert window.empty_title.text() == t("empty_filter_title")


def test_changing_space_clears_old_tag_but_keeps_type(window):
    ctrl = window.list_controller
    repo = window.repository
    repo.add_item(ImageClipboardItem(content_hash="personal"))
    repo.add_item(ImageClipboardItem(content_hash="team photo", space_id="team"))
    repo.add_item(TextClipboardItem(content_hash="team text", space_id="team"))
    window._type_group.buttons()[2].click()
    ctrl.on_sidebar_tag_changed("previous-space-tag")
    assert not ctrl.items
    ctrl.on_sidebar_space_changed("team")
    assert [item.content_hash for item in ctrl.items] == ["team photo"]
