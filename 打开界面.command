#!/bin/bash
# 双击打开图形界面（qqmusic-decrypt-mac-ui.app）
# 从网上下载的未签名程序会被 macOS Gatekeeper 拦截，这里先去掉隔离标记再启动
set -u
cd "$(dirname "$0")" || exit 1

APP="qqmusic-decrypt-mac-ui.app"
BIN="$APP/Contents/MacOS/qqmusic-decrypt-mac-ui"

if [ ! -d "$APP" ]; then
  echo "找不到 $APP，请确认已完整解压。"
  read -r -p "按 Enter 退出..." _
  exit 1
fi

xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
xattr -dr com.apple.quarantine "bin" 2>/dev/null || true
chmod +x "$BIN" 2>/dev/null || true
[ -f "bin/ffmpeg" ] && chmod +x "bin/ffmpeg" 2>/dev/null
[ -f "bin/ffprobe" ] && chmod +x "bin/ffprobe" 2>/dev/null

open "$APP"