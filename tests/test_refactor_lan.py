"""局域网模块重构的回归测试：画面变化检测、解码线程唤醒与消息分发。"""
import threading
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QImage

from config import update_settings
from core.lan.video import (
    CODEC_AVAILABLE,
    FLAG_KEYFRAME,
    H264Encoder,
    VideoDecodeWorker,
    frame_changed,
)


@pytest.mark.parametrize("offset", [0, 4096, 70_001, 99_999])
@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview])
def test_frame_changed_detects_any_single_byte(offset, kind):
    base = bytes(100_000)
    changed = bytearray(base)
    changed[offset] = 1
    assert frame_changed(base, kind(bytes(changed)))
    assert not frame_changed(base, kind(bytes(bytearray(base))))
    assert frame_changed(base, kind(base[:-4]))


class _CountingCondition(threading.Condition):
    waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        return super().wait(timeout)


def test_idle_decode_worker_does_not_poll_and_stops_promptly():
    worker = VideoDecodeWorker(on_frame_ready=Mock(), on_request_keyframe=Mock(), decoder_factory=Mock)
    cond = worker._queue_cond = _CountingCondition()
    worker.start()
    worker.join(timeout=0.7)
    assert worker.is_alive()
    assert cond.waits <= 1
    worker.stop()
    worker.join(timeout=2)
    assert not worker.is_alive()


@pytest.mark.skipif(not CODEC_AVAILABLE, reason="PyAV not installed")
def test_decode_worker_outputs_native_qt_format_with_correct_channels():
    # BGRA 通道顺序或步长弄错时，三个通道会互换或错行；宽度取非 16 倍数以产生行尾填充。
    encoder = H264Encoder(322, 240)
    raw = bytes([30, 90, 200, 255]) * (322 * 240)
    payload = encoder.encode_bgra(raw, 322, 240, 322 * 4, force_keyframe=True)[0][0]
    encoder.close()
    ready = threading.Event()
    worker = VideoDecodeWorker(on_frame_ready=ready.set, on_request_keyframe=Mock())
    worker.start()
    try:
        worker.enqueue(1, FLAG_KEYFRAME, 0, payload)
        assert ready.wait(3)
        image, stats = worker.take_latest_frame()
        assert image.format() == QImage.Format_RGB32
        assert (stats["width"], stats["height"]) == (image.width(), image.height()) == (322, 240)
        for point in ((2, 2), (319, 2), (2, 237), (319, 237)):
            color = image.pixelColor(*point)
            for actual, expected in ((color.red(), 200), (color.green(), 90), (color.blue(), 30)):
                assert abs(actual - expected) <= 12
    finally:
        worker.stop()
        worker.join(timeout=2)


@pytest.fixture
def receiver(monkeypatch):
    from core.lan import clipboard, service
    native = Mock(mac=False)
    native.bounds.return_value = (0, 0, 100, 100)
    native.available.return_value = True
    monkeypatch.setattr(service, "backend", lambda: native)
    monkeypatch.setattr(clipboard, "ClipboardBridge", Mock())
    update_settings(lan_controller=False, lan_mouse=True, lan_keyboard=True)
    lan = service.LanService(Mock())
    lan.worker = Mock()
    lan.worker.is_alive.return_value = False
    lan._connected("192.168.1.2")
    lan._message(["hello", False, True, True, "Peer"])
    yield lan, native
    lan.shutdown()


def test_window_input_still_requires_active_screen_share(receiver):
    lan, native = receiver
    for msg in (["win_enter"], ["win_move", .5, .5], ["win_key", 65, True], ["win_button", 0, True]):
        lan._message(msg)
    assert not lan.control.window_active
    native.move.assert_not_called()
    native.key.assert_not_called()
    native.button.assert_not_called()

    lan.screen_streamer = Mock()
    lan._message(["win_enter"])
    lan._message(["win_key", 65, True])
    native.key.assert_called_once_with(65, True)


@pytest.mark.parametrize("msg", [
    ["hello", False, True, True, "Again"],
    ["caps", {"screen": "yes", "codecs": []}],
    ["caps"],
    ["screen_start", 1, "hd"],
    ["screen_config", "", None],
    ["enter", "left", 2],
])
def test_invalid_messages_are_still_rejected(receiver, msg):
    lan, _ = receiver
    with pytest.raises(ValueError):
        lan._message(msg)
    # 经由真实事件入口时，非法消息必须断开会话。
    lan._handle(lan.worker, "message", msg)
    assert not lan.online and lan.control is None


def test_input_messages_are_ignored_without_local_input_backend(receiver):
    lan, native = receiver
    lan._disable_input()
    for msg in (["no_input"], ["ping"], ["enter", "left", .5], ["key", 65, True]):
        lan._message(msg)
    assert lan.online
    native.key.assert_not_called()
