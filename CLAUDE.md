# CLAUDE.md

## File Upload Notes

- `/files/upload` 单段响应若包含 `upload_headers`，客户端必须原样转发给 OSS。
- `/files/upload` 返回 `upload_mode=exists` 时表示命中同 SHA 去重，客户端不应再次直传文件。

本文件只给仓库内的 agent 使用。

## 工作约定

- 始终使用中文和用户沟通。
- 修改代码或文档时保持变更范围清晰，避免碰无关文件。
- 不回退其他 agent 或主线程已经做出的改动。
- 以代码为准，文档只写当前实现，不写推测或过期愿景。

## 当前仓库事实

- 应用入口是 `main.py`。
- 配置与密钥处理集中在 `config.py` 和 `utils/secure_store.py`。
- 核心逻辑在 `core/`，UI 在 `ui/`，内置插件在 `plugins/`，测试在 `tests/`。
- 当前内置插件是 `smart_text` 和 `ai_image_gen`；App Store 构建（`IS_APPSTORE_BUILD`）仅打包 `smart_text`。
- `PluginManager` 会加载内置插件、用户插件和冻结包同级 `plugins/` 目录；App Store 模式下只信任内置插件。
- 插件配置文件位于 `<config_dir>/plugins/<plugin_id>/config.json`。
- `settings.json`、`clipboard.db` 和 `logs/` 都在系统配置目录下的 `SharedClipboard/` 子目录中。
- 文件云同步（付费功能）由 `core/file_sync_service.py` + `core/file_repository.py` + `core/file_storage.py` 实现，付费闸在 `core/entitlement_service.py`。
- 截图（区域/全屏/窗口）由 `core/screenshot_service.py` 取景：macOS 调 `/usr/sbin/screencapture`（需要「屏幕录制」权限，`has_screen_recording_permission()` 探测），其他平台走 Qt 抓屏 + `ui/screenshot_overlay.py` 遮罩框选。截图落库复用 `ClipboardMonitor.persist_image_bytes()`，不直接写库。
- 截图热键是第二个全局热键（`settings.screenshot_hotkey`，默认 macOS `<cmd>+<shift>+a`、其他平台 `<ctrl>+<shift>+a`）；macOS 上两个热键各用一个 `MacOSGlobalHotkey` 实例，非 macOS 走 pynput 的 `GlobalHotKeys` dict。热键只在启动时注册，改了要重启。
- 本仓库只维护桌面端和移动端。云同步、账号和分享使用远程 API，桌面端接口封装在 `core/cloud/`，移动端接口封装在 `mobile/lib/data/api/`。
- 桌面端打包只收录 `sql/migrations/` 下的 SQLite 迁移，`sql/个人.sql` 供自建 MySQL 使用。
- 团队邀请的字段约定（v3.5）：客户端 `invite_space_member` body 是 `{email, role}`，后端 `space_invitations` 表永远落库；响应有 `status=added` / `status=invite_pending` 两种，都带 `invitation_url`。客户端 UI 展示并复制此链接，不再发邮件。
- 移动端是 `mobile/` 下的 Flutter 工程（包名 `com.wenrongruan.sharedclipboard.mobile`），只对接剪贴板/账号/设备接口，v1 不含任何付费/购买入口与相关文案。服务端 refresh token 单次使用，iOS 分享扩展与 Android 入口是独立进程，刷新令牌前后都要重读共享存储，否则会把主 App 踢下线（见 `mobile/lib/data/api/api_client.dart`）。
- 局域网共享与远程桌面（Windows / macOS 独立版，App Store 构建裁剪）位于 `core/lan/` + `ui/lan_screen_window.py` + `ui/lan_screen_banner.py` + `ui/settings/lan_tab.py`，使用双 TLS 1.3 连接（配对后双向证书校验）与 H.264（PyAV）视频流。
- 内容哈希 `sha256(utf8).hexdigest()[:32]` 是桌面端与移动端的去重契约，对照数据见 `mobile/test/fixtures/hash_vectors.json`，由 `scripts/gen_hash_vectors.py` 生成。

## 文档维护优先级

1. `README.md`
2. `PLUGIN_SYSTEM_DESIGN.md`
3. `RELEASE_CHECKLIST.md`
4. `mobile/README.md`

## 验证建议

- 文档改动完成后，至少检查 `git status`。
- 桌面端执行 `python -m pytest tests -q`。移动端在 `mobile/` 下执行 `flutter analyze` 和 `flutter test`。
