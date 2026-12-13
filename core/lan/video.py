"""Low-latency H.264 encode/decode pipeline and background workers built on PyAV."""
from __future__ import annotations

from fractions import Fraction
import logging
import queue
import sys
import threading
import time
from typing import Callable, Optional

from .screen import (
    CapturedFrame,
    DisplayInfo,
    ScreenLockedError,
    ScreenPermissionError,
    create_capturer,
)

logger = logging.getLogger(__name__)

try:
    import av  # type: ignore

    CODEC_AVAILABLE = True
except Exception:
    av = None  # type: ignore
    CODEC_AVAILABLE = False

QUALITY_PRESETS: dict[str, dict[str, int]] = {
    "smooth": {"max_width": 1280, "max_height": 720, "fps": 30, "bitrate": 2_000_000},
    "balanced": {"max_width": 1920, "max_height": 1080, "fps": 30, "bitrate": 4_000_000},
    "hd": {"max_width": 2560, "max_height": 1600, "fps": 25, "bitrate": 8_000_000},
}

DEFAULT_QUALITY = "balanced"
FLAG_KEYFRAME = 0x01
CODEC_H264 = 1
MAX_DECODE_PIXELS = 24_000_000
MAX_DECODE_DIM = 8192


def _is_newer_stream(stream_id: int, reference: int) -> bool:
    """Return True if 16-bit wrapping stream_id is strictly newer than reference."""
    diff = (stream_id - reference) & 0xFFFF
    return 0 < diff < 0x8000


def normalize_quality(quality: str) -> str:
    return quality if quality in QUALITY_PRESETS else DEFAULT_QUALITY


def compute_encoded_size(src_w: int, src_h: int, quality: str = DEFAULT_QUALITY) -> tuple[int, int]:
    """Scale (src_w, src_h) down to fit quality preset while keeping even H.264 dimensions."""
    preset = QUALITY_PRESETS[normalize_quality(quality)]
    max_w, max_h = preset["max_width"], preset["max_height"]
    scale = min(1.0, max_w / max(1, src_w), max_h / max(1, src_h))
    out_w = max(64, int(src_w * scale) & ~1)
    out_h = max(64, int(src_h * scale) & ~1)
    return out_w, out_h


def frame_changed(prev: Optional[bytes], curr: bytes | bytearray | memoryview) -> bool:
    """Fast change detector for raw BGRA buffers (skips encoding identical static frames)."""
    if prev is None or len(prev) != len(curr):
        return True
    mv_prev = memoryview(prev)
    mv_curr = memoryview(curr)
    total = len(mv_curr)
    # Sample 32 stripes first so motion returns True in microseconds.
    if total >= 8192:
        step = total // 32
        for off in range(0, total - 128, step):
            if mv_prev[off : off + 128] != mv_curr[off : off + 128]:
                return True
    return mv_prev != mv_curr


def _encoder_candidates() -> list[tuple[str, dict[str, str]]]:
    # Prefer libx264 zerolatency first: guaranteed 0-frame pipeline lag on interactive
    # remote desktops (hardware encoders like VideoToolbox buffer ~4 frames, which
    # causes noticeable lag on sparse desktop updates). Hardware encoders remain fallbacks.
    candidates: list[tuple[str, dict[str, str]]] = [
        ("libx264", {"preset": "ultrafast", "tune": "zerolatency", "repeat-headers": "1"}),
    ]
    if sys.platform == "darwin":
        candidates.append(("h264_videotoolbox", {"realtime": "1", "allow_sw": "1"}))
    elif sys.platform == "win32":
        candidates.extend([
            ("h264_nvenc", {"preset": "p1", "tune": "ull", "zerolatency": "1"}),
            ("h264_qsv", {"preset": "veryfast"}),
            ("h264_mf", {"rate_control": "cbr"}),
        ])
    return candidates


class H264Encoder:
    """Zero-latency Annex-B H.264 encoder accepting raw BGRA frames."""

    def __init__(self, width: int, height: int, fps: int = 30, bitrate: int = 4_000_000) -> None:
        if not CODEC_AVAILABLE:
            raise ImportError("PyAV (av) is required for H.264 encoding")
        self.width = max(64, width & ~1)
        self.height = max(64, height & ~1)
        self.fps = max(5, min(60, int(fps)))
        self.bitrate = max(300_000, int(bitrate))
        self.codec_name = ""
        self._ctx = None
        self._pts = 0
        self._bgra_frame = None
        self._bgra_size: tuple[int, int] = (0, 0)
        self._open_encoder()

    def _open_encoder(self) -> None:
        last_err: Optional[Exception] = None
        for name, opts in _encoder_candidates():
            if name not in av.codecs_available:
                continue
            ctx = None
            try:
                ctx = av.CodecContext.create(name, "w")
                ctx.width = self.width
                ctx.height = self.height
                ctx.pix_fmt = "yuv420p"
                ctx.time_base = Fraction(1, self.fps)
                ctx.framerate = Fraction(self.fps, 1)
                ctx.bit_rate = self.bitrate
                ctx.gop_size = self.fps * 2
                ctx.max_b_frames = 0
                ctx.options = dict(opts)
                ctx.open()
                self._ctx = ctx
                self.codec_name = name
                logger.info(
                    "LAN H.264 encoder opened: %s (%dx%d @ %dfps, %d bps)",
                    name, self.width, self.height, self.fps, self.bitrate,
                )
                return
            except Exception as exc:
                last_err = exc
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
        raise RuntimeError(f"No usable H.264 encoder found ({last_err})")

    def _fill_bgra_frame(self, data: bytes | bytearray | memoryview, src_w: int, src_h: int, stride: int):
        if self._bgra_frame is None or self._bgra_size != (src_w, src_h):
            self._bgra_frame = av.VideoFrame(src_w, src_h, "bgra")
            self._bgra_size = (src_w, src_h)
        plane = self._bgra_frame.planes[0]
        dst_stride = plane.line_size
        dst = memoryview(plane)
        src = memoryview(data)
        if stride == dst_stride:
            total = dst_stride * src_h
            dst[:total] = src[:total]
        else:
            row_bytes = src_w * 4
            for y in range(src_h):
                s0 = y * stride
                d0 = y * dst_stride
                dst[d0 : d0 + row_bytes] = src[s0 : s0 + row_bytes]
        return self._bgra_frame

    def encode_bgra(
        self,
        data: bytes | bytearray | memoryview,
        src_w: int,
        src_h: int,
        stride: int,
        *,
        force_keyframe: bool = False,
    ) -> list[tuple[bytes, bool]]:
        if self._ctx is None:
            raise RuntimeError("Encoder closed")
        bgra = self._fill_bgra_frame(data, src_w, src_h, stride)
        yuv = bgra.reformat(width=self.width, height=self.height, format="yuv420p")
        yuv.pts = self._pts
        self._pts += 1
        if force_keyframe:
            yuv.pict_type = av.video.frame.PictureType.I
        packets = self._ctx.encode(yuv)
        out: list[tuple[bytes, bool]] = []
        for pkt in packets:
            raw = bytes(pkt)
            if raw:
                out.append((raw, bool(pkt.is_keyframe)))
        return out

    def close(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None
        self._bgra_frame = None


class H264Decoder:
    """Low-latency Annex-B H.264 decoder outputting RGB24 buffers / QImages."""

    def __init__(self) -> None:
        if not CODEC_AVAILABLE:
            raise ImportError("PyAV (av) is required for H.264 decoding")
        self._ctx = None
        self.reset()

    def reset(self) -> None:
        self.close()
        ctx = av.CodecContext.create("h264", "r")
        # SLICE threading avoids multi-frame decode buffering latency.
        ctx.thread_type = "SLICE"
        ctx.open()
        self._ctx = ctx

    def decode_rgb(self, payload: bytes) -> list[tuple[bytes, int, int, int]]:
        if self._ctx is None:
            raise RuntimeError("Decoder closed")
        packet = av.Packet(payload)
        frames = self._ctx.decode(packet)
        result: list[tuple[bytes, int, int, int]] = []
        for frame in frames:
            w, h = int(frame.width), int(frame.height)
            if w <= 0 or h <= 0 or w > MAX_DECODE_DIM or h > MAX_DECODE_DIM or w * h > MAX_DECODE_PIXELS:
                raise ValueError(f"Decoded frame dimensions out of range ({w}x{h})")
            rgb = frame.reformat(format="rgb24")
            plane = rgb.planes[0]
            result.append((bytes(plane), int(rgb.width), int(rgb.height), int(plane.line_size)))
        return result

    def close(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None


class ScreenStreamWorker(threading.Thread):
    """Receiver-side background thread: capture display -> skip static -> H.264 encode -> send."""

    def __init__(
        self,
        *,
        display_id: str,
        quality: str,
        send_packet: Callable[[int, int, int, bytes], None],
        backlog: Callable[[], int],
        on_displays: Callable[[list[DisplayInfo]], None],
        on_meta: Callable[[int, DisplayInfo, int, int, int, str], None],
        on_state: Callable[[str, str], None],
        capturer_factory: Callable[[], object] = create_capturer,
        encoder_factory: Callable[..., H264Encoder] = H264Encoder,
        initial_stream_id: int = 0,
    ) -> None:
        super().__init__(daemon=True, name="LAN-ScreenStream")
        self._send_packet = send_packet
        self._backlog = backlog
        self._on_displays = on_displays
        self._on_meta = on_meta
        self._on_state = on_state
        self._capturer_factory = capturer_factory
        self._encoder_factory = encoder_factory

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._display_id = display_id
        self._quality = normalize_quality(quality)
        self._config_gen = 1
        self._kf_gen = 1
        self._stream_id = int(initial_stream_id) & 0xFFFF

    def reconfigure(self, display_id: Optional[str] = None, quality: Optional[str] = None) -> None:
        with self._lock:
            if display_id is not None:
                self._display_id = display_id
            if quality is not None:
                self._quality = normalize_quality(quality)
            self._config_gen += 1
            self._kf_gen += 1
        self._wake_event.set()

    def request_keyframe(self) -> None:
        with self._lock:
            self._kf_gen += 1
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _sleep(self, seconds: float) -> None:
        if seconds > 0 and not self._stop_event.is_set():
            self._wake_event.wait(seconds)
            self._wake_event.clear()

    def run(self) -> None:
        capturer = None
        encoder: Optional[H264Encoder] = None
        prev_raw: Optional[bytes] = None
        current_sig: Optional[tuple] = None
        locked = False
        static_streak = 0
        last_display_check = 0.0
        last_displays_sig: list[dict] = []
        applied_config_gen = 0
        applied_kf_gen = 0
        start_mono = time.monotonic()

        try:
            capturer = self._capturer_factory()
            while not self._stop_event.is_set():
                with self._lock:
                    wanted_display = self._display_id
                    wanted_quality = self._quality
                    config_gen = self._config_gen
                    kf_gen = self._kf_gen
                config_dirty = config_gen != applied_config_gen
                force_kf = kf_gen != applied_kf_gen

                preset = QUALITY_PRESETS[wanted_quality]
                target_fps = preset["fps"]
                frame_interval = 1.0 / target_fps

                # Backpressure: skip capturing a new raw frame when the network queue
                # already holds encoded packets so we never drop an encoded P-frame.
                if self._backlog() >= 3 and not force_kf:
                    self._sleep(0.015)
                    continue

                now = time.monotonic()
                if config_dirty or now - last_display_check >= 2.0:
                    last_display_check = now
                    try:
                        displays = capturer.list_displays()
                        sig = [d.to_dict() for d in displays]
                        if sig != last_displays_sig:
                            last_displays_sig = sig
                            self._on_displays(displays)
                    except Exception:
                        pass

                loop_start = time.monotonic()
                try:
                    frame: CapturedFrame = capturer.capture(wanted_display)
                except ScreenPermissionError:
                    self._on_state("error", "permission")
                    return
                except ScreenLockedError:
                    if not locked:
                        locked = True
                        self._on_state("paused", "locked")
                    self._sleep(0.5)
                    continue
                except Exception as exc:
                    logger.warning("LAN screen capture error (%s)", type(exc).__name__)
                    self._sleep(0.25)
                    continue

                if locked:
                    locked = False
                    force_kf = True
                    prev_raw = None
                    self._on_state("streaming", "")

                enc_w, enc_h = compute_encoded_size(frame.width, frame.height, wanted_quality)
                sig_now = (
                    frame.display.id,
                    frame.display.left,
                    frame.display.top,
                    frame.display.width,
                    frame.display.height,
                    frame.width,
                    frame.height,
                    enc_w,
                    enc_h,
                    wanted_quality,
                )
                if encoder is None or config_dirty or sig_now != current_sig:
                    if encoder is not None:
                        encoder.close()
                        encoder = None
                    try:
                        encoder = self._encoder_factory(
                            enc_w, enc_h, fps=target_fps, bitrate=preset["bitrate"]
                        )
                    except Exception as exc:
                        logger.warning("LAN H.264 encoder init failed (%s)", type(exc).__name__)
                        self._on_state("error", "codec")
                        return
                    self._stream_id = (self._stream_id + 1) & 0xFFFF or 1
                    current_sig = sig_now
                    prev_raw = None
                    force_kf = True
                    static_streak = 0
                    applied_config_gen = config_gen
                    self._on_meta(
                        self._stream_id,
                        frame.display,
                        enc_w,
                        enc_h,
                        target_fps,
                        encoder.codec_name or "h264",
                    )
                    self._on_state("streaming", "")

                raw_bytes = frame.data if isinstance(frame.data, bytes) else bytes(frame.data)
                if not force_kf and not frame_changed(prev_raw, raw_bytes):
                    static_streak = min(static_streak + 1, 30)
                    # Relax polling rate slightly when the desktop is completely idle.
                    idle_interval = frame_interval if static_streak < 10 else 0.1
                    self._sleep(max(0.005, idle_interval - (time.monotonic() - loop_start)))
                    continue

                static_streak = 0

                try:
                    packets = encoder.encode_bgra(
                        raw_bytes,
                        frame.width,
                        frame.height,
                        frame.stride,
                        force_keyframe=force_kf,
                    )
                except Exception as exc:
                    logger.warning("LAN H.264 encode failed (%s)", type(exc).__name__)
                    self._on_state("error", "codec")
                    return

                # 仅在编码器实际产出包后才提交 prev_raw / applied_kf_gen，避免硬件编码器
                # 首次缓冲帧返回空包时后续静止画面永久跳过编码导致“等待画面”卡死。
                if packets:
                    prev_raw = raw_bytes
                    if force_kf and any(is_kf for _, is_kf in packets):
                        applied_kf_gen = kf_gen

                pts_ms = int((time.monotonic() - start_mono) * 1000) & 0xFFFFFFFF
                for payload, is_kf in packets:
                    if self._stop_event.is_set():
                        break
                    flags = FLAG_KEYFRAME if is_kf else 0
                    self._send_packet(self._stream_id, flags, pts_ms, payload)

                elapsed = time.monotonic() - loop_start
                self._sleep(max(0.0, frame_interval - elapsed))
        finally:
            if encoder is not None:
                encoder.close()
            if capturer is not None:
                try:
                    capturer.close()
                except Exception:
                    pass


class _LockedDeque(list):
    """薄包装，保留原子条件锁过滤能力的同时兼容测试里的 .qsize() / .get_nowait() 断言。"""
    def qsize(self) -> int:
        return len(self)

    def get_nowait(self):
        if not self:
            raise queue.Empty
        return self.pop(0)


class VideoDecodeWorker(threading.Thread):
    """Controller-side background thread: decode Annex-B packets -> latest QImage slot."""

    def __init__(
        self,
        *,
        on_frame_ready: Callable[[], None],
        on_request_keyframe: Callable[[], None],
        on_error: Optional[Callable[[str], None]] = None,
        decoder_factory: Callable[[], H264Decoder] = H264Decoder,
    ) -> None:
        super().__init__(daemon=True, name="LAN-VideoDecode")
        self._on_frame_ready = on_frame_ready
        self._on_request_keyframe = on_request_keyframe
        self._on_error = on_error
        self._decoder_factory = decoder_factory

        self._queue_max = 32
        self._queue: _LockedDeque = _LockedDeque()
        self._queue_cond = threading.Condition()
        self._stop_event = threading.Event()
        self._slot_lock = threading.Lock()
        self._latest_image = None
        self._latest_stats: dict = {"fps": 0.0, "width": 0, "height": 0}
        self._signal_pending = False
        self._expected_stream_id: Optional[int] = None
        self._active_stream_id: Optional[int] = None
        self._need_keyframe = True
        self._reset_pending = False
        self._last_kf_request = 0.0

    def set_stream(self, stream_id: int) -> None:
        with self._slot_lock:
            self._expected_stream_id = stream_id
            if self._active_stream_id == stream_id and not self._need_keyframe:
                # The IDR for this stream arrived via aux before screen_meta; keep decoding.
                return
            self._need_keyframe = True
            self._reset_pending = True
        # 在队列条件锁内原地过滤旧流包，严格保持 FIFO 顺序且绝不丢弃 stop 哨兵。
        with self._queue_cond:
            filtered = [
                item for item in self._queue
                if item[0] == "stop" or (item[0] == "pkt" and item[1] == stream_id)
            ]
            self._queue.clear()
            self._queue.extend(filtered)
            self._queue_cond.notify()

    def enqueue(self, stream_id: int, flags: int, pts_ms: int, payload: bytes) -> None:
        if self._stop_event.is_set():
            return
        pkt = ("pkt", stream_id, flags, pts_ms, payload)
        dropped = False
        with self._queue_cond:
            if self._stop_event.is_set():
                return
            if len(self._queue) >= self._queue_max:
                self._queue.clear()
                dropped = True
                if flags & FLAG_KEYFRAME:
                    self._queue.append(pkt)
                    self._queue_cond.notify()
            else:
                self._queue.append(pkt)
                self._queue_cond.notify()
        if dropped:
            with self._slot_lock:
                self._need_keyframe = True
            if not (flags & FLAG_KEYFRAME):
                self._maybe_request_keyframe()

    def take_latest_frame(self):
        with self._slot_lock:
            img = self._latest_image
            stats = dict(self._latest_stats)
            self._signal_pending = False
            return img, stats

    def stop(self) -> None:
        self._stop_event.set()
        with self._queue_cond:
            self._queue.append(("stop",))
            self._queue_cond.notify_all()

    def _maybe_request_keyframe(self) -> None:
        now = time.monotonic()
        should_request = False
        with self._slot_lock:
            if now - self._last_kf_request >= 1.0:
                self._last_kf_request = now
                should_request = True
        if should_request:
            self._on_request_keyframe()

    def run(self) -> None:
        from PySide6.QtGui import QImage

        decoder: Optional[H264Decoder] = None
        fps_window_start = time.monotonic()
        fps_frames = 0
        current_fps = 0.0

        try:
            decoder = self._decoder_factory()
            while not self._stop_event.is_set():
                with self._queue_cond:
                    if not self._queue:
                        self._queue_cond.wait(timeout=0.2)
                    if not self._queue:
                        continue
                    item = self._queue.pop(0)
                tag = item[0]
                if tag == "stop":
                    return
                _, stream_id, flags, _pts_ms, payload = item
                is_kf = bool(flags & FLAG_KEYFRAME)

                do_reset = False
                need_kf = False
                skip = False
                with self._slot_lock:
                    expected = self._expected_stream_id
                    active = self._active_stream_id
                    if self._reset_pending:
                        do_reset = True
                        self._reset_pending = False
                        self._need_keyframe = True
                        self._active_stream_id = None
                        active = None
                    if expected is not None and stream_id != expected:
                        # Allow early arrival of a newer stream's IDR (and its subsequent frames)
                        # when the aux video packet beats screen_meta over the control channel.
                        if _is_newer_stream(stream_id, expected) and (is_kf or active == stream_id):
                            if active != stream_id:
                                do_reset = True
                                self._active_stream_id = stream_id
                                self._need_keyframe = True
                        else:
                            skip = True
                    elif active is not None and stream_id != active:
                        do_reset = True
                        self._active_stream_id = stream_id
                        self._need_keyframe = True
                    elif active is None:
                        self._active_stream_id = stream_id

                    if not skip:
                        need_kf = self._need_keyframe
                        if need_kf and is_kf:
                            self._need_keyframe = False

                if skip:
                    continue
                if do_reset:
                    decoder.reset()
                if need_kf and not is_kf:
                    self._maybe_request_keyframe()
                    continue
                try:
                    decoded = decoder.decode_rgb(payload)
                except Exception as exc:
                    logger.debug("LAN H.264 decode error (%s)", type(exc).__name__)
                    decoder.reset()
                    with self._slot_lock:
                        self._need_keyframe = True
                    self._maybe_request_keyframe()
                    continue
                if not decoded:
                    continue
                rgb_bytes, width, height, line_size = decoded[-1]
                # Deep-copy into Qt-owned QImage before crossing thread boundary.
                img = QImage(rgb_bytes, width, height, line_size, QImage.Format_RGB888).copy()
                fps_frames += len(decoded)
                now = time.monotonic()
                dt = now - fps_window_start
                if dt >= 1.0:
                    current_fps = round(fps_frames / dt, 1)
                    fps_frames = 0
                    fps_window_start = now
                notify = False
                with self._slot_lock:
                    self._latest_image = img
                    self._latest_stats = {
                        "fps": current_fps,
                        "width": width,
                        "height": height,
                    }
                    if not self._signal_pending:
                        self._signal_pending = True
                        notify = True
                if notify:
                    self._on_frame_ready()
        except Exception as exc:
            logger.warning("LAN video decode worker exited (%s)", type(exc).__name__)
            if self._on_error is not None and not self._stop_event.is_set():
                try:
                    self._on_error("codec")
                except Exception:
                    pass
        finally:
            with self._slot_lock:
                self._latest_image = None
            with self._queue_cond:
                self._queue.clear()
            if decoder is not None:
                decoder.close()
