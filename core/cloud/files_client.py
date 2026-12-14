"""FilesClient：付费文件接口（单段 / multipart 上传 + 下载 + 去重 + 元数据）。

所有 OSS presigned URL 都先过 _validate_storage_url（HttpClient 上）。
单文件硬上限 1 GB（FILE_SIZE_HARD_LIMIT）；超过 32 MB 走 multipart。
"""

from __future__ import annotations

import logging
import os
from typing import Optional, TYPE_CHECKING

import httpx

from urllib.parse import urlparse

from core.cloud.http import CloudAPIError

if TYPE_CHECKING:  # pragma: no cover
    from core.cloud_api import CloudAPIClient

logger = logging.getLogger(__name__)


class FilesClient:
    """文件同步底层 HTTP（与 file_sync_service 配合）。"""

    def __init__(self, facade: "CloudAPIClient"):
        self._facade = facade
        self._http = facade._http

    def files_list(
        self, since_id: int = 0, device_id: str = "", limit: int = 100,
        *, since_change_id: Optional[int] = None,
    ) -> dict:
        """增量拉取；新客户端用事件游标，保留旧 ID 游标调用契约。"""
        params = {"device_id": device_id, "limit": limit}
        if since_change_id is None:
            params["since_id"] = since_id
        else:
            params["since_change_id"] = since_change_id
        response = self._facade._request(
            "GET", "/api/v1/files/sync",
            params=params,
        )
        return response.json()

    def files_get_quota(self) -> dict:
        """返回 {plan, quota_bytes, used_bytes, max_file_size_bytes}"""
        response = self._facade._request("GET", "/api/v1/files/quota")
        return response.json()

    def files_list_page(self, page: int, per_page: int = 100) -> dict:
        """列出当前登录账号的云端文件，供文件管理页补齐本地缺失的记录。"""
        response = self._facade._request(
            "GET", "/api/v1/files/sync",
            params={"page": page, "per_page": per_page},
        )
        return response.json()

    def files_request_upload(self, meta: dict) -> dict:
        """请求上传位点。服务端按 size 决定单段 / multipart，并返回 presigned URL（仅 OSS）。
        meta 必须包含 name / size / sha256；可选 mime_type / device_id / device_name。
        返回示例（单段）:
          {"file_id": 123, "cloud_id": 123, "upload_mode": "single",
           "upload_url": "...", "expires_at": 1712345678}
        multipart:
          {"file_id": 123, "cloud_id": 123, "upload_mode": "multipart",
           "parts": [{"part_number": 1, "url": "..."}, ...],
           "complete_url": "...", "expires_at": ...}
        """
        if int(meta.get("size", 0)) > self._http.FILE_SIZE_HARD_LIMIT:
            raise CloudAPIError("单文件不能超过 1 GB", 413)
        response = self._facade._request("POST", "/api/v1/files/upload", json=meta)
        return response.json()

    def files_complete_upload(self, cloud_id: int, etags: list) -> dict:
        """multipart 完成：上报每一段 etag，服务端确认并落 meta。"""
        response = self._facade._request(
            "POST", f"/api/v1/files/{cloud_id}/complete", json={"parts": etags},
        )
        return response.json()

    def files_get_download_url(self, cloud_id: int) -> str:
        response = self._facade._request("GET", f"/api/v1/files/{cloud_id}/download-url")
        return response.json().get("url", "")

    def files_update_meta(self, cloud_id: int, patch: dict) -> dict:
        response = self._facade._request("PATCH", f"/api/v1/files/{cloud_id}", json=patch)
        return response.json()

    def files_delete(self, cloud_id: int) -> bool:
        try:
            self._facade._request("DELETE", f"/api/v1/files/{cloud_id}")
            return True
        except CloudAPIError as e:
            # 服务端已删除的同账号文件会返回幂等成功。404 也可能表示文件属于
            # 其他账号/团队成员，不能当作成功，否则会误清理本地副本。
            if e.status_code == 404:
                raise
            logger.warning(f"删除云端文件失败 (cloud_id={cloud_id}): {e}")
            return False

    def upload_file_to_url(
        self,
        url: str,
        file_path: str,
        part_offset: int = 0,
        part_size: Optional[int] = None,
        progress_cb=None,
        extra_headers: Optional[dict] = None,
        default_content_type: Optional[str] = "application/octet-stream",
        cancel_check=None,
    ) -> str:
        """向 OSS presigned URL 发 PUT（支持分片）。

        - part_offset / part_size: multipart 切片位置；None 表示整个文件
        - progress_cb(sent_in_this_call, total_in_this_call): 每约 200 ms 或 1 MB 调用一次
        - default_content_type: 默认加在请求头里的 Content-Type；传 None 表示不发。
          OSS multipart UploadPart 的 presigned URL 通常不把 Content-Type 纳入签名，
          此时客户端若硬加会导致 V4 SignatureDoesNotMatch。
        返回响应 header 的 ETag（去引号）；非 2xx 抛 CloudAPIError。
        """
        if not self._http._validate_storage_url(
            url, self._http._ALLOWED_UPLOAD_DOMAINS, allow_api_host=False,
        ):
            # Why 只报 host：完整 presigned URL 的查询串里带签名与 AccessKeyId，
            # 这个异常文本最终会被写进 cloud_files.last_error / 日志 / UI，
            # 泄露后攻击者可在过期前直接 PUT。
            host = urlparse(url).hostname or "<unknown>"
            logger.error(f"上传域名被拒绝: host={host}")
            raise CloudAPIError(f"上传域名被拒绝: {host}", 0)

        size = os.path.getsize(file_path) if part_size is None else int(part_size)

        import time as _time
        sent = 0
        last_emit_ts = 0.0
        last_emit_sent = 0

        def _iter():
            nonlocal sent, last_emit_ts, last_emit_sent
            remaining = size
            chunk_bytes = 1 << 20  # 1 MB
            with open(file_path, "rb") as fp:
                if part_offset:
                    fp.seek(int(part_offset))
                while remaining > 0:
                    if cancel_check is not None and cancel_check():
                        raise CloudAPIError("文件上传已取消", 0)
                    want = min(chunk_bytes, remaining)
                    data = fp.read(want)
                    if not data:
                        break
                    remaining -= len(data)
                    sent += len(data)
                    now = _time.monotonic()
                    if progress_cb is not None and (
                        now - last_emit_ts >= 0.2 or sent - last_emit_sent >= chunk_bytes
                    ):
                        try:
                            progress_cb(sent, size)
                        except Exception:
                            pass
                        last_emit_ts = now
                        last_emit_sent = sent
                    yield data

        request_headers = httpx.Headers({"Content-Length": str(size)})
        if default_content_type:
            request_headers["Content-Type"] = default_content_type
        if extra_headers:
            for key, value in extra_headers.items():
                if value is None:
                    continue
                request_headers[str(key)] = str(value)

        host = urlparse(url).hostname or "<unknown>"
        try:
            with self._http.connection() as client:
                resp = client.put(
                    url,
                    content=_iter(),
                    headers=request_headers,
                    timeout=httpx.Timeout(connect=10.0, read=120.0, write=300.0, pool=300.0),
                )
        except CloudAPIError:
            raise
        except httpx.HTTPError as e:
            raise CloudAPIError(f"OSS 上传失败 ({type(e).__name__}, host={host})", 0)

        if not (200 <= resp.status_code < 300):
            raise CloudAPIError(
                f"OSS 上传返回 {resp.status_code}: {resp.text[:200]}", resp.status_code,
            )
        # 发完最后一次进度，确保 UI 走到 100%
        if progress_cb is not None:
            try:
                progress_cb(size, size)
            except Exception:
                pass
        etag = resp.headers.get("ETag") or resp.headers.get("etag") or ""
        return etag.strip('"')

    def download_file_to(
        self,
        url: str,
        dest_path: str,
        progress_cb=None,
        *,
        cancel_check=None,
        max_bytes: Optional[int] = None,
        expected_size: Optional[int] = None,
        expected_sha256: Optional[str] = None,
    ) -> int:
        """从 presigned URL 流式下载到本地文件；先校验大小与 SHA-256 再原子替换目标文件。"""
        if not self._http._validate_storage_url(url, self._http._ALLOWED_DOWNLOAD_DOMAINS):
            host = urlparse(url).hostname or "<unknown>"
            logger.error(f"下载域名被拒绝: host={host}")
            raise CloudAPIError(f"下载域名被拒绝: {host}", 0)

        import hashlib as _hashlib
        import secrets as _secrets
        import time as _time

        hard_limit = max_bytes if max_bytes is not None else self._http.FILE_SIZE_HARD_LIMIT
        if expected_size is not None and expected_size > 0:
            hard_limit = min(hard_limit, int(expected_size))
        total_bytes = 0
        expected = 0
        last_emit_ts = 0.0
        last_emit = 0
        tmp_path = f"{dest_path}.dl-{os.getpid()}-{_secrets.token_hex(4)}.tmp"
        hasher = _hashlib.sha256() if expected_sha256 else None
        host = urlparse(url).hostname or "<unknown>"
        _success = False
        try:
            with self._http.connection() as client, client.stream(
                "GET", url,
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=300.0),
                follow_redirects=False,
            ) as resp:
                if not (200 <= resp.status_code < 300):
                    raise CloudAPIError(
                        f"OSS 下载返回 {resp.status_code}", resp.status_code,
                    )
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    expected = int(cl)
                    if expected > hard_limit:
                        raise CloudAPIError(f"下载文件大小超过上限 ({expected} > {hard_limit})", 0)
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_bytes(1 << 20):
                        if cancel_check is not None and cancel_check():
                            raise CloudAPIError("文件下载已取消", 0)
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > hard_limit:
                            raise CloudAPIError(f"下载文件大小超过上限 ({hard_limit} bytes)", 0)
                        f.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        now = _time.monotonic()
                        if progress_cb is not None and (
                            now - last_emit_ts >= 0.2
                            or total_bytes - last_emit >= (1 << 20)
                        ):
                            try:
                                progress_cb(total_bytes, expected or total_bytes)
                            except Exception:
                                pass
                            last_emit_ts = now
                            last_emit = total_bytes
            if expected_size is not None and total_bytes != int(expected_size):
                raise CloudAPIError("下载文件大小不匹配", 0)
            if hasher is not None and expected_sha256:
                if hasher.hexdigest().lower() != expected_sha256.lower():
                    raise CloudAPIError("下载文件校验和不匹配", 0)
            os.replace(tmp_path, dest_path)
            _success = True
        except CloudAPIError:
            raise
        except httpx.HTTPError as e:
            raise CloudAPIError(f"OSS 下载网络错误 ({type(e).__name__}, host={host})", 0)
        finally:
            if not _success:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        if progress_cb is not None:
            try:
                progress_cb(total_bytes, expected or total_bytes)
            except Exception:
                pass
        return total_bytes
