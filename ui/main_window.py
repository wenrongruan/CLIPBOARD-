"""MainWindow — 壳 + UI 构造 + 信号路由 + closeEvent 清理。

业务逻辑下沉到 ui/controllers/ 下的四个控制器:
- ClipboardListController:列表加载/分页/搜索/侧栏/视图
- ItemActionController:单项操作 (复制/删除/收藏/保存/链接/分享/标签)
- PluginActionController:右键菜单 + 插件 dispatch
- CloudLifecycleController:登录/登出 引发的 stack 切换 + 云同步启停
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import List

from PySide6.QtCore import QSize, Qt, Signal, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLineEdit,
    QLabel,
    QPushButton,
    QStackedWidget,
    QButtonGroup,
)

from core.models import ClipboardItem
from config import (
    IS_MACOS,
    settings,
    get_cloud_access_token,
)
from i18n import t
from .edge_window import EdgeHiddenWindow
from .theme import follow_system_theme
from .icons import icon

logger = logging.getLogger(__name__)


def _restore_cloud_api_from_config():
    """返回全局 CloudAPIClient（仅在已登录时返回非 None，用于向后兼容旧调用点）。"""
    if not get_cloud_access_token():
        return None
    try:
        from core.cloud_api import get_cloud_client
        return get_cloud_client()
    except Exception:
        logger.warning("恢复 CloudAPIClient 失败", exc_info=True)
        return None


class MainWindow(EdgeHiddenWindow):
    quit_requested = Signal()  # 退出信号

    def __init__(
        self,
        repository=None,
        clipboard_monitor=None,
        sync_service=None,
        plugin_manager=None,
        cloud_api=None,
        cloud_sync_service=None,
        file_sync_service=None,
        file_repository=None,
        entitlement_service=None,
        space_service=None,
        tag_service=None,
        share_service=None,
        parent=None,
        ctx=None,
    ):
        # 兼容两种调用方式:
        # 1) 旧:MainWindow(repository=..., clipboard_monitor=..., ...)
        # 2) 新:MainWindow(ctx=ctx) —— ctx 优先
        super().__init__(parent)
        self.ctx = ctx
        _services = ("repository", "clipboard_monitor", "sync_service",
                     "plugin_manager", "cloud_api", "cloud_sync_service",
                     "file_sync_service", "file_repository", "entitlement_service",
                     "space_service", "tag_service", "share_service")
        _locals = locals()
        for _name in _services:
            setattr(self, _name,
                    getattr(ctx, _name, None) if ctx is not None else _locals[_name])

        # 如果没有传入 cloud_api,但有已保存的 token,则创建客户端
        if not self.cloud_api:
            self.cloud_api = _restore_cloud_api_from_config()

        # 将 cloud_api 注入到 PluginManager,使插件可以复用登录态
        if self.plugin_manager and self.cloud_api:
            self.plugin_manager.set_cloud_client(self.cloud_api)

        # 共享线程池(controllers 通过 self._parent 访问)
        # Why 拆出独立 IO 池：图片保存（读库+写盘）和图片加载共用 max_workers=1
        # 的 _copy_executor 时，保存一张大图期间所有"点击图片条目复制"请求都会
        # 排队，UI 表现为点了没反应。
        self._copy_executor = ThreadPoolExecutor(max_workers=1)
        self._io_executor = ThreadPoolExecutor(max_workers=2)
        self._cloud_executor = ThreadPoolExecutor(max_workers=1)
        # 云同步连接标记(CloudLifecycleController 管理)
        self._cloud_sync_item_added_connected = False
        self._cloud_sync_ui_connected = False

        # 首启引导槽位
        self._onboarding_dialog = None

        # 先创建控制器再走 UI,_setup_ui 里的 connect 可以直接绑到 controller 方法
        from .controllers.clipboard_list_controller import ClipboardListController
        from .controllers.item_action_controller import ItemActionController
        from .controllers.plugin_action_controller import PluginActionController
        from .controllers.cloud_lifecycle_controller import CloudLifecycleController

        self.list_controller = ClipboardListController(self, self.ctx)
        self.item_controller = ItemActionController(self, self.ctx)
        self.plugin_controller = PluginActionController(self, self.ctx)
        self.cloud_controller = CloudLifecycleController(self, self.ctx)

        self.setObjectName("mainWindow")
        follow_system_theme(self)
        self._setup_ui()
        self._connect_signals()
        self.list_controller.load_items()

        # 首次启动 3 步引导(非阻塞,跳过即关闭)
        # 注意 settings 是 config 里的函数，必须调用：写 getattr(settings, ...)
        # 取到的是函数对象上的属性（永远不存在），引导框会每次启动都弹。
        if not settings().onboarding_done:
            QTimer.singleShot(600, self._maybe_show_onboarding)

    # ========== UI 构造 ==========

    def _setup_ui(self):
        # 外层 QHBoxLayout:左侧 Sidebar,右侧主内容
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Sidebar ---
        try:
            from .sidebar import Sidebar
            self.sidebar = Sidebar(
                space_service=self.space_service,
                tag_service=self.tag_service,
                entitlement_service=self.entitlement_service,
            )
            self.sidebar.space_changed.connect(self.list_controller.on_sidebar_space_changed)
            self.sidebar.tag_filter_changed.connect(self.list_controller.on_sidebar_tag_changed)
            self.sidebar.create_space_requested.connect(self.list_controller.on_sidebar_create_space)
            self.sidebar.manage_team_requested.connect(self.list_controller.on_sidebar_manage_team)
            self.sidebar.upgrade_requested.connect(self.list_controller.on_sidebar_upgrade)
            root.addWidget(self.sidebar)
        except Exception as exc:
            logger.warning(f"Sidebar 初始化失败,将继续以无侧栏模式运行: {exc}", exc_info=True)
            self.sidebar = None

        # --- 右侧主内容 ---
        main_container = QWidget()
        main_container.setObjectName("mainContent")
        layout = QVBoxLayout(main_container)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(16)
        root.addWidget(main_container, 1)

        # 标题与窗口操作各有自己的空间，搜索不再挤在按钮之间。
        header_layout = QHBoxLayout()
        header_layout.setSpacing(4)
        title_column = QVBoxLayout()
        title_column.setSpacing(4)
        self.title_label = QLabel(t("clipboard_history"))
        self.title_label.setObjectName("windowTitle")
        self.title_label.setWordWrap(True)
        title_column.addWidget(self.title_label)
        subtitle = QLabel(t("clipboard_subtitle"))
        subtitle.setObjectName("windowSubtitle")
        subtitle.setWordWrap(True)
        title_column.addWidget(subtitle)
        header_layout.addLayout(title_column, 1)

        def _mk(name, tip, slot):
            btn = QPushButton()
            btn.setObjectName("iconButton")
            btn.setIcon(icon(name))
            btn.setIconSize(QSize(17, 17))
            btn.setToolTip(tip)
            btn.setAccessibleName(tip)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFixedSize(30, 30)
            btn.clicked.connect(slot)
            return btn

        self.pin_btn = _mk("pin", t("pin_window"), self._toggle_pin)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(self._is_pinned)
        self.settings_btn = _mk("settings", t("settings"), self._show_settings)
        self.minimize_btn = _mk("minus", t("minimize"), self._minimize_window)
        self.quit_btn = _mk("close", t("quit_app"), self._request_quit)
        self.quit_btn.setObjectName("closeButton")
        for btn in (self.pin_btn, self.settings_btn, self.minimize_btn, self.quit_btn):
            header_layout.addWidget(btn, 0, Qt.AlignTop)
        layout.addLayout(header_layout)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_input = QLineEdit()
        self.search_input.setObjectName("searchInput")
        self.search_input.setMinimumWidth(80)
        self.search_input.setPlaceholderText(t("search_placeholder"))
        self.search_input.setAccessibleName(t("search_placeholder"))
        self.search_input.addAction(icon("search"), QLineEdit.LeadingPosition)
        self._clear_search_action = self.search_input.addAction(icon("close"), QLineEdit.TrailingPosition)
        self._clear_search_action.setText(t("clear_search"))
        self._clear_search_action.triggered.connect(self.search_input.clear)
        self._clear_search_action.setVisible(False)
        self.search_input.textChanged.connect(lambda text: self._clear_search_action.setVisible(bool(text)))
        self.search_input.textChanged.connect(self.list_controller.on_search_changed)
        self._search_shortcut = QShortcut(QKeySequence.Find, self)
        self._search_shortcut.activated.connect(self.search_input.setFocus)
        search_row.addWidget(self.search_input, 1)
        self.search_help_btn = _mk("help",
            "支持结构化搜索：\n"
            "  from:chrome  — 按来源 app 过滤\n"
            "  tag:work    — 按标签过滤\n"
            "  after:2026-04-01  before:2026-05-01\n"
            "  size:>1MB\n"
            "  is:starred  is:text  is:image\n"
            "  \"引号短语\"  /正则/\n"
            "  -from:foo   — 否定",
            self.list_controller.show_search_help)
        search_row.addWidget(self.search_help_btn)
        layout.addLayout(search_row)

        # Tab 切换:剪贴板 / 我的文件
        tab_row = QHBoxLayout()
        tab_row.setSpacing(20)
        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        for idx, (label, attr, checked) in enumerate([
            (t("clipboard_history"), "history_tab_btn", True),
            (t("my_files"), "files_tab_btn", False),
        ]):
            btn = QPushButton(label)
            btn.setObjectName("tabBtn")
            btn.setCheckable(True)
            btn.setChecked(checked)
            btn.setCursor(Qt.PointingHandCursor)
            setattr(self, attr, btn)
            self._tab_group.addButton(btn, idx)
            tab_row.addWidget(btn)
        self._tab_group.idClicked.connect(self.list_controller.on_tab_changed)
        tab_row.addStretch()
        self.star_filter_btn = _mk("star", t("show_starred_only"), self.list_controller.toggle_starred_filter)
        self.star_filter_btn.setCheckable(True)
        tab_row.addWidget(self.star_filter_btn)
        layout.addLayout(tab_row)

        # 堆叠容器:页 0 = 剪贴板列表,页 1 = 文件管理
        self._stack = QStackedWidget()
        layout.addWidget(self._stack, 1)

        # --- 剪贴板页 / 文件页(具体控件构建在 helper 里完成) ---
        from .main_window_helpers import build_clipboard_page, attach_file_page
        self._stack.addWidget(build_clipboard_page(self))
        attach_file_page(self)

        # 复制反馈定时器(复用同一个,避免快速复制时提前隐藏)
        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.timeout.connect(self.copy_feedback_label.hide)

    # ========== 信号路由 ==========

    def _connect_signals(self):
        # 剪贴板监控:新条目到 list_controller
        self.clipboard_monitor.item_added.connect(self.list_controller.on_item_added)
        self.clipboard_monitor.item_added.connect(self._advance_onboarding_after_copy)

        # 同步服务:其它设备来的新条目
        self.sync_service.new_items_available.connect(self.list_controller.on_new_items)

        # list_controller 单项点击/操作 → item_controller
        self.list_controller.item_clicked.connect(self.item_controller.on_item_clicked)
        self.list_controller.item_delete_requested.connect(self.item_controller.on_item_delete)
        self.list_controller.item_star_requested.connect(self.item_controller.on_item_star)
        self.list_controller.item_save_requested.connect(self.item_controller.on_item_save)
        self.list_controller.cloud_delete_requested.connect(self.item_controller.on_cloud_delete)
        self.list_controller.image_url_copy_requested.connect(self.item_controller.on_image_url_copy)
        if self.timeline_view is not None:
            self.timeline_view.item_delete_requested.connect(self.item_controller.on_item_delete)
            self.timeline_view.item_star_requested.connect(self.item_controller.on_item_star)
            self.timeline_view.item_save_requested.connect(self.item_controller.on_item_save)
            self.timeline_view.cloud_delete_requested.connect(self.item_controller.on_cloud_delete)
            self.timeline_view.image_url_copy_requested.connect(self.item_controller.on_image_url_copy)

        # 插件信号
        if self.plugin_manager:
            self.plugin_manager.action_progress.connect(self.plugin_controller.on_plugin_progress)
            self.plugin_manager.action_finished.connect(self.plugin_controller.on_plugin_finished)
            self.plugin_manager.action_error.connect(self.plugin_controller.on_plugin_error)

    def _advance_onboarding_after_copy(self, _item: ClipboardItem) -> None:
        """首启引导第 1 步跟随真实剪贴板记录自动推进。"""
        dialog = self._onboarding_dialog
        if dialog is None:
            return
        try:
            dialog.advance_on_copy()
            dialog.raise_()
        except Exception:
            logger.debug("推进首启引导复制步骤失败", exc_info=True)

    # ========== 向后兼容 shims:main.py 等外部调用点继续可用 ==========

    def _on_new_items(self, items: List[ClipboardItem]):
        """向后兼容:main.py 把 cloud_sync_service.new_items_available 直连此处。"""
        self.list_controller.on_new_items(items)

    # ========== 退出 / 最小化 / Pin / 设置 ==========

    def _toggle_pin(self):
        is_pinned = self.toggle_pin()
        if not is_pinned and self._is_floating:
            self._snap_to_nearest_edge()
        self.pin_btn.setChecked(is_pinned)
        self.pin_btn.setIcon(icon("pin", "accent" if is_pinned else "secondary"))
        self.pin_btn.setToolTip(t("unpin_window") if is_pinned else t("pin_window"))

    def _minimize_window(self):
        """最小化窗口(完全隐藏)。"""
        self.hide_window()

    def _request_quit(self):
        """请求退出应用。"""
        self.quit_requested.emit()

    def show_window(self):
        super().show_window()
        try:
            from core import analytics
            analytics.mark_first(analytics.FIRST_WAKE)
        except Exception:
            pass
        if self._onboarding_dialog is not None:
            try:
                self._onboarding_dialog.advance_on_wake()
                self._onboarding_dialog.raise_()
            except Exception:
                pass

    def _show_settings(self, initial_tab: str = ""):
        from .main_window_helpers import show_settings_dialog
        show_settings_dialog(self, initial_tab=initial_tab)

    def _do_migration(self):
        """在工作线程中执行数据库迁移,避免阻塞 UI。"""
        from .main_window_helpers import run_database_migration
        run_database_migration(self)

    # ========== 首启引导 ==========

    def _maybe_show_onboarding(self) -> None:
        """惰性创建首启引导,避免阻塞启动。"""
        if self._onboarding_dialog is not None:
            return
        # settings 是函数,必须调用(见 __init__ 里的注释)
        import sys
        if sys.platform == "darwin" and getattr(settings(), "clipboard_consent", "enabled") != "enabled":
            return
        if settings().onboarding_done:
            return
        try:
            from .dialog_utils import center_on_primary_screen
            from .onboarding_dialog import OnboardingDialog

            self._onboarding_dialog = OnboardingDialog(self)
            self._onboarding_dialog.finished_or_skipped.connect(self._on_onboarding_done)
            # 父窗口（本窗口）停在屏幕外，子对话框跟着父窗口定位也会落在屏幕外，
            # 引导框就等于没弹。show 之前显式摆到主屏正中。
            center_on_primary_screen(self._onboarding_dialog)
            self._onboarding_dialog.show()
        except Exception as exc:
            logger.debug(f"显示首启引导失败: {exc}")
            self._onboarding_dialog = None

    def _on_onboarding_done(self) -> None:
        self._onboarding_dialog = None

    # ========== 关闭 ==========

    def closeEvent(self, event):
        """系统关闭请求统一走退出按钮逻辑,同时清理定时器和 controller 引用避免 Qt 循环。"""
        for timer_name in ("_mouse_check_timer", "_protection_timer", "_feedback_timer"):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:
                    pass
        if IS_MACOS:
            self._request_quit()
            event.accept()
            super().closeEvent(event)
            return
        for ctrl in (
            getattr(self, "list_controller", None),
            getattr(self, "item_controller", None),
            getattr(self, "plugin_controller", None),
            getattr(self, "cloud_controller", None),
        ):
            if ctrl is not None:
                try:
                    ctrl.setParent(None)
                    ctrl.deleteLater()
                except Exception:
                    pass
        super().closeEvent(event)
