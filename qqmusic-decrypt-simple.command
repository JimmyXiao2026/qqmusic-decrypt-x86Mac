#!/bin/bash
# qqmusic-decrypt 简化版启动器
# 用法：把本脚本放到要解密的音乐所在目录，双击运行（或终端执行 ./qqmusic-decrypt-simple.command）
# 逻辑：
#   1. 若 ~/Library/QQMusicDecrypted/qqmusic-decrypt-mac-simple 已存在 → 直接运行
#   2. 否则检查当前目录是否有 qqmusic-decrypt-mac-simple：
#      - 有 → 移动到 ~/Library/QQMusicDecrypted/，并把 ffmpeg（bin/）一起带过去后运行
#      - 没有 → 提示缺少二进制并退出
# 程序会自动解密当前目录，输出到 ~/Music/QQMusicDecrypted/，完成后按 Enter 退出。
set -u

# 擦掉 Terminal 登录 shell 打的那两行提示（The default interactive shell is now zsh...）
clear
printf '正在启动 QQ 音乐解密…\n'

cd "$(dirname "$0")" || exit 1

DEST_DIR="$HOME/Library/QQMusicDecrypted"
DEST_BIN="$DEST_DIR/qqmusic-decrypt-mac-simple"
DEST_BIN_DIR="$DEST_DIR/bin"

prepare() {
  mkdir -p "$DEST_DIR"
  xattr -dr com.apple.quarantine "$DEST_BIN" 2>/dev/null
  chmod +x "$DEST_BIN" 2>/dev/null
  # ffmpeg/ffprobe 与依赖库在 bin/ 里，和二进制放在一起才找得到（转换格式、写标签要用）
  if [ -d "./bin" ] && [ ! -d "$DEST_BIN_DIR" ]; then
    cp -R "./bin" "$DEST_BIN_DIR" 2>/dev/null || true
  fi
  if [ -d "$DEST_BIN_DIR" ]; then
    xattr -dr com.apple.quarantine "$DEST_BIN_DIR" 2>/dev/null
    chmod +x "$DEST_BIN_DIR/ffmpeg" "$DEST_BIN_DIR/ffprobe" 2>/dev/null
  fi
}

run_bin() {
  prepare
  # --simple：直接解密当前目录（本脚本所在目录），输出 ~/Music/QQMusicDecrypted/，完成按 Enter 退出
  exec "$DEST_BIN" --simple
}

if [ -f "$DEST_BIN" ]; then
  run_bin
fi

if [ -f "./qqmusic-decrypt-mac-simple" ]; then
  mkdir -p "$DEST_DIR"
  mv -f "./qqmusic-decrypt-mac-simple" "$DEST_BIN"
  run_bin
fi

echo "qqmusic-decrypt-mac-simple 不存在"
echo "请确认已完整解压压缩包（qqmusic-decrypt-mac-simple 应与本脚本在同一目录）。"
read -r -p "按 Enter 退出..." _
exit 1