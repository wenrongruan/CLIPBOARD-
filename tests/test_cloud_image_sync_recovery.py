"""图片失败不能丢数据或挡住文字分页；使用真实 SQLite、假时间和内存 API。"""

import io
import json
from unittest.mock import MagicMock

import pytest
from PIL import Image
from PySide6.QtCore import QCoreApplication

import core.cloud_sync_service as sync_module
from core.cloud_sync_service import CloudSyncService, CloudSyncState, _SyncWorker
from core.database import DatabaseManager
from core.models import ImageClipboardItem, TextClipboardItem
from core.repository import ClipboardRepository


class FakeClock:
    def __init__(self):
        self.now = 1_900_000_000.0

    def advance_to(self, timestamp):
        assert timestamp >= self.now
        self.now = timestamp


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(sync_module.time, "time", lambda: fake.now)
    return fake


@pytest.fixture
def image_bytes():
    output = io.BytesIO()
    with Image.new("RGB", (4, 4), "#3279b8") as image:
        image.save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def repo(tmp_path):
    database = DatabaseManager(str(tmp_path / "image-recovery.db"))
    try:
        yield ClipboardRepository(database)
    finally:
        database.close()


def remote_image(server_id=77, *, content_hash="remote-image", space_id=None,
                 has_image=True, image_url=None):
    row = {
        "id": server_id,
        "content_type": "image",
        "content_hash": content_hash,
        "preview": "[图片]",
        "created_at": 1,
        "device_id": "other-device",
        "space_id": space_id,
        "has_image": has_image,
    }
    if image_url:
        row["image_url"] = image_url
    return row


def make_worker(repo, rows):
    api = MagicMock()
    api.sync.return_value = {"items": rows, "has_more": False}
    api.download_image.return_value = None
    worker = _SyncWorker(api, repo)
    errors = []
    worker.pull_error.connect(lambda *args: errors.append(args))
    return worker, api, errors


def next_retry(worker, clock, key=(None, 77)):
    clock.advance_to(worker._image_retries[key]["next_attempt_at"])
    worker.do_retry_images()


def assert_image_unavailable(repo, server_id):
    item = repo.get_by_cloud_id(server_id)
    assert item is None or not item.image_data


@pytest.mark.parametrize("starred", [False, True])
def test_missing_image_bytes_never_confirmed_as_text(repo, starred):
    image_id = repo.add_item(ImageClipboardItem(content_hash="empty", is_starred=starred))
    text_id = repo.add_item(TextClipboardItem(
        content_hash="text", text_content="hello", is_starred=starred,
    ))
    worker, api, _ = make_worker(repo, [])
    api.upload_items.return_value = [
        {"id": 77, "content_hash": "empty"}, {"id": 78, "content_hash": "text"},
    ]
    if starred:
        worker.do_starred_sync()
    else:
        worker.do_push(None, repo.get_unsynced_items())
    api.upload_image.assert_not_called()
    assert repo.get_item_by_id(text_id).cloud_id == 78
    assert repo.get_item_by_id(image_id).cloud_id is None
    assert [row["content_type"] for row in api.upload_items.call_args.args[0]] == ["text"]


def test_restart_after_long_outage_still_recovers_images(repo, clock, image_bytes):
    worker, _, errors = make_worker(repo, [remote_image()])
    worker.do_pull(None, 0)
    assert not errors
    for _ in range(12):
        next_retry(worker, clock)
    clock.advance_to(worker._image_retries[(None, 77)]["next_attempt_at"])
    restarted, api, _ = make_worker(repo, [])
    api.download_image.return_value = image_bytes
    restarted.do_retry_images()
    assert repo.get_by_cloud_id(77).image_data == image_bytes
    assert not json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))


def test_slow_page_does_not_block_newest_image_behind_old_downloads(
    repo, clock, image_bytes, monkeypatch,
):
    rows = [remote_image(n, content_hash=f"photo-{n}") for n in range(1, 5)]
    rows.append({"id": 5, "content_type": "text", "text_content": "latest",
                 "content_hash": "text", "created_at": 5})
    worker, api, errors = make_worker(repo, rows)
    monkeypatch.setattr(sync_module.time, "monotonic", lambda: clock.now)

    def slow_download(_server_id):
        clock.advance_to(clock.now + worker._IMAGE_PAGE_BUDGET_SEC + 1)
        return None

    api.download_image.side_effect = slow_download
    worker.do_pull(None, 0)
    assert not errors
    api.download_image.assert_called_once_with(1)
    assert repo.get_by_cloud_id(5).text_content == "latest"
    assert len(json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))) == 4
    api.download_image.side_effect = None
    api.download_image.return_value = image_bytes
    next_retry(worker, clock, (None, 4))
    assert repo.get_by_cloud_id(4).image_data == image_bytes
    assert len(worker._image_retries) == 3


@pytest.mark.parametrize("has_image", [False, True])
def test_unavailable_first_page_image_does_not_delay_101st_text(repo, clock, has_image):
    rows = [remote_image(1, has_image=has_image)] + [{
        "id": number,
        "content_type": "text",
        "content_hash": f"text-{number}",
        "text_content": f"message {number}",
        "created_at": number,
    } for number in range(2, 102)]
    worker, api, errors = make_worker(repo, rows)

    def page(*, since_id, **_kwargs):
        remaining = [row for row in rows if row["id"] > since_id]
        return {"items": remaining[:100], "has_more": len(remaining) > 100}

    api.sync.side_effect = page
    pulled, backlog = [], []
    worker.pull_done.connect(lambda *args: pulled.append(args))
    worker.pull_backlog.connect(lambda *args: backlog.append(args))

    worker.do_pull(None, 0)
    assert not errors
    assert pulled[-1][2] == 100
    assert backlog == [(None, 100)]
    assert api.download_image.call_count == int(has_image)
    worker.do_pull(*backlog[0])

    assert not errors
    assert pulled[-1][2] == 101
    assert repo.get_by_cloud_id(101).text_content == "message 101"
    assert (None, 1) in worker._image_retries


def test_image_recovers_after_15_second_outage_and_refreshes_signed_url(
    repo, clock, image_bytes,
):
    stale_url = "https://storage.example/test.png?Signature=expired-secret"
    worker, api, errors = make_worker(repo, [remote_image(image_url=stale_url)])
    started = clock.now
    api.download_image.side_effect = lambda *_args, **_kwargs: (
        image_bytes if clock.now >= started + 15 else None
    )
    recovered = []
    worker.images_recovered.connect(lambda *args: recovered.append(args))

    worker.do_pull(None, 0)
    assert not errors
    assert worker._image_retries[(None, 77)]["next_attempt_at"] == started + 5
    next_retry(worker, clock)
    assert_image_unavailable(repo, 77)
    assert worker._image_retries[(None, 77)]["next_attempt_at"] == started + 15
    next_retry(worker, clock)

    saved = repo.get_by_cloud_id(77)
    assert saved.image_data == image_bytes and saved.image_thumbnail
    assert not worker._image_retries
    assert len(recovered) == 1
    assert recovered[0][0] is None and recovered[0][1][0].id == saved.id
    assert api.download_image.call_args_list[0].kwargs == {"image_url": stale_url}
    assert all("image_url" not in call.kwargs for call in api.download_image.call_args_list[1:])
    assert not json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))


def test_more_than_five_failures_remain_recoverable_with_bounded_backoff(
    repo, clock, image_bytes,
):
    worker, api, errors = make_worker(repo, [remote_image()])
    worker.do_pull(None, 0)
    assert not errors
    delays = []
    for _ in range(7):
        next_retry(worker, clock)
        pending = worker._image_retries[(None, 77)]
        delays.append(pending["next_attempt_at"] - clock.now)
    assert pending["attempts"] > 5
    assert delays == sorted(delays)
    assert 0 < delays[-1] <= 300
    assert_image_unavailable(repo, 77)

    api.download_image.return_value = image_bytes
    next_retry(worker, clock)
    assert repo.get_by_cloud_id(77).image_data == image_bytes
    assert not worker._image_retries


def test_pending_retry_survives_database_and_worker_restart_without_signed_url(
    tmp_path, clock, image_bytes,
):
    path = str(tmp_path / "restart.db")
    database = DatabaseManager(path)
    repo = ClipboardRepository(database)
    worker, api, errors = make_worker(repo, [remote_image(
        has_image=False,
        image_url="https://storage.example/pending.png?Signature=secret",
    )])
    try:
        worker.do_pull(None, 0)
        assert not errors
        api.download_image.assert_not_called()
        persisted = repo.get_meta(worker._META_IMAGE_RETRIES_KEY)
        assert "Signature" not in persisted and "image_url" not in persisted
        assert "attempts" in persisted and "next_attempt_at" in persisted
        deadline = worker._image_retries[(None, 77)]["next_attempt_at"]
    finally:
        database.close()

    clock.advance_to(deadline)
    reopened = DatabaseManager(path)
    try:
        new_repo = ClipboardRepository(reopened)
        new_worker, new_api, _ = make_worker(new_repo, [])
        new_api.download_image.return_value = image_bytes
        new_worker.do_retry_images()
        assert new_repo.get_by_cloud_id(77).image_data == image_bytes
        new_api.download_image.assert_called_once_with(77)
        assert not new_worker._image_retries
        assert not json.loads(new_repo.get_meta(worker._META_IMAGE_RETRIES_KEY))
    finally:
        reopened.close()


@pytest.mark.parametrize("previously_acknowledged", [False, True])
def test_complete_local_image_is_not_acknowledged_before_cloud_upload(
    tmp_path, clock, image_bytes, previously_acknowledged,
):
    path = str(tmp_path / "local-upload.db")
    database = DatabaseManager(path)
    repo = ClipboardRepository(database)
    local_id = repo.add_item(ImageClipboardItem(
        content_hash="cached", image_data=image_bytes, created_at=1,
    ))
    if previously_acknowledged:
        repo.set_cloud_id(local_id, 77)
    worker, api, errors = make_worker(repo, [dict(
        remote_image(content_hash="cached", has_image=False), is_starred=True,
    )])
    try:
        worker.do_pull(None, 0)
        assert not errors
        api.download_image.assert_not_called()
        saved = repo.get_item_by_id(local_id)
        assert saved.image_data == image_bytes and saved.is_starred
        assert saved.cloud_id is None
        assert (None, 77) in worker._image_retries
    finally:
        database.close()

    reopened = DatabaseManager(path)
    try:
        restarted_repo = ClipboardRepository(reopened)
        assert [item.id for item in restarted_repo.get_unsynced_items()] == [local_id]
        restarted_worker, restarted_api, _ = make_worker(restarted_repo, [])
        restarted_api.download_image.return_value = None
        clock.advance_to(worker._image_retries[(None, 77)]["next_attempt_at"])
        restarted_worker.do_retry_images()
        assert restarted_repo.get_item_by_id(local_id).cloud_id is None
        assert [item.id for item in restarted_repo.get_unsynced_items()] == [local_id]
        restarted_api.download_image.return_value = image_bytes
        next_retry(restarted_worker, clock)
        assert restarted_repo.get_item_by_id(local_id).cloud_id == 77
        assert not restarted_repo.get_unsynced_items()
        assert restarted_repo.get_items(page_size=10)[1] == 1
    finally:
        reopened.close()


def test_personal_complete_cache_does_not_confirm_or_satisfy_team_image(
    repo, clock, image_bytes,
):
    personal_id = repo.add_item(ImageClipboardItem(
        content_hash="same-content", image_data=image_bytes, created_at=1,
    ))
    worker, api, errors = make_worker(repo, [remote_image(
        content_hash="same-content", space_id="team", has_image=False,
    )])
    worker.do_pull("team", 0)
    assert not errors
    api.download_image.assert_not_called()
    assert ("team", 77) in worker._image_retries
    assert repo.get_item_by_id(personal_id).cloud_id is None

    api.download_image.return_value = image_bytes
    next_retry(worker, clock, ("team", 77))
    team = repo.get_by_cloud_id(77)
    assert team.id != personal_id and team.space_id == "team"
    assert team.image_data == image_bytes
    assert repo.get_item_by_id(personal_id).cloud_id is None


def test_same_hash_retries_are_independent_for_personal_and_team_spaces(
    repo, clock, image_bytes,
):
    personal = remote_image(77, content_hash="shared", has_image=False)
    team = remote_image(88, content_hash="shared", space_id="team", has_image=False)
    worker, api, errors = make_worker(repo, [])
    api.sync.side_effect = lambda *, space_id, **_kwargs: {
        "items": [team if space_id else personal], "has_more": False,
    }
    worker.do_pull(None, 0)
    worker.do_pull("team", 0)
    assert not errors
    assert set(worker._image_retries) == {(None, 77), ("team", 88)}

    api.download_image.return_value = image_bytes
    deadline = max(entry["next_attempt_at"] for entry in worker._image_retries.values())
    clock.advance_to(deadline)
    worker.do_retry_images()
    worker.do_retry_images()
    assert not worker._image_retries
    assert repo.get_by_cloud_id(77).space_id is None
    assert repo.get_by_cloud_id(88).space_id == "team"
    assert repo.get_by_cloud_id(77).id != repo.get_by_cloud_id(88).id


def test_existing_empty_payload_recovers_same_row_and_hash_with_notification(
    repo, clock, image_bytes,
):
    expected_hash = "original-cloud-hash-before-compression"
    local_id = repo.add_item(ImageClipboardItem(
        content_hash=expected_hash, image_data=None, created_at=1,
    ))
    repo.set_cloud_id(local_id, 77)
    worker, api, errors = make_worker(repo, [remote_image(content_hash=expected_hash)])
    notifications = []
    worker.images_recovered.connect(lambda *args: notifications.append(args))
    worker.do_pull(None, 0)
    assert not errors
    api.download_image.assert_called_once_with(77)
    assert repo.get_item_by_id(local_id).image_data is None

    api.download_image.return_value = image_bytes
    next_retry(worker, clock)
    saved = repo.get_item_by_id(local_id)
    assert saved.image_data == image_bytes and saved.image_thumbnail
    assert saved.content_hash == expected_hash and saved.cloud_id == 77
    assert repo.get_items(page_size=10)[1] == 1
    assert len(notifications) == 1
    assert notifications[0][1][0].id == local_id


def test_image_retry_preserves_star_changed_after_queueing(repo, clock, image_bytes):
    local_id = repo.add_item(ImageClipboardItem(
        content_hash="star-changed", image_data=None, created_at=1, is_starred=False,
    ))
    repo.set_cloud_id(local_id, 77)
    worker, api, errors = make_worker(repo, [remote_image(content_hash="star-changed")])
    recovered = []
    worker.images_recovered.connect(lambda *args: recovered.append(args))
    worker.do_pull(None, 0)
    assert not errors and (None, 77) in worker._image_retries

    assert repo.toggle_star(local_id)
    assert repo.get_item_by_id(local_id).is_starred
    api.download_image.return_value = image_bytes
    next_retry(worker, clock)

    saved = repo.get_item_by_id(local_id)
    assert saved.image_data == image_bytes and saved.is_starred
    assert len(recovered) == 1 and recovered[0][1][0].is_starred
    assert not worker._image_retries


def test_deleted_placeholder_is_not_resurrected_by_pending_image_retry(
    repo, clock, image_bytes,
):
    content_hash = "deleted-while-pending"
    local_id = repo.add_item(ImageClipboardItem(
        content_hash=content_hash, image_data=None, created_at=1,
    ))
    repo.set_cloud_id(local_id, 77)
    worker, api, errors = make_worker(repo, [remote_image(content_hash=content_hash)])
    recovered = []
    worker.images_recovered.connect(lambda *args: recovered.append(args))
    worker.do_pull(None, 0)
    assert not errors and (None, 77) in worker._image_retries
    assert worker._image_retries[(None, 77)]["local_id"] == local_id

    assert repo.delete_item(local_id)
    api.download_image.return_value = image_bytes
    next_retry(worker, clock)

    assert repo.get_item_by_id(local_id) is None
    assert not repo.get_existing_hashes([content_hash], space_id=None, space_scoped=True)
    assert repo.get_items(page_size=10)[1] == 0
    assert not recovered and not worker._image_retries
    assert not json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))
    api.download_image.assert_called_once_with(77)


def test_retry_queue_write_failure_blocks_cursor_until_durably_saved(repo, clock, monkeypatch):
    text = {
        "id": 78, "content_type": "text", "content_hash": "next-text",
        "text_content": "keep pagination available", "created_at": 2,
    }
    worker, api, errors = make_worker(repo, [remote_image(has_image=False), text])
    api.sync.return_value["has_more"] = True
    pulled, backlog = [], []
    worker.pull_done.connect(lambda *args: pulled.append(args))
    worker.pull_backlog.connect(lambda *args: backlog.append(args))
    write = repo.db.execute_write

    def fail_retry_queue_write(conn, sql, params=()):
        if ("INSERT" in sql.upper() and "app_meta" in sql
                and params and params[0] == worker._META_IMAGE_RETRIES_KEY):
            raise RuntimeError("simulated app_meta write failure")
        return write(conn, sql, params)

    monkeypatch.setattr(repo.db, "execute_write", fail_retry_queue_write)
    worker.do_pull(None, 0)
    assert len(errors) == 1
    assert not pulled and not backlog
    assert not json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY, "[]"))

    monkeypatch.setattr(repo.db, "execute_write", write)
    worker.do_pull(None, 0)
    assert len(errors) == 1
    assert pulled[-1][2] == 78 and backlog == [(None, 78)]
    persisted = json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))
    assert len(persisted) == 1 and persisted[0]["item"]["id"] == 77
    assert repo.get_by_cloud_id(78).text_content == text["text_content"]
    api.download_image.assert_not_called()


def test_retry_queue_read_failure_does_not_replace_persisted_targets_with_empty_queue(
    repo, clock, monkeypatch,
):
    original_worker, _, original_errors = make_worker(repo, [remote_image(has_image=False)])
    original_worker.do_pull(None, 0)
    assert not original_errors
    assert repo.get_meta(original_worker._META_IMAGE_RETRIES_KEY)

    worker, api, errors = make_worker(repo, [])
    pulled, backlog = [], []
    worker.pull_done.connect(lambda *args: pulled.append(args))
    worker.pull_backlog.connect(lambda *args: backlog.append(args))
    read = repo.db.fetch_one

    def fail_retry_queue_read(conn, sql, params=()):
        if "app_meta" in sql and params and params[0] == worker._META_IMAGE_RETRIES_KEY:
            raise RuntimeError("simulated app_meta read failure")
        return read(conn, sql, params)

    monkeypatch.setattr(repo.db, "fetch_one", fail_retry_queue_read)
    worker.do_pull(None, 0)
    assert len(errors) == 1
    assert not pulled and not backlog and not worker._image_retries_loaded
    api.sync.assert_not_called()

    monkeypatch.setattr(repo.db, "fetch_one", read)
    worker.do_pull(None, 0)
    assert len(errors) == 1 and pulled[-1][2] == 0
    assert (None, 77) in worker._image_retries
    persisted = json.loads(repo.get_meta(worker._META_IMAGE_RETRIES_KEY))
    assert len(persisted) == 1 and persisted[0]["item"]["id"] == 77


def test_duplicate_pull_and_retry_do_not_reset_backoff_or_duplicate_rows(
    repo, clock, image_bytes,
):
    worker, api, errors = make_worker(repo, [remote_image(has_image=False)])
    worker.do_pull(None, 0)
    initial = dict(worker._image_retries[(None, 77)])
    for _ in range(4):
        worker.do_pull(None, 0)
        worker.do_retry_images()
    assert not errors
    assert worker._image_retries[(None, 77)]["next_attempt_at"] == initial["next_attempt_at"]
    assert worker._image_retries[(None, 77)]["attempts"] == initial["attempts"]
    api.download_image.assert_not_called()

    next_retry(worker, clock)
    after_failure = dict(worker._image_retries[(None, 77)])
    worker.do_pull(None, 0)
    assert worker._image_retries[(None, 77)]["next_attempt_at"] == after_failure["next_attempt_at"]
    assert worker._image_retries[(None, 77)]["attempts"] == after_failure["attempts"]

    api.download_image.return_value = image_bytes
    next_retry(worker, clock)
    api.sync.return_value = {"items": [remote_image(has_image=True)], "has_more": False}
    for _ in range(3):
        worker.do_pull(None, 0)
        worker.do_retry_images()
    assert not errors
    assert api.download_image.call_count == 2
    assert repo.get_items(page_size=10)[1] == 1
    assert repo.get_by_cloud_id(77).image_data == image_bytes
    assert not worker._image_retries


def test_service_forwards_recovered_images_to_existing_ui_signal(repo, image_bytes):
    api = MagicMock()
    service = CloudSyncService(repo, api)
    service._transition(CloudSyncState.RUNNING)
    item = ImageClipboardItem(id=1, content_hash="recovered", image_data=image_bytes)
    received = []
    service.new_items_available.connect(received.append)
    try:
        service._worker.images_recovered.emit("team", [item])
        QCoreApplication.processEvents()
        assert received == [[item]]
    finally:
        service.stop()


def _queued(server_id):
    return {
        "space_id": None, "attempts": 0, "next_attempt_at": 0, "local_id": None,
        "item": remote_image(server_id, content_hash=f"hash-{server_id}"),
    }


def _stored_shards(repo):
    with repo.db.get_connection() as conn:
        return {row[0]: row[1] for row in conn.execute(
            "SELECT key, value FROM app_meta WHERE key LIKE 'cloud_sync_image_retries%'"
        )}


def test_large_image_backlog_survives_restart(repo, clock):
    """游标已越过这些图片，重启时截断队列就再也补不回来。"""
    worker, _api, errors = make_worker(
        repo, [remote_image(i, content_hash=f"hash-{i}", has_image=False) for i in range(1, 1201)],
    )
    worker.do_pull(None, 0)
    assert not errors and len(worker._image_retries) == 1200

    restarted, _api, _errors = make_worker(repo, [])
    restarted._ensure_image_retries_loaded()
    assert set(restarted._image_retries) == {(None, i) for i in range(1, 1201)}
    # MySQL 的 app_meta.value 是 TEXT，单个值不能超过 64KB。
    assert max(len(v.encode("utf-8")) for v in _stored_shards(repo).values()) < 65_535


def test_legacy_single_value_backlog_is_split_without_loss(repo, clock):
    repo.set_meta(_SyncWorker._META_IMAGE_RETRIES_KEY, json.dumps([_queued(i) for i in range(1, 701)]))
    worker, _api, _errors = make_worker(repo, [])
    worker._ensure_image_retries_loaded()
    assert len(worker._image_retries) == 700

    stored = _stored_shards(repo)
    assert len(stored) == 14
    ids = [entry["item"]["id"] for value in stored.values() for entry in json.loads(value)]
    assert sorted(ids) == list(range(1, 701))


def test_interrupted_split_never_loses_entries(repo, clock, monkeypatch):
    key = _SyncWorker._META_IMAGE_RETRIES_KEY
    repo.set_meta(key, json.dumps([_queued(i) for i in range(1, 301)]))
    write = repo.set_meta_strict
    writes = []

    def fail_on_third(meta_key, value):
        writes.append(meta_key)
        if len(writes) == 3:
            raise RuntimeError("disk full")
        write(meta_key, value)

    monkeypatch.setattr(repo, "set_meta_strict", fail_on_third)
    worker, _api, _errors = make_worker(repo, [])
    with pytest.raises(RuntimeError):
        worker._ensure_image_retries_loaded()
    monkeypatch.setattr(repo, "set_meta_strict", write)

    for _ in range(2):  # 第二轮确认重复已清理、状态稳定
        restarted, _api, _errors = make_worker(repo, [])
        restarted._ensure_image_retries_loaded()
        assert set(restarted._image_retries) == {(None, i) for i in range(1, 301)}
    ids = [e["item"]["id"] for v in _stored_shards(repo).values() for e in json.loads(v)]
    assert sorted(ids) == list(range(1, 301))


def test_partial_shard_read_failure_reloads_from_scratch(repo, clock, monkeypatch):
    repo.set_meta(_SyncWorker._META_IMAGE_RETRIES_KEY, json.dumps([_queued(i) for i in range(1, 121)]))
    make_worker(repo, [])[0]._ensure_image_retries_loaded()
    worker, _api, _errors = make_worker(repo, [])
    read = repo.get_meta_strict

    def fail_second_shard(key, default=None):
        if key.endswith(":1"):
            raise RuntimeError("busy")
        return read(key, default)

    monkeypatch.setattr(repo, "get_meta_strict", fail_second_shard)
    with pytest.raises(RuntimeError):
        worker._ensure_image_retries_loaded()
    monkeypatch.setattr(repo, "get_meta_strict", read)
    worker._ensure_image_retries_loaded()
    assert len(worker._image_retries) == 120


def test_recovering_one_image_rewrites_only_its_shard(repo, clock, image_bytes, monkeypatch):
    repo.set_meta(_SyncWorker._META_IMAGE_RETRIES_KEY, json.dumps([_queued(i) for i in range(1, 501)]))
    worker, api, _errors = make_worker(repo, [])
    worker._ensure_image_retries_loaded()
    api.download_image.return_value = image_bytes
    writes = []
    write = repo.set_meta_strict
    monkeypatch.setattr(
        repo, "set_meta_strict", lambda key, value: writes.append(key) or write(key, value),
    )
    worker.do_retry_images()
    assert len(worker._image_retries) == 499
    assert len(writes) == 1


def test_account_cleanup_removes_every_retry_shard(repo, clock):
    from core.account_scope import clear_account_scoped_state

    repo.set_meta(_SyncWorker._META_IMAGE_RETRIES_KEY, json.dumps([_queued(i) for i in range(1, 201)]))
    make_worker(repo, [])[0]._ensure_image_retries_loaded()
    assert len(_stored_shards(repo)) == 4
    clear_account_scoped_state(repo.db)
    assert not _stored_shards(repo)
