# SharedClipboard 共享剪贴板

桌面端在本地记录复制过的文本和图片。用全局热键或托盘菜单打开历史，搜索并点击条目即可复制回剪贴板。默认使用 SQLite，无需登录即可使用。

本仓库包含 Windows、macOS、Linux 桌面客户端和 iOS、Android 移动客户端。云同步、账号、团队空间和分享链接通过远程 API 提供，运行客户端无需在本机部署服务端。

## 启动桌面端

使用 Python 3.11 或更高版本，在仓库根目录运行以下命令。

```bash
python -m pip install -r requirements.txt
python main.py
```

- 支持收藏、标签、来源应用筛选、边缘停靠和结构化搜索。
- 从托盘菜单选择区域、全屏或窗口截图。截图会进入历史，默认同时复制到剪贴板。
- 可在设置中启用云同步或配置个人 MySQL 数据库。请为客户端使用独立的数据库。
- 内置插件包括 `smart_text` 和 `ai_image_gen`。后者需另行配置外部工具。Mac App Store 版本仅包含 `smart_text`。详见[插件系统](PLUGIN_SYSTEM_DESIGN.md)。

## 项目结构

| 路径 | 用途 |
| --- | --- |
| `main.py`、`config.py` | 启动、托盘、热键和设置 |
| `core/` | 剪贴板监听、截图、存储、搜索、同步和云端 API 客户端 |
| `ui/`、`i18n_strings/` | 桌面界面与多语言文案 |
| `plugins/` | 内置插件 |
| `sql/migrations/`、`sql/个人.sql` | SQLite 迁移脚本与个人 MySQL 建表脚本 |
| `tests/` | 桌面端自动化测试 |
| `mobile/` | Flutter 移动端及其测试 |

## 桌面端数据

| 系统 | 默认数据目录 |
| --- | --- |
| Windows | `%APPDATA%\SharedClipboard\` |
| macOS | `~/Library/Application Support/SharedClipboard/` |
| Linux | `~/.config/SharedClipboard/` |

配置保存在 `settings.json`，默认历史库为 `clipboard.db`，用户插件位于 `plugins/`。密钥和令牌优先通过系统密钥环保存。

## 移动端

[Flutter 客户端](mobile/README.md)支持登录、浏览和搜索云端历史、复制文本和验证码、收藏、删除及设备管理。移动端不在后台持续监听剪贴板。

两端用相同的内容哈希去重。修改 `utils/hash_utils.py` 后，运行 `python scripts/gen_hash_vectors.py` 更新共享测试数据，再执行两端测试。

## 测试与打包

```bash
python -m pip install pytest
python -m pytest tests -q
```

桌面端测试默认隔离用户配置并禁用真实网络。真实 MySQL 集成测试需要单独配置测试库。

| 目标平台 | 构建方式 |
| --- | --- |
| Windows 10/11 | 运行 `build_windows.bat`，生成 `dist\SharedClipboard.exe` |
| macOS | 运行 `./build_mac.sh`，生成 `dist/共享剪贴板.app` |
| Mac App Store | 运行 `./build_appstore.sh` |
| Linux | 通过 [GitHub Actions](.github/workflows/build-macos.yml) 构建 AppImage |

打包时仅包含 `sql/migrations/` 下的数据库迁移脚本。发布前请核对[发布检查清单](RELEASE_CHECKLIST.md)。
