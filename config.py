"""应用配置管理:frozen AppSettings snapshot + 线程安全 SettingsStore。

凭据(token、password)走 keyring (utils.secure_store),不在 AppSettings 里。
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import stat
import threading
import uuid
from dataclasses import dataclass, field, fields, replace
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)


# ============ 枚举 ============

class SyncMode(str, Enum):
    LOCAL = "local"
    MYSQL = "mysql"
    CLOUD = "cloud"

    @classmethod
    def parse(cls, value: str) -> "SyncMode":
        try:
            return cls(value)
        except ValueError:
            return cls.LOCAL


# ============ 模块级常量 ============

APP_NAME = "SharedClipboard"
APP_VERSION = "3.3.11"

PRICING_URL = "https://www.jlike.com/pricing.html"

IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"


def _detect_appstore_build() -> bool:
    """判断当前是否为 Mac App Store 构建 / 沙盒运行。

    两个信号任意命中即视为 App Store 模式：
    1. 运行时处于 App Sandbox（APP_SANDBOX_CONTAINER_ID 由 macOS 注入）。
    2. 冻结包的 Info.plist 中 SCBuildFlavor 键值为 "appstore"
       （由 build_appstore.sh 注入，用于 ad-hoc 签名/未沙盒运行时
       仍走 App Store 逻辑）。
    """
    import sys as _sys
    from pathlib import Path as _Path

    if os.environ.get("APP_SANDBOX_CONTAINER_ID"):
        return True
    if getattr(_sys, "frozen", False):
        # PyInstaller macOS onedir: sys.executable 位于 .app/Contents/MacOS/
        # Info.plist 在 .app/Contents/Info.plist
        try:
            import plistlib
            exe = _Path(_sys.executable).resolve()
            plist_path = exe.parent.parent / "Info.plist"
            if plist_path.exists():
                with open(plist_path, "rb") as f:
                    plist = plistlib.load(f)
                if plist.get("SCBuildFlavor") == "appstore":
                    return True
        except Exception:
            pass
    return False


IS_APPSTORE_BUILD = _detect_appstore_build()

MAX_ITEMS = 10000
SYNC_INTERVAL_MS = 1000  # 同步轮询间隔(毫秒)

# UI 尺寸 - macOS 上稍大
WINDOW_WIDTH = 620 if IS_MACOS else 600
WINDOW_HEIGHT = 720 if IS_MACOS else 680
HIDDEN_MARGIN = 3  # 隐藏时露出的像素
TRIGGER_ZONE = 10  # 触发区域宽度
ANIMATION_DURATION = 250 if IS_MACOS else 200
PAGE_SIZE = 10  # 每页显示条数
THUMBNAIL_SIZE = (100, 100)

# 本地回环域名（这些允许 HTTP；其它域名必须 HTTPS）
_LOCAL_API_HOSTS = {"localhost", "127.0.0.1", "::1"}
# 数据库名白名单:仅字母、数字、下划线
_DB_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_]+$")


# ============ Frozen 数据结构 ============

@dataclass(frozen=True)
class MysqlConnection:
    """MySQL 连接参数(密码走 keyring,不在这里)。"""
    host: str = "localhost"
    port: int = 3306
    user: str = ""
    database: str = "clipboard"


@dataclass(frozen=True)
class AppSettings:
    """应用配置的 immutable snapshot。

    字段都是 JSON 可序列化的基本类型。
    凭据(token、password)走 utils.secure_store,不在此处。
    `db_profiles` 是 dict(嵌套结构复杂且只读消费),frozen 仅保证顶层属性不可重赋;
    调用端应通过 `update_settings(db_profiles=new_dict)` 替换,而不是 mutate。
    """

    # 设备
    device_id: str = ""
    device_name: str = ""

    # 数据库
    database_path: str = ""
    db_type: str = "sqlite"
    mysql: MysqlConnection = field(default_factory=MysqlConnection)

    # 同步
    sync_mode: str = "local"
    last_sync_id: int = 0
    cloud_last_sync_id: int = 0
    cloud_api_url: str = "https://www.jlike.com"
    cloud_user_email: str = ""

    # UI
    dock_edge: str = "right"
    hotkey: str = ""  # 空表示使用平台默认 — 用 get_effective_hotkey() 读取
    is_floating: bool = False
    # 截图：热键留空表示用平台默认（get_effective_screenshot_hotkey()）
    screenshot_hotkey: str = ""
    screenshot_copy_to_clipboard: bool = True
    floating_position: Optional[Tuple[int, int]] = None
    language: str = "zh_CN"

    # 局域网共享。仅存对端公开证书，本机私钥保存在系统钥匙串。
    lan_enabled: bool = False
    lan_controller: bool = True
    lan_mouse: bool = True
    lan_keyboard: bool = True
    lan_text: bool = True
    lan_images: bool = True
    lan_screen: bool = False
    lan_screen_quality: str = 'balanced'
    lan_auto: bool = True
    lan_edge: str = 'right'
    lan_address: str = ''
    lan_peer_cert: str = ''
    lan_peer_name: str = ''

    # 过滤/存储
    save_text: bool = True
    save_images: bool = True
    max_text_length: int = 0
    max_image_size_kb: int = 0
    max_items: int = 10000
    retention_days: int = 0
    poll_interval_ms: int = 500

    # Profile
    active_profile: str = "Default"
    db_profiles: Mapping[str, dict] = field(default_factory=dict)

    # 插件
    disabled_plugins: Tuple[str, ...] = ()

    # 文件云同步（仅付费用户可用，配额与单文件上限由云端下发）
    # 默认关闭，避免新装机用户在主界面看到付费入口；用户登录并主动开启后再启用。
    files_sync_enabled: bool = False
    files_auto_download: bool = False
    files_max_autodownload_mb: int = 200

    # 来源 App 捕获：是否把窗口标题写入 source_title 字段（隐私考虑，默认关）
    capture_source_title: bool = False

    # 不记录这些来源 App 的剪贴板内容（按 bundle_id / 进程名 / 显示名匹配，子串包含即排除）
    # 示例: ("KeePass", "1Password", "lastpass", "com.bitwarden.desktop")
    excluded_source_apps: Tuple[str, ...] = ()

    # 首次启动 3 步引导是否已完成或跳过
    onboarding_done: bool = False

    # 登录后"同步范围说明"是否已展示过（仅展示一次，避免重复打扰）
    cloud_scope_explainer_shown: bool = False

    # 左侧标签栏是否折叠成窄轨道（用户手动切换，需跨重启保留）
    sidebar_collapsed: bool = False


# ============ 序列化 ============

# mysql 字段在 JSON 里扁平化为 mysql_<name>,在 AppSettings 里是 MysqlConnection 嵌套
_MYSQL_FLAT_KEYS = {f"mysql_{f.name}" for f in fields(MysqlConnection)}
_APP_FIELD_NAMES = {f.name for f in fields(AppSettings)} - {"mysql"} | _MYSQL_FLAT_KEYS


def _normalize_cloud_api_url(url: str) -> str:
    # Why: 历史版本默认值误填 api.jlike.com(未部署子域),导致新装机订阅/同步全部 ConnectError。
    # 读取 settings.json 时静默改写为 www.jlike.com,老用户升级后下次保存即自愈。
    if url == "https://api.jlike.com":
        return "https://www.jlike.com"
    return url


def _as_int(value, default: int) -> int:
    """宽容的整数转换。

    Why: settings.json 是用户可编辑的，旧版本也可能写入 null / 字符串。
    这里一旦用裸 int()，None 会抛 TypeError、非数字字符串抛 ValueError，
    而 _load_locked 早期只兜底 JSONDecodeError/IOError，异常会一路穿透到
    启动流程让应用闪退且无法自愈。所有整数字段一律走这里。
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str(value, default: str) -> str:
    if value is None:
        return default
    return value if isinstance(value, str) else default


def _as_str_tuple(value) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(v for v in value if isinstance(v, str))


def _as_str_map(value) -> dict:
    return dict(value) if isinstance(value, dict) else {}


def _snapshot_from_dict(data: dict) -> Tuple[AppSettings, dict]:
    """返回 (AppSettings, raw_extras)。extras 包含未被 AppSettings schema 消费的键。

    对 JSON 顶层不是 dict 的情况（例如被写成数组/字符串）由调用方兜底。
    """
    extras = {k: v for k, v in data.items() if k not in _APP_FIELD_NAMES}

    floating = data.get("floating_position")
    if isinstance(floating, (list, tuple)) and len(floating) == 2:
        floating_pos: Optional[Tuple[int, int]] = (
            _as_int(floating[0], 0),
            _as_int(floating[1], 0),
        )
    else:
        floating_pos = None

    snapshot = AppSettings(
        device_id=_as_str(data.get("device_id"), ""),
        device_name=_as_str(data.get("device_name"), ""),
        database_path=_as_str(data.get("database_path"), ""),
        db_type=_as_str(data.get("db_type"), "sqlite"),
        mysql=MysqlConnection(
            host=_as_str(data.get("mysql_host"), "localhost"),
            port=_as_int(data.get("mysql_port"), 3306),
            user=_as_str(data.get("mysql_user"), ""),
            database=_as_str(data.get("mysql_database"), "clipboard"),
        ),
        sync_mode=_as_str(data.get("sync_mode"), "local"),
        last_sync_id=_as_int(data.get("last_sync_id"), 0),
        cloud_last_sync_id=_as_int(data.get("cloud_last_sync_id"), 0),
        cloud_api_url=_normalize_cloud_api_url(
            _as_str(data.get("cloud_api_url"), "https://www.jlike.com")
        ),
        cloud_user_email=_as_str(data.get("cloud_user_email"), ""),
        dock_edge=_as_str(data.get("dock_edge"), "right"),
        hotkey=_as_str(data.get("hotkey"), ""),
        is_floating=bool(data.get("is_floating", False)),
        floating_position=floating_pos,
        screenshot_hotkey=_as_str(data.get("screenshot_hotkey"), ""),
        screenshot_copy_to_clipboard=bool(data.get("screenshot_copy_to_clipboard", True)),
        language=_as_str(data.get("language"), "zh_CN"),
        lan_enabled=data.get("lan_enabled", False) is True,
        lan_controller=data.get("lan_controller", True) is True,
        lan_mouse=data.get("lan_mouse", True) is True,
        lan_keyboard=data.get("lan_keyboard", True) is True,
        lan_text=data.get("lan_text", True) is True,
        lan_images=data.get("lan_images", True) is True,
        lan_screen=data.get("lan_screen", False) is True,
        lan_screen_quality=(
            data.get("lan_screen_quality")
            if data.get("lan_screen_quality") in ("smooth", "balanced", "hd")
            else "balanced"
        ),
        lan_auto=data.get("lan_auto", True) is True,
        lan_edge=_as_str(data.get("lan_edge"), 'right'),
        lan_address=_as_str(data.get("lan_address"), ''),
        lan_peer_cert=_as_str(data.get("lan_peer_cert"), ''),
        lan_peer_name=_as_str(data.get("lan_peer_name"), ''),
        save_text=bool(data.get("save_text", True)),
        save_images=bool(data.get("save_images", True)),
        max_text_length=_as_int(data.get("max_text_length"), 0),
        max_image_size_kb=_as_int(data.get("max_image_size_kb"), 0),
        max_items=_as_int(data.get("max_items"), 10000),
        retention_days=_as_int(data.get("retention_days"), 0),
        poll_interval_ms=_as_int(data.get("poll_interval_ms"), 500),
        active_profile=_as_str(data.get("active_profile"), "Default"),
        db_profiles=_as_str_map(data.get("db_profiles")),
        disabled_plugins=_as_str_tuple(data.get("disabled_plugins")),
        files_sync_enabled=bool(data.get("files_sync_enabled", False)),
        files_auto_download=bool(data.get("files_auto_download", False)),
        files_max_autodownload_mb=_as_int(data.get("files_max_autodownload_mb"), 200),
        capture_source_title=bool(data.get("capture_source_title", False)),
        excluded_source_apps=_as_str_tuple(data.get("excluded_source_apps")),
        onboarding_done=bool(data.get("onboarding_done", False)),
        cloud_scope_explainer_shown=bool(data.get("cloud_scope_explainer_shown", False)),
        sidebar_collapsed=bool(data.get("sidebar_collapsed", False)),
    )
    return snapshot, extras


def _snapshot_to_dict(s: AppSettings, extras: dict) -> dict:
    """序列化为 JSON 友好字典。mysql 字段扁平化,extras 合并回去。"""
    d: dict = dict(extras)  # 先放 extras,再被已知字段覆盖
    d.update({
        "device_id": s.device_id,
        "device_name": s.device_name,
        "database_path": s.database_path,
        "db_type": s.db_type,
        "mysql_host": s.mysql.host,
        "mysql_port": s.mysql.port,
        "mysql_user": s.mysql.user,
        "mysql_database": s.mysql.database,
        "sync_mode": s.sync_mode,
        "last_sync_id": s.last_sync_id,
        "cloud_last_sync_id": s.cloud_last_sync_id,
        "cloud_api_url": s.cloud_api_url,
        "cloud_user_email": s.cloud_user_email,
        "dock_edge": s.dock_edge,
        "hotkey": s.hotkey,
        "is_floating": s.is_floating,
        "floating_position": list(s.floating_position) if s.floating_position else None,
        "screenshot_hotkey": s.screenshot_hotkey,
        "screenshot_copy_to_clipboard": s.screenshot_copy_to_clipboard,
        "language": s.language,
        "lan_enabled": s.lan_enabled,
        "lan_controller": s.lan_controller,
        "lan_mouse": s.lan_mouse,
        "lan_keyboard": s.lan_keyboard,
        "lan_text": s.lan_text,
        "lan_images": s.lan_images,
        "lan_screen": s.lan_screen,
        "lan_screen_quality": s.lan_screen_quality,
        "lan_auto": s.lan_auto,
        "lan_edge": s.lan_edge,
        "lan_address": s.lan_address,
        "lan_peer_cert": s.lan_peer_cert,
        "lan_peer_name": s.lan_peer_name,
        "save_text": s.save_text,
        "save_images": s.save_images,
        "max_text_length": s.max_text_length,
        "max_image_size_kb": s.max_image_size_kb,
        "max_items": s.max_items,
        "retention_days": s.retention_days,
        "poll_interval_ms": s.poll_interval_ms,
        "active_profile": s.active_profile,
        "db_profiles": dict(s.db_profiles),
        "disabled_plugins": list(s.disabled_plugins),
        "files_sync_enabled": s.files_sync_enabled,
        "files_auto_download": s.files_auto_download,
        "files_max_autodownload_mb": s.files_max_autodownload_mb,
        "capture_source_title": s.capture_source_title,
        "excluded_source_apps": list(s.excluded_source_apps),
        "onboarding_done": s.onboarding_done,
        "cloud_scope_explainer_shown": s.cloud_scope_explainer_shown,
        "sidebar_collapsed": s.sidebar_collapsed,
    })
    return d


# ============ 路径 ============

def get_config_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home()))
    elif IS_MACOS:
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".config"
    p = base / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_config_file() -> Path:
    return get_config_dir() / "settings.json"


def get_user_plugins_dir() -> Path:
    p = get_config_dir() / "plugins"
    p.mkdir(exist_ok=True)
    return p


def get_files_local_dir() -> Path:
    """云端文件的本地沙盒容器路径；不存在即创建。"""
    p = get_config_dir() / "files"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ============ SettingsStore ============

class SettingsStore:
    """线程安全的 AppSettings 运行时管理器。

    职责:
    - 首次 snapshot() 懒加载磁盘并生成 device_id/profile 等默认值
    - update() 原子生成新 snapshot 并排程落盘
    - 保留 extras dict 以兼容未知字段(secure_store base64 fallback)
    - 延迟落盘:主线程用 QTimer 合并 2s 写入;非主线程/无 Qt 直接同步落盘
    """

    _SAVE_DELAY_MS = 2000

    def __init__(self, path: Optional[Path] = None):
        self._path = path  # 惰性解析,避免模块导入时就创建目录
        self._lock = threading.RLock()
        # 不同线程可同时触发同步落盘。抓取快照与替换文件必须按顺序完成，
        # 否则较早抓取的快照可能最后写入，覆盖较新的设置。
        self._flush_lock = threading.Lock()
        self._snapshot: Optional[AppSettings] = None
        self._extras: dict = {}
        self._dirty = False
        self._save_timer = None

    def _resolve_path(self) -> Path:
        if self._path is None:
            self._path = get_config_file()
        return self._path

    def snapshot(self) -> AppSettings:
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            return self._snapshot

    def _load_locked(self) -> None:
        path = self._resolve_path()
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError(f"配置文件顶层不是对象: {type(data).__name__}")
                self._snapshot, self._extras = _snapshot_from_dict(data)
                return
            except (json.JSONDecodeError, OSError, ValueError, TypeError, AttributeError) as e:
                # Why: 兜底必须覆盖"结构合法但字段类型异常"。只兜 JSONDecodeError/IOError 时，
                # 单个整数字段写成 null 就会让应用每次启动都崩，且没有任何自愈路径。
                logger.error(f"配置文件损坏或无法读取 ({path}): {e}")
        self._snapshot = AppSettings()
        self._extras = {}

    def _ensure_defaults_locked(self) -> None:
        """补全懒生成字段:device_id、device_name、首个 Default profile。"""
        s = self._snapshot
        changes: dict = {}
        if not s.device_id:
            changes["device_id"] = uuid.uuid4().hex[:16]
        if not s.device_name:
            changes["device_name"] = f"{platform.node()} ({platform.system()})"
        if not s.db_profiles:
            default_profile = {
                "db_type": s.db_type,
                "database_path": s.database_path,
                "mysql_host": s.mysql.host,
                "mysql_port": s.mysql.port,
                "mysql_user": s.mysql.user,
                "mysql_password": "",  # 密码走 keyring,不存 profile
                "mysql_database": s.mysql.database,
            }
            changes["db_profiles"] = {"Default": default_profile}
            if not s.active_profile:
                changes["active_profile"] = "Default"
        if changes:
            self._snapshot = replace(s, **changes)
            self._dirty = True
            # 启动路径懒加载期间, 不在此处同步 I/O; flush 交给调用者或 _schedule_save

    def update(self, **kwargs) -> AppSettings:
        """原子更新一或多个字段。返回新 snapshot。"""
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            new = replace(self._snapshot, **kwargs)
            if new == self._snapshot:
                return self._snapshot
            self._snapshot = new
            self._dirty = True
        self._schedule_save()
        return new

    def replace_snapshot(self, new_snapshot: AppSettings) -> AppSettings:
        """整体替换 snapshot。"""
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            if new_snapshot == self._snapshot:
                return self._snapshot
            self._snapshot = new_snapshot
            self._dirty = True
        self._schedule_save()
        return new_snapshot

    def get_raw(self, key: str, default: Any = None) -> Any:
        """读取未被 AppSettings schema 覆盖的字段(供 secure_store fallback 使用)。"""
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            return self._extras.get(key, default)

    def set_raw(self, key: str, value: Any) -> None:
        """写入未被 schema 覆盖的字段。仅限 secure_store 等基础设施使用。"""
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            self._extras[key] = value
            self._dirty = True
        self._schedule_save()

    def export_dict(self) -> dict:
        """导出完整的 settings dict(含 extras)。供 settings_dialog 批量读写。"""
        with self._lock:
            if self._snapshot is None:
                self._load_locked()
                self._ensure_defaults_locked()
            return _snapshot_to_dict(self._snapshot, self._extras)

    def import_dict(self, data: dict) -> AppSettings:
        """导入完整 dict 并立即落盘。供 settings_dialog 批量写入。"""
        self._stop_save_timer_if_main_thread()
        with self._flush_lock:
            with self._lock:
                self._snapshot, self._extras = _snapshot_from_dict(data)
                self._ensure_defaults_locked()
                self._dirty = False
                path, payload = self._capture_flush_payload_locked()
                snapshot = self._snapshot
            if payload is not None:
                self._write_payload(path, payload)
        return snapshot

    def _stop_save_timer_if_main_thread(self) -> None:
        timer = self._save_timer
        if timer is None:
            return
        try:
            from PySide6.QtCore import QCoreApplication, QThread
            app = QCoreApplication.instance()
            if app is not None and QThread.currentThread() is not app.thread():
                return
            timer.stop()
        except RuntimeError:
            pass

    def flush(self) -> bool:
        """手动触发落盘(应用退出时调用)。"""
        # 仅在 Qt 主线程停掉防抖定时器，避免后台线程违反 Qt 线程亲和性
        self._stop_save_timer_if_main_thread()
        return self._sync_flush()

    def _capture_flush_payload_locked(self):
        """锁内抓取 (path, serializable_dict) 快照。调用方持锁并负责写盘。"""
        if self._snapshot is None:
            return None, None
        return self._resolve_path(), _snapshot_to_dict(self._snapshot, self._extras)

    def _write_payload(self, path: Path, data: dict) -> bool:
        """锁外原子落盘（0600 临时文件 + fsync + os.replace，避免权限 TOCTOU 窗口）。"""
        import tempfile
        tmp_path: Optional[Path] = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not IS_WINDOWS:
                try:
                    os.chmod(path.parent, 0o700)
                except OSError:
                    pass
            fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(path.parent))
            tmp_path = Path(tmp_name)
            try:
                if not IS_WINDOWS:
                    try:
                        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
                    except OSError:
                        pass
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            os.replace(tmp_path, path)
            return True
        except IOError as e:
            logger.error(f"配置写入失败 ({path}): {e}")
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                self._dirty = True
            return False

    def _schedule_save(self) -> None:
        """主线程用 QTimer 合并 2s 写入;非主线程/无 Qt 直接同步落盘。"""
        try:
            from PySide6.QtCore import QTimer, QThread, QCoreApplication
            app = QCoreApplication.instance()
            if app is None or QThread.currentThread() is not app.thread():
                self._sync_flush()
                return
            if self._save_timer is None:
                # SettingsStore 不是 QObject，无法设 parent。
                # 改用 QCoreApplication 实例作为 parent，确保事件循环退出时 Qt 托管其生命周期，
                # 避免无 parent 的 QTimer 在 GC 顺序不确定时产生悬空对象。
                self._save_timer = QTimer(app)
                self._save_timer.setSingleShot(True)
                self._save_timer.timeout.connect(self._deferred_flush)
            if not self._save_timer.isActive():
                self._save_timer.start(self._SAVE_DELAY_MS)
        except (ImportError, RuntimeError):
            self._sync_flush()

    def _sync_flush(self) -> bool:
        with self._flush_lock:
            with self._lock:
                if not self._dirty:
                    return True
                self._dirty = False
                path, payload = self._capture_flush_payload_locked()
            return payload is None or self._write_payload(path, payload)

    def _deferred_flush(self) -> None:
        self._sync_flush()


# ============ 全局单例 + 便捷 API ============

_store = SettingsStore()


def get_store() -> SettingsStore:
    return _store


def settings() -> AppSettings:
    """获取当前 snapshot。调用可能触发首次磁盘加载。"""
    return _store.snapshot()


def update_settings(**kwargs) -> AppSettings:
    """原子更新一或多个字段,返回新 snapshot。"""
    return _store.update(**kwargs)


def replace_settings(new_snapshot: AppSettings) -> AppSettings:
    return _store.replace_snapshot(new_snapshot)


def flush_settings() -> bool:
    return _store.flush()


# settings_dialog 使用:整个 dict 的读/写
def load_settings_dict() -> dict:
    return _store.export_dict()


def save_settings_dict(data: dict) -> AppSettings:
    return _store.import_dict(data)


# secure_store 使用:任意 key-value(非 schema 字段)
def get_raw_setting(key: str, default: Any = None) -> Any:
    return _store.get_raw(key, default)


def set_raw_setting(key: str, value: Any) -> None:
    _store.set_raw(key, value)


# ============ 凭据(走 keyring,与 settings 分离) ============

def _retrieve_credential_safe(key: str) -> str:
    """读取凭据;解密失败时返回空串并告警(调用方视同未登录)。"""
    from utils.secure_store import retrieve_credential, CredentialDecryptError
    try:
        return retrieve_credential(key)
    except CredentialDecryptError as e:
        logger.error(f"凭据 '{key}' 存在但无法解密,视同未登录: {e}")
        return ""


def _read_auth_json_token(field: str) -> str:
    """从 ~/.shared_clipboard/auth.json 读取 access_token / refresh_token。

    Why: keyring 在某些环境下（例如 Windows Server、Credential Manager 被清空、
    keyring 后端意外降级）会让"登录成功后重启应用，凭据读不回来"的问题反复出现。
    登录流程本身会把完整 token 写到 auth.json（供 chat_image_gen 等外部工具复用），
    这里把它当二级 fallback：只有 keyring / 加密存储都没取到时，才去 auth.json
    捞一次；读不到就返回空串，调用方当未登录处理。
    """
    try:
        from pathlib import Path
        auth_file = Path.home() / ".shared_clipboard" / "auth.json"
        if not auth_file.exists():
            return ""
        with open(auth_file, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        value = data.get(field) or ""
        return value if isinstance(value, str) else ""
    except Exception as e:
        logger.debug(f"auth.json 读取 {field} 失败: {e}")
        return ""


def get_cloud_access_token() -> str:
    token = _retrieve_credential_safe("cloud_access_token")
    if token:
        return token
    # keyring/加密存储没拿到，兜底读 auth.json；命中后顺手补写回 keyring，
    # 让下一次走常规路径即可拿到，不必每次都读文件
    fallback = _read_auth_json_token("access_token")
    if fallback:
        try:
            from utils.secure_store import store_credential
            store_credential("cloud_access_token", fallback)
        except Exception:
            logger.debug("auth.json fallback 回写 keyring 失败", exc_info=True)
    return fallback


def _clear_auth_json_field(field: str) -> None:
    """清空 ~/.shared_clipboard/auth.json 中指定字段，避免登出后被 fallback 复活。"""
    if IS_APPSTORE_BUILD:
        return
    try:
        auth_file = Path.home() / ".shared_clipboard" / "auth.json"
        if not auth_file.exists():
            return
        with open(auth_file, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        if not isinstance(data, dict) or not data.get(field):
            return
        data[field] = ""
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix=".auth-", suffix=".tmp", dir=str(auth_file.parent))
        tmp_path = Path(tmp_name)
        try:
            if not IS_WINDOWS:
                try:
                    os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, auth_file)
        except Exception:
            tmp_path.unlink(missing_ok=True)
    except Exception as e:
        logger.debug(f"清理 auth.json 字段 {field} 失败: {e}")


def set_cloud_access_token(token: str) -> None:
    from utils.secure_store import store_credential
    store_credential("cloud_access_token", token)
    if not token:
        _clear_auth_json_field("access_token")


def get_cloud_refresh_token() -> str:
    token = _retrieve_credential_safe("cloud_refresh_token")
    if token:
        return token
    fallback = _read_auth_json_token("refresh_token")
    if fallback:
        try:
            from utils.secure_store import store_credential
            store_credential("cloud_refresh_token", fallback)
        except Exception:
            logger.debug("auth.json fallback 回写 keyring 失败", exc_info=True)
    return fallback


def set_cloud_refresh_token(token: str) -> None:
    from utils.secure_store import store_credential
    store_credential("cloud_refresh_token", token)
    if not token:
        _clear_auth_json_field("refresh_token")


def get_mysql_password() -> str:
    return _retrieve_credential_safe("mysql_password")


def set_mysql_password(password: str) -> None:
    from utils.secure_store import store_credential
    store_credential("mysql_password", password)


# ============ 校验 ============

def validate_cloud_api_url(url: str) -> None:
    """校验云端 API URL：必须是合法 URL，本地回环外强制 HTTPS。

    Why: 允许用户自配私有部署的服务器（自托管 / 测试镜像），所以不再限制域名白名单，
    但仍要求 HTTPS（本地回环除外）以避免中间人窃取 token。
    """
    from urllib.parse import urlparse
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if not parsed.scheme or not hostname:
        raise ValueError(f"无效的 URL（缺少协议或主机）: {url}")
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"云端 API URL 必须以 http(s):// 开头: {url}")
    if parsed.scheme == "http" and hostname not in _LOCAL_API_HOSTS:
        raise ValueError(f"非本地地址必须使用 HTTPS: {url}")


def validate_mysql_database_name(name: str) -> bool:
    return bool(_DB_NAME_PATTERN.match(name))


# ============ 带校验/凭据的复合 setters ============

def normalize_cloud_api_url(url: str) -> str:
    """把用户输入的服务器地址规范化：去空白/尾斜杠；裸主机名补 https://。"""
    s = (url or "").strip().rstrip("/")
    if not s:
        return s
    if "://" not in s:
        s = "https://" + s
    return s


def set_cloud_api_url(url: str) -> None:
    normalized = normalize_cloud_api_url(url)
    validate_cloud_api_url(normalized)
    update_settings(cloud_api_url=normalized)


def set_sync_mode(mode: str) -> None:
    valid = {m.value for m in SyncMode}
    if mode in valid:
        update_settings(sync_mode=mode)
    else:
        logger.warning(f"无效的同步模式: {mode}")


def set_dock_edge(edge: str) -> None:
    if edge in ("left", "right", "top", "bottom"):
        update_settings(dock_edge=edge)
    else:
        logger.warning(f"无效的停靠边缘值: {edge}")


def set_db_type(db_type: str) -> None:
    if db_type in ("sqlite", "mysql"):
        update_settings(db_type=db_type)
    else:
        logger.warning(f"无效的数据库类型: {db_type}")


def set_mysql_config(host: str, port: int, user: str, password: str, database: str) -> None:
    """批量更新 MySQL 连接(密码走 keyring)。"""
    if database and not _DB_NAME_PATTERN.match(database):
        raise ValueError(f"不安全的数据库名(仅允许字母、数字、下划线): {database}")
    update_settings(mysql=MysqlConnection(host=host, port=port, user=user, database=database))
    set_mysql_password(password)


def get_mysql_config() -> dict:
    """返回兼容旧格式的 MySQL 配置 dict(含密码,供直连使用)。"""
    s = settings().mysql
    return {
        "host": s.host,
        "port": s.port,
        "user": s.user,
        "database": s.database,
        "password": get_mysql_password(),
    }


# ============ 特殊逻辑 ============

def get_default_hotkey() -> str:
    # macOS 的 Cmd+V 与系统粘贴冲突,默认改用 Cmd+Shift+V
    if IS_MACOS:
        return "<cmd>+<shift>+v"
    return "<cmd>+v"  # pynput: Windows 为 Win 键


def get_effective_hotkey() -> str:
    """获取生效的 hotkey:用户设置 fallback 到平台默认。"""
    return settings().hotkey or get_default_hotkey()


def get_default_screenshot_hotkey() -> str:
    """截图默认热键。

    macOS 上避开系统自带的 Cmd+Shift+3/4/5，改用 Cmd+Shift+A；
    其他平台用 Ctrl+Shift+A（pynput 的 <ctrl> token）。
    """
    if IS_MACOS:
        return "<cmd>+<shift>+a"
    return "<ctrl>+<shift>+a"


def get_effective_screenshot_hotkey() -> str:
    """获取生效的截图热键:用户设置 fallback 到平台默认。"""
    return settings().screenshot_hotkey or get_default_screenshot_hotkey()


def get_effective_database_path() -> str:
    """获取实际使用的 SQLite 数据库路径(空值 fallback 到 config_dir/clipboard.db)。"""
    p = settings().database_path
    if p:
        return p
    return str(get_config_dir() / "clipboard.db")


def is_plugin_enabled(plugin_id: str) -> bool:
    return plugin_id not in settings().disabled_plugins


def set_plugin_enabled(plugin_id: str, enabled: bool) -> None:
    current = set(settings().disabled_plugins)
    if enabled:
        current.discard(plugin_id)
    else:
        current.add(plugin_id)
    update_settings(disabled_plugins=tuple(current))


def apply_profile(name: str) -> None:
    """将指定 profile 的配置应用为顶级 settings。密码字段跳过(走 keyring)。"""
    s = settings()
    profile = s.db_profiles.get(name)
    if not profile:
        return
    raw_db = profile.get("mysql_database", s.mysql.database)
    if raw_db:
        validate_mysql_database_name(str(raw_db))
    new_mysql = MysqlConnection(
        host=str(profile.get("mysql_host", s.mysql.host)),
        port=_as_int(profile.get("mysql_port"), s.mysql.port, 1, 65535),
        user=str(profile.get("mysql_user", s.mysql.user)),
        database=str(raw_db),
    )
    update_settings(
        db_type=profile.get("db_type", s.db_type),
        database_path=profile.get("database_path", s.database_path),
        mysql=new_mysql,
        active_profile=name,
    )
