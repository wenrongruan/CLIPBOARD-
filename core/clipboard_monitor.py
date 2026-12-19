import logging
import platform
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

_IS_MACOS = platform.system() == "Darwin"
# macOS 下 dataChanged 信号可靠，用低频轮询兜底防极端丢失
_MACOS_FALLBACK_POLL_MS = 3000

from PySide6.QtCore import QObject, Signal, Slot, QTimer, Qt, QMetaObject, Q_ARG
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from .models import ClipboardItem, TextClipboardItem, ImageClipboardItem
from .repository import ClipboardRepository
from .source_app import get_current_source_app
from config import settings, THUMBNAIL_SIZE
from utils.hash_utils import compute_content_hash

logger = logging.getLogger(__name__)


def _is_source_excluded(source_app: str, excluded: tuple) -> bool:
    """source_app 命中 excluded 列表（大小写不敏感子串匹配）则返回 True。

    excluded 来自 settings.excluded_source_apps；用户填的任意串只要是 source_app 的
    子串就视为命中，方便用密码管理器、银行客户端等敏感来源关闭记录。
    """
    if not source_app or not excluded:
        return False
    sa = source_app.casefold()
    for pat in excluded:
        if not pat:
            continue
        if pat.casefold() in sa:
            return True
    return False


def _capture_source(capture_title: bool, seen_failures: set, excluded=()) -> tuple:
    """捕获当前前台应用，返回 (source_app, source_title)。

    失败时降级：首次失败记 WARNING，同类异常之后降级 DEBUG，避免日志刷屏。
    `seen_failures` 由 caller 持有，跨调用累积已见异常类型。
    """
    try:
        src = get_current_source_app()
    except Exception as e:
        exc_type = type(e).__name__
        if exc_type not in seen_failures:
            seen_failures.add(exc_type)
            logger.warning(f"捕获来源 App 失败（首次 {exc_type}）: {e}")
        else:
            logger.debug(f"捕获来源 App 再次失败 ({exc_type}): {e}")
        return "", ""
    source_app_value = src.bundle_id or src.app_name or ""
    if _is_source_excluded(src.app_name, excluded):
        # A localized display name may have no overlap with the bundle ID.
        source_app_value = src.app_name
    source_title_value = src.window_title if capture_title else ""
    return source_app_value, source_title_value


class ClipboardMonitor(QObject):
    item_added = Signal(ClipboardItem)
    error_occurred = Signal(str)
    monitor_unhealthy = Signal(str)
    monitor_stopped = Signal(str)

    # 连续失败阈值
    _UNHEALTHY_THRESHOLD = 10
    _STOP_THRESHOLD = 30

    def __init__(self, repository: ClipboardRepository, parent=None):
        super().__init__(parent)
        self.repository = repository
        self.clipboard = QApplication.clipboard()
        self._last_text: Optional[str] = None
        self._last_image_hash: Optional[str] = None
        self._last_image_full_hash: Optional[str] = None
        self._written_image_key: Optional[int] = None
        self._monitoring = False
        self._lan_write = False
        self._lan_revision = None
        self._add_counter = 0  # 计数器，每 50 次 add 才清理
        self._counter_lock = threading.Lock()  # 保护 _add_counter 在主线程和图片后台线程的并发访问
        self._image_executor = ThreadPoolExecutor(max_workers=1)
        self._image_executor_stopped = False
        self._image_lock = threading.Lock()
        self._pending_image_hashes = set()
        self._image_generation = 0
        self._image_writes = 0
        self._consecutive_failures = 0
        self._unhealthy_notified = False
        self._signal_connected = False
        # 记录已见过的 source_app 异常类型，避免首次后刷屏 WARNING
        self._source_app_seen_failures: set = set()

        # 使用轮询定时器代替 dataChanged 信号（Windows 上更可靠）
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_clipboard)

    def _maybe_cleanup(self):
        """每 50 次 add 才执行一次清理（线程安全：图片后台线程也会调用）"""
        with self._counter_lock:
            self._add_counter += 1
            if self._add_counter < 50:
                return
            self._add_counter = 0
        s = settings()
        self.repository.cleanup_old_items(s.max_items)
        if s.retention_days > 0:
            self.repository.cleanup_expired_items(s.retention_days)

    @staticmethod
    def _system_clipboard_sequence() -> Optional[int]:
        """获取系统剪贴板变更序号（用于 500ms 轮询无变化时直接短路，避免主线程反复全量拷贝大图）。"""
        if sys.platform == "darwin":
            try:
                from AppKit import NSPasteboard
                return int(NSPasteboard.generalPasteboard().changeCount())
            except Exception:
                return None
        if sys.platform == "win32":
            try:
                import ctypes
                return int(ctypes.windll.user32.GetClipboardSequenceNumber())
            except Exception:
                return None
        return None

    def start(self):
        if not self._monitoring:
            if self._image_executor_stopped:
                self._image_executor = ThreadPoolExecutor(max_workers=1)
                self._image_executor_stopped = False
            self._monitoring = True
            self._last_skipped_text_fp = None
            self._last_os_seq = (
                self._system_clipboard_sequence()
                if self.clipboard is QApplication.clipboard()
                else None
            )
            # macOS 通过 changeCount 去重，开启和恢复时都不读取已有内容。
            self._last_text = None if _IS_MACOS else self.clipboard.text()
            if _IS_MACOS:
                # macOS 下 dataChanged 可靠，用信号为主 + 低频兜底轮询，避免 App Nap 被阻止
                if not self._signal_connected:
                    self.clipboard.dataChanged.connect(self._poll_clipboard)
                    self._signal_connected = True
                self._poll_timer.start(_MACOS_FALLBACK_POLL_MS)
                logger.info("剪贴板监控已启动 (macOS 信号模式 + 低频兜底)")
            else:
                self._poll_timer.start(settings().poll_interval_ms)
                logger.info("剪贴板监控已启动 (轮询模式)")

    def update_poll_interval(self, interval_ms: int):
        """更新轮询间隔（毫秒）"""
        if self._monitoring:
            # macOS 下使用固定的兜底间隔，忽略用户设置
            if _IS_MACOS:
                return
            self._poll_timer.stop()
            self._poll_timer.start(interval_ms)

    def _stop_polling(self):
        self._monitoring = False
        self._poll_timer.stop()
        if _IS_MACOS and self._signal_connected:
            try:
                self.clipboard.dataChanged.disconnect(self._poll_clipboard)
            except (TypeError, RuntimeError):
                pass
            self._signal_connected = False

    def stop(self):
        if self._monitoring:
            self._stop_polling()
            logger.info("剪贴板监控已停止")
        if not self._image_executor_stopped:
            # wait=False 避免与后台任务通过 QTimer 投递主线程产生死锁。
            self._image_executor.shutdown(wait=False, cancel_futures=True)
            self._image_executor_stopped = True
            with self._image_lock:
                self._image_generation += 1
                self._pending_image_hashes.clear()

    def apply_lan_clipboard(self, value, revision):
        """主线程写入远端内容，避免触发本地历史和云上传。"""
        self._lan_write = True
        try:
            if isinstance(value, QImage):
                self._write_image(value)
            else:
                self._last_text = value
                self.clipboard.setText(value)
            # The OS can convert image formats or line endings after a write.
            # Suppress that exact OS revision even if its bytes have changed.
            self._lan_revision = (revision, revision())
        finally:
            self._lan_write = False

    def _poll_clipboard(self):
        if self._lan_write or not self._monitoring:
            return

        try:
            if self._lan_revision is not None:
                revision, received = self._lan_revision
                if received is not None and received == revision():
                    return
                self._lan_revision = None
            if self.clipboard is QApplication.clipboard():
                seq = self._system_clipboard_sequence()
                last_seq = getattr(self, "_last_os_seq", None)
                if seq is not None and last_seq is not None and seq == last_seq:
                    return
                self._last_os_seq = seq
            mime_data = self.clipboard.mimeData()
            if mime_data is None:
                self._consecutive_failures = 0
                return

            # 单次快照供本 tick 全部分支使用,减少 RLock 往返
            s = settings()
            # Why: Finder 复制文件时剪贴板同时含 file:// URL 和文件图标预览图，
            # 必须先识别为"文件拷贝"走文本分支，否则图标会被当成图片存入历史。
            is_file_copy = mime_data.hasUrls() and any(
                u.isLocalFile() for u in mime_data.urls()
            )
            if is_file_copy:
                if mime_data.hasText() and s.save_text:
                    self._handle_text(s)
            elif mime_data.hasImage() and s.save_images:
                self._handle_image(s)
            elif mime_data.hasText() and s.save_text:
                self._handle_text(s)

            # 成功一次 → 重置失败计数
            if self._consecutive_failures or self._unhealthy_notified:
                self._consecutive_failures = 0
                self._unhealthy_notified = False

        except Exception as e:
            self._consecutive_failures += 1
            if self._consecutive_failures == 1:
                logger.error(f"处理剪贴板内容时出错: {e}", exc_info=True)
            else:
                logger.debug(f"处理剪贴板内容再次出错 (#{self._consecutive_failures}): {e}")

            if (self._consecutive_failures >= self._UNHEALTHY_THRESHOLD
                    and not self._unhealthy_notified):
                self._unhealthy_notified = True
                msg = f"剪贴板监控异常，已连续失败 {self._consecutive_failures} 次"
                self.monitor_unhealthy.emit(msg)
                self.error_occurred.emit(msg)

            if self._consecutive_failures >= self._STOP_THRESHOLD:
                logger.error(
                    f"剪贴板监控连续失败 {self._consecutive_failures} 次，停止轮询"
                )
                self._stop_polling()
                stop_msg = "剪贴板监控已停止，请重启应用或检查系统剪贴板权限"
                self.monitor_stopped.emit(stop_msg)
                self.error_occurred.emit(stop_msg)

    def _handle_text(self, s):
        text = self.clipboard.text()
        if not text or not text.strip():
            return

        # 检查是否和上次相同
        if text == self._last_text:
            return
        # 若此前因超长或排除来源应用被跳过，仅比对 (长度, 哈希) 指纹，不将明文密码/超大文本留在堆中
        skipped_fp = getattr(self, "_last_skipped_text_fp", None)
        if skipped_fp is not None and skipped_fp[0] == len(text):
            if compute_content_hash(text) == skipped_fp[1]:
                return

        if s.max_text_length > 0 and len(text) > s.max_text_length:
            self._last_skipped_text_fp = (len(text), compute_content_hash(text))
            logger.info(f"文本超过最大长度限制 ({len(text)} > {s.max_text_length})，跳过")
            return

        # Exclusions also apply to existing items, before touch/upload signals.
        source_app_value, source_title_value = _capture_source(
            getattr(s, "capture_source_title", False),
            self._source_app_seen_failures, getattr(s, "excluded_source_apps", ()),
        )
        if self._is_excluded(source_app_value, s):
            self._last_skipped_text_fp = (len(text), compute_content_hash(text))
            return
        self._last_skipped_text_fp = None

        # Why: 日志文件可能被日志收集器、备份等路径读取；原始打印前 30 字符会
        # 把剪贴板中的 token/密码等敏感内容泄漏到明文日志。仅记录长度即可。
        logger.debug(f"检测到新文本: 长度 {len(text)} 字符")

        content_hash = compute_content_hash(text)

        now_ms = int(time.time() * 1000)

        # 检查是否已存在：重复内容刷新 created_at 并通知 UI 置顶
        existing = self.repository.get_existing_hashes(
            [content_hash], space_id=None, space_scoped=True
        ).get(content_hash)
        if existing and existing.id:
            try:
                self.repository.touch_item(existing.id, now_ms)
                self._last_text = text
                existing.created_at = now_ms
                self.item_added.emit(existing)
            except Exception as e:
                logger.warning(f"重复文本置顶失败: {e}")
            return

        item = TextClipboardItem(
            text_content=text,
            content_hash=content_hash,
            device_id=s.device_id,
            device_name=s.device_name,
            created_at=now_ms,
            source_app=source_app_value,
            source_title=source_title_value,
        )
        item.preview = item.get_display_preview()

        try:
            item_id = self.repository.add_item(item)
            item.id = item_id
            self._last_text = text

            self._maybe_cleanup()

            logger.info(f"保存文本成功: id={item.id}")
            self.item_added.emit(item)

        except Exception as e:
            logger.error(f"保存文本失败: {e}")
            self.error_occurred.emit(f"保存失败: {e}")

    def _is_excluded(self, source_app: str, s) -> bool:
        excluded = getattr(s, "excluded_source_apps", ())
        if not _is_source_excluded(source_app, excluded):
            return False
        logger.debug(f"来源 App {source_app!r} 在排除名单中,跳过记录")
        return True

    def _fast_image_hash(self, image: QImage) -> str:
        """用缩小到 64x64 的原始像素数据快速计算 hash，避免 PNG 编码开销"""
        small = image.scaled(64, 64, Qt.KeepAspectRatio, Qt.FastTransformation)
        small = small.convertToFormat(QImage.Format.Format_ARGB32)
        ptr = small.constBits()
        return compute_content_hash(bytes(ptr))

    def _handle_image(self, s):
        image = self.clipboard.image()
        if image.isNull():
            return
        # Why: 自己写入剪贴板的图会再触发一次 dataChanged，Qt 返回的是同一份共享数据。
        # cacheKey 相同即像素未变，_write_image 已登记过哈希，不必在主线程重算整图。
        # 系统若转换过格式则 cacheKey 不同，照旧走下面的完整哈希比对。
        if image.cacheKey() == self._written_image_key:
            return

        width, height = image.width(), image.height()
        # 防止超大像素解压炸弹在主线程分配数百 MB RGBA 缓冲区
        from utils.image_utils import Image as _PILImage
        max_pixels = getattr(_PILImage, "MAX_IMAGE_PIXELS", 50_000_000) or 50_000_000
        if width <= 0 or height <= 0 or width * height > max_pixels:
            logger.warning("剪贴板图片像素超限 (%sx%s > %s)，已跳过", width, height, max_pixels)
            return

        # 快速 hash 只用于预筛；缩图会丢像素，不能据此判定两张图相同。
        fast_hash = self._fast_image_hash(image)

        # 将 QImage 转为原始 RGBA 字节（主线程，快速无压缩）
        image = image.convertToFormat(QImage.Format.Format_RGBA8888)
        bytes_per_line = image.bytesPerLine()

        raw_bytes = self._rgba_bytes(image, width, height, bytes_per_line)
        full_hash = compute_content_hash(raw_bytes)
        with self._image_lock:
            if ((fast_hash == self._last_image_hash and full_hash == self._last_image_full_hash)
                    or full_hash in self._pending_image_hashes):
                return

        # Why: 在主线程（信号触发点）捕获来源 App，保证拿到的是"复制瞬间"的前台窗口，
        # 而不是后台线程真正处理到这张图时的前台窗口。
        source_app_value, source_title_value = _capture_source(
            getattr(s, "capture_source_title", False),
            self._source_app_seen_failures, getattr(s, "excluded_source_apps", ()),
        )
        if self._is_excluded(source_app_value, s):
            # Polling again after switching apps must not reclassify this image.
            with self._image_lock:
                self._image_writes += 1
                self._last_image_hash = fast_hash
                self._last_image_full_hash = full_hash
            return

        logger.info(f"检测到新图片: {width}x{height}，提交后台处理")
        with self._image_lock:
            generation = self._image_generation
            writes = self._image_writes
            self._pending_image_hashes.add(full_hash)
        try:
            future = self._image_executor.submit(
                self._process_image_background, raw_bytes, width, height, s,
                source_app_value, source_title_value, generation,
            )
        except Exception:
            with self._image_lock:
                self._pending_image_hashes.discard(full_hash)
            raise

        def finished(result):
            try:
                succeeded = result.result()
            except Exception:
                succeeded = False
            with self._image_lock:
                if generation != self._image_generation:
                    return
                self._pending_image_hashes.discard(full_hash)
                if succeeded and self._image_writes == writes:
                    self._last_image_hash = fast_hash
                    self._last_image_full_hash = full_hash

        future.add_done_callback(finished)

    @staticmethod
    def _rgba_bytes(image: QImage, width: int, height: int, bytes_per_line: int) -> bytes:
        if bytes_per_line == width * 4:
            return bytes(image.constBits())
        ptr = image.constBits()
        return b"".join(
            bytes(ptr[row * bytes_per_line: row * bytes_per_line + width * 4])
            for row in range(height)
        )

    def _threadsafe_emit_item_added(self, item) -> None:
        """线程安全 emit item_added：若已在主线程则直接发射，否则通过 QueuedConnection 投队列。"""
        if threading.current_thread() is threading.main_thread():
            self.item_added.emit(item)
        else:
            QMetaObject.invokeMethod(
                self, "_emit_item_added",
                Qt.QueuedConnection,
                Q_ARG("QVariant", item),
            )

    def _threadsafe_emit_error_occurred(self, msg: str) -> None:
        """线程安全 emit error_occurred：若已在主线程则直接发射，否则通过 QueuedConnection 投队列。"""
        if threading.current_thread() is threading.main_thread():
            self.error_occurred.emit(msg)
        else:
            QMetaObject.invokeMethod(
                self, "_emit_error_occurred",
                Qt.QueuedConnection,
                Q_ARG(str, msg),
            )

    @Slot("QVariant")
    def _emit_item_added(self, item):
        """主线程转发槽：供后台线程通过 QMetaObject.invokeMethod 投递 item_added 信号。"""
        self.item_added.emit(item)

    @Slot(str)
    def _emit_error_occurred(self, msg: str):
        """主线程转发槽：供后台线程通过 QMetaObject.invokeMethod 投递 error_occurred 信号。"""
        self.error_occurred.emit(msg)

    def _process_image_background(self, raw_bytes: bytes, width: int, height: int, s,
                                   source_app_value: str = "", source_title_value: str = "",
                                   generation=None):
        """后台线程：PNG 编码、缩略图生成、数据库写入"""
        try:
            # 延迟导入 PIL 和 image_utils，缩短冷启动时间，且仅在后台线程首次使用时加载
            from PIL import Image
            from utils.image_utils import image_to_bytes

            pil_img = Image.frombytes("RGBA", (width, height), raw_bytes)
            image_data = image_to_bytes(pil_img, format="PNG")

            if not image_data:
                return False

            with self._image_lock:
                if generation is not None and generation != self._image_generation:
                    return False

            self._persist_image(
                image_data, s, source_app_value, source_title_value, decoded=pil_img
            )
            return True

        except Exception as e:
            logger.error(f"后台处理图片失败: {e}")
            self._threadsafe_emit_error_occurred(f"图片保存失败: {e}")
            return False

    def persist_image_bytes(
        self,
        image_data: bytes,
        *,
        source_app: str = "",
        source_title: str = "",
        preview_prefix: str = "图片",
    ) -> Optional[ImageClipboardItem]:
        """把一段已编码的图片字节（PNG/JPEG…）走与剪贴板图片一致的入库链路。

        供截图等"外部产图方"复用：大小限制 → 去重 → 缩略图 → 入库 → 发 item_added。
        同步执行，调用方自己负责放到合适的线程上（解码+缩略图会占用几十到几百毫秒）。

        返回落库的条目；命中同 hash 的已有图片时返回该条目并已 touch 置顶；
        被 max_image_size_kb 拦下时返回 None。

        注意：这里不检查 settings().save_images——截图是用户显式动作，
        即使关掉了"记录复制图片"也应当保留。
        """
        return self._persist_image(
            image_data, settings(), source_app, source_title, preview_prefix
        )

    def _persist_image(
        self,
        image_data: bytes,
        s,
        source_app_value: str = "",
        source_title_value: str = "",
        preview_prefix: str = "图片",
        decoded=None,
    ) -> Optional[ImageClipboardItem]:
        """图片入库的共享实现。剪贴板路径和 persist_image_bytes 都走这里。

        decoded: 调用方手上已有的 PIL Image，用来生成缩略图，省去把 image_data 再解码一遍。
        """
        # 延迟导入：冷启动时不必加载 PIL / image_utils
        from utils.image_utils import create_thumbnail, get_image_size

        if s.max_image_size_kb > 0 and len(image_data) > s.max_image_size_kb * 1024:
            logger.info(
                f"图片超过最大大小限制 ({len(image_data) // 1024}KB > "
                f"{s.max_image_size_kb}KB)，跳过"
            )
            return None

        content_hash = compute_content_hash(image_data)

        now_ms = int(time.time() * 1000)

        # 检查是否已存在：重复图片刷新 created_at 并通知 UI 置顶
        existing = self.repository.get_existing_hashes(
            [content_hash], space_id=None, space_scoped=True
        ).get(content_hash)
        if existing and existing.id:
            try:
                self.repository.touch_item(existing.id, now_ms)
                existing.created_at = now_ms
                self._threadsafe_emit_item_added(existing)
            except Exception as e:
                logger.warning(f"重复图片置顶失败: {e}")
                raise
            return existing

        try:
            width, height = get_image_size(image_data)
        except Exception as e:
            logger.warning(f"读取图片尺寸失败: {e}")
            width = height = 0

        # 创建缩略图
        try:
            thumbnail = create_thumbnail(
                image_data if decoded is None else decoded, THUMBNAIL_SIZE
            )
        except Exception as e:
            logger.warning(f"创建缩略图失败: {e}")
            thumbnail = None

        preview = (
            f"[{preview_prefix} {width}x{height}]" if width and height else f"[{preview_prefix}]"
        )
        item = ImageClipboardItem(
            image_data=image_data,
            image_thumbnail=thumbnail,
            content_hash=content_hash,
            preview=preview,
            device_id=s.device_id,
            device_name=s.device_name,
            created_at=int(time.time() * 1000),
            source_app=source_app_value,
            source_title=source_title_value,
        )

        item_id = self.repository.add_item(item)
        item.id = item_id

        self._maybe_cleanup()

        logger.info(f"保存图片成功: {width}x{height}")
        self._threadsafe_emit_item_added(item)
        return item

    def copy_to_clipboard(self, item: ClipboardItem) -> bool:
        if isinstance(item, TextClipboardItem) and item.text_content:
            self._last_text = item.text_content
            self.clipboard.setText(item.text_content)
            return True
        if isinstance(item, ImageClipboardItem) and item.image_data:
            image = QImage()
            image.loadFromData(item.image_data)
            self._write_image(image)
            return True
        return False

    def _write_image(self, image):
        rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
        with self._image_lock:
            self._image_writes += 1
            self._last_image_hash = self._fast_image_hash(image)
            self._last_image_full_hash = compute_content_hash(
                self._rgba_bytes(rgba, rgba.width(), rgba.height(), rgba.bytesPerLine())
            )
        self._written_image_key = image.cacheKey()
        self.clipboard.setImage(image)
