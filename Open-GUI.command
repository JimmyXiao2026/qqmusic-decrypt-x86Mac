#!/bin/bash
# 首次使用跑这个脚本（终端里执行 ./Open-GUI.command）。
#
# 它会做四件事：
#   1. 去掉隔离标记（.app 没签名，下载后双击会说「已损坏」）
#   2. 把 .app 安装到「应用程序」（/Applications 不可写时装到 ~/Applications）
#   3. 把 app 注册给系统，让启动台 / 聚焦立刻能找到它
#   4. 打开界面
# 每一步都会打印结果，日志同时写进 ~/Library/Application Support/QQMusicDecrypt/install.log
set -u
cd "$(dirname "$0")" || exit 1

CFG_DIR="$HOME/Library/Application Support/QQMusicDecrypt"
mkdir -p "$CFG_DIR" 2>/dev/null
LOG="$CFG_DIR/install.log"
: > "$LOG" 2>/dev/null

say() {
  printf '%s\n' "$*"
  printf '%s\n' "$*" >> "$LOG" 2>/dev/null
}

# 出错时停在终端里，让人看得见
die() {
  say ""
  say "出错了：$*"
  say "完整日志：$LOG"
  read -r -p "按 Enter 关闭..." _
  exit 1
}

APP=""
for c in ./QQMusicDecrypt-UI.app ./*.app; do
  if [ -d "$c" ]; then APP="$c"; break; fi
done

if [ -z "$APP" ]; then
  say "当前目录下没找到 .app，请确认已完整解压压缩包。"
  say "当前目录：$(pwd)"
  read -r -p "按 Enter 关闭..." _
  exit 1
fi

APP_NAME="$(basename "$APP")"
say "解压目录：$(pwd)"
say "应用：$APP_NAME"

xattr -dr com.apple.quarantine "$APP" 2>>"$LOG" || true
# .app/Contents/MacOS 下的主程序和自带的 ffmpeg 都需要可执行位（zip 传输有时会丢）
chmod +x "$APP/Contents/MacOS/"* 2>>"$LOG" || true
if [ -d "$APP/Contents/MacOS/bin" ]; then
  chmod +x "$APP/Contents/MacOS/bin/"* 2>>"$LOG" || true
  xattr -dr com.apple.quarantine "$APP/Contents/MacOS/bin" 2>>"$LOG" || true
fi

# ---- 选安装位置 ----
DEST=""
if [ -w "/Applications" ]; then
  DEST="/Applications/$APP_NAME"
elif mkdir -p "$HOME/Applications" 2>>"$LOG"; then
  DEST="$HOME/Applications/$APP_NAME"
fi

if [ -z "$DEST" ]; then
  die "找不到能写的安装位置（/Applications 和 ~/Applications 都不行）"
fi

SRC_DIR="$(cd "$(dirname "$APP")" && pwd)"
DEST_DIR="$(dirname "$DEST")"

# 把源 app 装到 dest：先复制到临时名，成功后再整体替换，避免装出半个 .app
install_app() {
  local src="$1" dest="$2" tmp="$2.installing"
  rm -rf "$tmp" 2>>"$LOG"
  if ! ditto "$src" "$tmp" 2>>"$LOG"; then
    say "  ditto 失败，改用 cp -R"
    rm -rf "$tmp" 2>>"$LOG"
    cp -R "$src" "$tmp" 2>>"$LOG" || { rm -rf "$tmp" 2>>"$LOG"; return 1; }
  fi
  if [ ! -d "$tmp/Contents/MacOS" ]; then
    say "  复制结果不完整（缺 Contents/MacOS）"
    rm -rf "$tmp" 2>>"$LOG"
    return 1
  fi
  if [ -e "$dest" ]; then
    rm -rf "$dest" 2>>"$LOG" || mv "$dest" "$dest.old" 2>>"$LOG"
  fi
  mv "$tmp" "$dest" 2>>"$LOG" || { rm -rf "$tmp" 2>>"$LOG"; return 1; }
  return 0
}

INSTALLED=""
if [ "$SRC_DIR" = "$DEST_DIR" ]; then
  say "应用已经在 $DEST_DIR 里，跳过安装"
  INSTALLED="$DEST"
else
  say "安装到：$DEST"
  if install_app "$APP" "$DEST"; then
    INSTALLED="$DEST"
    say "✓ 已安装"
  else
    say "✗ 安装失败（原因见日志），先直接运行解压目录里的版本"
  fi
fi

# 记下解压目录：界面第一次打开时会问要不要把这些安装文件删掉
printf '%s\n' "$(pwd)" > "$CFG_DIR/install_source.txt" 2>/dev/null

if [ -n "$INSTALLED" ]; then
  xattr -dr com.apple.quarantine "$INSTALLED" 2>>"$LOG" || true
  chmod +x "$INSTALLED/Contents/MacOS/"* 2>>"$LOG" || true
  chmod +x "$INSTALLED/Contents/MacOS/bin/"* 2>>"$LOG" || true

  # 注册给 LaunchServices：不注册的话启动台/聚焦要等系统自己扫到
  LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  if [ -x "$LSREG" ]; then
    if "$LSREG" -f "$INSTALLED" 2>>"$LOG"; then
      say "✓ 已注册到系统（启动台 / 聚焦可搜到）"
    fi
  fi

  say ""
  say "现在打开：$INSTALLED"
  if ! open "$INSTALLED" 2>>"$LOG"; then
    BIN="$INSTALLED/Contents/MacOS/$(basename "$INSTALLED" .app)"
    say "open 失败，直接运行主程序"
    nohup "$BIN" >/dev/null 2>&1 &
  fi
else
  say ""
  say "现在打开解压目录里的：$APP"
  open "$APP" 2>>"$LOG" || true
fi

say ""
say "装好以后从启动台或「应用程序」里直接打开就行，这个终端窗口可以关掉。"