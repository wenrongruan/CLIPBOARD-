"""插件管理 Tab：已安装列表 + 插件商店（非 App Store 构建）。"""

import hashlib
import logging
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from config import (
    IS_APPSTORE_BUILD, get_config_dir, get_user_plugins_dir,
    set_plugin_enabled, settings,
)
from i18n import t
from ui.plugin_config_dialog import PluginConfigDialog

logger = logging.getLogger(__name__)


# 与 ui/thread_utils 共享同一份线程引用集合，避免 GC abort。
# 旧代码在这里维护了一份私有 _ACTIVE_THREADS，与 main_window_helpers 的
# window._migration_worker 互不共享；统一走 track_thread() 后两处行为一致。
from ui.thread_utils import track_thread as _track_thread
from ui.styles import theme_style


class _StoreLoadThread(QThread):
    """后台加载插件商店列表。"""
    loaded = Signal(list)
    error = Signal(str)

    def __init__(self, api_url: str):
        super().__init__()
        self._api_url = api_url.rstrip("/")

    def run(self):
        import httpx
        try:
            resp = httpx.get(
                f"{self._api_url}/api/plugins/store",
                timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=10.0),
            )
            if resp.status_code == 200:
                self.loaded.emit(resp.json().get("plugins", []))
            else:
                self.error.emit(f"HTTP {resp.status_code}")
        except Exception as e:
            self.error.emit(str(e))


class _PluginInstallThread(QThread):
    """后台下载并安装插件。"""
    installed = Signal(str)
    error = Signal(str, str)

    _MAX_ZIP_BYTES = 20 * 1024 * 1024          # 单包下载上限 20 MiB
    _MAX_EXTRACTED_BYTES = 50 * 1024 * 1024    # 解压总大小上限 50 MiB
    _MAX_ZIP_ENTRIES = 500                     # 单包文件条目上限

    def __init__(
        self,
        api_url: str,
        plugin_id: str,
        download_url: str,
        target_dir: str,
        expected_sha256: str = "",
    ):
        super().__init__()
        self._api_url = api_url.rstrip("/")
        self._plugin_id = plugin_id
        self._download_url = download_url
        self._target_dir = Path(target_dir)
        self._expected_sha256 = (expected_sha256 or "").strip().lower()

    def _resolve_and_validate_url(self) -> str:
        raw = (self._download_url or "").strip()
        if not raw:
            raise ValueError("下载地址为空")
        url = raw if raw.startswith(("http://", "https://")) else f"{self._api_url}/{raw.lstrip('/')}"
        parsed = urlparse(url)
        api_parsed = urlparse(self._api_url)
        scheme = (parsed.scheme or "").lower()
        insecure_ok = os.environ.get("SC_ALLOW_INSECURE_STORAGE") == "1"
        if scheme != "https" and not (insecure_ok and scheme == "http"):
            raise ValueError("仅允许通过 HTTPS 下载插件")
        if parsed.username or parsed.password:
            raise ValueError("下载地址不允许包含凭据信息")
        host = (parsed.hostname or "").lower().rstrip(".")
        api_host = (api_parsed.hostname or "").lower().rstrip(".")
        if not host or not api_host:
            raise ValueError("非法的插件下载地址")
        if host != api_host and not host.endswith(f".{api_host}"):
            raise ValueError(f"拒绝从不受信任的外部域名下载插件: {host}")
        return url

    def _download_zip_bytes(self, url: str) -> bytes:
        import httpx

        timeout = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
        with httpx.stream("GET", url, timeout=timeout, follow_redirects=False) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            cl_header = resp.headers.get("content-length") if hasattr(resp, "headers") else None
            if cl_header:
                try:
                    if int(cl_header) > self._MAX_ZIP_BYTES:
                        raise ValueError("插件包体积超过 20 MB 安全上限")
                except ValueError as exc:
                    if "安全上限" in str(exc):
                        raise
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > self._MAX_ZIP_BYTES:
                    raise ValueError("插件包体积超过 20 MB 安全上限")
            return bytes(buf)

    def run(self):
        try:
            if IS_APPSTORE_BUILD:
                raise PermissionError("App Store 版本禁止安装外部插件")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", self._plugin_id):
                raise ValueError("插件 ID 不合法")
            url = self._resolve_and_validate_url()
            zip_bytes = self._download_zip_bytes(url)
            if self._expected_sha256:
                actual_sha = hashlib.sha256(zip_bytes).hexdigest()
                if actual_sha != self._expected_sha256:
                    raise ValueError("插件包 SHA-256 校验失败，已拒绝安装")

            self._target_dir.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix=".plugin-install-", dir=self._target_dir.parent
            ) as staging_name:
                staging_dir = Path(staging_name).resolve()
                staged_plugin = staging_dir / self._plugin_id
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    infos = zf.infolist()
                    if len(infos) > self._MAX_ZIP_ENTRIES:
                        raise ValueError("插件包文件数量过多，已拒绝安装")
                    total_uncompressed = 0
                    for info in infos:
                        # 拒绝符号链接（Unix mode 0o120000）
                        if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                            raise ValueError(f"安全检查失败（禁止符号链接）: {info.filename}")
                        total_uncompressed += max(0, info.file_size)
                        if total_uncompressed > self._MAX_EXTRACTED_BYTES:
                            raise ValueError("插件包解压体积超过 50 MB 安全上限")
                        member_path = (staging_dir / info.filename).resolve()
                        if not member_path.is_relative_to(staged_plugin):
                            raise ValueError(f"安全检查失败: {info.filename}")
                    zf.extractall(staging_dir)
                manifest_path = staged_plugin / "manifest.json"
                if not manifest_path.is_file():
                    raise ValueError("插件包缺少 manifest.json")
                with manifest_path.open("r", encoding="utf-8") as manifest_file:
                    manifest = json.load(manifest_file)
                if not isinstance(manifest, dict) or manifest.get("id") != self._plugin_id:
                    raise ValueError("插件包 manifest ID 不匹配")
                self._target_dir.mkdir(parents=True, exist_ok=True)
                target_plugin = self._target_dir / self._plugin_id
                if target_plugin.exists() or target_plugin.is_symlink():
                    backup_dir = Path(tempfile.mkdtemp(
                        prefix=".plugin-backup-", dir=self._target_dir.parent
                    ))
                    backup_plugin = backup_dir / self._plugin_id
                    try:
                        target_plugin.rename(backup_plugin)
                        try:
                            staged_plugin.rename(target_plugin)
                        except Exception:
                            try:
                                backup_plugin.rename(target_plugin)
                            except Exception as restore_error:
                                raise RuntimeError(
                                    f"安装失败且恢复失败，原插件保存在 {backup_plugin}"
                                ) from restore_error
                            raise
                    finally:
                        if not backup_plugin.exists() and not backup_plugin.is_symlink():
                            backup_dir.rmdir()
                    if backup_dir.exists():
                        try:
                            shutil.rmtree(backup_dir)
                        except OSError:
                            logger.warning("旧插件备份清理失败: %s", backup_dir, exc_info=True)
                else:
                    staged_plugin.rename(target_plugin)

            self.installed.emit(self._plugin_id)
        except Exception as e:
            self.error.emit(self._plugin_id, str(e))


class PluginsTab(QWidget):
    """对应旧 SettingsDialog._setup_plugin_tab。"""

    def __init__(
        self,
        ctx=None,
        parent=None,
        plugin_manager=None,
        auto_load_store: bool = True,
        **_legacy_kwargs,
    ):
        super().__init__(parent)
        self.ctx = ctx
        # ctx 优先，没有时回退到旧的显式参数
        self._plugin_manager = plugin_manager
        if self._plugin_manager is None and ctx is not None:
            self._plugin_manager = getattr(ctx, "plugin_manager", None)
        self._store_thread = None
        self._install_threads = {}
        self._build_ui()
        if self._plugin_manager is not None and hasattr(self._plugin_manager, "plugins_changed"):
            self._plugin_manager.plugins_changed.connect(self._refresh_plugin_list)
        self._refresh_plugin_list()
        if auto_load_store and not IS_APPSTORE_BUILD:
            self._load_store_plugins()

    def _build_ui(self):
        plugin_layout = QVBoxLayout(self)
        plugin_layout.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        scroll_content = QWidget()
        content_layout = QVBoxLayout(scroll_content)
        content_layout.setSpacing(6)
        content_layout.setContentsMargins(0, 0, 0, 0)

        desc = QLabel(
            "插件是可选自动化增强；插件加载、商店或执行失败不会影响本地剪贴板历史、搜索和热键。"
        )
        desc.setWordWrap(True)
        desc.setStyleSheet(theme_style("color: $secondary; font-size: 12px; padding: 0 0 8px 0;"))
        content_layout.addWidget(desc)

        # 已安装插件
        installed_title = QLabel(t("installed_plugins"))
        installed_title.setObjectName("sectionTitle")
        content_layout.addWidget(installed_title)

        self._plugin_list_layout = QVBoxLayout()
        self._plugin_list_layout.setSpacing(6)
        content_layout.addLayout(self._plugin_list_layout)

        # App Store / 沙盒构建下隐藏插件商店与外部目录按钮（App Review 2.5.2 禁止
        # 应用下载或加载可执行代码；卸载/打开插件目录也一并隐藏避免误导）。
        self._store_list_layout = None
        self._store_refresh_btn = None

        if not IS_APPSTORE_BUILD:
            separator = QFrame()
            separator.setFrameShape(QFrame.HLine)
            separator.setStyleSheet(theme_style("color: $border; margin: 8px 0;"))
            content_layout.addWidget(separator)

            store_header = QHBoxLayout()
            store_title = QLabel(t("plugin_store"))
            store_title.setObjectName("sectionTitle")
            store_header.addWidget(store_title)
            store_header.addStretch()
            self._store_refresh_btn = QPushButton(t("refresh"))
            self._store_refresh_btn.clicked.connect(self._load_store_plugins)
            store_header.addWidget(self._store_refresh_btn)
            content_layout.addLayout(store_header)

            self._store_list_layout = QVBoxLayout()
            self._store_list_layout.setSpacing(6)
            content_layout.addLayout(self._store_list_layout)

        content_layout.addStretch()
        scroll.setWidget(scroll_content)
        plugin_layout.addWidget(scroll, 1)

        # 底部按钮
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        if not IS_APPSTORE_BUILD:
            open_dir_btn = QPushButton(t("open_plugins_dir"))
            open_dir_btn.clicked.connect(self._open_plugins_dir)
            btn_layout.addWidget(open_dir_btn)

            reload_btn = QPushButton(t("reload_plugins"))
            reload_btn.clicked.connect(self._reload_plugins)
            btn_layout.addWidget(reload_btn)

        logs_btn = QPushButton(t("view_plugin_logs"))
        logs_btn.clicked.connect(self._open_plugin_logs)
        btn_layout.addWidget(logs_btn)

        if not IS_APPSTORE_BUILD:
            dev_docs_btn = QPushButton(t("plugin_dev_docs"))
            dev_docs_btn.clicked.connect(self._open_plugin_dev_docs)
            btn_layout.addWidget(dev_docs_btn)

        btn_layout.addStretch()
        plugin_layout.addLayout(btn_layout)

    # ---- 已安装插件 ----

    def _refresh_plugin_list(self):
        self._clear_layout(self._plugin_list_layout)

        if self._plugin_manager is None:
            return

        plugins = self._plugin_manager.get_loaded_plugins()
        if not plugins:
            empty_label = QLabel(t("plugin_no_installed"))
            empty_label.setStyleSheet(theme_style("color: $muted; padding: 10px;"))
            empty_label.setAlignment(Qt.AlignCenter)
            self._plugin_list_layout.addWidget(empty_label)
            return

        for info in plugins:
            row = self._create_plugin_row(info)
            self._plugin_list_layout.addWidget(row)

    def _create_plugin_row(self, info: dict) -> QWidget:
        row = QWidget()
        row.setObjectName("pluginItem")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(10, 8, 10, 8)
        row_layout.setSpacing(10)

        cb = QCheckBox()
        cb.setChecked(info["enabled"])
        plugin_id = info["id"]
        cb.toggled.connect(lambda checked, pid=plugin_id: self._toggle_plugin(pid, checked))
        row_layout.addWidget(cb)

        info_layout = QVBoxLayout()
        info_layout.setSpacing(2)

        name_label = QLabel(f"{info['name']} v{info['version']}")
        name_label.setTextFormat(Qt.PlainText)
        name_label.setStyleSheet("font-weight: bold;")
        info_layout.addWidget(name_label)

        desc_label = QLabel(info["description"])
        desc_label.setTextFormat(Qt.PlainText)
        desc_label.setStyleSheet(theme_style("color: $secondary; font-size: 12px;"))
        desc_label.setWordWrap(True)
        info_layout.addWidget(desc_label)

        status = info["status"]
        if status == "missing_deps":
            status_label = QLabel(t("plugin_missing_deps", deps=", ".join(info["missing_deps"])))
            status_label.setTextFormat(Qt.PlainText)
            status_label.setStyleSheet(theme_style("color: $warning; font-size: 11px;"))
            info_layout.addWidget(status_label)
        elif status == "incompatible":
            status_label = QLabel(t("plugin_incompatible"))
            status_label.setTextFormat(Qt.PlainText)
            status_label.setStyleSheet(theme_style("color: $danger; font-size: 11px;"))
            info_layout.addWidget(status_label)
        elif status == "error":
            status_label = QLabel(f"{t('plugin_error')}: {info['status_message']}")
            status_label.setTextFormat(Qt.PlainText)
            status_label.setStyleSheet(theme_style("color: $danger; font-size: 11px;"))
            info_layout.addWidget(status_label)

        row_layout.addLayout(info_layout, 1)

        btn_box = QVBoxLayout()
        btn_box.setSpacing(4)

        if info.get("has_config") and status == "loaded":
            config_btn = QPushButton(t("plugin_settings"))
            config_btn.setObjectName("pluginConfigBtn")
            config_btn.clicked.connect(
                lambda checked=False, pid=plugin_id: self._open_plugin_config(pid)
            )
            btn_box.addWidget(config_btn)

        if not IS_APPSTORE_BUILD:
            uninstall_btn = QPushButton(t("plugin_uninstall"))
            uninstall_btn.setStyleSheet(
                theme_style("QPushButton { color: $danger; border: 1px solid $danger; padding: 2px 8px; }"
                "QPushButton:hover { background: $danger; color: white; }")
            )
            uninstall_btn.clicked.connect(
                lambda checked=False, pid=plugin_id: self._uninstall_plugin(pid)
            )
            btn_box.addWidget(uninstall_btn)

        row_layout.addLayout(btn_box)
        return row

    def _toggle_plugin(self, plugin_id: str, enabled: bool):
        set_plugin_enabled(plugin_id, enabled)
        if self._plugin_manager:
            self._plugin_manager.reload_plugins()
            self._refresh_plugin_list()

    def _uninstall_plugin(self, plugin_id: str):
        if self._plugin_manager is None:
            return
        reply = QMessageBox.question(
            self,
            t("plugin_uninstall_confirm_title"),
            t("plugin_uninstall_confirm", name=self._plugin_manager.get_plugin_name(plugin_id)),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        if self._plugin_manager.uninstall_plugin(plugin_id):
            self._plugin_manager.reload_plugins()
            self._refresh_plugin_list()
            self._load_store_plugins()
        else:
            QMessageBox.warning(self, t("plugin_uninstall_failed"), t("plugin_uninstall_failed"))

    # ---- 插件商店 ----

    def _load_store_plugins(self):
        if self._store_list_layout is None or self._store_refresh_btn is None:
            return
        self._store_refresh_btn.setEnabled(False)
        self._clear_layout(self._store_list_layout)

        loading_label = QLabel(t("plugin_store_loading"))
        loading_label.setStyleSheet(theme_style("color: $muted; padding: 10px;"))
        loading_label.setAlignment(Qt.AlignCenter)
        self._store_list_layout.addWidget(loading_label)

        thread = _StoreLoadThread(settings().cloud_api_url)
        thread.loaded.connect(self._on_store_loaded)
        thread.error.connect(self._on_store_error)
        _track_thread(thread)
        self._store_thread = thread
        thread.start()

    def _on_store_loaded(self, plugins: list):
        self._store_refresh_btn.setEnabled(True)
        self._clear_layout(self._store_list_layout)

        installed_ids = set()
        if self._plugin_manager:
            installed_ids = {p["id"] for p in self._plugin_manager.get_loaded_plugins()}

        # 过滤对当前 APP_VERSION 不兼容的插件
        from config import APP_VERSION

        def _ver_tuple(v: str):
            try:
                return tuple(int(x) for x in (v or "").split("."))
            except (ValueError, AttributeError):
                return ()

        app_v = _ver_tuple(APP_VERSION)
        available: list = []
        incompatible: list = []
        for p in plugins:
            if p.get("id") in installed_ids:
                continue
            min_ver = p.get("min_app_version") or ""
            min_v = _ver_tuple(min_ver)
            if min_v and app_v and app_v < min_v:
                incompatible.append((p, min_ver))
                continue
            available.append(p)

        if not available and not incompatible:
            label = QLabel(t("plugin_store_empty"))
            label.setStyleSheet(theme_style("color: $muted; padding: 10px;"))
            label.setAlignment(Qt.AlignCenter)
            self._store_list_layout.addWidget(label)
            return

        for info in available:
            row = self._create_store_plugin_row(info)
            self._store_list_layout.addWidget(row)

        if incompatible:
            hint = QLabel(
                f"另有 {len(incompatible)} 个插件需要更高版本（当前 {APP_VERSION}），"
                "请升级 SharedClipboard 后再查看。"
            )
            hint.setStyleSheet(theme_style("color:$secondary;font-size:11px;padding:8px 4px;"))
            hint.setWordWrap(True)
            self._store_list_layout.addWidget(hint)

    def _on_store_error(self, error_msg: str):
        self._store_refresh_btn.setEnabled(True)
        self._clear_layout(self._store_list_layout)

        label = QLabel(t("plugin_store_error"))
        label.setStyleSheet(theme_style("color: $danger; padding: 10px;"))
        label.setAlignment(Qt.AlignCenter)
        self._store_list_layout.addWidget(label)

    def _create_store_plugin_row(self, info: dict) -> QWidget:
        row = QWidget()
        row.setObjectName("pluginItem")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(10, 8, 10, 8)
        row_layout.setSpacing(10)

        info_layout = QVBoxLayout()
        info_layout.setSpacing(2)

        name_label = QLabel(f"{info.get('name', info['id'])} v{info.get('version', '?')}")
        name_label.setStyleSheet("font-weight: bold;")
        info_layout.addWidget(name_label)

        desc = info.get("description", "")
        if desc:
            desc_label = QLabel(desc)
            desc_label.setStyleSheet(theme_style("color: $secondary; font-size: 12px;"))
            desc_label.setWordWrap(True)
            info_layout.addWidget(desc_label)

        row_layout.addLayout(info_layout, 1)

        install_btn = QPushButton(t("plugin_install"))
        install_btn.setStyleSheet(
            theme_style("QPushButton { color: $accent; border: 1px solid $accent; padding: 4px 16px; }"
            "QPushButton:hover { background: $accent; color: white; }"
            "QPushButton:disabled { color: $muted; border-color: $muted; }")
        )
        plugin_id = info["id"]
        download_url = info.get("download_url", f"/api/plugins/download/{plugin_id}")
        expected_sha = info.get("sha256", "")
        if not hasattr(self, "_install_buttons"):
            self._install_buttons = {}
        self._install_buttons[plugin_id] = install_btn
        install_btn.clicked.connect(
            lambda checked=False, pid=plugin_id, url=download_url, sha=expected_sha:
                self._install_plugin(pid, url, sha)
        )
        row_layout.addWidget(install_btn)

        return row

    def _install_plugin(self, plugin_id: str, download_url: str, expected_sha: str = ""):
        btn = getattr(self, "_install_buttons", {}).get(plugin_id)
        if btn is not None and _is_qt_valid(btn):
            btn.setEnabled(False)
            btn.setText(t("plugin_installing"))

        thread = _PluginInstallThread(
            settings().cloud_api_url,
            plugin_id,
            download_url,
            str(get_user_plugins_dir()),
            expected_sha256=expected_sha,
        )
        thread.installed.connect(self._on_install_finished)
        thread.error.connect(self._on_install_error)
        _track_thread(thread)
        self._install_threads[plugin_id] = thread
        thread.start()

    def _on_install_finished(self, plugin_id: str):
        self._install_threads.pop(plugin_id, None)
        if not _is_qt_valid(self):
            return
        btn = getattr(self, "_install_buttons", {}).get(plugin_id)
        if btn is not None and _is_qt_valid(btn):
            btn.setText(t("plugin_installed_tag"))
        if self._plugin_manager:
            self._plugin_manager.reload_plugins()
        self._refresh_plugin_list()
        self._load_store_plugins()

    def _on_install_error(self, plugin_id: str, error_msg: str):
        self._install_threads.pop(plugin_id, None)
        if not _is_qt_valid(self):
            return
        btn = getattr(self, "_install_buttons", {}).get(plugin_id)
        if btn is not None and _is_qt_valid(btn):
            btn.setEnabled(True)
            btn.setText(t("plugin_install"))
        QMessageBox.warning(self, t("plugin_install_failed"), error_msg)

    def cleanup(self):
        if self._plugin_manager is not None:
            try:
                self._plugin_manager.plugins_changed.disconnect(self._refresh_plugin_list)
            except (RuntimeError, TypeError):
                pass

    # ---- 通用 ----

    def _open_plugins_dir(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(get_user_plugins_dir())))

    def _reload_plugins(self):
        if self._plugin_manager:
            self._plugin_manager.reload_plugins()
            self._refresh_plugin_list()
            self._load_store_plugins()

    def _open_plugin_logs(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        log_dir = get_config_dir() / "logs"
        log_dir.mkdir(exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir)))

    def _open_plugin_dev_docs(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl("https://www.jlike.com#dev-docs"))

    def _open_plugin_config(self, plugin_id: str):
        if self._plugin_manager is None:
            return
        schema = self._plugin_manager.get_config_schema(plugin_id)
        current_config = self._plugin_manager.get_plugin_config(plugin_id)
        plugin_name = self._plugin_manager.get_plugin_name(plugin_id)
        try:
            permissions = self._plugin_manager.get_plugin_permissions(plugin_id)
        except Exception:
            permissions = []

        dialog = PluginConfigDialog(
            plugin_name, schema, current_config, self, permissions=permissions
        )
        if dialog.exec() == QDialog.Accepted:
            new_config = dialog.get_config()
            self._plugin_manager.save_plugin_config(plugin_id, new_config)

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
