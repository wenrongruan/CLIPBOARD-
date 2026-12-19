"""云端同步服务:通过 REST API 与云端服务器双向同步剪贴板数据。"""

import json
import logging
import platform
import time
from contextlib import nullcontext
from collections import deque
from enum import Enum
from typing import Optional

from PySide6.QtCore import QObject, Signal, QTimer, QThread, Slot, QMetaObject, Qt

from .models import ClipboardItem, TextClipboardItem, ImageClipboardItem, ContentType
from .repository import ClipboardRepository
from .account_scope import ACCOUNT_SCOPE_META_KEY, UPLOAD_FLOOR_META_KEY
from .cloud_api import CloudAPIClient, CloudAPIError
from config import settings, SYNC_INTERVAL_MS

logger = logging.getLogger(__name__)


class CloudSyncState(Enum):
    STOPPED = "stopped"
    RUNNING = "running"
    AUTH_FAILED = "auth_failed"


class _SyncWorker(QObject):
    """在工作线程中执行同步 HTTP 请求，避免阻塞主线程"""
    # space_id=None 表示个人空间；带 str 才是团队空间。
    # 信号携带 space_key (None 或 str) 便于主线程按空间分别维护游标。
    metadata_changed = Signal()
    pull_done = Signal(object, list, int)   # (space_key, new_items, max_server_id)
    pull_backlog = Signal(object, int)     # (space_key, cursor): 下一页可立即拉取
    images_recovered = Signal(object, list)  # 重试补齐图片，独立于分页游标
    image_retry_done = Signal()
    pull_error = Signal(object, str, int)   # (space_key, message, status_code)
    push_done = Signal(object, int)         # (space_key, uploaded_count)
    push_error = Signal(object, str, int, list)  # (space_key, message, status_code, failed_batch)
    # (space_key, [content_hash, ...])：服务端已收下但没回 id，无法确认 cloud_id 的条目。
    # 主线程据此把它们加入"放弃重试"集合，避免每 10 秒重传同一批。
    push_unconfirmed = Signal(object, list)
    quota_warning = Signal(int, int)
    device_registered = Signal()    # 设备注册成功
    spaces_pulled = Signal(list)    # list_spaces 成功后发射 [dict, ...]

    # 保留旧的永久跳过集合，只用于无法解析的元数据；图片不再永久跳过。
    _META_SKIP_KEY = "cloud_sync_permanently_skipped"
    _META_IMAGE_RETRIES_KEY = "cloud_sync_image_retries"
    _IMAGE_RETRY_BASE_SEC = 5.0
    _IMAGE_RETRY_MAX_SEC = 300.0
    _IMAGE_PAGE_BUDGET_SEC = 2.0

    def __init__(self, cloud_api: CloudAPIClient, repository: ClipboardRepository):
        super().__init__()
        self.cloud_api = cloud_api
        self.repository = repository
        self._scope = repository.get_meta_strict(ACCOUNT_SCOPE_META_KEY)
        self._bound_after = {}
        self._session = getattr(cloud_api, "session_generation", None)
        s = settings()
        self._device_id = s.device_id
        self._device_name = s.device_name

        # server_id → 累计失败次数。计数 >= _MAX_IMAGE_RETRY 即视为永久放弃；
        # 单一事实来源避免"counter + set"双状态。惰性加载，首次查询才读 DB。
        self._skip_counter: dict[int, int] = {}
        self._skip_counter_loaded: bool = False
        self._skip_counter_dirty: bool = False
        self._image_retries: dict[tuple, dict] = {}
        self._image_retries_loaded = False
        self._image_retry_shard: dict[tuple, int] = {}
        self._image_retry_shard_sizes: dict[int, int] = {0: 0}
        self._image_retry_dirty_shards: set[int] = set()

    def _session_guard(self):
        if isinstance(self.cloud_api, CloudAPIClient):
            return self.cloud_api.pin_session(self._session)
        return nullcontext()

    def upload_floor(self):
        """所有上传入口共享，无法确认边界时中止本次同步。"""
        if (self.repository.get_meta_strict(ACCOUNT_SCOPE_META_KEY) != self._scope
                or getattr(self.cloud_api, "session_generation", None) != self._session):
            raise CloudAPIError("账号已切换，旧同步任务已取消", 401)
        raw = self.repository.get_meta_strict(UPLOAD_FLOOR_META_KEY)
        if raw is None and not self._scope:
            if isinstance(self.cloud_api, CloudAPIClient) and self.cloud_api.user_id:
                raise ValueError("请先绑定云账号")
            return 0
        if raw is None or int(raw) < 0:
            raise ValueError("缺少有效的同步边界")
        return int(raw)

    @Slot(object, int)
    def do_pull(self, space_key, last_sync_id: int):
        """从云端拉取新记录（在工作线程中执行）

        space_key: None 表示个人空间；str 表示团队空间 id，用于过滤 /clipboard/sync
        并在信号回传时区分落库到哪条游标。
        """
        try:
            self.upload_floor()
            self._ensure_image_retries_loaded()
            snapshot = {}
            if isinstance(self.cloud_api, CloudAPIClient) and isinstance(self.repository, ClipboardRepository):
                snapshot = self.repository.cloud_bound_page(space_key, self._bound_after.get(space_key, 0))
            with self._session_guard():
                data = self.cloud_api.sync(
                    since_id=last_sync_id, device_id=self._device_id,
                    space_id=space_key if space_key else None,
                    **({"known_ids": tuple(snapshot)} if snapshot else {}),
                )
            self.upload_floor()
            items_data = data.get("items", [])
            if not isinstance(items_data, list) or any(
                not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                or (row.get("space_id", space_key) or None) != space_key
                for row in items_data
            ):
                raise CloudAPIError("云端返回的记录标识或空间无效")

            for row in items_data:
                if row.get("content_type") in ("TEXT", "IMAGE"):
                    row["content_type"] = row["content_type"].lower()

            changed = False
            if snapshot:
                pending = []
                changed = self.repository.reconcile_cloud_state(snapshot, data.get("known_states"), pending)
                # 旧服务器只有翻转接口，不能盲重试。仅完整状态响应才允许补发明确目标。
                for local_id, cid, desired, remote in pending[:8]:
                    self.upload_floor()
                    current = self.repository.get_item_by_id(local_id)
                    if not current or current.cloud_id != cid or current.is_starred != desired:
                        continue
                    if remote != desired:
                        with self._session_guard():
                            if not self.cloud_api.toggle_star(cid, desired=desired):
                                break
                    self.repository.confirm_cloud_star(local_id, cid, desired)
                self._bound_after[space_key] = max(snapshot) if len(snapshot) == 64 else 0
            else:
                self._bound_after[space_key] = 0

            # 先按空间去重，并检查真实二进制；空图片占位仍需补拉。
            existing_map = self.repository.get_existing_hashes(
                [row.get("content_hash", "") for row in items_data],
                space_id=space_key, space_scoped=True,
            )
            complete_image_hashes = self.repository.get_image_hashes_with_data(
                [row.get("content_hash", "") for row in items_data
                 if row.get("content_type") == "image"], space_id=space_key,
            )

            parsed_items, skipped_server_ids, deferred_server_ids = self._parse_page(
                space_key, items_data, existing_map, complete_image_hashes,
            )
            self.upload_floor()
            new_items, cloud_id_pairs, max_server_id = self._store_page(
                space_key, parsed_items, existing_map, complete_image_hashes,
                max([last_sync_id] + deferred_server_ids),
            )

            # 若存在跳过的条目，游标只能推进到最小跳过 id - 1（避免越过重试目标）
            # 但若该条目已被标记为“永久放弃”（超过重试次数），则允许越过
            min_retryable_skip = min(
                (sid for sid in skipped_server_ids if not self._is_permanently_skipped(sid)),
                default=None,
            )
            if min_retryable_skip is not None:
                max_server_id = min(max_server_id, min_retryable_skip - 1)
                if max_server_id < last_sync_id:
                    max_server_id = last_sync_id

            self.repository.set_cloud_ids_bulk(cloud_id_pairs)
            # 必须先落盘重试目标，再允许分页游标越过它们；重启后仍能补拉。
            self._persist_image_retries()
            # 本批若有新增永久放弃项，统一落盘一次（避免批内多次写 app_meta）
            if self._skip_counter_dirty:
                self._save_skip_counter()
                self._skip_counter_dirty = False
            if changed:
                self.metadata_changed.emit()
            self.pull_done.emit(space_key, new_items, max_server_id)
            # 图片已经独立安排补拉；只有无法解析的记录仍需限制分页游标。
            if (data.get("has_more") and items_data
                    and min_retryable_skip is None and max_server_id > last_sync_id):
                self.pull_backlog.emit(space_key, max_server_id)

        except CloudAPIError as e:
            self.pull_error.emit(space_key, str(e), e.status_code)
        except Exception as e:
            logger.error(f"云端同步检查失败 (space={space_key}): {e}")
            self.pull_error.emit(space_key, str(e), 0)

    def _parse_page(self, space_key, items_data, existing_map, complete_image_hashes):
        """解析一页服务端条目，返回 (parsed_items, skipped_server_ids, deferred_server_ids)。"""
        # 第一遍：解析所有条目，收集 content_hash
        # parsed_items 三元组：(server_id, item, tag_names) —— tag_names 由 _store_page
        # 在 item 落库拿到本地 id 后调 apply_tag_names 写入，不在 _server_item_to_local 里做。
        parsed_items = []
        skipped_server_ids = []
        deferred_server_ids = []
        image_deadline = time.monotonic() + self._IMAGE_PAGE_BUDGET_SEC
        for item_data in items_data:
            server_id = item_data.get("id", 0)
            existing = existing_map.get(item_data.get("content_hash", ""))
            is_image = item_data.get("content_type") == "image"
            has_local_image = item_data.get("content_hash", "") in complete_image_hashes
            retry_key = (space_key, server_id)
            if is_image and existing and existing.cloud_id and existing.cloud_id != server_id:
                # 本地只能表示同空间同 hash 的一条记录，保留既有绑定。
                deferred_server_ids.append(server_id)
                continue
            waiting_for_upload = is_image and item_data.get("has_image") is False
            already_deferred = is_image and retry_key in self._image_retries and not has_local_image
            # 大批历史图片逐张下载会卡住整页和后续的新记录。已发出的请求
            # 仍正常完成，其余图片交给独立队列，优先让增量同步追上最新页。
            defer_download = (is_image and not has_local_image
                              and time.monotonic() >= image_deadline)
            if waiting_for_upload or already_deferred or defer_download:
                item = None
            else:
                item = self._server_item_to_local(
                    item_data, space_key, download_image=not has_local_image,
                )
            if item is None:
                if is_image and server_id and item_data.get("content_hash"):
                    self._queue_unavailable_image(
                        space_key, item_data, existing,
                        attempted=not (waiting_for_upload or already_deferred or defer_download),
                        repair_local=waiting_for_upload and has_local_image,
                    )
                    deferred_server_ids.append(server_id)
                    continue
                logger.warning(f"跳过服务端条目 id={server_id}（解析失败，下次同步将重试）")
                # 记录跳过的 server_id，用于限制 max_server_id 不越过它
                if server_id:
                    skipped_server_ids.append(server_id)
                # 多次失败后登记到永久跳过集合，避免无限阻塞同步游标
                self._register_skip(server_id)
                continue
            parsed_items.append((server_id, item, self._tag_names(item_data)))
        return parsed_items, skipped_server_ids, deferred_server_ids

    def _queue_unavailable_image(
        self, space_key, item_data: dict, existing, *, attempted: bool, repair_local: bool,
    ):
        """下载失败与尚未上传的图片进入持久重试队列，不阻塞后续分页。

        repair_local: 服务端还在等上传，而本地已有完整原图。
        """
        self._defer_image(
            space_key, item_data, attempted=attempted,
            local_id=existing.id if existing else None,
        )
        if not repair_local:
            return
        if existing.cloud_id:
            # 修复旧版本曾错误确认的标记，确保完整本地图还能补传。
            self.repository.clear_cloud_id(existing.id)
            existing.cloud_id = None
        if existing.id:
            self.repository.update_cloud_sync_metadata(
                existing.id, is_starred=bool(item_data.get("is_starred", False)),
            )
            self._apply_cloud_tags(existing.id, space_key, self._tag_names(item_data))

    def _store_page(
        self, space_key, parsed_items, existing_map, complete_image_hashes, max_server_id: int,
    ):
        """把解析好的条目落库，返回 (new_items, cloud_id_pairs, max_server_id)。"""
        new_items = []
        cloud_id_pairs = []
        # 服务端历史数据可能在同一团队空间保存了不同作者的同 hash
        # 条目。本地当前仅能表示 (space_id, hash) 一条，不能让后一条
        # server_id 覆盖前一条，否则删除时会删错云端记录。
        seen_server_ids = {
            h: existing.cloud_id for h, existing in existing_map.items()
            if existing.cloud_id
        }

        for server_id, item, tag_names in parsed_items:
            prior_server_id = seen_server_ids.get(item.content_hash)
            if prior_server_id and server_id and prior_server_id != server_id:
                logger.warning(
                    "同空间同 hash 的云端记录冲突，保留原 cloud_id: "
                    "space=%s id=%s conflicting_id=%s",
                    space_key, prior_server_id, server_id,
                )
                max_server_id = max(max_server_id, server_id)
                continue
            # 记录来源 space：服务端会在 item 中回填 space_id（None=个人）。
            # 以服务端值为准；fallback 到当前同步的 space_key 保持一致性。
            existing = existing_map.get(item.content_hash)
            local_item_id: Optional[int] = None
            if existing is None:
                item_id = self.repository.add_item(item)
                item.id = item_id
                new_items.append(item)
                existing_map[item.content_hash] = item
                if server_id and item_id:
                    cloud_id_pairs.append((item_id, server_id))
                local_item_id = item_id
            elif existing.id:
                if self._merge_into_existing(
                    item, existing, server_id,
                    has_local_image=item.content_hash in complete_image_hashes,
                ):
                    new_items.append(item)
                local_item_id = existing.id

            # v3.5：合并云端标签到本地（add-only 语义，删除不同步以避免误删）。
            # apply_tag_names 内部 INSERT OR IGNORE，幂等。本地缺失的 tag_definitions
            # 会在 (space_id, name) 上自动 create。
            self._apply_cloud_tags(local_item_id, item.space_id, tag_names)

            if server_id > max_server_id:
                max_server_id = server_id
            if server_id:
                seen_server_ids[item.content_hash] = server_id
                self._remove_image_retry(space_key, server_id)
        return new_items, cloud_id_pairs, max_server_id

    def _merge_into_existing(
        self, item: ClipboardItem, existing: ClipboardItem, server_id, *, has_local_image: bool,
    ) -> bool:
        """把云端条目合并进已有本地记录；返回 True 表示补齐了图片，需要通知 UI。"""
        restored = False
        if isinstance(item, ImageClipboardItem) and item.image_data and not has_local_image:
            if not self.repository.restore_cloud_image(
                existing.id, item.image_data, item.image_thumbnail, server_id,
            ):
                raise RuntimeError("无法修复本地云端图片")
            item.id = existing.id
            restored = True
        merged_starred = bool(existing.is_starred) or bool(item.is_starred)
        needs_cloud_id = bool(server_id and existing.cloud_id != server_id)
        needs_star_merge = bool(existing.is_starred != merged_starred)
        if needs_cloud_id or needs_star_merge:
            self.repository.update_cloud_sync_metadata(
                existing.id,
                cloud_id=server_id if needs_cloud_id else None,
                is_starred=merged_starred if needs_star_merge else None,
            )
        return restored

    def _prepare_upload_batch(self, batch):
        """重复复制事件可能只带缩略图，上传前在工作线程补读原图。"""
        floor = self.upload_floor()
        ready, seen = [], set()
        for item in batch:
            # 重试、重复复制、用户删除和收藏任务可能与入队时状态不同。
            if not item.id or item.id <= floor or item.id in seen:
                continue
            current = self.repository.get_for_upload(item.id)
            if (current is None or current.cloud_id is not None
                    or current.content_hash != item.content_hash
                    or (current.space_id or None) != (item.space_id or None)):
                continue
            if isinstance(current, ImageClipboardItem) and not current.image_data:
                continue
            seen.add(item.id)
            ready.append(current)
        return ready

    def _build_upload_payload(self, items: list, space_key) -> list:
        """转换为上传格式。调用方已按同一 space 分组。"""
        payload = []
        for item in items:
            item_dict = {
                "content_type": item.content_type.value,
                "text_content": item.text_content if isinstance(item, TextClipboardItem) else None,
                "content_hash": item.content_hash,
                "preview": item.preview or "",
                "device_id": item.device_id,
                "device_name": item.device_name,
                "created_at": item.created_at,
                "is_starred": item.is_starred,
            }
            # v3.4：携带 space/来源 App/窗口标题。
            # space_id 以 item 自身为准，没带就用分组键兜底；个人空间不发该字段。
            space_id = getattr(item, "space_id", None) or space_key
            if space_id:
                item_dict["space_id"] = space_id
            # 空字符串不发，减少 payload（服务端 coalesce 为 NULL）
            src_app = getattr(item, "source_app", "") or ""
            if src_app:
                item_dict["source_app"] = src_app
            src_title = getattr(item, "source_title", "") or ""
            if src_title:
                item_dict["source_title"] = src_title
            # v3.5：标签云同步。以 name 列表传输，服务端按 (space_id, name) upsert tag_definitions。
            # 没有 item.id（未落库）的条目不带 tags；空列表不发，减小 payload。
            if item.id:
                try:
                    tag_names = self.repository.tag_service.list_names_for_item(item.id)
                except Exception as exc:
                    logger.debug("读取 item %s 标签失败，跳过 tags 同步: %s", item.id, exc)
                    tag_names = []
                if tag_names:
                    item_dict["tags"] = tag_names
            payload.append(item_dict)
        return payload

    def _push_metadata(self, items: list, space_key) -> tuple:
        """上传一组条目的元数据，返回 ({content_hash: server_id}, 已回填的文本 id 对)。"""
        payload = self._build_upload_payload(items, space_key)
        self.upload_floor()
        with self._session_guard():
            server_items = self.cloud_api.upload_items(payload)
        self.upload_floor()
        requested = {item.content_hash: item.content_type.value for item in items}
        stored_images, owners = set(), {}
        hash_to_server_id = {}
        conflicts = set()
        for si in server_items or []:
            if not isinstance(si, dict):
                continue
            h = si.get("content_hash", "")
            sid = si.get("id")
            response_space = si.get("space_id", space_key) or None
            if (isinstance(h, str) and h and h in requested and response_space == space_key
                    and str(si.get("content_type", requested[h])).lower() == requested[h]
                    and type(sid) is int and sid > 0):
                if sid in owners and owners[sid] != h:
                    conflicts.update((owners[sid], h))
                owners[sid] = h
                if si.get("has_image") is True and si.get("content_type") in ("image", "IMAGE"):
                    stored_images.add(h)
                if h in hash_to_server_id and hash_to_server_id[h] != sid:
                    conflicts.add(h)
                hash_to_server_id[h] = sid
        for h in conflicts:
            hash_to_server_id.pop(h, None)

        text_pairs = [
            (item.id, hash_to_server_id[item.content_hash])
            for item in items
            if isinstance(item, TextClipboardItem) and item.id
            and item.content_hash in hash_to_server_id
        ]
        # 先回填文本条目 cloud_id，避免后续单张图片上传失败导致已成功的文本条目整批重传
        if text_pairs:
            self.repository.set_cloud_ids_bulk(text_pairs)
        return hash_to_server_id, text_pairs, stored_images

    def _push_images(self, items: list, hash_to_server_id: dict, stored_images) -> tuple:
        """上传图片正文，返回 (已确认的 id 对, [(失败条目, 异常), ...])。

        图片条目必须先上传图片成功再回填 cloud_id，避免失败后永久漏传图片。
        """
        confirmed_pairs = []
        failures = []
        for item in items:
            if not isinstance(item, ImageClipboardItem):
                continue
            server_id = hash_to_server_id.get(item.content_hash)
            if not server_id:
                continue
            try:
                if item.id <= self.upload_floor():
                    continue
                if item.content_hash not in stored_images:
                    self._upload_image_for_item(item, server_id)
                self.upload_floor()
                if item.id:
                    confirmed_pairs.append((item.id, server_id))
            except Exception as exc:
                failures.append((item, exc))
        if confirmed_pairs:
            self.upload_floor()
            self.repository.set_cloud_ids_bulk(confirmed_pairs)
        return confirmed_pairs, failures

    @Slot(object, list)
    def do_push(self, space_key, batch: list):
        """将本地条目推送到云端（在工作线程中执行）

        batch 内的条目已按同一 space 分组，space_key 会作为 item.space_id 透传。
        """
        try:
            batch = [i for i in self._prepare_upload_batch(batch) if (i.space_id or None) == space_key]
            if not batch:
                self.push_done.emit(space_key, 0)
                return
            hash_to_server_id, text_pairs, stored = self._push_metadata(batch, space_key)
            image_pairs, failures = self._push_images(batch, hash_to_server_id, stored)
            if failures:
                last_error = failures[-1][1]
                self.push_error.emit(
                    space_key,
                    str(last_error or "图片上传失败"),
                    getattr(last_error, "status_code", 0),
                    [item for item, _exc in failures],
                )
                return

            # Why 不能用 len(server_items) 或 len(batch)：没拿到 id 的条目本地 cloud_id
            # 仍是 NULL，下一轮扫描会把同一批再捞回来；把它算作"上传成功"就是谎报。
            # 只有拿到 id 并成功回填的条目才算真正推送成功。
            #
            # 服务端去重时应返回已有条目的 id。对未返回 id 的条目限制重试次数，避免无限重传。
            uploaded_count = len(text_pairs) + len(image_pairs)
            confirmed = {item.content_hash for item in batch if item.content_hash in hash_to_server_id}
            unconfirmed = [
                item.content_hash
                for item in batch
                if item.content_hash and item.content_hash not in confirmed
            ]
            if unconfirmed:
                logger.warning(
                    f"云端推送：{len(unconfirmed)} 条未返回 server id（可能命中服务端去重），"
                    f"本地 cloud_id 无法回填 (space={space_key})"
                )
                self.push_unconfirmed.emit(space_key, unconfirmed)
            self.push_done.emit(space_key, uploaded_count)

        except CloudAPIError as e:
            self.push_error.emit(space_key, str(e), e.status_code, batch)
        except Exception as e:
            logger.error(f"云端推送异常 (space={space_key}): {e}")
            self.push_error.emit(space_key, str(e), 0, batch)

    @Slot()
    def do_list_spaces(self):
        """拉取参与的 space 列表（在工作线程中执行）。
        失败时不发射空列表，保留离线持久化已知空间列表。"""
        try:
            spaces = self.cloud_api.list_spaces()
            if isinstance(spaces, list):
                self.spaces_pulled.emit(spaces)
        except CloudAPIError as e:
            logger.info(f"list_spaces 失败（保留本地已知空间列表）: {e}")
        except Exception as e:
            logger.warning(f"list_spaces 异常（保留本地已知空间列表）: {e}")

    @Slot()
    def _do_register_device(self):
        """在工作线程中注册设备"""
        try:
            success = self.cloud_api.register_device(
                device_id=self._device_id,
                device_name=self._device_name,
                platform=platform.system(),
            )
            if success:
                logger.info(f"设备已注册: {self._device_name}")
                self.device_registered.emit()
        except CloudAPIError as e:
            logger.warning(f"设备注册失败: {e}")

    @Slot()
    def do_check_quota(self):
        """检查配额（在工作线程中执行）"""
        try:
            sub = self.cloud_api.get_subscription()
            if not isinstance(sub, dict):
                return
            try:
                current = int(sub.get("used_records", 0) or 0)
                max_count = int(sub.get("max_records", 30) or 0)
            except (TypeError, ValueError):
                return
            if max_count > 0 and current >= max_count * 0.8:
                self.quota_warning.emit(current, max_count)
        except CloudAPIError as e:
            logger.debug(f"配额检查失败: {e}")

    # 仅无效元数据采用次数上限；图片下载失败使用独立的持久退避队列。
    _MAX_IMAGE_RETRY = 5
    # 队列按片存放，每片一个 app_meta 键：图片多的账号可能积压上万张，每补完一张都重写
    # 整个队列代价太大，MySQL 的 TEXT 列（64KB）也放不下。队列不设上限：分页游标已越过
    # 这些图片，丢弃就再也补不回来。
    _IMAGE_RETRY_SHARD_SIZE = 50

    def _ensure_image_retries_loaded(self):
        if self._image_retries_loaded:
            return
        # 先读完再改内存：中途读库失败会在下次从头加载，不能留下半份队列。
        # 分片按序号连续写入，读到第一个不存在的就是末尾；首片最后写，缺失时后面仍可能有。
        raws = [self.repository.get_meta_strict(self._image_retry_shard_key(0), None)]
        while (raw := self.repository.get_meta_strict(
                self._image_retry_shard_key(len(raws)), None)) is not None:
            raws.append(raw)
        overflow = []
        for shard, raw in enumerate(raws):
            for entry in self._parse_image_retries(raw, shard):
                key = (entry.get("space_id") or None, int(entry["item"]["id"]))
                if key in self._image_retries:
                    # 上次在片间搬移条目时中途退出，留下了重复。
                    self._image_retry_dirty_shards.add(shard)
                elif self._image_retry_shard_sizes.get(shard, 0) < self._IMAGE_RETRY_SHARD_SIZE:
                    self._image_retries[key] = entry
                    self._assign_image_retry_shard(key, shard)
                else:
                    # 旧版把整个队列存在首片里，超出的部分搬到后面的分片。
                    self._image_retries[key] = entry
                    self._image_retry_dirty_shards.add(shard)
                    overflow.append(key)
            self._image_retry_shard_sizes.setdefault(shard, 0)
        for key in overflow:
            self._mark_image_retry_dirty(key)
        self._image_retries_loaded = True
        self._persist_image_retries()

    def _image_retry_shard_key(self, shard: int) -> str:
        return f"{self._META_IMAGE_RETRIES_KEY}:{shard}" if shard else self._META_IMAGE_RETRIES_KEY

    def _parse_image_retries(self, raw, shard: int) -> list:
        """解析一个分片，丢弃无效记录；有丢弃时把分片标脏以便重写。"""
        try:
            entries = json.loads(raw or "[]")
        except (TypeError, ValueError) as exc:
            logger.warning(f"云端图片重试队列 JSON 损坏，已重置: {exc}")
            entries = []
        if not isinstance(entries, list):
            logger.warning("云端图片重试队列格式异常，已重置")
            entries = []
        now = time.time()
        valid = []
        for entry in entries:
            data = (entry.get("item") or {}) if isinstance(entry, dict) else {}
            try:
                server_id = int(data.get("id") or 0)
            except (TypeError, ValueError):
                server_id = 0
            if not server_id or not data.get("content_hash") or data.get("content_type") != "image":
                self._image_retry_dirty_shards.add(shard)
                continue
            # 分页游标已越过这些记录，重启时必须保留，重试间隔由退避上限控制。
            entry["attempts"] = max(0, int(entry.get("attempts") or 0))
            entry["next_attempt_at"] = min(
                float(entry.get("next_attempt_at") or now), now + self._IMAGE_RETRY_MAX_SEC,
            )
            valid.append(entry)
        return valid

    def _assign_image_retry_shard(self, key, shard: int):
        self._image_retry_shard[key] = shard
        self._image_retry_shard_sizes[shard] = self._image_retry_shard_sizes.get(shard, 0) + 1

    def _mark_image_retry_dirty(self, key):
        """标记条目所在分片待落盘；新条目放进第一个有空位的分片。"""
        shard = self._image_retry_shard.get(key)
        if shard is None:
            sizes = self._image_retry_shard_sizes
            shard = next(
                (n for n in range(len(sizes)) if sizes[n] < self._IMAGE_RETRY_SHARD_SIZE),
                len(sizes),
            )
            self._assign_image_retry_shard(key, shard)
        self._image_retry_dirty_shards.add(shard)

    def has_image_retries(self) -> bool:
        """供主线程决定要不要唤醒 worker；只读两个引用，不遍历队列，因此无需加锁。

        队列尚未从数据库加载时必须返回 True，否则重启后遗留的图片无人补拉。
        """
        return not self._image_retries_loaded or bool(self._image_retries)

    def _defer_image(self, space_key, data: dict, *, attempted: bool, local_id=None):
        # 签名链接会过期，重试时重新取链接；持久队列只保存必要元数据。
        fields = (
            "id", "content_type", "content_hash", "preview", "device_id", "device_name",
            "created_at", "is_starred", "space_id", "source_app", "source_title", "tags", "has_image",
        )
        metadata = {key: data[key] for key in fields if key in data}
        key = (space_key, data["id"])
        if key in self._image_retries:
            entry = self._image_retries[key]
            if entry["item"] != metadata:
                entry["item"] = metadata
                self._mark_image_retry_dirty(key)
            if local_id and not entry.get("local_id"):
                entry["local_id"] = local_id
                self._mark_image_retry_dirty(key)
            return
        self._image_retries[key] = {
            "space_id": space_key, "item": metadata, "attempts": int(attempted),
            "next_attempt_at": time.time() + self._IMAGE_RETRY_BASE_SEC,
            "local_id": local_id,
        }
        self._mark_image_retry_dirty(key)

    def _remove_image_retry(self, space_key, server_id):
        key = (space_key, server_id)
        if self._image_retries.pop(key, None) is not None:
            shard = self._image_retry_shard.pop(key)
            self._image_retry_shard_sizes[shard] -= 1
            self._image_retry_dirty_shards.add(shard)

    def _persist_image_retries(self):
        if not self._image_retry_dirty_shards:
            return
        pending = {shard: [] for shard in self._image_retry_dirty_shards}
        for key, entry in self._image_retries.items():
            shard = self._image_retry_shard[key]
            if shard in pending:
                pending[shard].append(entry)
        # 升序写入保证序号不出现空洞；首片最后写，这样把条目从首片搬走的途中退出
        # 只会留下重复，不会丢失。
        for shard in sorted(pending, key=lambda n: (n == 0, n)):
            self.repository.set_meta_strict(
                self._image_retry_shard_key(shard),
                json.dumps(pending[shard], ensure_ascii=False),
            )
            self._image_retry_dirty_shards.discard(shard)

    def _postpone_image_retry(self, key, entry):
        entry["attempts"] += 1
        delay = min(
            self._IMAGE_RETRY_BASE_SEC * 2 ** min(entry["attempts"] - 1, 6),
            self._IMAGE_RETRY_MAX_SEC,
        )
        entry["next_attempt_at"] = time.time() + delay
        self._mark_image_retry_dirty(key)
        self._persist_image_retries()

    @staticmethod
    def _tag_names(data: dict) -> list:
        return [str(tag) for tag in (data.get("tags") or []) if tag]

    def _apply_cloud_tags(self, item_id, space_key, tag_names):
        if not item_id or not tag_names:
            return
        try:
            self.repository.tag_service.apply_tag_names(item_id, space_key or "", tag_names)
        except Exception as exc:
            logger.warning("为 item %s 合并云端标签失败: %s", item_id, type(exc).__name__)

    @Slot()
    def do_retry_images(self):
        """每个任务最多补拉一张到期图片；失败退避，成功后通知 UI。"""
        active_key = None
        entry = None
        try:
            self.upload_floor()
            self._ensure_image_retries_loaded()
            now = time.time()
            due = [(key, entry) for key, entry in self._image_retries.items()
                   if entry["next_attempt_at"] <= now]
            if not due:
                return
            # 先处理尚未尝试过的新图，避免长时间不可用的旧链接占满补拉机会。
            (space_key, server_id), entry = min(due, key=lambda pair: (
                pair[1]["attempts"] > 0,
                -pair[0][1] if not pair[1]["attempts"] else pair[1]["next_attempt_at"],
            ))
            active_key = (space_key, server_id)
            metadata = dict(entry["item"])
            content_hash = metadata["content_hash"]
            local_id = entry.get("local_id")
            if local_id:
                existing = self.repository.get_item_by_id(local_id)
                if (existing is None or existing.content_hash != content_hash
                        or (existing.space_id or None) != space_key):
                    # 等待补拉期间用户已经删除/编辑了旧记录，不能重新创建它。
                    self._remove_image_retry(space_key, server_id)
                    self._persist_image_retries()
                    return
            else:
                existing = self.repository.get_existing_hashes(
                    [content_hash], space_id=space_key, space_scoped=True,
                ).get(content_hash)
            if existing and existing.cloud_id and existing.cloud_id != server_id:
                self._remove_image_retry(space_key, server_id)
                self._persist_image_retries()
                return

            # has_image 是旧快照；上传可能已完成，下载接口会校验最新状态。
            metadata.pop("has_image", None)
            metadata.pop("image_url", None)
            item = self._server_item_to_local(metadata, space_key)
            if item is None:
                self._postpone_image_retry(active_key, entry)
                return

            if existing and existing.id:
                complete = content_hash in self.repository.get_image_hashes_with_data(
                    [content_hash], space_id=space_key,
                )
                item.id = existing.id
                if not complete and not self.repository.restore_cloud_image(
                    existing.id, item.image_data, item.image_thumbnail, server_id,
                ):
                    raise RuntimeError("无法补齐本地云端图片")
                # 队列中的收藏状态可能已过期，保留等待期间用户的最新修改。
                self.repository.update_cloud_sync_metadata(existing.id, cloud_id=server_id)
                item.is_starred = existing.is_starred
            else:
                item.id = self.repository.add_item(item)
                if not item.id:
                    raise RuntimeError("无法保存补拉的云端图片")
                self.repository.set_cloud_ids_bulk([(item.id, server_id)])
            item.cloud_id = server_id
            self._apply_cloud_tags(item.id, item.space_id, self._tag_names(metadata))
            self._remove_image_retry(space_key, server_id)
            self._persist_image_retries()
            self.images_recovered.emit(space_key, [item])
        except Exception as exc:
            logger.warning("云端图片补拉失败: %s", type(exc).__name__)
            if entry is not None and active_key is not None:
                # 数据或队列落盘失败时保留目标，不能在内存中丢掉最后一次补拉机会。
                self._image_retries[active_key] = entry
                self._mark_image_retry_dirty(active_key)
                try:
                    if entry["next_attempt_at"] <= time.time():
                        self._postpone_image_retry(active_key, entry)
                    else:
                        self._persist_image_retries()
                except Exception:
                    logger.warning("云端图片重试队列暂时无法落盘，保留内存进度")
        finally:
            self.image_retry_done.emit()

    def _server_item_to_local(
        self, data: dict, space_key=None, *, download_image: bool = True,
    ) -> Optional[ClipboardItem]:
        """将服务端返回的 item 数据转换为本地 ClipboardItem

        根据服务端 content_type 分派到 TextClipboardItem / ImageClipboardItem 子类。
        图片类型下载失败时返回 None，由持久队列补拉，不阻塞分页游标。

        space_key: 当前正在同步的空间（None=个人）。Why 必须落库 space_id：
        get_existing_hashes 已按 (space_id, content_hash) 去重，若团队条目落库时
        space_id 为 NULL，下次重拉既匹配不到旧记录（整批重复插入），push 分组时
        还会被当成个人空间条目推回个人空间。
        """
        try:
            content_type_str = data.get("content_type", "text")
            content_type = ContentType(content_type_str)

            # 共享元数据（基类字段），供子类构造复用
            common_kwargs = dict(
                content_hash=data.get("content_hash", ""),
                preview=data.get("preview", ""),
                device_id=data.get("device_id", ""),
                device_name=data.get("device_name", ""),
                created_at=data.get("created_at", 0),
                is_starred=data.get("is_starred", False),
                # 以服务端值为准；服务端没带时用当前同步的 space_key 兜底
                space_id=data.get("space_id") or space_key or None,
            )

            if content_type == ContentType.TEXT:
                return TextClipboardItem(
                    **common_kwargs,
                    text_content=data.get("text_content") or "",
                )

            # 图片条目：先构造空 image_data 占位，再尝试下载
            item = ImageClipboardItem(
                **common_kwargs,
                image_data=None,
                image_thumbnail=None,
            )
            if data.get("has_image") is False:
                return None
            if not download_image:
                # 仅用来合并已有条目的 cloud_id / 收藏 / 标签，不写入空图片。
                return item
            server_id = data.get("id")
            if not server_id:
                logger.warning("服务端图片条目缺少 id，无法下载")
                return None
            if not self._download_image(item, server_id, image_url=data.get("image_url")):
                return None

            return item
        except Exception as e:
            # data 可能包含 text_content（密码、token 等剪贴板正文），不能写日志。
            safe_id = data.get("id") if isinstance(data, dict) else None
            logger.error(
                "转换服务端数据失败: id=%r error_type=%s",
                safe_id if isinstance(safe_id, int) else None,
                type(e).__name__,
            )
            return None

    def _download_image(
        self, item: ImageClipboardItem, server_id: int, *, image_url: Optional[str] = None,
    ) -> bool:
        """下载云端图片；成功返回 True，失败返回 False

        签名改为 ImageClipboardItem：image_data/image_thumbnail 仅该子类拥有。
        """
        try:
            if image_url:
                image_data = self.cloud_api.download_image(server_id, image_url=image_url)
            else:
                image_data = self.cloud_api.download_image(server_id)
            if image_data:
                item.image_data = image_data
                from utils.image_utils import create_thumbnail
                item.image_thumbnail = create_thumbnail(image_data)
                return True
            logger.warning(f"下载云端图片为空 (server_id={server_id})")
            return False
        except Exception as e:
            logger.warning(f"下载云端图片失败 (server_id={server_id}): {e}")
            return False

    def _register_skip(self, server_id: int):
        """记录某 server_id 因图片/解析失败被跳过；达到阈值标记 dirty 待批量落盘。"""
        if not server_id:
            return
        self._ensure_skip_counter_loaded()
        current = self._skip_counter.get(server_id, 0)
        if current >= self._MAX_IMAGE_RETRY:
            return
        new_count = current + 1
        self._skip_counter[server_id] = new_count
        if new_count >= self._MAX_IMAGE_RETRY:
            # 延迟到 _on_pull_done 整批处理完再落盘，避免批内多条各写一次 app_meta
            self._skip_counter_dirty = True

    def _is_permanently_skipped(self, server_id: int) -> bool:
        if not server_id:
            return True
        self._ensure_skip_counter_loaded()
        return self._skip_counter.get(server_id, 0) >= self._MAX_IMAGE_RETRY

    def _ensure_skip_counter_loaded(self) -> None:
        if self._skip_counter_loaded:
            return
        # 从 app_meta 读已达阈值的 id 列表；每个初始化为 MAX 即代表"已永久放弃"
        try:
            raw = self.repository.get_meta(self._META_SKIP_KEY, "[]")
            if raw:
                data = json.loads(raw)
                if isinstance(data, list):
                    for x in data:
                        if isinstance(x, (int, str)) and str(x).isdigit():
                            self._skip_counter[int(x)] = self._MAX_IMAGE_RETRY
        except Exception as e:
            logger.debug(f"加载永久放弃集合失败: {e}")
        self._skip_counter_loaded = True

    def _save_skip_counter(self) -> None:
        try:
            # 仅持久化达阈值的 id；保底截断 5000 项防 JSON 膨胀
            ids = sorted(
                sid for sid, c in self._skip_counter.items() if c >= self._MAX_IMAGE_RETRY
            )[-5000:]
            self.repository.set_meta(self._META_SKIP_KEY, json.dumps(ids))
        except Exception as e:
            logger.debug(f"持久化永久放弃集合失败: {e}")

    def _upload_image_for_item(self, item: ImageClipboardItem, server_id: int):
        """上传图片到云端（仅对 ImageClipboardItem 调用，调用方已做类型过滤）"""
        if not item.image_data:
            raise CloudAPIError(f"缺少待上传的原图 (id={item.id})", 0)
        try:
            from utils.image_utils import compress_for_cloud
            compressed = compress_for_cloud(item.image_data)
        except Exception as e:
            logger.warning(f"图片压缩失败 (id={item.id}): {e}")
            raise CloudAPIError(f"图片压缩失败 (id={item.id}): {e}", 0) from e

        # 检查返回值，如果失败则抛出 CloudAPIError 供外层 do_push 捕获，触发重试
        self.upload_floor()
        with self._session_guard():
            if not self.cloud_api.upload_image(server_id, compressed):
                raise CloudAPIError(f"图片未获有效确认 (server_id={server_id})", 0)

    @Slot(bool)
    def do_starred_sync(self, personal_only=False):
        """推送已收藏但未同步到云端的条目（在工作线程中执行）

        确保收藏条目一定存在于云端，配额管理由服务端负责。
        """
        try:
            unsynced = self._prepare_upload_batch(self.repository.get_starred_unsynced(
                min_id=self.upload_floor(), personal_only=personal_only,
            ))
            if not unsynced:
                return

            # 单次 batch 的 hash→id 字典只能在同一空间内使用；个人与团队可
            # 同时收藏相同内容，混在一批会把两个 id 都回填成最后一个 server id。
            groups = {}
            for item in unsynced:
                groups.setdefault(getattr(item, "space_id", None) or None, []).append(item)

            confirmed_count = 0
            for space_key, group in groups.items():
                hash_to_server_id, text_pairs, stored = self._push_metadata(group, space_key)
                image_pairs, failures = self._push_images(group, hash_to_server_id, stored)
                for item, exc in failures:
                    logger.warning(f"收藏图片上传失败（留待下次重试）id={item.id}: {exc}")
                confirmed_count += len(text_pairs) + len(image_pairs)

            logger.info("收藏同步：已确认 %s/%s 条收藏条目", confirmed_count, len(unsynced))
        except CloudAPIError as e:
            logger.warning(f"收藏同步推送失败: {e}")
        except Exception as e:
            logger.error(f"收藏同步推送异常: {e}")


class CloudSyncService(QObject):
    """
    云端同步服务。
    信号接口与 SyncService 完全一致，确保 MainWindow 无需修改。
    """

    # 与 SyncService 相同的信号
    new_items_available = Signal(list)  # List[ClipboardItem]
    sync_error = Signal(str)

    # 云端特有信号
    upload_completed = Signal(int)       # 上传成功的 item 数量
    quota_warning = Signal(int, int)     # (当前已用, 最大额度)
    queue_overflow = Signal(int)         # 离线队列溢出，参数为被丢弃的条目 id
    # v3.4：space 维度
    spaces_pulled = Signal(list)         # list_spaces 成功后发射，便于 UI / SpaceService 更新
    space_sync_progress = Signal(object, int, int)  # (space_key, current, total)

    # 内部信号：跨线程调度 worker 方法（避免 Q_ARG 不支持 list 类型）
    _trigger_starred = Signal(bool)
    _trigger_push = Signal(object, list)   # (space_key, batch)
    _trigger_pull = Signal(object, int)    # (space_key, last_sync_id)
    _trigger_list_spaces = Signal()
    _trigger_image_retry = Signal()

    # 自适应轮询：限制空闲等待，避免另一个设备复制后等上 30 秒。
    _MIN_INTERVAL_MS = 1000
    _MAX_INTERVAL_MS = 3000
    _INTERVAL_STEP_MS = 2000

    # 上传批次大小
    _UPLOAD_BATCH_SIZE = 20
    _UPLOAD_DEBOUNCE_MS = 150

    # 数据库扫描未同步条目的最小间隔（秒）
    _DB_SCAN_INTERVAL_SEC = 10

    # app_meta 中存放云同步游标的键名（兼容旧版本：无 space_id 的单一游标）
    _META_CURSOR_KEY = "cloud_last_sync_id"
    # v3.4：按 space 区分的游标前缀；key 形如 cloud_sync_cursor:personal / cloud_sync_cursor:<uuid>
    _META_CURSOR_KEY_PREFIX = "cloud_sync_cursor:"
    # 持久化参与的 space 列表（用于无网络启动时也能按上次的 space 集合同步）
    _META_SPACES_KEY = "cloud_sync_spaces"

    # 游标节流落盘阈值：每 N 次推进或经过 SEC 秒才写一次，避免热路径频繁 DB 写。
    # 崩溃场景最多丢 N 条 / SEC 秒的进度，由 stop() 与 atexit 兜底收敛。
    _PERSIST_EVERY_N = 10
    _PERSIST_EVERY_SEC = 120.0

    def __init__(
        self,
        repository: ClipboardRepository,
        cloud_api: CloudAPIClient,
        entitlement_service=None,
        parent=None,
    ):
        super().__init__(parent)
        self.repository = repository
        self.cloud_api = cloud_api
        self._entitlement_service = entitlement_service  # 可选，用于降级策略判断
        s = settings()
        self._device_id = s.device_id
        self._device_name = s.device_name
        # Why: 游标改为优先从 app_meta 读（轻量 key-value 落盘），兼容旧版本
        # 时 fallback 到 settings.json；读取到任意一处有值就用，用后不再写回老字段。
        self._last_sync_id = self._load_cursor_from_meta(s.cloud_last_sync_id)
        # v3.4：按 space 区分的游标。key=None 为个人空间；其余为 space_id (str)。
        # 个人空间游标从旧的 _last_sync_id 继承，确保升级后不重拉全量。
        self._space_cursors: dict = {None: self._last_sync_id}
        # 已知的 space id 列表（None 恒在内）。list_spaces 成功后刷新。
        self._known_spaces: list = [None]
        self._load_known_spaces_from_meta()
        self._state: CloudSyncState = CloudSyncState.STOPPED
        self._current_interval = self._MIN_INTERVAL_MS
        # in-flight 标志按 space 维护；存活 key = 正在拉/推的 space
        self._pulling_spaces: set = set()
        self._pushing_spaces: set = set()
        # 向后兼容：供老代码/测试读（值为 any space 在途）
        self._pulling = False
        self._pushing = False
        self._image_retry_inflight = False

        # 待上传队列（离线队列）— 仅存新增条目，保证新数据不被失败重试挤出
        self._pending_upload_queue: deque = deque(maxlen=500)
        # 失败重试队列 — 独立 maxlen，溢出时丢弃最旧重试项而非新数据
        self._retry_queue: deque = deque(maxlen=50)
        self._dropped_count = 0  # 累计被离线队列挤出的条目数，仅用于告警节流
        # content_hash -> 连续"推送后拿不到 server id"的次数，达到上限即放弃重试。
        # Why: 服务端对命中去重的条目不回传 id，本地 cloud_id 永远为 NULL，
        # _load_unsynced_from_db 每轮都会把它们再捞回来，形成无限重传（图片条目
        # 还会反复上传二进制）。达到阈值后加入 _push_gave_up 停止重传。
        self._push_unconfirmed_counts: dict = {}
        self._push_gave_up: set = set()
        self._retry_at = 0.0
        self._retry_delay = 0
        self._scan_offset = 0
        self._resume_skipped_at = 0.0
        self._MAX_PUSH_UNCONFIRMED = 3

        # 工作线程 — HTTP 请求不再阻塞主线程
        self._worker_thread = QThread(self)
        self._worker = _SyncWorker(cloud_api, repository)
        self._worker.moveToThread(self._worker_thread)
        self._worker.pull_done.connect(self._on_pull_done)
        self._worker.metadata_changed.connect(self._on_metadata_changed)
        self._worker.pull_backlog.connect(self._on_pull_backlog)
        self._worker.images_recovered.connect(self._on_images_recovered)
        self._worker.image_retry_done.connect(self._on_image_retry_done)
        self._worker.pull_error.connect(self._on_pull_error)
        self._worker.push_done.connect(self._on_push_done)
        self._worker.push_error.connect(self._on_push_error)
        self._worker.push_unconfirmed.connect(self._on_push_unconfirmed, Qt.QueuedConnection)
        self._worker.quota_warning.connect(self.quota_warning)
        # 显式 QueuedConnection：信号发自 worker 线程，槽要在主线程写 _device_registered
        self._worker.device_registered.connect(
            self._on_device_registered, Qt.QueuedConnection
        )
        # 用信号槽替代 QMetaObject.invokeMethod + Q_ARG 传递 list
        self._trigger_starred.connect(self._worker.do_starred_sync, Qt.QueuedConnection)
        self._trigger_push.connect(self._worker.do_push, Qt.QueuedConnection)
        self._trigger_pull.connect(self._worker.do_pull, Qt.QueuedConnection)
        self._trigger_list_spaces.connect(self._worker.do_list_spaces, Qt.QueuedConnection)
        self._trigger_image_retry.connect(self._worker.do_retry_images, Qt.QueuedConnection)
        self._worker.spaces_pulled.connect(self._on_spaces_pulled, Qt.QueuedConnection)
        self._worker_thread.start()

        # 拉取定时器
        self._pull_timer = QTimer(self)
        self._pull_timer.timeout.connect(self._pull_from_cloud)

        # 推送定时器（间隔稍长，减少请求频率）
        self._push_timer = QTimer(self)
        self._push_timer.timeout.connect(self._push_to_cloud)

        # 新内容合并一个短窗口后上传；离线扫描与失败重试仍使用周期定时器。
        self._upload_timer = QTimer(self)
        self._upload_timer.setSingleShot(True)
        self._upload_timer.setInterval(self._UPLOAD_DEBOUNCE_MS)
        self._upload_timer.timeout.connect(self._push_to_cloud)

        self._image_retry_timer = QTimer(self)
        self._image_retry_timer.setInterval(1000)
        self._image_retry_timer.timeout.connect(self._retry_images)

        # 注册设备（首次连接时）
        self._device_registered = False
        self._quota_check_counter = 0

        self._cursor_persist_counter = 0
        self._last_cursor_persist_ts = time.monotonic()
        self._last_db_scan_ts = 0.0  # DB 扫描未同步条目的上次时间

    def _load_cursor_from_meta(self, fallback: int) -> int:
        """从 app_meta 读游标；读不到时用传入的 settings.json 值兜底（向后兼容）。
        个人空间的游标优先读 v3.4 新 key（cloud_sync_cursor:personal），
        失败回落到旧 key（cloud_last_sync_id），再回落到 settings。"""
        for key in (self._cursor_meta_key(None), self._META_CURSOR_KEY):
            value = self._read_meta_int(key)
            if value is not None:
                return value
        return fallback

    def _read_meta_int(self, key: str) -> Optional[int]:
        """读整数型 app_meta；缺失、为空或无法解析时返回 None。"""
        try:
            raw = self.repository.get_meta(key, None)
            if raw is not None and str(raw).strip():
                return int(raw)
        except Exception as e:
            logger.debug(f"读取 {key} 失败: {e}")
        return None

    def _cursor_meta_key(self, space_key) -> str:
        """生成 app_meta 中该 space 对应的 key。"""
        suffix = "personal" if space_key is None else str(space_key)
        return f"{self._META_CURSOR_KEY_PREFIX}{suffix}"

    def _load_cursor_for_space(self, space_key) -> int:
        """按 space 读游标；个人空间走 _load_cursor_from_meta 的兜底逻辑。"""
        if space_key is None:
            return self._space_cursors.get(None, 0)
        return self._read_meta_int(self._cursor_meta_key(space_key)) or 0

    def _persist_cursor(self) -> None:
        """把内存中所有 space 游标落盘到 app_meta。失败静默（热路径不要抛）。"""
        try:
            # 兼容旧 key：个人空间同时写 cloud_last_sync_id，便于降级回退。
            personal = self._space_cursors.get(None, self._last_sync_id)
            self._last_sync_id = personal  # 保持双字段同步
            self.repository.set_meta(self._META_CURSOR_KEY, str(personal))
            for space_key, cursor in self._space_cursors.items():
                self.repository.set_meta(
                    self._cursor_meta_key(space_key), str(int(cursor)),
                )
        except Exception as e:
            logger.debug(f"写入云同步游标失败: {e}")

    def _load_known_spaces_from_meta(self) -> None:
        """启动时加载持久化的 space 列表（离线启动时仍能按上次集合同步）。"""
        try:
            raw = self.repository.get_meta(self._META_SPACES_KEY, None)
            if raw:
                ids = json.loads(raw)
                if isinstance(ids, list):
                    self._known_spaces = [None] + [str(x) for x in ids if x]
                    # 把各 space 游标加载进来
                    for sid in self._known_spaces:
                        if sid not in self._space_cursors:
                            self._space_cursors[sid] = self._load_cursor_for_space(sid)
        except Exception as e:
            logger.debug(f"加载 known_spaces 失败: {e}")

    def _persist_known_spaces(self) -> None:
        try:
            ids = [s for s in self._known_spaces if s is not None]
            self.repository.set_meta(self._META_SPACES_KEY, json.dumps(ids))
        except Exception as e:
            logger.debug(f"写入 known_spaces 失败: {e}")

    @property
    def state(self) -> CloudSyncState:
        return self._state

    def _transition(self, new_state: CloudSyncState) -> None:
        if new_state != self._state:
            logger.debug(f"CloudSyncService: {self._state.value} -> {new_state.value}")
            self._state = new_state

    def start(self, interval_ms: int = None):
        """启动云端同步服务"""
        if interval_ms is None:
            interval_ms = SYNC_INTERVAL_MS

        if self._state != CloudSyncState.STOPPED:
            logger.debug(f"CloudSyncService.start 被忽略,当前状态: {self._state.value}")
            return

        if (self._worker_thread.isRunning()
                and self._worker_thread.isInterruptionRequested()
                and not self._worker_thread.wait(3000)):
            logger.warning("云端同步 worker 仍在停止中，稍后重试启动")
            return
        if not self._worker_thread.isRunning():
            self._worker_thread.start()
        self._pulling_spaces.clear()
        self._pushing_spaces.clear()
        self._pulling = self._pushing = False
        self._image_retry_inflight = False

        self._transition(CloudSyncState.RUNNING)

        # 注册设备
        self._register_device()

        # v3.4：启动时先刷一次 space 列表，回调里会把 _known_spaces 更新。
        # 失败不阻断——会 fallback 到仅同步个人空间。
        self._trigger_list_spaces.emit()

        # 启动拉取定时器
        self._current_interval = max(
            self._MIN_INTERVAL_MS, min(interval_ms, self._MAX_INTERVAL_MS),
        )
        self._pull_timer.start(self._current_interval)

        # 周期定时器用于离线恢复与失败重试；新条目走短窗口上传。
        self._push_timer.start(self._MIN_INTERVAL_MS * 2)
        self._image_retry_timer.start()
        QTimer.singleShot(0, self.force_sync)

        # 启动后延迟 5 秒执行初始收藏同步（推送未同步的收藏 + 清理非收藏云端副本）
        QTimer.singleShot(5000, self._trigger_starred_sync)

        logger.info(f"云端同步服务已启动,拉取间隔 {self._current_interval}ms")

    def _trigger_starred_sync(self):
        """触发收藏同步（在工作线程执行）"""
        if self._state != CloudSyncState.RUNNING:
            return
        self._trigger_starred.emit(not self._can_edit_team_space())

    def stop(self, timeout_ms: int = 3000) -> bool:
        """停止云端同步服务"""
        self._transition(CloudSyncState.STOPPED)
        self._stop_timers()
        # 非阻塞停止后的最终退出也需落盘末次回调推进的游标。
        self._persist_cursor()

        if self._worker_thread.isRunning():
            # 请求中断，让 worker 安全退出
            self._worker_thread.requestInterruption()
            self._worker_thread.quit()
            if not self._worker_thread.wait(max(0, timeout_ms)):
                logger.warning("云端同步 worker 仍在退出，等待当前任务完成")
                return False

        logger.info("云端同步服务已停止")
        return True

    def __del__(self):
        """析构兜底：绝不让运行中的 worker QThread 随对象一起析构。"""
        try:
            t = self.__dict__.get("_worker_thread")
            if t is not None and t.isRunning():
                t.quit()
                t.wait()
        except Exception:
            pass

    def force_sync(self):
        """强制立即同步(拉取 + 推送)"""
        if self._state != CloudSyncState.RUNNING:
            logger.debug(f"force_sync 被忽略,当前状态: {self._state.value}")
            return
        self._retry_at = self._resume_skipped_at = 0.0
        self._last_db_scan_ts = 0.0
        # 保留在途标记，避免手动同步与分页/上传重叠，重复请求同一批数据。
        self._push_to_cloud()
        self._pull_from_cloud()

    def reset_sync_position(self):
        """重置同步位置（全部 space 清零）"""
        self._last_sync_id = 0
        for key in list(self._space_cursors.keys()):
            self._space_cursors[key] = 0
        self._persist_cursor()
        logger.info("云端同步位置已重置")

    def persist_sync_cursor(self) -> None:
        """atexit / 崩溃兜底调用：立即把内存游标落盘到 app_meta。"""
        self._persist_cursor()

    def enqueue_upload(self, item: ClipboardItem):
        """将新条目加入上传队列；队列满时最旧条目被挤出并上报告警"""
        if len(self._pending_upload_queue) >= self._pending_upload_queue.maxlen:
            dropped = self._pending_upload_queue[0]
            self._dropped_count += 1
            logger.warning(
                f"离线上传队列已满 ({self._pending_upload_queue.maxlen})，丢弃最旧条目 id={dropped.id}，累计丢弃 {self._dropped_count}"
            )
            self.queue_overflow.emit(dropped.id or 0)
        self._pending_upload_queue.append(item)
        self._schedule_upload()

    def _schedule_upload(self):
        if (self._state == CloudSyncState.RUNNING
                and not self._upload_timer.isActive()):
            # 不重置活动定时器，持续复制时也能在第一个窗口结束后上传。
            self._upload_timer.start()

    # ========== 设备注册 ==========

    @Slot()
    def _on_device_registered(self) -> None:
        """worker 线程设备注册成功后，在主线程（QueuedConnection）写入标志位。
        使用具名槽替代 lambda，避免 lambda 强引用 self 阻止 GC。"""
        if self._state != CloudSyncState.STOPPED:
            self._device_registered = True

    def _register_device(self):
        """向云端注册当前设备（在工作线程执行，避免阻塞启动）"""
        if self._device_registered:
            return
        QMetaObject.invokeMethod(
            self._worker, "_do_register_device", Qt.QueuedConnection,
        )

    # ========== 拉取逻辑 ==========

    def _get_spaces_to_sync(self) -> list:
        """返回本轮需要同步的 space key 列表；个人空间（None）恒在首位。
        未能获得 space 列表（未登录/网络差）时只同步个人空间。"""
        spaces = [None]
        for sid in self._known_spaces:
            if sid is not None and sid not in spaces:
                spaces.append(sid)
        return spaces

    def _pull_from_cloud(self):
        """从云端拉取新记录(主线程调度,实际 HTTP 在工作线程执行)。
        v3.4：对所有 space（个人 + team）各拉一次，由 worker 并行（实际上 Qt 队列串行）。"""
        if self._state != CloudSyncState.RUNNING:
            return
        for space_key in self._get_spaces_to_sync():
            if space_key in self._pulling_spaces:
                continue
            self._pulling_spaces.add(space_key)
            self._pulling = True  # 向后兼容
            cursor = self._space_cursors.get(space_key, 0)
            self._trigger_pull.emit(space_key, cursor)

    @Slot()
    def _on_metadata_changed(self):
        if self._state == CloudSyncState.RUNNING:
            # 刷新列表，不伪造新增条目或推进本地新增游标。
            self.new_items_available.emit([])

    @Slot(object, list, int)
    def _on_pull_done(self, space_key, new_items: list, max_server_id: int):
        """拉取完成回调（主线程）。
        游标以节流方式增量落盘（每 N 次或每 T 秒任一触发），stop()/atexit 兜底。"""
        if self._state == CloudSyncState.STOPPED:
            return
        self._pulling_spaces.discard(space_key)
        self._pulling = bool(self._pulling_spaces)
        cursor_advanced = False
        cur = self._space_cursors.get(space_key, 0)
        if max_server_id > cur:
            self._space_cursors[space_key] = max_server_id
            if space_key is None:
                self._last_sync_id = max_server_id  # 双字段同步
            cursor_advanced = True

        if new_items:
            logger.debug(f"从云端拉取了 {len(new_items)} 条新记录 (space={space_key})")
            self.new_items_available.emit(new_items)
            if self._current_interval != self._MIN_INTERVAL_MS:
                self._current_interval = self._MIN_INTERVAL_MS
                self._pull_timer.setInterval(self._current_interval)
        elif not self._pulling_spaces:
            # 所有 space 都空才退化间隔；否则过于激进
            self._increase_interval()

        # Why: 仅在游标真正推进时才计数，避免空轮询刷满节流窗口。
        if cursor_advanced:
            self._cursor_persist_counter += 1
            now = time.monotonic()
            if (self._cursor_persist_counter >= self._PERSIST_EVERY_N
                    or now - self._last_cursor_persist_ts >= self._PERSIST_EVERY_SEC):
                self._cursor_persist_counter = 0
                self._last_cursor_persist_ts = now
                self._persist_cursor()

    @Slot(object, int)
    def _on_pull_backlog(self, space_key, cursor: int):
        """有下一页时立即调度，无需再等待轮询间隔。"""
        if (self._state != CloudSyncState.RUNNING
                or space_key in self._pulling_spaces
                or self._space_cursors.get(space_key, 0) != cursor):
            return
        self._pulling_spaces.add(space_key)
        self._pulling = True
        self._trigger_pull.emit(space_key, cursor)

    def _retry_images(self):
        if self._state != CloudSyncState.RUNNING or self._image_retry_inflight:
            return
        # 多数时间队列为空，不必每秒跨线程往返一次。
        if not self._worker.has_image_retries():
            return
        self._image_retry_inflight = True
        self._trigger_image_retry.emit()

    @Slot()
    def _on_image_retry_done(self):
        self._image_retry_inflight = False

    @Slot(object, list)
    def _on_images_recovered(self, space_key, items: list):
        if self._state == CloudSyncState.RUNNING and items:
            self.new_items_available.emit(items)

    def _stop_timers(self) -> None:
        self._pull_timer.stop()
        self._push_timer.stop()
        self._upload_timer.stop()
        self._image_retry_timer.stop()

    def _enter_auth_failed(self, message: str) -> None:
        """停止轮询,避免反复刷 401 日志；重新登录后由 restart_after_reauth 恢复。"""
        self._stop_timers()
        self._transition(CloudSyncState.AUTH_FAILED)
        self.sync_error.emit(message)

    @Slot(object, str, int)
    def _on_pull_error(self, space_key, message: str, status_code: int):
        """拉取失败回调(主线程)"""
        if self._state == CloudSyncState.STOPPED:
            return
        self._pulling_spaces.discard(space_key)
        self._pulling = bool(self._pulling_spaces)
        if status_code == 401:
            logger.warning("云端认证失败,请重新登录")
            self._enter_auth_failed("云端认证失败,请在设置中重新登录")
        elif status_code == 403:
            # 订阅不够权限访问该 space（例如降级后）；记录但不 crash，不打断其他 space
            logger.warning(
                f"云端拉取 403 (space={space_key}): {message}；可能订阅不支持此空间",
            )
            self.sync_error.emit(f"无权限访问空间 {space_key}: {message}")
        else:
            logger.error(f"云端拉取失败 (space={space_key}): {message}")
            self.sync_error.emit(message)

    @Slot(list)
    def _on_spaces_pulled(self, spaces: list):
        """list_spaces 成功后的回调：更新 _known_spaces，落盘，发 signal 给 UI/SpaceService。"""
        if self._state == CloudSyncState.STOPPED:
            return
        try:
            ids = [None]
            for sp in spaces or []:
                sid = sp.get("id") if isinstance(sp, dict) else None
                if sid and sid not in ids:
                    ids.append(str(sid))
            self._known_spaces = ids
            # 为新 space 初始化游标
            for sid in ids:
                if sid not in self._space_cursors:
                    self._space_cursors[sid] = self._load_cursor_for_space(sid)
            self._persist_known_spaces()
            self.spaces_pulled.emit(spaces or [])
        except Exception as e:
            logger.debug(f"_on_spaces_pulled 处理异常: {e}")

    def restart_after_reauth(self):
        """重新登录后恢复同步定时器"""
        if self._state != CloudSyncState.AUTH_FAILED:
            return
        self._transition(CloudSyncState.RUNNING)
        self._current_interval = self._MIN_INTERVAL_MS
        self._pull_timer.setInterval(self._current_interval)
        self._pull_timer.start()
        self._push_timer.start()
        self._image_retry_timer.start()
        self.force_sync()
        logger.info("认证恢复,同步定时器已重启")

    def _increase_interval(self):
        """无新数据时，逐步增加轮询间隔"""
        new_interval = min(
            self._current_interval + self._INTERVAL_STEP_MS,
            self._MAX_INTERVAL_MS,
        )
        if new_interval != self._current_interval:
            self._current_interval = new_interval
            self._pull_timer.setInterval(self._current_interval)

    # ========== 推送逻辑 ==========

    def _push_to_cloud(self):
        """将本地待上传条目推送到云端(主线程调度,实际 HTTP 在工作线程执行)。
        v3.4：按 space_id 分组，每组一次 batch_create。订阅降级后 team space 不 push。"""
        if self._state != CloudSyncState.RUNNING:
            return

        # worker 实际串行执行。上一批尚未确认时不要重复扫描数据库，也不要
        # 把新内容从主队列移到容量更小的重试队列。
        if self._pushing_spaces:
            return

        # 队列为空时，定期从数据库扫描未同步的条目
        if not self._pending_upload_queue and not self._retry_queue:
            self._load_unsynced_from_db()

        if not self._pending_upload_queue and not self._retry_queue:
            return

        # 优先发送新内容，积压的失败重试不应拖延本次复制。
        batch: list = []
        while self._pending_upload_queue and len(batch) < self._UPLOAD_BATCH_SIZE:
            batch.append(self._pending_upload_queue.popleft())
        while self._retry_queue and time.monotonic() >= self._retry_at and len(batch) < self._UPLOAD_BATCH_SIZE:
            batch.append(self._retry_queue.popleft())

        if not batch:
            return

        # 按 space_id 分组
        groups: dict = {}
        for item in batch:
            key = getattr(item, "space_id", None) or None
            groups.setdefault(key, []).append(item)

        # 订阅降级策略：非 team 计划禁止推送 team space（但仍允许个人空间）
        can_push_team = self._can_edit_team_space()
        for space_key, items in groups.items():
            if space_key is not None and not can_push_team:
                logger.info(
                    f"订阅不支持 team space 编辑，跳过 push {len(items)} 条 (space={space_key})",
                )
                continue
            if space_key in self._pushing_spaces:
                # 把这批退回 retry_queue 下轮再推
                for it in items:
                    if len(self._retry_queue) < self._retry_queue.maxlen:
                        self._retry_queue.append(it)
                continue
            self._pushing_spaces.add(space_key)
            self._pushing = True
            logger.warning(
                f"云端推送：发送 {len(items)} 条记录 (space={space_key})",
            )
            self._trigger_push.emit(space_key, items)

        # 配额查询排在上传后，减少热路径的一次 HTTP 等待。
        self._quota_check_counter += 1
        if self._quota_check_counter % 10 == 1:
            QMetaObject.invokeMethod(self._worker, "do_check_quota", Qt.QueuedConnection)

    def _can_edit_team_space(self) -> bool:
        """订阅降级后 team space 为只读（不 push）；team 计划允许编辑所有空间。
        没有 entitlement_service 时默认 True（兼容老启动路径；服务端会兜底拒绝）。"""
        svc = self._entitlement_service
        if svc is None:
            return True
        try:
            ent = svc.current()
        except Exception:
            return True
        # 约定：team / super / ultimate 档位且订阅处于 active（且未超过离线宽限）才允许编辑 team space。
        plan_value = getattr(getattr(ent, "plan", None), "value", "") or ""
        status_value = (getattr(ent, "status", "active") or "").lower()
        if status_value != "active":
            return False
        grace_until = int(getattr(ent, "offline_grace_until", 0) or 0)
        if grace_until > 0 and time.time() > grace_until:
            return False
        return plan_value in ("team", "super", "ultimate")

    def _load_unsynced_from_db(self):
        """从数据库扫描未同步的条目加入上传队列（有冷却间隔避免频繁查询）"""
        now = time.monotonic()
        if now - self._last_db_scan_ts < self._DB_SCAN_INTERVAL_SEC:
            return
        self._last_db_scan_ts = now
        try:
            upload_floor_id = self._worker.upload_floor()
            can_push_team = self._can_edit_team_space()
            if self._push_gave_up and now >= self._resume_skipped_at:
                self._push_gave_up.clear()
                self._push_unconfirmed_counts.clear()
                self._scan_offset = 0
            unsynced = self.repository.get_unsynced_items(
                offset=self._scan_offset,
                limit=self._UPLOAD_BATCH_SIZE * 2,
                min_id=upload_floor_id,
                personal_only=not can_push_team,
            )
            loaded = 0
            for item in unsynced:
                if loaded >= self._UPLOAD_BATCH_SIZE:
                    break
                if upload_floor_id > 0 and (getattr(item, "id", None) or 0) <= upload_floor_id:
                    continue
                if getattr(item, "space_id", None) and not can_push_team:
                    continue
                # 已放弃重试的条目不再入队，否则会每轮重传（见 _on_push_unconfirmed）。
                # 键带 space 维度，与放弃登记保持一致。
                give_up_key = (getattr(item, "space_id", None) or "", getattr(item, "content_hash", None))
                if give_up_key in self._push_gave_up:
                    continue
                self._pending_upload_queue.append(item)
                loaded += 1
            # 首屏全部暂缓时，下轮继续往后扫描。每次只查一页，避免阻塞 UI。
            if not loaded and len(unsynced) == self._UPLOAD_BATCH_SIZE * 2:
                self._scan_offset += len(unsynced)
            else:
                self._scan_offset = 0
            if loaded:
                logger.warning(f"数据库扫描：加载了 {loaded} 条未同步条目到上传队列")
        except Exception as e:
            logger.warning(f"数据库扫描未同步条目失败: {e}")

    @Slot(object, list)
    def _on_push_unconfirmed(self, space_key, hashes: list):
        """服务端已收下但没回传 id 的条目：累计次数，超限后停止重传。

        不这样做的话，这些条目 cloud_id 永远为 NULL，会被当作"未同步"反复推送，
        而 /clipboard/sync 又用 `AND device_id != :device_id` 把本设备上传的记录
        排除在拉取结果之外 —— 循环无法自愈。

        Why 键带 space 维度：同一 content_hash 可能同时存在于个人和团队空间，
        只按 hash 放弃会让另一个空间的同内容条目也永远不入上传队列。
        """
        if self._state == CloudSyncState.STOPPED:
            return
        self.sync_error.emit("部分记录未获云端确认，请检查云端容量或稍后重试")
        scope = space_key or ""
        for h in hashes or []:
            if not h:
                continue
            key = (scope, h)
            count = self._push_unconfirmed_counts.get(key, 0) + 1
            self._push_unconfirmed_counts[key] = count
            if count >= self._MAX_PUSH_UNCONFIRMED:
                if not self._push_gave_up:
                    self._resume_skipped_at = time.monotonic() + 300
                self._push_gave_up.add(key)
                logger.error(
                    f"条目 {h[:12]}…(space={scope or 'personal'}) 连续 {count} 次推送后"
                    f"仍未拿到 server id，暂缓重传，等待下次确认"
                )

    @Slot(object, int)
    def _on_push_done(self, space_key, uploaded_count: int):
        """推送完成回调（主线程）"""
        if self._state == CloudSyncState.STOPPED:
            return
        self._pushing_spaces.discard(space_key)
        self._pushing = bool(self._pushing_spaces)
        if uploaded_count and not self._retry_queue:
            self._retry_delay = 0
        self.upload_completed.emit(uploaded_count)
        logger.warning(
            f"云端推送成功：已上传 {uploaded_count} 条记录 (space={space_key})",
        )
        if self._pending_upload_queue and not self._pushing_spaces:
            self._schedule_upload()

    @Slot(object, str, int, list)
    def _on_push_error(self, space_key, message: str, status_code: int, failed_batch: list):
        """推送失败回调（主线程）"""
        if self._state == CloudSyncState.STOPPED:
            return
        self._pushing_spaces.discard(space_key)
        self._pushing = bool(self._pushing_spaces)
        logger.error(f"云端推送失败 (space={space_key}): {message}")
        if status_code == 401:
            self._enter_auth_failed("云端认证已失效，请重新登录")
            return
        # 客户端终态错误（400/403/413/422）不重放，避免死循环高频轰炸服务端
        if status_code in (400, 403, 413, 422):
            if not self._push_gave_up:
                self._resume_skipped_at = time.monotonic() + 300
            self._push_gave_up.update((space_key or "", it.content_hash) for it in failed_batch)
        else:
            self._retry_delay = min(120, max(10 if status_code == 429 else 2, self._retry_delay * 2))
            self._retry_at = time.monotonic() + self._retry_delay
            # 失败批次进入独立 retry_queue，不挤占新数据队列
            retry_max = self._retry_queue.maxlen
            for item in failed_batch:
                if len(self._retry_queue) >= retry_max:
                    # retry_queue 已满，丢弃最旧重试项
                    dropped = self._retry_queue.popleft()
                    self._dropped_count += 1
                    logger.warning(
                        f"重试队列已满 ({retry_max})，丢弃最旧重试项 id={getattr(dropped, 'id', None)}，累计丢弃 {self._dropped_count}"
                    )
                    self.queue_overflow.emit(getattr(dropped, 'id', 0) or 0)
                self._retry_queue.append(item)
        self.sync_error.emit(f"上传失败: {message}")
