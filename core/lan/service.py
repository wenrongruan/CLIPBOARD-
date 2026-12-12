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
    _event = Signal(object, str, object)

    def __init__(self, monitor):
        super().__init__()
        self.monitor = monitor
        self.worker = self.control = self.bridge = None
        self.retiring = []
        self.status = "off"
        self.code = ""
        self.devices = {}
        self.ips = []
        self.paused = self.online = self.permission_error = False
        self.stopping = False
        self._event.connect(self._handle, Qt.QueuedConnection)
        self.retry = QTimer(self, singleShot=True)
        self.retry.timeout.connect(self.start)
        self.timer = QTimer(self, interval=200)
        self.timer.timeout.connect(self._tick)
        self.pending_keys = []
        self.seq = 0

    @property
    def active(self):
        return bool(self.control and self.control.active)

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
        if self.online and changes.keys() <= {"lan_edge", "lan_auto"}:
            if "lan_edge" in changes and self.control and self.control.controller:
                self.home()
                self.control.edge = options.lan_edge
            self.changed.emit()
            return
        if "lan_enabled" in changes:
            self.paused = False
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

    def stop(self):
        self.retry.stop()
        self.timer.stop()
        self.online = False
        self.code = ""
        self.devices.clear()
        self.pending_keys.clear()
        if self.bridge:
            self.bridge.close()
            self.bridge = None
        if self.control:
            try:
                self.control.release(False)
            except Exception:
                logger.warning("LAN input release failed")
            finally:
                self.control.native.stop()
                self.control = None
        self.retiring = [w for w in self.retiring if w.is_alive()]
        if self.worker:
            self.worker.stop()
            self.retiring.append(self.worker)
            self.worker = None

    def shutdown(self):
        self.stopping = True
        self.stop()
        for worker in self.retiring:
            worker.join(timeout=1)
        self.retiring.clear()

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
        self.timer.start()
        self._status("online")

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
        if self.active:
            self.turn += 1
        if self.control.controller:
            self.syncing = self.active
            self.control.wait_for_copy = not self.active and self.control.keyboard
            self.returned_at = time.monotonic()
        else:
            self.returning = not self.active
        QTimer.singleShot(0, self, self._refresh_control)

    def _refresh_control(self):
        if self.online:
            self.bridge.poll()
            self.syncing = False
            if not self.pending:
                self._resume_paste(not self.failed_clip)
            self.changed.emit()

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
            if (not self.pending_focus or not self.active or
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
        if msg[0] == "leave":
            self.pending_keys.clear()
        elif msg[0] == "scroll" or (msg[0] == "button" and msg[2]):
            self._cancel_keys()
        elif msg[0] == "key":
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
        elif kind == "no_input" and self.control:
            self.pending_keys.clear()
            self.control.release(False)
            self.control.negotiate(False, False, False)
            self.changed.emit()
        elif kind != "ping" and self.control:
            if (time.monotonic() - self.last_tick >= 3 or time.time() - self.wall_time >= 3
                    or (kind == "enter" and not self.control.native.available())):
                self._end("offline")
                return
            if kind == "leave":
                self.pending_keys.clear()
            elif msg == ["key", 86, True] and self.control.paste_guard is not None:
                self.bridge.poll()
            self.control.receive(msg)
