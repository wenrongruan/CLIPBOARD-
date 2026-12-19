"""用已验签的 PYZ 在临时 HOME 回归首次建库和旧目录隔离，不启动 UI 或读取个人钥匙串。"""

import importlib.abc
import importlib.util
import os
from pathlib import Path
import plistlib
import sqlite3
import sys
import tempfile

from PyInstaller.archive.readers import CArchiveReader


class SignedModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, executable):
        self.archive = CArchiveReader(str(executable)).open_embedded_archive("PYZ.pyz")
        self.loaded = set()

    def find_spec(self, fullname, path, target=None):
        if fullname not in self.archive.toc or not (
            fullname == "config" or fullname.split(".")[0] in ("core", "utils")
        ):
            return None
        return importlib.util.spec_from_loader(
            fullname, self, is_package=self.archive.toc[fullname][0] == 1
        )

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__file__ = module.__name__.replace(".", "/") + ".py"
        exec(self.archive.extract(module.__name__), module.__dict__)
        self.loaded.add(module.__name__)


def check(value, message):
    if not value:
        raise SystemExit(message)


def verify(app):
    contents = app.resolve() / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    check(info["SCBuildFlavor"] == "appstore", "要求使用商店构建")
    executable = contents / "MacOS" / info["CFBundleExecutable"]
    finder = SignedModules(executable)
    sys.meta_path.insert(0, finder)
    with tempfile.TemporaryDirectory(prefix="sc-home-") as temp:
        user = Path(temp)
        support = Path("Library/Application Support/SharedClipboard")
        legacy = user / support
        legacy.mkdir(parents=True)
        sentinel = b'{"sync_mode":"cloud","device_id":"old-device","clipboard_consent":"enabled"}'
        (legacy / "settings.json").write_bytes(sentinel)
        (legacy / "clipboard.db").write_bytes(b"old database")
        home = user / "Library/Containers" / info["CFBundleIdentifier"] / "Data"
        home.mkdir(parents=True)
        os.environ["HOME"] = str(home)
        os.environ.pop("APP_SANDBOX_CONTAINER_ID", None)
        sys.frozen = True
        sys.executable = str(executable)
        import config
        from core.db_factory import create_database_manager

        check(config.IS_APPSTORE_BUILD and config.IS_MACOS, "未从应用元数据识别商店构建")
        check(not (home / support).exists(), "初始目录不为空")
        initial = config.settings()
        check(
            initial.sync_mode == "local"
            and not initial.clipboard_consent
            and initial.device_id
            and initial.device_id != "old-device",
            "首次启动默认值或旧设置隔离异常",
        )
        check(
            Path(config.get_effective_database_path()) == home / support / "clipboard.db",
            "数据库路径越界",
        )
        check(config.get_files_local_dir() == home / support / "files", "云文件缓存路径越界")
        check(config.get_user_plugins_dir() == home / support / "plugins", "插件目录越界")
        config.update_settings(device_name="QA Mac")
        config.flush_settings()
        db = create_database_manager()
        db.close()
        check(
            config.SettingsStore().snapshot().device_id == initial.device_id, "重载配置后设备标识变化"
        )
        with sqlite3.connect((home / support / "clipboard.db").as_uri() + "?mode=ro", uri=True) as conn:
            for table in ("clipboard_items", "cloud_files"):
                check(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, "新库不为空")
        check({"config", "core.db_factory", "core.database"} <= finder.loaded, "未加载包内模块")
        check(
            (legacy / "settings.json").read_bytes() == sentinel
            and (legacy / "clipboard.db").read_bytes() == b"old database",
            "旧目录受到修改",
        )
        check(not list(home.rglob("auth.json")), "新容器出现明文认证文件")


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
