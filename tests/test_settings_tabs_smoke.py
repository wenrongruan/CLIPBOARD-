"""Phase 5: ui/settings 拆分冒烟测试。

不验证业务逻辑，只验证：
1. SettingsDialog 在 AppContext 注入下能正常构造。
2. 每个 Tab 都能单独构造（保证模块加载、依赖、layout 不出错）。
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """与 tests/test_app_context.py 相同的 config 重定向方式。"""
    import config

    def _fake_dir() -> Path:
        return tmp_path

    def _fake_file() -> Path:
        return tmp_path / "settings.json"

    def _fake_plugins_dir() -> Path:
        p = tmp_path / "plugins"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _fake_files_dir() -> Path:
        p = tmp_path / "files"
        p.mkdir(parents=True, exist_ok=True)
        return p

    monkeypatch.setattr(config, "get_config_dir", _fake_dir)
    monkeypatch.setattr(config, "get_config_file", _fake_file)
    monkeypatch.setattr(config, "get_user_plugins_dir", _fake_plugins_dir)
    monkeypatch.setattr(config, "get_files_local_dir", _fake_files_dir)

    store = config.get_store()
    store._path = None
    store._snapshot = None
    store._extras = {}
    store._dirty = False

    from core.app_context import AppContext

    AppContext._instance = None
    c = AppContext.bootstrap()
    yield c
    c.shutdown()
    AppContext._instance = None


def test_settings_dialog_constructs(qapp, ctx):
    from ui.settings import SettingsDialog
    dlg = SettingsDialog(ctx=ctx, auto_load_store=False)
    assert dlg is not None
    dlg.close()


def test_settings_dialog_shim_works(qapp, ctx):
    """旧路径 from ui.settings_dialog 必须仍可用，且是同一个类。"""
    from ui.settings import SettingsDialog as NewDialog
    from ui.settings_dialog import SettingsDialog as ShimDialog
    assert NewDialog is ShimDialog


def test_each_tab_constructs(qapp, ctx):
    from ui.settings.about_tab import AboutTab
    from ui.settings.cloud_tab import CloudTab
    from ui.settings.database_tab import DatabaseTab
    from ui.settings.filter_tab import FilterTab
    from ui.settings.general_tab import GeneralTab
    from ui.settings.plugins_tab import PluginsTab
    from ui.settings.team_tab import TeamTab

    for cls in (GeneralTab, DatabaseTab, FilterTab, CloudTab, TeamTab, AboutTab):
        w = cls(ctx=ctx)
        assert w is not None
        w.close()

    w = PluginsTab(ctx=ctx, auto_load_store=False)
    assert w is not None
    w.close()


def test_show_settings_dialog_full_chain_propagates_cloud_api(qapp, ctx):
    """端到端复现 user-reported "未登录" bug 的完整链路：

    main_window 上有 cloud_api/ctx → show_settings_dialog 调 SettingsDialog →
    SettingsDialog 把 cloud_api 转发给 TeamTab → 点邀请时 _resolve_cloud_api
    应该能拿到 cloud_api, 而不是 None。
    """
    from PySide6.QtWidgets import QWidget
    from ui.main_window_helpers import show_settings_dialog
    from ui.settings.team_tab import TeamTab

    # 用 Mock 让 cloud_tab._build_ui 读 is_authenticated 时不炸。
    # 比 object() 实用：is_authenticated=False 走"未登录视图"分支不发网络请求。
    from unittest.mock import Mock
    sentinel_cloud_api = Mock(name="cloud_api", is_authenticated=False)
    ctx.cloud_api = sentinel_cloud_api

    # show_settings_dialog 把 window 当作 QDialog 的 parent，Qt 要求是 QWidget。
    # 用 QWidget 子类挂上 main_window 暴露给 helper 的字段。
    class _FakeMainWindow(QWidget):
        pass

    fake_window = _FakeMainWindow()
    fake_window.cloud_api = sentinel_cloud_api
    fake_window.plugin_manager = None
    fake_window.space_service = ctx.space_service
    fake_window.entitlement_service = ctx.entitlement_service
    fake_window.ctx = ctx
    fake_window.cloud_controller = Mock(name="cloud_controller")

    captured: dict = {}
    original_exec = None
    try:
        from ui.settings.settings_dialog import SettingsDialog
        original_exec = SettingsDialog.exec

        def fake_exec(self):
            captured["dialog"] = self
            return 0  # Rejected, 跳过 _on_accept 落盘逻辑

        SettingsDialog.exec = fake_exec
        show_settings_dialog(fake_window)
    finally:
        if original_exec is not None:
            SettingsDialog.exec = original_exec
        ctx.cloud_api = None
        fake_window.deleteLater()

    dlg = captured.get("dialog")
    assert dlg is not None, "fake_exec 没被调到, show_settings_dialog 没构造 SettingsDialog"
    team_tab = dlg.team_tab
    assert isinstance(team_tab, TeamTab)
    # 关键断言：链路应该把 cloud_api 一路送到 TeamTab
    assert team_tab._resolve_cloud_api() is sentinel_cloud_api, (
        f"cloud_api 没穿到 TeamTab：tab._cloud_api={team_tab._cloud_api!r}, "
        f"tab.ctx={team_tab.ctx!r}"
    )
    dlg.close()


def test_team_tab_resolves_cloud_api_lazily(qapp, ctx):
    """复现并验证修复：team_tab 构造时 ctx.cloud_api 为 None，
    用户随后在云端 tab 登录把 client 写回 ctx 后，团队 tab 仍能拿到。

    Why: 之前 team_tab 在 __init__ 里把 ctx.cloud_api 缓存到 self._cloud_api，
    构造时 ctx 还没 cloud_api 就永久卡在 None，邀请按钮一直误报"未登录"。
    """
    from ui.settings.team_tab import TeamTab

    # 模拟"未登录"场景：手动把 ctx.cloud_api 清空
    # （test_settings_tabs_smoke 的 ctx fixture 不像 test_app_context 那样
    # monkeypatch 了 keyring，开发机有真实 token 时 bootstrap 会装配 cloud_api）
    original_cloud_api = ctx.cloud_api
    ctx.cloud_api = None
    tab = TeamTab(ctx=ctx)
    try:
        assert tab._resolve_cloud_api() is None

        # 模拟"用户在云端 tab 登录"——把一个假 client 写回 ctx
        sentinel = object()
        ctx.cloud_api = sentinel
        assert tab._resolve_cloud_api() is sentinel
    finally:
        tab.close()
        ctx.cloud_api = original_cloud_api


# ---- 团队 tab 会员档位响应性回归测试 ----


class _StubEntitlement(QObject):
    """EntitlementService 的最小测试替身：只实现 team_tab 依赖的契约。"""

    entitlement_changed = Signal(object)

    def __init__(self, plan):
        super().__init__()
        from types import SimpleNamespace
        self._ent = SimpleNamespace(plan=plan)
        self.refresh_calls = 0

    def current(self):
        return self._ent

    def set_cloud_api(self, _cloud_api):
        pass

    def refresh_async(self):
        self.refresh_calls += 1

    def emit_plan(self, plan):
        """模拟一次后台档位刷新完成、档位发生变化。"""
        from types import SimpleNamespace
        self._ent = SimpleNamespace(plan=plan)
        self.entitlement_changed.emit(self._ent)


def test_team_tab_rerenders_when_entitlement_upgrades(qapp):
    """复现 user-reported bug：用户在设置对话框内登录后，团队 tab 仍卡在
    "升级到 Team 档位"界面。

    根因：team_tab 构造时读一次档位就定型，不监听 entitlement_changed。
    修复后：档位刷新到 super/team/ultimate 时，团队 tab 应自动重渲染为可用。
    """
    from core.entitlement_service import Plan
    from ui.settings.team_tab import TeamTab

    svc = _StubEntitlement(Plan.FREE)
    tab = TeamTab(entitlement_service=svc, space_service=None, cloud_api=None)
    try:
        # 登录前：free 档 → 显示升级提示，团队功能不可用
        assert tab._team_enabled is False

        # 模拟登录后档位刷新到 super（后端对该账号的真实返回值）
        svc.emit_plan(Plan.SUPER)

        # 团队 tab 应已重渲染为可用，而不是继续卡在升级界面
        assert tab._team_enabled is True
    finally:
        tab.close()


def test_team_tab_set_cloud_api_triggers_entitlement_refresh(qapp):
    """复现 user-reported bug 的一半：在设置对话框内登录后，没有人触发
    entitlement 刷新，团队 tab 永远等不到真实档位。

    修复后：team_tab.set_cloud_api 收到已认证的 cloud_api 时，应触发一次
    后台档位刷新。
    """
    from types import SimpleNamespace
    from core.entitlement_service import Plan
    from ui.settings.team_tab import TeamTab

    svc = _StubEntitlement(Plan.FREE)
    tab = TeamTab(entitlement_service=svc, space_service=None, cloud_api=None)
    try:
        # 构造时 cloud_api 为 None（未登录），不应刷新
        assert svc.refresh_calls == 0

        # 模拟用户在云端 tab 登录成功，SettingsDialog 把 client 转给团队 tab
        tab.set_cloud_api(SimpleNamespace(is_authenticated=True))

        assert svc.refresh_calls == 1
    finally:
        tab.close()


def test_team_tab_refreshes_entitlement_on_open_when_logged_in(qapp):
    """复现 user-reported bug 的另一半，也是用户实际命中的场景：用户在已登录
    状态下打开设置 → 团队 tab，而本地 entitlement 缓存是过期的 free（例如
    登录前写入的兜底值）。

    此时没有"登录事件"，set_cloud_api 不会被调用。团队 tab 若不在构造时
    主动刷新，就会一直停留在过期档位，显示"升级到 Team 档位"。
    修复后：team_tab 构造时若已带有已认证的 cloud_api，应触发一次后台刷新。
    """
    from types import SimpleNamespace
    from core.entitlement_service import Plan
    from ui.settings.team_tab import TeamTab

    svc = _StubEntitlement(Plan.FREE)
    authed = SimpleNamespace(is_authenticated=True)
    tab = TeamTab(entitlement_service=svc, space_service=None, cloud_api=authed)
    try:
        assert svc.refresh_calls == 1
    finally:
        tab.close()


class _StubCloudCreatesSpace:
    """cloud_api 替身：模拟后端 POST /api/v1/spaces 的真实返回结构。"""

    def __init__(self):
        self.create_calls = []

    def create_space(self, name, type_):
        self.create_calls.append((name, type_))
        # 后端 SpaceController::createSpace 真实返回：{success, space:{...}}
        return {"success": True, "space": {
            "id": "backend-space-1", "name": name, "type": type_,
            "owner_user_id": "u1", "role": "owner",
            "created_at": 111, "updated_at": 111,
        }}


class _StubSpaceService:
    def __init__(self):
        self.upserts = []
        self.local_creates = []

    def upsert_from_remote(self, d):
        self.upserts.append(d)

    def create_space(self, name, type_="personal", owner_user_id=""):
        self.local_creates.append((name, type_))

    def list_spaces(self):
        return []


def test_team_tab_create_space_registers_on_backend(qapp):
    """复现 user-reported bug：新建团队空间只写了本地库，后端不知情，
    邀请成员时后端找不到空间 → 404。

    修复后：_create_team_space 先调 cloud_api.create_space 在后端建空间，
    再把后端返回的空间（含后端 id）落本地；不再走纯本地的
    space_service.create_space。
    """
    from core.entitlement_service import Plan
    from ui.settings.team_tab import TeamTab

    cloud = _StubCloudCreatesSpace()
    spaces = _StubSpaceService()
    tab = TeamTab(entitlement_service=_StubEntitlement(Plan.TEAM),
                  space_service=spaces, cloud_api=cloud)
    try:
        tab._create_team_space(cloud, "我的团队")

        # 必须在后端建空间（type=team）
        assert cloud.create_calls == [("我的团队", "team")]
        # 后端返回的空间（带后端 id）落本地
        assert len(spaces.upserts) == 1
        assert spaces.upserts[0]["id"] == "backend-space-1"
        # 不再走纯本地建空间（那是 404 的根源）
        assert spaces.local_creates == []
    finally:
        tab.close()


def test_excluded_apps_saved_from_filter_tab(qapp, ctx, monkeypatch):
    from unittest.mock import Mock
    from PySide6.QtWidgets import QWidget, QDialog
    from ui.main_window_helpers import show_settings_dialog
    from ui.settings import SettingsDialog
    import config
    window = QWidget()
    window.ctx = ctx
    window.cloud_api = window.plugin_manager = window.space_service = None
    window.entitlement_service = None
    window.cloud_controller = Mock()
    def edit(dialog):
        dialog.filter_tab.excluded_apps_edit.setText(" KeePass, 1Password， keepass, ,银行 ")
        return QDialog.Accepted
    monkeypatch.setattr(SettingsDialog, "exec", edit)
    show_settings_dialog(window, "filter")
    config.flush_settings()
    assert config.SettingsStore(config.get_config_file()).snapshot().excluded_source_apps == (
        "KeePass", "1Password", "银行")
    window.deleteLater()
