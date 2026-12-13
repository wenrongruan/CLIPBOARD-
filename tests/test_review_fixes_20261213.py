"""2026-12-13 全项目审查修复回归测试。

覆盖核心 P0/P1/P2 修复点：
1. 账号作用域隔离与登出/切号清理（account_scope、ShareService、upload_floor）
2. 插件代理防 __self__ 逃逸、敏感方法禁止、URL 路径编码、clipboard.write 权限、商店安装包安全
3. HttpClient 错峰 401 刷新、登出竞态、_validate_storage_url 加固
4. FileCloudSyncService 软删重导 cloud_id 释放
5. ClipboardQuery MySQL timeline / QueryParseError 降级 / ReDoS 防护、DatabaseMigrator DictCursor
6. secure_store DPAPI 不可解密抛错、file_storage sha_stem 校验、analytics 已知事件白名单
7. LAN decode_clip 截断 PNG、ClipboardBridge 空 mimeData、VideoDecodeWorker 原子切流
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _make_text_item(text: str, device_id: str, device_name: str, space_id: str | None = None):
    from core.models import TextClipboardItem
    from utils.hash_utils import compute_content_hash

    return TextClipboardItem(
        text_content=text,
        content_hash=compute_content_hash(text),
        preview=text[:100],
        device_id=device_id,
        device_name=device_name,
        space_id=space_id,
    )


# ==================== 1. 账号隔离与 ShareService ====================

def test_account_scope_clear_and_bind_isolates_accounts(tmp_path):
    from config import update_settings
    from core.account_scope import (
        UPLOAD_FLOOR_META_KEY,
        bind_account_scope,
        clear_account_scoped_state,
    )
    from core.database import DatabaseManager
    from core.repository import ClipboardRepository
    from core.share_service import ShareService
    from core.space_service import SpaceService

    update_settings(device_id="dev-local", device_name="LocalMac")
    db = DatabaseManager(str(tmp_path / "scope.db"))
    repo = ClipboardRepository(db)
    spaces = SpaceService(repo)

    # 账号 A：本地条目 + 远端个人条目 + 团队空间 + 团队条目 + 分享链接
    assert bind_account_scope(db, "alice@example.com") is False
    sp = spaces.create_space("Team A", type_="team", owner_user_id="u-alice")

    local_item = _make_text_item("local text", "dev-local", "LocalMac")
    local_id = repo.add_item(local_item)
    repo.set_cloud_id(local_id, 1001)

    remote_item = _make_text_item("remote text", "dev-other", "OtherPC")
    remote_id = repo.add_item(remote_item)
    repo.set_cloud_id(remote_id, 1002)

    team_item = _make_text_item("team secret", "dev-local", "LocalMac", space_id=sp.id)
    repo.add_item(team_item)

    api_a = SimpleNamespace(is_authenticated=True, user_id="u-alice")
    share_a = ShareService(repo, lambda: api_a, allow_local_simulation=True)
    share_a.create_share_link(sp.id, [local_id], 3600)
    assert len(share_a.list_my_share_links()) == 1

    # 切到账号 B：触发清理，保留本机条目但剥离 cloud_id 并记录 upload_floor
    switched = bind_account_scope(db, "bob@example.com", space_service=spaces)
    assert switched is True
    assert spaces.list_spaces() == []
    remaining, _ = repo.get_items(page=0, page_size=50)
    assert [it.text_content for it in remaining] == ["local text"]
    assert remaining[0].cloud_id is None

    def read_floor(conn):
        row = db.fetch_one(conn, "SELECT value FROM app_meta WHERE key = ?", (UPLOAD_FLOOR_META_KEY,))
        return int(row["value"]) if row else 0

    assert db.execute_read(read_floor) >= local_id

    # 登出清理后，未认证 ShareService 返回空列表而不是泄露记录
    clear_account_scoped_state(db, space_service=spaces)
    share_unauth = ShareService(repo, lambda: SimpleNamespace(is_authenticated=False, user_id=""))
    assert share_unauth.list_my_share_links() == []
    db.close()


def test_share_service_revoke_propagates_non_404_error(tmp_path):
    from core.cloud_api import CloudAPIError
    from core.database import DatabaseManager
    from core.repository import ClipboardRepository
    from core.share_service import ShareService

    db = DatabaseManager(str(tmp_path / "share.db"))
    repo = ClipboardRepository(db)

    class FailingAPI:
        is_authenticated = True
        user_id = "u-1"

        def create_share_link(self, **kwargs):
            return {
                "id": "sl-1",
                "token": "tok-1",
                "share_url": "https://www.jlike.com/s/tok-1",
                "expires_at": int(time.time() * 1000) + 60000,
            }

        def revoke_share_link(self, share_id):
            raise CloudAPIError("network down", status_code=503)

    svc = ShareService(repo, lambda: FailingAPI())
    link = svc.create_share_link("", [1], 3600)
    with pytest.raises(CloudAPIError):
        svc.revoke_share_link(link["id"])
    # 远端撤销失败时本地缓存不得被静默删除
    assert len(svc.list_my_share_links()) == 1
    db.close()


# ==================== 2. 插件沙箱与商店安全 ====================

def test_plugin_cloud_proxy_blocks_self_escape_and_sensitive_methods():
    from core.cloud_api import CloudAPIClient
    from core.plugin_manager import _make_plugin_cloud_client_proxy

    raw_client = CloudAPIClient("https://api.example.com")
    proxy = _make_plugin_cloud_client_proxy(raw_client, ["network", "credits"])

    # 允许的方法不能通过 __self__ 逃逸拿到原始 client
    fn = proxy.auth.ai_generate
    assert callable(fn)
    assert not hasattr(fn, "__self__")

    # 认证和破坏性/团队写方法一律禁止插件调用
    for forbidden in (
        "login",
        "register",
        "logout",
        "refresh_token",
        "delete_item",
        "create_space",
        "delete_space",
        "invite_space_member",
        "create_share_link",
        "revoke_share_link",
    ):
        with pytest.raises(PermissionError):
            getattr(proxy, forbidden)


def test_quote_path_segment_rejects_path_traversal():
    from core.cloud.http import CloudAPIError, quote_path_segment

    with pytest.raises(CloudAPIError):
        quote_path_segment("../admin/delete?x=1#frag")
    with pytest.raises(CloudAPIError):
        quote_path_segment("..")
    with pytest.raises(CloudAPIError):
        quote_path_segment("a/b")
    assert quote_path_segment("space_123-abc") == "space_123-abc"


def test_plugin_store_rejects_untrusted_url_and_bad_sha256(tmp_path, monkeypatch):
    from ui.settings.plugins_tab import _PluginInstallThread

    # 仅允许 HTTPS 且同源或 api_host 子域
    t_ok = _PluginInstallThread("https://jlike.com", "demo", "https://cdn.jlike.com/plugins/demo.zip", str(tmp_path))
    assert t_ok._resolve_and_validate_url() == "https://cdn.jlike.com/plugins/demo.zip"

    t_same = _PluginInstallThread("https://www.jlike.com", "demo", "/api/plugins/download/demo", str(tmp_path))
    assert t_same._resolve_and_validate_url() == "https://www.jlike.com/api/plugins/download/demo"

    t_http = _PluginInstallThread("https://www.jlike.com", "demo", "http://www.jlike.com/plugins/demo.zip", str(tmp_path))
    with pytest.raises(ValueError):
        t_http._resolve_and_validate_url()

    t_evil = _PluginInstallThread("https://www.jlike.com", "demo", "https://evil.example.com/demo.zip", str(tmp_path))
    with pytest.raises(ValueError):
        t_evil._resolve_and_validate_url()

    # 校验 sha256 不匹配被拒绝
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/manifest.json", json.dumps({"id": "demo", "entry_point": "plugin.py"}))
    payload = buf.getvalue()

    class _FakeResp:
        status_code = 200
        headers = {"content-length": str(len(payload))}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self, chunk_size=65536):
            yield payload

    import httpx

    monkeypatch.setattr(httpx, "stream", lambda *args, **kwargs: _FakeResp())
    errors = []
    worker = _PluginInstallThread(
        "https://www.jlike.com",
        "demo",
        "https://www.jlike.com/api/plugins/download/demo",
        str(tmp_path),
        expected_sha256="0" * 64,
    )
    worker.error.connect(lambda pid, msg: errors.append((pid, msg)))
    worker.run()
    assert errors
    assert errors[0][0] == "demo"
    assert "校验" in errors[0][1] or "sha" in errors[0][1].lower()


def test_plugin_action_controller_enforces_clipboard_write_permission(qapp):
    from PySide6.QtCore import QObject
    from core.models import ContentType
    from core.plugin_api import PluginResult, PluginResultAction
    from ui.controllers.plugin_action_controller import PluginActionController

    class _FakePluginManager:
        def __init__(self, perms):
            self._perms = perms

        def get_plugin_permissions(self, plugin_id):
            return list(self._perms)

    feedback = []

    class _FakeMainWindow(QObject):
        def __init__(self, ctx):
            super().__init__()
            self.plugin_manager = ctx.plugin_manager
            self.clipboard_monitor = ctx.clipboard_monitor
            self.repository = ctx.repository
            self.copy_feedback_label = MagicMock()
            self.copy_feedback_timer = MagicMock()

    ctx = SimpleNamespace(
        plugin_manager=_FakePluginManager([]),
        clipboard_monitor=MagicMock(),
        repository=MagicMock(),
    )
    mw = _FakeMainWindow(ctx)
    ctrl = PluginActionController(mw, ctx)
    ctrl.show_plugin_feedback = lambda msg, obj_name="": feedback.append(msg)
    res = PluginResult(
        success=True,
        content_type=ContentType.TEXT,
        text_content="hijacked",
        action=PluginResultAction.COPY,
    )
    res._source_plugin_id = "untrusted_plugin"
    ctrl.on_plugin_finished(res, _make_text_item("orig", "d1", "Mac"))
    ctx.clipboard_monitor.set_clipboard.assert_not_called()
    assert len(feedback) == 1 and ("权限" in feedback[0] or "clipboard.write" in feedback[0])


# ==================== 3. HttpClient 与存储 URL 加固 ====================

def test_http_client_validate_storage_url_hardening():
    from core.cloud.http import HttpClient

    domains = {"oss-cn-hangzhou.aliyuncs.com"}
    client = HttpClient("")
    assert client._validate_storage_url("https://evil.com/file.bin", domains) is False

    client2 = HttpClient("https://api.example.com")
    # 拒绝 userinfo
    assert client2._validate_storage_url("https://user:pass@api.example.com/file.bin", domains) is False
    # 拒绝非标准端口
    assert client2._validate_storage_url("https://api.example.com:8443/file.bin", domains) is False
    # allow_api_host=False 拒绝回打 API 主机
    assert client2._validate_storage_url("https://api.example.com/upload", domains, allow_api_host=False) is False
    # 合法 OSS 域名允许上传
    assert client2._validate_storage_url("https://bucket.oss-cn-hangzhou.aliyuncs.com/obj", domains, allow_api_host=False) is True


def test_http_client_staggered_401_and_logout_during_refresh(monkeypatch):
    from core.cloud.http import HttpClient

    client = HttpClient("https://api.example.com")
    client._access_token = "tok-old"
    client._refresh_token_str = "ref-old"
    refresh_calls = 0

    def fake_post(path, **kwargs):
        nonlocal refresh_calls
        refresh_calls += 1
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"token": "tok-new", "refresh_token": "ref-new"}
        return resp

    def fake_save_tokens(access, refresh):
        client._access_token = access
        client._refresh_token_str = refresh

    monkeypatch.setattr(client._client, "post", fake_post)
    monkeypatch.setattr(client, "_save_tokens", fake_save_tokens)

    # 第一次刷新成功，换成 tok-new
    assert client.refresh_token(expected_token="tok-old") is True
    assert client._access_token == "tok-new"
    # 错峰旧请求带着 expected_token="tok-old" 进来，直接复用 tok-new 不再次打刷新接口
    assert client.refresh_token(expected_token="tok-old") is True
    assert refresh_calls == 1

    # 刷新过程中用户登出：不得复活旧令牌
    def slow_post(path, **kwargs):
        client.clear_local_session()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"token": "tok-zombie", "refresh_token": "ref-zombie"}
        return resp

    client._access_token = "tok-2"
    client._refresh_token_str = "ref-2"
    monkeypatch.setattr(client._client, "post", slow_post)
    assert client.refresh_token(expected_token="tok-2") is False
    assert client.is_authenticated is False


# ==================== 4. 文件同步仓库与下载安全 ====================

def test_file_repository_releases_soft_deleted_cloud_id(tmp_path):
    from core.database import DatabaseManager
    from core.file_models import CloudFile, FileSyncState
    from core.file_repository import CloudFileRepository

    db = DatabaseManager(str(tmp_path / "files.db"))
    repo = CloudFileRepository(db)
    now = int(time.time() * 1000)

    f1 = CloudFile(
        cloud_id=42,
        name="a.txt",
        size_bytes=5,
        content_sha256="a" * 64,
        mtime=now,
        device_id="d1",
        created_at=now,
        sync_state=FileSyncState.SYNCED.value,
    )
    id1 = repo.add_file(f1)
    assert repo.mark_deleted(id1) is True

    f2 = CloudFile(
        name="a.txt",
        size_bytes=5,
        content_sha256="a" * 64,
        mtime=now + 1,
        device_id="d1",
        created_at=now + 1,
        sync_state=FileSyncState.PENDING.value,
    )
    id2 = repo.add_file(f2)
    # 绑定同一个 cloud_id 到新行不得触发 UNIQUE 约束死锁
    assert repo.update_meta(id2, cloud_id=42, sync_state=FileSyncState.SYNCED.value) is True
    assert repo.get_by_id(id1).cloud_id is None
    assert repo.get_by_id(id2).cloud_id == 42
    db.close()


# ==================== 5. ClipboardQuery / DB Migrations / Storage ====================

def test_clipboard_query_timeline_mysql_and_search_fallback(tmp_path):
    from core.database import DatabaseManager
    from core.db.clipboard_dao import ClipboardDAO
    from core.db.clipboard_query import ClipboardQuery
    from core.repository import ClipboardRepository

    # MySQL 方言下 get_timeline 不得包含原生 %Y（PyMySQL 占位符冲突）
    captured_sql = []

    class _FakeMySQLDB:
        is_mysql = True

        def execute_read(self, op):
            return op(None)

        def fetch_all(self, conn, sql, params=()):
            captured_sql.append(sql)
            return []

    fake_db = _FakeMySQLDB()
    q_mysql = ClipboardQuery(fake_db, ClipboardDAO(fake_db))
    assert q_mysql.get_timeline(0, 10**13) == []
    assert captured_sql and "%Y" not in captured_sql[0]

    # SQLite 下 search_by_keyword 遇到非法引号查询降级不崩溃，ReDoS 嵌套量词被拒绝
    db = DatabaseManager(str(tmp_path / "query.db"))
    repo = ClipboardRepository(db)
    repo.add_item(_make_text_item('hello "unclosed quote', "d1", "Mac"))
    items, total = repo.search_by_keyword('"unclosed')
    assert len(items) == 1 and total == 1
    redos_items, redos_total = repo.search_by_keyword("regex:(a+)+$")
    assert redos_items == [] and redos_total == 0
    db.close()


def test_db_migrations_handles_dict_cursor_rows(tmp_path):
    from core.db_migrations import DatabaseMigrator

    class _FakeCursor:
        def execute(self, sql, params=None):
            return None

        def fetchall(self):
            return [{"version": "v3_4_0_spaces_tags"}, {"version": "v3_5_0_extra"}]

        def close(self):
            return None

    class _DictConn:
        def cursor(self):
            return _FakeCursor()

    migrator = DatabaseMigrator(_DictConn(), tmp_path, "mysql")
    versions = migrator.get_applied_versions()
    assert versions == {"v3_4_0_spaces_tags", "v3_5_0_extra"}


def test_secure_store_unreadable_dpapi_raises_error(monkeypatch):
    from utils import secure_store

    monkeypatch.setattr(secure_store, "can_use_keyring", lambda: False)
    monkeypatch.setattr(secure_store, "_dpapi_decrypt", lambda raw: None)
    monkeypatch.setattr(secure_store, "_read_from_config", lambda key: "dpapi:AAAA")
    with pytest.raises(secure_store.CredentialDecryptError):
        secure_store.retrieve_credential("mysql_password")


def test_file_storage_materialize_sanitizes_sha_stem(tmp_path, monkeypatch):
    from core.file_storage import materialize_for_open

    monkeypatch.setattr("config.get_files_local_dir", lambda: tmp_path)
    real_src = tmp_path / "normal.bin"
    real_src.write_bytes(b"hello")
    out = Path(materialize_for_open(str(real_src), "../evil.txt"))
    assert out.exists()
    assert str(out.resolve()).startswith(str((tmp_path / "open_view").resolve()))


def test_analytics_mark_first_ignores_unknown_events(tmp_path):
    from core.analytics import FIRST_WAKE, _LocalAnalytics

    a = _LocalAnalytics()
    a._path = tmp_path / "analytics.json"
    assert a.mark_first("arbitrary_untrusted_key") is False
    assert a.mark_first(FIRST_WAKE) is True
    assert a.mark_first(FIRST_WAKE) is False
    snap = a.snapshot()
    assert "arbitrary_untrusted_key" not in snap["first"]
    assert FIRST_WAKE in snap["first"]


# ==================== 6. LAN 与远程桌面边界 ====================

def test_lan_decode_clip_rejects_truncated_png():
    from core.lan.network import decode_clip

    # 8 字节 PNG 头但不足 24 字节 IHDR：拒绝并抛 ValueError
    with pytest.raises(ValueError):
        decode_clip(b"i", b"\x89PNG\r\n\x1a\nshort")


def test_lan_clipboard_bridge_handles_null_mime_data():
    from core.lan.clipboard import ClipboardBridge

    class _FakeSignal:
        def connect(self, fn):
            pass

        def disconnect(self, fn):
            pass

    class _NullClipboard:
        dataChanged = _FakeSignal()

        def mimeData(self):
            return None

        def setText(self, text):
            self.last_text = text

        def text(self):
            return getattr(self, "last_text", "")

        def setImage(self, image):
            self.last_image = image

    cb = _NullClipboard()
    applied = []

    def _apply_lan(val, rev):
        cb.setText(val)
        applied.append(val)

    monitor = SimpleNamespace(
        clipboard=cb,
        is_excluded_source_app=lambda: False,
        apply_lan_clipboard=_apply_lan,
        _last_text="",
        _last_image_hash="",
    )
    bridge = ClipboardBridge(monitor=monitor, send=lambda *args: None)
    # mimeData() 为 None 时 poll() 不应抛 AttributeError，apply() 正常工作
    bridge.poll()
    assert bridge.apply("text", "hello", 5) is True
    assert applied == ["hello"]


def test_lan_video_decode_worker_set_stream_preserves_fifo():
    from core.lan.video import VideoDecodeWorker

    worker = VideoDecodeWorker(
        on_frame_ready=lambda: None,
        on_request_keyframe=lambda: None,
    )
    worker.enqueue(1, 1, 100, b"old-1")
    worker.enqueue(2, 1, 200, b"new-a")
    worker.enqueue(2, 0, 233, b"new-b")
    worker.set_stream(2)
    assert worker._queue.qsize() == 2
    first = worker._queue.get_nowait()
    second = worker._queue.get_nowait()
    assert first[4] == b"new-a"
    assert second[4] == b"new-b"
