"""Unit and integration tests for LAN remote desktop screen streaming & window control."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import queue
import threading
import time
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QImage, QKeyEvent

from config import AppSettings, SettingsStore, settings, update_settings
from core.lan import identity, network
from core.lan.control import Control
from core.lan.screen import (
    CapturedFrame,
    DisplayInfo,
    ScreenLockedError,
    ScreenPermissionError,
    select_display,
)
from core.lan.video import (
    CODEC_AVAILABLE,
    FLAG_KEYFRAME,
    H264Decoder,
    H264Encoder,
    ScreenStreamWorker,
    VideoDecodeWorker,
    compute_encoded_size,
    frame_changed,
    normalize_quality,
)


def _solid_bgra(width: int, height: int, b: int, g: int, r: int, stride: int | None = None) -> bytes:
    stride = stride or (width * 4)
    row = bytes([b, g, r, 255]) * width + bytes(stride - width * 4)
    return row * height


# ---------------------------------------------------------------------------
# 1. Settings & DisplayInfo validation
# ---------------------------------------------------------------------------

def test_lan_screen_settings_defaults_and_persistence(tmp_path):
    store = SettingsStore(tmp_path / "lan_screen.json")
    snap = store.snapshot()
    assert snap.lan_screen is False
    assert snap.lan_screen_quality == "balanced"

    store.update(lan_screen=True, lan_screen_quality="hd")
    store.flush()
    reloaded = SettingsStore(tmp_path / "lan_screen.json").snapshot()
    assert reloaded.lan_screen is True
    assert reloaded.lan_screen_quality == "hd"

    # Invalid quality falls back safely on load
    (tmp_path / "bad.json").write_text('{"lan_screen": true, "lan_screen_quality": "ultra"}', encoding="utf-8")
    safe = SettingsStore(tmp_path / "bad.json").snapshot()
    assert safe.lan_screen is True
    assert safe.lan_screen_quality == "balanced"


def test_display_info_roundtrip_and_validation():
    d = DisplayInfo(id="1", name="Main\x00Screen", left=-1920, top=0, width=1920, height=1080, primary=True)
    parsed = DisplayInfo.from_dict(d.to_dict())
    assert parsed.id == "1"
    assert parsed.name == "MainScreen"
    assert parsed.bounds == (-1920, 0, -1, 1079)
    assert parsed.primary is True

    for bad in (
        {"id": "", "name": "x", "left": 0, "top": 0, "width": 100, "height": 100, "primary": True},
        {"id": "1", "name": "x", "left": 0, "top": 0, "width": 10, "height": 100, "primary": True},
        {"id": "1", "name": "x", "left": 0, "top": 0, "width": 100, "height": 100, "primary": "yes"},
    ):
        with pytest.raises(ValueError):
            DisplayInfo.from_dict(bad)

    d2 = DisplayInfo(id="2", name="Sub", left=0, top=0, width=1280, height=720, primary=False)
    assert select_display([d2, d], "") == d
    assert select_display([d2, d], "2") == d2
    assert select_display([d2, d], "missing") == d


# ---------------------------------------------------------------------------
# 2. H.264 Codec round-trip & static frame detection
# ---------------------------------------------------------------------------

def test_video_size_and_change_detection():
    assert normalize_quality("hd") == "hd"
    assert normalize_quality("invalid") == "balanced"
    # Never upscales, always even
    assert compute_encoded_size(323, 241, "balanced") == (322, 240)
    # Downscales 4K to <= 1920x1080 in balanced mode
    ew, eh = compute_encoded_size(3840, 2160, "balanced")
    assert ew == 1920 and eh == 1080
    ew_s, eh_s = compute_encoded_size(2560, 1440, "smooth")
    assert ew_s == 1280 and eh_s == 720

    buf = _solid_bgra(128, 128, 10, 20, 30)
    assert frame_changed(None, buf)
    assert not frame_changed(buf, buf)
    mut = bytearray(buf)
    mut[-2] = 250
    assert frame_changed(buf, mut)


@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_h264_roundtrip_with_padded_stride_and_odd_source():
    # Odd source size + padded stride (simulates macOS Quartz 32/64-byte row alignment)
    src_w, src_h = 323, 241
    stride = src_w * 4 + 60
    enc_w, enc_h = compute_encoded_size(src_w, src_h, "balanced")
    assert (enc_w, enc_h) == (322, 240)

    enc = H264Encoder(enc_w, enc_h, fps=30, bitrate=2_000_000)
    dec = H264Decoder()
    try:
        # Bright red in BGRA = (B=20, G=30, R=220)
        red_bgra = _solid_bgra(src_w, src_h, 20, 30, 220, stride=stride)
        pkts = enc.encode_bgra(red_bgra, src_w, src_h, stride, force_keyframe=True)
        assert pkts and pkts[0][1] is True

        decoded = []
        for payload, _ in pkts:
            decoded.extend(dec.decode_rgb(payload))
        assert len(decoded) >= 1
        rgb, dw, dh, line_size = decoded[-1]
        assert (dw, dh) == (enc_w, enc_h)
        # Check center pixel is strongly red in RGB24
        off = (dh // 2) * line_size + (dw // 2) * 3
        r, g, b = rgb[off], rgb[off + 1], rgb[off + 2]
        assert r > 180 and g < 80 and b < 80

        # Next frame changes to bright green, then forced keyframe to blue
        green_bgra = _solid_bgra(src_w, src_h, 20, 220, 30, stride=stride)
        pkts2 = enc.encode_bgra(green_bgra, src_w, src_h, stride, force_keyframe=False)
        assert pkts2
        decoded2 = []
        for payload, _ in pkts2:
            decoded2.extend(dec.decode_rgb(payload))
        rgb2, _, _, ls2 = decoded2[-1]
        off2 = (dh // 2) * ls2 + (dw // 2) * 3
        assert rgb2[off2 + 1] > 180 and rgb2[off2] < 80

        blue_bgra = _solid_bgra(src_w, src_h, 220, 30, 20, stride=stride)
        pkts3 = enc.encode_bgra(blue_bgra, src_w, src_h, stride, force_keyframe=True)
        assert pkts3 and pkts3[0][1] is True
    finally:
        enc.close()
        dec.close()


# ---------------------------------------------------------------------------
# 3. End-to-end ScreenStreamWorker -> VideoDecodeWorker threads
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_stream_and_decode_workers_pipeline_and_lock_recovery():
    disp = DisplayInfo(id="disp-1", name="Main", left=0, top=0, width=320, height=240, primary=True)
    red = _solid_bgra(320, 240, 20, 20, 220)
    blue = _solid_bgra(320, 240, 220, 20, 20)

    class FakeCapturer:
        def __init__(self):
            self.mode = "red"
            self.calls = 0
            self.closed = False

        def list_displays(self):
            return [disp]

        def capture(self, display_id=""):
            self.calls += 1
            if self.mode == "locked":
                raise ScreenLockedError("locked")
            if self.mode == "perm":
                raise ScreenPermissionError("denied")
            raw = red if self.mode == "red" else blue
            return CapturedFrame(width=320, height=240, stride=320 * 4, data=raw, display=disp)

        def close(self):
            self.closed = True

    cap = FakeCapturer()
    frame_evt = threading.Event()
    states: list[tuple[str, str]] = []
    metas: list[tuple] = []
    sent_count = 0

    decoder = VideoDecodeWorker(
        on_frame_ready=frame_evt.set,
        on_request_keyframe=lambda: streamer.request_keyframe(),
    )

    def send_packet(sid, flags, pts, payload):
        nonlocal sent_count
        sent_count += 1
        decoder.enqueue(sid, flags, pts, payload)

    def on_meta(sid, d, ew, eh, fps, codec):
        metas.append((sid, d.id, ew, eh, fps, codec))
        decoder.set_stream(sid)

    streamer = ScreenStreamWorker(
        display_id="",
        quality="balanced",
        send_packet=send_packet,
        backlog=lambda: 0,
        on_displays=lambda ds: None,
        on_meta=on_meta,
        on_state=lambda st, r: states.append((st, r)),
        capturer_factory=lambda: cap,
    )

    decoder.start()
    streamer.start()
    try:
        assert frame_evt.wait(timeout=4.0)
        img, stats = decoder.take_latest_frame()
        assert img is not None and not img.isNull()
        assert (img.width(), img.height()) == (320, 240)
        px = img.pixelColor(160, 120)
        assert px.red() > 180 and px.blue() < 80
        assert metas and metas[0][1] == "disp-1"

        # Static frames should be skipped rather than encoded continuously
        count_after_first = sent_count
        time.sleep(0.18)
        assert sent_count <= count_after_first + 1

        # Simulate lock screen -> paused state
        cap.mode = "locked"
        deadline = time.monotonic() + 2.0
        while ("paused", "locked") not in states and time.monotonic() < deadline:
            time.sleep(0.03)
        assert ("paused", "locked") in states

        # Unlock with new frame color -> resumes streaming
        frame_evt.clear()
        cap.mode = "blue"
        streamer.request_keyframe()
        assert frame_evt.wait(timeout=3.0)
        img2, _ = decoder.take_latest_frame()
        assert img2 is not None
        px2 = img2.pixelColor(160, 120)
        assert px2.blue() > 180 and px2.red() < 80
    finally:
        streamer.stop()
        decoder.stop()
        streamer.join(timeout=2.0)
        decoder.join(timeout=2.0)
        assert cap.closed


@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_stream_worker_exits_on_permission_error():
    states: list[tuple[str, str]] = []

    class DeniedCapturer:
        def list_displays(self):
            return []

        def capture(self, display_id=""):
            raise ScreenPermissionError("no permission")

        def close(self):
            pass

    worker = ScreenStreamWorker(
        display_id="",
        quality="balanced",
        send_packet=lambda *a: None,
        backlog=lambda: 0,
        on_displays=lambda ds: None,
        on_meta=lambda *a: None,
        on_state=lambda st, r: states.append((st, r)),
        capturer_factory=DeniedCapturer,
    )
    worker.start()
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert ("error", "permission") in states


# ---------------------------------------------------------------------------
# 4. Multiplexed aux channel loopback mTLS test (--allow-network)
# ---------------------------------------------------------------------------

def test_loopback_multiplexed_video_and_clipboard(monkeypatch, request):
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
    cert_a, cert_b = identity.certificate(a), identity.certificate(b)
    workers = []

    def launch(opts, material, port):
        events = queue.Queue()
        worker = network.Network(opts, lambda w, e, v: events.put((e, v)),
                                 port=port, identity_loader=lambda: material)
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
        server, swait = launch(replace(opts, lan_controller=False, lan_peer_cert=cert_b), a, 0)
        client, cwait = launch(replace(opts, lan_controller=True, lan_peer_cert=cert_a,
                                       lan_address="127.0.0.1"), b, swait("listening"))
        assert cwait("connected") == swait("connected")

        video_received = queue.Queue()
        client.set_video_sink(lambda sid, flags, pts, data: video_received.put((sid, flags, pts, data)))

        # Interleave video packets and clipboard frames on the same aux TLS stream
        server.send_video(7, FLAG_KEYFRAME, 100, b"\x00\x00\x00\x01FAKE_IDR")
        server.post(server.clips, (1, "text", "剪贴板优先", 0))
        server.send_video(7, 0, 133, b"\x00\x00\x00\x01FAKE_PFRAME")

        assert cwait("clip") == (1, "text", "剪贴板优先", len("剪贴板优先".encode()))
        pkt1 = video_received.get(timeout=3)
        pkt2 = video_received.get(timeout=3)
        assert pkt1 == (7, FLAG_KEYFRAME, 100, b"\x00\x00\x00\x01FAKE_IDR")
        assert pkt2 == (7, 0, 133, b"\x00\x00\x00\x01FAKE_PFRAME")
    finally:
        for w in workers:
            w.stop()
            w.join(2)


# ---------------------------------------------------------------------------
# 5. Window-mode input control, coordinate mapping & mutual exclusion
# ---------------------------------------------------------------------------

def test_control_window_mode_mapping_and_mutual_exclusion():
    a, b = Mock(mac=True), Mock(mac=False)
    a.bounds.return_value = (0, 0, 1919, 1079)
    b.bounds.return_value = (0, 0, 1919, 1079)
    outgoing, replies = [], []
    ctrl = Control(settings(), a, outgoing.append, lambda: None)
    recv = Control(replace(settings(), lan_controller=False), b, replies.append, lambda: None)
    ctrl.negotiate(True, True, False)
    recv.negotiate(True, True, True)
    # Receiver is streaming an offset secondary display
    recv.stream_bounds = (-1920, 0, -1, 1079)

    assert ctrl.enter_window() is True
    assert ctrl.window_active and not ctrl.active
    assert outgoing[-1] == ["win_enter"]

    # While window_active, sliding mouse to physical screen edge does NOT hijack into edge mode
    assert ctrl.capture("move", 1919, 500, 10, 0) is False
    assert not ctrl.active

    # Forward win_enter + win_move + win_button + win_key (mac Cmd -> win Ctrl)
    recv.receive(["win_enter"])
    assert recv.window_active and not recv.active
    recv.receive(["win_move", 0.5, 0.25])
    b.move.assert_called_with(-960, 270)
    recv.receive(["win_button", 0, True])
    b.button.assert_called_with(0, True)
    recv.receive(["win_key", 91, True])  # mac Command -> Windows Ctrl (162)
    b.key.assert_called_with(162, True)
    recv.receive(["win_scroll", 0, -120])
    b.scroll.assert_called_with(0, -120)

    # Reject invalid / out-of-range coordinates
    for bad in (["win_move", -0.1, 0.5], ["win_move", 0.5, 1.5], ["win_move", float("nan"), 0.5]):
        with pytest.raises(ValueError):
            recv.receive(bad)

    # Local keypress on receiver immediately releases held remote keys & notifies win_leave
    assert recv.capture("key", 65, True) is False
    assert not recv.window_active
    b.key.assert_called_with(162, False)
    b.button.assert_called_with(0, False)
    assert replies[-1] == ["win_leave"]

    # Controller receives win_leave and drops window_active
    ctrl.receive(replies.pop())
    assert not ctrl.window_active

    # Entering edge mode while in window mode cleanly releases window mode first
    ctrl.enter_window()
    outgoing.clear()
    ctrl.enter(0.5)
    assert ctrl.active and not ctrl.window_active
    assert ["win_leave"] in outgoing
    assert any(m[0] == "enter" for m in outgoing)


# ---------------------------------------------------------------------------
# 6. LanService capabilities, backwards compatibility & paste sync in window mode
# ---------------------------------------------------------------------------

def test_service_backwards_compat_and_window_paste_gate(monkeypatch):
    from core.lan import clipboard, service

    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 1919, 1079)
    native.available.return_value = True
    native.focus.return_value = 42
    monkeypatch.setattr(service, "backend", lambda: native)
    monkeypatch.setattr(clipboard, "ClipboardBridge", Mock())

    update_settings(lan_controller=True, lan_mouse=True, lan_keyboard=True, lan_screen=False)
    lan = service.LanService(Mock())
    sent_msgs = []
    worker = Mock()
    worker.is_alive.return_value = False
    worker.commands = object()
    worker.post.side_effect = lambda q, msg: sent_msgs.append(msg) if q is worker.commands else None
    lan.worker = worker

    try:
        lan._connected("192.168.1.9")
        # hello remains strictly 5 elements for old v3.3.11 peers, followed by separate caps
        hellos = [m for m in sent_msgs if m[0] == "hello"]
        caps = [m for m in sent_msgs if m[0] == "caps"]
        assert len(hellos) == 1 and len(hellos[0]) == 5
        assert len(caps) == 1 and caps[0][1]["v"] == 1

        # Simulate old peer: sends only 5-element hello, no caps
        lan._message(["hello", False, True, True, "OldPeer"])
        assert not lan.peer_screen_supported
        assert not lan.can_view_screen

        # New peer advertises caps with screen disabled -> still not viewable
        lan._message(["caps", {"v": 1, "screen": False, "codecs": ["h264"]}])
        assert lan.peer_screen_supported and not lan.peer_screen_enabled
        assert not lan.can_view_screen

        # Receiver enables screen -> now viewable
        lan._message(["caps", {"v": 1, "screen": True, "codecs": ["h264"]}])
        assert lan.peer_screen_enabled
        assert lan.can_view_screen == service.LanService._codec_available()

        # Window-mode Ctrl+V waits for pending clipboard sync before forwarding
        assert lan.window_enter() is True
        sent_msgs.clear()
        lan._send_clip("text", "远程粘贴内容", 0)
        lan.send_window_key(162, True)  # Ctrl down
        lan.send_window_key(86, True)   # V down -> held until clipboard ack
        assert ["paste_wait"] in sent_msgs
        assert ["win_key", 86, True] not in sent_msgs

        lan._message(["ack", lan.seq, True])
        assert ["win_key", 86, True] in sent_msgs
    finally:
        lan.shutdown()


# ---------------------------------------------------------------------------
# 7. UI geometry helpers, key mapping & offscreen widget smoke tests
# ---------------------------------------------------------------------------

def test_screen_window_geometry_and_key_mapping():
    from ui.lan_screen_window import compute_image_rect, map_point_to_normalized, qt_key_to_vk

    # Fit mode with pillarbox (16:9 image inside 1000x1000 square widget)
    rect = compute_image_rect(1000, 1000, 1600, 900, "fit")
    assert pytest.approx(rect.width(), abs=0.5) == 1000.0
    assert pytest.approx(rect.height(), abs=0.5) == 562.5
    assert pytest.approx(rect.top(), abs=0.5) == 218.75

    # Point outside letterbox returns None unless clamped (dragging)
    assert map_point_to_normalized(QPointF(500, 10), rect, clamp=False) is None
    assert map_point_to_normalized(QPointF(500, 10), rect, clamp=True) == (0.5, 0.0)
    mid = map_point_to_normalized(QPointF(500, 500), rect, clamp=False)
    assert mid is not None and pytest.approx(mid[0], abs=0.01) == 0.5 and pytest.approx(mid[1], abs=0.01) == 0.5

    # Actual 1:1 mode
    rect_1x = compute_image_rect(800, 600, 1920, 1080, "actual")
    assert rect_1x == QRectF(0, 0, 1920, 1080)

    # Synthetic QKeyEvent VK mapping
    ev_a = QKeyEvent(QEvent.KeyPress, Qt.Key_A, Qt.NoModifier)
    ev_tab = QKeyEvent(QEvent.KeyPress, Qt.Key_Tab, Qt.NoModifier)
    ev_esc = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
    assert qt_key_to_vk(ev_a) == 65
    assert qt_key_to_vk(ev_tab) == 9
    assert qt_key_to_vk(ev_esc) == 27


def test_lan_screen_ui_widgets_smoke(qapp):
    from core.lan.service import LanService
    from ui.lan_screen_banner import LanScreenBanner
    from ui.lan_screen_window import LanScreenWindow
    from ui.settings.lan_tab import LanTab

    service = LanService(Mock())
    try:
        update_settings(lan_controller=True, lan_screen=False)
        tab = LanTab(service)
        assert not tab.checks["screen"].isVisibleTo(tab)
        assert not tab.screen_btn.isVisibleTo(tab)

        update_settings(lan_controller=False, lan_screen=False)
        tab.refresh()
        assert tab.checks["screen"].isVisibleTo(tab)

        win = LanScreenWindow(service)
        img = QImage(320, 240, QImage.Format_RGB888)
        img.fill(Qt.blue)
        win.canvas.set_frame(img)
        win.refresh_state()
        win.close()

        banner = LanScreenBanner(service)
        banner.refresh()
        banner.close()
        tab.close()
    finally:
        service.shutdown()


# ---------------------------------------------------------------------------
# 8. Regression tests for race conditions, lifecycle, privacy & UI polish
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_video_decode_worker_early_idr_before_screen_meta():
    """IDR arriving over aux before screen_meta over control must never be dropped."""
    enc1 = H264Encoder(320, 240, fps=30, bitrate=1_500_000)
    enc2 = H264Encoder(320, 240, fps=30, bitrate=1_500_000)
    red_idr = enc1.encode_bgra(_solid_bgra(320, 240, 20, 20, 220), 320, 240, 320 * 4, force_keyframe=True)[0][0]
    green_p = enc1.encode_bgra(_solid_bgra(320, 240, 20, 220, 20), 320, 240, 320 * 4, force_keyframe=False)[0][0]
    blue_idr = enc2.encode_bgra(_solid_bgra(320, 240, 220, 20, 20), 320, 240, 320 * 4, force_keyframe=True)[0][0]
    enc1.close()
    enc2.close()

    frame_evt = threading.Event()
    kf_requests = []
    worker = VideoDecodeWorker(
        on_frame_ready=frame_evt.set,
        on_request_keyframe=lambda: kf_requests.append(True),
    )
    worker.start()
    try:
        # 1. Stream 1 IDR arrives BEFORE set_stream(1)
        worker.enqueue(1, FLAG_KEYFRAME, 10, red_idr)
        assert frame_evt.wait(timeout=3.0)
        img1, _ = worker.take_latest_frame()
        assert img1 is not None and img1.pixelColor(160, 120).red() > 180

        # Late screen_meta(1) must NOT reset the already-decoded stream 1
        worker.set_stream(1)
        frame_evt.clear()
        worker.enqueue(1, 0, 40, green_p)
        assert frame_evt.wait(timeout=3.0)
        img_g, _ = worker.take_latest_frame()
        assert img_g is not None and img_g.pixelColor(160, 120).green() > 180
        assert not kf_requests

        # 2. Switch to stream 2: IDR(2) beats screen_meta(2) across aux channel
        frame_evt.clear()
        worker.enqueue(2, FLAG_KEYFRAME, 70, blue_idr)
        assert frame_evt.wait(timeout=3.0)
        img2, _ = worker.take_latest_frame()
        assert img2 is not None and img2.pixelColor(160, 120).blue() > 180

        # Late screen_meta(2) arrives after IDR(2) was decoded; stale stream 1 packet is ignored
        worker.set_stream(2)
        frame_evt.clear()
        worker.enqueue(1, FLAG_KEYFRAME, 90, red_idr)
        assert not frame_evt.wait(timeout=0.15)
        assert not kf_requests
    finally:
        worker.stop()
        worker.join(timeout=2.0)


def test_video_decode_worker_queue_full_keeps_incoming_keyframe_and_preserves_reset():
    kf_requests = []
    worker = VideoDecodeWorker(
        on_frame_ready=lambda: None,
        on_request_keyframe=lambda: kf_requests.append(True),
    )
    worker.set_stream(2)
    assert worker._reset_pending is True
    for i in range(32):
        worker.enqueue(2, 0, i, b"p")
    # Overflow with an IDR: backlog cleared, incoming IDR preserved, reset flag intact
    worker.enqueue(2, FLAG_KEYFRAME, 99, b"idr")
    assert worker._reset_pending is True
    assert worker._queue.qsize() == 1
    assert worker._queue.get_nowait() == ("pkt", 2, FLAG_KEYFRAME, 99, b"idr")
    assert not kf_requests


def test_h264_decoder_rejects_oversized_frame(monkeypatch):
    dec = object.__new__(H264Decoder)
    fake_frame = Mock(width=10000, height=10000)
    fake_ctx = Mock()
    fake_ctx.decode.return_value = [fake_frame]
    dec._ctx = fake_ctx
    monkeypatch.setattr("core.lan.video.av", Mock(Packet=lambda p: p))
    with pytest.raises(ValueError, match="out of range"):
        dec.decode_rgb(b"\x00\x00\x00\x01")
    fake_frame.reformat.assert_not_called()


@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_stream_worker_updates_meta_when_display_position_changes():
    d_pos1 = DisplayInfo(id="disp-1", name="Main", left=0, top=0, width=320, height=240, primary=True)
    d_pos2 = DisplayInfo(id="disp-1", name="Main", left=-1920, top=0, width=320, height=240, primary=True)
    raw = _solid_bgra(320, 240, 30, 60, 90)
    current = {"disp": d_pos1}
    metas = []
    meta_evt = threading.Event()

    class MovingDisplayCapturer:
        def list_displays(self):
            return [current["disp"]]

        def capture(self, display_id=""):
            return CapturedFrame(width=320, height=240, stride=320 * 4, data=raw, display=current["disp"])

        def close(self):
            pass

    def on_meta(sid, disp, ew, eh, fps, codec):
        metas.append((sid, disp.bounds))
        meta_evt.set()

    worker = ScreenStreamWorker(
        display_id="",
        quality="balanced",
        send_packet=lambda *a: None,
        backlog=lambda: 0,
        on_displays=lambda ds: None,
        on_meta=on_meta,
        on_state=lambda st, r: None,
        capturer_factory=MovingDisplayCapturer,
    )
    worker.start()
    try:
        assert meta_evt.wait(timeout=3.0)
        assert metas[-1][1] == (0, 0, 319, 239)
        meta_evt.clear()
        current["disp"] = d_pos2
        assert meta_evt.wait(timeout=3.0)
        assert metas[-1][1] == (-1920, 0, -1601, 239)
    finally:
        worker.stop()
        worker.join(timeout=2.0)


def test_service_offline_config_privacy_stop_and_lifecycle(monkeypatch, qapp):
    from core.lan import clipboard, service

    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 1919, 1079)
    native.available.return_value = True
    native.focus.return_value = 7
    monkeypatch.setattr(service, "backend", lambda: native)
    monkeypatch.setattr(clipboard, "ClipboardBridge", Mock())

    # 1. Receiver offline configure(lan_screen=True) must NOT restart worker & must request permission
    update_settings(lan_controller=False, lan_screen=False, lan_screen_quality="balanced", lan_enabled=True)
    lan = service.LanService(Mock())
    start_calls = []
    monkeypatch.setattr(lan, "start", lambda *a, **kw: start_calls.append((a, kw)))
    perm_requested = []
    monkeypatch.setattr(lan, "_codec_available", lambda: True)
    monkeypatch.setattr(lan, "_has_screen_permission", lambda: False)
    monkeypatch.setattr(lan, "_request_screen_permission", lambda: (perm_requested.append(True) or False))
    try:
        lan.configure(lan_screen=True)
        assert not start_calls
        assert perm_requested == [True]
        assert lan.screen_permission_error is True

        lan.configure(lan_screen_quality="hd")
        assert not start_calls
        assert lan.screen_quality == "hd"

        # 2. Receiver stop_screen_sharing disables lan_screen & pushes updated caps(screen=False)
        sent_msgs = []
        worker = Mock()
        worker.is_alive.return_value = False
        worker.commands = object()
        worker.post.side_effect = lambda q, msg: sent_msgs.append(msg) if q is worker.commands else None
        lan.worker = worker
        lan._connected("192.168.1.10")
        lan.control.window_active = True
        fake_streamer = Mock()
        lan.screen_streamer = fake_streamer
        sent_msgs.clear()

        lan.stop_screen_sharing()
        assert settings().lan_screen is False
        assert not lan.control.window_active
        fake_streamer.stop.assert_called_once()
        assert ["screen_state", "stopped", "receiver_stopped"] in sent_msgs
        assert any(m[0] == "caps" and m[1].get("screen") is False for m in sent_msgs)
    finally:
        lan.shutdown()

    # 3. Controller duplicate open_screen_viewer doesn't restart stream & ignores stale screen_state
    update_settings(lan_controller=True, lan_screen=False, lan_mouse=True, lan_keyboard=True)
    ctrl_lan = service.LanService(Mock())
    monkeypatch.setattr(ctrl_lan, "_codec_available", lambda: True)
    sent_msgs = []
    worker = Mock()
    worker.is_alive.return_value = False
    worker.commands = object()
    worker.post.side_effect = lambda q, msg: sent_msgs.append(msg) if q is worker.commands else None
    ctrl_lan.worker = worker
    try:
        ctrl_lan._connected("192.168.1.11")
        ctrl_lan._message(["caps", {"v": 1, "screen": True, "codecs": ["h264"]}])
        sent_msgs.clear()

        # First open sends screen_start
        assert ctrl_lan.open_screen_viewer() is True
        assert sum(1 for m in sent_msgs if m[0] == "screen_start") == 1

        # Second open while already starting/streaming does NOT re-send screen_start
        assert ctrl_lan.open_screen_viewer() is True
        assert sum(1 for m in sent_msgs if m[0] == "screen_start") == 1

        # Invalid screen_meta dimensions rejected
        with pytest.raises(ValueError):
            ctrl_lan._message(["screen_meta", 1, "1", 0, 1080, 1920, 1080, 30, "h264"])

        # Close viewer; stale in-flight screen_state("streaming", "") must be ignored
        ctrl_lan.close_screen_viewer(notify_peer=True)
        assert ctrl_lan.screen_stream_state == "idle"
        ctrl_lan._message(["screen_state", "streaming", ""])
        assert ctrl_lan.screen_stream_state == "idle"

        # Auto-resume when viewer window remains visible across reconnect
        ctrl_lan.screen_window.show()
        sent_msgs.clear()
        ctrl_lan._message(["caps", {"v": 1, "screen": True, "codecs": ["h264"]}])
        assert any(m[0] == "screen_start" for m in sent_msgs)
    finally:
        ctrl_lan.shutdown()


def test_screen_canvas_throttle_flush_and_wheel_sync(qapp):
    from PySide6.QtGui import QMouseEvent, QWheelEvent
    from PySide6.QtCore import QPoint
    from ui.lan_screen_window import ScreenCanvas

    ctrl = Mock(controller=True, active=False, mouse=True, keyboard=True)
    svc = Mock(online=True, control=ctrl, screen_stream_state="streaming", window_active=True)
    svc.window_enter.return_value = True
    moves = []
    scrolls = []
    svc.send_window_move.side_effect = lambda nx, ny: moves.append((nx, ny))
    svc.send_window_scroll.side_effect = lambda dx, dy: scrolls.append((dx, dy))

    canvas = ScreenCanvas(svc)
    canvas.resize(200, 200)
    img = QImage(200, 200, QImage.Format_RGB888)
    img.fill(Qt.black)
    canvas.set_frame(img)

    ev1 = QMouseEvent(QEvent.MouseMove, QPointF(20, 20), QPointF(20, 20), Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    ev2 = QMouseEvent(QEvent.MouseMove, QPointF(180, 160), QPointF(180, 160), Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    canvas.mouseMoveEvent(ev1)
    canvas.mouseMoveEvent(ev2)
    assert len(moves) == 1
    assert canvas._move_timer.isActive()

    # Wait for single-shot throttle timer to flush final resting coordinate
    deadline = time.monotonic() + 0.5
    while len(moves) < 2 and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert len(moves) == 2
    assert pytest.approx(moves[-1][0], abs=0.01) == 0.9
    assert pytest.approx(moves[-1][1], abs=0.01) == 0.8

    # Wheel event syncs cursor position before scrolling
    moves.clear()
    wheel = QWheelEvent(
        QPointF(100, 50), QPointF(100, 50), QPoint(0, 0), QPoint(0, 120),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    )
    canvas.wheelEvent(wheel)
    assert len(moves) == 1 and pytest.approx(moves[0][0], abs=0.01) == 0.5 and pytest.approx(moves[0][1], abs=0.01) == 0.25
    assert scrolls == [(0, 40)]
    canvas.close()


def test_lan_tab_syncs_screen_checkbox_and_combines_warnings(qapp):
    from core.lan.service import LanService
    from i18n import t
    from ui.settings.lan_tab import LanTab

    svc = LanService(Mock())
    try:
        update_settings(lan_controller=False, lan_screen=True, lan_mouse=True, lan_keyboard=True)
        tab = LanTab(svc)
        assert tab.checks["screen"].isChecked()

        # External change (e.g. receiver banner Stop) unchecks checkbox on refresh
        update_settings(lan_screen=False)
        tab.refresh()
        assert not tab.checks["screen"].isChecked()

        # Both input permission warning and screen recording warning appear together
        update_settings(lan_screen=True)
        svc.online = True
        svc.permission_error = True
        svc.screen_permission_error = True
        tab.refresh()
        assert t("lan_permissions") in tab.warning.text()
        assert t("lan_screen_permissions") in tab.warning.text()
        tab.close()
    finally:
        svc.shutdown()


def test_close_screen_viewer_clears_stale_frame_and_stats(monkeypatch, qapp):
    from core.lan import clipboard, service

    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 1919, 1079)
    native.available.return_value = True
    monkeypatch.setattr(service, "backend", lambda: native)
    monkeypatch.setattr(clipboard, "ClipboardBridge", Mock())

    update_settings(lan_controller=True, lan_screen=False, lan_mouse=True, lan_keyboard=True)
    lan = service.LanService(Mock())
    monkeypatch.setattr(lan, "_codec_available", lambda: True)
    worker = Mock()
    worker.is_alive.return_value = False
    worker.commands = object()
    lan.worker = worker
    try:
        lan._connected("192.168.1.12")
        lan._message(["caps", {"v": 1, "screen": True, "codecs": ["h264"]}])
        assert lan.open_screen_viewer() is True

        img = QImage(320, 240, QImage.Format_RGB888)
        img.fill(Qt.red)
        lan.screen_window.canvas.set_frame(img)
        lan.screen_window._stats = {"fps": 30.0, "width": 320, "height": 240}
        lan.screen_window._refresh_stats()
        assert lan.screen_window.canvas._image is not None
        assert "320×240" in lan.screen_window.stats_label.text()

        lan.close_screen_viewer(notify_peer=True)
        assert lan.screen_window.canvas._image is None
        assert lan.screen_window.stats_label.text() == ""
    finally:
        lan.shutdown()


def test_windows_capturer_releases_gdi_handles_on_lock_and_getdibits_failure(monkeypatch):
    import ctypes as c
    from core.lan import screen as screen_mod

    cap = object.__new__(screen_mod.WindowsScreenCapturer)
    closed_count = []
    cap.close = lambda: closed_count.append(True)
    cap._ensure_surface = lambda w, h: None
    cap._gdi = Mock()
    cap._gdi.BitBlt.return_value = 1
    cap._gdi.GetDIBits.return_value = 0  # simulate failure
    cap._mem_dc = 1
    cap._screen_dc = 2
    cap._bitmap = 3
    cap._old_obj = 4
    cap._buf = (c.c_ubyte * (64 * 64 * 4))()

    class DummyBMI(c.Structure):
        _fields_ = [
            ("biSize", c.c_uint32), ("biWidth", c.c_int32), ("biHeight", c.c_int32),
            ("biPlanes", c.c_uint16), ("biBitCount", c.c_uint16), ("biCompression", c.c_uint32),
        ]

    cap._BITMAPINFOHEADER = DummyBMI
    disp = DisplayInfo(id="DISPLAY1", name="Display 1", left=0, top=0, width=64, height=64, primary=True)
    cap.list_displays = lambda: [disp]

    # 1. Desktop locked closes cached GDI surface before raising ScreenLockedError
    monkeypatch.setattr(screen_mod, "_windows_desktop_available", lambda: False)
    with pytest.raises(ScreenLockedError):
        cap.capture()
    assert len(closed_count) == 1

    # 2. GetDIBits failure closes cached GDI surface so next frame rebuilds it
    monkeypatch.setattr(screen_mod, "_windows_desktop_available", lambda: True)
    with pytest.raises(RuntimeError, match="GetDIBits failed"):
        cap.capture()
    assert len(closed_count) == 2
