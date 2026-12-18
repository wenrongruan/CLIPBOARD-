"""全文索引移除：旧库升级、与旧版本共用库文件、库被占用时的行为。"""

import sqlite3

import pytest

from core.database import DatabaseManager
from core.models import TextClipboardItem
from core.repository import ClipboardRepository
from tests.legacy_schema import LEGACY_FTS_SQL


def _item(i):
    return TextClipboardItem(
        text_content=f"hello {i} 共享剪贴板", preview=f"hello {i}",
        content_hash=f"h{i}", device_id="d", device_name="n",
    )


def _objects(path):
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE name LIKE 'clipboard_fts%' OR type = 'trigger'"
        ).fetchall())
    finally:
        conn.close()


@pytest.fixture
def legacy_path(tmp_path):
    """带全文索引、已有条目的 v5 旧库。"""
    path = str(tmp_path / "legacy.db")
    db = DatabaseManager(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE clipboard_fts")
    conn.executescript(LEGACY_FTS_SQL)
    conn.close()
    conn = sqlite3.connect(path)
    for i in range(10):
        conn.execute(
            "INSERT INTO clipboard_items (content_type, text_content, preview, content_hash, "
            "device_id, created_at) VALUES ('text', ?, ?, ?, 'd', ?)",
            (f"hello {i} 共享剪贴板", f"hello {i}", f"h{i}", i),
        )
    conn.commit()
    conn.close()
    return path


def test_upgrade_drops_index_and_keeps_items_searchable(legacy_path):
    assert "clipboard_ai" in _objects(legacy_path)
    db = DatabaseManager(legacy_path)
    try:
        repo = ClipboardRepository(db)
        assert repo.search_by_keyword("剪贴")[1] == 10
        assert repo.delete_item(1) and repo.toggle_star(2) is not None
    finally:
        db.close()
    assert list(_objects(legacy_path)) == ["clipboard_fts"]


@pytest.mark.parametrize("legacy", [True, False])
def test_old_version_can_still_write_after_removal(legacy, legacy_path, tmp_path):
    """旧版仅在缺少 clipboard_fts 时重建索引；没有占位表时删除旧条目会报库损坏。"""
    path = legacy_path if legacy else str(tmp_path / "fresh.db")
    db = DatabaseManager(path)
    if not legacy:
        repo = ClipboardRepository(db)
        for i in range(10):
            repo.add_item(_item(i))
    db.close()

    conn = sqlite3.connect(path)
    try:
        missing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='clipboard_fts'"
        ).fetchone() is None
        if missing:
            conn.executescript(LEGACY_FTS_SQL)
        conn.execute("UPDATE clipboard_items SET is_starred = 1 WHERE id = 3")
        conn.execute("DELETE FROM clipboard_items WHERE id IN (1, 2, 3)")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM clipboard_items").fetchone()[0] == 7
    finally:
        conn.close()


def test_locked_database_keeps_index_intact_and_retries_next_start(legacy_path, monkeypatch):
    replace = DatabaseManager._replace_fts_with_placeholder

    def fail_midway(self, conn):
        replace(self, conn)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(DatabaseManager, "_replace_fts_with_placeholder", fail_midway)
    db = DatabaseManager(legacy_path)
    try:
        assert ClipboardRepository(db).delete_item(1)
    finally:
        db.close()
    assert {"clipboard_ai", "clipboard_ad", "clipboard_au"} <= set(_objects(legacy_path))

    monkeypatch.undo()
    DatabaseManager(legacy_path).close()
    assert list(_objects(legacy_path)) == ["clipboard_fts"]
