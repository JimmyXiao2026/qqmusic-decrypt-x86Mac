#!/bin/bash
# 首次使用必须先跑这个脚本（在终端里执行 ./Open-GUI.command）。
#
# 原因：包里的 .app 没有 Apple 签名，从网上下载后会被 Gatekeeper 标记为“已损坏/无法验证开发者”，
# 直接双击打不开。本脚本会去掉隔离标记、补上可执行位，然后打开界面。
# 跑过这一次之后，以后就可以直接双击 .app 了。
set -u
cd "$(dirname "$0")" || exit 1

APP=""
for c in ./*.app; do
  if [ -d "$c" ]; then APP="$c"; break; fi
done

if [ -z "$APP" ]; then
  echo "当前目录下没找到 .app，请确认已完整解压压缩包。"
  echo "当前目录：$(pwd)"
  read -r -p "按 Enter 退出..." _
  exit 1
fi

echo "正在准备：$APP"

xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
# .app/Contents/MacOS 下的主程序和自带的 ffmpeg 都需要可执行位（zip 传输有时会丢）
chmod +x "$APP/Contents/MacOS/"* 2>/dev/null || true
if [ -d "$APP/Contents/MacOS/bin" ]; then
  chmod +x "$APP/Contents/MacOS/bin/"* 2>/dev/null || true
fi
xattr -dr com.apple.quarantine "$APP/Contents/MacOS/bin" 2>/dev/null || true

echo "启动 $APP ..."
open "$APP"