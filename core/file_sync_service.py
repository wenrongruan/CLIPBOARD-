"""常用文件云端同步服务（付费用户专用）。

依赖 EntitlementService 做"能否上传"的强前置校验——若未付费 / 配额满，入队即被拒。
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections import deque
from typing import Optional

from PySide6.QtCore import QObject, Signal, QTimer, QThread, Slot, Qt

from core.cloud_api import CloudAPIClient, CloudAPIError
from core.cloud_sync_service import CloudSyncState
from core.entitlement_service import EntitlementService
from core.file_models import CloudFile, FileSyncState
from core.file_repository import CloudFileRepository
from core.file_storage import remove_from_container
from core.repository import ClipboardRepository
from config import settings

logger = logging.getLogger(__name__)


# v3.6 事件游标与旧文件 id 游标不是同一序列，必须用新 key 从 0 重拉。
_META_CURSOR_KEY = "files_last_change_id"
_UPLOAD_QUEUE_MAX = 500
_DOWNLOAD_QUEUE_MAX = 500


def _pick_upload_headers(obj: dict) -> Optional[dict]:
    """从 plan / part 里取 upload_headers，非 dict 时返回 None。

    服务端要求客户端原样透传签名头给 OSS，否则 403 SignatureDoesNotMatch。
    """
    h = obj.get("upload_headers")
    return h if isinstance(h, dict) else None


class _FileSyncWorker(QObject):
    """后台 HTTP 工作者。所有发起请求的槽都运行在 worker 线程。"""

    upload_progress = Signal(int, int, int)    # (local_id, done, total)
    download_progress = Signal(int, int, int)
    upload_started = Signal(int)               # (local_id) 用于通知 UI 状态已翻到 syncing
    upload_finished = Signal(int, bool, str)   # (local_id, success, err)
    download_finished = Signal(int, bool, str)
    delete_finished = Signal(int, bool, str)
    pull_done = Signal(list, int)              # (list[CloudFile], max_server_id)
    pull_error = Signal(str, int)
    inventory_done = Signal(list, int)         # (list[CloudFile], skipped)
    inventory_error = Signal(str)

    def __init__(
        self,
        cloud_api: CloudAPIClient,
        repo: CloudFileRepository,
        entitlement: EntitlementService,
    ):
        super().__init__()
        self.cloud_api = cloud_api
        self.repo = repo
        self.entitlement = entitlement
        s = settings()
        self._device_id = s.device_id
        self._device_name = s.device_name
        # change_id -> 连续处理失败次数（用于失败事件的重试与最终放弃）
        self._pull_skip: dict = {}
        # 线上旧服务只支持 since_id。运行期识别后使用独立的内存游标，绝不把
        # 文件 id 写入 v2 事件游标，服务端升级并重启客户端后可安全从事件 0 重拉。
        self._legacy_sync = False
        self._legacy_since_id = 0

    # ---------- pull ----------
    # 单轮 do_pull 最多连续翻多少页（服务端一页 100 条）。防止 has_more 恒为真时
    # 把 worker 线程占满。
    _MAX_PULL_PAGES = 20
    # 同一条云端记录连续解析失败达到该次数后放弃并推进游标，避免一条坏数据把
    # 同步永久卡住（不推进则它会每轮都被重新拉取、反复失败）。
    _MAX_PULL_SKIP = 5

    @Slot()
    def do_inventory(self):
        """从账号级分页接口重读完整文件目录，不依赖本地增量游标。"""
        parsed: list[CloudFile] = []
        skipped = 0
        try:
            for page in range(1, 1001):
                data = self.cloud_api.files_list_page(page, 100)
                items = data.get("items")
                if not isinstance(items, list):
                    raise ValueError("云端文件列表格式错误")
                for srv in items:
                    if not isinstance(srv, dict) or srv.get("is_deleted"):
                        skipped += 1
                        continue
                    # 列表接口还会返回未完成的 multipart 记录；正文尚不可下载。
                    if int(srv.get("upload_status", 2)) != 2:
                        skipped += 1
                        continue
                    cid = int(srv.get("id") or srv.get("cloud_id") or 0)
                    sha = srv.get("content_sha256") or srv.get("sha256") or ""
                    if cid <= 0 or not self._apply_remote_file(srv, cid, sha, False, parsed):
                        skipped += 1
                total = int(data.get("total", 0) or 0)
                if not items or len(items) < 100 or (total and page * 100 >= total):
                    break
            else:
                raise ValueError("云端文件过多，请缩小文件数量后重试")
        except Exception as e:
            logger.warning("刷新云端文件目录失败: %s", e, exc_info=True)
            self.inventory_error.emit(str(e))
            return
        self.inventory_done.emit(parsed, skipped)

    @Slot(int)
    def do_pull(self, last_sync_id: int):
        parsed: list[CloudFile] = []
        cursor = last_sync_id

        try:
            for _ in range(self._MAX_PULL_PAGES):
                page_start_cursor = cursor
                try:
                    if self._legacy_sync:
                        data = self.cloud_api.files_list(
                            since_id=self._legacy_since_id,
                            device_id=self._device_id,
                        )
                    else:
                        data = self.cloud_api.files_list(
                            device_id=self._device_id, since_change_id=cursor
                        )
                except CloudAPIError as e:
                    # 取舍说明：翻到第 N 页失败时，前 N-1 页已 add_file 落库但
                    # 只发 pull_error，cursor 不动。下轮重拉靠 get_by_cloud_id
                    # 幂等去重自愈，已落库条目不会重复入库，只是 UI 通知晚一轮。
                    self.pull_error.emit(str(e), e.status_code)
                    return
                except Exception as e:
                    logger.warning(f"文件拉取异常: {e}")
                    self.pull_error.emit(str(e), 0)
                    return

                items = data.get("items", []) or []
                if "next_since_change_id" in data and any(
                    not isinstance(item, dict) or "change_id" not in item
                    for item in items
                ):
                    raise ValueError("文件同步服务端返回了无效的 change_id 事件")
                event_contract = "next_since_change_id" in data and all(
                    isinstance(item, dict) and "change_id" in item
                    for item in items
                )
                if not event_contract:
                    # 已部署的旧服务会忽略 since_change_id，并返回 next_since_id。
                    # 兼容读取其 append-only 文件列表，同时保留 v2 事件游标为 0；
                    # 这样服务端升级后，客户端重启即可完整收到改名和删除事件。
                    if not self._legacy_sync:
                        logger.info("文件同步服务端使用旧版 since_id 协议，已自动兼容")
                    self._legacy_sync = True
                    legacy_start = self._legacy_since_id
                    for srv in items:
                        if not isinstance(srv, dict):
                            continue
                        cid = int(srv.get("id") or srv.get("cloud_id") or 0)
                        sha = srv.get("content_sha256") or srv.get("sha256") or ""
                        if cid > 0:
                            self._apply_remote_file(
                                srv,
                                cid,
                                sha,
                                bool(srv.get("is_deleted", False)),
                                parsed,
                            )
                    self._legacy_since_id = int(
                        data.get("next_since_id")
                        or max(
                            [legacy_start]
                            + [
                                int(item.get("id") or item.get("cloud_id") or 0)
                                for item in items
                                if isinstance(item, dict)
                            ]
                        )
                    )
                    if (
                        not items
                        or not data.get("has_more")
                        or self._legacy_since_id <= legacy_start
                    ):
                        break
                    continue

                page_parsed, cursor = self._process_page(items, cursor)
                parsed.extend(page_parsed)
                if not items:
                    cursor = max(cursor, int(data.get("next_since_change_id") or 0))

                # Why: 旧实现从不读 has_more，首次全量同步/长离线恢复时每个同步
                # 周期只推进 100 条，积压追赶极慢。
                if not items or not data.get("has_more"):
                    break
                if cursor < int(data.get("next_since_change_id") or 0):
                    # 本页有待重试事件；同一 tick 重拉只会快速耗尽 5 次重试额度。
                    break
                if cursor <= page_start_cursor:
                    logger.warning("文件拉取本页无进展，停止翻页以免死循环")
                    break
        except Exception as e:
            logger.exception("文件拉取处理异常")
            self.pull_error.emit(str(e), 0)
            return

        self.pull_done.emit(parsed, cursor)

    def _process_page(self, items: list, last_sync_id: int):
        """处理一页云端记录，返回 (parsed, new_cursor)。

        游标使用 append-only 事件的 change_id，不使用文件 id；只对「处理成功」
        或「已放弃重试」的事件推进。旧实现在解析/校验之前
        就先 `max_id = cid`，一旦字段名对不上（后端返回 sha256，这里读
        content_sha256）所有条目都会失败被跳过，而游标已经越过它们 —— 数据
        永久丢失且不可恢复。
        """
        parsed: list[CloudFile] = []
        max_id = last_sync_id
        retryable_ids = []

        for srv in items:
            change_id = int(srv.get("change_id") or srv.get("id") or 0)
            cid = int(srv.get("id") or srv.get("cloud_id") or 0)
            if change_id <= 0:
                raise ValueError("云端文件事件缺少有效 change_id")

            # 后端 /files/sync 的 serializeFileRow() 返回的是 sha256，历史上这里读
            # content_sha256 导致恒为空。两个键都接受，避免再次被契约变更打穿。
            sha = srv.get("content_sha256") or srv.get("sha256") or ""
            is_deleted = bool(srv.get("is_deleted", False))

            ok = False
            if cid > 0:
                try:
                    ok = self._apply_remote_file(srv, cid, sha, is_deleted, parsed)
                except Exception as e:
                    logger.debug(f"处理云端文件条目 {cid} 失败: {e}")

            if ok:
                if change_id > max_id:
                    max_id = change_id
                self._pull_skip.pop(change_id, None)
                continue

            attempts = self._pull_skip.get(change_id, 0) + 1
            self._pull_skip[change_id] = attempts
            if attempts >= self._MAX_PULL_SKIP:
                logger.error(
                    f"云端文件事件 {change_id} 连续 {attempts} 次处理失败，放弃并推进游标"
                )
                self._pull_skip.pop(change_id, None)
                if change_id > max_id:
                    max_id = change_id
            else:
                retryable_ids.append(change_id)

        # 一页中后续条目成功，不能越过前面仍待重试的失败条目。
        if retryable_ids:
            max_id = max(last_sync_id, min(max_id, min(retryable_ids) - 1))
        return parsed, max_id

    def _apply_remote_file(self, srv: dict, cid: int, sha, is_deleted: bool, parsed: list) -> bool:
        """落地单条云端记录，返回是否处理成功。"""
        # 删除事件只需 cloud_id 即可定位。服务端 tombstone 可能不再携带
        # sha，不能先做 SHA 校验，否则游标会越过删除事件但本地记录永久残留。
        if is_deleted:
            existing = self.repo.get_by_cloud_id(cid)
            if existing is None:
                # 本地本来就没有这条，无事可做，游标可以安全推进。
                return True
            if existing.id:
                # 服务端已确认删除，不再标成 pending 回推。
                self.repo.update_meta(
                    existing.id,
                    is_deleted=1,
                    sync_state=FileSyncState.SYNCED.value,
                    last_error=None,
                )
                # update_meta 只改 DB；同步翻 in-memory 对象的 is_deleted，
                # 否则 _on_pull_done 里 `if f.is_deleted` 为假，会错把删除事件发成 file_added。
                existing.is_deleted = True
                self._remove_deleted_copy(existing)
                parsed.append(existing)
            return True

        if not isinstance(sha, str) or re.fullmatch(r"[a-fA-F0-9]{64}", sha) is None:
            return False
        # hashlib.hexdigest() 固定返回小写；入口统一规范化，避免合法的大写
        # SHA-256 在下载完整性校验时被误判。
        sha = sha.lower()
        existing = self.repo.get_by_cloud_id(cid)
        if existing is None:
            existing = self.repo.get_by_sha(sha)
            if existing is not None and existing.cloud_id and cid < existing.cloud_id:
                # 上传重试会生成更大的新 cloud_id；旧代次 update 不能把新记录
                # 回绑到旧 id，否则其后的旧 tombstone 将误删当前文件。
                return True
        if existing is None:
            f = CloudFile(
                cloud_id=cid,
                name=srv.get("name", "unknown"),
                size_bytes=int(srv.get("size_bytes", 0)),
                mime_type=srv.get("mime_type", ""),
                content_sha256=sha,
                mtime=int(srv.get("mtime", 0)),
                device_id=srv.get("device_id", ""),
                device_name=srv.get("device_name", ""),
                created_at=int(srv.get("created_at", int(time.time() * 1000))),
                sync_state=FileSyncState.REMOTE_ONLY.value,
            )
            f.id = self.repo.add_file(f)
            parsed.append(f)
        else:
            # 覆盖元数据（远端为准）
            changes = {
                "cloud_id": cid,
                "name": srv.get("name", existing.name),
                "size_bytes": int(srv.get("size_bytes", existing.size_bytes)),
                "mime_type": srv.get("mime_type", existing.mime_type),
                "mtime": int(srv.get("mtime", existing.mtime)),
            }
            self.repo.update_meta(existing.id, **changes)
            parsed.append(self.repo.get_by_id(existing.id) or existing)
        return True

    # ---------- delete ----------
    def _remove_deleted_copy(self, f: CloudFile) -> None:
        # 相同内容可能已重新导入，活跃记录仍依赖同一个 sha 路径。
        if self.repo.get_by_sha(f.content_sha256) is not None:
            return
        try:
            remove_from_container(f.content_sha256, f.local_path)
        except ValueError:
            logger.warning("文件 %s 的 SHA 无效，跳过清理本地副本", f.id)

    @Slot(int)
    def do_delete(self, local_id: int):
        try:
            f = self.repo.get_by_id(local_id)
            if not f or not f.is_deleted:
                self.delete_finished.emit(local_id, True, "")
                return
            if not f.cloud_id:
                self.repo.update_meta(
                    local_id,
                    sync_state=FileSyncState.SYNCED.value,
                    last_error=None,
                )
                self._remove_deleted_copy(f)
                self.delete_finished.emit(local_id, True, "")
                return

            deleted = self.cloud_api.files_delete(f.cloud_id)
            if not deleted:
                raise CloudAPIError("云端删除未成功", 0)
            self.repo.update_meta(
                local_id,
                sync_state=FileSyncState.SYNCED.value,
                last_error=None,
            )
            self._remove_deleted_copy(f)
            if hasattr(self.entitlement, "record_local_upload"):
                try:
                    self.entitlement.record_local_upload(-int(f.size_bytes or 0))
                except Exception:
                    pass
            self.delete_finished.emit(local_id, True, "")
        except Exception as e:
            logger.warning(
                "云端文件删除失败 local_id=%s: %s",
                local_id,
                e,
            )
            try:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, str(e))
            except Exception:
                pass
            self.delete_finished.emit(local_id, False, str(e))

    # ---------- upload ----------
    @staticmethod
    def _is_interrupted() -> bool:
        thread = QThread.currentThread()
        return bool(thread is not None and thread.isInterruptionRequested())

    @Slot(int)
    def do_upload(self, local_id: int):
        try:
            f = self.repo.get_by_id(local_id)
            if not f or f.is_deleted:
                self.upload_finished.emit(local_id, False, "条目不存在或已删除")
                return
            if not f.local_path or not os.path.exists(f.local_path):
                self.upload_finished.emit(local_id, False, "本地文件缺失")
                return

            # 最后一道付费闸（服务端也会拒，但避免发无用请求）
            ok, reason = self.entitlement.can_upload(f.size_bytes)
            if not ok:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, reason)
                self.upload_finished.emit(local_id, False, reason)
                return

            try:
                meta = {
                    "name": f.name,
                    "size": f.size_bytes,
                    "sha256": f.content_sha256,
                    "mime_type": f.mime_type or "application/octet-stream",
                    "mtime": f.mtime,
                    "device_id": self._device_id,
                    "device_name": self._device_name,
                }
                plan = self.cloud_api.files_request_upload(meta)
            except CloudAPIError as e:
                detail = str(e)
                debug = (e.payload or {}).get("debug")
                sqlstate = (e.payload or {}).get("sqlstate")
                if debug or sqlstate:
                    detail = f"{e} [debug={debug} sqlstate={sqlstate}]"
                logger.warning(
                    "request_upload 失败 local_id=%s name=%s size=%s status=%s: %s",
                    local_id, f.name, f.size_bytes, e.status_code, detail,
                )
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, detail)
                self.upload_finished.emit(local_id, False, detail)
                return

            cloud_id = int(plan.get("cloud_id") or plan.get("file_id") or 0)
            # 每次 request-upload 都是新 session，所有模式均清除旧 ETag。
            self.repo.clear_parts(local_id)
            # 一次 update：cloud_id + SYNCING，避免两次 round-trip
            self.repo.update_meta(
                local_id,
                cloud_id=cloud_id or None,
                sync_state=FileSyncState.SYNCING.value,
                last_error=None,
            )
            # 通知 UI 状态已变：否则 model 里的 CloudFile 仍是 PENDING，
            # ProgressDelegate 永远画不出"同步中"的进度条（只显示"待上传"文字）。
            self.upload_started.emit(local_id)

            mode = plan.get("upload_mode", "single")
            upload_headers = _pick_upload_headers(plan)
            if mode == "exists":
                self.repo.update_meta(
                    local_id, sync_state=FileSyncState.SYNCED.value, last_error=None,
                )
                self.repo.clear_parts(local_id)
                self.upload_finished.emit(local_id, True, "")
                return
            if mode == "multipart":
                self._do_multipart(local_id, f, plan, cloud_id)
            else:
                url = plan.get("upload_url", "")
                if upload_headers is None:
                    upload_headers = {"x-oss-object-acl": "private"}
                upload_kwargs = dict(
                    progress_cb=lambda done, total: self.upload_progress.emit(local_id, done, total),
                    extra_headers=upload_headers,
                )
                try:
                    import inspect
                    if "cancel_check" in inspect.signature(self.cloud_api.upload_file_to_url).parameters:
                        upload_kwargs["cancel_check"] = self._is_interrupted
                except Exception:
                    pass
                etag = self.cloud_api.upload_file_to_url(url, f.local_path, **upload_kwargs)
                # 单段不需 complete，但服务端若返回有效 cloud_id 我们发一次
                if cloud_id > 0:
                    self.cloud_api.files_complete_upload(
                        cloud_id, [{"part_number": 1, "etag": etag}] if etag else [],
                    )
            self.repo.update_meta(
                local_id, sync_state=FileSyncState.SYNCED.value, last_error=None,
            )
            self.repo.clear_parts(local_id)
            self.upload_finished.emit(local_id, True, "")
            if mode != "exists":
                self.entitlement.record_local_upload(f.size_bytes)
        except CloudAPIError as e:
            try:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, str(e))
            except Exception:
                pass
            self.upload_finished.emit(local_id, False, str(e))
        except Exception as e:
            logger.error(f"上传异常 local_id={local_id}: {e}", exc_info=True)
            try:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, str(e))
            except Exception:
                pass
            self.upload_finished.emit(local_id, False, str(e))

    def _do_multipart(self, local_id: int, f: CloudFile, plan: dict, cloud_id: int):
        parts_plan = plan.get("parts") or []
        if not parts_plan:
            raise CloudAPIError("服务端未返回 multipart parts", 0)
        part_size = int(plan.get("part_size") or self.cloud_api.FILE_PART_SIZE)
        if part_size <= 0:
            raise CloudAPIError("服务端返回非法 part_size", 0)
        total = f.size_bytes
        # 签名头可能在 plan 顶层（各 part 共用）或每个 part 里，per-part 优先
        plan_headers = _pick_upload_headers(plan)
        done_before_current = 0
        import inspect
        supports_cancel = False
        try:
            supports_cancel = "cancel_check" in inspect.signature(
                self.cloud_api.upload_file_to_url
            ).parameters
        except Exception:
            pass
        for p in parts_plan:
            if self._is_interrupted():
                raise CloudAPIError("文件上传已取消", 0)
            pn = int(p["part_number"])
            if pn < 1:
                raise CloudAPIError(f"服务端返回非法 part_number: {pn}", 0)
            offset = (pn - 1) * part_size
            if offset < 0 or offset >= total:
                raise CloudAPIError(f"服务端返回越界分片偏移: part={pn} offset={offset}", 0)
            this_size = min(part_size, total - offset)
            if this_size <= 0:
                raise CloudAPIError(f"服务端返回空分片大小: part={pn}", 0)

            snap_done_before = done_before_current

            def _cb(done_in_part, _part_total, _snap=snap_done_before, _total=total):
                # emit 时传入全局进度，便于 UI 渲染整体百分比
                self.upload_progress.emit(local_id, _snap + done_in_part, _total)

            part_headers = _pick_upload_headers(p) or plan_headers
            # OSS multipart 的 UploadPart presigned URL 通常不签 Content-Type，
            # 客户端硬塞会导致签名不匹配 → 403；除非服务端在 upload_headers 里显式指定，否则不发。
            part_ct = (part_headers or {}).get("Content-Type") if part_headers else None
            part_kwargs = dict(
                part_offset=offset, part_size=this_size,
                progress_cb=_cb,
                extra_headers=part_headers,
                default_content_type=part_ct,
            )
            if supports_cancel:
                part_kwargs["cancel_check"] = self._is_interrupted
            etag = self.cloud_api.upload_file_to_url(p["url"], f.local_path, **part_kwargs)
            self.repo.record_part(local_id, pn, etag)
            done_before_current += this_size
            self.upload_progress.emit(local_id, done_before_current, total)

        # complete：读取 DB 里全部 etag
        all_parts = self.repo.get_parts(local_id)
        etags = [{"part_number": pn, "etag": tag} for pn, tag in sorted(all_parts.items())]
        self.cloud_api.files_complete_upload(cloud_id, etags)

    # ---------- download ----------
    @Slot(int)
    def do_download(self, local_id: int):
        try:
            f = self.repo.get_by_id(local_id)
            if not f or not f.cloud_id:
                self.download_finished.emit(local_id, False, "无云端映射")
                return
            url = self.cloud_api.files_get_download_url(f.cloud_id)
            if not url:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, "下载链接为空")
                self.download_finished.emit(local_id, False, "下载链接为空")
                return
            from core.file_storage import sandbox_path_for
            dest = str(sandbox_path_for(f.content_sha256))
            import inspect
            dl_params = set()
            try:
                dl_params = set(inspect.signature(self.cloud_api.download_file_to).parameters.keys())
            except Exception:
                pass
            dl_kwargs = dict(
                progress_cb=lambda done, total: self.download_progress.emit(local_id, done, total),
            )
            if "cancel_check" in dl_params:
                dl_kwargs["cancel_check"] = self._is_interrupted
            if "expected_size" in dl_params and "expected_sha256" in dl_params:
                dl_kwargs["expected_size"] = f.size_bytes
                dl_kwargs["expected_sha256"] = f.content_sha256
                self.cloud_api.download_file_to(url, dest, **dl_kwargs)
            else:
                # 兼容测试 fake API：先写临时文件校验后再原子替换
                import hashlib
                import secrets
                tmp_dest = f"{dest}.verify-{os.getpid()}-{secrets.token_hex(4)}.tmp"
                try:
                    self.cloud_api.download_file_to(url, tmp_dest, **dl_kwargs)
                    if os.path.getsize(tmp_dest) != f.size_bytes:
                        raise CloudAPIError("下载文件大小不匹配", 0)
                    h = hashlib.sha256()
                    with open(tmp_dest, "rb") as fp:
                        while True:
                            chunk = fp.read(1024 * 1024)
                            if not chunk:
                                break
                            h.update(chunk)
                    if h.hexdigest() != f.content_sha256:
                        raise CloudAPIError("下载文件校验和不匹配", 0)
                    os.replace(tmp_dest, dest)
                finally:
                    if os.path.exists(tmp_dest):
                        try:
                            os.unlink(tmp_dest)
                        except OSError:
                            pass

            self.repo.update_meta(
                local_id, local_path=dest, sync_state=FileSyncState.SYNCED.value, last_error=None,
            )
            self.download_finished.emit(local_id, True, "")
        except CloudAPIError as e:
            try:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, str(e))
            except Exception:
                pass
            self.download_finished.emit(local_id, False, str(e))
        except Exception as e:
            logger.error(f"下载异常 local_id={local_id}: {e}", exc_info=True)
            try:
                self.repo.set_sync_state(local_id, FileSyncState.ERROR.value, str(e))
            except Exception:
                pass
            self.download_finished.emit(local_id, False, str(e))


class FileCloudSyncService(QObject):
    """对外的 Qt 服务层：队列管理 + 定时器 + 信号转发。"""

    file_added = Signal(object)       # CloudFile
    file_updated = Signal(object)
    file_deleted = Signal(int)
    upload_progress = Signal(int, int, int)     # (local_id, done, total)
    download_progress = Signal(int, int, int)
    upload_finished = Signal(int, bool, str)
    download_finished = Signal(int, bool, str)
    delete_finished = Signal(int, bool, str)
    inventory_finished = Signal(int, bool, str)  # (loaded, success, message)
    sync_error = Signal(str, int)
    quota_warning = Signal(int, int)            # (used, total)

    _trigger_pull = Signal(int)
    _trigger_upload = Signal(int)
    _trigger_download = Signal(int)
    _trigger_delete = Signal(int)
    _trigger_inventory = Signal()

    _PULL_INTERVAL_MS = 30_000

    def __init__(
        self,
        repository: CloudFileRepository,
        cloud_api: CloudAPIClient,
        entitlement: EntitlementService,
        meta_store: ClipboardRepository,
        parent=None,
    ):
        super().__init__(parent)
        self.repo = repository
        self.cloud_api = cloud_api
        self.entitlement = entitlement
        self._meta = meta_store
        self._state = CloudSyncState.STOPPED

        self._upload_queue: deque = deque(maxlen=_UPLOAD_QUEUE_MAX)
        self._download_queue: deque = deque(maxlen=_DOWNLOAD_QUEUE_MAX)
        # 删除 tombstone 本身只占一个整数，使用无界队列避免批量删除超过
        # maxlen 时静默挤掉尚未提交的云端删除；数据库仍是最终恢复来源。
        self._delete_queue: deque = deque()
        self._pulling = False
        self._uploading = False
        self._downloading = False
        self._deleting = False
        self._inventory_refreshing = False

        self._last_sync_id = self._load_cursor()

        self._worker_thread = QThread(self)
        self._worker = _FileSyncWorker(cloud_api, repository, entitlement)
        self._worker.moveToThread(self._worker_thread)
        self._worker.pull_done.connect(self._on_pull_done)
        self._worker.pull_error.connect(self._on_pull_error)
        self._worker.upload_progress.connect(self.upload_progress)
        self._worker.download_progress.connect(self.download_progress)
        self._worker.upload_started.connect(self._on_upload_started)
        self._worker.upload_finished.connect(self._on_upload_finished)
        self._worker.download_finished.connect(self._on_download_finished)
        self._worker.delete_finished.connect(self._on_delete_finished)
        self._worker.inventory_done.connect(self._on_inventory_done)
        self._worker.inventory_error.connect(self._on_inventory_error)

        self._trigger_pull.connect(self._worker.do_pull, Qt.QueuedConnection)
        self._trigger_upload.connect(self._worker.do_upload, Qt.QueuedConnection)
        self._trigger_download.connect(self._worker.do_download, Qt.QueuedConnection)
        self._trigger_delete.connect(self._worker.do_delete, Qt.QueuedConnection)
        self._trigger_inventory.connect(self._worker.do_inventory, Qt.QueuedConnection)

        self._worker_thread.start()

        self._pull_timer = QTimer(self)
        self._pull_timer.timeout.connect(self._tick_pull)

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._state != CloudSyncState.STOPPED:
            return
        if (self._worker_thread.isRunning()
                and self._worker_thread.isInterruptionRequested()
                and not self._worker_thread.wait(3000)):
            logger.warning("文件云同步 worker 仍在停止中，稍后重试启动")
            return
        if not self._worker_thread.isRunning():
            self._worker_thread.start()
        self._pulling = self._uploading = self._downloading = False
        self._deleting = self._inventory_refreshing = False
        self._upload_queue.clear()
        self._download_queue.clear()
        self._delete_queue.clear()
        self._state = CloudSyncState.RUNNING
        # 启动时扫残留状态入队；删除失败会持久化为 error，下次启动继续重试。
        try:
            for f in self.repo.list_by_states([
                FileSyncState.PENDING.value,
                FileSyncState.SYNCING.value,
                FileSyncState.ERROR.value,
            ]):
                if not f.id:
                    continue
                if f.is_deleted:
                    self._delete_queue.append(f.id)
                elif (
                    f.sync_state != FileSyncState.ERROR.value
                    and f.local_path
                    and os.path.exists(f.local_path)
                ):
                    self._upload_queue.append(f.id)
        except Exception as e:
            logger.debug(f"加载待上传失败: {e}")
        self._pull_timer.start(self._PULL_INTERVAL_MS)
        QTimer.singleShot(500, self._tick_pull)
        QTimer.singleShot(1000, self._drive_queues)
        logger.info("文件云同步服务已启动")

    def stop(self, timeout_ms: int = 3000) -> bool:
        if self._state == CloudSyncState.STOPPED and not self._worker_thread.isRunning():
            return True
        self._state = CloudSyncState.STOPPED
        self._pull_timer.stop()
        self.persist_sync_cursor()
        self._worker_thread.requestInterruption()
        self._worker_thread.quit()
        # 保留尚在请求/写库的 worker，由退出流程继续排空；不可 terminate 事务。
        if not self._worker_thread.wait(max(0, timeout_ms)):
            logger.warning("文件云同步 worker 线程仍在退出，等待当前任务完成")
            return False
        logger.info("文件云同步服务已停止")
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

    # ---------- 公共 API（供 UI / 其它服务调用） ----------

    def enqueue_upload(self, local_id: int) -> None:
        if self._state != CloudSyncState.RUNNING:
            return
        self.repo.set_sync_state(local_id, FileSyncState.PENDING.value)
        if local_id not in self._upload_queue:
            if len(self._upload_queue) >= (self._upload_queue.maxlen or 500):
                logger.warning("文件上传队列已满，将挤出最旧待上传条目")
            self._upload_queue.append(local_id)
        QTimer.singleShot(0, self._drive_queues)

    def enqueue_download(self, local_id: int) -> None:
        if self._state != CloudSyncState.RUNNING:
            return
        if local_id not in self._download_queue:
            if len(self._download_queue) >= (self._download_queue.maxlen or 500):
                logger.warning("文件下载队列已满，将挤出最旧待下载条目")
            self._download_queue.append(local_id)
        QTimer.singleShot(0, self._drive_queues)

    def enqueue_delete(self, local_id: int) -> None:
        """安排已落盘 tombstone 的云端删除；停止态由下次 start() 自动恢复。"""
        if self._state != CloudSyncState.RUNNING:
            return
        if local_id not in self._delete_queue:
            self._delete_queue.append(local_id)
        QTimer.singleShot(0, self._drive_queues)

    def force_sync(self) -> None:
        if self._state == CloudSyncState.RUNNING:
            self._tick_pull()
            self._drive_queues()

    def refresh_inventory(self) -> bool:
        """用户主动读取账号文件；用于修复本地数据库缺项或游标已越过的情况。"""
        if self._state != CloudSyncState.RUNNING or self._inventory_refreshing:
            return False
        if self.cloud_api is None or not self.cloud_api.is_authenticated:
            return False
        self._inventory_refreshing = True
        self._trigger_inventory.emit()
        return True

    def persist_sync_cursor(self) -> None:
        try:
            self._save_cursor()
        except Exception:
            logger.debug("持久化 files 游标失败", exc_info=True)

    # ---------- queue driver ----------

    def _drive_queues(self) -> None:
        if self._state != CloudSyncState.RUNNING:
            return
        # Why 没有整体 early-return：三条管道（上传/下载/删除）各自有独立 busy
        # 标志，逐条判断即可。旧实现写了一行
        # `if self._uploading and self._downloading and self._deleting: return`，
        # 只有三者全部在忙才返回 —— 对结果无任何影响（下面各分支本来就会跳过
        # 忙的管道），纯冗余且误导读者以为需要整体互斥，已删除。
        if not self._uploading and self._upload_queue:
            lid = self._upload_queue.popleft()
            self._uploading = True
            self._trigger_upload.emit(lid)
        if not self._downloading and self._download_queue:
            lid = self._download_queue.popleft()
            self._downloading = True
            self._trigger_download.emit(lid)
        if not self._deleting and self._delete_queue:
            lid = self._delete_queue.popleft()
            self._deleting = True
            self._trigger_delete.emit(lid)

    # ---------- pull ----------

    def _tick_pull(self) -> None:
        if self._state != CloudSyncState.RUNNING or self._pulling:
            return
        if self.cloud_api is None or not self.cloud_api.is_authenticated:
            return
        ok, _ = self.entitlement.can_use_files()
        if not ok:
            return
        self._pulling = True
        self._trigger_pull.emit(self._last_sync_id)

    @Slot(list, int)
    def _on_pull_done(self, items: list, max_id: int):
        if self._state == CloudSyncState.STOPPED:
            return
        self._pulling = False
        if max_id > self._last_sync_id:
            self._last_sync_id = max_id
            try:
                self._save_cursor()
            except Exception:
                logger.debug("保存 files 游标失败", exc_info=True)
        # 发出信号驱动 UI 刷新；自动下载策略：files_auto_download 下小于阈值的自动入队
        s = settings()
        auto = s.files_auto_download
        max_auto = int(s.files_max_autodownload_mb) * (1 << 20)
        for f in items:
            if f.is_deleted:
                self.file_deleted.emit(f.id or 0)
                continue
            self.file_added.emit(f)
            if auto and f.sync_state == FileSyncState.REMOTE_ONLY.value:
                if max_auto == 0 or f.size_bytes <= max_auto:
                    self.enqueue_download(f.id)

    @Slot(str, int)
    def _on_pull_error(self, msg: str, status: int):
        if self._state == CloudSyncState.STOPPED:
            return
        self._pulling = False
        if status == 401:
            self._state = CloudSyncState.AUTH_FAILED
            self._pull_timer.stop()
            self.sync_error.emit("云端认证失败，请重新登录", status)
        else:
            logger.debug(f"文件拉取失败（不阻塞）: {msg}")

    def restart_after_reauth(self) -> None:
        """重新认证后恢复文件同步。"""
        if self._state != CloudSyncState.AUTH_FAILED:
            return
        self._state = CloudSyncState.RUNNING
        self._pull_timer.start()
        self.force_sync()

    @Slot(list, int)
    def _on_inventory_done(self, items: list, skipped: int) -> None:
        self._inventory_refreshing = False
        if self._state != CloudSyncState.RUNNING:
            return
        for f in items:
            if not f.is_deleted:
                self.file_added.emit(f)
        warning = f"{skipped} 条未完成或无效记录未显示" if skipped else ""
        self.inventory_finished.emit(len(items), True, warning)

    @Slot(str)
    def _on_inventory_error(self, message: str) -> None:
        self._inventory_refreshing = False
        if self._state != CloudSyncState.RUNNING:
            return
        self.inventory_finished.emit(0, False, message)

    # ---------- upload/download callbacks ----------

    @Slot(int)
    def _on_upload_started(self, local_id: int):
        if self._state == CloudSyncState.STOPPED:
            return
        f = self.repo.get_by_id(local_id)
        if f:
            self.file_updated.emit(f)

    @Slot(int, bool, str)
    def _on_upload_finished(self, local_id: int, ok: bool, err: str):
        if self._state == CloudSyncState.STOPPED:
            return
        self._uploading = False
        # 不管成功失败，都把当前行刷一遍：失败时 worker 已把 sync_state 翻到 ERROR，
        # UI 靠这次 file_updated 才能把"同步中"的进度条换成"错误 + 原因"。
        f = self.repo.get_by_id(local_id)
        if f:
            self.file_updated.emit(f)
        if not ok:
            self.sync_error.emit(err or "上传失败", 0)
        # 转发给 UI：之前只偷偷把成功刷到 file_updated，失败连信号都不发，
        # 导致 file_list_widget 里对 upload_finished 的订阅形同虚设。
        self.upload_finished.emit(local_id, ok, err)
        QTimer.singleShot(0, self._drive_queues)

    @Slot(int, bool, str)
    def _on_download_finished(self, local_id: int, ok: bool, err: str):
        if self._state == CloudSyncState.STOPPED:
            return
        self._downloading = False
        f = self.repo.get_by_id(local_id)
        if f:
            self.file_updated.emit(f)
        if not ok:
            self.sync_error.emit(err or "下载失败", 0)
        self.download_finished.emit(local_id, ok, err)
        QTimer.singleShot(0, self._drive_queues)

    @Slot(int, bool, str)
    def _on_delete_finished(self, local_id: int, ok: bool, err: str):
        if self._state == CloudSyncState.STOPPED:
            return
        self._deleting = False
        if not ok:
            self.sync_error.emit(err or "云端文件删除失败", 0)
        self.delete_finished.emit(local_id, ok, err)
        QTimer.singleShot(0, self._drive_queues)

    # ---------- cursor ----------

    def _load_cursor(self) -> int:
        raw = self._meta.get_meta(_META_CURSOR_KEY, None)
        try:
            return int(raw) if raw else 0
        except (TypeError, ValueError):
            return 0

    def _save_cursor(self) -> None:
        self._meta.set_meta(_META_CURSOR_KEY, str(self._last_sync_id))
