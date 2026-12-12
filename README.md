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

## 局域网共享键鼠和剪贴板

适用于 Windows 和 macOS 独立安装版，两台电脑可以是相同或不同系统。两端运行新版客户端并接入互通的局域网，无需账号、MySQL 或互联网。默认关闭。

1. 在两台电脑上打开「设置 → 局域网共享」，选择一台做「主控电脑」，另一台做「接收电脑」。勾选需要的功能后启用共享。本页设置立即生效。
2. 接收端点击「允许配对 90 秒」。主控端选择发现的设备或输入接收端显示的私有 IPv4，再点「配对」。仅在两台电脑显示相同六位码时，分别确认。
3. 在主控端拖动「对方」屏幕或选择方位。将鼠标移过对应边缘，键盘就会跟随鼠标。沿原路移回来，或按 **Ctrl + Alt + Space** 切换。Mac 的 Alt 对应 Option。紧急返回用 **Ctrl + Alt + Esc**。在接收电脑直接按键或点击鼠标也能结束控制。
4. 托盘菜单可以暂停、恢复或关闭共享。下次启动时，启用自动重连的已配对设备会重新验证身份。需更换设备或重建身份时，先在原配对双方「取消信任」。

- Mac 需允许本地网络访问，键鼠共享还需「隐私与安全性」中的辅助功能和输入监控权限。授权或解锁后可点击「重新连接」。Windows 请在受信任的专用网络允许本应用通过防火墙。接收端使用 TCP 46783，自动发现使用 mDNS。若路由器隔离客户端，手动 IP 也无法连接。
- 仅在连接期间双向发送新复制的纯文本和图片，包含从历史重新复制的条目。不会补发历史、传输文件或自动将收到的内容上传云端。两端的内容开关、过滤与存储限制均有效。单条传输上限为 16 MiB，图片最多 2400 万像素。
- 只与可信设备配对。共享内容可能包含密码或验证码，请在复制敏感内容前暂停共享。「设置 → 过滤与存储 → 排除来源应用」支持填写应用名、进程名或 Bundle ID 关键词，用逗号分隔，点击确定保存。过滤按检测到的前台应用匹配，后台复制时可能无法识别真实来源。
- 传输期间，点击其他位置、切换输入目标或重新复制会取消等待中的粘贴。若内容被过滤或同步失败，请重新复制允许共享的内容后再粘贴。取消信任后若出现保存错误，请在重启前检查配置目录写入权限并点「重试保存」。
- 键鼠只在切到接收端后转发。普通桌面应用支持常用组合键，输入法使用接收端配置。系统锁屏、Windows 安全桌面和高权限窗口不在控制范围内。
- 传输使用两条 TLS 1.3 连接，配对后双向校验证书。私钥保存在系统钥匙串或凭据管理器。可用 `python -m pytest tests/test_lan.py --allow-network -q` 运行本机回环测试。该测试使用临时证书，关闭真实设备发现和系统输入。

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
