"""网络切换和会话续期失败后的剪贴板恢复。"""
import httpx
import pytest
from PIL import Image

from core.cloud import http
from core.cloud_api import CloudAPIClient, CloudAPIError
from core.cloud_sync_service import CloudSyncService, CloudSyncState
from core.database import DatabaseManager
from core.repository import ClipboardRepository
from utils.image_utils import image_to_bytes


def test_proxy_change_after_start_reloads_client_without_interrupting_download(monkeypatch):
    proxies = {"https": "http://localhost:12345"}
    monkeypatch.setattr(http, "getproxies", lambda: proxies.copy())
    api = CloudAPIClient("https://sync.example.com")
    api.set_tokens("access", "refresh")
    old = api._client
    seen = []

    def handle(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"items": []})

    replacement = httpx.Client(base_url=api.base_url, transport=httpx.MockTransport(handle))
    monkeypatch.setattr(api._http, "_new_client", lambda: replacement)
    with api._http.connection() as active:
        assert active is old
        proxies.clear()
        api._http._next_proxy_check = 0
        assert api.sync(21, "mac") == {"items": []}
        assert not old.is_closed
    assert old.is_closed and not replacement.is_closed
    assert seen == ["Bearer access"]
    assert api.get_tokens() == ("access", "refresh")


@pytest.mark.parametrize("failure", ["timeout", 503, 429, "invalid"])
def test_temporary_refresh_failure_keeps_polling_and_recovers_text_and_image(tmp_path, failure):
    refreshed = False
    with Image.new("RGB", (20, 25)) as img:
        png = image_to_bytes(img)

    def handle(request):
        nonlocal refreshed
        if request.url.path == "/api/v1/auth/refresh":
            if not refreshed:
                refreshed = True
                if failure == "timeout":
                    raise httpx.ReadTimeout("offline")
                if failure == "invalid":
                    return httpx.Response(200, json={})
                return httpx.Response(failure, json={})
            return httpx.Response(200, json={"token": "fresh", "refresh_token": "new"})
        if request.url.host == "storage.googleapis.com":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})
        if request.headers["Authorization"] == "Bearer expired":
            return httpx.Response(401, json={})
        assert request.headers["Authorization"] == "Bearer fresh"
        assert request.url.params["since_id"] == "20"
        return httpx.Response(200, json={"items": [
            {"id": 21, "content_type": "text", "content_hash": "t", "text_content": "hello",
             "device_id": "windows", "created_at": 11},
            {"id": 22, "content_type": "image", "content_hash": "i", "device_id": "windows",
             "created_at": 12, "image_url": "https://storage.googleapis.com/22.png"},
        ]})

    db = DatabaseManager(str(tmp_path / "history.db"))
    repo = ClipboardRepository(db)
    repo.set_meta("cloud_sync_cursor:personal", "20")
    api = CloudAPIClient("https://sync.example.com")
    api.set_tokens("expired", "refresh")
    api._client.close()
    api._client = httpx.Client(base_url=api.base_url, transport=httpx.MockTransport(handle))
    svc = CloudSyncService(repo, api)
    try:
        svc._transition(CloudSyncState.RUNNING)
        svc._pull_timer.start(3000)
        svc._worker.do_pull(None, 20)
        assert svc.state == CloudSyncState.RUNNING and svc._pull_timer.isActive()
        assert svc._last_sync_id == 20
        assert api.get_tokens() == ("expired", "refresh")
        svc._worker.do_pull(None, svc._last_sync_id)
        assert svc._last_sync_id == 22
        assert repo.get_by_cloud_id(21).text_content == "hello"
        assert repo.get_by_cloud_id(22).image_data == png
    finally:
        svc.stop()
        db.close()


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_refresh_still_requires_login(status):
    api = CloudAPIClient("https://sync.example.com")
    api.set_tokens("expired", "revoked")
    api._client.close()
    api._client = httpx.Client(base_url=api.base_url, transport=httpx.MockTransport(
        lambda req: httpx.Response(status if req.url.path.endswith("/refresh") else 401, json={})
    ))
    with pytest.raises(CloudAPIError) as exc:
        api.sync(20, "mac")
    assert exc.value.status_code == 401
    assert not api.is_authenticated
