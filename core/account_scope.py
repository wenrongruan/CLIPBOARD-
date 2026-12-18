"""账号作用域隔离与登出/切号清理工具。

职责：
- 维护 `app_meta` 中的当前云账号指纹（`cloud_account_scope_v1`）。
- 登出或切换到另一账号时，事务性清除旧账号的云端/团队数据：
  - `spaces` / `space_members` / `share_links`
  - 团队空间剪贴板条目与来自其他设备的云端个人条目，以及孤儿 `clipboard_tags`
  - 残留本机个人条目的 `cloud_id`，并写入 `cloud_sync_upload_floor_id` 防止旧会话历史自动上传到新账号
  - 全部云同步游标与重试队列（`cloud_last_sync_id`、`cloud_sync_cursor:*`、`cloud_sync_spaces`、
    `cloud_sync_image_retries`、`cloud_sync_permanently_skipped`、`files_last_change_id`）
  - `cloud_files` / `cloud_file_upload_parts` 索引及本地沙盒容器文件
- 同步重置 `SpaceService` 当前空间与 `EntitlementService` 缓存。
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Optional

from config import settings

logger = logging.getLogger(__name__)

ACCOUNT_SCOPE_META_KEY = "cloud_account_scope_v1"
UPLOAD_FLOOR_META_KEY = "cloud_sync_upload_floor_id"


def _normalize_scope(account_identifier: str) -> str:
    normalized = (account_identifier or "").strip().casefold()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _meta_columns(db) -> tuple[str, str]:
    is_mysql = bool(getattr(db, "is_mysql", False))
    return ("`key`", "`value`") if is_mysql else ("key", "value")


def _extract_scalar(row) -> Optional[str]:
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()), None)
    return row[0]


def clear_account_scoped_state(
    db,
    *,
    space_service: Any = None,
    file_repository: Any = None,
    entitlement_service: Any = None,
    clear_scope_marker: bool = True,
    new_scope: Optional[str] = None,
) -> None:
    """清除当前数据库与内存中的云账号作用域数据。"""
    if db is None:
        return

    key_col, value_col = _meta_columns(db)
    local_device_id = settings().device_id or ""
    stale_files: list[tuple[str, str]] = []

    def op(conn):
        # 1. 收集待删云端文件以供事务后清理沙盒缓存
        try:
            rows = db.fetch_all(conn, "SELECT content_sha256, local_path FROM cloud_files", ())
            for stale in rows:
                if isinstance(stale, dict):
                    stale_files.append(
                        (stale.get("content_sha256") or "", stale.get("local_path") or "")
                    )
                else:
                    stale_files.append((stale[0] or "", stale[1] or ""))
        except Exception as exc:
            logger.debug("读取 cloud_files 失败（跳过）: %s", exc)

        # 2. 清理文件/空间/分享表
        for table in ("cloud_file_upload_parts", "cloud_files", "space_members", "spaces", "share_links"):
            try:
                db.execute_write(conn, f"DELETE FROM {table}", ())
            except Exception as exc:
                logger.debug("清理表 %s 失败（可能未建表）: %s", table, exc)

        # 3. 清理团队空间条目与来自远端设备的云端条目；本机个人条目仅清除 cloud_id
        db.execute_write(
            conn,
            "DELETE FROM clipboard_items WHERE space_id IS NOT NULL AND space_id != ''",
            (),
        )
        if local_device_id:
            db.execute_write(
                conn,
                "DELETE FROM clipboard_items WHERE cloud_id IS NOT NULL AND device_id != ?",
                (local_device_id,),
            )
        else:
            db.execute_write(
                conn,
                "DELETE FROM clipboard_items WHERE cloud_id IS NOT NULL",
                (),
            )
        db.execute_write(
            conn,
            "UPDATE clipboard_items SET cloud_id = NULL WHERE cloud_id IS NOT NULL",
            (),
        )
        # 清理已删除条目残留的 clipboard_tags 孤儿记录
        try:
            db.execute_write(
                conn,
                "DELETE FROM clipboard_tags WHERE item_id NOT IN (SELECT id FROM clipboard_items)",
                (),
            )
        except Exception as exc:
            logger.debug("清理 clipboard_tags 孤儿记录失败: %s", exc)

        # 4. 记录本机剩余条目的最大 ID，阻止旧会话历史被自动上传到新账号
        max_row = db.fetch_one(conn, "SELECT COALESCE(MAX(id), 0) AS max_id FROM clipboard_items", ())
        floor_id = int(_extract_scalar(max_row) or 0)

        # 5. 清理全部云同步游标与重试队列
        meta_keys = (
            "cloud_last_sync_id",
            "cloud_sync_spaces",
            "cloud_sync_image_retries",
            "cloud_sync_permanently_skipped",
            "files_last_change_id",
            "cloud_files_account_scope_v1",
        )
        for mk in meta_keys:
            db.execute_write(conn, f"DELETE FROM app_meta WHERE {key_col} = ?", (mk,))
        for pattern in ("cloud_sync_cursor:%", "cloud_sync_image_retries:%"):
            db.execute_write(
                conn, f"DELETE FROM app_meta WHERE {key_col} LIKE ?", (pattern,),
            )

        # 写入 upload floor
        db.execute_write(
            conn,
            f"DELETE FROM app_meta WHERE {key_col} = ?",
            (UPLOAD_FLOOR_META_KEY,),
        )
        db.execute_write(
            conn,
            f"INSERT INTO app_meta ({key_col}, {value_col}) VALUES (?, ?)",
            (UPLOAD_FLOOR_META_KEY, str(floor_id)),
        )

        # 更新或清除账号作用域标记
        if clear_scope_marker and not new_scope:
            db.execute_write(
                conn,
                f"DELETE FROM app_meta WHERE {key_col} = ?",
                (ACCOUNT_SCOPE_META_KEY,),
            )
        elif new_scope:
            db.execute_write(
                conn,
                f"DELETE FROM app_meta WHERE {key_col} = ?",
                (ACCOUNT_SCOPE_META_KEY,),
            )
            db.execute_write(
                conn,
                f"INSERT INTO app_meta ({key_col}, {value_col}) VALUES (?, ?)",
                (ACCOUNT_SCOPE_META_KEY, new_scope),
            )

    try:
        db.execute_with_retry(op)
    except Exception as exc:
        logger.warning("清理云账号作用域数据失败: %s", exc, exc_info=True)

    # 6. 清理磁盘沙盒缓存
    if stale_files:
        try:
            from core.file_storage import remove_from_container
            for sha, local_path in stale_files:
                remove_from_container(sha, local_path)
        except Exception as exc:
            logger.debug("清理云文件沙盒缓存失败: %s", exc)

    # 7. 重置内存中的服务状态
    if space_service is not None:
        try:
            space_service.set_current_space(None)
        except Exception:
            pass
    if entitlement_service is not None:
        try:
            entitlement_service.invalidate()
        except Exception:
            pass


def bind_account_scope(
    db,
    account_identifier: str,
    *,
    space_service: Any = None,
    file_repository: Any = None,
    entitlement_service: Any = None,
) -> bool:
    """将本地库绑定到指定云账号；若检测到账号切换则先清理旧账号数据。

    返回 True 表示发生了跨账号切换并触发了清理。
    """
    scope = _normalize_scope(account_identifier)
    if db is None or not scope:
        return False

    key_col, value_col = _meta_columns(db)

    def read_scope(conn):
        row = db.fetch_one(
            conn,
            f"SELECT {value_col} FROM app_meta WHERE {key_col} = ?",
            (ACCOUNT_SCOPE_META_KEY,),
        )
        return _extract_scalar(row)

    current = db.execute_read(read_scope)
    if current == scope:
        return False

    if current:
        logger.info("检测到云账号切换，正在清理上一账号本地作用域数据")
        clear_account_scoped_state(
            db,
            space_service=space_service,
            file_repository=file_repository,
            entitlement_service=entitlement_service,
            clear_scope_marker=False,
            new_scope=scope,
        )
        if file_repository is not None and hasattr(file_repository, "bind_account"):
            try:
                file_repository.bind_account(account_identifier)
            except Exception:
                pass
        return True

    # 首次记录账号作用域：保留本机历史，仅写入标记
    def write_scope(conn):
        db.execute_write(
            conn,
            f"DELETE FROM app_meta WHERE {key_col} = ?",
            (ACCOUNT_SCOPE_META_KEY,),
        )
        db.execute_write(
            conn,
            f"INSERT INTO app_meta ({key_col}, {value_col}) VALUES (?, ?)",
            (ACCOUNT_SCOPE_META_KEY, scope),
        )

    db.execute_with_retry(write_scope)
    return False
