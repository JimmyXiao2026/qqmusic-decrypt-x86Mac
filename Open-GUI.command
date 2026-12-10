#!/bin/bash
# 首次使用跑这个脚本（终端里执行 ./Open-GUI.command）。
#
# 它会做三件事：
#   1. 去掉隔离标记（.app 没签名，下载后双击会说「已损坏」）
#   2. 把 .app 安装到「应用程序」文件夹（没有写权限时装到 ~/Applications）
#   3. 打开界面
# 装好之后，以后从启动台 / 「应用程序」里直接打开就行，不用再跑这个脚本。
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

APP_NAME="$(basename "$APP")"
echo "正在准备：$APP_NAME"

xattr -dr com.apple.quarantine "$APP" 2>/dev/null || true
# .app/Contents/MacOS 下的主程序和自带的 ffmpeg 都需要可执行位（zip 传输有时会丢）
chmod +x "$APP/Contents/MacOS/"* 2>/dev/null || true
if [ -d "$APP/Contents/MacOS/bin" ]; then
  chmod +x "$APP/Contents/MacOS/bin/"* 2>/dev/null || true
  xattr -dr com.apple.quarantine "$APP/Contents/MacOS/bin" 2>/dev/null || true
fi

# ---- 安装到「应用程序」 ----
DEST=""
if [ -w "/Applications" ]; then
  DEST="/Applications/$APP_NAME"
elif [ -d "$HOME/Applications" ] || mkdir -p "$HOME/Applications" 2>/dev/null; then
  DEST="$HOME/Applications/$APP_NAME"
fi

INSTALLED=""
if [ -n "$DEST" ] && [ "$(cd "$(dirname "$APP")" && pwd)" != "$(dirname "$DEST")" ]; then
  echo "安装到：$DEST"
  # 先装到临时名再整体替换，避免中途失败留下半个 .app
  TMP_DEST="$DEST.installing"
  rm -rf "$TMP_DEST" 2>/dev/null
  if ditto "$APP" "$TMP_DEST" 2>/dev/null; then
    rm -rf "$DEST" 2>/dev/null
    if mv "$TMP_DEST" "$DEST" 2>/dev/null; then
      INSTALLED="$DEST"
    else
      rm -rf "$TMP_DEST" 2>/dev/null
    fi
  fi
  if [ -z "$INSTALLED" ]; then
    echo "安装失败（可能没有权限），改为直接运行解压目录里的版本。"
  fi
fi

# 记下解压目录：界面第一次打开时会问要不要把这些安装文件删掉
CFG_DIR="$HOME/Library/Application Support/QQMusicDecrypt"
mkdir -p "$CFG_DIR" 2>/dev/null
printf '%s\n' "$(pwd)" > "$CFG_DIR/install_source.txt" 2>/dev/null

if [ -n "$INSTALLED" ]; then
  xattr -dr com.apple.quarantine "$INSTALLED" 2>/dev/null || true
  chmod +x "$INSTALLED/Contents/MacOS/"* 2>/dev/null || true
  chmod +x "$INSTALLED/Contents/MacOS/bin/"* 2>/dev/null || true
  echo "启动 $INSTALLED ..."
  open "$INSTALLED"
else
  echo "启动 $APP ..."
  open "$APP"
fi