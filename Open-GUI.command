#!/bin/bash
# 双击打开图形界面（QQMusicDecrypt-UI.app）
# 从网上下载的未签名程序会被 macOS Gatekeeper 拦截，这里先去掉隔离标记、补上可执行位再启动。
# 跑过一次之后，可以直接双击 .app。
set -u
cd "$(dirname "$0")" || exit 1

APP="QQMusicDecrypt-UI.app"
BIN="$APP/Contents/MacOS/QQMusicDecrypt-UI"
BIN_DIR="$APP/Contents/MacOS/bin"

if [ ! -d "$APP" ]; then
  echo "找不到 $APP，请确认已完整解压。"
  read -r -p "按 Enter 退出..." _
  exit 1
fi

xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
chmod +x "$BIN" 2>/dev/null || true
if [ -d "$BIN_DIR" ]; then
  chmod +x "$BIN_DIR/ffmpeg" "$BIN_DIR/ffprobe" 2>/dev/null || true
fi

open "$APP"