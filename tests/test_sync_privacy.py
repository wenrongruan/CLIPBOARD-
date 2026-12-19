"""云端账号隔离与首次登录边界回归。"""
from unittest.mock import MagicMock

import pytest

from config import update_settings
from core.account_scope import bind_account_scope, clear_account_scoped_state
from core.cloud_sync_service import CloudSyncService, _SyncWorker
from core.database import DatabaseManager
from core.models import TextClipboardItem
from core.repository import ClipboardRepository
from utils.hash_utils import compute_content_hash


@pytest.fixture
def local_store(tmp_path):
    update_settings(device_id="review-mac", device_name="Review Mac")
    db = DatabaseManager(str(tmp_path / "review.db"))
    try:
        yield db, ClipboardRepository(db)
    finally:
        db.close()


def sample(text, created_at):
    return TextClipboardItem(
        text_content=text, content_hash=compute_content_hash(text),
        device_id="review-mac", device_name="Review Mac", created_at=created_at,
    )


@pytest.mark.parametrize("logout", [False, True], ids=["switch", "logout-then-login"])
def test_b_must_not_receive_a_favorites(local_store, logout):
    db, repo = local_store
    bind_account_scope(db, "a@example.invalid")
    row = sample("A-only example", 1700000000000)
    item_id = repo.add_item(row)
    repo.toggle_star(item_id)
    repo.set_cloud_id(item_id, 123)
    assert repo.get_item_by_id(item_id).is_starred
    if logout:
        clear_account_scoped_state(db)
    bind_account_scope(db, "b@example.invalid")
    api_b = MagicMock()
    api_b.upload_items.return_value = [{"id": 456, "content_hash": row.content_hash}]
    _SyncWorker(api_b, repo).do_starred_sync()
    sent = [item for call in api_b.upload_items.call_args_list for item in call.args[0]]
    assert all(item.get("text_content") != row.text_content for item in sent), sent


def test_old_unstarred_history_is_not_backfilled_by_default(local_store):
    db, repo = local_store
    # 2000 年的未收藏记录，远早于首次登录。每批模拟服务端确认，观察队列边界。
    ids = [repo.add_item(sample(f"offline-{n}", 946684800000 + n)) for n in range(150)]
    bind_account_scope(db, "first@example.invalid")
    service = CloudSyncService(repo, MagicMock())
    queued = set()
    try:
        for _ in range(20):
            service._last_db_scan_ts = 0
            service._load_unsynced_from_db()
            if not service._pending_upload_queue:
                break
            while service._pending_upload_queue:
                item = service._pending_upload_queue.popleft()
                queued.add(item.id)
                repo.set_cloud_id(item.id, 1000 + item.id)
    finally:
        service.stop()
    print(f"历史记录进入上传队列 {len(queued)}/{len(ids)}")
    assert queued.isdisjoint(ids), "绑定前的历史进入了上传队列"


def test_restart_new_favorite_and_session_switch(local_store):
    db, repo = local_store
    old = repo.add_item(sample("local", 1))
    bind_account_scope(db, "a@example.test")
    api = MagicMock()
    api.session_generation = 1
    worker = _SyncWorker(api, repo)
    new = repo.add_item(sample("cloud", 2))
    repo.toggle_star(old)
    repo.toggle_star(new)
    bind_account_scope(db, "a@example.test")
    api.upload_items.return_value = [{"id": 99, "content_hash": compute_content_hash("cloud")}]
    api.session_generation = 2
    worker.do_push(None, repo.get_unsynced_items())
    api.upload_items.assert_not_called()
    _SyncWorker(api, repo).do_starred_sync()
    assert [r["text_content"] for r in api.upload_items.call_args.args[0]] == ["cloud"]
    assert repo.get_item_by_id(new).cloud_id == 99
    assert repo.get_item_by_id(old).cloud_id is None
    update_settings(cloud_api_url="https://other.example.test")
    assert bind_account_scope(db, "a@example.test")
    api.reset_mock()
    _SyncWorker(api, repo).do_starred_sync()
    api.upload_items.assert_not_called()


def test_bad_floor_blocks_both_upload_paths(local_store):
    from core.account_scope import UPLOAD_FLOOR_META_KEY
    db, repo = local_store
    bind_account_scope(db, "a@example.test")
    repo.toggle_star(repo.add_item(sample("sensitive", 1)))
    repo.set_meta(UPLOAD_FLOOR_META_KEY, "invalid")
    api = MagicMock()
    worker = _SyncWorker(api, repo)
    worker.do_push(None, repo.get_unsynced_items())
    worker.do_starred_sync()
    api.upload_items.assert_not_called()


def test_ambiguous_or_wrong_space_ack_rejected(local_store):
    db, repo = local_store
    bind_account_scope(db, "a@example.test")
    ids = [repo.add_item(sample(str(i), i + 1)) for i in range(5)]
    api = MagicMock()
    rows = [{"content_hash": compute_content_hash(str(i)), "id": i + 1} for i in range(5)]
    rows[0]["id"] = rows[1]["id"]
    rows[2]["space_id"] = "team"
    rows[3]["content_type"] = "image"
    api.upload_items.return_value = rows
    _SyncWorker(api, repo).do_push(None, repo.get_unsynced_items())
    assert [repo.get_item_by_id(i).cloud_id for i in ids] == [None, None, None, None, 5]


def test_deferred_first_page_does_not_block_older_items(local_store):
    import time
    db, repo = local_store
    bind_account_scope(db, "a@example.test")
    service = CloudSyncService(repo, MagicMock())
    try:
        tail = repo.add_item(sample("tail", 1))
        for i in range(service._UPLOAD_BATCH_SIZE * 2):
            row = sample(f"rejected {i}", i + 2)
            repo.add_item(row)
            service._push_gave_up.add(("", row.content_hash))
        service._resume_skipped_at = time.monotonic() + 100
        for _ in range(2):
            service._last_db_scan_ts = 0
            service._load_unsynced_from_db()
        assert [item.id for item in service._pending_upload_queue] == [tail]
    finally:
        service.stop()


def test_request_cannot_replay_across_accounts(monkeypatch):
    import httpx
    from core.cloud_api import CloudAPIClient, CloudAPIError
    api = CloudAPIClient("https://example.test")
    api.set_tokens("first", "first-refresh")
    calls = []

    def change_session(request):
        calls.append(request.headers["Authorization"])
        api.set_tokens("second", "second-refresh")
        return httpx.Response(401, json={"error": "expired"})

    try:
        monkeypatch.setattr(api._client, "request", lambda method, url, headers, **kw:
                            change_session(httpx.Request(method, "https://example.test", headers=headers)))
        with api.pin_session(api.session_generation):
            with pytest.raises(CloudAPIError):
                api.upload_items([])
            with pytest.raises(CloudAPIError):
                api.upload_items([])
        assert calls == ["Bearer first"]
    finally:
        api.close()


def test_macos_monitor_does_not_read_existing_content(qapp, monkeypatch):
    from core import clipboard_monitor as module
    monkeypatch.setattr(module, "_IS_MACOS", True)
    monitor = module.ClipboardMonitor(MagicMock())
    clipboard = MagicMock()
    monitor.clipboard = clipboard
    for _ in range(2):
        monitor.start()
        monitor.stop()
    clipboard.text.assert_not_called()
    clipboard.mimeData.assert_not_called()


def test_store_links_and_deletion_confirmation(qapp, monkeypatch):
    import config
    import ui.subscription_widget as module
    from concurrent.futures import Future
    from ui.cloud_login_widget import CloudLoginWidget
    from ui.settings import about_tab
    monkeypatch.setattr(config, "IS_APPSTORE_BUILD", True)
    monkeypatch.setattr(module, "IS_APPSTORE_BUILD", True)
    monkeypatch.setattr(about_tab, "IS_APPSTORE_BUILD", True)
    monkeypatch.setattr(module.SubscriptionWidget, "_load_subscription", lambda self: None)
    api = MagicMock()
    api.session_generation = 1
    login = CloudLoginWidget(api)
    assert config.PRIVACY_URL in login.register_label.text()
    assert "account.html" not in login.register_label.text()
    about = about_tab.AboutTab()
    links = [label.text() for label in about.findChildren(module.QLabel) if not label.isHidden()]
    assert any(config.PRIVACY_URL in text for text in links)
    assert not any("github.com" in text for text in links)
    widget = module.SubscriptionWidget(api)
    assert widget.upgrade_btn.isHidden() and widget.manage_btn.isHidden()
    assert not widget.delete_btn.isHidden()
    widget._deletion_session = 1
    job = Future()
    job.set_result({"state": "available", "maxDays": 10, "receipt": "example"})
    submit = MagicMock()
    monkeypatch.setattr(widget, "_query_deletion", submit)
    monkeypatch.setattr(module.QMessageBox, "warning", lambda *args: module.QMessageBox.No)
    widget._on_deletion_result(job)
    submit.assert_not_called()
    monkeypatch.setattr(module.QMessageBox, "warning", lambda *args: module.QMessageBox.Yes)
    widget._on_deletion_result(job)
    submit.assert_called_once_with("example")
    api.clear_local_session.assert_not_called()
    pending = Future()
    pending.set_result({"state": "pending", "dueAt": 1900000000})
    monkeypatch.setattr(module.QMessageBox, "information", lambda *args: None)
    widget._on_deletion_result(pending)
    api.clear_local_session.assert_called_once()
    for instance in (widget, about, login):
        instance.close()


def test_sync_snapshot_requires_complete_response_and_stable_binding(local_store):
    _, repo = local_store
    first, second = [repo.add_item(sample(str(i), 1700000000000 + i)) for i in range(2)]
    repo.set_cloud_id(first, 101)
    repo.set_cloud_id(second, 102)
    snapshot = repo.cloud_bound_page(None, 0)
    assert set(snapshot) == {101, 102}
    missing = {"id": 101, "deleted": True}
    for states in (None, [missing], [missing, missing], [missing, {"id": 102}], [missing, {"id": 103}]):
        assert not repo.reconcile_cloud_state(snapshot, states)
        assert repo.cloud_bound_page(None, 0) == snapshot
    repo.set_cloud_id(first, 103)
    repo.toggle_star(second)
    repo.reconcile_cloud_state(snapshot, [missing, {"id": 102, "is_starred": False}])
    assert repo.get_item_by_id(first).cloud_id == 103
    assert repo.get_item_by_id(second).is_starred
