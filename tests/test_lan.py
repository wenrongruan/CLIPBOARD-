import asyncio
import queue
import ssl
from dataclasses import replace

import pytest

from config import AppSettings, settings, update_settings
from core.lan import identity, network
from core.lan.control import Control, crossing, landing


def test_lan_settings(tmp_path):
    from config import SettingsStore
    store = SettingsStore(tmp_path / "lan.json")
    assert not settings().lan_enabled
    store.update(lan_enabled=True, lan_controller=False, lan_keyboard=False,
                 lan_edge="left", lan_peer_cert="public")
    store.flush()
    saved = SettingsStore(tmp_path / "lan.json").snapshot()
    assert saved.lan_enabled and not saved.lan_controller and not saved.lan_keyboard
    assert saved.lan_edge == "left" and saved.lan_peer_cert == "public"


def test_addresses_and_frames():
    assert network.local_ip("192.168.2.3")
    assert not any(network.local_ip(a) for a in ("8.8.8.8", "example.org", "0.0.0.0", "255.255.255.255"))
    from PySide6.QtGui import QImage
    image = QImage(64, 64, QImage.Format_RGBA8888)
    image.fill(0x71234567)
    data = network.encode_clip("images", image, 0)
    kind, result = network.decode_clip(b"i", data)
    assert kind == "images" and result.pixel(1, 1) == image.pixel(1, 1)
    with pytest.raises(ValueError):
        network.decode_clip(b"i", b"invalid")
    with pytest.raises(ValueError):
        network.encode_clip("text", "", 0)


def test_pin_check():
    from unittest.mock import Mock
    writer = Mock()
    pem = identity.certificate(identity.generate())
    writer.get_extra_info.return_value.getpeercert.return_value = ssl.PEM_cert_to_DER_cert(pem)
    identity.check_pin(writer, pem)
    with pytest.raises(ValueError):
        identity.check_pin(writer, identity.certificate(identity.generate()))


@pytest.mark.parametrize("edge,at", [
    ("bottom", (50, 50, 0, 1)), ("top", (50, -50, 0, -1)),
    ("right", (100, 0, 1, 0)), ("left", (0, 0, -1, 0)),
])
def test_edge_ratio(edge, at):
    assert crossing((0, -50, 100, 50), edge, *at) == .5
    assert crossing((0, -50, 100, 50), edge, *at[:2], 0, 0) is None
    point = landing((-100, 10, 300, 210), edge, .5)
    assert point in ((100, 14), (100, 206), (-96, 110), (296, 110))


def test_handoff_and_recovery():
    from unittest.mock import Mock
    a, b = Mock(mac=True), Mock(mac=False)
    a.bounds.return_value = b.bounds.return_value = (0, 0, 99, 99)
    outgoing, replies = [], []
    owner = Control(settings(), a, outgoing.append, lambda: None)
    peer = Control(replace(settings(), lan_controller=False), b, replies.append, lambda: None)
    owner.negotiate(True, True, False)
    peer.negotiate(True, True, True)
    assert not owner.capture("key", 86, True) and not outgoing
    peer.receive(["key", 65, True])
    b.key.assert_not_called()
    assert owner.capture("move", 99, 49, 1, 0)
    assert owner.capture("key", 91, True)
    assert owner.capture("button", 0, True)
    for msg in outgoing:
        peer.receive(msg)
    b.key.assert_called_with(162, True)
    peer.release()
    b.key.assert_called_with(162, False)
    b.button.assert_called_with(0, False)
    owner.receive(replies.pop())
    a.unpin.assert_called_once()
    assert not owner.active and not peer.active
    for key in (162, 164, 32):
        owner.capture("key", key, True)
    assert owner.active
    assert owner.capture("key", 27, True)
    assert not owner.active


def test_loopback_pair_and_transfer(monkeypatch, request):
    if not request.config.getoption("--allow-network"):
        pytest.skip("Loopback TLS integration requires --allow-network")
    async def no_discovery(*args):
        await asyncio.Future()
    monkeypatch.setattr(network, "discover", no_discovery)
    monkeypatch.setattr(network, "addresses", lambda: ["127.0.0.1"])
    original_start = asyncio.start_server
    async def loopback(callback, host, port, **kwargs):
        return await original_start(callback, "127.0.0.1", port, **kwargs)
    monkeypatch.setattr(asyncio, "start_server", loopback)
    a, b = identity.generate(), identity.generate()
    workers = []

    def launch(opts, material, port):
        events = queue.Queue()
        def emit(worker, event, value):
            events.put((event, value))
        worker = network.Network(opts, emit, port=port, identity_loader=lambda: material)
        workers.append(worker)
        worker.start()
        def wait(wanted):
            while True:
                kind, value = events.get(timeout=5)
                if kind == wanted:
                    return value
                assert kind not in ("ended", "finished"), (kind, value)
        return worker, wait

    try:
        opts = AppSettings(lan_enabled=True, lan_auto=False)
        receiver = replace(opts, lan_controller=False)
        # One rejection aborts both handshakes before exchanging any application data.
        server, swait = launch(receiver, a, 0)
        client, cwait = launch(opts, b, swait("listening"))
        cwait("ready")
        client.post(client.addresses, "127.0.0.1")
        assert cwait("code") == swait("code")
        server.post(server.answer, False)
        assert swait("ended") == cwait("ended") == "failed"
        assert not server.verified and not client.verified

        server, swait = launch(receiver, a, 0)
        client, cwait = launch(opts, b, swait("listening"))
        cwait("ready")
        client.post(client.addresses, "127.0.0.1")
        assert cwait("code") == swait("code")
        for worker in (server, client):
            worker.post(worker.answer, True)
        peer_a, address = cwait("paired")
        peer_b, _ = swait("paired")
        assert peer_a == identity.certificate(a)
        assert peer_b == identity.certificate(b)
        server, swait = launch(replace(receiver, lan_peer_cert=peer_b), a, 0)
        client, cwait = launch(replace(opts, lan_peer_cert=peer_a, lan_address=address), b, swait("listening"))
        assert cwait("connected") == swait("connected")
        client.post(client.commands, ["move", 10, 3])
        assert swait("message") == ["move", 10, 3]
        server.post(server.clips, (1, "text", "你好", 0))
        assert cwait("clip") == (1, "text", "你好", 6)
        # Neither fake GUI sends heartbeats. Both ends should close within 3 s.
        assert swait("ended") == cwait("ended") == "offline"
    finally:
        for worker in workers:
            worker.stop()
            worker.join(2)
            assert not worker.is_alive()


def test_bridge_filters_and_does_not_echo(monkeypatch):
    from unittest.mock import Mock
    from PySide6.QtGui import QImage
    from PySide6.QtCore import QMimeData, QUrl
    from core.clipboard_monitor import ClipboardMonitor
    from core.lan import clipboard

    # Offscreen fake; never read the developer's pasteboard.
    monitor = ClipboardMonitor(Mock())
    clip = monitor.clipboard = Mock()
    mime = QMimeData()
    clip.mimeData.return_value = mime
    clip.text.side_effect = mime.text
    clip.image.side_effect = mime.imageData
    count = 0
    def write(value):
        nonlocal count
        mime.clear()
        if isinstance(value, QImage):
            mime.setImageData(value)
        else:
            mime.setText(value)
        count += 1
        bridge.poll()
        monitor._poll_clipboard()
    clip.setText.side_effect = clip.setImage.side_effect = write
    monkeypatch.setattr(clipboard, "revision", lambda: count)
    sent = Mock()
    bridge = clipboard.ClipboardBridge(monitor, sent)
    bridge.poll()
    sent.assert_not_called()
    monitor._monitoring = True
    assert bridge.apply("text", "你好", 6)
    assert clip.text() == "你好"
    image = QImage(8, 8, QImage.Format_RGBA8888)
    image.fill(0xFFFFFFFF)
    assert bridge.apply("images", image, 100)
    bridge.poll()
    monitor._poll_clipboard()
    sent.assert_not_called()
    monitor.repository.add_item.assert_not_called()
    monitor._monitoring = False
    update_settings(excluded_source_apps=("keychain",))
    monkeypatch.setattr(clipboard, "_capture_source", lambda *_: ("KeyChain", ""))
    write("private")
    update_settings(excluded_source_apps=(), max_text_length=2)
    write("exceeds threshold")
    mime.setUrls([QUrl.fromLocalFile("/private/doc")])
    count += 1
    bridge.poll()
    sent.assert_not_called()
    write("中文")
    bridge.poll()
    sent.assert_called_once_with("text", "中文", 0)
    write("中文")
    assert sent.call_count == 2
    update_settings(lan_images=False)
    assert not bridge.apply("images", image, 100)
    bridge.close()
    monitor.stop()


@pytest.fixture
def live_session(monkeypatch):
    from unittest.mock import Mock
    from core.lan import clipboard, service
    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 100, 100)
    native.available.return_value = True
    native.focus.return_value = 100
    monkeypatch.setattr(service, "backend", lambda: native)
    monkeypatch.setattr(clipboard, "ClipboardBridge", Mock())
    lan = service.LanService(Mock())
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    lan._connected("192.168.1.2")
    lan._message(["hello", False, True, True, "Peer"])
    yield lan, native
    lan.shutdown()


def test_fast_paste_and_return(live_session):
    lan, native = live_session
    ctrl = lan.control
    ctrl.enter(.5)
    lan._send_clip("text", "新内容", 0)
    ctrl.capture("key", 162, True)
    ctrl.capture("key", 86, True)
    ctrl.capture("key", 86, False)
    ctrl.capture("key", 162, False)
    assert len(lan.pending_keys) == 3
    lan._message(["ack", 0, True])
    assert len(lan.pending_keys) == 3
    lan._message(["ack", 1, True])
    assert not lan.pending_keys
    assert lan.worker.post.call_args_list[-3].args[1] == ["key", 86, True]
    lan._message(["leave", .3])
    assert ctrl.wait_for_copy
    assert not ctrl.capture("key", 162, True)
    assert ctrl.capture("key", 86, True)
    native.paste.assert_not_called()
    lan._message(["return_ready", True])
    native.paste.assert_called_once()
    assert ctrl.capture("key", 86, False)
    assert not ctrl.capture("key", 162, False)


def test_paste_failure_and_focus_change(live_session):
    lan, native = live_session
    ctrl = lan.control
    ctrl.enter(.5)
    lan._send_clip("text", "failed", 0)
    ctrl.capture("key", 162, True)
    ctrl.capture("key", 86, True)
    lan._message(["ack", 1, False])
    assert not any(call.args[1] == ["key", 86, True] for call in lan.worker.post.call_args_list)
    ctrl.release()
    ctrl.capture("key", 86, True)
    native.focus.return_value = 101
    lan._message(["return_ready", True])
    native.paste.assert_not_called()


def test_permission_loss_keeps_clipboard(live_session):
    lan, native = live_session
    lan.control.enter(.5)
    native.available.return_value = False
    lan._tick()
    native.unpin.assert_called_once()
    native.stop.assert_called_once()
    assert not lan.control and lan.online and lan.permission_error
    lan.bridge.poll.assert_called_once()


def test_sleep_releases_and_ignores_old_events(live_session):
    lan, native = live_session
    previous = lan.worker
    lan.control.enter(.5)
    lan.wall_time -= 5
    lan._tick()
    native.unpin.assert_called_once()
    assert not lan.online
    lan._handle(previous, "paired", ("untrusted", "127.0.0.1"))
    assert not settings().lan_peer_cert


def test_lan_tab_device_and_confirm(monkeypatch):
    from unittest.mock import Mock
    from core.lan.service import LanService
    from ui.settings.lan_tab import LanTab
    lan = LanService(None)
    update_settings(lan_enabled=True)
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    tab = LanTab(lan)
    tab.show()
    lan._handle(lan.worker, "found", ("device", "<b>name</b>", "192.168.0.3"))
    lan._handle(lan.worker, "ready", None)
    tab.ip.setCurrentIndex(0)
    tab.action.click()
    lan.worker.post.assert_called_once_with(lan.worker.addresses, "192.168.0.3")
    lan._handle(lan.worker, "code", "012345")
    assert tab.code.text() == "012345" and tab.accept.isVisible()
    tab.reject.click()
    lan.worker.post.assert_called_with(lan.worker.answer, False)
    assert not settings().lan_peer_cert
    lan.shutdown()
    tab.close()


def test_mac_native_events_without_system_delivery(monkeypatch):
    from unittest.mock import Mock
    q = pytest.importorskip("Quartz")
    from core.lan.mac import Mac, TAG

    native = Mac()
    native.capture = Mock(return_value=True)
    native.failed = Mock()
    post = Mock()
    monkeypatch.setattr(q, "CGEventPost", post)
    event = q.CGEventCreateKeyboardEvent(None, 9, True)
    assert native._callback(None, q.kCGEventKeyDown, event, None) is None
    native.capture.assert_called_once_with("key", 86, True)
    native.key(91, True)
    native.key(86, True)
    native.key(86, False)
    native.key(91, False)
    native.move(20, 23)
    native.button(0, True)
    native.move(40, 40)
    native.button(0, False)
    native.scroll(-5, 30)
    assert post.call_count == 9
    events = [c.args[1] for c in post.call_args_list]
    assert q.CGEventGetFlags(events[1]) & q.kCGEventFlagMaskCommand
    assert q.CGEventGetType(events[6]) == q.kCGEventLeftMouseDragged
    assert q.CGEventGetIntegerValueField(events[8], q.kCGScrollWheelEventPointDeltaAxis1) == 30
    assert q.CGEventGetIntegerValueField(events[8], q.kCGScrollWheelEventPointDeltaAxis2) == -5
    for event in events:
        assert q.CGEventGetIntegerValueField(event, q.kCGEventSourceUserData) == TAG
        assert native._callback(None, q.CGEventGetType(event), event, None) is event
    native.failed.assert_not_called()
    native.capture.assert_called_once()


def _paste(ctrl):
    for key, down in ((162, True), (86, True), (86, False), (162, False)):
        ctrl.capture("key", key, down)


def _messages(lan):
    return [call.args[1] for call in lan.worker.post.call_args_list]


@pytest.mark.parametrize("interrupt", ["click", "tab", "focus", "copy"])
def test_delayed_paste_cancelled_on_interruption(live_session, interrupt):
    lan, native = live_session
    ctrl = lan.control
    ctrl.enter(.5)
    lan._send_clip("text", "first", 0)
    _paste(ctrl)
    if interrupt == "click":
        ctrl.capture("button", 0, True)
    elif interrupt == "tab":
        ctrl.capture("key", 9, True)
    elif interrupt == "focus":
        native.focus.return_value = 101
    else:
        lan._send_clip("text", "next", 0)
    lan._message(["ack", 1, True])
    lan._message(["ack", 2, True])
    sent = _messages(lan)
    assert ["key", 86, True] not in sent
    assert ["key", 162, False] in sent
    if interrupt == "click":
        assert sent.index(["key", 162, False]) < sent.index(["button", 0, True])


@pytest.mark.parametrize("event", [("button", 0, True), ("key", 9, True)])
def test_return_paste_cancelled_in_same_window(live_session, event):
    lan, native = live_session
    lan.control.enter(.5)
    lan._message(["leave", .4])
    _paste(lan.control)
    lan.control.capture(*event)
    lan._message(["return_ready", True])
    native.paste.assert_not_called()


def test_receiver_checks_delayed_paste_focus(live_session):
    lan, native = live_session
    lan.control.controller = False
    lan._message(["enter", "left", .5])
    lan._message(["key", 162, True])
    lan._message(["paste_wait"])
    native.focus.return_value = 102
    lan._message(["key", 86, True])
    lan._message(["key", 86, False])
    lan._message(["key", 162, False])
    assert (86, True) not in [c.args for c in native.key.call_args_list]
    native.key.assert_called_with(162, False)


@pytest.mark.parametrize("reject", ["size", "source", "file", "disabled"])
def test_rejected_revision_blocks_stale_ack_and_paste(monkeypatch, reject):
    from unittest.mock import Mock
    from PySide6.QtCore import QMimeData, QUrl
    from core.lan import clipboard, service
    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 100, 100)
    monkeypatch.setattr(service, "backend", lambda: native)
    monitor = Mock()
    mime = QMimeData()
    monitor.clipboard.mimeData.return_value = mime
    monitor.clipboard.text.side_effect = mime.text
    revision = 0
    monkeypatch.setattr(clipboard, "revision", lambda: revision)
    lan = service.LanService(monitor)
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    lan._connected("192.168.1.2")
    lan._message(["hello", False, True, True, "Peer"])
    try:
        mime.setText("first")
        revision += 1
        lan.control.enter(.5)
        lan._refresh_control()
        _paste(lan.control)
        revision += 1
        mime.setText("filtered")
        if reject == "source":
            update_settings(excluded_source_apps=("private",))
            monkeypatch.setattr(clipboard, "_capture_source", lambda *_: ("Private", ""))
        elif reject == "size":
            update_settings(max_text_length=3)
        elif reject == "file":
            mime.setUrls([QUrl.fromLocalFile("/tmp/doc")])
        else:
            update_settings(lan_text=False)
        lan.bridge.poll()
        lan._message(["ack", 1, True])
        _paste(lan.control)
        assert ["key", 86, True] not in _messages(lan)
        assert lan.failed_clip and not lan.pending
        update_settings(excluded_source_apps=(), max_text_length=0, lan_text=True)
        revision += 1
        mime.clear()
        mime.setText("ok")
        lan.bridge.poll()
        lan._message(["ack", lan.seq, True])
        _paste(lan.control)
        assert _messages(lan).count(["key", 86, True]) == 1
    finally:
        lan.shutdown()


def test_discovery_refresh_keeps_selected_device_and_manual_ip():
    from unittest.mock import Mock
    from core.lan.service import LanService
    from ui.settings.lan_tab import LanTab
    from i18n import t
    from PySide6.QtWidgets import QApplication
    update_settings(lan_enabled=True)
    lan = LanService(None)
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    tab = LanTab(lan)
    try:
        lan._handle(lan.worker, "ready", None)
        lan._handle(lan.worker, "found", ("one", "First", "192.168.0.3"))
        tab.ip.setCurrentIndex(0)
        lan._handle(lan.worker, "found", ("two", "Second", "192.168.0.4"))
        lan._handle(lan.worker, "found", ("one", "First", "192.168.0.5"))
        tab.action.click()
        lan.worker.post.assert_called_once_with(lan.worker.addresses, "192.168.0.5")
        lan._handle(lan.worker, "retry", None)
        tab.ip.setEditText("wrong")
        lan._handle(lan.worker, "found", ("two", "", ""))
        assert tab.ip.currentText() == "wrong"
        tab.action.click()
        QApplication.processEvents()
        assert tab.feedback.text() == t("lan_ip")
    finally:
        tab.close()
        lan.shutdown()


def test_tray_tracks_lan_and_delivers_one_notice_after_rebuild(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import main
    from core.lan import service
    from PySide6.QtWidgets import QApplication
    from i18n import t
    lan = service.LanService(None)
    monkeypatch.setattr(service, "SUPPORTED", True)
    icon = Mock()
    monkeypatch.setattr(main, "QSystemTrayIcon", Mock(return_value=icon))
    app = main.ClipboardApp.__new__(main.ClipboardApp)
    app.app = QApplication.instance()
    app.ctx = SimpleNamespace(lan=lan)
    app._create_tray_icon()
    try:
        assert not app.lan_pause.isEnabled()
        update_settings(lan_enabled=True, lan_controller=False)
        lan.start()
        assert app.lan_pause.isEnabled() and app.lan_disconnect.isEnabled()
        lan.pause()
        assert app.lan_pause.text() == t("lan_resume")
        assert t("lan_paused") in app.lan_menu.title()
        app._retranslate_tray()
        lan.notice.emit("discovery_error")
        QApplication.processEvents()
        icon.showMessage.assert_called_once()
        assert t("lan_discovery_error") in icon.showMessage.call_args.args
        lan.disconnect()
        assert not app.lan_disconnect.isEnabled()
    finally:
        lan.shutdown()
        app.tray_menu.deleteLater()


def test_forget_write_failure_blocks_reconnect_even_on_restart(monkeypatch, tmp_path):
    import config
    from unittest.mock import Mock
    from core.lan import service
    monkeypatch.setattr(service, "SUPPORTED", True)
    worker = Mock()
    monkeypatch.setattr(network, "Network", worker)
    update_settings(lan_enabled=True, lan_controller=False, lan_peer_cert="old")
    config.flush_settings()
    lan = service.LanService(None)
    notices = []
    lan.notice.connect(notices.append)
    with monkeypatch.context() as m:
        m.setattr(config.os, "replace", Mock(side_effect=PermissionError("read only")))
        lan.forget()
        assert lan.status == "save_error" and notices and not lan.online
        assert not lan.retry.isActive()
        lan.shutdown()
        monkeypatch.setattr(config, "_store", config.SettingsStore(tmp_path / "settings.json"))
        lan = service.LanService(None)
        lan.start()
        worker.assert_not_called()
        assert not settings().lan_peer_cert
    lan.start()
    assert not config.SettingsStore(tmp_path / "settings.json").snapshot().lan_peer_cert
    worker.assert_not_called()
    lan.shutdown()


def test_pair_write_failure_does_not_start_or_keep_trust(monkeypatch):
    import config
    from unittest.mock import Mock
    from core.lan.service import LanService
    update_settings(lan_enabled=True, lan_controller=False)
    lan = LanService(None)
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    with monkeypatch.context() as m:
        m.setattr(config.os, "replace", Mock(side_effect=PermissionError("read only")))
        lan._handle(lan.worker, "paired", ("peer", "192.168.1.2"))
    assert not settings().lan_peer_cert and lan.worker is None
    assert lan.status == "save_error"
    lan.shutdown()


@pytest.mark.parametrize("left,right,mask_l,mask_r", [
    (56, 60, 2, 4), (59, 62, 1, 0x2000), (55, 54, 8, 16), (58, 61, 32, 64)
])
def test_mac_overlapping_modifier_releases(left, right, mask_l, mask_r):
    from unittest.mock import Mock
    q = pytest.importorskip("Quartz")
    from core.lan.mac import Mac, VK, FLAGS
    native = Mac()
    ctrl = Control(settings(), native, Mock(), Mock())
    ctrl.negotiate(False, True, True)
    ctrl.enter(.5)
    native.capture = ctrl.capture
    native.failed = Mock()
    for code, side in ((left, mask_l), (right, mask_l | mask_r), (left, mask_r), (right, 0)):
        event = q.CGEventCreateKeyboardEvent(None, code, True)
        q.CGEventSetFlags(event, (FLAGS[VK[code]] | side) if side else 0)
        native._callback(None, q.kCGEventFlagsChanged, event, None)
    native.failed.assert_not_called()
    assert not ctrl.held and not ctrl.keys


def test_stale_return_and_filtered_return_never_paste(live_session):
    lan, native = live_session
    ctrl = lan.control
    ctrl.enter(.5)
    ctrl.release()
    ctrl.enter(.5)
    ctrl.release()
    _paste(ctrl)
    lan._message(["return_ready", True, 1])
    assert ctrl.wait_for_copy
    native.paste.assert_not_called()
    lan._message(["return_ready", False, 2])
    assert not ctrl.wait_for_copy
    native.paste.assert_not_called()
    ctrl.capture("key", 162, True)
    assert ctrl.capture("key", 86, True)
    assert ctrl.capture("key", 86, False)
    lan._send_clip("text", "new local copy", 0)
    assert not ctrl.capture("key", 86, True)


def test_rejection_while_returning_reports_failure_immediately(live_session):
    lan, _ = live_session
    lan.control.controller = False
    lan._message(["enter", "left", .5])
    lan._send_clip("text", "old", 0)
    lan._message(["leave", .5])
    lan._refresh_control()
    lan._reject_clip()
    lan._message(["ack", 1, True])
    replies = [m for m in _messages(lan) if m[0] == "return_ready"]
    assert replies == [["return_ready", False, 1]]


def test_local_copy_invalidates_pending_return(live_session):
    lan, native = live_session
    lan.control.enter(.5)
    lan.control.release()
    _paste(lan.control)
    lan._send_clip("text", "newer", 0)
    lan._message(["return_ready", True])
    native.paste.assert_not_called()


def test_receiver_rejects_clipboard_change_before_delayed_paste(live_session):
    lan, native = live_session
    lan.control.controller = False
    lan._message(["enter", "left", .5])
    lan._message(["key", 162, True])
    lan._message(["paste_wait"])
    lan._send_clip("text", "new copy", 0)
    lan._message(["key", 86, True])
    lan._message(["key", 86, False])
    assert (86, True) not in [c.args for c in native.key.call_args_list]


def test_filtered_display_name_excludes_duplicates_and_later_image_polls(monkeypatch):
    from unittest.mock import Mock
    from PySide6.QtGui import QImage
    from core import clipboard_monitor
    from core.source_app import SourceApp
    monitor = clipboard_monitor.ClipboardMonitor(Mock())
    monitor.clipboard = Mock()
    monitor.clipboard.text.return_value = "duplicate"
    image = QImage(16, 16, QImage.Format_RGBA8888)
    image.fill(0xff332211)
    monitor.clipboard.image.return_value = image
    monkeypatch.setattr(monitor._image_executor, "submit", Mock())
    source = SourceApp(bundle_id="com.example.other", app_name="SafeBank")
    monkeypatch.setattr(clipboard_monitor, "get_current_source_app", lambda: source)
    opts = update_settings(excluded_source_apps=("bank",))
    monitor._handle_text(opts)
    monitor.repository.get_existing_hashes.assert_not_called()
    monitor._handle_image(opts)
    source = SourceApp(bundle_id="com.example.editor", app_name="Editor")
    monitor._handle_image(opts)
    monitor._image_executor.submit.assert_not_called()
    monitor.stop()


def test_revocation_when_directory_is_read_only_requires_retry(monkeypatch):
    import config
    from pathlib import Path
    from unittest.mock import Mock
    from core.lan import service
    monkeypatch.setattr(service, "SUPPORTED", True)
    update_settings(lan_enabled=True, lan_controller=False, lan_peer_cert="old")
    assert config.flush_settings()
    lan = service.LanService(None)
    notices = []
    lan.notice.connect(notices.append)
    with monkeypatch.context() as m:
        m.setattr(config.os, "replace", Mock(side_effect=PermissionError))
        m.setattr(Path, "touch", Mock(side_effect=PermissionError))
        lan.forget()
        assert notices == ["revocation_error"]
        assert not lan.online and lan.status == "save_error"
    lan.start()
    assert lan.status == "idle"
    assert not config.SettingsStore(config.get_config_file()).snapshot().lan_peer_cert
    lan.shutdown()
