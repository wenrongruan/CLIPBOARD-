"""应用核心重构的回归测试：配置序列化、重复落盘、插件加载隔离、图片自写入短路。"""

import json
import threading
from dataclasses import fields

import pytest
from PySide6.QtGui import QImage

import config
from config import AppSettings, SettingsStore


# ---------- config ----------

@pytest.mark.parametrize("port, expected", [
    (3307, 3307), ("3308", 3308), (None, 3306), ("bad", 3306), (0, 3306), (70000, 3306),
])
def test_apply_profile_switches_mysql_and_rejects_bad_port(port, expected):
    profile = {"db_type": "mysql", "mysql_host": "db.example", "mysql_port": port,
               "mysql_user": "u", "mysql_database": "clips"}
    config.update_settings(db_profiles={"Default": {}, "Work": profile})

    config.apply_profile("Work")

    current = config.settings()
    assert current.active_profile == "Work"
    assert current.db_type == "mysql"
    assert (current.mysql.host, current.mysql.port, current.mysql.database) == (
        "db.example", expected, "clips")


def test_every_setting_survives_serialization():
    """新增字段只声明一次即可读写；漏掉任何一个都会在这里暴露。"""
    non_default = {bool: lambda v: not v, int: lambda v: v + 7, str: lambda v: v + "x"}
    special = {
        "mysql": config.MysqlConnection("h", 3310, "u", "d"),
        "floating_position": (3, 4),
        "lan_screen_quality": "hd",
        "db_profiles": {"Work": {"db_type": "sqlite"}},
        "disabled_plugins": ("a",),
        "excluded_source_apps": ("KeePass",),
    }
    base = AppSettings()
    changed = AppSettings(**{
        f.name: special[f.name] if f.name in special
        else non_default[type(getattr(base, f.name))](getattr(base, f.name))
        for f in fields(AppSettings)
    })
    assert all(getattr(changed, f.name) != getattr(base, f.name) for f in fields(AppSettings))

    data = json.loads(json.dumps(config._snapshot_to_dict(changed, {"_secure_x": "1"})))

    assert config._snapshot_from_dict(data) == (changed, {"_secure_x": "1"})


@pytest.mark.parametrize("dirty", ["true", 1, None, [], {}])
def test_dirty_lan_switch_values_never_enable_remote_control(dirty):
    snapshot, _ = config._snapshot_from_dict({"lan_enabled": dirty, "lan_screen": dirty})
    assert snapshot.lan_enabled is False
    assert snapshot.lan_screen is False


def test_unchanged_raw_setting_does_not_rewrite_settings_file(tmp_path):
    store = SettingsStore(tmp_path / "raw.json")
    writes = []
    original = store._write_payload
    store._write_payload = lambda path, data: writes.append(dict(data)) or original(path, data)

    def from_worker(value):
        # 非 Qt 主线程没有防抖，每次有效写入都会同步落盘
        thread = threading.Thread(target=store.set_raw, args=("_secure_token", value))
        thread.start()
        thread.join(5)
        assert not thread.is_alive()

    from_worker("")
    assert len(writes) == 1
    from_worker("")
    assert len(writes) == 1
    from_worker("b64:eA==")
    assert len(writes) == 2
    assert json.loads((tmp_path / "raw.json").read_text())["_secure_token"] == "b64:eA=="


def test_unchanged_raw_setting_still_retries_a_failed_write(tmp_path):
    store = SettingsStore(tmp_path / "raw.json")
    original = store._write_payload

    def fail(path, data):
        store._dirty = True
        return False

    def from_worker():
        thread = threading.Thread(target=store.set_raw, args=("_secure_token", ""))
        thread.start()
        thread.join(5)

    store._write_payload = fail
    from_worker()
    store._write_payload = original
    from_worker()
    assert json.loads((tmp_path / "raw.json").read_text())["_secure_token"] == ""


# ---------- 插件 ----------

_PLUGIN_SOURCE = '''
from core.plugin_api import PluginBase
class P(PluginBase):
    def get_id(self): return "zz_good"
    def get_name(self): return "good"
    def get_actions(self): return []
    def execute(self, action_id, item, progress_callback=None, cancel_check=None): pass
'''


@pytest.mark.parametrize("bad_manifest", [
    b"[]",
    b"\xff\xfe\x00",
    b'{"id": "aa_bad", "entry_point": 5}',
    b'{"id": "aa_bad", "dependencies": []}',
])
def test_malformed_plugin_does_not_block_later_plugins(tmp_path, monkeypatch, bad_manifest):
    from core.plugin_manager import PluginManager

    root = tmp_path / "extra_plugins"
    for name in ("aa_bad", "zz_good"):
        (root / name).mkdir(parents=True, mode=0o755)
    (root / "aa_bad" / "manifest.json").write_bytes(bad_manifest)
    (root / "zz_good" / "manifest.json").write_text('{"id": "zz_good"}', encoding="utf-8")
    (root / "zz_good" / "plugin.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
    monkeypatch.setattr(PluginManager, "_get_plugin_dirs", lambda self: [root])

    manager = PluginManager()
    changed = []
    manager.plugins_changed.connect(lambda: changed.append(True))
    try:
        manager.load_plugins()
        assert list(manager._plugins) == ["zz_good"]
        assert changed == [True]
    finally:
        manager.unload_all()


# ---------- 剪贴板图片 ----------

def test_own_image_write_is_not_rehashed_but_external_image_is(monkeypatch):
    from unittest.mock import MagicMock
    import core.clipboard_monitor as cm

    monkeypatch.setattr(cm, "_capture_source", lambda *args, **kwargs: ("", ""))
    monitor = cm.ClipboardMonitor(MagicMock())
    monitor.clipboard = MagicMock()
    monitor._image_executor = MagicMock()
    snapshot = AppSettings()

    own = QImage(8, 8, QImage.Format.Format_ARGB32)
    own.fill(0xFF102030)
    monitor._write_image(own)
    hashed = []
    monkeypatch.setattr(
        cm, "compute_content_hash",
        lambda data, _real=cm.compute_content_hash: hashed.append(len(data)) or _real(data),
    )

    monitor.clipboard.image.return_value = QImage(own)
    monitor._handle_image(snapshot)
    assert hashed == []
    monitor._image_executor.submit.assert_not_called()

    # 系统重新编码后的同一张图：cacheKey 变了，靠完整哈希仍能识别，不重复入库
    monitor.clipboard.image.return_value = own.copy()
    monitor._handle_image(snapshot)
    assert hashed
    monitor._image_executor.submit.assert_not_called()

    external = own.copy()
    external.setPixel(0, 0, 0xFFFFFFFF)
    monitor.clipboard.image.return_value = external
    monitor._handle_image(snapshot)
    monitor._image_executor.submit.assert_called_once()
