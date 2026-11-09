# SharedClipboard

> 复制过的东西，再也不用找第二遍。

本地优先，可选同步；安静常驻，需要时出现。跨平台剪贴板历史管理器，面向 Windows、macOS 和 Linux。

## 主路径

复制 → 自动记录 → 热键唤出 → 搜索/点击 → 复制回去。

## 能力分层

第一层（默认开启，主路径必需）：

- 文本与图片历史、搜索、收藏。
- 边缘停靠、系统托盘、全局热键。
- 本地 SQLite 存储。
- 截图：区域 / 全屏 / 窗口三种取景，热键或托盘菜单触发，结果直接进历史并复制到剪贴板。

第二层（按需启用）：

- 云同步与多设备记录（可选登录）。
- 文件原始字节同步（付费增强）。
- 标签、来源 App、结构化检索。
- MySQL 自建后端。

第三层（高级模式 / 按场景出现）：

- 团队空间、共享片段库、分享链接。
- 插件系统：内置 `smart_text` 与 `ai_image_gen`，支持云端插件商店。

## 当前项目结构
- `main.py`：应用入口，初始化托盘、剪贴板监听、同步服务和插件管理器。
- `config.py`：配置中心，负责 `settings.json`、数据目录、密钥存储和同步模式。
- `core/`：数据库、仓库、模型、同步、云端 API、插件系统；截图取景在 `core/screenshot_service.py`（macOS 调系统 `screencapture`，其他平台走 Qt 抓屏 + `ui/screenshot_overlay.py` 的框选遮罩）。
- `ui/`：主窗口、设置页、插件配置页和云端登录界面。
- `plugins/`：内置插件和第三方插件目录。
- `tests/`：当前自动化测试。

## 快速开始
```bash
pip install -r requirements.txt
python main.py
```

## Windows `.exe` 打包

请在 Windows 10/11 上、项目根目录中运行 `build_windows.bat`（双击或在命令提示符执行均可）。脚本会创建独立的 `.venv_windows` 环境，安装依赖，并生成单文件程序：

```text
dist\SharedClipboard.exe
```

需要 Python 3.11+；macOS 和 Linux 不能原生构建可运行的 Windows `.exe`，应在 Windows 主机或 Windows CI 中执行该脚本。

## 依赖
- Python 3.11+
- PySide6
- Pillow
- pynput
- PyMySQL
- httpx
- keyring

## 配置与数据位置
应用会把运行数据放到系统配置目录下的 `SharedClipboard` 子目录中：
- Windows: `%APPDATA%\SharedClipboard\`
- macOS: `~/Library/Application Support/SharedClipboard/`
- Linux: `~/.config/SharedClipboard/`

常见文件和目录包括：
- `settings.json`：应用配置。
- `clipboard.db`：默认 SQLite 数据库。
- `plugins/`：用户安装插件。
- `logs/`：插件和应用日志。

密钥和令牌优先保存在系统 `keyring` 中。若系统后端不可用，应用会降级并在启动时提示。

## 插件系统
设置页的「插件」标签可查看已安装插件、启用或禁用插件、打开用户插件目录、查看插件日志，并从云端插件商店安装插件。

插件加载顺序由代码决定：
- 内置插件目录：仓库根目录下的 `plugins/`
- 用户插件目录：`<config_dir>/plugins/`
- 冻结包运行时的可执行文件同级 `plugins/`

## 移动端（开发中）

`mobile/` 是 iOS + Android 的 Flutter 工程，复用同一套 `https://www.jlike.com/api/v1` 后端。手机系统不允许后台持续监听剪贴板，所以手机端定位为「云端历史的伴侣」，不做桌面端那种全自动记录。

已实现：邮箱注册/登录/退出、历史列表（分页、服务端搜索）、点击/右滑复制、收藏、删除、验证码识别与一键复制、设备管理。令牌刷新语义对齐桌面端 `core/cloud/http.py`（单飞刷新、仅 GET 在 401 后重放、多进程共用令牌时不误登出）。

尚未实现：图片缩略图与复制、本地缓存与增量同步、iOS 分享扩展、Android 文字选择工具栏/快捷设置磁贴、iOS 键盘扩展、推送，以及账号删除（后端暂无该接口，App Store 上架前必须补）。

```bash
cd mobile
flutter analyze && flutter test        # 静态分析 + 全部测试
flutter build apk --debug              # Android 调试包（iOS 需要完整 Xcode）
```

桌面端与移动端的内容哈希必须一致（服务端按 `content_hash` 去重）。对照数据由 `scripts/gen_hash_vectors.py` 生成到 `mobile/test/fixtures/hash_vectors.json`，改动 `utils/hash_utils.py` 后需重新生成；`tests/test_hash_vectors.py` 会在数据过期时失败。

## 测试
```bash
pytest -q
```

当前仓库测试结果：`最新测试通过数请参考 CI`

## 发布收口文档

- `PRODUCT_V1.md`：v1.0 产品边界与默认/可选能力分层。
- `RELEASE_CHECKLIST.md`：发布前自动化测试、手测、降级和打包检查。
- `RISK_REGISTER.md`：P0/P1/P2 发布风险台账。

## 说明
- 主窗口采用边缘停靠和托盘模式运行。
- 复制历史既支持本地 SQLite，也支持 MySQL 和云端同步。
- `REPLACE` 类插件操作会更新现有条目的内容，仓库层会清理被替换掉的另一种 payload，避免残留脏数据。
