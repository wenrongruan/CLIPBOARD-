"""云同步重构的回归测试：共用上传载荷、空闲唤醒、文件传输取消与目录刷新。"""

import hashlib
import ssl
import time
from unittest.mock import MagicMock

import httpx
import pytest

from core.cloud_api import CloudAPIClient
from core.cloud_sync_service import CloudSyncService, CloudSyncState, _SyncWorker
from core.database import DatabaseManager
from core.file_models import CloudFile, FileSyncState
from core.file_repository import CloudFileRepository
from core.file_sync_service import FileCloudSyncService, _FileSyncWorker
from core.models import ImageClipboardItem, TextClipboardItem
from core.repository import ClipboardRepository

OSS_URL = "https://oss-cn-shanghai.aliyuncs.com/bucket/file.bin?sig=1"


def wait_until(predicate, qapp, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "未在期限内完成"


@pytest.fixture
def db(tmp_path):
    manager = DatabaseManager(str(tmp_path / "cloud.db"))
    yield manager
    manager.close()


# ---------- 剪贴板同步 ----------

@pytest.mark.parametrize("space", [None, "team-1"])
def test_push_and_starred_sync_send_identical_payload(db, space):
    """两条上传路径共用载荷构造，线上请求的字段与顺序都不能变。"""
    repo = ClipboardRepository(db)
    item = TextClipboardItem(
        text_content="正文", content_hash="h1", preview="", device_id="d", device_name="n",
        created_at=7, is_starred=True, space_id=space, source_app="App", source_title="标题",
    )
    item.id = repo.add_item(item)
    repo.tag_service.apply_tag_names(item.id, space or "", ["工作"])
    api = MagicMock()
    api.upload_items.return_value = []
    worker = _SyncWorker(api, repo)

    worker.do_push(space, [item])
    worker.do_starred_sync()

    pushed, starred = (call.args[0] for call in api.upload_items.call_args_list)
    expected = {
        "content_type": "text", "text_content": "正文", "content_hash": "h1", "preview": "",
        "device_id": "d", "device_name": "n", "created_at": 7, "is_starred": True,
    }
    if space:
        expected["space_id"] = space
    expected.update(source_app="App", source_title="标题", tags=["工作"])
    assert pushed == starred == [expected]
    assert list(pushed[0]) == list(expected)


def test_push_keeps_confirmed_items_when_one_image_fails(db):
    repo = ClipboardRepository(db)
    text = TextClipboardItem(text_content="t", content_hash="t", device_id="d", created_at=1)
    good = ImageClipboardItem(image_data=b"good", content_hash="good", device_id="d", created_at=2)
    bad = ImageClipboardItem(image_data=b"bad", content_hash="bad", device_id="d", created_at=3)
    for item in (text, good, bad):
        item.id = repo.add_item(item)
    api = MagicMock()
    api.upload_items.return_value = [
        {"id": n, "content_hash": item.content_hash} for n, item in enumerate((text, good, bad), 11)
    ]
    worker = _SyncWorker(api, repo)

    def upload(item, _server_id):
        if item.content_hash == "bad":
            raise RuntimeError("boom")

    worker._upload_image_for_item = upload
    errors, done = [], []
    worker.push_error.connect(lambda *args: errors.append(args))
    worker.push_done.connect(lambda *args: done.append(args))

    worker.do_push(None, [text, good, bad])

    assert not done
    assert errors == [(None, "boom", 0, [bad])]
    assert [repo.get_item_by_id(i.id).cloud_id for i in (text, good, bad)] == [11, 12, None]


def test_idle_image_retry_does_not_wake_worker(db, qapp):
    service = CloudSyncService(ClipboardRepository(db), MagicMock())
    service._transition(CloudSyncState.RUNNING)
    rounds = []
    service._worker.image_retry_done.connect(lambda: rounds.append(1))
    try:
        # 队列未加载时必须先唤醒一次，重启前遗留的图片才有机会补拉。
        service._retry_images()
        assert service._image_retry_inflight
        wait_until(lambda: rounds and not service._image_retry_inflight, qapp)

        service._retry_images()
        assert not service._image_retry_inflight

        service._worker._image_retries[(None, 1)] = {
            "item": {"id": 1}, "attempts": 0, "next_attempt_at": time.time() + 60,
        }
        service._retry_images()
        assert service._image_retry_inflight
        wait_until(lambda: len(rounds) == 2, qapp)
    finally:
        service.stop()


@pytest.mark.parametrize("report", [
    lambda s: s._on_pull_error(None, "x", 401),
    lambda s: s._on_push_error(None, "x", 401, []),
])
def test_auth_failure_stops_every_timer(db, report):
    service = CloudSyncService(ClipboardRepository(db), MagicMock())
    service._transition(CloudSyncState.RUNNING)
    timers = [service._pull_timer, service._push_timer, service._upload_timer,
              service._image_retry_timer]
    for timer in timers:
        timer.start(60_000)
    try:
        report(service)
        assert service.state is CloudSyncState.AUTH_FAILED
        assert not any(timer.isActive() for timer in timers)
    finally:
        service.stop()


# ---------- HTTP 底盘 ----------

def test_http_client_shares_one_verifying_ssl_context(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    created = []
    original = httpx.create_ssl_context
    monkeypatch.setattr(
        httpx, "create_ssl_context",
        lambda *a, **k: created.append(original(*a, **k)) or created[-1],
    )
    client = CloudAPIClient("https://sync.example.com")
    try:
        assert len(created) == 1
        assert created[0].verify_mode == ssl.CERT_REQUIRED and created[0].check_hostname
        transports = [client._client._transport, *client._client._mounts.values()]
        contexts = {id(t._pool._ssl_context) for t in transports if t is not None}
        assert len(transports) > 1 and contexts == {id(created[0])}
    finally:
        client.close()


# ---------- 文件同步 ----------

def _remote_row(n, **changes):
    return {
        "id": n, "name": f"f{n}", "size_bytes": 5, "mime_type": "text/plain", "mtime": n,
        "sha256": f"{n:064x}", "upload_status": 2, **changes,
    }


def test_inventory_refresh_only_writes_changed_files(db, monkeypatch):
    repo = CloudFileRepository(db)
    rows = [_remote_row(n) for n in range(1, 6)]
    api = MagicMock()
    api.files_list_page.side_effect = lambda page, size: {"items": rows, "total": len(rows)}
    worker = _FileSyncWorker(api, repo, MagicMock())
    results = []
    worker.inventory_done.connect(lambda files, skipped: results.append(files))
    worker.do_inventory()

    updated = []
    original = repo.update_meta
    monkeypatch.setattr(
        repo, "update_meta", lambda fid, **kw: updated.append(fid) or original(fid, **kw),
    )
    worker.do_inventory()
    assert updated == []
    assert [f.cloud_id for f in results[1]] == [1, 2, 3, 4, 5]

    rows[2] = _remote_row(3, name="改名")
    worker.do_inventory()
    target = repo.get_by_cloud_id(3)
    assert updated == [target.id] and target.name == "改名"
    assert [f.name for f in results[2]] == ["f1", "f2", "改名", "f4", "f5"]


def _client_with(handler):
    client = CloudAPIClient("https://www.jlike.com")
    client.close()
    client._client = httpx.Client(
        base_url=client.base_url, transport=httpx.MockTransport(handler),
    )
    return client


def test_download_through_real_facade_verifies_while_streaming(db):
    """facade 只有 *args/**kwargs 签名，流式校验参数仍必须传到底层。"""
    repo = CloudFileRepository(db)
    body = b"payload" * 1000
    local_id = repo.add_file(CloudFile(
        cloud_id=1, name="a", size_bytes=len(body), device_id="d",
        content_sha256=hashlib.sha256(body).hexdigest(),
        sync_state=FileSyncState.REMOTE_ONLY.value,
    ))
    client = _client_with(lambda request: httpx.Response(200, content=body))
    client.files_get_download_url = lambda cloud_id: OSS_URL
    seen = {}
    original = client.files.download_file_to

    def spy(url, dest, **kwargs):
        seen.update(kwargs, dest=dest)
        return original(url, dest, **kwargs)

    client.files.download_file_to = spy
    _FileSyncWorker(client, repo, MagicMock()).do_download(local_id)

    saved = repo.get_by_id(local_id)
    assert saved.sync_state == FileSyncState.SYNCED.value
    assert seen["expected_sha256"] == saved.content_sha256
    assert seen["dest"] == saved.local_path and callable(seen["cancel_check"])


def _running_service(db, client):
    entitlement = MagicMock()
    entitlement.can_upload.return_value = (True, "")
    entitlement.can_use_files.return_value = (False, "")
    service = FileCloudSyncService(
        CloudFileRepository(db), client, entitlement, ClipboardRepository(db),
    )
    service.start()
    return service


def test_stop_cancels_upload_and_next_start_resumes_it(db, tmp_path, qapp):
    size = 64 * (1 << 20)
    source = tmp_path / "big.bin"
    with source.open("wb") as fp:
        fp.truncate(size)
    sent = []

    class StreamingTransport(httpx.BaseTransport):
        # MockTransport 会先读完整个请求体，测不出传输中途的取消。
        def handle_request(self, request):
            for chunk in request.stream:
                sent.append(len(chunk))
                time.sleep(0.02)
            return httpx.Response(200)

    client = _client_with(None)
    client._client = httpx.Client(transport=StreamingTransport())
    client.files_request_upload = lambda meta: {
        "cloud_id": 9, "upload_mode": "single", "upload_url": OSS_URL,
    }
    client.files_complete_upload = MagicMock()
    service = _running_service(db, client)
    local_id = service.repo.add_file(CloudFile(
        name="big", size_bytes=size, local_path=str(source), content_sha256="a" * 64, device_id="d",
    ))
    try:
        service.enqueue_upload(local_id)
        wait_until(lambda: sent, qapp)
        assert service.stop()
        assert sum(sent) < size
        client.files_complete_upload.assert_not_called()
        assert service.repo.get_by_id(local_id).sync_state == FileSyncState.PENDING.value

        service.start()
        assert local_id in service._upload_queue
    finally:
        service.stop()


def test_stop_cancels_download_without_marking_error(db, qapp):
    size = 64 * (1 << 20)
    received = []

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(64):
                received.append(1)
                yield bytes(1 << 20)
                time.sleep(0.02)

    client = _client_with(lambda request: httpx.Response(200, stream=SlowStream()))
    client.files_get_download_url = lambda cloud_id: OSS_URL
    service = _running_service(db, client)
    local_id = service.repo.add_file(CloudFile(
        cloud_id=5, name="big", size_bytes=size, content_sha256="b" * 64, device_id="d",
        sync_state=FileSyncState.REMOTE_ONLY.value,
    ))
    try:
        service.enqueue_download(local_id)
        wait_until(lambda: received, qapp)
        assert service.stop()
        saved = service.repo.get_by_id(local_id)
        assert len(received) < 64
        assert saved.sync_state == FileSyncState.REMOTE_ONLY.value and not saved.last_error
    finally:
        service.stop()


def test_upload_failure_while_running_is_still_an_error(db, tmp_path):
    source = tmp_path / "a.bin"
    source.write_bytes(b"x")
    repo = CloudFileRepository(db)
    local_id = repo.add_file(CloudFile(
        name="a", size_bytes=1, local_path=str(source), content_sha256="c" * 64, device_id="d",
    ))
    client = _client_with(lambda request: httpx.Response(403, text="denied"))
    client.files_request_upload = lambda meta: {"cloud_id": 9, "upload_url": OSS_URL}
    entitlement = MagicMock()
    entitlement.can_upload.return_value = (True, "")
    _FileSyncWorker(client, repo, entitlement).do_upload(local_id)
    saved = repo.get_by_id(local_id)
    assert saved.sync_state == FileSyncState.ERROR.value and "403" in saved.last_error
