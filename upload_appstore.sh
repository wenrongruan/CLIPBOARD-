#!/bin/bash
# SharedClipboard — Mac App Store 上传脚本

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SCRIPT_DIR/.env.release" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/.env.release"
fi
PKG_PATH="${1:-$SCRIPT_DIR/SharedClipboard_appstore.pkg}"
APP_BUNDLE="${APP_BUNDLE:-$SCRIPT_DIR/dist/共享剪贴板.app}"
BUNDLE_ID="${BUNDLE_ID:-com.wenrongruan.sharedclipboard}"
APPLE_ID="${APPLE_ID:-}"
APPLE_USERNAME="${APPLE_USERNAME:-}"
APPLE_APP_PASSWORD="${APPLE_APP_PASSWORD:-}"
ASC_PROVIDER_ID="${ASC_PROVIDER_ID:-}"
ASC_API_KEY="${ASC_API_KEY:-${ASC_KEY_ID:-}}"
ASC_API_ISSUER="${ASC_API_ISSUER:-${ASC_ISSUER_ID:-}}"
ALTOOL_BIN="${ALTOOL_BIN:-/Applications/Xcode.app/Contents/SharedFrameworks/ContentDelivery.framework/Versions/A/Resources/altool}"
TRANSPORTER_BIN="${TRANSPORTER_BIN:-/Applications/Transporter.app/Contents/itms/bin/iTMSTransporter}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
warn() { echo -e "${YELLOW}警告: $*${NC}"; }
fail() { echo -e "${RED}错误: $*${NC}"; exit 1; }
pass() { echo -e "${GREEN}$*${NC}"; }

[ "$(uname)" = "Darwin" ] || fail "此脚本只能在 macOS 上运行"
[ -f "$PKG_PATH" ] || fail "找不到安装包: $PKG_PATH"

BUNDLE_VERSION="${BUNDLE_VERSION:-}"
SHORT_VERSION="${SHORT_VERSION:-}"
if [ -z "$BUNDLE_VERSION" ] || [ -z "$SHORT_VERSION" ]; then
    # 当未传外部自定义 pkg（或匹配默认产物）且本地 dist 存在时从中读取，否则从 pkg 内部提取
    if [ "$PKG_PATH" = "$SCRIPT_DIR/SharedClipboard_appstore.pkg" ] && [ -f "$APP_BUNDLE/Contents/Info.plist" ]; then
        INFO_PLIST="$APP_BUNDLE/Contents/Info.plist"
        BUNDLE_VERSION="${BUNDLE_VERSION:-$(/usr/libexec/PlistBuddy -c "Print :CFBundleVersion" "$INFO_PLIST" 2>/dev/null || true)}"
        SHORT_VERSION="${SHORT_VERSION:-$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$INFO_PLIST" 2>/dev/null || true)}"
    else
        TMP_EXPAND=$(mktemp -d)
        trap 'rm -rf "$TMP_EXPAND"' EXIT
        if pkgutil --expand-full "$PKG_PATH" "$TMP_EXPAND/pkg" >/dev/null 2>&1; then
            INNER_PLIST=$(find "$TMP_EXPAND/pkg" -name "Info.plist" -path "*.app/Contents/Info.plist" | head -n 1 || true)
            if [ -n "$INNER_PLIST" ] && [ -f "$INNER_PLIST" ]; then
                BUNDLE_VERSION="${BUNDLE_VERSION:-$(/usr/libexec/PlistBuddy -c "Print :CFBundleVersion" "$INNER_PLIST" 2>/dev/null || true)}"
                SHORT_VERSION="${SHORT_VERSION:-$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "$INNER_PLIST" 2>/dev/null || true)}"
            fi
        fi
    fi
fi

echo "安装包: $PKG_PATH"
[ -n "$APPLE_ID" ] && echo "App Apple ID: $APPLE_ID"
echo "Bundle ID: $BUNDLE_ID"
[ -n "${SHORT_VERSION:-}" ] && echo "版本号: $SHORT_VERSION"
[ -n "${BUNDLE_VERSION:-}" ] && echo "构建号: $BUNDLE_VERSION"

if [ -x "$ALTOOL_BIN" ]; then
    if [ -n "$ASC_API_KEY" ] && [ -n "$ASC_API_ISSUER" ]; then
        [ -n "$APPLE_ID" ] || fail "请通过环境变量或 .env.release 设置 APPLE_ID"
        [ -n "$BUNDLE_VERSION" ] && [ -n "$SHORT_VERSION" ] || fail "无法解析版本号/构建号，请显式传入 SHORT_VERSION 与 BUNDLE_VERSION"
        CMD=(
            "$ALTOOL_BIN"
            --upload-package "$PKG_PATH"
            --apple-id "$APPLE_ID"
            --bundle-id "$BUNDLE_ID"
            --bundle-version "${BUNDLE_VERSION}"
            --bundle-short-version-string "${SHORT_VERSION}"
            --api-key "$ASC_API_KEY"
            --api-issuer "$ASC_API_ISSUER"
            --output-format json
            --wait
        )
        pass "使用 App Store Connect API Key 上传..."
        "${CMD[@]}"
        exit 0
    fi

    if [ -n "$APPLE_APP_PASSWORD" ]; then
        [ -n "$APPLE_ID" ] || fail "请通过环境变量或 .env.release 设置 APPLE_ID"
        [ -n "$APPLE_USERNAME" ] || fail "请通过环境变量或 .env.release 设置 APPLE_USERNAME"
        [ -n "$BUNDLE_VERSION" ] && [ -n "$SHORT_VERSION" ] || fail "无法解析版本号/构建号，请显式传入 SHORT_VERSION 与 BUNDLE_VERSION"
        CMD=(
            "$ALTOOL_BIN"
            --upload-package "$PKG_PATH"
            --apple-id "$APPLE_ID"
            --bundle-id "$BUNDLE_ID"
            --bundle-version "${BUNDLE_VERSION}"
            --bundle-short-version-string "${SHORT_VERSION}"
            --username "$APPLE_USERNAME"
            --password "@env:APPLE_APP_PASSWORD"
            --output-format json
            --wait
        )
        if [ -n "$ASC_PROVIDER_ID" ]; then
            CMD+=(--provider-public-id "$ASC_PROVIDER_ID")
        fi
        pass "使用 Apple 账号密码上传..."
        APPLE_APP_PASSWORD="$APPLE_APP_PASSWORD" "${CMD[@]}"
        exit 0
    fi
fi

warn "未满足 altool 命令行上传条件。"
echo "可用的下一步："
echo "1. 设置 APPLE_APP_PASSWORD 后执行："
echo "   APPLE_APP_PASSWORD='xxxx-xxxx-xxxx-xxxx' ./upload_appstore.sh"
echo "2. 或设置 ASC_API_KEY / ASC_API_ISSUER 后执行："
echo "   ASC_API_KEY='xxx' ASC_API_ISSUER='xxx' ./upload_appstore.sh"
if [ -x "$TRANSPORTER_BIN" ]; then
    echo "3. 或打开 Transporter 图形界面上传："
    echo "   open -a Transporter \"$PKG_PATH\""
else
    warn "Transporter.app 未安装或命令行入口缺失。"
fi
exit 1
