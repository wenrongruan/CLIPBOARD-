"""
AI 图片生成插件
启动外部 chat_image_gen 应用，文字内容作为提示词，图片内容作为附件
"""

import atexit
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

from core.plugin_api import PluginBase, PluginAction, PluginResult, PluginResultAction
from core.models import ContentType, TextClipboardItem, ImageClipboardItem


# chat_image_gen 定位顺序：
#   1. 环境变量 CHAT_IMAGE_GEN_DIR（用户/管理员显式覆盖）
#   2. 应用配置目录下 plugin 专属 config.json (由 UI 设置)
#   3. 插件 config.json 指定目录（用户显式配置，见下）
# Why 不再自动探测仓库相邻目录：repo_root.parent / "chat_image_gen" 这类路径
# 不属于本应用，开发机上任何用户级进程都能往那里投放 chat_image_gen.py 劫持执行。
# 现在只信任两条来源：用户显式设置的环境变量 / 插件配置文件。
def _candidate_dirs():
    env = os.environ.get("CHAT_IMAGE_GEN_DIR")
    if env:
        yield Path(env)

    # 插件配置。两个位置都读：
    #   1. <config_dir>/plugins/ai_image_gen/config.json —— PluginManager 的标准位置
    #      （旧实现只读下面的扁平文件，UI 保存的配置插件永远读不到）
    #   2. <config_dir>/plugins/ai_image_gen.json —— 历史扁平位置，向后兼容
    import json
    try:
        from config import get_config_dir
        for cfg_path in (
            Path(get_config_dir()) / "plugins" / "ai_image_gen" / "config.json",
            Path(get_config_dir()) / "plugins" / "ai_image_gen.json",
        ):
            if cfg_path.exists():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                custom = data.get("chat_image_gen_dir")
                if custom:
                    yield Path(custom)
    except Exception:
        logger.debug("读取 ai_image_gen 插件配置失败", exc_info=True)


def _locate_chat_image_gen():
    """返回 (目录, 入口脚本)；定位失败返回 (None, None)。"""
    for cand in _candidate_dirs():
        try:
            script = cand / "chat_image_gen.py"
            if script.exists():
                return cand, script
        except OSError:
            continue
    return None, None


_PENDING_TEMP_LOCK = threading.Lock()
_PENDING_TEMP_FILES: set[str] = set()


def _cleanup_all_pending_temp_files() -> None:
    with _PENDING_TEMP_LOCK:
        paths = list(_PENDING_TEMP_FILES)
        _PENDING_TEMP_FILES.clear()
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


atexit.register(_cleanup_all_pending_temp_files)


def _schedule_temp_cleanup(paths: list[str], delay_seconds: int = 60) -> None:
    """启动 daemon 线程，在 delay 后删除临时文件，并在进程退出时通过 atexit 兜底清理。"""
    if not paths:
        return
    with _PENDING_TEMP_LOCK:
        _PENDING_TEMP_FILES.update(paths)

    def _cleanup() -> None:
        time.sleep(delay_seconds)
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass
            with _PENDING_TEMP_LOCK:
                _PENDING_TEMP_FILES.discard(path)

    threading.Thread(target=_cleanup, daemon=True, name="ai_temp_cleanup").start()


def _reap_process_async(proc: subprocess.Popen) -> None:
    """后台回收子进程退出状态，避免 POSIX 上产生僵尸进程。"""
    def _wait() -> None:
        try:
            proc.wait()
        except Exception:
            pass

    threading.Thread(target=_wait, daemon=True, name="ai_image_gen_reaper").start()


def _get_temp_dir() -> str:
    """返回本插件写临时文件使用的目录。
    Why: Windows 下系统 %TEMP%（通常 C:\\Users\\...\\AppData\\Local\\Temp）对同
    机本用户所有进程可读；落在这里的剪贴板副本可能被同账户其他进程枚举读取。
    改用应用私有目录 %LOCALAPPDATA%\\SharedClipboard\\Temp，由 Windows NTFS
    默认 ACL 仅授权当前用户与 SYSTEM。非 Windows 平台保持 tempfile 默认行为
    （后续仍显式 chmod 0600 保证私密）。
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        priv_dir = os.path.join(base, "SharedClipboard", "Temp")
        try:
            os.makedirs(priv_dir, exist_ok=True)
        except OSError:
            return tempfile.gettempdir()
        return priv_dir
    return tempfile.gettempdir()


def _find_python() -> str:
    """找到系统 Python 解释器路径（兼容 PyInstaller 打包环境）"""
    # 非打包环境直接用 sys.executable
    if not getattr(sys, 'frozen', False):
        return sys.executable
    # 打包环境：从 PATH 中找 python
    python = shutil.which("python") or shutil.which("python3")
    if python:
        return python
    # 兜底：按平台给出常见安装路径
    import platform
    system = platform.system()
    if system == "Darwin":
        candidates = [
            "/opt/homebrew/bin/python3",
            "/opt/homebrew/bin/python3.12",
            "/opt/homebrew/bin/python3.11",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ]
    elif system == "Linux":
        candidates = ["/usr/bin/python3"]
    else:
        candidates = [
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python313\python.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312\python.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python311\python.exe"),
        ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return "python"


class AIImageGenPlugin(PluginBase):

    def get_id(self):
        return "ai_image_gen"

    def get_name(self):
        return "AI 图片生成"

    def get_description(self):
        return "打开 AI 图片生成工具，文字作为提示词，图片作为附件"

    def get_actions(self):
        return [
            PluginAction(
                action_id="open_app",
                label="AI 生图",
                icon="🎨",
                supported_types=[ContentType.TEXT, ContentType.IMAGE],
            ),
        ]

    def execute(self, action_id, item, progress_callback=None, cancel_check=None):
        from config import IS_APPSTORE_BUILD
        if IS_APPSTORE_BUILD:
            return PluginResult(success=False, error_message="App Store 沙盒版本不支持启动外部脚本工具")
        if action_id == "open_app":
            return self._open_app(item, progress_callback)
        return PluginResult(success=False, error_message="未知操作")

    def _open_app(self, item, progress_callback):
        """启动 chat_image_gen 应用"""
        chat_dir, chat_script = _locate_chat_image_gen()
        if chat_script is None:
            return PluginResult(
                success=False,
                error_message=(
                    "找不到 AI 图片工具（chat_image_gen）。"
                    "请设置环境变量 CHAT_IMAGE_GEN_DIR，或在插件设置中配置 chat_image_gen_dir"
                    "（配置文件：plugins/ai_image_gen/config.json）。"
                ),
            )

        if progress_callback:
            progress_callback(50, "正在启动 AI 图片工具...")

        # 构建启动参数
        python = _find_python()
        cmd = [python, str(chat_script)]

        # 通过 auth.json 传递登录态，避免 token 出现在命令行中被同机进程窥探
        child_env = os.environ.copy()
        cloud_client = self.get_cloud_client()
        if cloud_client:
            base_url = getattr(cloud_client, "base_url", None)
            if base_url:
                cmd += ["--cloud-url", base_url]
            auth_path = Path.home() / ".shared_clipboard" / "auth.json"
            if auth_path.exists():
                child_env["SHARED_CLIPBOARD_AUTH_FILE"] = str(auth_path)
                logger.info("使用 auth.json 传递登录态: %s", auth_path)
            else:
                logger.warning("未找到 auth.json，子进程可能无法识别登录态: %s", auth_path)

        temp_files = []
        temp_dir = _get_temp_dir()  # Windows 下走 %LOCALAPPDATA% 私有子目录
        try:
            if isinstance(item, TextClipboardItem) and item.text_content:
                # 文字内容 → 写入临时文件后以 --init-prompt-file 传递。
                # Why: 直接 --init-prompt <text> 会使剪贴板内容（可能含密码、token）
                # 出现在同机可枚举的进程参数列表中。
                tf = tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", prefix="clipboard_prompt_",
                    encoding="utf-8", delete=False, dir=temp_dir,
                )
                tf.write(item.text_content)
                tf.close()
                temp_files.append(tf.name)
                try:
                    if os.name == "posix":
                        os.chmod(tf.name, 0o600)
                except OSError:
                    pass
                cmd += ["--init-prompt-file", tf.name]

            elif isinstance(item, ImageClipboardItem) and item.image_data:
                # 图片内容 → 保存临时文件，作为附件
                temp_file = tempfile.NamedTemporaryFile(
                    suffix=".png", prefix="clipboard_img_", delete=False,
                    dir=temp_dir,
                )
                temp_file.write(item.image_data)
                temp_file.close()
                temp_files.append(temp_file.name)
                try:
                    if os.name == "posix":
                        os.chmod(temp_file.name, 0o600)
                except OSError:
                    pass
                cmd += ["--init-image", temp_file.name]

            else:
                return PluginResult(success=False, error_message="无可用内容")

            # 启动外部进程（不等待，但在后台线程回收退出状态避免僵尸进程）
            proc = subprocess.Popen(
                cmd,
                cwd=str(chat_dir),
                env=child_env,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
            )
            _reap_process_async(proc)

            # 子进程已开始读取临时文件；延迟清理 + atexit 兜底防止残留隐私数据
            _schedule_temp_cleanup(list(temp_files))

            # Why: action=NONE 表示不触碰剪贴板/UI，text_content 不会被消费；
            # 传提示串会让调用方误以为应当回填剪贴板，导致语义不一致。
            return PluginResult(
                success=True,
                action=PluginResultAction.NONE,
                text_content="",
            )

        except Exception as e:
            for path in temp_files:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            return PluginResult(success=False, error_message=f"启动失败: {e}")
