"""ClipboardQuery: 列表 / 搜索 / 时间轴 / 标签过滤等只读查询。

持有 ClipboardDAO 引用以复用 _SELECT_FIELDS / _fetchone / _fetchall / _scalar
以及 _has_fts / _is_mysql 等状态，避免重复实现。
"""

import logging
import re
from typing import Dict, List, Optional, Tuple

from ..base_database import AbstractDatabaseManager
from ..models import ClipboardItem, ContentType
from ..query_parser import Filter, Op, QueryParseError, QuerySpec, parse as parse_query
from .clipboard_dao import ClipboardDAO

logger = logging.getLogger(__name__)


def _negate_op(op: str) -> str:
    """把比较运算符翻转 (用于 size:!x 这种 negate filter)。"""
    mapping = {
        "=": "!=",
        "!=": "=",
        ">": "<=",
        ">=": "<",
        "<": ">=",
        "<=": ">",
    }
    return mapping.get(op, op)


class ClipboardQuery:
    """clipboard_items 上的只读查询/搜索/聚合。"""

    def __init__(self, db_manager: AbstractDatabaseManager, dao: ClipboardDAO):
        self.db = db_manager
        self._dao = dao
        self._is_mysql = dao._is_mysql
        self._has_fts = dao._has_fts

    # ------------------------------------------------------------------
    # 分页列表
    # ------------------------------------------------------------------

    def get_items(
        self,
        page: int = 0,
        page_size: int = 10,
        starred_only: bool = False,
        space_id: Optional[str] = None,
    ) -> Tuple[List[ClipboardItem], int]:
        """分页查询列表。

        space_id 语义（与 search/get_timeline 保持一致）：
          - None  → 个人空间：WHERE space_id IS NULL
          - ""    → 不过滤，返回全部空间的条目
          - 其他  → 按具体 space_id 过滤
        """
        def operation(conn) -> Tuple[List[ClipboardItem], int]:
            offset = page * page_size

            # 构造 WHERE 条件
            clauses: List[str] = []
            params_where: List = []
            if starred_only:
                clauses.append("is_starred = 1")
            if space_id is None:
                clauses.append("space_id IS NULL")
            elif space_id != "":
                clauses.append("space_id = ?")
                params_where.append(space_id)
            # space_id == "" → 不追加任何 space 过滤，返回全部空间

            where_clause = ("WHERE " + " AND ".join(clauses)) if clauses else ""

            # 获取总数（条件与分页查询完全一致）
            count_sql = f"SELECT COUNT(*) FROM clipboard_items {where_clause}"
            total = self._dao._scalar(conn, count_sql, tuple(params_where))

            # 获取分页数据（不加载完整图片数据以提高性能）
            sql = f"""
                SELECT {ClipboardDAO._SELECT_FIELDS_NO_IMAGE}
                FROM clipboard_items
                {where_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
            """
            rows = self._dao._fetchall(conn, sql, tuple(params_where) + (page_size, offset))
            items = [ClipboardItem.from_db_row(row) for row in rows]
            # Why 回填 tag_ids：search/get_items_by_tag 都会回填，这里不回填的话
            # 翻页路径拿到的条目标签列为空，UI 表现与搜索路径不一致。
            self._fill_tag_ids(items)
            return items, total

        return self.db.execute_read(operation)

    def get_items_full(
        self, page: int = 0, page_size: int = 100
    ) -> Tuple[List[ClipboardItem], int]:
        """获取分页数据（包含完整图片数据，用于数据迁移）"""
        def operation(conn) -> Tuple[List[ClipboardItem], int]:
            offset = page * page_size

            total = self._dao._scalar(conn, "SELECT COUNT(*) FROM clipboard_items")

            sql = f"""
                SELECT {ClipboardDAO._SELECT_FIELDS}
                FROM clipboard_items
                ORDER BY created_at ASC
                LIMIT ? OFFSET ?
            """
            rows = self._dao._fetchall(conn, sql, (page_size, offset))
            items = [ClipboardItem.from_db_row(row) for row in rows]
            return items, total

        return self.db.execute_read(operation)

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------

    def search_by_keyword(
        self,
        keyword: str,
        page: int = 0,
        page_size: int = 10,
        starred_only: bool = False,
        space_id: Optional[str] = None,
        *,
        content_type: Optional[ContentType] = None,
        tag_id: Optional[str] = None,
    ) -> Tuple[List[ClipboardItem], int]:
        """旧关键词搜索契约：解析 keyword -> QuerySpec 后委托给 search()。

        保留原先的 ``(items, total)`` 返回形状，方便 v3.4 之前的 UI 分页继续工作。
        Wave 3 迁移完毕后可下线。
        """
        try:
            spec = parse_query(keyword or "")
        except QueryParseError:
            # 用户在搜索框实时输入未闭合引号或过滤器中间态（如 `is:` / `print("hi`）时，
            # 降级为普通字面关键词搜索，避免列表清空报“加载失败”。
            raw = (keyword or "").strip()
            spec = QuerySpec(keywords=[raw] if raw else [])
        # 界面筛选独立于输入框，搜索语法未输入完整时也要保留。
        if content_type is not None:
            spec.filters.insert(0, Filter(key="is", op=Op.EQ, value=content_type.value))
        if tag_id:
            spec.filters.append(Filter(key="tag_id", op=Op.EQ, value=tag_id))
        if starred_only:
            spec.filters.append(Filter(key="is", op=Op.EQ, value="starred"))
        # 旧契约里 page 是 0-based；search() 内部兼容 0/1-based
        items = self.search(
            spec, page=max(0, page) + 1, page_size=page_size, space_id=space_id
        )
        total = self._count_spec(spec, space_id=space_id)
        return items, total

    def search(
        self,
        query_spec: Optional[QuerySpec] = None,
        page: int = 1,
        page_size: int = 50,
        *,
        space_id: Optional[str] = None,
    ) -> List[ClipboardItem]:
        """v3.4 新结构化查询入口。

        参数：
          - query_spec: QuerySpec；None/空 spec 且无 space_id → 按 created_at DESC 分页
          - page/page_size: 1-based 分页
          - space_id: 显式 space 过滤；优先级高于 query_spec.filters 中的 space:
                     None 表示个人空间（WHERE space_id IS NULL）；传 "" 表示不过滤
        """
        if query_spec is None:
            query_spec = QuerySpec()

        # page 在新 API 中 1-based，兼容老调用可能传 0
        eff_page = max(page, 1)
        offset = (eff_page - 1) * page_size

        # 正则过滤需要在 Python 层后置，为了让 LIMIT 仍能取到足够结果，先多取一些。
        has_regex = bool(query_spec.regex)
        fetch_limit = page_size * 3 if has_regex else page_size

        rows = self._run_query(
            query_spec, fetch_limit, offset, space_id=space_id, for_count=False
        )
        items: List[ClipboardItem] = [ClipboardItem.from_db_row(row) for row in rows]

        if has_regex:
            items = self._apply_regex_filter(items, query_spec.regex)
            items = items[:page_size]

        self._fill_tag_ids(items)
        return items

    def _count_spec(
        self,
        query_spec: QuerySpec,
        space_id: Optional[str] = None,
    ) -> int:
        """配合旧 search 返回 total。正则后置过滤会让 total 不精确；
        这里给近似值（SQL 层过滤后的行数），足以驱动旧分页 UI。"""
        return self._run_query(
            query_spec, limit=None, offset=0, space_id=space_id, for_count=True
        )

    # ------------------------------------------------------------------
    # 查询构造
    # ------------------------------------------------------------------

    # filter key -> 解析函数，构建 (where_sql_fragment, params_list)
    def _build_filter_clauses(
        self,
        query_spec: QuerySpec,
        space_id: Optional[str],
    ) -> Tuple[List[str], List]:
        clauses: List[str] = []
        params: List = []

        # 显式 space_id 优先；若显式传入非空串，忽略 query_spec 里的 space: filter
        explicit_space = space_id is not None and space_id != ""
        explicit_space_is_null = space_id is None  # None = 个人空间

        # 处理 query_spec.filters
        content_type_pinned = False
        for f in query_spec.filters:
            key = f.key
            if key == "from":
                op = "=" if not f.negate else "!="
                clauses.append(f"source_app {op} ?")
                params.append(f.value)
            elif key == "tag_id":
                clauses.append("id IN (SELECT item_id FROM clipboard_tags WHERE tag_id = ?)")
                params.append(f.value)
            elif key == "tag":
                # tag 名关联 tag_definitions -> clipboard_tags
                sub_body = (
                    "SELECT ct.item_id FROM clipboard_tags ct "
                    "JOIN tag_definitions td ON ct.tag_id = td.id "
                    "WHERE td.name = ?"
                )
                in_op = "NOT IN" if f.negate else "IN"
                clauses.append(f"id {in_op} ({sub_body})")
                params.append(f.value)
            elif key == "space":
                if explicit_space or explicit_space_is_null:
                    continue  # 显式 space_id 接管
                op = "=" if not f.negate else "!="
                clauses.append(f"space_id {op} ?")
                params.append(f.value)
            elif key == "size":
                op_sql = f.op.value
                if f.negate:
                    op_sql = _negate_op(op_sql)
                if content_type_pinned:
                    # 前面已固定 content_type，只查对应载荷列
                    clauses.append(
                        f"((content_type = 'text' AND LENGTH(text_content) {op_sql} ?)"
                        f" OR (content_type = 'image' AND LENGTH(image_data) {op_sql} ?))"
                    )
                    params.extend([f.value, f.value])
                else:
                    clauses.append(
                        f"(LENGTH(text_content) {op_sql} ? OR LENGTH(image_data) {op_sql} ?)"
                    )
                    params.extend([f.value, f.value])
            elif key == "before":
                op_sql = "<=" if not f.negate else ">"
                clauses.append(f"created_at {op_sql} ?")
                params.append(f.value)
            elif key == "after":
                op_sql = ">=" if not f.negate else "<"
                clauses.append(f"created_at {op_sql} ?")
                params.append(f.value)
            elif key == "is":
                v = f.value
                if v == "starred":
                    clauses.append("is_starred != 1" if f.negate else "is_starred = 1")
                elif v == "text":
                    clauses.append(
                        "content_type != 'text'" if f.negate else "content_type = 'text'"
                    )
                    content_type_pinned = True
                elif v == "image":
                    clauses.append(
                        "content_type != 'image'" if f.negate else "content_type = 'image'"
                    )
                    content_type_pinned = True

        # 显式 space_id
        if explicit_space:
            clauses.append("space_id = ?")
            params.append(space_id)
        elif explicit_space_is_null:
            clauses.append("space_id IS NULL")

        return clauses, params

    # LIKE 通配符转义字符。选 '!' 而不是 '\'：反斜杠在 MySQL 里本身就是
    # 字符串转义符，写进 SQL 文本还要二次转义，两个方言行为还不同。
    _LIKE_ESC = "!"

    @classmethod
    def _escape_like(cls, text: str) -> str:
        """转义用户输入里的 LIKE 通配符。

        Why 必须转义：搜索 "100%" 时 % 会被当通配符（语义错误），输入 "_" 会
        匹配任意单字符。参数化只能防注入，防不了通配符语义污染。
        """
        return (
            text.replace(cls._LIKE_ESC, cls._LIKE_ESC * 2)
            .replace("%", f"{cls._LIKE_ESC}%")
            .replace("_", f"{cls._LIKE_ESC}_")
        )

    def _run_query(
        self,
        query_spec: QuerySpec,
        limit: Optional[int],
        offset: int,
        space_id: Optional[str],
        for_count: bool,
    ):
        """根据 has_fts + is_mysql 生成对应 SQL，返回 rows（或 for_count=True 时返回 int）。"""
        filter_clauses, filter_params = self._build_filter_clauses(query_spec, space_id)

        has_text = bool(query_spec.keywords or query_spec.exact_phrases)

        def op(conn):
            # unicode61 FTS 仅能匹配词首，遗漏中文中部和单字符子串。
            # 列表与计数统一使用字面子串 LIKE；不以 FTS 零结果作为回退条件。
            like_clauses: List[str] = []
            like_params: List = []
            if has_text:
                for kw in query_spec.keywords:
                    like_clauses.append(
                        "(text_content LIKE ? ESCAPE '!' OR preview LIKE ? ESCAPE '!')"
                    )
                    pattern = f"%{self._escape_like(kw)}%"
                    like_params.extend([pattern, pattern])
                for phrase in query_spec.exact_phrases:
                    like_clauses.append(
                        "(text_content LIKE ? ESCAPE '!' OR preview LIKE ? ESCAPE '!')"
                    )
                    pattern = f"%{self._escape_like(phrase)}%"
                    like_params.extend([pattern, pattern])

            all_clauses = like_clauses + filter_clauses
            where_sql = " AND ".join(all_clauses) if all_clauses else ""
            params = like_params + filter_params
            return self._do_select(conn, where_sql, params, limit, offset, for_count)

        return self.db.execute_read(op)

    def _do_select(
        self,
        conn,
        where_sql: str,
        params: List,
        limit: Optional[int],
        offset: int,
        for_count: bool,
    ):
        if for_count:
            count_sql = "SELECT COUNT(*) FROM clipboard_items"
            if where_sql:
                count_sql += f" WHERE {where_sql}"
            return self._dao._scalar(conn, count_sql, tuple(params))

        sql = f"SELECT {ClipboardDAO._SELECT_FIELDS_NO_IMAGE} FROM clipboard_items"
        if where_sql:
            sql += f" WHERE {where_sql}"
        # Why 加 id DESC tiebreaker：touch_item 会改写 created_at，同一毫秒内两条
        # 并列时，纯 created_at 排序在翻页之间不稳定 —— 同一行可能出现在两页，
        # 另一行被挤掉，用户表现为"复制了却找不到"。
        sql += " ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]
        return self._dao._fetchall(conn, sql, tuple(params))

    # ReDoS 防护：限制正则长度、扫描单条文本长度并拒绝常见嵌套量词模式
    _MAX_REGEX_LEN = 200
    _MAX_REGEX_TEXT_LEN = 10_000
    _NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")

    @classmethod
    def _apply_regex_filter(
        cls, items: List[ClipboardItem], patterns: List[str]
    ) -> List[ClipboardItem]:
        """Python 层后置正则过滤。模式任一匹配即保留（AND 语义：每个模式都需命中）。"""
        if not patterns:
            return items
        compiled = []
        for p in patterns:
            if not p or len(p) > cls._MAX_REGEX_LEN:
                logger.warning("正则模式过长或为空，已跳过")
                return []
            if cls._NESTED_QUANTIFIER_RE.search(p):
                logger.warning("拒绝存在 ReDoS 风险的嵌套量词正则模式")
                return []
            try:
                compiled.append(re.compile(p))
            except re.error as exc:
                logger.warning("正则编译失败，跳过正则过滤: %s", exc)
                return items

        out: List[ClipboardItem] = []
        for it in items:
            # 只对文本条目做正则匹配；截断超长正文防止主线程回溯冻结
            text = (getattr(it, "text_content", None) or it.preview or "")[:cls._MAX_REGEX_TEXT_LEN]
            if all(r.search(text) for r in compiled):
                out.append(it)
        return out

    # ------------------------------------------------------------------
    # v3.4: tag 填充 & 时间轴 & 按 tag 列表
    # ------------------------------------------------------------------

    def _fill_tag_ids(self, items: List[ClipboardItem], conn=None) -> None:
        """给一批 item 回填 tag_ids 字段（分批查询 clipboard_tags，避免超 SQLite 参数上限与嵌套读事务）。"""
        if not items:
            return
        ids = [it.id for it in items if it.id is not None]
        if not ids:
            return

        mapping: Dict[int, List[str]] = {}
        chunk_size = 500

        def _query_on_conn(c):
            all_rows = []
            for start in range(0, len(ids), chunk_size):
                chunk = ids[start:start + chunk_size]
                placeholders = ",".join("?" * len(chunk))
                sql = (
                    f"SELECT item_id, tag_id FROM clipboard_tags WHERE item_id IN ({placeholders})"
                )
                try:
                    all_rows.extend(self._dao._fetchall(c, sql, tuple(chunk)))
                except Exception as exc:
                    logger.debug("读 clipboard_tags 失败（可能未迁移）: %s", exc)
                    return []
            return all_rows

        try:
            rows = _query_on_conn(conn) if conn is not None else self.db.execute_read(_query_on_conn)
        except Exception:
            return

        for row in rows:
            # 兼容 sqlite3.Row / dict
            try:
                item_id = row["item_id"]
                tag_id = row["tag_id"]
            except (KeyError, IndexError, TypeError):
                item_id = row[0]
                tag_id = row[1]
            mapping.setdefault(item_id, []).append(tag_id)

        for it in items:
            if it.id in mapping:
                it.tag_ids = mapping[it.id]

    def get_timeline(
        self,
        start_ts: int,
        end_ts: int,
        granularity: str = "day",
        space_id: Optional[str] = None,
    ) -> List[dict]:
        """按时间桶聚合统计。

        参数：
          - start_ts / end_ts: 毫秒时间戳，闭区间 [start_ts, end_ts]
          - granularity: "hour" 或 "day"
          - space_id: None = 个人空间；空串 = 所有空间；其他值 = 特定空间

        返回 [{bucket_start_ts, count, first_item_id, last_item_id}, ...]，
        按 bucket_start_ts ASC 排序。
        """
        if granularity not in ("hour", "day"):
            raise ValueError(f"granularity 必须是 hour|day，收到 {granularity!r}")

        # 双方言统一用 UTC 整数时间桶，彻底规避 MySQL PyMySQL '%Y' 格式化冲突与时区偏差
        bucket_ms = 3_600_000 if granularity == "hour" else 86_400_000
        if self._is_mysql:
            bucket_expr = f"FLOOR(created_at / {bucket_ms}) * {bucket_ms}"
        else:
            bucket_expr = f"CAST(created_at / {bucket_ms} AS INTEGER) * {bucket_ms}"

        where = ["created_at >= ?", "created_at <= ?"]
        params: List = [start_ts, end_ts]
        if space_id is None:
            where.append("(space_id IS NULL OR space_id = '')")
        elif space_id != "":
            where.append("space_id = ?")
            params.append(space_id)

        sql = (
            f"SELECT {bucket_expr} AS bucket, COUNT(*) AS cnt, "
            f"MIN(id) AS first_id, MAX(id) AS last_id "
            f"FROM clipboard_items "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY bucket ORDER BY bucket ASC"
        )

        def op(conn):
            return self._dao._fetchall(conn, sql, tuple(params))

        rows = self.db.execute_read(op)
        out: List[dict] = []
        for row in rows:
            try:
                bucket = row["bucket"]
                cnt = row["cnt"]
                first_id = row["first_id"]
                last_id = row["last_id"]
            except (KeyError, IndexError, TypeError):
                bucket, cnt, first_id, last_id = row[0], row[1], row[2], row[3]
            out.append(
                {
                    "bucket_start_ts": int(bucket) if bucket is not None else 0,
                    "count": int(cnt),
                    "first_item_id": first_id,
                    "last_item_id": last_id,
                }
            )
        return out

    def get_items_by_tag(
        self, tag_id: str, page: int = 1, page_size: int = 50
    ) -> List[ClipboardItem]:
        """按 tag_id 查询条目。"""
        eff_page = max(page, 1)
        offset = (eff_page - 1) * page_size
        sql = (
            f"SELECT {ClipboardDAO._SELECT_FIELDS_NO_IMAGE} FROM clipboard_items "
            f"WHERE id IN (SELECT item_id FROM clipboard_tags WHERE tag_id = ?) "
            f"ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        )

        def op(conn):
            return self._dao._fetchall(conn, sql, (tag_id, page_size, offset))

        rows = self.db.execute_read(op)
        items = [ClipboardItem.from_db_row(row) for row in rows]
        self._fill_tag_ids(items)
        return items
