"""Share only new system clipboard revisions, independently of history/cloud events."""
import sys

from PySide6.QtGui import QImage

from config import settings
from core.clipboard_monitor import _capture_source, _is_source_excluded
from .network import MAX_CLIP, MAX_PIXELS


def revision():
    if sys.platform == "darwin":
        from AppKit import NSPasteboard
        return NSPasteboard.generalPasteboard().changeCount()
    if sys.platform == "win32":
        from ctypes import windll
        return windll.user32.GetClipboardSequenceNumber()
    return None


def allowed(options, kind, value, size=0):
    if kind == "text":
        return (options.lan_text and options.save_text and bool(value)
                and len(value) <= MAX_CLIP
                and (options.max_text_length <= 0 or len(value) <= options.max_text_length))
    return (kind == "images" and options.lan_images and options.save_images
            and not value.isNull() and value.width() * value.height() <= MAX_PIXELS
            and (options.max_image_size_kb <= 0 or size <= options.max_image_size_kb * 1024))


class ClipboardBridge:
    def __init__(self, monitor, send, rejected=None):
        self.monitor = monitor
        self.clipboard = monitor.clipboard
        self.send = send
        self.rejected = rejected
        self.writing = False
        self.last = revision()
        self.clipboard.dataChanged.connect(self.poll)

    def close(self):
        self.clipboard.dataChanged.disconnect(self.poll)

    def poll(self):
        if self.writing:
            return
        token = revision()
        if token == self.last:
            return
        mime = self.clipboard.mimeData()
        if mime is not None:
            self.last = token
            if self._share(mime, token):
                return
        # A rejected revision supersedes an earlier transfer just like a sent
        # revision. It must never release a queued paste on an older ACK.
        if self.rejected is not None:
            self.rejected()

    def _share(self, mime, token):
        if mime.hasUrls() and any(u.isLocalFile() for u in mime.urls()):
            return
        options = settings()
        if options.excluded_source_apps:
            source, _ = _capture_source(False, self.monitor._source_app_seen_failures,
                                        options.excluded_source_apps)
            if not source or _is_source_excluded(source, options.excluded_source_apps):
                return
        if mime.hasImage():
            if not options.lan_images or not options.save_images:
                return
            kind, value = "images", self.clipboard.image()
        elif mime.hasText():
            if not options.lan_text or not options.save_text:
                return
            kind, value = "text", self.clipboard.text()
        else:
            return
        if allowed(options, kind, value) and revision() == token:
            self.send(kind, value, options.max_image_size_kb)
            return True

    def apply(self, kind, value, size):
        if not allowed(settings(), kind, value, size):
            return False
        self.writing = True
        try:
            self.monitor.apply_lan_clipboard(value, revision)
            self.last = revision()
            if isinstance(value, QImage):
                mime = self.clipboard.mimeData()
                return bool(mime is not None and mime.hasImage())
            return self.clipboard.text() == value
        finally:
            self.writing = False
