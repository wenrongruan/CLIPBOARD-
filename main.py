import atexit
import sys
import os
import time
import logging
import platform
from contextlib import nullcontext

_STARTUP_T0 = time.time()
_STARTUP_PERF_T0 = time.perf_counter()

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtWidgets import QApplication, QWidget, QSystemTrayIcon, QMenu, QMessageBox
from PySide6.QtGui import QIcon, QAction, QPixmap, QPainter, QColor, QCursor
from PySide6.QtCore import Qt, QEvent, QMetaObject, QUrl, QTimer, Slot
from PySide6.QtGui import QDesktopServices

IS_MACOS = platform.system() == "Darwin"

from config import (
    settings,
    flush_settings,
    update_settings,
    get_cloud_access_token,
    get_effective_hotkey,
    get_effective_screenshot_hotkey,
)
from i18n import t, set_language
from core.app_context import AppContext
from core.screenshot_service import (
    ScreenshotService,
    REGION as SCREENSHOT_REGION,
    FULL as SCREENSHOT_FULL,
    WINDOW as SCREENSHOT_WINDOW,
)
from core.startup_metrics import StartupMetrics
from ui.main_window import MainWindow

# 全局热键支持
# macOS 上不直接用 pynput，改走 NSEvent monitor（详见 core/macos_hotkey.py 的 Why）。
# 其他平台仍使用 pynput.
keyboard = None
HOTKEY_AVAILABLE = False
if IS_MACOS:
    try:
        from core.macos_hotkey import MacOSGlobalHotkey  # noqa: F401
        HOTKEY_AVAILABLE = True
    except ImportError:
        HOTKEY_AVAILABLE = False
else:
    try:
        from pynput import keyboard
        HOTKEY_AVAILABLE = True
    except ImportError:
        HOTKEY_AVAILABLE = False

# 日志配置：默认 WARNING，设置 SC_DEBUG=1 可切到 DEBUG 并同时落盘到 logs/debug.log
_SC_DEBUG = os.environ.get("SC_DEBUG", "").strip() not in ("", "0", "false", "False")
_SC_STARTUP_METRICS = os.environ.get("SC_STARTUP_METRICS", "").strip() not in ("", "0", "false", "False")
_log_level = logging.DEBUG if _SC_DEBUG else logging.WARNING
_log_handlers = [logging.StreamHandler()]
if _SC_DEBUG:
    try:
        _log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(_log_dir, exist_ok=True)
        _log_handlers.append(logging.FileHandler(os.path.join(_log_dir, "debug.log"), encoding="utf-8"))
    except Exception:
        pass
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s.%(msecs)03d - %(levelname)s - %(name)s - %(message)s",
    datefmt="%H:%M:%S",
    handlers=_log_handlers,
    force=True,
)
logger = logging.getLogger(__name__)
if _SC_DEBUG:
    logger.warning(f"[startup] SC_DEBUG 已启用，DEBUG 日志将写入 logs/debug.log  t=+{time.time()-_STARTUP_T0:.2f}s")


class ClipboardApplication(QApplication):
    """把原生退出和显式退出统一交给资源收尾流程。"""

    def __init__(self, argv):
        self._quit_handler = None
        self._allow_quit = False
        super().__init__(argv)

    def event(self, event):
        if (event.type() == QEvent.Type.Quit and self._quit_handler is not None
                and not self._allow_quit):
            self._quit_handler()
            return True
        return super().event(event)

    @Slot()
    def quit(self):
        if self._quit_handler is not None and not self._allow_quit:
            self._quit_handler()
        else:
            super().quit()

    def complete_quit(self):
        self._allow_quit = True
        super().quit()


def get_app_icon() -> QIcon:
    """获取应用图标"""
    # 尝试加载生成的图标
    base_dir = os.path.dirname(os.path.abspath(__file__))

    # 优先使用 ICO 文件（Windows）或 PNG 文件
    if IS_MACOS:
        icon_path = os.path.join(base_dir, "icons", "icon_macos.png")
    else:
        icon_path = os.path.join(base_dir, "icons", "app.ico")

    if os.path.exists(icon_path):
        return QIcon(icon_path)

    # 备用：使用 icon.png
    png_path = os.path.join(base_dir, "icon.png")
    if os.path.exists(png_path):
        return QIcon(png_path)

    # 最后备用：生成简单图标
    return create_fallback_icon()


def create_fallback_icon() -> QIcon:
    """创建备用图标（当图标文件不存在时）"""
    # macOS 菜单栏图标需要较小尺寸，且支持深色/浅色模式
    if IS_MACOS:
        size = 22
        # macOS 菜单栏图标使用模板图像（黑色图标，系统自动适配深色模式）
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)

        # 使用黑色绘制，macOS 会自动处理深色模式
        painter.setBrush(QColor("#000000"))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(3, 2, 16, 18, 2, 2)

        painter.setBrush(QColor("#000000"))
        painter.drawRoundedRect(7, 0, 8, 4, 1, 1)

        painter.setPen(QColor("#ffffff"))
        painter.drawLine(5, 8, 17, 8)
        painter.drawLine(5, 12, 17, 12)
        painter.drawLine(5, 16, 14, 16)

        painter.end()

        icon = QIcon(pixmap)
        # 设置为模板图像，macOS 会自动适配深色/浅色模式
        icon.setIsMask(True)
        return icon
    else:
        size = 64
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)

        # 绘制剪贴板形状
        painter.setBrush(QColor("#0078d4"))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(8, 4, 48, 56, 6, 6)

        # 绘制夹子
        painter.setBrush(QColor("#005a9e"))
        painter.drawRoundedRect(20, 0, 24, 12, 4, 4)

        # 绘制纸张线条
        painter.setPen(QColor("#ffffff"))
        painter.drawLine(16, 24, 48, 24)
        painter.drawLine(16, 34, 48, 34)
        painter.drawLine(16, 44, 40, 44)

        painter.end()

        return QIcon(pixmap)


class ClipboardApp:
    def __init__(self):
        self.startup_metrics = StartupMetrics(started_at=_STARTUP_PERF_T0)
        with self.startup_metrics.phase("qt_app_init"):
            self.app = ClipboardApplication(sys.argv)
        self.app._quit_handler = self._quit
        self.app.setQuitOnLastWindowClosed(False)  # 托盘模式
        # Why: update_settings 延迟 2s 合并落盘，Qt 正常退出路径（Cmd+Q、
        # SIGTERM 下的 aboutToQuit）若不兜底会丢失未 flush 的改动。
        self.app.aboutToQuit.connect(flush_settings)

        from PySide6.QtGui import QPixmapCache
        QPixmapCache.setCacheLimit(32768)  # 缩略图像素缓存上限，单位 KB（32 MB），减少翻页/搜索时重复解码

        # 初始化语言设置
        set_language(settings().language)

        # macOS 特定设置
        if IS_MACOS:
            # 设置应用名称（显示在菜单栏）
            self.app.setApplicationName(t("app_name"))
            # macOS 上隐藏 Dock 图标（作为菜单栏应用运行）
            self.app.setQuitOnLastWindowClosed(False)

        # 初始化组件
        with self.startup_metrics.phase("init_components"):
            self._init_components()

        # 创建系统托盘
        with self.startup_metrics.phase("create_tray_icon"):
            self._create_tray_icon()

        # 创建主窗口
        with self.startup_metrics.phase("create_main_window"):
            self._create_main_window()

        # 初始化全局热键
        with self.startup_metrics.phase("init_hotkey"):
            self._init_hotkey()

        # 启动 3 秒后探测热键监听是否真正在跑。
        # Why: pynput 的 GlobalHotKeys.start() 在缺「输入监控」权限时会静默失败
        # （线程起不来但不抛异常），不探测的话用户按热键没反应且拿不到任何提示。
        # macOS 的 NSEvent 监听器没有 running/is_alive 时探测会自动跳过（恒 True）。
        QTimer.singleShot(3000, self._check_hotkey_listener_alive)

        with self.startup_metrics.phase("startup_health_flush"):
            self._collect_degraded_store_health()
            self._collect_mysql_fallback_health()
            self._flush_startup_health_notifications()
        self.startup_metrics.mark("event_loop_ready")

    def _init_components(self):
        """初始化核心组件（Phase 1: 全部走 AppContext）"""
        logger.debug(f"[startup] _init_components 开始 t=+{time.time()-_STARTUP_T0:.2f}s")
        _t = time.time()
        # Phase 1: 通过 AppContext 装配所有 service
        self.ctx = AppContext.bootstrap()
        # 兼容旧字段（下方代码仍以 self.xxx 形式访问）
        self.db_manager = self.ctx.db
        self.repository = self.ctx.repository
        logger.debug(f"[startup] AppContext.bootstrap 用时 {time.time()-_t:.3f}s")
        # 当前打开的权限引导框（非模态，需要持有引用防 GC，见 _ask_permission_dialog）
        self._permission_dialogs: list = []
        # 截图服务复用剪贴板监控的入库链路；在这里建是因为托盘菜单比主窗口先构造。
        self.screenshot_service = ScreenshotService(self.ctx.clipboard_monitor)
        self.screenshot_service.item_saved.connect(self._on_screenshot_saved)
        self.screenshot_service.capture_failed.connect(self._on_screenshot_failed)
        self.screenshot_service.permission_required.connect(
            self._prompt_screen_recording_permission
        )
        # aboutToQuit 兜底：保证非正常退出路径也能清理 db / monitor / plugin
        self.app.aboutToQuit.connect(self._shutdown_context)

    def _create_tray_icon(self):
        """创建系统托盘图标"""
        self.tray_icon = QSystemTrayIcon(self.app)
        # macOS 托盘需模板图(setIsMask)才能跟随深色菜单栏;Dock 仍用彩色 get_app_icon
        self.tray_icon.setIcon(create_fallback_icon() if IS_MACOS else get_app_icon())
        self.tray_icon.setToolTip(t("app_name"))

        self._build_tray_menu()
        if hasattr(self, "lan_menu"):
            # Menus are rebuilt on language changes, the service lives for the whole app.
            self.ctx.lan.changed.connect(self._refresh_lan_menu)
            self.ctx.lan.screen_state_changed.connect(self._refresh_lan_menu)
            self.ctx.lan.notice.connect(self._show_lan_notice, Qt.QueuedConnection)

        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _build_tray_menu(self):
        """构建（或按当前语言重建）托盘菜单。

        Why 需要独立出来：QAction 文本在创建时就把 t(...) 的结果固化了，
        set_language() 之后不会自动更新 —— 不重建的话，用户切换语言后托盘菜单
        会一直停留在旧语言，直到手动重启。
        """
        # 创建菜单
        menu = QMenu()
        # 持有引用：菜单里嵌了子菜单，父 QMenu 若是临时对象会被 GC 掉，
        # 表现为右键后子项失效。
        old_menu = getattr(self, "tray_menu", None)
        self.tray_menu = menu

        show_action = QAction(t("show_window"), menu)
        show_action.triggered.connect(self._show_window)
        menu.addAction(show_action)
        if IS_MACOS:
            active = settings().clipboard_consent == "enabled"
            self.record_action = menu.addAction("正在记录剪贴板 · 暂停" if active else "记录已暂停 · 开启…")
            self.record_action.triggered.connect(self._toggle_recording)

        menu.addSeparator()

        # 截图子菜单：区域 / 全屏 / 窗口
        screenshot_menu = QMenu(t("screenshot"), menu)
        for mode, label_key in (
            (SCREENSHOT_REGION, "screenshot_region"),
            (SCREENSHOT_FULL, "screenshot_full"),
            (SCREENSHOT_WINDOW, "screenshot_window"),
        ):
            action = QAction(t(label_key), screenshot_menu)
            action.triggered.connect(
                lambda _checked=False, m=mode: self._request_screenshot(m)
            )
            screenshot_menu.addAction(action)
        menu.addMenu(screenshot_menu)

        menu.addSeparator()

        from core.lan.service import SUPPORTED
        if SUPPORTED:
            lan = self.ctx.lan
            self.lan_menu = menu.addMenu(t("lan_title"))
            self.lan_menu.addAction(t("lan_title") + "…", lambda: self.main_window._show_settings("lan"))
            self.lan_view_screen = self.lan_menu.addAction(t("lan_view_screen"), lan.open_screen_viewer)
            self.lan_stop_screen = self.lan_menu.addAction(t("lan_stop_screen"), lan.stop_screen_sharing)
            self.lan_home = self.lan_menu.addAction(t("lan_home"), lan.home)
            self.lan_pause = self.lan_menu.addAction(t("lan_pause"), lan.pause)
            self.lan_disconnect = self.lan_menu.addAction(t("lan_disconnect"), lan.disconnect)
            self._refresh_lan_menu()
            menu.addSeparator()

        quit_action = QAction(t("quit"), menu)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)

        self.tray_icon.setContextMenu(menu)

        # 旧菜单延迟丢弃：立即 deleteLater 可能与正在显示的弹出菜单冲突
        if old_menu is not None:
            old_menu.deleteLater()

    def _refresh_lan_menu(self):
        if not hasattr(self, "lan_menu"):
            return
        from ui.settings.lan_tab import status_text
        lan = self.ctx.lan
        self.lan_menu.setTitle(t("lan_title") + " · " + status_text(lan))
        self.tray_icon.setToolTip(t("app_name") + (" · " + status_text(lan) if lan.online else ""))
        self.lan_view_screen.setVisible(settings().lan_controller)
        self.lan_view_screen.setEnabled(lan.can_view_screen)
        self.lan_stop_screen.setVisible(not settings().lan_controller and lan.screen_streaming)
        self.lan_stop_screen.setEnabled(lan.screen_streaming)
        self.lan_home.setEnabled(lan.active or lan.window_active)
        self.lan_pause.setText(t("lan_resume" if lan.paused else "lan_pause"))
        self.lan_pause.setEnabled(settings().lan_enabled)
        self.lan_disconnect.setEnabled(settings().lan_enabled)

    def _show_lan_notice(self, key):
        now = time.monotonic()
        last_key, last_time = getattr(self, "_last_lan_notice", (None, 0))
        if key == last_key and now - last_time < 5:
            return
        self._last_lan_notice = (key, now)
        self.tray_icon.showMessage(t("lan_title"), t("lan_" + key),
                                   QSystemTrayIcon.MessageIcon.Warning, 8000)

    def _retranslate_tray(self):
        """语言切换后重建托盘菜单（由设置对话框经回调触发）。"""
        if getattr(self, "tray_icon", None) is None:
            return
        self.tray_icon.setToolTip(t("app_name"))
        self._build_tray_menu()

    def _create_main_window(self):
        """创建主窗口（Phase 1: 所有 service 从 AppContext 获取）"""
        logger.debug(f"[startup] _create_main_window 开始 t=+{time.time()-_STARTUP_T0:.2f}s")
        ctx = self.ctx

        # 暴露旧字段路径，保证 main.py 内部其他方法兼容
        self.clipboard_monitor = ctx.clipboard_monitor
        self.sync_service = ctx.sync_service
        self.cloud_api = ctx.cloud_api
        self.cloud_sync_service = ctx.cloud_sync_service
        self.file_sync_service = ctx.file_sync_service
        self.file_repository = ctx.file_repository
        self.entitlement_service = ctx.entitlement_service
        self._cloud_sync_error = ctx._cloud_sync_error

        # 云端同步开启后，剪贴板新增条目要进上传队列；云端启动失败时给用户托盘提示
        if ctx._cloud_sync_error and get_cloud_access_token():
            self._record_health_issue(
                "cloud_sync",
                "warning",
                "云端同步启动失败，已降级到本地存储。请检查网络或查看日志。",
            )

        # 插件加载（AppContext 只构造 PluginManager，加载交给 main 在 UI 时刻执行）
        self.plugin_manager = ctx.plugin_manager

        # v3.4 服务
        self.space_service = ctx.space_service
        self.tag_service = ctx.tag_service
        self.share_service = ctx.share_service

        _t = time.time()
        self.main_window = MainWindow(ctx=ctx)
        logger.debug(f"[startup] MainWindow(__init__) 用时 {time.time()-_t:.3f}s, 累计 t=+{time.time()-_STARTUP_T0:.2f}s")

        # 连接退出信号
        self.main_window.quit_requested.connect(self._quit)
        # 设置对话框切换语言后通过此回调重建托盘菜单（QAction 文本是固化的）
        self.main_window.tray_rebuild_callback = self._retranslate_tray

        # 启动服务
        self.clipboard_monitor.monitor_unhealthy.connect(
            lambda msg: self._on_runtime_health_warning("clipboard_monitor", msg)
        )
        self.clipboard_monitor.monitor_stopped.connect(
            lambda msg: self._on_runtime_health_warning("clipboard_monitor", msg)
        )
        if not IS_MACOS or settings().clipboard_consent == "enabled":
            self.clipboard_monitor.start()
        elif not settings().clipboard_consent:
            QTimer.singleShot(0, self._toggle_recording)
        ctx.lan.start()
        self.sync_service.start()
        QTimer.singleShot(1500, self._load_plugins_deferred)
        if self.cloud_sync_service:
            self.clipboard_monitor.item_added.connect(self.cloud_sync_service.enqueue_upload)
            self.main_window._cloud_sync_item_added_connected = True
            # 云端拉取的新条目也通知 UI 刷新
            self.cloud_sync_service.new_items_available.connect(
                self.main_window.list_controller.on_new_items
            )
            # 云端写入本地后，推进 SyncService 游标避免重复通知
            self.cloud_sync_service.new_items_available.connect(
                self.main_window.cloud_controller.advance_sync_after_cloud
            )
            self.cloud_sync_service.upload_completed.connect(
                self.main_window.cloud_controller._refresh_cloud_state_after_upload
            )
            self.main_window._cloud_sync_ui_connected = True
            # Why: 主窗口刚 show 时，UI 渲染、插件加载、剪贴板监听写库会抢主线程
            # 和 SQLite 锁；首次 pull/push 及其主线程 DB 扫描会让快速操作卡顿。
            # 延后 20 秒再启动云端同步，给 UI 留出稳定窗口。
            QTimer.singleShot(20000, self._start_cloud_sync_deferred)
        if self.cloud_api and settings().files_sync_enabled:
            QTimer.singleShot(20000, self._start_file_sync_deferred)

    def _load_plugins_deferred(self):
        """Load optional plugins after the core clipboard services are running."""
        if getattr(self, "_quitting", False):
            return
        if not getattr(self, "plugin_manager", None):
            return
        try:
            _t = time.time()
            with self._startup_phase("plugin_load_deferred"):
                self.plugin_manager.load_plugins()
            logger.debug(
                f"[startup] PluginManager.load_plugins deferred 用时 {time.time()-_t:.3f}s"
            )
        except Exception as e:
            logger.warning(f"插件加载失败: {e}", exc_info=True)
            self._on_runtime_health_warning(
                "plugin_manager",
                "插件加载失败，基础剪贴板功能仍可使用。",
            )

    def _startup_phase(self, name: str):
        metrics = getattr(self, "startup_metrics", None)
        return metrics.phase(name) if metrics is not None else nullcontext()

    def _start_cloud_sync_deferred(self):
        """Start optional cloud sync after the local clipboard path is ready."""
        if getattr(self, "_quitting", False):
            return
        self._refresh_optional_services_from_context()
        if not getattr(self, "cloud_sync_service", None):
            return
        try:
            with self._startup_phase("cloud_sync_start_deferred"):
                self.cloud_sync_service.start()
            if not getattr(self, "_cloud_cursor_atexit_registered", False):
                atexit.register(self._atexit_persist_cloud_cursor)
                self._cloud_cursor_atexit_registered = True
        except Exception as e:
            logger.warning(f"云端同步启动失败: {e}", exc_info=True)
            self._on_runtime_health_warning(
                "cloud_sync",
                "云端同步启动失败，已降级到本地剪贴板历史。",
            )

    def _start_file_sync_deferred(self):
        """Start optional file sync after the local clipboard path is ready."""
        if getattr(self, "_quitting", False):
            return
        try:
            # 登录/登出可能发生在这个 20 秒延迟窗口内。以 AppContext 当前值
            # 为准，避免重启已停止的旧 service 或重复创建第二套同步线程。
            self._refresh_optional_services_from_context()
            with self._startup_phase("file_sync_start_deferred"):
                if not getattr(self, "file_sync_service", None):
                    self._ensure_file_sync_services()
                if not getattr(self, "file_sync_service", None):
                    return
                self.file_sync_service.start()
            if not getattr(self, "_file_cursor_atexit_registered", False):
                atexit.register(self._atexit_persist_file_cursor)
                self._file_cursor_atexit_registered = True
        except Exception as e:
            logger.warning(f"文件云同步启动失败: {e}", exc_info=True)
            self._on_runtime_health_warning(
                "file_sync",
                "文件云同步启动失败，剪贴板文本和图片历史仍可继续使用。",
            )

    def _refresh_optional_services_from_context(self):
        """把动态登录/登出后的可选云服务引用同步回应用壳。"""
        ctx = getattr(self, "ctx", None)
        if ctx is None:
            return
        for name in (
            "cloud_api",
            "cloud_sync_service",
            "entitlement_service",
            "file_repository",
            "file_sync_service",
        ):
            # 兼容测试/旧调用方传入的精简 context；只有 context 明确声明
            # 该字段时才让它覆盖应用壳上的现值。正式 AppContext 始终声明全量字段，
            # 因而登出后的显式 None 仍能正确清掉旧引用。
            if hasattr(ctx, name):
                setattr(self, name, getattr(ctx, name))

    def _ensure_file_sync_services(self):
        """Build optional file-sync services on demand."""
        self._refresh_optional_services_from_context()
        if not getattr(self, "cloud_api", None):
            return
        if getattr(self, "entitlement_service", None) is None:
            from core.entitlement_service import get_entitlement_service
            self.entitlement_service = get_entitlement_service(
                cloud_api=self.cloud_api,
                repository=self.repository,
            )
            self.entitlement_service.refresh_async()
        else:
            self.entitlement_service.set_cloud_api(self.cloud_api)

        if getattr(self, "cloud_sync_service", None) is not None:
            self.cloud_sync_service._entitlement_service = self.entitlement_service

        if getattr(self, "file_repository", None) is None:
            from core.file_repository import CloudFileRepository
            self.file_repository = CloudFileRepository(
                self.db_manager,
                account_identifier=settings().cloud_user_email,
            )

        if getattr(self, "file_sync_service", None) is None:
            from core.file_sync_service import FileCloudSyncService
            self.file_sync_service = FileCloudSyncService(
                self.file_repository,
                self.cloud_api,
                self.entitlement_service,
                self.repository,
            )

        if getattr(self, "ctx", None) is not None:
            self.ctx.entitlement_service = self.entitlement_service
            self.ctx.file_repository = self.file_repository
            self.ctx.file_sync_service = self.file_sync_service
        if getattr(self, "main_window", None) is not None:
            self.main_window.entitlement_service = self.entitlement_service
            self.main_window.file_repository = self.file_repository
            self.main_window.file_sync_service = self.file_sync_service
            controller = getattr(self.main_window, "cloud_controller", None)
            if controller is not None:
                controller.bootstrap_files_stack_after_login()

    def _shutdown_context(self):
        """aboutToQuit 兜底：让 AppContext 清理基础资源。

        _quit() 已经按精细顺序停掉了 monitor / plugin / db，这里只在 AppContext
        还活着时做一次 idempotent 收尾，避免非正常退出路径（Cmd+Q、SIGTERM 等）
        漏掉 ctx.shutdown()。重复调用是安全的：shutdown() 内部 try/except 包裹了
        每一步，AppContext._instance 在第一次清理后被置 None，再次 current() 会 raise。
        """
        self._stop_hotkey_listeners()
        try:
            if AppContext._instance is not None:
                AppContext._instance.shutdown()
        except Exception:
            logger.debug("AppContext shutdown 兜底失败", exc_info=True)
        try:
            flush_settings()
        except Exception:
            pass

    def _atexit_persist_cloud_cursor(self):
        self._persist_cursor_quietly("cloud_sync_service")

    def _atexit_persist_file_cursor(self):
        self._persist_cursor_quietly("file_sync_service")

    def _persist_cursor_quietly(self, service_attr: str):
        """进程退出兜底：持久化同步游标。"""
        try:
            service = getattr(self, service_attr, None)
            if service is not None:
                service.persist_sync_cursor()
        except Exception:
            # atexit 阶段 logger 可能已关闭；尽力 debug 一次，失败就只能放弃
            try:
                logger.debug("atexit persist cursor failed: %s", service_attr, exc_info=True)
            except Exception:
                pass

    def _record_health_issue(self, component: str, level: str, message: str) -> None:
        try:
            from core import health_reporter
            health_reporter.add_issue(component, level, message)
        except Exception:
            logger.debug("记录健康状态失败", exc_info=True)

    def _flush_startup_health_notifications(self):
        """启动结束后把所有降级状态合并成一条托盘提示。"""
        try:
            from core import health_reporter
            message = health_reporter.format_summary(limit=3)
            if not message:
                return
            self._notify_tray(message, warning=True, timeout_ms=10000)
        except Exception:
            logger.debug("健康状态聚合提示发送失败", exc_info=True)

    def _on_runtime_health_warning(self, component: str, message: str):
        self._record_health_issue(component, "warning", message)
        self._notify_tray(message, warning=True, timeout_ms=8000)

    def _collect_mysql_fallback_health(self):
        """若 MySQL 初始化失败已降级到本地 SQLite，登记健康状态。"""
        try:
            from core.db_factory import get_mysql_fallback_reason
            reason = get_mysql_fallback_reason()
            if not reason:
                return
            self._record_health_issue(
                "mysql",
                "warning",
                f"MySQL 连接失败，已降级到本地数据库（同步暂不生效）。请检查设置中的 MySQL 配置。\n原因：{reason}",
            )
        except Exception:
            logger.debug("MySQL 降级状态登记失败", exc_info=True)

    def _collect_degraded_store_health(self):
        """若凭据存储降级到非 keyring 后端，登记健康状态。"""
        try:
            from utils import secure_store
            if not secure_store.is_degraded() and secure_store.can_use_keyring():
                return
            backend = secure_store.get_active_backend()
            if backend == "unknown":
                backend = "无系统密钥环"
            self._record_health_issue(
                "secure_store",
                "warning",
                f"当前密钥未加密存储（{backend}），建议安装 keyring 库以提升凭据安全性：pip install keyring",
            )
        except Exception:
            logger.debug("凭据存储降级状态登记失败", exc_info=True)

    def _toggle_recording(self):
        if getattr(self, "_quitting", False):
            return
        enable = settings().clipboard_consent != "enabled"
        if enable:
            enable = QMessageBox.question(
                self.main_window, "允许记录此后复制的内容吗？",
                "开启后会在后台保存新复制的文本、图片和来源应用，可能包含密码等敏感信息。"
                "登录云端后会同步新记录、标签及设备信息。启用窗口标题采集或局域网同步时也会按设置处理。"
                "可在菜单栏暂停，在设置中排除敏感应用或退出云端。暂停不会删除历史或停止已有记录同步。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) == QMessageBox.Yes
        if enable:
            self.clipboard_monitor.start()
        else:
            self.clipboard_monitor.stop()
        update_settings(clipboard_consent="enabled" if enable else "paused")
        flush_settings()
        self.record_action.setText("正在记录剪贴板 · 暂停" if enable else "记录已暂停 · 开启…")
        if enable and not settings().onboarding_done:
            QTimer.singleShot(600, self.main_window._maybe_show_onboarding)

    def _show_window(self):
        """显示主窗口"""
        self.main_window.show_window()

    def _on_tray_activated(self, reason):
        """托盘图标被点击"""
        # macOS 下系统会自动弹出 contextMenu，手动 popup 会双触发，直接交还系统
        if IS_MACOS:
            return
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._show_window()
        elif reason == QSystemTrayIcon.ActivationReason.Context:
            # 右键点击显示菜单
            self.tray_icon.contextMenu().popup(QCursor.pos())

    def _init_hotkey(self):
        """初始化全局热键（「唤出窗口」+「截图」两个）"""
        self.hotkey_listener = None
        self.screenshot_hotkey_listener = None

        if not HOTKEY_AVAILABLE:
            logger.warning("全局热键功能不可用（macOS 缺 AppKit / 其他平台缺 pynput）")
            self._record_health_issue(
                "hotkey",
                "warning",
                "全局热键不可用：底层依赖缺失。仍可通过托盘图标打开窗口。",
            )
            return

        hotkey = get_effective_hotkey()
        screenshot_hotkey = get_effective_screenshot_hotkey()
        if screenshot_hotkey and screenshot_hotkey == hotkey:
            # 同一个键注册两次时后注册的会顶掉先前那个（pynput 的 dict 甚至直接塌成一项）。
            # 保留「唤出窗口」优先，截图退化为只能从托盘菜单发起。
            logger.warning(f"截图热键与唤出窗口热键相同 ({hotkey})，跳过截图热键注册")
            self._record_health_issue(
                "hotkey",
                "warning",
                f"截图热键与「显示窗口」热键冲突（都是 {hotkey}），截图热键未生效；"
                "可在设置 → 通用里改成不同的组合，或从托盘菜单发起截图。",
            )
            screenshot_hotkey = ""

        if not hotkey and not screenshot_hotkey:
            return

        # macOS: pynput 的 CGEventTap 后台线程在新版系统上按 CapsLock 系列键
        # 会触发 TSM dispatch_assert_queue 闪退（SIGTRAP）。改用 NSEvent monitor,
        # 回调走主线程,绕开这条崩溃链路。详见 core/macos_hotkey.py 的 Why。
        if IS_MACOS:
            if not self._has_accessibility_permission():
                logger.warning("未授予辅助功能/输入监控权限,跳过全局热键监听")
                self._record_health_issue(
                    "hotkey",
                    "warning",
                    "全局热键不可用：缺少输入监控权限。仍可通过菜单栏图标打开窗口。",
                )
                self._prompt_input_monitoring_permission()
                return
            # 权限没问题时才注册；若两个热键里有任何一个装不上（典型原因就是缺权限），
            # 只在最后统一弹一次引导，避免连弹两个对话框。
            self._hotkey_permission_suspect = False
            self.hotkey_listener = self._register_macos_hotkey(
                hotkey, self._on_hotkey_pressed, "唤出窗口"
            )
            self.screenshot_hotkey_listener = self._register_macos_hotkey(
                screenshot_hotkey, self._on_screenshot_hotkey, "截图"
            )
            if self._hotkey_permission_suspect:
                self._prompt_input_monitoring_permission()
            return

        # 非 macOS：继续走 pynput（GlobalHotKeys 用 dict 一次注册多个组合键）
        mapping = {}
        if hotkey:
            mapping[hotkey] = self._on_hotkey_pressed
        if screenshot_hotkey:
            mapping[screenshot_hotkey] = self._on_screenshot_hotkey
        if not mapping:
            return
        try:
            self.hotkey_listener = keyboard.GlobalHotKeys(mapping)
            self.hotkey_listener.start()
            logger.info(f"全局热键已注册: {sorted(mapping)}")
        except Exception as e:
            logger.error(f"注册全局热键失败: {e}")
            self._record_health_issue(
                "hotkey",
                "warning",
                f"全局热键注册失败：{e}",
            )

    def _register_macos_hotkey(self, spec: str, callback, label: str):
        """注册一个 macOS 全局热键（NSEvent monitor）。spec 为空或注册失败返回 None。"""
        if not spec:
            return None
        try:
            from core.macos_hotkey import MacOSGlobalHotkey
            listener = MacOSGlobalHotkey(spec, callback)
            if listener.start():
                logger.info(f"全局热键已注册（NSEvent monitor）: {label} = {spec}")
                return listener
            logger.warning(f"{label}热键装载失败,疑似缺少输入监控权限")
            self._record_health_issue(
                "hotkey",
                "warning",
                f"{label}热键监听未启用，疑似缺少输入监控权限。仍可通过菜单栏图标操作。",
            )
            # macOS 在缺「输入监控」权限时 addGlobalMonitor 返回 None 但不抛异常，
            # 这是唯一能区分"装不上"和"其他异常"的信号，交给调用方合并弹一次引导。
            self._hotkey_permission_suspect = True
            return None
        except Exception as e:
            logger.error(f"注册 macOS {label}热键失败: {e}", exc_info=True)
            self._record_health_issue(
                "hotkey",
                "warning",
                f"{label}热键注册失败：{e}",
            )
            return None

    @staticmethod
    def _has_accessibility_permission() -> bool:
        """macOS: 检测「输入监控」权限（pynput 全局热键实际依赖此权限，非辅助功能）。"""
        try:
            # CGPreflightListenEventAccess 对应 TCC kTCCServiceListenEvent
            from Quartz import CGPreflightListenEventAccess
            return bool(CGPreflightListenEventAccess())
        except Exception:
            # pyobjc-framework-Quartz 未装或符号缺失时安全降级，让流程继续
            return True

    def _check_hotkey_listener_alive(self):
        """macOS: 3 秒后检查热键监听是否真正在运行"""
        if not IS_MACOS:
            return
        listener = getattr(self, "hotkey_listener", None)
        if listener is None:
            return
        # pynput Listener 通常有 running 属性；兜底用 is_alive()
        running = getattr(listener, "running", None)
        if running is None:
            is_alive = getattr(listener, "is_alive", None)
            running = bool(is_alive()) if callable(is_alive) else True
        if not running:
            logger.warning("pynput 热键监听未运行，疑似缺少输入监控权限")
            self._on_runtime_health_warning(
                "hotkey",
                "全局热键监听未运行，疑似缺少输入监控权限。仍可通过托盘图标打开窗口。",
            )
            self._prompt_input_monitoring_permission()

    # ========== 权限引导（macOS） ==========

    def _ask_permission_dialog(
        self,
        *,
        title: str,
        text: str,
        hint: str,
        action_text: str,
        on_accept,
        reject_text: str = "暂时跳过",
    ) -> None:
        """弹一个「去授权 / 暂时跳过」的引导框，返回后立刻继续执行。

        Why 不用 exec()：
        1) `exec()` 会开一个嵌套事件循环把调用方**阻塞**住。输入监控这条引导是在
           启动流程里弹的（_init_hotkey），用户不点就永远到不了 app.exec()：
           实测托盘图标、剪贴板监听、主窗口全都还没就绪，App 看起来就是
           "启动了但什么都没发生"。改用 show()，框照样摆在最前，启动流程继续走。
        2) 它是启动期新建的、没有父窗口的对话框；Qt 拿屏幕外的停靠窗当锚点居中，
           整个框落在屏幕外（实测 QRect(-546,303)，见 ui/dialog_utils 的说明），
           用户根本看不到这个正在"卡住"他的框。
        """
        from ui.dialog_utils import center_on_primary_screen

        msg = QMessageBox()
        msg.setWindowTitle(title)
        msg.setText(text)
        msg.setInformativeText(hint)
        msg.setIcon(QMessageBox.Icon.Information)
        # 显式非模态：QMessageBox 默认是 ApplicationModal，配合无父窗口的 show()
        # 会让 Qt 抱怨 "Cannot run window modal dialog without parent window"，
        # 而且真的锁住用户对托盘菜单的操作 —— 一个"可以稍后再说"的引导不该这样。
        msg.setWindowModality(Qt.NonModal)
        accept_btn = msg.addButton(action_text, QMessageBox.ButtonRole.ActionRole)
        msg.addButton(reject_text, QMessageBox.ButtonRole.RejectRole)

        center_on_primary_screen(msg)

        def _on_finished(_result: int) -> None:
            try:
                self._permission_dialogs.remove(msg)
            except (ValueError, AttributeError):
                pass
            if msg.clickedButton() is not accept_btn:
                return
            try:
                on_accept()
            except Exception:
                logger.error("执行权限引导动作失败", exc_info=True)

        msg.finished.connect(_on_finished)
        # 持有引用：show() 之后本函数就返回了，局部变量一回收对话框就没了。
        # Why 用列表：两个非模态引导（输入监控/屏幕录制）可能同时挂起，
        # 单槽位会让先弹的那个失去引用被 GC、正在显示时凭空消失。
        if not hasattr(self, "_permission_dialogs"):
            self._permission_dialogs = []
        self._permission_dialogs.append(msg)
        msg.show()
        msg.raise_()
        msg.activateWindow()

        # 摆位是否真的生效留一条可查证的日志（show 之后才是最终几何）
        QTimer.singleShot(
            0,
            lambda: logger.debug("权限引导框已显示: %s", msg.geometry()),
        )

    def _prompt_input_monitoring_permission(self):
        """macOS: 引导用户授权输入监控权限（非模态，见 _ask_permission_dialog）。"""
        self._ask_permission_dialog(
            title="需要「输入监控」权限",
            text=(
                "共享剪贴板需要「输入监控」权限才能使用全局快捷键唤出剪贴板面板。\n\n"
                "请前往：系统设置 → 隐私与安全性 → 输入监控\n"
                "将「共享剪贴板」添加到允许列表，然后重启应用。"
            ),
            hint="如果暂时跳过，仍可通过点击菜单栏图标使用。",
            action_text="打开系统设置",
            on_accept=self._open_input_monitoring_settings,
        )

    @staticmethod
    def _open_input_monitoring_settings():
        """打开「系统设置 → 隐私与安全性 → 输入监控」。"""
        ClipboardApp._open_privacy_pane("Privacy_ListenEvent")

    @staticmethod
    def _open_privacy_pane(pane: str):
        """打开「系统设置 → 隐私与安全性」的指定面板。

        macOS 13+ 使用新格式 URL；12 及以下保留旧格式。
        Why 抽出来：此前输入监控/屏幕录制两处各抄一份 20 行的版本判断，
        只有 pane 名不同。
        """
        mac_ver_str = platform.mac_ver()[0]  # 形如 "13.4.1"
        try:
            mac_major = int(mac_ver_str.split(".")[0])
        except (ValueError, IndexError):
            mac_major = 12
        if mac_major >= 13:
            prefs_url = (
                "x-apple.systempreferences:com.apple.settings."
                f"PrivacySecurity.extension?{pane}"
            )
        else:
            prefs_url = (
                "x-apple.systempreferences:com.apple.preference.security"
                f"?{pane}"
            )
        QDesktopServices.openUrl(QUrl(prefs_url))

    def _on_hotkey_pressed(self):
        """热键被按下时触发"""
        # 在主线程中显示窗口
        # 使用 QMetaObject.invokeMethod 从非 Qt 线程安全调用
        try:
            QMetaObject.invokeMethod(
                self.main_window,
                "show_window",
                Qt.QueuedConnection
            )
        except Exception as e:
            logger.error(f"热键触发显示窗口失败: {e}")

    # ========== 截图 ==========

    #: mode -> ScreenshotService 上的无参槽名（QMetaObject.invokeMethod 需要槽名）
    _SCREENSHOT_SLOTS = {
        SCREENSHOT_REGION: "capture_region",
        SCREENSHOT_FULL: "capture_full",
        SCREENSHOT_WINDOW: "capture_window",
    }

    def _request_screenshot(self, mode: str = SCREENSHOT_REGION):
        """发起一次截图。可被托盘菜单（主线程）或热键回调（非 Qt 线程）调用。

        取景本身由 ScreenshotService 在后台线程/主线程自行安排，这里只用
        QueuedConnection 把调用投递到主线程，保证 Qt 侧对象都在 GUI 线程被碰。
        """
        service = getattr(self, "screenshot_service", None)
        slot = self._SCREENSHOT_SLOTS.get(mode)
        if service is None or not slot:
            logger.warning(f"截图请求被忽略: service={service!r} mode={mode!r}")
            return
        try:
            QMetaObject.invokeMethod(service, slot, Qt.QueuedConnection)
        except Exception as e:
            logger.error(f"发起截图失败: {e}")

    def _on_screenshot_hotkey(self):
        """截图热键回调：默认走区域框选。"""
        self._request_screenshot(SCREENSHOT_REGION)

    def _on_screenshot_saved(self, item):
        """截图已入库（必要时也已复制到剪贴板），给用户一个轻提示。"""
        try:
            from config import settings as _settings
            copied = bool(_settings().screenshot_copy_to_clipboard)
        except Exception:
            copied = True
        message = t("screenshot_saved") if copied else t("screenshot_saved_no_copy")
        self._notify_tray(message)

    def _on_screenshot_failed(self, message: str):
        logger.warning(f"截图失败: {message}")
        self._record_health_issue("screenshot", "warning", message)
        self._notify_tray(message, warning=True)

    def _notify_tray(self, message: str, warning: bool = False, timeout_ms: int = 5000):
        """托盘气泡提示。缺托盘（如 headless 测试）时静默跳过。"""
        try:
            icon = getattr(self, "tray_icon", None)
            if icon is None:
                return
            icon.showMessage(
                t("app_name"),
                message,
                QSystemTrayIcon.MessageIcon.Warning
                if warning
                else QSystemTrayIcon.MessageIcon.Information,
                timeout_ms,
            )
        except Exception:
            logger.debug("托盘提示发送失败", exc_info=True)

    def _prompt_screen_recording_permission(self):
        """macOS: 引导用户授权「屏幕录制」权限（截图必需）。

        非模态（见 _ask_permission_dialog）：这个引导是用户在截图时触发的，
        用 exec() 会把截图服务所在的事件循环一起堵住。
        """
        self._ask_permission_dialog(
            title=t("screenshot_permission_title"),
            text=t("screenshot_permission_msg"),
            hint=t("screenshot_permission_hint"),
            action_text=t("open_system_settings"),
            reject_text=t("cancel"),
            on_accept=self._open_screen_recording_settings,
        )

    @staticmethod
    def _open_screen_recording_settings():
        """打开「系统设置 → 隐私与安全性 → 屏幕录制」。

        先让系统弹一次 TCC 授权框（仅首次有效）；用户此前拒绝过就不会再弹，
        此时仍把设置页打开，由用户手动勾选。
        """
        from core.screenshot_service import request_screen_recording_permission

        if request_screen_recording_permission():
            return
        ClipboardApp._open_privacy_pane("Privacy_ScreenCapture")

    def _quit(self):
        """先停止接收任务，保持事件循环直到所有资源安全收尾。"""
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        self._quit_started_at = time.monotonic()
        self._quit_wait_warned = False
        self._refresh_optional_services_from_context()
        self.main_window.setEnabled(False)
        self.ctx.lan.stop()
        self._stop_hotkey_listeners()
        self._collect_shutdown_workers()
        for executor in self._shutdown_executors:
            executor.shutdown(wait=False, cancel_futures=True)
        screenshot_service = getattr(self, "screenshot_service", None)
        if screenshot_service is not None and hasattr(screenshot_service, "cancel"):
            screenshot_service.cancel()
        self.clipboard_monitor.stop()
        self.sync_service.stop()
        if self.cloud_sync_service:
            self.cloud_sync_service.stop(timeout_ms=0)
        if self.file_sync_service:
            self.file_sync_service.stop(timeout_ms=0)
        self._quit_drain_timer = QTimer(self.app)
        self._quit_drain_timer.setInterval(50)
        self._quit_drain_timer.timeout.connect(self._drain_quit)
        self._quit_drain_timer.start()
        self._drain_quit()

    def _stop_hotkey_listeners(self):
        for name in ("hotkey_listener", "screenshot_hotkey_listener"):
            listener = getattr(self, name, None)
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    logger.debug("停止热键监听失败", exc_info=True)

    def _collect_shutdown_workers(self):
        """让登录流程和插件停止接新活，并登记退出前必须排空的线程与线程池。"""
        from ui.thread_utils import _ACTIVE_THREADS
        self._shutdown_qthreads = list(_ACTIVE_THREADS)
        self._shutdown_entitlements = []
        controller = getattr(self.main_window, "cloud_controller", None)
        retiring_services, retiring_entitlements, retiring_executors = (), (), ()
        if controller is not None:
            controller.begin_shutdown()
            retiring_services, retiring_entitlements, retiring_executors = controller.retiring_resources()
            self._shutdown_entitlements.extend(retiring_entitlements)
            self._shutdown_qthreads.extend(
                service._worker_thread for service in retiring_services
            )
        for owner, field in (
            (self.cloud_sync_service, "_worker_thread"),
            (self.file_sync_service, "_worker_thread"),
            (getattr(self, "plugin_manager", None), "_active_worker"),
            (self.main_window, "_migration_worker"),
        ):
            thread = getattr(owner, field, None)
            if thread is not None:
                self._shutdown_qthreads.append(thread)
        manager = getattr(self, "plugin_manager", None)
        if manager is not None:
            manager.cancel_action()
            self._shutdown_qthreads.extend(manager.active_workers())
        executors = [
            self.main_window._copy_executor,
            self.main_window._io_executor,
            self.main_window._cloud_executor,
            *retiring_executors,
        ]
        executors.extend(
            getattr(widget, "_executor", None)
            for widget in self.main_window.findChildren(QWidget)
        )
        executors.append(getattr(self.clipboard_monitor, "_image_executor", None))
        # 仅在已导入时才关闭 cloud_login_widget 的线程池，避免退出阶段反向导入新建线程池
        login_mod = sys.modules.get("ui.cloud_login_widget")
        executors.append(getattr(login_mod, "_executor", None))
        self._shutdown_executors = list(dict.fromkeys(e for e in executors if e is not None))

    def _drain_quit(self):
        from ui.thread_utils import _ACTIVE_THREADS
        main_win = getattr(self, "main_window", None)
        file_page = getattr(main_win, "file_list_widget", None) if main_win is not None else None
        ready = file_page is None or file_page.stop_imports(timeout_ms=0)
        for thread in list(self._shutdown_qthreads) + list(_ACTIVE_THREADS):
            try:
                ready = thread.wait(0) and ready
            except RuntimeError:
                pass
        for executor in self._shutdown_executors:
            threads_snapshot = list(getattr(executor, "_threads", ()) or ())
            ready = not any(thread.is_alive() for thread in threads_snapshot) and ready
        entitlement = getattr(self, "entitlement_service", None)
        for service in self._shutdown_entitlements + ([entitlement] if entitlement is not None else []):
            for thread in service.active_refresh_threads():
                ready = not thread.is_alive() and ready
        screenshot_service = getattr(self, "screenshot_service", None)
        if screenshot_service is not None:
            ready = not screenshot_service.is_busy() and ready
        elapsed = time.monotonic() - self._quit_started_at
        if not ready and elapsed < 10.0:
            if not self._quit_wait_warned and elapsed > 3:
                self._quit_wait_warned = True
                logger.warning("正在等待后台任务安全结束，暂缓关闭数据库")
            return
        if not ready:
            logger.warning("退出等待超过 10 秒，强制执行最终收尾退出")
        self._quit_drain_timer.stop()
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            ctx.shutdown()
        else:
            if getattr(self, "plugin_manager", None) is not None:
                self.plugin_manager.unload_all()
            from core.cloud_api import reset_cloud_client
            reset_cloud_client()
            self.db_manager.close()
        flush_settings()
        if getattr(self, "tray_icon", None) is not None:
            self.tray_icon.hide()
        self.app.complete_quit()

    def run(self) -> int:
        """运行应用"""
        logger.debug(f"[startup] 进入 app.exec() 事件循环 t=+{time.time()-_STARTUP_T0:.2f}s")
        if _SC_DEBUG or _SC_STARTUP_METRICS:
            logger.warning(f"[startup-metrics] {self.startup_metrics.format_summary()}")
        return self.app.exec()


def main():
    try:
        app = ClipboardApp()
        sys.exit(app.run())
    except Exception as e:
        logger.exception(f"应用启动失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
