#!/bin/bash
# =============================================================================
# SharedClipboard — Mac App Store 构建脚本
# =============================================================================
#
# 使用前请先设置以下变量：
#
#   TEAM_ID         Apple Developer Team ID（在 developer.apple.com 查看）
#   APPLE_ID        Apple ID 邮箱（用于上传）
#   APP_PASSWORD    App 专用密码（在 appleid.apple.com 生成）
#
# 用法:
#   chmod +x build_appstore.sh
#   ./build_appstore.sh
#
# 前提条件：
#   - macOS 12+
#   - Xcode Command Line Tools: xcode-select --install
#   - Python 3.11+（推荐通过 Homebrew 安装）
#   - 已安装 Mac App Store 发布证书：
#       "3rd Party Mac Developer Application: <名字> (<TEAM_ID>)"
#       "3rd Party Mac Developer Installer: <名字> (<TEAM_ID>)"
# =============================================================================

set -euo pipefail  # 任何命令失败、未定义变量或管道失败立即退出

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# 支持从本地被 .gitignore 忽略的 .env.release 加载签名标识，避免把个人凭据写入仓库
if [ -f "$SCRIPT_DIR/.env.release" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/.env.release"
fi

# ─── 签名配置（通过环境变量或 .env.release 提供） ───────────────────────────────
TEAM_ID="${TEAM_ID:-YOUR_TEAM_ID}"
# ──────────────────────────────────────────────────────────────────────────────

APP_NAME="共享剪贴板"
BUNDLE_ID="${BUNDLE_ID:-com.wenrongruan.sharedclipboard}"
APP_SIGN_CERT="${APP_SIGN_CERT:-3rd Party Mac Developer Application: (${TEAM_ID})}"
PKG_SIGN_CERT="${PKG_SIGN_CERT:-3rd Party Mac Developer Installer: (${TEAM_ID})}"

APP_BUNDLE="dist/${APP_NAME}.app"
PKG_OUTPUT="SharedClipboard_appstore.pkg"
ENTITLEMENTS="Entitlements.plist"   # MAS 沙盒版 entitlements（DevID 版请用 Entitlements.devid.plist）
VENV_DIR=".venv_appstore"

# 目标架构：默认 universal2；若本地 venv/wheels 非 universal2 将失败，
# 可用 TARGET_ARCH=x86_64 覆盖。建议用 python.org 官方 universal2 installer 或
# pip install --platform macosx_11_0_universal2 --only-binary=:all: 获取 fat wheels。
TARGET_ARCH="${TARGET_ARCH:-universal2}"

# Build 号优先读环境变量 BUILD_NUMBER，否则用时间戳
BUILD_NUM="${BUILD_NUMBER:-$(date +%Y%m%d%H%M)}"
PROFILE_HELPER="$SCRIPT_DIR/scripts/find_appstore_profile.py"
APPSTORE_PROFILE_PATH="${APPSTORE_PROFILE_PATH:-}"
APPSTORE_PROFILE_DIR="${APPSTORE_PROFILE_DIR:-}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
step() { echo -e "\n${GREEN}[$1/7]${NC} $2"; }
warn() { echo -e "${YELLOW}警告: $*${NC}"; }
fail() { echo -e "${RED}错误: $*${NC}"; exit 1; }

# ─── [1/7] 检查环境 ────────────────────────────────────────────────────────────
step 1 "检查环境"

[ "$(uname)" = "Darwin" ] || fail "此脚本只能在 macOS 上运行"
xcode-select -p &>/dev/null || fail "未找到 Xcode Command Line Tools，请运行: xcode-select --install"

PYTHON=$(command -v python3.11 || fail "未找到 python3.11，请从 python.org 安装 universal2 版本")
PY_VER=$($PYTHON --version 2>&1)
echo "Python: $PY_VER"

VER=$(cd "$SCRIPT_DIR" && "$PYTHON" -c "from config import APP_VERSION; print(APP_VERSION)")
if [ -z "$VER" ] || [ "$VER" = "0.0.0" ]; then
    fail "无法从 config.py 读取有效的 APP_VERSION（得到: '$VER'）"
fi
echo "应用版本: ${VER} (Build ${BUILD_NUM})"

[ "$TEAM_ID" = "YOUR_TEAM_ID" ] && warn "TEAM_ID 未设置，签名步骤将跳过"
[ -f "$ENTITLEMENTS" ] || fail "找不到 Entitlements.plist"
[ -f "main.py" ] || fail "请在项目根目录运行此脚本"

echo "应用名称: ${APP_NAME}"
echo "Bundle ID: ${BUNDLE_ID}"
[ -f "$PROFILE_HELPER" ] || fail "缺少 Profile 查找工具: $PROFILE_HELPER"

# ─── [2/7] 创建虚拟环境并安装依赖 ───────────────────────────────────────────────
step 2 "创建虚拟环境并安装依赖"

rm -rf "$VENV_DIR"  # 每次重建 venv（TARGET_ARCH=$TARGET_ARCH）
$PYTHON -m venv "$VENV_DIR"
source "$VENV_DIR/bin/activate"
pip install --quiet --upgrade pip
# 按 requirements.txt 安装运行时依赖，排除沙盒版不使用的 pynput 和局域网共享依赖。
# Why: 早期这里手写 "PySide6 Pillow pymysql" 漏掉了 httpx/keyring，导致上架包打开设置
# 时 CloudTab 导入 httpx 直接崩溃。改成跟随 requirements.txt 后不会再因漏装依赖而崩。
# 用 -r 读过滤后的文件（而非命令替换），避免平台 marker 里的空格被 word-split 破坏。
APPSTORE_REQ="$VENV_DIR/requirements.appstore.txt"
grep -vE '^\s*#|^\s*$|^(pynput|zeroconf|cryptography|ifaddr|av)([^a-zA-Z0-9_-]|$)' "$SCRIPT_DIR/requirements.txt" > "$APPSTORE_REQ"
pip install --quiet -r "$APPSTORE_REQ"
pip install --quiet pyinstaller

# Pillow 不发布 universal2 wheel，本地默认装到当前架构的单拱 wheel，
# 会导致 PyInstaller target-arch=universal2 时报 IncompatibleBinaryArchError。
# 用 delocate-merge 把 arm64 + x86_64 wheel 融合为 universal2 后重装。
if [ "$TARGET_ARCH" = "universal2" ]; then
    PILLOW_VER=$(pip show Pillow | awk '/^Version:/ {print $2}')
    PIL_WEBP=$(python -c "import PIL, os; print(os.path.join(os.path.dirname(PIL.__file__), '_webp.cpython-311-darwin.so'))")
    if [ -f "$PIL_WEBP" ] && ! lipo -info "$PIL_WEBP" 2>/dev/null | grep -q "arm64 x86_64\|x86_64 arm64"; then
        echo "Pillow ${PILLOW_VER} 不是 universal2，融合两个架构 wheel..."
        pip install --quiet delocate
        PILLOW_FUSE_DIR="$SCRIPT_DIR/.pillow_fuse"
        rm -rf "$PILLOW_FUSE_DIR" && mkdir -p "$PILLOW_FUSE_DIR"
        pip download --no-deps --only-binary=:all: \
            --platform macosx_11_0_arm64 --python-version 3.11 --abi cp311 --implementation cp \
            -d "$PILLOW_FUSE_DIR" "Pillow==$PILLOW_VER" >/dev/null
        pip download --no-deps --only-binary=:all: \
            --platform macosx_10_10_x86_64 --python-version 3.11 --abi cp311 --implementation cp \
            -d "$PILLOW_FUSE_DIR" "Pillow==$PILLOW_VER" >/dev/null
        ARM_WHL=$(ls "$PILLOW_FUSE_DIR"/*arm64.whl)
        X86_WHL=$(ls "$PILLOW_FUSE_DIR"/*x86_64.whl)
        delocate-merge "$ARM_WHL" "$X86_WHL" >/dev/null
        UNIV_WHL=$(ls "$PILLOW_FUSE_DIR"/*universal2.whl)
        pip install --quiet --force-reinstall --no-deps "$UNIV_WHL"
        echo "Pillow 已替换为 universal2 版本"
    fi
fi

echo "依赖安装完成"

# ─── [3/7] 生成 AppIcon.icns ──────────────────────────────────────────────────
step 3 "生成 AppIcon.icns"

if [ -f "icons/AppIcon.icns" ]; then
    echo "icons/AppIcon.icns 已存在，跳过生成"
else
    python create_icns.py || warn "图标生成失败，将使用默认图标继续"
fi

# ─── [4/7] PyInstaller 打包 ───────────────────────────────────────────────────
step 4 "PyInstaller 打包应用"

rm -rf dist build

ICON_ARG=""
[ -f "icons/AppIcon.icns" ] && ICON_ARG="--icon=icons/AppIcon.icns"

# App Store 版本只保留内置插件 smart_text。ai_image_gen 会启动外部 Python
# 解释器（App Sandbox 禁止）并依赖仓库外的 chat_image_gen 工具，打进来是死代码。
APPSTORE_PLUGINS_DIR="$SCRIPT_DIR/.plugins_appstore"
rm -rf "$APPSTORE_PLUGINS_DIR"
mkdir -p "$APPSTORE_PLUGINS_DIR"
if [ -d "plugins/smart_text" ]; then
    cp -R "plugins/smart_text" "$APPSTORE_PLUGINS_DIR/"
fi

pyinstaller \
    --name "${APP_NAME}" \
    --windowed \
    --noconfirm \
    --exclude-module core.lan.network \
    --exclude-module core.lan.identity \
    --exclude-module core.lan.mac \
    --exclude-module core.lan.windows \
    --exclude-module core.lan.clipboard \
    --exclude-module core.lan.screen \
    --exclude-module core.lan.video \
    --exclude-module ui.lan_screen_window \
    --exclude-module ui.lan_screen_banner \
    --exclude-module ui.settings.lan_tab \
    --exclude-module av \
    --exclude-module zeroconf \
    --exclude-module cryptography \
    --exclude-module ifaddr \
    --target-arch "$TARGET_ARCH" \
    $ICON_ARG \
    --add-data "icons:icons" \
    --add-data "sql/migrations:sql/migrations" \
    --add-data "${APPSTORE_PLUGINS_DIR}:plugins" \
    --collect-submodules keyring \
    --hidden-import "PySide6.QtCore" \
    --hidden-import "PySide6.QtGui" \
    --hidden-import "PySide6.QtWidgets" \
    --hidden-import "PIL" \
    --hidden-import "pymysql" \
    --hidden-import "httpx" \
    --hidden-import "keyring" \
    --hidden-import "keyring.backends.macOS" \
    --hidden-import "core.source_app.macos" \
    --hidden-import "AppKit" \
    --hidden-import "Foundation" \
    --hidden-import "Cocoa" \
    --hidden-import "Quartz" \
    --osx-bundle-identifier "$BUNDLE_ID" \
    main.py

# 清理构建临时目录
rm -rf "$APPSTORE_PLUGINS_DIR"

[ -d "$APP_BUNDLE" ] || fail "打包失败，未找到 ${APP_BUNDLE}"
echo "打包成功: ${APP_BUNDLE}"

# 修正 Info.plist（PyInstaller 生成的版本号不正确）
INFO_PLIST="${APP_BUNDLE}/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VER" "$INFO_PLIST"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $BUILD_NUM" "$INFO_PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $BUILD_NUM" "$INFO_PLIST"
/usr/libexec/PlistBuddy -c "Set :LSApplicationCategoryType public.app-category.utilities" "$INFO_PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :LSApplicationCategoryType string public.app-category.utilities" "$INFO_PLIST"
/usr/libexec/PlistBuddy -c "Set :LSMinimumSystemVersion 12.0" "$INFO_PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 12.0" "$INFO_PLIST"
echo "Info.plist 已更新: 版本 ${VER} (Build ${BUILD_NUM})"

# 在 Info.plist 注入自定义键 SCBuildFlavor=appstore，标识 App Store 构建。
# Why: PyInstaller macOS 把 Contents/Resources 与 Contents/Frameworks 做了
# 符号链接/联动，写独立标志文件会在两处都出现，触发 codesign "code object
# is not signed at all" 报错。Info.plist 是标准 bundle 元数据，codesign 认可。
# 运行时 config.py 通过 Foundation/plistlib 读取此键。
/usr/libexec/PlistBuddy -c "Add :SCBuildFlavor string appstore" "$INFO_PLIST" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Set :SCBuildFlavor appstore" "$INFO_PLIST"
echo "已写入 App Store 构建标志 (Info.plist SCBuildFlavor=appstore)"

# 注入 App Store 必需的隐私用途说明与平台行为键
# Why: PyInstaller 生成的 Info.plist 不包含这些 key；缺 NSPasteboardUsageDescription
# 会被 App Store 审核拒收，缺 LSUIElement 会让应用错误地出现在 Dock。
add_or_set_plist_str() {
    local key="$1" val="$2"
    /usr/libexec/PlistBuddy -c "Set :${key} ${val}" "$INFO_PLIST" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :${key} string ${val}" "$INFO_PLIST"
}
add_or_set_plist_bool() {
    local key="$1" val="$2"
    /usr/libexec/PlistBuddy -c "Set :${key} ${val}" "$INFO_PLIST" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :${key} bool ${val}" "$INFO_PLIST"
}
add_or_set_plist_bool "LSUIElement" "true"
add_or_set_plist_bool "NSHighResolutionCapable" "true"
add_or_set_plist_bool "NSSupportsAutomaticGraphicsSwitching" "true"
add_or_set_plist_bool "NSSupportsSuddenTermination" "false"
add_or_set_plist_bool "NSRequiresAquaSystemAppearance" "false"
add_or_set_plist_str "NSHumanReadableCopyright" "Copyright © 2026. All rights reserved."
add_or_set_plist_str "NSPasteboardUsageDescription" "需要访问剪贴板以记录复制的文本与图片到本地历史，便于跨设备同步与快速重新粘贴。"
add_or_set_plist_str "NSAccessibilityUsageDescription" "需要辅助功能权限以支持全局粘贴热键。"
add_or_set_plist_str "NSInputMonitoringUsageDescription" "需要输入监控权限以支持全局热键唤出剪贴板面板。"
add_or_set_plist_str "NSAppleEventsUsageDescription" "需要通过 Apple Events 访问系统剪贴板服务。"
add_or_set_plist_str "NSLocalNetworkUsageDescription" "共享剪贴板可通过局域网连接 MySQL 数据库，实现多设备剪贴板同步共享。"
echo "已注入隐私用途说明与 LSUIElement"

# 嵌入 Provisioning Profile：优先显式路径，其次自动扫描本地 macOS App Store profiles。
PROFILE=""
if [ -n "$APPSTORE_PROFILE_PATH" ] && [ -f "$APPSTORE_PROFILE_PATH" ]; then
    PROFILE="$APPSTORE_PROFILE_PATH"
else
    profile_cmd=(python3 "$PROFILE_HELPER" --bundle-id "$BUNDLE_ID" --team-id "$TEAM_ID")
    if [ -n "$APPSTORE_PROFILE_DIR" ]; then
        profile_cmd+=("$APPSTORE_PROFILE_DIR")
    fi
    if PROFILE=$(cd "$SCRIPT_DIR" && "${profile_cmd[@]}" 2>/dev/null); then
        :
    fi
fi

if [ -n "$PROFILE" ] && [ -f "$PROFILE" ]; then
    cp "$PROFILE" "${APP_BUNDLE}/Contents/embedded.provisionprofile"
    echo "已嵌入 Provisioning Profile: $PROFILE"
elif [ -f "${APP_BUNDLE}/Contents/embedded.provisionprofile" ]; then
    echo "embedded.provisionprofile 已存在"
elif [ "$TEAM_ID" = "YOUR_TEAM_ID" ]; then
    warn "未找到匹配 ${BUNDLE_ID} 的 macOS App Store provisioning profile（ad-hoc 模式继续）。"
else
    fail "正式签名模式下未找到匹配 ${BUNDLE_ID} (Team ${TEAM_ID}) 的有效 macOS App Store provisioning profile；请通过 APPSTORE_PROFILE_PATH 显式指定。"
fi

# 清除 quarantine 扩展属性（浏览器下载文件会自动带此属性，App Store 不允许）
xattr -cr "$APP_BUNDLE"
echo "已清除 quarantine 扩展属性"

# ─── [5/7] 深度代码签名 ───────────────────────────────────────────────────────
step 5 "代码签名（App Sandbox + Hardened Runtime）"

# MAS 包禁止出现 DevID-only 例外（cs.disable-library-validation /
# cs.allow-unsigned-executable-memory），否则 Transporter 上传会被拒。
# 操作员若误把 ENTITLEMENTS 指向 Entitlements.devid.plist，这里直接 fail。
for forbidden_key in \
    "com.apple.security.cs.disable-library-validation" \
    "com.apple.security.cs.allow-unsigned-executable-memory" \
    "com.apple.security.cs.allow-dyld-environment-variables" \
    "com.apple.security.cs.disable-executable-page-protection"
do
    if grep -q "$forbidden_key" "$ENTITLEMENTS"; then
        fail "Entitlements 文件 $ENTITLEMENTS 含 App Store 禁用键: $forbidden_key。请改用 Entitlements.plist (沙盒版)。"
    fi
done
echo "Entitlements 合规检查通过: $ENTITLEMENTS"

if [ "$TEAM_ID" = "YOUR_TEAM_ID" ]; then
    warn "TEAM_ID 未设置，使用 ad-hoc 签名（仅用于本地测试，无法上传 App Store）"
    codesign --force --deep --sign - "$APP_BUNDLE"
else
    # Inside-out 签名：Apple 要求所有嵌套 bundle/二进制分别签名，
    # 只签 .so/.dylib 不够（Qt frameworks 和 Python.framework 会让 Transporter
    # 报 90238 "code failed to satisfy specified code requirement(s)"）。

    # (1) 所有 .so / .dylib
    find "$APP_BUNDLE" -type f \( -name "*.so" -o -name "*.dylib" \) | while read -r lib; do
        codesign --force --sign "$APP_SIGN_CERT" --options runtime "$lib"
    done

    # (2) framework 内部的主可执行（QtCore.framework/Versions/A/QtCore,
    #     Python.framework/Versions/3.11/Python 等）
    find "$APP_BUNDLE" -type d -name "*.framework" | while read -r fw; do
        fw_name=$(basename "$fw" .framework)
        for ver in "$fw"/Versions/*/; do
            [ -d "$ver" ] || continue
            [ -L "${ver%/}" ] && continue  # 跳过 Current 符号链接
            exe="${ver}${fw_name}"
            if [ -f "$exe" ]; then
                codesign --force --sign "$APP_SIGN_CERT" --options runtime "$exe"
            fi
        done
    done

    # (3) framework 内嵌的 .app（如 Python.app）
    if [ -d "$APP_BUNDLE/Contents/Frameworks" ]; then
        find "$APP_BUNDLE/Contents/Frameworks" -type d -name "*.app" | sort -r | while read -r inner_app; do
            codesign --force --sign "$APP_SIGN_CERT" --options runtime "$inner_app"
        done

        # (4) framework bundle 本身（按路径深度从深到浅签）
        find "$APP_BUNDLE/Contents/Frameworks" -type d -name "*.framework" \
            | awk '{print length, $0}' | sort -rn | cut -d' ' -f2- | while read -r fw; do
            codesign --force --sign "$APP_SIGN_CERT" --options runtime "$fw"
        done
    fi

    # (5) 主 App Bundle（带 Entitlements，会覆盖主可执行的签名）
    codesign --force \
        --sign "$APP_SIGN_CERT" \
        --entitlements "$ENTITLEMENTS" \
        --options runtime \
        "$APP_BUNDLE"

    # 验证签名
    codesign --verify --deep --strict "$APP_BUNDLE" \
        && echo "签名验证通过" \
        || fail "签名验证失败"
fi

# ─── [6/7] 创建 .pkg 安装包 ───────────────────────────────────────────────────
step 6 "创建 .pkg 安装包"

if [ "$TEAM_ID" = "YOUR_TEAM_ID" ]; then
    warn "跳过 .pkg 创建（需要有效的 Installer 证书）"
else
    productbuild \
        --component "$APP_BUNDLE" /Applications \
        --sign "$PKG_SIGN_CERT" \
        "$PKG_OUTPUT"

    pkgutil --check-signature "$PKG_OUTPUT" \
        && echo "pkg 签名验证通过: ${PKG_OUTPUT}" \
        || fail "pkg 签名验证失败"
fi

# ─── [7/7] 验证与提交提示 ─────────────────────────────────────────────────────
step 7 "完成"

echo ""
echo "构建产物:"
[ -d "$APP_BUNDLE" ] && echo "  App Bundle : ${APP_BUNDLE}"
if [ "$TEAM_ID" = "YOUR_TEAM_ID" ]; then
    warn "本次只生成测试 App，未生成新 PKG。请勿提交旧安装包。"
    exit 0
fi
python3 scripts/verify_appstore_pkg.py "$PKG_OUTPUT" "$BUNDLE_ID" --dist "$APP_BUNDLE" || fail "安装包内容不匹配"
[ -f "$PKG_OUTPUT" ] && echo "  安装包     : ${PKG_OUTPUT}"

echo ""
echo "下一步 — 提交到 App Store Connect:"
echo ""
echo "  方式一：Transporter（推荐，图形界面）"
echo "    从 Mac App Store 安装 Transporter，拖入 ${PKG_OUTPUT} 上传"
echo ""
echo "  方式二：仓库内命令行上传脚本"
echo "    APPLE_APP_PASSWORD='xxxx-xxxx-xxxx-xxxx' ./upload_appstore.sh ${PKG_OUTPUT}"
echo "    # 或"
echo "    ASC_API_KEY='xxx' ASC_API_ISSUER='xxx' ./upload_appstore.sh ${PKG_OUTPUT}"
echo ""
echo "  DevID 分发版请改用 notarytool 公证（本脚本不产出 DevID 版）："
echo "    xcrun notarytool submit YourApp.zip --keychain-profile \"AC_PASSWORD\" --wait"
echo "    xcrun stapler staple YourApp.app"
echo ""
echo "  上传前请确认已在 App Store Connect 中完成："
echo "    1. 注册 Bundle ID: ${BUNDLE_ID}"
echo "    2. 创建 App 条目（分类: 实用工具）"
echo "    3. 准备截图（1280×800 或 2560×1600，至少 1 张）"
echo "    4. 填写应用描述、隐私政策 URL"

deactivate
