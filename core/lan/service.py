"""Qt owner of a single LAN session. Worker events are scoped to their originating run."""
import logging
import sys
import time

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

import config
from config import IS_APPSTORE_BUILD, flush_settings, settings, update_settings
from .control import Control, CTRL, META, backend

logger = logging.getLogger(__name__)
SUPPORTED = sys.platform in ("darwin", "win32") and not IS_APPSTORE_BUILD


class LanService(QObject):
    changed = Signal()
    notice = Signal(str)
    screen_frame_ready = Signal()
    screen_state_changed = Signal()
    _event = Signal(object, str, object)
    _screen_event = Signal(object, str, object)

    def __init__(self, monitor):
        super().__init__()
        self.monitor = monitor
        self.worker = self.control = self.bridge = None
        self.screen_streamer = self.video_decoder = None
        self.screen_window = self.screen_banner = None
        self.retiring = []
        self.retiring_screen = []
        self.status = "off"
        self.code = ""
        self.devices = {}
        self.ips = []
        self.paused = self.online = self.permission_error = False
        self.screen_permission_error = False
        self.peer_screen_supported = self.peer_screen_enabled = False
        self.peer_displays = []
        self.screen_stream_state = "idle"
        self.screen_stream_reason = ""
        self.screen_meta = {}
        self.screen_display_id = ""
        self.screen_quality = settings().lan_screen_quality
        self._screen_stream_seq = 0
        self._remote_leave_until = 0.0
        self.stopping = False
        self._closing_screen_window = False
        self._event.connect(self._handle, Qt.QueuedConnection)
        self._screen_event.connect(self._handle_screen_event, Qt.QueuedConnection)
        self.retry = QTimer(self, singleShot=True)
        self.retry.timeout.connect(self.start)
        self.timer = QTimer(self, interval=200)
        self.timer.timeout.connect(self._tick)
        self.pending_keys = []
        self.seq = 0

    @property
    def active(self):
        return bool(self.control and self.control.active)

    @property
    def window_active(self):
        return bool(self.control and self.control.window_active)

    @property
    def screen_streaming(self):
        return self.screen_streamer is not None

    @property
    def can_view_screen(self):
        return bool(
            self.online
            and settings().lan_controller
            and self.peer_screen_supported
            and self.peer_screen_enabled
            and self._codec_available()
        )

    @staticmethod
    def _codec_available():
        try:
            from .video import CODEC_AVAILABLE
            return bool(CODEC_AVAILABLE)
        except Exception:
            return False

    @staticmethod
    def _has_screen_permission():
        try:
            from .screen import has_screen_permission
            return bool(has_screen_permission())
        except Exception:
            return False

    @staticmethod
    def _request_screen_permission():
        try:
            from .screen import request_screen_permission
            return bool(request_screen_permission())
        except Exception:
            return False

    def _status(self, status):
        self.status = status
        self.changed.emit()

    def start(self, manual=False):
        self.stop()
        if self.stopping or not SUPPORTED:
            self._status("off")
            return
        # A failed atomic replace must not turn a revoked certificate into an
        # automatic connection on the next launch. Retry before any networking.
        try:
            marker = config.get_config_dir() / "lan-revoked"
            if marker.exists():
                update_settings(lan_peer_cert="", lan_peer_name="", lan_address="")
                if not flush_settings():
                    self._save_error()
                    return
                marker.unlink()
            elif self.status == "save_error" and not flush_settings():
                self._save_error()
                return
        except OSError:
            self._save_error()
            return
        s = settings()
        if not s.lan_enabled:
            self._status("off")
            return
        if self.paused:
            self._status("paused")
            return
        if not manual and ((not s.lan_controller and not s.lan_peer_cert)
                           or (s.lan_peer_cert and not s.lan_auto)):
            self._status("idle")
            return
        try:
            from .network import Network
            self.worker = Network(s, self._event.emit)
            self.worker.start()
            self._status("starting")
        except ImportError:
            self._status("dependency")

    def _save_error(self, notice="save_error"):
        self.stop()
        self._status("save_error")
        self.notice.emit(notice)

    def configure(self, **changes):
        options = update_settings(**changes)
        if not flush_settings():
            self._save_error()
            return
        live_keys = {"lan_edge", "lan_screen", "lan_screen_quality"}
        if changes.keys() <= live_keys or (self.online and changes.keys() <= (live_keys | {"lan_auto"})):
            if "lan_edge" in changes and self.online and self.control and self.control.controller:
                self.home()
                self.control.edge = options.lan_edge
            if "lan_screen" in changes and not options.lan_controller:
                if options.lan_screen:
                    if not self._codec_available():
                        self.notice.emit("screen_dependency")
                    elif not self._has_screen_permission():
                        granted = self._request_screen_permission() or self._has_screen_permission()
                        self.screen_permission_error = not granted
                        if not granted:
                            self.notice.emit("screen_permissions")
                    else:
                        self.screen_permission_error = False
                else:
                    self.screen_permission_error = False
                    self._stop_screen_streamer(notify_reason="disabled")
                    if self.control and self.control.window_active:
                        self.control.release_window(notify=self.online)
                if self.online:
                    self._send_caps()
            if "lan_screen_quality" in changes:
                self.screen_quality = options.lan_screen_quality
                if self.online and options.lan_controller and self.video_decoder is not None:
                    self._send(["screen_config", self.screen_display_id, self.screen_quality])
            self.changed.emit()
            self.screen_state_changed.emit()
            return
        if "lan_enabled" in changes:
            self.paused = False
        if "lan_controller" in changes and not options.lan_controller and self.screen_window is not None:
            self._closing_screen_window = True
            try:
                self.screen_window.clear_frame()
                self.screen_window.hide()
            except Exception:
                pass
            finally:
                self._closing_screen_window = False
        self.start(manual=self.online and bool(options.lan_peer_cert))

    def connect_to(self, ip):
        from .network import local_ip
        if not local_ip(ip):
            self.notice.emit("ip")
            return
        s = settings()
        if s.lan_peer_cert:
            update_settings(lan_address=ip)
            self.start(manual=True)
        elif self.worker and self.status in ("ready", "retry"):
            self.worker.post(self.worker.addresses, ip)
            self._status("connecting")

    def confirm(self, accept):
        if self.worker and self.code:
            self.code = ""
            self.worker.post(self.worker.answer, accept)
            self._status("confirming" if accept else "failed")

    def forget(self):
        self.stop()
        update_settings(lan_peer_cert="", lan_peer_name="", lan_address="")
        if not flush_settings():
            # This empty file can still be created when replacing settings.json
            # is denied (e.g. a locked file on Windows). Never store credentials.
            try:
                (config.get_config_dir() / "lan-revoked").touch(mode=0o600)
            except OSError:
                logger.error("LAN revocation could not be persisted. Retry before restarting.")
                self._save_error("revocation_error")
                return
            self._save_error()
            return
        self.start()

    def pause(self):
        self.paused = not self.paused
        self.start(manual=not self.paused and bool(settings().lan_peer_cert))

    def disconnect(self):
        self.configure(lan_enabled=False)

    def home(self):
        if self.control:
            self.control.release()
            if self.control.window_active:
                self.control.release_window()

    def _safe_emit(self, signal, *args):
        """后台线程调用的 Qt 信号发射包装，防止退出析构后抛 RuntimeError。"""
        if self.stopping:
            return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _stop_screen_streamer(self, notify_reason=None):
        self.retiring_screen = [w for w in self.retiring_screen if w.is_alive()]
        streamer = self.screen_streamer
        self.screen_streamer = None
        if streamer is not None:
            streamer.stop()
            self.retiring_screen.append(streamer)
        if self.worker is not None and hasattr(self.worker, "clear_video"):
            self.worker.clear_video()
        if self.control is not None:
            self.control.stream_bounds = None
            if not settings().lan_controller and self.control.window_active:
                self.control.release_window(notify=False)
        self._hide_screen_banner()
        if notify_reason and self.online:
            self._send(["screen_state", "stopped", notify_reason])
        if streamer is not None:
            self.screen_stream_state = "stopped" if notify_reason else "idle"
            self.screen_stream_reason = notify_reason or ""
            self.changed.emit()
            self.screen_state_changed.emit()

    def _stop_video_decoder(self):
        self.retiring_screen = [w for w in self.retiring_screen if w.is_alive()]
        if self.worker is not None and hasattr(self.worker, "set_video_sink"):
            self.worker.set_video_sink(None)
        decoder = self.video_decoder
        self.video_decoder = None
        if decoder is not None:
            decoder.stop()
            self.retiring_screen.append(decoder)

    def _show_screen_banner(self):
        try:
            from PySide6.QtWidgets import QApplication
            if QApplication.instance() is None:
                return
            if self.screen_banner is None:
                from ui.lan_screen_banner import LanScreenBanner
                self.screen_banner = LanScreenBanner(self)
            self.screen_banner.refresh()
            self.screen_banner.show_top_center()
        except Exception as exc:
            logger.debug("LAN screen banner unavailable (%s)", type(exc).__name__)

    def _hide_screen_banner(self):
        if self.screen_banner is not None:
            try:
                self.screen_banner.hide()
            except Exception:
                pass

    def stop_screen_sharing(self):
        """Receiver-side action: immediately stop sharing and disable remote screen until re-enabled."""
        if self.control and self.control.window_active:
            self.control.release_window(notify=self.online)
        self._stop_screen_streamer(notify_reason="receiver_stopped")
        if not settings().lan_controller and settings().lan_screen:
            update_settings(lan_screen=False)
            if not flush_settings():
                logger.warning("Failed to persist lan_screen=False after stopping screen sharing")
            self.screen_permission_error = False
            if self.online:
                self._send_caps()
            self.changed.emit()
            self.screen_state_changed.emit()

    def _present_screen_window(self):
        try:
            from PySide6.QtWidgets import QApplication
            if QApplication.instance() is not None:
                if self.screen_window is None:
                    from ui.lan_screen_window import LanScreenWindow
                    self.screen_window = LanScreenWindow(self)
                self.screen_window.refresh_state()
                self.screen_window.show()
                self.screen_window.raise_()
                self.screen_window.activateWindow()
        except Exception as exc:
            logger.warning("Failed to open LAN screen window (%s)", type(exc).__name__)

    def open_screen_viewer(self):
        """Controller-side action: open Remote Desktop window and request H.264 stream."""
        s = settings()
        if not self.online or not s.lan_controller:
            return False
        if not self._codec_available():
            self.notice.emit("screen_dependency")
            return False
        if not self.peer_screen_supported:
            self.notice.emit("screen_unsupported")
            return False
        if not self.peer_screen_enabled:
            self.notice.emit("screen_disabled")
            return False

        # Already streaming/starting: just bring the viewer window to front without restarting encoder.
        if self.video_decoder is not None and self.screen_stream_state in ("starting", "streaming", "paused"):
            self._present_screen_window()
            return True

        from .video import VideoDecodeWorker

        if self.video_decoder is None:
            decoder = VideoDecodeWorker(
                on_frame_ready=self.screen_frame_ready.emit,
                on_request_keyframe=lambda: self._screen_event.emit(decoder, "req_keyframe", None),
            )
            self.video_decoder = decoder
            if self.worker is not None and hasattr(self.worker, "set_video_sink"):
                self.worker.set_video_sink(decoder.enqueue)
            decoder.start()

        self.screen_quality = s.lan_screen_quality
        self.screen_stream_state = "starting"
        self.screen_stream_reason = ""
        self._send(["screen_start", self.screen_display_id, self.screen_quality])
        self._present_screen_window()

        self.changed.emit()
        self.screen_state_changed.emit()
        return True

    def close_screen_viewer(self, notify_peer=True):
        """Controller-side action: stop decoding, notify receiver, and hide window."""
        if self.control and self.control.window_active:
            self.control.release_window(notify=bool(notify_peer and self.online))
        had_decoder = self.video_decoder is not None
        self._stop_video_decoder()
        if notify_peer and self.online and had_decoder:
            self._send(["screen_stop"])
        self.screen_stream_state = "idle"
        self.screen_stream_reason = ""
        self.screen_meta = {}
        if self.screen_window is not None and not self._closing_screen_window:
            self._closing_screen_window = True
            try:
                self.screen_window.clear_frame()
                self.screen_window.hide()
            finally:
                self._closing_screen_window = False
        self.changed.emit()
        self.screen_state_changed.emit()

    def set_screen_display(self, display_id):
        self.screen_display_id = str(display_id or "")
        if self.online and settings().lan_controller and self.video_decoder is not None:
            self._send(["screen_config", self.screen_display_id, self.screen_quality])

    def set_screen_quality(self, quality):
        from .video import normalize_quality
        self.configure(lan_screen_quality=normalize_quality(quality))

    def take_latest_screen_frame(self):
        if self.video_decoder is None:
            return None, {}
        return self.video_decoder.take_latest_frame()

    def window_enter(self):
        if not self.online or not self.control or not self.control.controller:
            return False
        if self.control.active:
            return False
        if self.control.window_active:
            return True
        return self.control.enter_window()

    def window_leave(self):
        if self.control and self.control.window_active:
            self.control.release_window(notify=self.online)

    def send_window_move(self, nx, ny):
        if not (self.online and self.control and self.control.controller
                and self.control.window_active and self.control.mouse and not self.control.active):
            return
        nx = min(1.0, max(0.0, float(nx)))
        ny = min(1.0, max(0.0, float(ny)))
        self._send(["win_move", round(nx, 5), round(ny, 5)])

    def send_window_button(self, button, down):
        if not (self.online and self.control and self.control.controller
                and self.control.window_active and self.control.mouse and not self.control.active):
            return
        self._input(["win_button", int(button), bool(down)])

    def send_window_scroll(self, dx, dy):
        if not (self.online and self.control and self.control.controller
                and self.control.window_active and self.control.mouse and not self.control.active):
            return
        dx = max(-32768, min(32767, int(dx)))
        dy = max(-32768, min(32767, int(dy)))
        if dx or dy:
            self._input(["win_scroll", dx, dy])

    def send_window_key(self, key, down):
        if not (self.online and self.control and self.control.controller
                and self.control.window_active and self.control.keyboard and not self.control.active):
            return
        if not (8 <= int(key) <= 254):
            return
        key = int(key)
        down = bool(down)
        if down:
            self.control.keys.add(key)
        else:
            self.control.keys.discard(key)
        self._input(["win_key", key, down])

    def stop(self):
        self.retry.stop()
        self.timer.stop()
        self.online = False
        self.code = ""
        self.devices.clear()
        self.pending_keys.clear()
        self.peer_screen_supported = False
        self.peer_screen_enabled = False
        self.peer_displays = []
        self.screen_stream_state = "idle"
        self.screen_stream_reason = ""
        self.screen_meta = {}
        self.screen_permission_error = False
        self._stop_screen_streamer(notify_reason=None)
        self._stop_video_decoder()
        if self.screen_window is not None and not self._closing_screen_window:
            self._closing_screen_window = True
            try:
                self.screen_window.clear_frame()
                self.screen_window.refresh_state()
            except Exception:
                pass
            finally:
                self._closing_screen_window = False
        if self.bridge:
            self.bridge.close()
            self.bridge = None
        if self.control:
            try:
                self.control.release(False)
                if self.control.window_active:
                    self.control.release_window(False)
            except Exception:
                logger.warning("LAN input release failed")
            finally:
                self.control.native.stop()
                self.control = None
        self.retiring = [w for w in self.retiring if w.is_alive()]
        self.retiring_screen = [w for w in self.retiring_screen if w.is_alive()]
        if self.worker:
            self.worker.stop()
            self.retiring.append(self.worker)
            self.worker = None

    def shutdown(self):
        self.stopping = True
        self.stop()
        if self.screen_window is not None:
            self._closing_screen_window = True
            try:
                self.screen_window.close()
                self.screen_window.deleteLater()
            except Exception:
                pass
            finally:
                self._closing_screen_window = False
            self.screen_window = None
        if self.screen_banner is not None:
            try:
                self.screen_banner.close()
                self.screen_banner.deleteLater()
            except Exception:
                pass
            self.screen_banner = None
        for worker in self.retiring:
            worker.join(timeout=1)
        self.retiring.clear()
        for worker in self.retiring_screen:
            worker.join(timeout=1)
        self.retiring_screen.clear()

    def _end(self, status):
        self.stop()
        self._status(status)
        s = settings()
        if status != "identity" and s.lan_enabled and s.lan_peer_cert and s.lan_auto:
            self.retry.start(3000)

    @Slot(object, str, object)
    def _handle(self, worker, event, value):
        if worker is not self.worker:
            return
        try:
            if event == "connected":
                self._connected(value)
            elif event == "message":
                self._message(value)
            elif event == "clip":
                seq, kind, data, size = value
                success = self.bridge.apply(kind, data, size)
                self._send(["ack", seq, success])
                if success:
                    self._cancel_keys()
                    self.failed_clip = False
                    if self.control:
                        self.control.return_blocked = False
                else:
                    self.notice.emit("clip_error")
            elif event == "clip_error":
                self._ack(value, False)
            elif event == "code":
                self.code = value
                self._status("confirm")
            elif event == "paired":
                cert, ip = value
                update_settings(lan_peer_cert=cert, lan_address=ip, lan_peer_name="")
                if not flush_settings():
                    update_settings(lan_peer_cert="", lan_address="", lan_peer_name="")
                    self._save_error()
                    return
                self.stop()
                self._status("connecting")
                if settings().lan_controller:
                    QTimer.singleShot(1000, self, self._after_pair)
                else:
                    self.start(manual=True)
            elif event == "ended":
                self._end(value)
            elif event == "finished":
                self._end("offline")
            elif event == "addresses":
                self.ips = value
                self.changed.emit()
            elif event == "found":
                key, name, ip = value
                if ip:
                    self.devices[key] = (name, ip)
                else:
                    self.devices.pop(key, None)
                self.changed.emit()
            elif event == "discovery_error":
                self.notice.emit(event)
            elif event in ("ready", "listening", "retry", "connecting"):
                self._status(event)
        except Exception as exc:
            logger.warning("LAN event failed (%s, %s)", event, type(exc).__name__)
            self._end("failed")

    def _after_pair(self):
        if not self.worker and self.status == "connecting":
            self.start(manual=True)

    def _send(self, message):
        if self.online:
            self.worker.post(self.worker.commands, message)

    def _connected(self, ip):
        from .clipboard import ClipboardBridge
        s = update_settings(lan_address=ip)
        self.online = True
        self.permission_error = False
        self.seq = 0
        self.turn = 0
        self.pending = self.failed_clip = False
        self.syncing = self.returning = False
        self.greeted = False
        self.wall_time = time.time()
        self.last_tick = self.last_ping = time.monotonic()
        self.bridge = ClipboardBridge(self.monitor, self._send_clip, self._reject_clip)
        if s.lan_mouse or s.lan_keyboard:
            native = None
            try:
                native = backend()
                control = Control(s, native, self._input, self._control_changed)
                native.start(control.capture, self._hook_failed)
                self.control = control
            except Exception as exc:
                if native is not None:
                    native.stop()
                logger.info("LAN input unavailable (%s)", type(exc).__name__)
                self.permission_error = True
                self.notice.emit("permissions")
        self._send(["hello", sys.platform == "darwin", bool(self.control and s.lan_mouse),
                    bool(self.control and s.lan_keyboard), s.device_name[:48]])
        self._send_caps()
        self.timer.start()
        self._status("online")

    def _send_caps(self):
        s = settings()
        codec_ok = self._codec_available()
        screen_ok = bool(not s.lan_controller and s.lan_screen and codec_ok)
        self._send(["caps", {
            "v": 1,
            "screen": screen_ok,
            "codecs": ["h264"] if codec_ok else [],
        }])

    @Slot(object, str, object)
    def _handle_screen_event(self, source, event, value):
        if not self.online:
            return
        if source is self.video_decoder:
            if event == "req_keyframe":
                self._send(["screen_keyframe"])
            return
        if source is not self.screen_streamer:
            return
        if event == "displays":
            limited = list(value)[:16]
            self.peer_displays = limited
            self._send(["screen_displays", [d.to_dict() for d in limited]])
        elif event == "meta":
            stream_id, display, enc_w, enc_h, fps, codec = value
            if self.control is not None:
                self.control.stream_bounds = display.bounds
            self.screen_meta = {
                "stream_id": stream_id,
                "display_id": display.id,
                "src_w": display.width,
                "src_h": display.height,
                "enc_w": enc_w,
                "enc_h": enc_h,
                "fps": fps,
                "codec": codec,
            }
            self._send([
                "screen_meta", stream_id, display.id,
                display.width, display.height, enc_w, enc_h, fps, codec,
            ])
        elif event == "state":
            state, reason = value
            self.screen_stream_state = state
            self.screen_stream_reason = reason
            self._send(["screen_state", state, reason])
            if state == "error":
                if reason == "permission":
                    self.screen_permission_error = True
                    self.notice.emit("screen_permissions")
                elif reason == "codec":
                    self.notice.emit("screen_dependency")
                self._stop_screen_streamer(notify_reason=None)
            self.changed.emit()
            self.screen_state_changed.emit()

    def _hook_failed(self):
        QTimer.singleShot(0, self, self._disable_input)

    def _disable_input(self):
        if self.control:
            try:
                self.control.release()
            finally:
                self.control.native.stop()
                self.control = None
            self.pending_keys.clear()
            self.permission_error = True
            self._send(["no_input"])
            self.notice.emit("permissions")
            self.changed.emit()
            self.screen_state_changed.emit()

    def _tick(self):
        now = time.monotonic()
        try:
            if now - self.last_tick >= 3 or time.time() - self.wall_time >= 3:
                self._end("offline")
                return
            self.last_tick = now
            self.wall_time = time.time()
            if self.control and not self.control.native.available():
                self._disable_input()
            if now - self.last_ping >= .95:
                self._send(["ping"])
                self.last_ping = now
            if self.pending and now - self.sent_at > 5:
                self._ack(self.seq, False)
            if self.control and self.control.wait_for_copy and now - self.returned_at > 5:
                self._return_ready(False)
            self.bridge.poll()
        except Exception:
            self._end("failed")

    def _control_changed(self):
        # Do not read the clipboard or build UI from a low-level hook.
        if not self.online or not self.control:
            return
        any_active = self.active or self.window_active
        if any_active:
            self.turn += 1
        if self.control.controller:
            self.syncing = any_active
            self.control.wait_for_copy = not any_active and self.control.keyboard
            self.returned_at = time.monotonic()
        else:
            self.returning = not any_active
        QTimer.singleShot(0, self, self._refresh_control)

    def _refresh_control(self):
        if self.online:
            self.bridge.poll()
            self.syncing = False
            if not self.pending:
                self._resume_paste(not self.failed_clip)
            if self.screen_banner is not None and self.screen_streaming:
                self.screen_banner.refresh()
            self.changed.emit()
            self.screen_state_changed.emit()

    def _return_ready(self, success):
        control = self.control
        if not control or not control.wait_for_copy:
            return
        self.bridge.poll()
        if not control.wait_for_copy:
            return
        control.wait_for_copy = False
        control.return_blocked = not success
        if control.paste_requested:
            control.paste_requested = False
            if (success and control.focus and control.native.available()
                    and control.focus == control.native.focus()):
                control.native.paste()
            else:
                self.notice.emit("paste_cancelled" if success else "clip_error")

    def _local_copy(self):
        control = self.control
        if not control:
            return
        if control.paste_guard is not None:
            control.paste_guard = False
        if control.controller and not self.active:
            if control.paste_requested:
                self.notice.emit("paste_cancelled")
            control.paste_requested = control.wait_for_copy = False
            control.return_blocked = False

    def _reject_clip(self):
        if not self.online:
            return
        self._local_copy()
        self.pending = False
        self.failed_clip = True
        self._cancel_keys("clip_error")
        if self.returning:
            self._resume_paste(False)

    def _send_clip(self, kind, value, limit):
        if not self.online:
            return
        self._local_copy()
        if self.pending:
            self._cancel_keys()
        self.seq += 1
        self.pending = True
        self.failed_clip = False
        self.sent_at = time.monotonic()
        self.worker.post(self.worker.clips, (self.seq, kind, value, limit))

    def _ack(self, seq, success):
        # The OS notification may be behind the network event in the Qt queue.
        if seq == self.seq and self.pending:
            self.bridge.poll()
        if seq != self.seq or not self.pending:
            return
        self.pending = False
        self.failed_clip = not success
        if not success:
            self.notice.emit("clip_error")
        self._resume_paste(success)

    def _resume_paste(self, success):
        if self.returning:
            self.returning = False
            self._send(["return_ready", success, self.turn])
        if self.pending_keys and success:
            if (not self.pending_focus or not (self.active or self.window_active) or
                    self.pending_focus != self.control.native.focus()):
                self._cancel_keys()
                return
        self._finish_keys(success)

    def _cancel_keys(self, notice="paste_cancelled"):
        if self.pending_keys:
            self._finish_keys(False)
            self.notice.emit(notice)

    def _finish_keys(self, success):
        if self.pending_keys and not success:
            self._send(["paste_cancel"])
            if self.control and 86 in self.control.keys:
                self.control.keys.discard(86)
                self.control.swallowed.add(86)
        for msg in self.pending_keys:
            if success or msg[1] != 86:
                self._send(msg)
        self.pending_keys.clear()

    def _input(self, msg):
        if msg[0] in ("clip_error", "paste_cancelled"):
            self.notice.emit(msg[0])
            return
        if msg[0] in ("leave", "win_leave"):
            self.pending_keys.clear()
        elif msg[0] in ("scroll", "win_scroll") or (msg[0] in ("button", "win_button") and msg[2]):
            self._cancel_keys()
        elif msg[0] in ("key", "win_key"):
            paste = msg[1] == 86 and msg[2] and self.control.keys & (
                META if self.control.native.mac else CTRL)
            if self.pending_keys and paste and self.pending_keys[-1] == msg:
                return
            if self.pending_keys and msg[2] and not paste:
                self._cancel_keys()
            if self.pending_keys or (paste and (self.pending or self.syncing)):
                if not self.pending_keys:
                    self.pending_focus = self.control.native.focus()
                    self._send(["paste_wait"])
                if len(self.pending_keys) >= 128:
                    self._hook_failed()
                    return
                self.pending_keys.append(msg)
                return
            if paste and self.failed_clip:
                self.control.keys.discard(86)
                self.control.swallowed.add(86)
                self.notice.emit("clip_error")
                return
        self._send(msg)

    def _message(self, msg):
        kind = msg[0]
        if kind == "hello":
            if self.greeted:
                raise ValueError("Duplicate capabilities")
            self.greeted = True
            _, mac, mouse, keyboard, name = msg
            if not all(type(flag) is bool for flag in (mac, mouse, keyboard)):
                raise ValueError("Invalid capabilities")
            s = update_settings(lan_peer_name="".join(c for c in name[:48] if c.isprintable()))
            if self.control:
                self.control.negotiate(mouse and s.lan_mouse, keyboard and s.lan_keyboard, mac)
            self.changed.emit()
        elif kind == "return_ready":
            # Older peers have no handoff number.
            if len(msg) == 2 or msg[2] == self.turn:
                self._return_ready(msg[1] is True)
        elif kind == "ack":
            self._ack(msg[1], msg[2] is True)
        elif kind == "caps":
            caps = msg[1] if len(msg) >= 2 else None
            if not isinstance(caps, dict):
                raise ValueError("Invalid capabilities")
            codecs = caps.get("codecs", [])
            screen = caps.get("screen", False)
            if not isinstance(codecs, list) or type(screen) is not bool:
                raise ValueError("Invalid capabilities")
            self.peer_screen_supported = "h264" in codecs
            self.peer_screen_enabled = screen
            if not screen and settings().lan_controller and self.video_decoder is not None:
                self.screen_stream_state = "stopped"
                self.screen_stream_reason = "disabled"
                self._stop_video_decoder()
            elif (
                screen
                and self.peer_screen_supported
                and settings().lan_controller
                and self.video_decoder is None
                and self.screen_stream_state == "idle"
                and self.screen_window is not None
                and self.screen_window.isVisible()
                and self._codec_available()
            ):
                # Auto-resume streaming if the viewer window stayed open across a reconnect.
                self.open_screen_viewer()
                return
            self.changed.emit()
            self.screen_state_changed.emit()
        elif kind == "screen_start":
            if settings().lan_controller or len(msg) < 3:
                return
            display_id, quality = msg[1], msg[2]
            if not isinstance(display_id, str) or not isinstance(quality, str):
                raise ValueError("Invalid screen_start")
            self._start_screen_streamer(display_id[:64], quality[:32])
        elif kind == "screen_stop":
            if not settings().lan_controller:
                self._stop_screen_streamer(notify_reason=None)
        elif kind == "screen_config":
            if settings().lan_controller or len(msg) < 3:
                return
            display_id, quality = msg[1], msg[2]
            if not isinstance(display_id, str) or not isinstance(quality, str):
                raise ValueError("Invalid screen_config")
            if self.screen_streamer is not None:
                self.screen_streamer.reconfigure(display_id=display_id[:64], quality=quality[:32])
        elif kind == "screen_keyframe":
            if not settings().lan_controller and self.screen_streamer is not None:
                self.screen_streamer.request_keyframe()
        elif kind == "screen_displays":
            if not settings().lan_controller or len(msg) < 2 or not isinstance(msg[1], list):
                return
            from .screen import DisplayInfo
            parsed = []
            for item in msg[1][:16]:
                parsed.append(DisplayInfo.from_dict(item))
            self.peer_displays = parsed
            self.screen_state_changed.emit()
        elif kind == "screen_meta":
            if not settings().lan_controller or len(msg) < 9:
                return
            _, stream_id, display_id, src_w, src_h, enc_w, enc_h, fps, codec = msg[:9]
            if (
                not all(type(v) is int for v in (stream_id, src_w, src_h, enc_w, enc_h, fps))
                or not (0 <= stream_id <= 0xFFFF)
                or not (1 <= src_w <= 32_768 and 1 <= src_h <= 32_768)
                or not (1 <= enc_w <= 32_768 and 1 <= enc_h <= 32_768)
                or not (1 <= fps <= 120)
                or not isinstance(display_id, str)
                or not isinstance(codec, str)
            ):
                raise ValueError("Invalid screen_meta")
            if self.video_decoder is None:
                return
            display_id = display_id[:64]
            self.screen_display_id = display_id
            self.screen_meta = {
                "stream_id": stream_id,
                "display_id": display_id,
                "src_w": src_w,
                "src_h": src_h,
                "enc_w": enc_w,
                "enc_h": enc_h,
                "fps": fps,
                "codec": codec[:32],
            }
            self.video_decoder.set_stream(stream_id)
            self.screen_state_changed.emit()
        elif kind == "screen_state":
            if not settings().lan_controller or len(msg) < 3:
                return
            state, reason = msg[1], msg[2]
            if not isinstance(state, str) or not isinstance(reason, str):
                raise ValueError("Invalid screen_state")
            state = state[:32]
            reason = reason[:32]
            # Ignore stale in-flight streaming/paused notifications after the viewer was closed.
            if self.video_decoder is None and state in ("streaming", "paused"):
                return
            self.screen_stream_state = state
            self.screen_stream_reason = reason
            if state in ("stopped", "error"):
                if self.control and self.control.window_active:
                    self.control.release_window(notify=False)
                self._stop_video_decoder()
                if reason == "receiver_stopped":
                    self.notice.emit("screen_stopped_by_peer")
            self.changed.emit()
            self.screen_state_changed.emit()
        elif kind == "no_input" and self.control:
            self.pending_keys.clear()
            self.control.release(False)
            if self.control.window_active:
                self.control.release_window(False)
            self.control.negotiate(False, False, False)
            self.changed.emit()
        elif kind != "ping" and self.control:
            if (time.monotonic() - self.last_tick >= 3 or time.time() - self.wall_time >= 3
                    or (kind in ("enter", "win_enter") and not self.control.native.available())):
                self._end("offline")
                return
            # 接收端未开启屏幕共享时拒绝接受窗口级输入注入（win_enter / win_*）
            if not settings().lan_controller and (kind == "win_enter" or kind.startswith("win_")):
                if kind != "win_leave" and self.screen_streamer is None:
                    return
            if kind == "win_leave" and settings().lan_controller:
                # 接收端本地用户主动夺权后设置短暂冷却，防止 16ms 鼠标抖动立刻抢回控制权
                self._remote_leave_until = time.monotonic() + 1.5
            if kind in ("leave", "win_leave"):
                self.pending_keys.clear()
            elif msg in (["key", 86, True], ["win_key", 86, True]) and self.control.paste_guard is not None:
                self.bridge.poll()
            self.control.receive(msg)

    def _start_screen_streamer(self, display_id, quality):
        s = settings()
        if not s.lan_screen:
            self._send(["screen_state", "error", "disabled"])
            return
        if not self._codec_available():
            self.notice.emit("screen_dependency")
            self._send(["screen_state", "error", "codec"])
            return
        if not self._has_screen_permission():
            self.screen_permission_error = True
            self.notice.emit("screen_permissions")
            self._send(["screen_state", "error", "permission"])
            self.changed.emit()
            return
        self.screen_permission_error = False
        self._stop_screen_streamer(notify_reason=None)

        from .video import ScreenStreamWorker

        worker = self.worker
        initial_seq = self._screen_stream_seq
        streamer = None

        def _send_if_current(sid, flags, pts, data):
            if self.screen_streamer is streamer and worker is not None:
                worker.send_video(sid, flags, pts, data)

        def _on_meta_cb(sid, d, ew, eh, fps, c):
            self._screen_stream_seq = sid
            self._safe_emit(self._screen_event, streamer, "meta", (sid, d, ew, eh, fps, c))

        streamer = ScreenStreamWorker(
            display_id=display_id,
            quality=quality,
            send_packet=_send_if_current,
            backlog=lambda: worker.video_backlog() if worker else 0,
            on_displays=lambda ds: self._safe_emit(self._screen_event, streamer, "displays", ds),
            on_meta=_on_meta_cb,
            on_state=lambda st, r: self._safe_emit(self._screen_event, streamer, "state", (st, r)),
            initial_stream_id=initial_seq,
        )
        self.screen_streamer = streamer
        self.screen_stream_state = "streaming"
        self.screen_stream_reason = ""
        streamer.start()
        self._show_screen_banner()
        self.notice.emit("screen_viewing")
        self.changed.emit()
        self.screen_state_changed.emit()
