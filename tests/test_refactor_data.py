"""数据层重构的回归测试：查询计划、总数推断、方言 SQL 与懒加载。"""

import subprocess
import sys
from pathlib import Path

import pytest

from core.database import DatabaseManager
from core.db.clipboard_dao import ClipboardDAO
from core.db.clipboard_query import ClipboardQuery
from core.models import (
    ITEM_INSERT_COLUMNS, ContentType, ImageClipboardItem, TextClipboardItem,
)
from core.repository import ClipboardRepository


@pytest.fixture
def repo(tmp_path):
    db = DatabaseManager(str(tmp_path / "data.db"))
    yield ClipboardRepository(db)
    db.close()


def _text(n, text="note", **kwargs):
    kwargs.setdefault("created_at", n)
    return TextClipboardItem(
        text_content=text, preview=text[:100], content_hash=f"t{n}", device_id="me", **kwargs)


def _image(n, preview="[图片 1280x800]", **kwargs):
    kwargs.setdefault("created_at", n)
    return ImageClipboardItem(
        image_data=b"x" * 50_000, image_thumbnail=b"t", preview=preview,
        content_hash=f"i{n}", device_id="me", **kwargs)


def _trace(repo, call):
    """执行 call，返回 (结果, 期间发出的 SELECT 列表)。"""
    statements = []
    with repo.db.get_connection() as conn:
        conn.set_trace_callback(statements.append)
        try:
            result = call()
        finally:
            conn.set_trace_callback(None)
    return result, [s for s in statements if s.startswith("SELECT")]


def _plan(repo, sql):
    with repo.db.get_connection() as conn:
        return [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def test_type_filter_and_image_preview_search_use_covering_index(repo):
    for n in range(3):
        repo.add_item(_image(n))
        repo.add_item(_text(n + 10))
    covering = "USING COVERING INDEX idx_type_created_preview"
    (items, total), sqls = _trace(
        repo, lambda: repo.search_by_keyword("", content_type=ContentType.IMAGE, space_id=""))
    assert [i.content_hash for i in items] == ["i2", "i1", "i0"] and total == 3
    assert any(covering in step for step in _plan(repo, sqls[0]))
    (items, total), sqls = _trace(repo, lambda: repo.search_by_keyword("1280x800", space_id=""))
    assert [i.content_hash for i in items] == ["i2", "i1", "i0"] and total == 3
    assert any(covering in step for step in _plan(repo, sqls[0]))


def test_poll_does_not_read_own_rows(repo):
    repo.add_item(_image(1))
    items, sqls = _trace(repo, lambda: repo.get_new_items_since(0, "me"))
    assert items == []
    assert any("COVERING INDEX idx_id_device" in step for step in _plan(repo, sqls[0]))
    repo.add_item(TextClipboardItem(text_content="b", content_hash="b", device_id="other"))
    assert [i.content_hash for i in repo.get_new_items_since(0, "me")] == ["b"]


def test_preview_only_matches_survive_split_condition(repo):
    """预览与正文不同的文本、图片预览都必须仍能命中，多个关键词保持 AND。"""
    text = _text(1, "body")
    text.preview = "summary alpha"
    repo.add_item(text)
    repo.add_item(_image(2, preview="[截图 alpha beta]"))
    items, total = repo.search_by_keyword("alpha", space_id="")
    assert {i.content_hash for i in items} == {"t1", "i2"} and total == 2
    items, total = repo.search_by_keyword("alpha beta", space_id="")
    assert [i.content_hash for i in items] == ["i2"] and total == 1


@pytest.mark.parametrize("keyword", ["note", "note /note/", "missing"])
@pytest.mark.parametrize("page", [0, 1, 2, 3, 9])
def test_inferred_total_matches_real_count(repo, keyword, page):
    for n in range(5):
        repo.add_item(_text(n))
    _, total = repo.search_by_keyword(keyword, page=page, page_size=2, space_id="")
    assert total == (0 if keyword == "missing" else 5)


def test_count_is_skipped_only_when_page_is_not_full(repo):
    for n in range(3):
        repo.add_item(_text(n))

    def counts(page_size):
        _, sqls = _trace(
            repo, lambda: repo.search_by_keyword("note", page_size=page_size, space_id=""))
        return sum("COUNT(*)" in s for s in sqls)

    assert counts(10) == 0
    assert counts(3) == counts(2) == 1


def test_full_paging_has_total_order_without_sorting_blobs(repo):
    for n in range(7):
        repo.add_item(_text(n, created_at=1000))
    _, sqls = _trace(repo, lambda: repo.get_items_full(1, 2))
    assert not any("TEMP B-TREE" in step for step in _plan(repo, sqls[-1]))
    seen = [i.id for page in range(4) for i in repo.get_items_full(page, 2)[0]]
    assert len(seen) == len(set(seen)) == 7


def test_mysql_keeps_single_level_queries():
    """MySQL 不支持 IN 子查询带 LIMIT，分页与关键词必须保持单层 SQL。"""
    captured = []

    class FakeMySQL:
        is_mysql = True

        def execute_read(self, op):
            return op(None)

        def fetch_all(self, conn, sql, params=()):
            assert sql.count("?") == len(params)
            captured.append(sql)
            return []

    db = FakeMySQL()
    dao = ClipboardDAO(db)
    assert ClipboardQuery(db, dao).search_by_keyword("a b", space_id="") == ([], 0)
    assert dao.get_new_items_since(1, "me") == []
    assert len(captured) == 2 and all(sql.count("SELECT") == 1 for sql in captured)


def test_insert_columns_line_up_with_db_tuple():
    item = _image(1, space_id="s", source_app="app", source_title="title")
    row = dict(zip(ITEM_INSERT_COLUMNS, item.to_db_tuple()))
    assert len(ITEM_INSERT_COLUMNS) == len(item.to_db_tuple())
    for column in ("content_hash", "preview", "space_id", "source_app", "source_title", "image_data"):
        assert row[column] == getattr(item, column)


def test_update_item_content_ignores_payload_of_other_type(repo):
    image_id, text_id = repo.add_item(_image(1)), repo.add_item(_text(2))
    assert repo.update_item_content(image_id, "new", b"ignored", "text")
    item = repo.get_item_by_id(image_id)
    assert item.is_text and item.text_content == item.preview == "new"
    assert repo.update_item_content(text_id, "ignored", b"raw", "image")
    item = repo.get_item_by_id(text_id)
    assert item.is_image and item.image_data == b"raw" and item.preview == ""
    # 与已有内容冲突时返回 False，而不是抛出唯一约束异常
    assert repo.update_item_content(text_id, "new", content_type="text") is False


def test_sqlite_path_does_not_import_pymysql(tmp_path):
    """含 UNIQUE 冲突分支：except 子句求值也不能把 pymysql 拉进来。"""
    code = (
        "import sys\n"
        "from core.database import DatabaseManager\n"
        "from core.models import TextClipboardItem\n"
        "from core.repository import ClipboardRepository\n"
        "db = DatabaseManager(sys.argv[1]); repo = ClipboardRepository(db)\n"
        "ids = [repo.add_item(TextClipboardItem(content_hash='h', device_id='d')) for _ in range(2)]\n"
        "db.close()\n"
        "assert ids[0] == ids[1]\n"
        "assert 'pymysql' not in sys.modules\n"
    )
    root = Path(__file__).resolve().parent.parent
    subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "lazy.db")], cwd=root, check=True, timeout=60)


def test_mysql_unique_conflict_returns_existing_id():
    pymysql = pytest.importorskip("pymysql")

    class FakeMySQL:
        is_mysql = True

        def execute_with_retry(self, op):
            raise pymysql.err.IntegrityError(1062, "Duplicate entry")

        def execute_read(self, op):
            return op(None)

        def fetch_all(self, conn, sql, params=()):
            return [{"id": 7, "content_type": "text", "text_content": "x", "content_hash": "h",
                     "preview": "", "device_id": "d", "device_name": "", "created_at": 1,
                     "is_starred": 0, "cloud_id": None}]

    assert ClipboardDAO(FakeMySQL()).add_item(
        TextClipboardItem(text_content="x", content_hash="h", device_id="d")) == 7


def test_thumbnail_from_image_equals_thumbnail_from_png_bytes():
    from PIL import Image
    from utils.image_utils import create_thumbnail, image_to_bytes

    image = Image.linear_gradient("L").resize((640, 400)).convert("RGBA")
    image.putalpha(Image.radial_gradient("L").resize(image.size))
    assert create_thumbnail(image) == create_thumbnail(image_to_bytes(image))
    assert image.size == (640, 400)  # 不得改动调用方的图
