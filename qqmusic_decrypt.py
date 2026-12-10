#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
qqmusic_decrypt.py — QQ 音乐 QMC 加密音频批量解密工具（macOS / 跨平台）

支持格式：
  - musicex   (.mgg/.mflac, macOS 客户端 >= 19.57) : footer 内只有元数据，ekey 需调 GetEVkey API
  - QMC2 QTag (.mggl/.mflac/.mgg, 2021)            : ekey 内嵌文件尾部，离线可解
  - QMC2 V1   (尾 4 字节 LE = key 长度)             : ekey 内嵌，离线可解
  - QMC1 legacy (.qmc0/.qmc2/.qmc3/.qmcflac/...)   : 内嵌 key 或 Static 静态盒，离线可解
  - iMusic 缓存 (<song_id>-<type>.mgg/.mflac)       : 无 footer，用 sqlite 元数据 + GetEVkey API

自测：python3 qqmusic_decrypt.py --self-test
仅查看：python3 qqmusic_decrypt.py --info <文件...>
预演：python3 qqmusic_decrypt.py --dry-run ~/Downloads
批量：python3 qqmusic_decrypt.py --out-dir ~/Music/QQMusicDecrypted ~/Downloads ~/Library/Containers/.../iMusic

仅限解密你自己合法下载、用于个人备份的文件。
"""

from __future__ import annotations

import argparse
import base64
import glob
import logging
import math
import os
import re
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# 启动优化：以下模块改为「用到时才导入」，缩短冷启动（尤其 --simple 模式）：
#   json / ssl / urllib.request / urllib.error  仅联网（API / 下载）时加载
#   plistlib  仅读取 macOS 凭据时加载
#   sqlite3   仅读取歌曲数据库（iMusic 缓存 / Win 凭据）时加载
#   configparser / winreg / ctypes  仅 Windows 凭据与缓存路径时加载

IS_WINDOWS = (sys.platform == "win32") or (os.name == "nt")
if IS_WINDOWS:
    # Windows 控制台默认 GBK，统一输出 UTF-8 并容错替换，避免 emoji/中文崩溃
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

# ----------------------------------------------------------------------------
# 平台常量（自动检测；--platform 可覆盖）
# ----------------------------------------------------------------------------

DEFAULT_API_PLATFORM = "27" if IS_WINDOWS else "20"  # Win 客户端=27, Mac 客户端=20
API_PLATFORM = DEFAULT_API_PLATFORM

# Win 缓存文件名前缀（与 Mac 资源前缀一致，实测）
WIN_CACHE_PREFIXES = ("F0M0", "O8M0", "O6M0", "O4M0", "M8M0")

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------

M32 = 0xFFFFFFFF
M64 = 0xFFFFFFFFFFFFFFFF
TEA_DELTA = 0x9E3779B9
TEA_ROUNDS = 16

FIRST_SEGMENT_SIZE = 0x80
SEGMENT_SIZE = 0x1400

ENCV2_PREFIX = b"QQMusic EncV2,Key:"
ENCV2_STAGE1_KEY = b"386ZJY!@#*$%^&)("
ENCV2_STAGE2_KEY = b"**#!(#$%&^a1cZ,T"

# QMC1 静态 S 盒（unlock-music QmcStaticCipher，256 字节）
STATIC_BOX = bytes.fromhex(
    "77483273DEF2C0C895EC30B251C3E1A0"
    "9EE69DCFFA7F14D1CEB8DCC34A6793D6"
    "28C29170CA8DA2A4F00861907E6FA2E0"
    "EBAE3EB667C792F491B5F66C5E8440F7"
    "F31B027FD5AB418928F425CC5211AD43"
    "68A6418B84B5FF2C924A26D8476A7C95"
    "61CCE6CBBB3F47588975C375A1D9AFCC"
    "087317DCAA9AA21641D8A206C68BFC66"
    "349FCF1823A00A74E72B277092E9AF37"
    "E68CA7BC62659CC208C988B3F343AC74"
    "2C0FD4AFA1C30164954E489FF4357895"
    "7A39D66AA06D40E84FA8EF111DF31B3F"
    "3F07DD6F5B193019FBEF0E37F00ECD16"
    "49FE5347131ABDA4F14019600EED6809"
    "065F4DCF3D1AFE2077E4D9DAF9A42B76"
    "1C71DB00BCFD0C6CA547F7F600794A11"
)

SUPPORTED_EXTS = {
    ".mgg", ".mflac", ".mggl", ".mgg0", ".mgg1", ".mflac0", ".mflac1",
    ".qmc0", ".qmc2", ".qmc3", ".qmcflac", ".qmcogg",
    ".bkcmp3", ".bkcflac", ".tkm",
}
# 可直接用 ffmpeg 转换的普通音频后缀
PLAIN_AUDIO_EXTS = {
    ".mp3", ".flac", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus",
    ".wav", ".aiff", ".aif", ".wma", ".ape", ".alac",
}
LEGACY_EXTS = {
    ".qmc0", ".qmc2", ".qmc3", ".qmcflac", ".qmcogg",
    ".bkcmp3", ".bkcflac", ".tkm",
}
MGG_MFLAC_EXTS = {".mgg", ".mflac", ".mggl", ".mgg0", ".mgg1", ".mflac0", ".mflac1"}

API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
API_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36") if IS_WINDOWS \
    else "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"

# 音质 -> (CDN 前缀, 扩展名)。加密资源前缀规则来自客户端 CSongURL 反编译 + API 实测。
QUALITY_ENCRYPTED = {
    "flac": ("F0M0", "mflac"),
    "320": ("O8M0", "mgg"),
    "192": ("O6M0", "mgg"),
    "128": ("O4M0", "mgg"),
}
QUALITY_PLAIN = {
    "m4a": ("C400", "m4a"),
    "mp3-128": ("M500", "mp3"),
    "mp3-320": ("M800", "mp3"),
}
DEFAULT_QUALITY = "flac,320,192,128,m4a"

# Ogg 容器扩展名：严格版不产出这类文件，统一转成 FLAC
OGG_CONTAINER_EXTS = (".ogg", ".opus")


# ----------------------------------------------------------------------------
# 用户设置（持久化到 config.json，界面上的勾选项与之一一对应）
# ----------------------------------------------------------------------------


def config_dir() -> str:
    """设置文件所在目录（macOS: ~/Library/Application Support/QQMusicDecrypt）。"""
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "QQMusicDecrypt")
    return os.path.expanduser("~/Library/Application Support/QQMusicDecrypt")


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


CONFIG_DEFAULTS: Dict[str, Any] = {
    "allow_ogg": False,        # 是否允许产出 .ogg/.opus（默认不允许，一律转 FLAC）
    "delete_source": False,    # 转换成功后是否把原文件移进废纸篓
    "first_run_done": False,   # 首次使用向导是否已展示
    "dark_mode": None,         # 深色模式：None=跟随系统，True/False=用户手动指定
}


def system_is_dark() -> bool:
    """系统当前是不是深色模式（macOS 读 AppleInterfaceStyle，Windows 读注册表）。"""
    if sys.platform == "darwin":
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                               capture_output=True, text=True, timeout=2, check=False)
            return "dark" in (r.stdout or "").strip().lower()
        except Exception:  # noqa: BLE001  读不到就当浅色
            return False
    if IS_WINDOWS:
        try:
            import winreg

            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return int(winreg.QueryValueEx(k, "AppsUseLightTheme")[0]) == 0
        except Exception:  # noqa: BLE001
            return False
    return False


def resolve_dark_mode() -> bool:
    """设置里指定了就按设置，没指定就跟随系统。"""
    v = config_get("dark_mode", None)
    if isinstance(v, bool):
        return v
    return system_is_dark()


def load_config() -> Dict[str, Any]:
    import json

    cfg = dict(CONFIG_DEFAULTS)
    try:
        with open(config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k in CONFIG_DEFAULTS:
                if k in data:
                    if k == "dark_mode":
                        # 三态：true / false / null（跟随系统）
                        cfg[k] = data[k] if isinstance(data[k], bool) else None
                    else:
                        cfg[k] = bool(data[k])
    except (OSError, ValueError):
        pass  # 没设置文件 / 文件损坏 → 用默认值，不影响启动
    return cfg


def save_config(cfg: Dict[str, Any]) -> bool:
    import json

    try:
        os.makedirs(config_dir(), exist_ok=True)
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except OSError as e:
        logging.warning("保存设置失败: %s", e)
        return False


CONFIG = load_config()


def config_get(key: str, default: Any = None) -> Any:
    return CONFIG.get(key, default)


def config_set(key: str, value: Any) -> None:
    CONFIG[key] = value
    save_config(CONFIG)


def _detect_allow_ogg() -> bool:
    """是否允许产出 Ogg/Opus。

    只有一个发行版了：默认不允许（Ogg 兼容性差，Ogg 源一律转 FLAC），
    由界面上的「允许产出 Ogg / Opus」勾选项控制，设置存 config.json。
    环境变量 QQMUSIC_ALLOW_OGG=1/0 可临时覆盖（不写设置）。
    """
    env = os.environ.get("QQMUSIC_ALLOW_OGG")
    if env is not None:
        return env.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(CONFIG.get("allow_ogg", False))


def set_allow_ogg(flag: bool, persist: bool = True) -> None:
    """切换是否允许 Ogg（默认同时写设置文件）。"""
    global ALLOW_OGG
    ALLOW_OGG = bool(flag)
    if persist:
        config_set("allow_ogg", ALLOW_OGG)


ALLOW_OGG = _detect_allow_ogg()

# 下载输出格式（auto=保持源格式；其余用内置 ffmpeg 转换）
OUTPUT_FORMATS = {
    "auto": "保持源格式",
    "flac": "FLAC 无损",
    "mp3": "MP3 320kbps",
    "m4a": "AAC 256kbps",
    "wav": "WAV PCM 16bit",
}
CONVERT_ARGS = {
    "mp3": ["-codec:a", "libmp3lame", "-b:a", "320k"],
    "flac": ["-codec:a", "flac"],
    "m4a": ["-codec:a", "aac", "-b:a", "256k"],
    "wav": ["-codec:a", "pcm_s16le"],
}
# ogg/opus 始终注册（内部转换要用），界面下拉里默认不显示，见 visible_formats()
OUTPUT_FORMATS["ogg"] = "Vorbis q5"
OUTPUT_FORMATS["opus"] = "Opus 192kbps"
CONVERT_ARGS["ogg"] = ["-codec:a", "libvorbis", "-q:a", "5"]
CONVERT_ARGS["opus"] = ["-codec:a", "libopus", "-b:a", "192k"]


def visible_formats() -> Dict[str, str]:
    """界面上可选的目标格式：不允许 Ogg 时不列出 ogg / opus。"""
    if ALLOW_OGG:
        return dict(OUTPUT_FORMATS)
    return {k: v for k, v in OUTPUT_FORMATS.items() if k not in ("ogg", "opus")}

if IS_WINDOWS:
    DEFAULT_DB = ""
    DEFAULT_PREFS = ""
    CONTAINER_PREFS = ""
    DEFAULT_OUT_DIR = os.path.expanduser("~/Music/QQMusicDecrypted")
    WIN_CONFIG_INI = os.path.join(os.environ.get("APPDATA", ""),
                                  "Tencent", "QQMusic", "QQMusicServiceConfig.ini")
else:
    DEFAULT_DB = os.path.expanduser(
        "~/Library/Containers/com.tencent.QQMusicMac/Data/Library/Application "
        "Support/QQMusicMac/qqmusic.sqlite"
    )
    DEFAULT_PREFS = os.path.expanduser(
        "~/Library/Preferences/com.tencent.QQMusicMac.plist"
    )
    CONTAINER_PREFS = os.path.expanduser(
        "~/Library/Containers/com.tencent.QQMusicMac/Data/Library/Preferences/"
        "com.tencent.QQMusicMac.plist"
    )
    DEFAULT_OUT_DIR = os.path.expanduser("~/Music/QQMusicDecrypted")


def win_cache_root() -> Optional[str]:
    """Windows 客户端缓存根目录（注册表 CACHEPATH，回退默认盘符扫描）。"""
    if not IS_WINDOWS:
        return None
    try:
        import winreg
    except ImportError:  # 非 Windows 下不会有 winreg，兜底
        winreg = None
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Tencent\QQMusic") as key:
                value, _ = winreg.QueryValueEx(key, "CACHEPATH")
                if value:
                    return str(value).rstrip("\\/")
        except OSError:
            pass
    for drive in ("D:", "E:", "C:"):
        cand = os.path.join(drive + "\\", "QQMusicCache")
        if os.path.isdir(cand):
            return cand
    return None


def default_library_dir() -> str:
    """默认本地加密音频库路径（Mac=iMusic 库；Win=duty 缓存目录）。"""
    if IS_WINDOWS:
        root = win_cache_root()
        if root:
            duty = os.path.join(root, "downloadproxyNew", "tp2p", ".tpfs", "duty")
            if os.path.isdir(duty):
                return duty
            return root
        return ""
    return os.path.expanduser(
        "~/Library/Containers/com.tencent.QQMusicMac/Data/Library/Application "
        "Support/QQMusicMac/iMusic"
    )


class QmcError(Exception):
    pass


class TeaError(QmcError):
    pass


class ApiError(QmcError):
    pass


# ----------------------------------------------------------------------------
# 文件日志（报错日志记录，控制台输出行为不变）
# ----------------------------------------------------------------------------

LOG = logging.getLogger("qqmusic_decrypt")
LOG_FILE: Optional[str] = None


def init_logging(path: Optional[str]) -> str:
    """初始化/切换文件日志路径，返回实际路径。日志不可用不阻塞主流程。"""
    global LOG_FILE
    new_path = os.path.abspath(os.path.expanduser(
        path or os.path.join(DEFAULT_OUT_DIR, "qqmusic_decrypt.log")))
    try:
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
    except OSError:
        pass
    current = getattr(LOG.handlers[0], "baseFilename", None) if LOG.handlers else None
    if current != new_path:
        try:
            for h in LOG.handlers[:]:
                LOG.removeHandler(h)
                try:
                    h.close()
                except Exception:  # noqa: BLE001
                    pass
            handler = logging.FileHandler(new_path, encoding="utf-8")
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s"))
            LOG.addHandler(handler)
            LOG.setLevel(logging.INFO)
        except OSError:
            pass
    LOG_FILE = new_path
    return LOG_FILE


def log_error(message: str, exc_info: bool = False) -> None:
    try:
        if exc_info:
            LOG.error(message, exc_info=True)
        else:
            LOG.error(message)
    except Exception:  # noqa: BLE001  日志失败不影响主流程
        pass


def log_info(message: str) -> None:
    try:
        LOG.info(message)
    except Exception:  # noqa: BLE001
        pass


def log_warning(message: str) -> None:
    try:
        LOG.warning(message)
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------------
# 腾讯魔改 TEA（16 轮，tweaked CBC；移植自 jixunmoe/tc_tea_rust）
# ----------------------------------------------------------------------------

def _tea_ecb_encrypt(block: int, k: Sequence[int]) -> int:
    y = (block >> 32) & M32
    z = block & M32
    s = 0
    for _ in range(TEA_ROUNDS):
        s = (s + TEA_DELTA) & M32
        y = (y + ((((z << 4) + k[0]) & M32) ^ ((z + s) & M32) ^ ((z >> 5) + k[1]))) & M32
        z = (z + ((((y << 4) + k[2]) & M32) ^ ((y + s) & M32) ^ ((y >> 5) + k[3]))) & M32
    return ((y << 32) | z) & M64


def _tea_ecb_decrypt(block: int, k: Sequence[int]) -> int:
    y = (block >> 32) & M32
    z = block & M32
    s = (TEA_DELTA * TEA_ROUNDS) & M32
    for _ in range(TEA_ROUNDS):
        z = (z - ((((y << 4) + k[2]) & M32) ^ ((y + s) & M32) ^ ((y >> 5) + k[3]))) & M32
        y = (y - ((((z << 4) + k[0]) & M32) ^ ((z + s) & M32) ^ ((z >> 5) + k[1]))) & M32
        s = (s - TEA_DELTA) & M32
    return ((y << 32) | z) & M64


def _tea_key_ints(key16: bytes) -> List[int]:
    if len(key16) != 16:
        raise TeaError("TEA 密钥必须为 16 字节")
    return [struct.unpack(">I", key16[i:i + 4])[0] for i in range(0, 16, 4)]


def tc_tea_decrypt(cipher: bytes, key16: bytes) -> bytes:
    """腾讯 TEA CBC 解密。密文帧: PadLen(1)+Padding+Salt(2)+Body+Zero(7)。"""
    if len(cipher) < 16 or len(cipher) % 8 != 0:
        raise TeaError(f"非法 TEA 密文长度: {len(cipher)}")
    k = _tea_key_ints(key16)
    plain = bytearray()
    iv1 = 0
    iv2 = 0
    for i in range(0, len(cipher), 8):
        c = struct.unpack(">Q", cipher[i:i + 8])[0]
        d = _tea_ecb_decrypt(c ^ iv2, k)
        plain += struct.pack(">Q", d ^ iv1)
        iv1, iv2 = c, d
    pad = plain[0] & 0x7
    start = 1 + pad + 2
    end = len(plain) - 7
    if any(plain[end:]):
        raise TeaError("TEA zero-check 失败（密钥错误或数据损坏）")
    return bytes(plain[start:end])


DEFAULT_TEA_SALT = bytes.fromhex("A56E35BC7C310455A0BF")


def tc_tea_encrypt(plain: bytes, key16: bytes, salt: bytes = DEFAULT_TEA_SALT) -> bytes:
    """腾讯 TEA CBC 加密（用于自测生成样本）。"""
    k = _tea_key_ints(key16)
    fixed = 1 + 2 + 7  # PadLen + Salt + Zero
    pad = (8 - ((fixed + len(plain)) & 0x7)) & 0x7
    header_len = 1 + pad + 2
    header = bytearray(16)
    header[:header_len] = salt[:header_len]
    header[0] = (header[0] & ~0x7) | pad

    n_copy = min(16 - header_len, len(plain))
    header[header_len:header_len + n_copy] = plain[:n_copy]
    rest = plain[n_copy:]

    out = bytearray()
    iv1 = 0
    iv2 = 0

    def enc_round(block: bytes) -> None:
        nonlocal iv1, iv2, out
        p = struct.unpack(">Q", block)[0]
        x = p ^ iv1
        c = _tea_ecb_encrypt(x, k) ^ iv2
        out += struct.pack(">Q", c)
        iv1, iv2 = c, x

    enc_round(bytes(header[:8]))
    enc_round(bytes(header[8:16]))
    last_len = len(rest) % 8
    whole, last = rest[:len(rest) - last_len], rest[len(rest) - last_len:]
    for i in range(0, len(whole), 8):
        enc_round(whole[i:i + 8])
    if last_len:
        enc_round(last + b"\x00" * (8 - last_len))
    return bytes(out)


def simple_make_key(seed: int, n: int) -> bytes:
    return bytes((int(abs(math.tan(seed + i * 0.1)) * 100.0) & 0xFF) for i in range(n))


def derive_tea_key(ekey_header: bytes) -> bytes:
    smk = simple_make_key(106, 8)
    out = bytearray(16)
    for i in range(16):
        out[i] = smk[i // 2] if i % 2 == 0 else ekey_header[i // 2]
    return bytes(out)


def parse_ekey(ekey: str) -> bytes:
    """ekey -> QMC2 流密钥。支持 EncV2 双包装 / EncV1 / API 原生密钥。"""
    s = ekey.strip("\x00").strip()
    if not s:
        raise QmcError("ekey 为空")
    try:
        raw = base64.b64decode(s)
    except Exception as e:  # noqa: BLE001
        raise QmcError(f"ekey base64 解码失败: {e}") from e

    if raw.startswith(ENCV2_PREFIX):
        blob = raw[len(ENCV2_PREFIX):]
        try:
            stage1 = tc_tea_decrypt(blob, ENCV2_STAGE1_KEY)
            stage2 = tc_tea_decrypt(stage1, ENCV2_STAGE2_KEY)
            raw = base64.b64decode(stage2)
        except Exception as e:  # noqa: BLE001
            raise QmcError(f"EncV2 解包失败: {e}") from e

    if len(raw) < 8:
        raise QmcError(f"解码后密钥过短: {len(raw)} 字节")
    header, body = raw[:8], raw[8:]
    if not body:
        return header
    try:
        tail = tc_tea_decrypt(body, derive_tea_key(header))
    except TeaError:
        # API 可能直接返回原生密钥（未经 TEA 包装）
        return raw
    return header + tail


# ----------------------------------------------------------------------------
# QMC2 流密码（Map / RC4 变体）+ QMC1 Static
# ----------------------------------------------------------------------------

def _rot8(v: int, i: int) -> int:
    r = (i + 4) % 8
    return ((v << r) | (v >> r)) & 0xFF


# 流密码的密钥流只由「位置」决定（与数据无关），因此可以预展开成表，
# 再用整型大数异或一次性完成，避免逐字节的 Python 循环（原实现约 4~12 MB/s）。
_MAX_IDX = 0x7FFF


def _period_stream(head: bytes, cycle: bytes, offset: int, n: int) -> bytes:
    """把 offset 起、长度 n 的确定性密钥流展开。

    head 覆盖 o=0..0x7FFF；cycle 覆盖 o=0x8000..0xFFFF（长度 0x7FFF），
    此后与 cycle 同周期（原始实现里 `if o > 0x7FFF: o %= 0x7FFF` 的效果）。"""
    if n <= 0:
        return b""
    out: List[bytes] = []
    o = offset
    remain = n
    if o <= _MAX_IDX:
        take = min(remain, _MAX_IDX + 1 - o)
        out.append(head[o:o + take])
        o += take
        remain -= take
    if remain:
        L = len(cycle)
        idx = (o - (_MAX_IDX + 1)) % L
        rot = cycle[idx:] + cycle[:idx]
        reps = (remain + L - 1) // L
        out.append((rot * reps)[:remain])
    return b"".join(out)


def _xor_inplace(buf: bytearray, stream: bytes) -> None:
    """buf ^= stream（等长），整型大数异或，比逐字节循环快一到两个数量级。"""
    n = len(buf)
    if not n:
        return
    buf[:] = (int.from_bytes(buf, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big")


# 分块异或的块大小：控制在几 MB，避免对上百 MB 文件生成同等大小的临时大整数
_XOR_CHUNK = 4 * 1024 * 1024


def _apply_periodic(buf: bytearray, head: bytes, cycle: bytes, offset: int) -> None:
    """按位置密钥流原地解密（分块处理，内存占用可控）。"""
    n = len(buf)
    if not n:
        return
    if n <= _XOR_CHUNK:
        _xor_inplace(buf, _period_stream(head, cycle, offset, n))
        return
    for start in range(0, n, _XOR_CHUNK):
        end = min(start + _XOR_CHUNK, n)
        seg = buf[start:end]
        stream = _period_stream(head, cycle, offset + start, end - start)
        buf[start:end] = (int.from_bytes(seg, "big")
                          ^ int.from_bytes(stream, "big")).to_bytes(end - start, "big")


_MAP_KS_CACHE: Dict[bytes, Tuple[bytes, bytes]] = {}


def _map_keystream(key: bytes) -> Tuple[bytes, bytes]:
    """按 key 生成 Map 密钥流的 head/cycle（结果按 key 缓存）。"""
    got = _MAP_KS_CACHE.get(key)
    if got is not None:
        return got
    nk = len(key)
    P = _MAX_IDX

    def val(o: int) -> int:
        idx = (o * o + 71214) % nk
        return _rot8(key[idx], idx & 0x7)

    # 注意：原始实现是「位置先归约到 0..0x7FFF，再平方」，不是对原位置平方
    tab = bytes(val(o) for o in range(P + 1))
    pair = (tab, tab[1:P] + tab[:1])
    if len(_MAP_KS_CACHE) >= 8:
        _MAP_KS_CACHE.clear()
    _MAP_KS_CACHE[key] = pair
    return pair


class MapCipher:
    def __init__(self, key: bytes):
        self.key = key
        self.n = len(key)

    def decrypt(self, buf: bytearray, offset: int) -> None:
        if not buf:
            return
        head, cycle = _map_keystream(self.key)
        _apply_periodic(buf, head, cycle, offset)


class RC4Cipher:
    def __init__(self, key: bytes):
        self.key = key
        self.n = len(key)
        self.s = bytearray(i & 0xFF for i in range(self.n))
        j = 0
        for i in range(self.n):
            j = (self.s[i] + j + key[i % self.n]) % self.n
            self.s[i], self.s[j] = self.s[j], self.s[i]
        h = 1
        for v in key:
            if v == 0:
                continue
            nh = (h * v) & M32
            if nh == 0 or nh <= h:
                break
            h = nh
        self.hash = h

    def _segkey(self, seg_id: int, seed: int) -> int:
        div = (seg_id + 1) * seed
        if div == 0:
            val = float("inf")
        else:
            val = float(self.hash) / float(div) * 100.0
        if math.isinf(val):
            val = float(M64)  # 对应 Rust f64->u64 饱和转换
        return int(val)

    def decrypt(self, buf: bytearray, offset: int) -> None:
        n = self.n
        key = self.key
        i = 0
        total = len(buf)
        if not total:
            return

        # 首段 0x80 字节：直接查表
        if offset < FIRST_SEGMENT_SIZE:
            cnt = min(total, FIRST_SEGMENT_SIZE - offset)
            for _ in range(cnt):
                k1 = key[offset % n]
                k2 = self._segkey(offset, k1) % n
                buf[i] ^= key[k2]
                offset += 1
                i += 1

        # 后续按 0x1400 分段：每段按 seg_id 丢弃若干字节再 PRGA。
        # PRGA 状态串行、无法向量化，但可先把密钥流写进 bytearray，再整段异或，
        # 省掉每字节一次 buf 下标读改写。
        while i < total:
            seg_id = offset // SEGMENT_SIZE
            seg_small = seg_id & 0x1FF
            skip = (self._segkey(seg_id, key[seg_small]) & 0x1FF) + (offset % SEGMENT_SIZE)
            s = bytearray(self.s)
            j = 0
            k = 0
            for _ in range(skip):
                j = (j + 1) % n
                k = (s[j] + k) % n
                s[j], s[k] = s[k], s[j]
            cnt = min(total - i, SEGMENT_SIZE - (offset % SEGMENT_SIZE))
            ks = bytearray(cnt)
            t = 0
            for _ in range(cnt):
                j = (j + 1) % n
                k = (s[j] + k) % n
                s[j], s[k] = s[k], s[j]
                ks[t] = s[(s[j] + s[k]) % n]
                t += 1
            buf[i:i + cnt] = (int.from_bytes(buf[i:i + cnt], "big")
                              ^ int.from_bytes(ks, "big")).to_bytes(cnt, "big")
            i += cnt
            offset += cnt


_STATIC_KS: Optional[Tuple[bytes, bytes]] = None


def _static_keystream() -> Tuple[bytes, bytes]:
    global _STATIC_KS
    if _STATIC_KS is None:
        box = STATIC_BOX
        P = _MAX_IDX
        tab = bytes(box[((o * o + 27) & 0xFF)] for o in range(P + 1))
        _STATIC_KS = (tab, tab[1:P] + tab[:1])
    return _STATIC_KS


class StaticCipher:
    def decrypt(self, buf: bytearray, offset: int) -> None:
        if not buf:
            return
        head, cycle = _static_keystream()
        _apply_periodic(buf, head, cycle, offset)


def make_qmc2_cipher(key: bytes):
    return RC4Cipher(key) if len(key) > 300 else MapCipher(key)


def qmc2_decrypt(data: bytes, key: bytes) -> bytearray:
    buf = bytearray(data)
    make_qmc2_cipher(key).decrypt(buf, 0)
    return buf


# ----------------------------------------------------------------------------
# 文件格式识别与解析
# ----------------------------------------------------------------------------

@dataclass
class FileInfo:
    kind: str            # musicex | qtag | v1 | static | cache
    audio_len: int
    ext: str
    key: Optional[bytes] = None
    ekey: Optional[str] = None
    song_id: Optional[int] = None
    media_mid: Optional[str] = None
    api_filename: Optional[str] = None
    details: Dict[str, object] = field(default_factory=dict)


def _utf16le(data: bytes, offset: int, max_len: int) -> str:
    out: List[str] = []
    end = min(offset + max_len, len(data))
    i = offset
    while i + 1 < end:
        c = struct.unpack("<H", data[i:i + 2])[0]
        if c == 0:
            break
        out.append(chr(c))
        i += 2
    return "".join(out)


def _parse_musicex(data: bytes) -> Optional[FileInfo]:
    if len(data) < 16 or data[-8:] != b"musicex\x00":
        return None
    footer_size = struct.unpack("<I", data[-16:-12])[0]
    version = struct.unpack("<I", data[-12:-8])[0]
    if version != 1 or footer_size < 16 or footer_size > len(data):
        raise QmcError(f"musicex footer 异常: size=0x{footer_size:x} version={version}")
    footer = data[len(data) - footer_size:]
    song_id = struct.unpack("<I", footer[0:4])[0]
    media_mid = _utf16le(footer, 0x0C, 60)
    filename = _utf16le(footer, 0x48, 68)
    if not media_mid or not filename:
        raise QmcError("musicex footer 缺少 media_mid/filename")
    return FileInfo(
        kind="musicex", audio_len=len(data) - footer_size, ext=".musicex",
        song_id=song_id, media_mid=media_mid, api_filename=filename,
        details={"footer_size": footer_size, "version": version},
    )


def _parse_qtag(data: bytes) -> Optional[FileInfo]:
    if data[-4:] != b"QTag":
        return None
    key_size = struct.unpack(">I", data[-8:-4])[0]
    audio_len = len(data) - key_size - 8
    if audio_len <= 0 or audio_len + key_size + 8 > len(data):
        raise QmcError("QTag 尾部长度字段非法")
    raw = data[audio_len:len(data) - 8]
    parts = raw.split(b",", 2)
    if len(parts) < 3:
        raise QmcError("QTag 元数据缺逗号分段")
    ekey = parts[0].decode("ascii", "replace")
    song_id_txt = parts[1].decode("ascii", "replace")
    try:
        song_id = int(song_id_txt) if song_id_txt else None
    except ValueError:
        song_id = None
    return FileInfo(
        kind="qtag", audio_len=audio_len, ext=".qtag", ekey=ekey,
        song_id=song_id,
        details={"key_size": key_size, "media_ver": parts[2].decode("ascii", "replace")},
    )


def _parse_v1(data: bytes) -> Optional[FileInfo]:
    key_size = struct.unpack("<I", data[-4:])[0]
    if not (0 < key_size <= 0x400):
        return None
    audio_len = len(data) - key_size - 4
    if audio_len <= 0:
        raise QmcError("V1 尾部 key 长度非法")
    ekey = data[audio_len:len(data) - 4].decode("utf-8", "replace")
    return FileInfo(kind="v1", audio_len=audio_len, ext=".v1", ekey=ekey,
                    details={"key_size": key_size})


def _parse_win_cache_name(path: str) -> Optional[Tuple[str, str]]:
    """Win duty 缓存文件名 <前缀+mid>.<ext> → (prefix, mid)。"""
    if Path(path).suffix.lower() not in (".mgg", ".mflac"):
        return None
    stem = Path(path).stem
    for prefix in WIN_CACHE_PREFIXES:
        if stem.startswith(prefix) and len(stem) > len(prefix):
            mid = stem[len(prefix):]
            if re.fullmatch(r"[0-9A-Za-z]{6,}", mid):
                return prefix, mid
    return None


def parse_file(data: bytes, path: str) -> FileInfo:
    ext = Path(path).suffix.lower()
    info = _parse_musicex(data)
    if info:
        info.ext = ext
        return info
    info = _parse_qtag(data)
    if info:
        info.ext = ext
        return info
    info = _parse_v1(data)
    if info:
        info.ext = ext
        return info
    if ext in MGG_MFLAC_EXTS:
        win = _parse_win_cache_name(path)
        if win:
            prefix, mid = win
            return FileInfo(kind="win_cache", audio_len=len(data), ext=ext,
                            media_mid=mid, api_filename=os.path.basename(path),
                            details={"prefix": prefix})
        return FileInfo(kind="cache", audio_len=len(data), ext=ext)
    if ext in LEGACY_EXTS:
        return FileInfo(kind="static", audio_len=len(data), ext=ext)
    raise QmcError(f"不支持的后缀: {ext}")


# ----------------------------------------------------------------------------
# 结果嗅探
# ----------------------------------------------------------------------------

def sniff_audio_ext(data: bytes) -> Optional[str]:
    if len(data) < 12:
        return None
    if data[:4] == b"OggS":
        return ".ogg"
    if data[:4] == b"fLaC":
        return ".flac"
    if data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3"
    if data[4:8] == b"ftyp":
        return ".m4a"
    if data[:4] == b"RIFF":
        return ".wav"
    return None


class _SilentStream:
    """--windowed 打包时 sys.stdout/stderr 为 None，用它兜住 print。"""

    def write(self, s: str) -> int:
        return len(s)

    def flush(self) -> None:
        return None


def ensure_std_streams() -> None:
    """避免 windowed（无控制台）构建里 print 因流为 None 而崩溃。"""
    if sys.stdout is None:
        sys.stdout = _SilentStream()  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = sys.stdout


def tool_path(name: str) -> Optional[str]:
    """定位 ffmpeg/ffprobe：优先环境变量与 PyInstaller 内置二进制，回退系统 PATH。"""
    env_key = f"QQMUSIC_{name.upper()}"
    if os.environ.get(env_key):
        return os.environ[env_key]
    base = getattr(sys, "_MEIPASS", None)  # PyInstaller onefile 解包目录
    if base:
        names = (name, f"{name}.exe") if IS_WINDOWS else (name,)
        for cand_dir in (base, os.path.join(base, "bin"),
                         os.path.join(base, "ffmpeg")):
            for n in names:
                cand = os.path.join(cand_dir, n)
                ok = os.path.isfile(cand) and (IS_WINDOWS or os.access(cand, os.X_OK))
                if os.environ.get("QQMUSIC_DEBUG_TOOLS") == "1":
                    print(f"[tool_path] {name} cand={cand!r} isfile="
                          f"{os.path.isfile(cand)} iswin={IS_WINDOWS} ok={ok}",
                          file=sys.stderr)
                if ok:
                    return cand
    # 便携版：ffmpeg/ffprobe 外置在可执行文件旁的 bin/（.app 内向上两级同样命中）
    if getattr(sys, "frozen", False):
        names = (name, f"{name}.exe") if IS_WINDOWS else (name,)
        d = os.path.dirname(os.path.abspath(sys.executable))
        for _ in range(4):
            for cand_dir in (os.path.join(d, "bin"), d):
                for n in names:
                    cand = os.path.join(cand_dir, n)
                    if os.path.isfile(cand) and (IS_WINDOWS or os.access(cand, os.X_OK)):
                        return cand
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    import shutil
    return shutil.which(name)


def ffprobe_duration(path: str) -> Optional[float]:
    ffprobe = tool_path("ffprobe")
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
        if r.returncode == 0:
            return float(r.stdout.strip())
    except Exception:  # noqa: BLE001
        pass
    return None


# ----------------------------------------------------------------------------
# 同名不同版本的区分（歌曲指纹标签 + PCM 比对）
# ----------------------------------------------------------------------------

SONG_MID_TAG = "qqmusic_songmid"   # 写进音频标签的歌曲指纹
# flac/mp3 直接支持自定义键；m4a 需 -movflags use_metadata_tags；opus 落在 stream 标签；
# wav 会静默丢弃 → 这类容器没有指纹，重跑时退回比对解码后的 PCM


def _to_float(value: object) -> Optional[float]:
    """把 API 里的数字/字符串/None 统一转成 float，失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def media_tags_and_duration(path: str) -> Tuple[Optional[float], Dict[str, str]]:
    """一次 ffprobe 取回 (时长, 标签字典)。opus/ogg 的标签挂在 stream 上，一并合并。"""
    import json

    ffprobe = tool_path("ffprobe")
    if not ffprobe:
        return None, {}
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=duration:format_tags:stream_tags",
             "-of", "json", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30,
        )
        if r.returncode != 0:
            return None, {}
        data = json.loads(r.stdout or "{}")
    except Exception:  # noqa: BLE001
        return None, {}

    tags: Dict[str, str] = {}
    fmt = data.get("format") or {}
    for key, val in (fmt.get("tags") or {}).items():
        tags[str(key).lower()] = str(val)
    for stream in data.get("streams") or []:
        for key, val in (stream.get("tags") or {}).items():
            tags.setdefault(str(key).lower(), str(val))
    return _to_float(fmt.get("duration")), tags


def file_equals_bytes(path: str, data: bytes, chunk: int = 1 << 20) -> Optional[bool]:
    """逐块比较文件内容与内存字节是否完全一致；读不了返回 None。"""
    try:
        if os.path.getsize(path) != len(data):
            return False
        with open(path, "rb") as fh:
            off = 0
            while off < len(data):
                block = fh.read(chunk)
                if not block or block != data[off:off + len(block)]:
                    return False
                off += len(block)
            return fh.read(1) == b""
    except OSError:
        return None


def audio_content_md5(source: Any) -> Optional[str]:
    """解码成 PCM 后的 MD5 —— 忽略容器/标签差异，只比音频内容。

    source 可以是文件路径或字节串（老文件被 ffmpeg 重写过标签，字节必然不同，
    只有解码后的 PCM 才能判断是不是同一首）。
    """
    ffmpeg = tool_path("ffmpeg")
    if not ffmpeg:
        return None
    import tempfile
    tmp_name: Optional[str] = None
    target: str
    if isinstance(source, (bytes, bytearray)):
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            fh.write(bytes(source))
            tmp_name = fh.name
        target = tmp_name
    else:
        target = str(source)
    try:
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-i", target, "-map", "0:a:0", "-f", "md5", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300,
        )
        if r.returncode == 0:
            m = re.search(r"MD5=([0-9a-f]{32})", r.stdout or "")
            if m:
                return m.group(1)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if tmp_name:
            try:
                os.remove(tmp_name)
            except OSError:
                pass
    return None


def existing_is_same_song(path: str, song_mid: str,
                          expected_bytes: Optional[bytes] = None) -> Optional[bool]:
    """判断已存在文件是不是同一首。

    返回 True=同一首（可跳过）、False=同名但另一版本（换名字存）、None=无从判断。
    判定顺序：
      1. 指纹标签 `qqmusic_songmid`（本版本起写入；精确、零成本）
      2. 没有指纹的老文件：字节相同 → 同一首；否则比对解码后的 PCM MD5
        （老文件被 ffmpeg 加过 title/artist，字节必然不同，只能比 PCM）
    为什么不能只靠文件名：「我们在场」与「我们在场 (和声伴奏)」的 name 完全一样，
    时长也完全一样（都是 200s），只有 title 和音频内容不同。
    """
    _, tags = media_tags_and_duration(path)
    tag_mid = tags.get(SONG_MID_TAG)
    if song_mid and tag_mid:
        return tag_mid == song_mid
    if tag_mid:
        return None  # 有指纹但不是同一套（不该发生）→ 保守
    if expected_bytes is None:
        return None  # 无从判断
    same = file_equals_bytes(path, expected_bytes)
    if same:
        return True
    old_md5 = audio_content_md5(path)
    new_md5 = audio_content_md5(expected_bytes)
    if old_md5 and new_md5:
        return old_md5 == new_md5
    return None


def resolve_download_path(folder: Path, fname: str, ext: str, song: dict,
                          overwrite: bool,
                          expected_bytes: Optional[bytes] = None) -> Tuple[Path, str]:
    """决定落盘路径：同名不同版本自动加序号，绝不互相覆盖。

    返回 (路径, 状态)，状态取值：
      new               — 该路径可用，直接写
      exists            — 同一首歌已证实存在，跳过（可安全补写指纹）
      exists-unverified — 像是同一首但没法证实，保守跳过（不补写指纹）
      overwrite         — 同一首歌已存在，按要求覆盖
    """
    mid = str(song.get("mid") or "")
    candidates = [folder / f"{fname}.{ext}"]
    candidates += [folder / f"{fname} ({n}).{ext}" for n in range(2, 51)]
    for cand in candidates:
        if not cand.exists():
            return cand, "new"
        verdict = existing_is_same_song(str(cand), mid, expected_bytes)
        if verdict is False:
            continue  # 这个名字已被"另一版本"占用 → 试下一个序号
        if overwrite:
            return cand, "overwrite"
        # 同一首（标签或字节已证实）/ 判断不了 → 都跳过，但只有证实过的才敢补写指纹
        return cand, ("exists" if verdict is True else "exists-unverified")
    # 50 个候选全被不同版本占满 → 用 mid 兜底，绝不覆盖
    suffix = f" [{mid}]" if mid else " (dup)"
    return folder / f"{fname}{suffix}.{ext}", "new"


def find_existing_download(folder: Path, fname: str, song: dict,
                           name_ambiguous: bool,
                           probe_tags: bool = True) -> Optional[Path]:
    """下载前判定：已有同一首就返回该文件（省掉整首下载），否则返回 None。

    判定只用指纹标签 `qqmusic_songmid`（无需下载）。老文件没有标签时：
      - 该文件名在歌单里唯一 → 沿用旧行为，直接当同一首（不重复下载）
      - 该文件名在歌单里重名（无法判断是谁）→ 不信任，交给下载后的 PCM 比对
    """
    mid = str(song.get("mid") or "")
    pattern = glob.escape(fname)
    try:
        # 同名的干净名 + 序号码（xxx (2).flac）+ mid 兜底名（xxx [mid].flac）都算候选
        hits: List[Path] = []
        for pat in (f"{pattern}.*", f"{pattern} ([0-9]*).*", f"{pattern} [*].*"):
            hits.extend(folder.glob(pat))
    except OSError:
        return None
    for cand in sorted(set(hits)):
        if cand.suffix.lower() not in PLAIN_AUDIO_EXTS:
            continue
        if not probe_tags:
            return None if name_ambiguous else cand
        verdict = existing_is_same_song(str(cand), mid, None)
        if verdict is True:
            return cand
        if verdict is None and not name_ambiguous:
            return cand  # 无指纹的老文件 + 文件名唯一 → 按旧行为跳过
    return None


def legacy_fname(song: dict) -> str:
    """老版本（v1.0.9 及以前）按 name 生成的文件名，用于识别"这一批名字有歧义"。"""
    artists = "、".join(x.get("name", "") for x in song.get("singer") or [])
    name = str(song.get("name") or "")
    return sanitize_name(f"{artists} - {name}") if artists else sanitize_name(name)


def upgrade_legacy_fingerprint(path: Path, title: str, artists: str, album: str,
                               song_mid: str) -> bool:
    """给"内容比对已证实同曲"的老文件补写指纹标签，之后可在下载前直接跳过。"""
    if not song_mid:
        return False
    _, tags = media_tags_and_duration(str(path))
    if tags.get(SONG_MID_TAG):
        return False
    if apply_tags(str(path), title or path.stem, artists, album, song_mid):
        print(f"        已补写歌曲指纹 {song_mid} → {path.name}")
        return True
    return False


# ----------------------------------------------------------------------------
# 凭据（macOS plist / NSKeyedArchiver）
# ----------------------------------------------------------------------------

@dataclass
class Credentials:
    uin: str
    authst: str
    login_type: str = ""
    candidates: List[str] = field(default_factory=list)  # 备用 authst（Win 内存中可能多个）


def _resolve_nskeyed(o, objects: list, depth: int = 0):
    import plistlib

    if depth > 10:
        return None
    if isinstance(o, plistlib.UID):
        return _resolve_nskeyed(objects[o.data], objects, depth + 1)
    if isinstance(o, dict):
        return {k: _resolve_nskeyed(v, objects, depth + 1) for k, v in o.items()}
    if isinstance(o, list):
        return [_resolve_nskeyed(x, objects, depth + 1) for x in o]
    return o


def load_macos_credentials(prefs_path: Optional[str] = None) -> Credentials:
    import plistlib

    path = prefs_path or DEFAULT_PREFS
    if not os.path.exists(path):
        path = CONTAINER_PREFS
    if not os.path.exists(path):
        raise QmcError(f"未找到 QQ 音乐偏好文件: {path}（请用 --prefs 指定或改用 --uin/--authst）")
    with open(path, "rb") as f:
        plist = plistlib.load(f)
    blob = plist.get("AutoLoginUserInfo")
    if not isinstance(blob, bytes):
        raise QmcError("plist 中无 AutoLoginUserInfo（QQ 音乐未登录？）")
    inner = plistlib.loads(blob)
    objects = inner.get("$objects", [])
    for obj in objects:
        r = _resolve_nskeyed(obj, objects)
        if isinstance(r, dict) and "strAuthst" in r:
            uin = r.get("nUserId") or r.get("strUserAccount")
            authst = r.get("strAuthst")
            if not uin or not authst:
                raise QmcError("UserInfo 中缺少 nUserId/strAuthst")
            return Credentials(uin=str(uin), authst=str(authst),
                               login_type=str(r.get("loginType", "")))
    raise QmcError("NSKeyedArchiver 中未找到 UserInfo/strAuthst")


# ----------------------------------------------------------------------------
# Windows 凭据：Uin 在 ini，authst 只在 QQMusic.exe 内存
# ----------------------------------------------------------------------------

_WIN_PROCESS_NAMES = ("QQMusic.exe", "WeChatAppEx.exe", "qmbrowser.exe")


def _win_read_uin(ini_path: Optional[str] = None) -> str:
    import configparser

    path = ini_path or WIN_CONFIG_INI
    if not os.path.exists(path):
        raise QmcError(f"未找到 QQ 音乐配置: {path}（请登录客户端或 --uin/--authst 指定）")
    cp = configparser.ConfigParser()
    cp.read(path, encoding="utf-8-sig")
    uin = (cp.get("Account", "Uin", fallback="") or "").strip()
    if not uin or uin == "0":
        raise QmcError(f"{path} 中无有效 Uin（请登录 QQ 音乐客户端）")
    return uin


def _win_memory_authst_candidates() -> List[str]:
    """在运行中的客户端进程内存里搜 authst（只读，不落盘）。"""
    if not IS_WINDOWS:
        raise QmcError("仅 Windows 支持内存凭据扫描")
    import ctypes
    import ctypes.wintypes  # noqa: F401  让 ctypes.wintypes.* 可用

    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    MEM_PRIVATE = 0x20000
    MEM_IMAGE = 0x1000000

    class _MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", ctypes.wintypes.DWORD),
            ("PartitionId", ctypes.wintypes.WORD),  # Win10 1803+ 必须包含
            ("RegionSize", ctypes.c_size_t),
            ("State", ctypes.wintypes.DWORD),
            ("Protect", ctypes.wintypes.DWORD),
            ("Type", ctypes.wintypes.DWORD),
        ]

    k32 = ctypes.windll.kernel32
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_=-")
    markers = (b'"authst":"', b'"authst": "', b'"authst" : "')

    def extract(data: bytes) -> List[str]:
        out = []
        for marker in markers:
            start = 0
            while True:
                i = data.find(marker, start)
                if i < 0:
                    break
                j = i + len(marker)
                end = data.find(b'"', j)
                if end < 0:
                    end = len(data)
                val = data[j:end]
                if 10 <= len(val) <= 512 and all(chr(c) in allowed for c in val):
                    out.append(val.decode("ascii"))
                start = j
        return out

    found: List[str] = []
    buf = ctypes.create_string_buffer(1024 * 1024)
    for proc_name in _WIN_PROCESS_NAMES:
        pids = []
        snapshot = k32.CreateToolhelp32Snapshot(0x2, 0)
        if snapshot and snapshot != -1:
            class _PE(ctypes.Structure):
                _fields_ = [("dwSize", ctypes.wintypes.DWORD),
                            ("cntUsage", ctypes.wintypes.DWORD),
                            ("th32ProcessID", ctypes.wintypes.DWORD),
                            ("th32DefaultHeapID", ctypes.c_void_p),
                            ("th32ModuleID", ctypes.wintypes.DWORD),
                            ("cntThreads", ctypes.wintypes.DWORD),
                            ("th32ParentProcessID", ctypes.wintypes.DWORD),
                            ("pcPriClassBase", ctypes.c_long),
                            ("dwFlags", ctypes.wintypes.DWORD),
                            ("szExeFile", ctypes.c_char * 260)]
            pe = _PE()
            pe.dwSize = ctypes.sizeof(_PE)
            if k32.Process32First(snapshot, ctypes.byref(pe)):
                while True:
                    exe = pe.szExeFile.decode("gbk", "ignore")
                    if exe.lower() == proc_name.lower():
                        pids.append(pe.th32ProcessID)
                    if not k32.Process32Next(snapshot, ctypes.byref(pe)):
                        break
            k32.CloseHandle(snapshot)
        for pid in pids:
            h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
            if not h:
                continue
            mbi = _MBI()
            addr = 0
            while True:
                if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr),
                                          ctypes.byref(mbi), ctypes.sizeof(_MBI)):
                    break
                if mbi.State == MEM_COMMIT and mbi.Type in (MEM_PRIVATE, MEM_IMAGE):
                    off = 0
                    while off < mbi.RegionSize:
                        chunk = min(1024 * 1024, mbi.RegionSize - off)
                        read = ctypes.c_size_t(0)
                        ok = k32.ReadProcessMemory(h, ctypes.c_void_p(addr + off),
                                                   buf, chunk, ctypes.byref(read))
                        if ok and read.value > 0:
                            for v in extract(ctypes.string_at(buf, read.value)):
                                if v not in found:
                                    found.append(v)
                        off += chunk
                addr += mbi.RegionSize
            k32.CloseHandle(h)
    return found


def load_windows_credentials(ini_path: Optional[str] = None) -> Credentials:
    """Uin 读 ini；authst 从内存提取（多个候选都保留，调用时自动轮换）。"""
    uin = _win_read_uin(ini_path)
    candidates = _win_memory_authst_candidates()
    if not candidates:
        raise QmcError("未在 QQMusic.exe 内存中找到 authst（请启动并登录客户端）")
    first, rest = candidates[0], candidates[1:]
    # 优先取第一个能过歌单接口的候选
    for authst in candidates:
        c = Credentials(uin=uin, authst=authst)
        try:
            req = musicu(c, "music.musicasset.PlaylistBaseRead",
                         "GetPlaylistByUin", {"uin": uin, "v_cache": []})
            data = req.get("data") or {}
            if req.get("code") in (0, None) and data.get("v_playlist") is not None:
                first, rest = authst, [a for a in candidates if a != authst]
                break
        except Exception:  # noqa: BLE001
            continue
    return Credentials(uin=uin, authst=first, candidates=rest)


def load_credentials(opts) -> Credentials:
    if opts.uin and opts.authst:
        return Credentials(str(opts.uin), str(opts.authst))
    if IS_WINDOWS:
        return load_windows_credentials(opts.prefs)
    return load_macos_credentials(opts.prefs)


# ----------------------------------------------------------------------------
# GetEVkey API
# ----------------------------------------------------------------------------

_warned_ssl = False


def _proxy_config() -> dict:
    """默认绕过系统代理（macOS 系统代理失效会导致 SSLEOF）；
    如需代理用 --proxy 或环境变量 QQMUSIC_PROXY 显式指定。"""
    p = (os.environ.get("QQMUSIC_PROXY") or "").strip()
    if p:
        return {"http": p, "https": p}
    return {}


def _urlopen(req: urllib.request.Request, timeout: int = 60):
    global _warned_ssl
    import ssl
    import urllib.error
    import urllib.request

    def _opener(verify: bool):
        ctx = ssl.create_default_context() if verify else ssl._create_unverified_context()
        handlers = [urllib.request.ProxyHandler(_proxy_config()),
                    urllib.request.HTTPSHandler(context=ctx)]
        return urllib.request.build_opener(*handlers)

    def _warn():
        global _warned_ssl
        if not _warned_ssl:
            print("[warn] 系统证书链缺失，回退为不校验证书的 HTTPS（本机 Python 环境问题）",
                  file=sys.stderr)
            _warned_ssl = True

    try:
        return _opener(True).open(req, timeout=timeout)
    except ssl.SSLCertVerificationError:
        _warn()
        return _opener(False).open(req, timeout=timeout)
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            _warn()
            return _opener(False).open(req, timeout=timeout)
        raise


def _http_post_json(url: str, body: dict, retries: int = 3) -> dict:
    import json
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": API_USER_AGENT,
            "Referer": "https://y.qq.com/",
        },
    )
    raw: Optional[bytes] = None
    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            with _urlopen(req, timeout=30) as resp:
                raw = resp.read()
            break
        except Exception as e:  # noqa: BLE001  网络瞬断(SSLEOF/超时/重置)统一重试
            last = e
            if attempt + 1 < retries:
                log_warning(f"API 请求失败，第 {attempt + 1}/{retries} 次重试: {e}")
                time.sleep(1.5 * (attempt + 1))
    if raw is None:
        raise ApiError(f"API 请求失败（已重试 {retries} 次）: {last}")
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ApiError(f"API 响应不是 JSON: {raw[:200]!r}") from e


def fetch_url_bytes(url: str, referer: str = "https://y.qq.com/",
                    retries: int = 3) -> bytes:
    """下载 URL 内容；对 IncompleteRead/连接中断做重试（每次退避 1.5s）。"""
    import urllib.request

    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": API_USER_AGENT, "Referer": referer},
            )
            with _urlopen(req, timeout=120) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001  (URLError / IncompleteRead / 超时等)
            last = e
            if attempt + 1 < retries:
                time.sleep(1.5)
    raise ApiError(f"下载失败（重试 {retries} 次）: {last}")


def _api_comm(creds: Credentials) -> dict:
    return {"uin": creds.uin, "authst": creds.authst, "ct": "19",
            "cv": "1859", "tmeLoginType": "3"}


def musicu(creds: Credentials, module: str, method: str, param: dict,
           req_key: str = "req") -> dict:
    resp = _http_post_json(API_URL, {
        "comm": _api_comm(creds),
        req_key: {"module": module, "method": method, "param": param},
    })
    return resp.get(req_key) or {}


def call_get_evkey(creds: Credentials, filename: str, songmid: str) -> dict:
    import urllib.error

    body = {
        "comm": _api_comm(creds),
        "req_1": {
            "module": "music.vkey.GetEVkey", "method": "CgiGetEVkey",
            "param": {
                "filename": [filename], "guid": "10000",
                "songmid": [songmid], "songtype": [1],
                "uin": creds.uin, "loginflag": 1,
                "platform": API_PLATFORM, "ctx": 1,
            },
        },
    }
    try:
        resp = _http_post_json(API_URL, body)
    except urllib.error.URLError as e:
        raise ApiError(f"网络错误: {e}") from e
    if resp.get("code") not in (0, None):
        raise ApiError(f"API 顶层错误 code={resp.get('code')}（authst 可能已过期，请重新登录 QQ 音乐）")
    req1 = resp.get("req_1") or {}
    if req1.get("code") not in (0, None):
        raise ApiError(f"req_1 错误 code={req1.get('code')}")
    data = req1.get("data") or {}
    infos = data.get("midurlinfo") or []
    if not infos:
        raise ApiError("API 响应 midurlinfo 为空")
    info = infos[0]
    result = info.get("result")
    if result != 0:
        raise ApiError(f"GetEVkey result={result} subcode={info.get('subcode')} "
                       f"(文件名={filename})")
    # ekey 可能为空（该资源是普通文件或条目失效），交由下载分支按普通文件尝试
    info["sip"] = data.get("sip") or []
    return info


def call_get_vkey(creds: Credentials, filename: str, songmid: str) -> dict:
    """普通（非加密）资源的播放 URL。"""
    req = musicu(
        creds, "vkey.GetVkeyServer", "CgiGetVkey",
        {"filename": [filename], "guid": "10000", "songmid": [songmid],
         "songtype": [0], "uin": creds.uin, "loginflag": 1,
         "platform": API_PLATFORM},
        req_key="req_1",
    )
    data = req.get("data") or {}
    infos = data.get("midurlinfo") or []
    if not infos:
        raise ApiError("GetVkey 响应 midurlinfo 为空")
    info = infos[0]
    if info.get("result") not in (0, None):
        raise ApiError(f"GetVkey result={info.get('result')} (文件名={filename})")
    purl = info.get("purl") or ""
    if not purl:
        raise ApiError(f"GetVkey 未返回 purl ({filename})")
    info["sip"] = data.get("sip") or []
    return info


# 普通资源在 Win 端 sip 可能为空，按实测速度排序回退 HTTPS CDN
PLAIN_CDN_HOSTS = (
    "https://ws.stream.qqmusic.qq.com/",
    "https://isure.stream.qqmusic.qq.com/",
    "https://aqqmusic.tc.qq.com/",
    "https://dl.stream.qqmusic.qq.com/",  # 实测在 Win 上很慢（~200KB/s），放最后
)


def resolve_download_urls(info: dict) -> List[str]:
    """返回候选下载 URL 列表（sip 优先，为空时回退已知 CDN）。"""
    purl = info.get("purl") or ""
    if not purl:
        raise ApiError("API 响应缺少 purl")
    if purl.startswith("http://") or purl.startswith("https://"):
        return [purl]
    hosts = [h for h in (info.get("sip") or []) if h]
    hosts += list(PLAIN_CDN_HOSTS)
    out: List[str] = []
    seen = set()
    for h in hosts:
        u = h.rstrip("/") + "/" + purl.lstrip("/")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def fetch_audio_from_urls(info: dict) -> bytes:
    """逐个候选 URL 下载，取第一个非空且像音频的内容（单 URL 内部已重试）。"""
    import urllib.error

    last_err: Optional[Exception] = None
    for url in resolve_download_urls(info):
        try:
            data = fetch_url_bytes(url)
        except (ApiError, urllib.error.URLError) as e:
            last_err = e
            continue
        if len(data) < 4096:
            last_err = QmcError(f"响应过小 {len(data)}B（可能被 CDN 拒绝）")
            continue
        return data
    raise ApiError(f"所有下载地址均失败，最后错误: {last_err}")


# ----------------------------------------------------------------------------
# 歌曲元数据库
# ----------------------------------------------------------------------------

@dataclass
class SongMeta:
    song_id: int
    name: str = ""
    singer: str = ""
    reserve1: str = ""   # media_mid / songmid
    reserve8: str = ""   # 资源 ID


class SongDb:
    def __init__(self, db_path: str):
        try:
            import sqlite3
        except ImportError:  # Windows embeddable Python 可能不带 sqlite3
            raise QmcError("当前 Python 环境缺少 sqlite3 模块，无法读取歌曲数据库")
        self.conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        self._cache: Dict[int, Optional[SongMeta]] = {}

    def close(self):
        self.conn.close()

    def get(self, song_id: int) -> Optional[SongMeta]:
        if song_id in self._cache:
            return self._cache[song_id]
        row = None
        for q in (
            "SELECT id,name,singer,K_SONG_RESERVE1,K_SONG_RESERVE8 FROM SONGS "
            "WHERE id=? AND type=13 LIMIT 1",
            "SELECT id,name,singer,K_SONG_RESERVE1,K_SONG_RESERVE8 FROM SONGS "
            "WHERE id=? LIMIT 1",
        ):
            cur = self.conn.execute(q, (song_id,))
            row = cur.fetchone()
            if row:
                break
        meta = SongMeta(row[0], row[1] or "", row[2] or "", row[3] or "", row[4] or "") if row else None
        self._cache[song_id] = meta
        return meta


def cache_api_candidates(meta: SongMeta, ext: str) -> List[str]:
    rid = meta.reserve8 or meta.reserve1
    if not rid:
        return []
    if ext == ".mgg":
        # 加密资源前缀（客户端 CSongURL 反编译 + API 实测）：
        #   O8M0 = 320k OGG；O4M0 = 128k/标准 OGG；O6M0 = 192k OGG；M8M0 = 320k MP3
        # 缓存文件不记录当时质量，逐个试，以解密后音频签名为准。
        return [f"O8M0{rid}.mgg", f"O4M0{rid}.mgg", f"O6M0{rid}.mgg",
                f"M8M0{rid}.mgg"]
    if ext == ".mflac":
        return [f"F0M0{rid}.mflac"]
    return []


# ----------------------------------------------------------------------------
# 歌单 / 我喜欢 / 在线下载
# ----------------------------------------------------------------------------

@dataclass
class PlaylistItem:
    tid: int
    dirid: int
    name: str
    song_num: int


def get_created_playlists(creds: Credentials) -> List[PlaylistItem]:
    # Win 客户端: GetPlaylistByUin；Mac 客户端: GetPlaylistInfoDiff（模块同名）
    method = "GetPlaylistByUin" if API_PLATFORM == "27" else "GetPlaylistInfoDiff"
    req = musicu(creds, "music.musicasset.PlaylistBaseRead",
                 method, {"uin": creds.uin, "v_cache": []})
    if req.get("code") not in (0, None):
        raise ApiError(f"获取创建歌单失败: code={req.get('code')}")
    out = []
    for p in (req.get("data") or {}).get("v_playlist") or []:
        out.append(PlaylistItem(tid=int(p.get("tid") or 0),
                                dirid=int(p.get("dirId") or 0),
                                name=str(p.get("dirName") or ""),
                                song_num=int(p.get("songNum") or 0)))
    return out


def get_collected_playlists(creds: Credentials) -> List[PlaylistItem]:
    # Win: GetPlaylistFavInfo；Mac: GetPlaylistInfoDiff
    method = "GetPlaylistFavInfo" if API_PLATFORM == "27" else "GetPlaylistInfoDiff"
    req = musicu(creds, "music.musicasset.PlaylistFavRead",
                 method, {"uin": creds.uin, "v_cache": []})
    if req.get("code") not in (0, None):
        raise ApiError(f"获取收藏歌单失败: code={req.get('code')}")
    out = []
    for p in (req.get("data") or {}).get("v_list") or []:
        out.append(PlaylistItem(tid=int(p.get("tid") or 0),
                                dirid=int(p.get("dirId") or 0),
                                name=str(p.get("name") or ""),
                                song_num=int(p.get("songnum") or 0)))
    return out


def get_playlist_detail(creds: Credentials, tid: int, max_songs: int = 0,
                        page_size: int = 50):
    """返回 (title, songs)。songs 每项含 mid/name/singer/album。"""
    songs: List[dict] = []
    title = ""
    begin = 0
    if API_PLATFORM == "27":
        module, method = "music.srfDissInfo.DissInfoForPc", "uniform_get_Dissinfo"
        param = {"disstid": tid, "song_num": page_size, "song_begin": begin}
    else:
        module, method = "music.srfDissInfo.DissInfo", "CgiGetDiss"
        param = {"disstid": tid, "dirid": 0, "host_uin": "0",
                 "login_uin": creds.uin, "song_num": page_size,
                 "song_begin": begin}
    while True:
        req = musicu(creds, module, method, param)
        if req.get("code") not in (0, None):
            raise ApiError(f"获取歌单详情失败: code={req.get('code')}")
        data = req.get("data") or {}
        if data.get("code") not in (0, None):
            raise ApiError(f"歌单详情业务错误: code={data.get('code')} "
                           f"msg={data.get('msg')}")
        di = data.get("dirinfo") or {}
        title = str(di.get("title") or title)
        batch = data.get("songlist") or []
        for s in batch:
            if s.get("mid"):
                songs.append(s)
            if max_songs and len(songs) >= max_songs:
                return title, songs[:max_songs]
        if max_songs and len(songs) >= max_songs:
            return title, songs[:max_songs]
        if not batch:
            return title, songs
        begin += len(batch)
        total = data.get("total_song_num")
        if isinstance(total, int) and total > 0:
            # Win 接口没有 hasmore 字段，用 total_song_num 判断是否翻页
            if begin >= total:
                return title, songs
        elif not data.get("hasmore"):
            return title, songs
        param["song_begin"] = begin


def song_display(song: dict) -> str:
    artists = "、".join(s.get("name", "") for s in song.get("singer") or [])
    album = (song.get("album") or {}).get("name", "")
    display = str(song.get("title") or "").strip() or song.get("name")
    return f"{artists} - {display} [{album}] ({song.get('mid')})"


def strip_musicex_footer(data: bytes) -> bytes:
    if len(data) >= 16 and data[-8:] == b"musicex\x00":
        try:
            size = struct.unpack("<I", data[-16:-12])[0]
            if 16 <= size <= len(data):
                return data[:len(data) - size]
        except Exception:  # noqa: BLE001
            pass
    return data


def download_song_bytes(ctx: BatchContext, song: dict, qualities: Sequence[str]):
    """按音质顺序尝试加密/普通下载，返回 (audio_bytes, ext, quality)。"""
    import urllib.error

    mid = song.get("mid") or ""
    if not mid:
        raise QmcError("歌曲缺少 mid")
    errors: List[str] = []
    for q in qualities:
        try:
            if q in QUALITY_ENCRYPTED:
                prefix, ext = QUALITY_ENCRYPTED[q]
                filename = f"{prefix}{mid}.{ext}"
                info = ctx.get_evkey_info(filename, mid)
                if info.get("ekey"):
                    raw = fetch_audio_from_urls(info)
                    raw = strip_musicex_footer(raw)
                    key = parse_ekey(info["ekey"])
                    out = qmc2_decrypt(raw, key)
                    sniff = sniff_audio_ext(out)
                    if sniff:
                        return bytes(out), sniff[1:], q
                    errors.append(f"{q}: 解密后签名校验失败")
                else:
                    # 服务端返回了 purl 但没有 ekey → 当作普通文件直接下载
                    raw = fetch_audio_from_urls(info)
                    sniff = sniff_audio_ext(raw)
                    if sniff:
                        return raw, sniff[1:], q
                    errors.append(f"{q}: 无 ekey 且下载内容签名校验失败")
            elif q in QUALITY_PLAIN:
                prefix, ext = QUALITY_PLAIN[q]
                filename = f"{prefix}{mid}.{ext}"
                info = ctx.get_vkey_info(filename, mid)
                raw = fetch_audio_from_urls(info)
                sniff = sniff_audio_ext(raw)
                if sniff:
                    return raw, sniff[1:], q
                errors.append(f"{q}: 下载内容签名校验失败")
            else:
                errors.append(f"{q}: 未知音质")
        except (ApiError, QmcError) as e:
            errors.append(f"{q}: {e}")
        except urllib.error.URLError as e:
            errors.append(f"{q}: 下载网络错误 {e}")
    hint = ""
    joined = "; ".join(errors)
    if re.search(r"104003|104011", joined):
        hint = "｜提示：104003/104011 表示账号无该歌曲可用资源（未购买付费单曲、版权限制或已下架），不是工具问题"
    raise QmcError("所有音质均失败 -> " + joined + hint)


def apply_tags(path: str, title: str, artist: str, album: str,
               song_mid: Optional[str] = None) -> bool:
    ffmpeg = tool_path("ffmpeg")
    if not ffmpeg:
        return False
    tmp = f"{path}.tag{Path(path).suffix}"  # 保留扩展名让 ffmpeg 推断容器格式
    cmd = [ffmpeg, "-v", "error", "-y", "-i", path, "-c", "copy",
           "-metadata", f"title={title}",
           "-metadata", f"artist={artist}"]
    if album:
        cmd += ["-metadata", f"album={album}"]
    if song_mid:
        # 指纹标签：下次重跑据此区分"同一首"与"同名不同版本"
        cmd += ["-metadata", f"{SONG_MID_TAG}={song_mid}"]
        if Path(path).suffix.lower() in (".m4a", ".mp4"):
            # mp4/m4a 默认丢弃自定义键，必须显式开启
            cmd += ["-movflags", "use_metadata_tags"]
    cmd += [tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=60)
        if r.returncode == 0 and os.path.exists(tmp):
            os.replace(tmp, path)
            return True
        if os.path.exists(tmp):
            os.remove(tmp)
    except Exception:  # noqa: BLE001
        if os.path.exists(tmp):
            os.remove(tmp)
    return False


def convert_audio(src_path: str, dst_ext: str) -> str:
    """用内置 ffmpeg 把 src_path 转成 dst_ext，返回转换后的临时文件路径。"""
    if dst_ext not in CONVERT_ARGS:
        raise QmcError(f"不支持的输出格式: {dst_ext}")
    ffmpeg = tool_path("ffmpeg")
    if not ffmpeg:
        raise QmcError("未找到 ffmpeg，无法转换格式")
    tmp = f"{src_path}.conv.{dst_ext}"  # 保留扩展名供 ffmpeg 推断容器
    cmd = [ffmpeg, "-v", "error", "-y", "-i", src_path,
           "-map_metadata", "0",  # 尽量保留标题/歌手/专辑/封面
           *CONVERT_ARGS[dst_ext], tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception as e:  # noqa: BLE001
        if os.path.exists(tmp):
            os.remove(tmp)
        raise QmcError(f"ffmpeg 转换异常: {e}") from e
    if r.returncode != 0 or not os.path.exists(tmp):
        if os.path.exists(tmp):
            os.remove(tmp)
        raise QmcError(f"ffmpeg 转换失败: {(r.stderr or b'').decode('utf-8', 'replace')[-300:]}")
    return tmp


def save_audio_with_conversion(audio: bytes, folder: Path, stem: str,
                               src_ext: str, want_ext: str,
                               overwrite: bool) -> Tuple[Path, str]:
    """写入音频；want_ext 非 auto 时用内置 ffmpeg 转换。

    返回 (最终路径, 备注)。一般转换失败会保留源格式并记录日志；
    但源是 Ogg 容器时不允许落盘 Ogg，转换失败直接抛错（见 OGG_CONTAINER_EXTS）。
    """
    final_ext = _dotless(src_ext if (not want_ext or want_ext == "auto") else want_ext)
    if final_ext in ("ogg", "opus") and not ALLOW_OGG:
        # 设置里不允许产出 Ogg：即使调用方显式要求 ogg/opus，也一律转 FLAC
        final_ext = "flac"
    out_path = folder / f"{stem}.{final_ext}"
    if final_ext == _dotless(src_ext):
        out_path.write_bytes(audio)
        return out_path, ""
    src_tmp = str(out_path) + f".src{_dotless(src_ext)}"
    Path(src_tmp).write_bytes(audio)
    try:
        conv_tmp = convert_audio(src_tmp, final_ext)
        os.replace(conv_tmp, out_path)
        os.remove(src_tmp)
        return out_path, f" 转{final_ext.upper()}"
    except QmcError as ce:
        if not ALLOW_OGG and src_ext in OGG_CONTAINER_EXTS and final_ext == "flac":
            # 不产出 Ogg：转失败宁可报错，也不退回去写 .ogg/.opus
            try:
                os.remove(src_tmp)
            except OSError:
                pass
            raise QmcError(f"Ogg 转 FLAC 失败，已放弃输出 Ogg：{ce}") from ce
        log_warning(f"{stem}: 转换失败，保留源格式: {ce}")
        fallback = folder / f"{stem}.{_dotless(src_ext)}"
        n = 1
        while fallback.exists() and not overwrite:
            fallback = folder / f"{stem} ({n}).{_dotless(src_ext)}"
            n += 1
        os.replace(src_tmp, fallback)
        return fallback, " 转换失败保留源格式"


def _expand_windows_vars(s: str) -> str:
    """Windows 风格 %VAR% 展开（os.path.expandvars 在 POSIX 上不处理）。"""
    def repl(m: "re.Match[str]") -> str:
        return os.environ.get(m.group(1), m.group(0))
    return re.sub(r"%([^%]+)%", repl, s)


def normalize_user_path(raw: str) -> str:
    """把用户输入的各种路径写法规范化为本机可用的路径字符串。

    支持：单/双引号与中文引号包裹、shell 转义空格(\\ )、file:// URL、
    ~ 与 $VAR/%VAR% 环境变量、/volumes 大小写、Windows 正反斜杠与 UNC。
    不会破坏合法存在的含反斜杠路径（Mac 上反斜杠是合法文件名字符）。
    """
    s = (raw or "").strip().strip("\r\n")
    for a, b in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")):
        if len(s) >= 2 and s[0] == a and s[-1] == b:
            s = s[1:-1]
            break
    if s[:7].lower() == "file://":
        try:
            from urllib.parse import unquote, urlparse
            u = urlparse(s)
            s = unquote(u.path or "")
            if u.netloc and u.netloc.lower() != "localhost":
                s = f"//{u.netloc}{s}"  # 还原 UNC 风格
        except Exception:  # noqa: BLE001
            pass
    if IS_WINDOWS:
        s = _expand_windows_vars(s)
    s = os.path.expandvars(s)
    s = os.path.expanduser(s)
    if not IS_WINDOWS:
        if s.startswith("/volumes/"):
            s = "/Volumes/" + s[len("/volumes/"):]
        # shell 转义还原：仅当“字面路径”不存在时才还原，避免误伤合法反斜杠文件名
        if "\\ " in s and not os.path.exists(s):
            for esc, ch in (("\\ ", " "), ("\\(", "("), ("\\)", ")"),
                            ("\\[", "["), ("\\]", "]"), ("\\&", "&"),
                            ("\\'", "'"), ('\\"', '"')):
                s = s.replace(esc, ch)
    return s


def probe_writable_dir(path: str) -> None:
    """确认目录可创建且可写；失败抛 OSError。"""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    probe = p / ".qqmusic_write_test"
    probe.write_bytes(b"ok")
    probe.unlink()


def _dotless(ext: str) -> str:
    """规范化扩展名：去掉前导点，统一内部用不带点的扩展名拼接文件名。"""
    return ext[1:] if ext and ext.startswith(".") else ext


def sanitize_name(name: str, max_len: int = 120) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = "unnamed"
    return name[:max_len].rstrip()


def pick_output_path(out_dir: str, source: Path, title: Optional[str],
                     ext: str, in_place: bool) -> str:
    if in_place:
        base = source.parent
        stem = source.name.rsplit(".", 1)[0]
    else:
        base = Path(out_dir)
        stem = sanitize_name(title) if title else source.name.rsplit(".", 1)[0]
    base.mkdir(parents=True, exist_ok=True)
    return str(base / f"{stem}.{_dotless(ext)}")


@dataclass
class Result:
    path: str
    status: str
    message: str = ""
    output: str = ""
    duration: Optional[float] = None


class BatchContext:
    def __init__(self, opts: argparse.Namespace):
        self.opts = opts
        self.creds: Optional[Credentials] = None
        self.db: Optional[SongDb] = None
        self.evkey_cache: Dict[Tuple[str, str], dict] = {}
        self.vkey_cache: Dict[Tuple[str, str], dict] = {}
        self.api_calls = 0
        self.stop = False
        self.stop_reason = ""

    def get_creds(self) -> Credentials:
        if self.creds is None:
            self.creds = load_credentials(self.opts)
        return self.creds

    def get_db(self) -> SongDb:
        if self.db is None:
            if not os.path.exists(self.opts.db):
                raise QmcError(f"歌曲数据库不存在: {self.opts.db}")
            self.db = SongDb(self.opts.db)
        return self.db

    def _api_wait(self):
        if self.opts.delay > 0:
            time.sleep(self.opts.delay)

    def _api_with_creds(self, caller):
        """调用 API；Win 内存中可能有多个 authst，失败时自动轮换候选。"""
        creds = self.get_creds()
        last: Optional[Exception] = None
        while True:
            try:
                info = caller(creds)
            except ApiError as e:
                last = e
                if creds.candidates:
                    creds.authst = creds.candidates.pop(0)
                    continue
                if re.search(r"500001|authst", str(e)):
                    self.stop = True
                    self.stop_reason = str(e)
                    log_warning(f"authst 失效，停止后续任务: {e}")
                raise
            self.api_calls += 1
            self._api_wait()
            return info

    def get_evkey_info(self, filename: str, songmid: str) -> dict:
        key = (filename, songmid)
        if key not in self.evkey_cache:
            if self.opts.no_api:
                raise QmcError(f"--no-api 模式下无法为 {filename} 获取 ekey")
            self.evkey_cache[key] = self._api_with_creds(
                lambda c: call_get_evkey(c, filename, songmid))
        return self.evkey_cache[key]

    def get_ekey(self, filename: str, songmid: str) -> str:
        return self.get_evkey_info(filename, songmid)["ekey"]

    def get_vkey_info(self, filename: str, songmid: str) -> dict:
        key = (filename, songmid)
        if key not in self.vkey_cache:
            if self.opts.no_api:
                raise QmcError(f"--no-api 模式下无法为 {filename} 获取播放地址")
            self.vkey_cache[key] = self._api_with_creds(
                lambda c: call_get_vkey(c, filename, songmid))
        return self.vkey_cache[key]

    def close(self):
        if self.db is not None:
            self.db.close()


def decrypt_with_ekey_candidates(data: bytes, candidates: List[Tuple[str, str]],
                                 ctx: BatchContext) -> bytes:
    attempts: List[str] = []
    for filename, songmid in candidates:
        try:
            ekey = ctx.get_ekey(filename, songmid)
            key = parse_ekey(ekey)
            out = qmc2_decrypt(data, key)
            if sniff_audio_ext(out):
                return out
            attempts.append(f"{filename}: 解密结果签名校验失败")
        except Exception as e:  # noqa: BLE001
            attempts.append(f"{filename}: {e}")
    raise QmcError("所有候选 ekey 均失败 -> " + "; ".join(attempts))


def info_line(path: str, data: bytes, info: FileInfo) -> str:
    bits = [f"kind={info.kind}", f"ext={info.ext}", f"audio_len={info.audio_len}"]
    if info.song_id:
        bits.append(f"song_id={info.song_id}")
    if info.media_mid:
        bits.append(f"media_mid={info.media_mid}")
    if info.api_filename:
        bits.append(f"api_filename={info.api_filename}")
    for k, v in info.details.items():
        bits.append(f"{k}={v}")
    return f"{path}: " + ", ".join(bits)


def process_file(path: str, ctx: BatchContext, idx: int, total: int) -> Result:
    opts = ctx.opts
    src = Path(path)
    try:
        data = src.read_bytes()
        info = parse_file(data, path)
        if opts.info:
            print(info_line(path, data, info))
            return Result(path, "info", "")
        if opts.dry_run:
            print(f"[dry-run] {path} -> kind={info.kind}")
            return Result(path, "dry-run", "")

        # 元数据（标题/API 参数）优先用歌曲 ID 查库
        if info.kind == "cache" and info.song_id is None:
            m = re.match(r"^(\d+)-\d+\.", src.name)
            if m:
                info.song_id = int(m.group(1))
        meta: Optional[SongMeta] = None
        if info.song_id is not None:
            try:
                meta = ctx.get_db().get(info.song_id)
            except QmcError:
                meta = None

        title = f"{meta.singer} - {meta.name}".strip(" -") if meta else None

        # 重跑时先按后缀猜输出路径，已存在则直接 SKIP（省一次 API/解密）
        # 严格版（不允许 Ogg）里 Ogg 源预期产出 .flac；允许版仍预期 .ogg
        _guess = {
            ".mgg": ".ogg", ".mgg0": ".ogg", ".mgg1": ".ogg", ".mggl": ".ogg",
            ".qmc2": ".ogg", ".qmcogg": ".ogg",
            ".mflac": ".flac", ".mflac0": ".flac", ".mflac1": ".flac",
            ".qmcflac": ".flac", ".bkcflac": ".flac",
            ".qmc0": ".mp3", ".qmc3": ".mp3", ".bkcmp3": ".mp3",
            ".tkm": ".m4a",
        }.get(info.ext)
        if _guess == ".ogg" and not ALLOW_OGG:
            _guess = ".flac"
        _want = str(getattr(opts, "out_format", "auto") or "auto")
        if _want != "auto":
            _guess = _want  # 指定了转换格式，按目标扩展名判断是否已转换过
        if _guess and not opts.overwrite:
            _cand = pick_output_path(
                opts.out_dir if not opts.in_place else str(src.parent),
                src, title, _guess, opts.in_place)
            if os.path.exists(_cand):
                print(f"[{idx}/{total}] SKIP {path}  输出已存在: {_cand}")
                return Result(path, "skip", f"输出已存在: {_cand}")

        if info.kind == "musicex":
            assert info.api_filename and info.media_mid
            ekey = ctx.get_ekey(info.api_filename, info.media_mid)
            out = qmc2_decrypt(data[:info.audio_len], parse_ekey(ekey))
        elif info.kind in ("qtag", "v1"):
            assert info.ekey is not None
            out = qmc2_decrypt(data[:info.audio_len], parse_ekey(info.ekey))
        elif info.kind == "static":
            out = bytearray(data[:info.audio_len])
            StaticCipher().decrypt(out, 0)
        elif info.kind == "win_cache":
            # Win duty 缓存：文件名自带质量前缀 + mid，无 footer、无需数据库
            assert info.api_filename and info.media_mid
            out = decrypt_with_ekey_candidates(
                data[:info.audio_len],
                [(info.api_filename, info.media_mid)],
                ctx,
            )
        elif info.kind == "cache":
            if info.song_id is None or meta is None:
                raise QmcError("iMusic 缓存文件无 footer，且无法从文件名/数据库取到歌曲 ID")
            candidates = cache_api_candidates(meta, info.ext)
            if not candidates:
                raise QmcError("数据库缺少 K_SONG_RESERVE8/1，无法构造 API 文件名")
            out = decrypt_with_ekey_candidates(
                data[:info.audio_len],
                [(c, meta.reserve1 or meta.reserve8) for c in candidates],
                ctx,
            )
        else:  # pragma: no cover
            raise QmcError(f"未知类型 {info.kind}")

        out_ext = sniff_audio_ext(out)
        if out_ext is None:
            head = bytes(out[:16]).hex()
            raise QmcError(f"解密结果未通过音频签名校验，头部: {head}")
        if out_ext == ".mp3" and info.ext in (".mflac", ".qmcflac", ".bkcflac"):
            raise QmcError(f"期望无损文件却得到 MP3 签名（{out_ext}），可能用错 ekey")

        want_ext = str(getattr(opts, "out_format", "auto") or "auto")
        # 不允许产出 Ogg 时：显式选了 ogg/opus 也改产 FLAC
        if want_ext in ("ogg", "opus") and not ALLOW_OGG:
            want_ext = "flac"
        # Ogg 容器（Vorbis/Opus）兼容性差，不产出 .ogg/.opus，统一转 FLAC
        if want_ext == "auto" and out_ext in OGG_CONTAINER_EXTS and not ALLOW_OGG:
            want_ext = "flac"
        final_ext = _dotless(out_ext if want_ext == "auto" else want_ext)
        base_dir = Path(opts.out_dir if not opts.in_place else str(src.parent))
        stem = (src.name.rsplit(".", 1)[0] if opts.in_place
                else (sanitize_name(title) if title else src.name.rsplit(".", 1)[0]))
        cand = base_dir / f"{stem}.{final_ext}"
        if cand.exists() and not opts.overwrite:
            print(f"[{idx}/{total}] SKIP {path}  输出已存在: {cand}")
            return Result(path, "skip", f"输出已存在: {cand}")
        base_dir.mkdir(parents=True, exist_ok=True)
        out_path, note = save_audio_with_conversion(
            bytes(out), base_dir, stem, out_ext, want_ext, opts.overwrite)
        out_path = str(out_path)

        dur = ffprobe_duration(out_path) if not opts.no_ffprobe else None
        msg = f"{Path(out_path).suffix[1:].upper()} {os.path.getsize(out_path)}B{note}"
        if dur is not None:
            msg += f" {dur:.1f}s"
        print(f"[{idx}/{total}] OK  {out_path}  ({msg})")
        return Result(path, "ok", msg, out_path, dur)

    except QmcError as e:
        print(f"[{idx}/{total}] FAIL {path}  {e}", file=sys.stderr)
        log_error(f"[{idx}/{total}] FAIL {path}  {e}")
        return Result(path, "fail", str(e))
    except Exception as e:  # noqa: BLE001
        print(f"[{idx}/{total}] FAIL {path}  未预期错误: {e!r}", file=sys.stderr)
        log_error(f"[{idx}/{total}] FAIL {path}  未预期错误: {e!r}", exc_info=True)
        return Result(path, "fail", repr(e))


def discover(inputs: Sequence[str], recursive: bool) -> List[str]:
    files: List[str] = []
    lib = default_library_dir()
    library_abs = os.path.abspath(lib) if lib else ""
    for item in inputs:
        if os.path.isfile(item):
            files.append(item)
        elif os.path.isdir(item):
            # iMusic 库是两层目录结构，默认也递归
            do_walk = recursive or os.path.abspath(item) == library_abs
            if do_walk:
                for root, _dirs, names in os.walk(item):
                    for n in sorted(names):
                        if Path(n).suffix.lower() in SUPPORTED_EXTS:
                            files.append(os.path.join(root, n))
            else:
                for n in sorted(os.listdir(item)):
                    p = os.path.join(item, n)
                    if os.path.isfile(p) and Path(n).suffix.lower() in SUPPORTED_EXTS:
                        files.append(p)
    return sorted(set(os.path.abspath(f) for f in files))


def discover_audio(inputs: Sequence[str], recursive: bool) -> List[str]:
    """收集普通音频文件（用于独立格式转换）。"""
    files: List[str] = []
    for item in inputs:
        if os.path.isfile(item):
            if Path(item).suffix.lower() in PLAIN_AUDIO_EXTS:
                files.append(item)
        elif os.path.isdir(item):
            if recursive:
                for root, _dirs, names in os.walk(item):
                    for n in sorted(names):
                        if Path(n).suffix.lower() in PLAIN_AUDIO_EXTS:
                            files.append(os.path.join(root, n))
            else:
                for n in sorted(os.listdir(item)):
                    p = os.path.join(item, n)
                    if os.path.isfile(p) and Path(n).suffix.lower() in PLAIN_AUDIO_EXTS:
                        files.append(p)
    return sorted(set(os.path.abspath(f) for f in files))


def convert_file_list(files: Sequence[str], opts: argparse.Namespace) -> Tuple[int, int, int]:
    """把文件列表转换为 opts.out_format，返回 (成功, 跳过, 失败)。"""
    out_dir = Path(opts.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ok = fail = skip = 0
    for i, f in enumerate(files, 1):
        try:
            src = Path(f)
            src_ext = src.suffix.lower()
            if src_ext == f".{opts.out_format}":
                print(f"[{i}/{len(files)}] SKIP {src.name}（已是目标格式）")
                skip += 1
                continue
            dst = out_dir / f"{sanitize_name(src.stem)}.{_dotless(opts.out_format)}"
            if dst.exists() and not opts.overwrite:
                print(f"[{i}/{len(files)}] SKIP {src.name}（输出已存在: {dst}）")
                skip += 1
                continue
            conv_tmp = convert_audio(str(src), opts.out_format)
            os.replace(conv_tmp, dst)
            dur = ffprobe_duration(str(dst)) if not opts.no_ffprobe else None
            msg = f"{opts.out_format.upper()} {os.path.getsize(dst)}B"
            if dur is not None:
                msg += f" {dur:.1f}s"
            print(f"[{i}/{len(files)}] OK  {dst}  ({msg})")
            log_info(f"转换成功: {src} -> {dst}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            print(f"[{i}/{len(files)}] FAIL {f}  {e}", file=sys.stderr)
            log_error(f"转换失败 {f}: {e!r}", exc_info=not isinstance(e, QmcError))
            fail += 1
    return ok, skip, fail


def run_convert_mode(opts: argparse.Namespace) -> int:
    """独立格式转换：把普通音频文件用内置 ffmpeg 转成 --format 指定格式。"""
    if opts.out_format == "auto":
        print("[错误] 独立转换模式必须指定 --format（如 --format mp3）", file=sys.stderr)
        return 2
    if not opts.paths:
        print("[错误] 请指定要转换的文件或目录", file=sys.stderr)
        return 2
    files = discover_audio(opts.paths, opts.recursive)
    if not files:
        print("没有找到可转换的音频文件。")
        return 0
    try:
        probe_writable_dir(opts.out_dir)
    except OSError as e:
        print(f"[错误] 输出目录不可写: {opts.out_dir} -> {e}", file=sys.stderr)
        return 1
    ok, skip, fail = convert_file_list(files, opts)
    print(f"\n转换完成: 成功 {ok}, 跳过 {skip}, 失败 {fail}, 输出目录 {opts.out_dir}")
    return 1 if fail else 0


def run_self_test() -> None:
    print("== self-test ==")

    # 1. TC-TEA ECB / CBC 官方测试向量（jixunmoe/tc_tea_rust）
    t = _tea_ecb_decrypt(
        int.from_bytes(bytes.fromhex("56276ba980b9ec16"), "big"),
        [0x01020304, 0x05060708, 0x090A0B0C, 0x0D0E0F00],
    )
    assert t.to_bytes(8, "big") == bytes(range(1, 9)), "ECB 向量失败"
    assert tc_tea_decrypt(
        bytes.fromhex("91095162e3f5b6dc6b414b50d1a5b84ec50d0c1b1196fd3c"),
        bytes.fromhex("31323334353637384142434445464748"),
    ) == bytes(range(1, 9)), "CBC 向量失败"
    print("  TC-TEA (16轮, tweaked CBC): OK")

    # 2. simpleMakeKey
    assert simple_make_key(106, 8) == bytes.fromhex("695646382b20150b")
    print("  simpleMakeKey: OK")

    # 3. EncV1 / EncV2 ekey 包装往返
    import random as _random
    rnd = _random.Random(42)
    header = bytes(rnd.randrange(256) for _ in range(8))
    body_plain = bytes(rnd.randrange(256) for _ in range(300))
    tea_key = derive_tea_key(header)
    encv1_raw = header + tc_tea_encrypt(body_plain, tea_key)
    encv1_b64 = base64.b64encode(encv1_raw).decode()
    assert parse_ekey(encv1_b64) == header + body_plain, "EncV1 往返失败"
    stage = tc_tea_encrypt(tc_tea_encrypt(encv1_b64.encode(), ENCV2_STAGE2_KEY),
                           ENCV2_STAGE1_KEY)
    encv2 = base64.b64encode(ENCV2_PREFIX + stage).decode()
    assert parse_ekey(encv2) == header + body_plain, "EncV2 往返失败"
    print("  ekey EncV1 / EncV2 往返: OK")

    # 4. Map / RC4 加解密往返
    for key, expect_rc4 in ((bytes(rnd.randrange(256) for _ in range(128)), False),
                            (header + body_plain, True)):
        plain = b"OggS\x00\x02" + bytes(rnd.randrange(256) for _ in range(4096))
        cipher = make_qmc2_cipher(key)
        buf = bytearray(plain)
        cipher.decrypt(buf, 0)
        cipher2 = make_qmc2_cipher(key)
        cipher2.decrypt(buf, 0)
        assert bytes(buf) == plain, f"{'RC4' if expect_rc4 else 'Map'} 往返失败"
        assert isinstance(cipher, RC4Cipher) == expect_rc4
    print("  QMC2 Map / RC4 往返: OK")

    # 5. QTag / V1 样本生成与解析解密
    plain_ogg = b"OggS\x00\x02\x00\x00" + bytes(rnd.randrange(256) for _ in range(8192))
    key_rc4 = header + body_plain
    ciphertext = qmc2_decrypt(plain_ogg, key_rc4)
    ekey_b64 = encv1_b64.encode()
    # QTag: [key,songid,ver][u32 BE len]["QTag"]
    meta_block = ekey_b64 + b",123456,2"
    qtag = bytes(ciphertext) + meta_block + struct.pack(">I", len(meta_block)) + b"QTag"
    info = parse_file(qtag, "sample.mggl")
    assert info.kind == "qtag" and info.song_id == 123456
    assert qmc2_decrypt(qtag[:info.audio_len], parse_ekey(info.ekey)) == plain_ogg
    # V1: [cipher][key][u32 LE len]
    v1 = bytes(ciphertext) + ekey_b64 + struct.pack("<I", len(ekey_b64))
    info = parse_file(v1, "sample.mgg")
    assert info.kind == "v1"
    assert qmc2_decrypt(v1[:info.audio_len], parse_ekey(info.ekey)) == plain_ogg
    print("  QTag / V1 尾块解析+解密: OK")

    # 6. QMC1 Static 往返（static 文件无尾部，需保证末 4 字节密文不会误判成 V1 key 长度）
    plain_mp3 = b"ID3\x03\x00" + bytes(rnd.randrange(256) for _ in range(4096))
    ct = bytearray(plain_mp3)
    StaticCipher().decrypt(ct, 0)
    while struct.unpack("<I", bytes(ct[-4:]))[0] <= 0x400:
        plain_mp3 = plain_mp3[:-1] + bytes([(plain_mp3[-1] + 1) & 0xFF])
        ct = bytearray(plain_mp3)
        StaticCipher().decrypt(ct, 0)
    info = parse_file(bytes(ct), "sample.qmc3")
    assert info.kind == "static"
    out = bytearray(ct[:info.audio_len])
    StaticCipher().decrypt(out, 0)
    assert bytes(out) == plain_mp3
    print("  QMC1 Static: OK")

    # 7. musicex footer 解析
    footer = bytearray(0xC0)
    struct.pack_into("<I", footer, 0x00, 337457358)
    struct.pack_into("<I", footer, 0x04, 2)
    struct.pack_into("<I", footer, 0x08, 2)
    for off, s in ((0x0C, "001WZk3f29SpSn"), (0x48, "O4M0001WZk3f29SpSn.mgg")):
        footer[off:off + len(s) * 2] = s.encode("utf-16-le")
    footer[0xB0:0xB4] = struct.pack("<I", 0xC0)
    footer[0xB4:0xB8] = struct.pack("<I", 1)
    footer[0xB8:0xC0] = b"musicex\x00"
    fake = b"\x00" * 64 + bytes(footer)
    info = parse_file(fake, "sample.mgg")
    assert info.kind == "musicex"
    assert info.song_id == 337457358 and info.media_mid == "001WZk3f29SpSn"
    assert info.api_filename == "O4M0001WZk3f29SpSn.mgg"
    print("  musicex footer 解析: OK")

    # 8. Win duty 缓存文件名解析
    info = parse_file(b"\x00" * 64, "O4M0001WZk3f29SpSn.mgg")
    assert info.kind == "win_cache"
    assert info.media_mid == "001WZk3f29SpSn"
    assert info.api_filename == "O4M0001WZk3f29SpSn.mgg"
    info = parse_file(b"\x00" * 64, "F0M0002RELDn2XQBlT.mflac")
    assert info.kind == "win_cache" and info.media_mid == "002RELDn2XQBlT"
    info = parse_file(b"\x00" * 64, "391934297-13.mgg")
    assert info.kind == "cache"
    print("  Win duty 缓存文件名解析: OK")

    # 9. 版本比较 / 更新地址拼装
    assert parse_version("v1.2.0") == (1, 2, 0)
    assert parse_version("1.3") == (1, 3)
    assert version_newer("v1.3.1", "1.3.0") is True
    assert version_newer("v1.2.0", "1.3.0") is False
    assert version_newer("v1.3", "1.3.0") is False   # 缺位当 0，不算更新
    assert version_newer("", "1.3.0") is False
    assert mirror_urls("https://github.com/x/y")[0].endswith("https://github.com/x/y")
    assert all(u.endswith("https://github.com/x/y") for u in mirror_urls("https://github.com/x/y"))
    print("  版本比较 / 镜像拼装: OK")

    # 10. iQmc 路径与遗留文件清理（dry-run，不真的动文件）
    assert iqmc_cache_dir().endswith(os.path.join("QQMusicMac", "iQmc"))
    assert cleanup_legacy_binaries(dry_run=True) is not None
    print("  iQmc 路径 / 遗留清理(dry-run): OK")

    # 11. 同名不同版本：指纹标签 + 字节比对（真实「我们在场 vs 和声伴奏」的形态）
    ffmpeg_bin, ffprobe_bin = tool_path("ffmpeg"), tool_path("ffprobe")
    if not (ffmpeg_bin and ffprobe_bin):
        print("  同名不同版本判定: SKIP（缺 ffmpeg/ffprobe）")
    else:
        import shutil
        import tempfile
        stem = "周深、王者荣耀 - 我们在场"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "seed.flac"
            subprocess.run([ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "sine=frequency=440:duration=4", str(src)],
                           check=True, capture_output=True)
            audio_a = src.read_bytes()

            tagged = root / f"{stem}.flac"           # 带指纹标签（本版本写出的文件）
            shutil.copyfile(src, tagged)
            assert apply_tags(str(tagged), "我们在场 (和声伴奏)", "周深、王者荣耀", "", "MID_A")
            song_a = {"mid": "MID_A"}
            song_b = {"mid": "MID_B"}
            # a) 指纹一致 → 同一首
            assert existing_is_same_song(str(tagged), "MID_A", audio_a) is True
            assert resolve_download_path(root, stem, "flac", song_a, False, audio_a)[1] == "exists"
            # b) 指纹不同 → 另存序号（带标签的文件不参与字节比对）
            assert existing_is_same_song(str(tagged), "MID_B", audio_a) is False
            path_b, state_b = resolve_download_path(root, stem, "flac", song_b, False, audio_a)
            assert state_b == "new" and path_b.name == f"{stem} (2).flac", (path_b, state_b)

            legacy = root / "legacy"
            legacy.mkdir()
            shutil.copyfile(src, legacy / f"{stem}.flac")   # 老文件：无指纹标签
            # c) 无标签 + 字节完全一致 → 同一首
            assert resolve_download_path(legacy, stem, "flac", song_a, False, audio_a)[1] == "exists"
            # d) 无标签 + 音频内容不同（同样的时长，但 PCM 不同）→ 另一版本，换序号存
            other = root / "other.flac"
            subprocess.run([ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi",
                            "-i", "sine=frequency=880:duration=4", str(other)],
                           check=True, capture_output=True)
            audio_b = other.read_bytes()
            assert audio_b != audio_a
            path_d, state_d = resolve_download_path(legacy, stem, "flac", song_b, False, audio_b)
            assert state_d == "new" and path_d.name == f"{stem} (2).flac", (path_d, state_d)
            # d2) 老文件被 ffmpeg 重写过标签（字节不同、PCM 相同）→ 仍判为同一首
            remixed = legacy / "remixed.flac"
            subprocess.run([ffmpeg_bin, "-v", "error", "-y",
                            "-i", str(legacy / f"{stem}.flac"), "-c", "copy",
                            "-metadata", "title=我们在场", str(remixed)],
                           check=True, capture_output=True)
            assert remixed.read_bytes() != audio_a
            assert existing_is_same_song(str(remixed), "MID_B", audio_a) is True
            # e) 覆盖模式：同一首 → overwrite
            assert resolve_download_path(legacy, stem, "flac", song_a, True, audio_a)[1] == "overwrite"
        print("  同名不同版本判定（指纹标签 + PCM 比对）: OK")

    # 12) 设置文件读写 + Ogg 开关联动
    _cfg_backup = dict(CONFIG)
    try:
        config_set("allow_ogg", True)
        set_allow_ogg(True)
        assert CONFIG["allow_ogg"] is True
        assert ALLOW_OGG is True
        assert load_config()["allow_ogg"] is True, "设置没有落盘"
        assert "ogg" in visible_formats() and "opus" in visible_formats()
        set_allow_ogg(False)
        assert ALLOW_OGG is False
        assert "ogg" not in visible_formats(), "不允许 Ogg 时下拉里不该有 ogg"
        assert save_config(CONFIG) is True
        # 深色模式三态：None 跟随系统、True/False 固定，且能正确落盘回读
        assert "dark_mode" in CONFIG_DEFAULTS
        config_set("dark_mode", None)
        assert load_config()["dark_mode"] is None, "跟随系统（null）没有保存成 null"
        assert isinstance(resolve_dark_mode(), bool), "resolve_dark_mode 必须返回布尔"
        config_set("dark_mode", True)
        assert load_config()["dark_mode"] is True
        assert resolve_dark_mode() is True, "固定深色时不该跟随系统"
        config_set("dark_mode", False)
        assert resolve_dark_mode() is False, "固定浅色时不该跟随系统"
        print("  设置读写 / Ogg 开关: OK")
    finally:
        # 还原成自测前的设置，别把用户的勾选改掉
        CONFIG.clear()
        CONFIG.update(_cfg_backup)
        set_allow_ogg(bool(_cfg_backup.get("allow_ogg", False)), persist=False)
        save_config(CONFIG)

    # 13) 「删除原文件」与安装残留清理的落盘逻辑
    import tempfile as _tf

    with _tf.TemporaryDirectory() as _td:
        _p = Path(_td)
        _src = _p / "a.mflac"
        _src.write_bytes(b"x")
        _out = _p / "a.flac"
        _out.write_bytes(b"y")
        # 没勾选 → 不动
        assert remove_source_after_ok(str(_src), str(_out), False) is None
        assert _src.exists()
        # 输出就是源本身 → 不动（防误删）
        assert remove_source_after_ok(str(_src), str(_src), True) is None
        assert _src.exists()
        # 勾选 + 输出不同 → 移进废纸篓
        _tb = os.path.join(os.path.expanduser("~"), ".Trash")
        _before = set(os.listdir(_tb)) if os.path.isdir(_tb) else set()
        _moved = remove_source_after_ok(str(_src), str(_out), True)
        assert _moved == str(_src) and not _src.exists(), "勾选后应删掉原文件"
        # 清掉自测本身塞进废纸篓的样本（只删本次新增的，不碰用户已有文件）
        if os.path.isdir(_tb):
            for _n in set(os.listdir(_tb)) - _before:
                try:
                    os.remove(os.path.join(_tb, _n))
                except OSError:
                    pass

        # 安装残留识别：只认已知文件，别的不碰
        _inst = _p / "inst"
        _inst.mkdir()
        for _n in ("README.md", "Open-GUI.command", "SHA256SUMS.txt", "我的歌.mflac"):
            (_inst / _n).write_bytes(b"z")
        (_inst / "QQMusicDecrypt-UI.app").mkdir()
        _got = {os.path.basename(x) for x in install_leftovers(str(_inst))}
        assert _got == {"README.md", "Open-GUI.command", "SHA256SUMS.txt",
                        "QQMusicDecrypt-UI.app"}, _got
        assert "我的歌.mflac" not in _got, "数据库/音频文件绝不能被当成残留"
        print("  删除原文件 / 安装残留识别: OK")

    print("== 全部自测通过 ==")


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="QQ 音乐 QMC 加密音频批量解密工具（仅限个人合法备份）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("paths", nargs="*",
                   help="文件或目录；缺省时扫描 ~/Downloads 与 QQ 音乐 iMusic 缓存库")
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="输出目录")
    p.add_argument("--in-place", action="store_true", help="输出到源文件同目录")
    p.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出")
    p.add_argument("--recursive", action="store_true", help="目录递归扫描")
    p.add_argument("--limit", type=int, default=0, help="最多处理 N 个文件（0=不限）")
    p.add_argument("--dry-run", action="store_true", help="只打印识别结果，不调 API 不写文件")
    p.add_argument("--info", action="store_true", help="只打印每个文件的格式信息")
    p.add_argument("--no-api", action="store_true", help="禁用 API（只能解内嵌 ekey/静态格式）")
    p.add_argument("--no-ffprobe", action="store_true", help="不用 ffprobe 验证时长")
    p.add_argument("--delay", type=float, default=0.15, help="每次 API 成功后的间隔秒数")
    p.add_argument("--db", default=DEFAULT_DB, help="QQ 音乐 sqlite 数据库路径")
    p.add_argument("--prefs", default=None,
                   help="Mac: 偏好 plist 路径；Win: QQMusicServiceConfig.ini 路径")
    p.add_argument("--uin", default=None, help="手动指定 uin（跳过自动凭据）")
    p.add_argument("--authst", default=None, help="手动指定 authst（跳过自动凭据）")
    p.add_argument("--platform", default="auto", choices=["auto", "20", "27"],
                   help="API platform 参数：auto 自动检测（Win=27, Mac=20）")
    p.add_argument("--list-playlists", action="store_true",
                   help="列出当前账号的创建歌单和收藏歌单后退出")
    p.add_argument("--playlist", action="append", type=int, default=[],
                   help="下载指定歌单（传 tid，可重复；先 --list-playlists 查看）")
    p.add_argument("--favorites", action="store_true",
                   help="下载「我喜欢」列表（dirId=201）")
    p.add_argument("--quality", default=DEFAULT_QUALITY,
                   help="下载音质优先级，逗号分隔：flac,320,192,128,m4a,mp3-128,mp3-320")
    p.add_argument("--format", dest="out_format", default="auto",
                   choices=sorted(OUTPUT_FORMATS),
                   help="输出格式（下载/本地解密转换用；auto=保持源格式，其余用内置 ffmpeg 转换）")
    p.add_argument("--convert", action="store_true",
                   help="独立格式转换模式：把 paths 中的普通音频转为 --format 指定格式")
    p.add_argument("--tag", dest="tag", action="store_true", default=True,
                   help="用 ffmpeg 写入标题/歌手/专辑标签（默认开，失败不报错）")
    p.add_argument("--no-tag", dest="tag", action="store_false",
                   help="不写音频标签")
    p.add_argument("-i", "--interactive", action="store_true",
                   help="进入交互式菜单")
    p.add_argument("--log-file", default=None,
                   help="报错日志文件（默认 <输出目录>/qqmusic_decrypt.log）")
    p.add_argument("--proxy", default=None,
                   help="HTTP(S) 代理（如 http://127.0.0.1:10808）；默认绕过系统代理")
    p.add_argument("--debug-tools", action="store_true",
                   help="打印内置 ffmpeg/ffprobe 定位与版本后退出")
    p.add_argument("--self-test", action="store_true", help="运行内置自测后退出")
    p.add_argument("-V", "--version", action="store_true",
                   help="打印版本号后退出")
    p.add_argument("--simple", action="store_true",
                   help="简化版：处理当前目录，输出 ~/Music/QQMusicDecrypted/，完成按 Enter 退出")
    p.add_argument("--gui", action="store_true",
                   help="图形界面：选目录、点开始、看进度和日志")
    return p


def parse_qualities(spec: str) -> List[str]:
    known = set(QUALITY_ENCRYPTED) | set(QUALITY_PLAIN)
    out = []
    for item in spec.split(","):
        q = item.strip().lower()
        if not q:
            continue
        if q not in known:
            raise QmcError(f"未知音质 {q!r}，可选: {', '.join(sorted(known))}")
        if q not in out:
            out.append(q)
    if not out:
        raise QmcError("音质列表为空")
    return out


def print_playlists(creds: Credentials) -> None:
    created = get_created_playlists(creds)
    collected = get_collected_playlists(creds)
    print(f"创建的歌单 ({len(created)}):")
    for p in created:
        print(f"  tid={p.tid:<12} dirId={p.dirid:<4} {p.name}  ({p.song_num} 首)")
    print(f"收藏的歌单 ({len(collected)}):")
    for p in collected:
        print(f"  tid={p.tid:<12} dirId={p.dirid:<4} {p.name}  ({p.song_num} 首)")


def download_playlist_songs(ctx: BatchContext, tid: int, default_name: str,
                            results: List[Result]) -> None:
    opts = ctx.opts
    creds = ctx.get_creds()
    qualities = parse_qualities(opts.quality)
    title, songs = get_playlist_detail(creds, tid, max_songs=opts.limit)
    folder = Path(opts.out_dir) / sanitize_name(title or default_name)
    print(f"歌单「{title or default_name}」: {len(songs)} 首 -> {folder}")
    if opts.dry_run:
        for i, s in enumerate(songs, 1):
            print(f"  [dry-run] {i}/{len(songs)} {song_display(s)}")
        return
    try:
        probe_writable_dir(str(folder))
    except OSError as e:
        if isinstance(e, PermissionError) and str(folder).startswith("/Volumes/"):
            raise QmcError(
                f"输出目录被 macOS 隐私权限拦截: {folder}\n"
                f"  原因: {e}\n"
                f"  修复（任选其一）:\n"
                f"    1) 双击包内的 Start-Mac.command 启动（经终端运行，可正常访问外部卷）\n"
                f"    2) 系统设置 → 隐私与安全性 → 完全磁盘访问，把本程序（或终端）加入后重开\n"
                f"    3) 终端执行: tccutil reset SystemPolicyRemovableVolumes 再重新运行，弹窗点“允许”\n"
                f"    4) 或改用内置盘: --out-dir ~/Music/QQMusicDecrypted"
            ) from e
        raise QmcError(
            f"输出目录不可写: {folder}\n"
            f"  原因: {e}\n"
            f"  排查: 磁盘可能只读挂载(NTFS/未启用写入)、已满或权限不足；"
            f"请改用 --out-dir 指向本机可写目录"
        ) from e
    ok = fail = skip = 0
    # 老版本按 name 命名，同名不同版本会撞成同一个文件名 → 先统计哪些裸名有歧义
    legacy_counts: Dict[str, int] = {}
    for song in songs:
        key = legacy_fname(song)
        legacy_counts[key] = legacy_counts.get(key, 0) + 1
    for i, song in enumerate(songs, 1):
        name = str(song.get("name") or "未知歌曲")
        # title 才带版本标记（Live / 伴奏 / 和声伴奏 / Remaster…），name 是去掉标记的裸名：
        # 「我们在场」与「我们在场 (和声伴奏)」的 name 完全相同，只用 name 会互相覆盖/误跳过
        display = str(song.get("title") or "").strip() or name
        artists = "、".join(s.get("name", "") for s in song.get("singer") or [])
        album = str((song.get("album") or {}).get("name", ""))
        mid = str(song.get("mid") or "")
        fname = sanitize_name(f"{artists} - {display}") if artists else sanitize_name(display)
        ambiguous = legacy_counts.get(legacy_fname(song), 0) > 1
        try:
            # ① 下载前先查指纹标签：同一首直接跳过，一个字节都不下
            if not opts.overwrite:
                hit = find_existing_download(folder, fname, song, ambiguous,
                                             probe_tags=not opts.no_ffprobe)
                if hit is not None:
                    print(f"[{i}/{len(songs)}] SKIP {hit.name}  (同一首已存在)")
                    skip += 1
                    results.append(Result(f"{artists} - {display}", "skip",
                                          f"输出已存在: {hit}"))
                    continue
            audio, ext, quality = download_song_bytes(ctx, song, qualities)
            want_ext = str(getattr(opts, "out_format", "auto") or "auto")
            # 不允许产出 Ogg：显式选了 ogg/opus 也改产 FLAC
            if want_ext in ("ogg", "opus") and not ALLOW_OGG:
                want_ext = "flac"
            final_ext = _dotless(ext if want_ext == "auto" else want_ext)
            # ② 下载后再精确判定一次（老文件字节比对 + 同名不同版本自动加序号）
            out_path, state = resolve_download_path(
                folder, fname, final_ext, song, opts.overwrite,
                audio if final_ext == _dotless(ext) else None)
            if state in ("exists", "exists-unverified"):
                if state == "exists":
                    # 字节比对已证实是老文件 → 补指纹，下次可在下载前跳过
                    upgrade_legacy_fingerprint(out_path, display, artists, album, mid)
                print(f"[{i}/{len(songs)}] SKIP {out_path.name}  (同一首已存在)")
                skip += 1
                results.append(Result(f"{artists} - {display}", "skip",
                                      f"输出已存在: {out_path}"))
                continue
            if out_path.name != f"{fname}.{final_ext}":
                print(f"[{i}/{len(songs)}] 同名不同版本 → 另存为 {out_path.name}")
            out_path, note = save_audio_with_conversion(
                audio, folder, out_path.stem, ext, want_ext, opts.overwrite)
            if opts.tag:
                apply_tags(str(out_path), display, artists, album,
                           str(song.get("mid") or "") or None)
            dur = ffprobe_duration(str(out_path)) if not opts.no_ffprobe else None
            msg = f"{Path(out_path).suffix[1:].upper()} {quality} {os.path.getsize(out_path)}B{note}"
            if dur is not None:
                msg += f" {dur:.1f}s"
            print(f"[{i}/{len(songs)}] OK  {out_path}  ({msg})")
            ok += 1
            results.append(Result(f"{artists} - {display}", "ok", msg,
                                  str(out_path), dur))
        except Exception as e:  # noqa: BLE001
            print(f"[{i}/{len(songs)}] FAIL {artists} - {display}  {e}", file=sys.stderr)
            log_error(f"[{i}/{len(songs)}] FAIL {artists} - {display} ({song.get('mid')})  {e}",
                      exc_info=not isinstance(e, (QmcError, ApiError)))
            fail += 1
            results.append(Result(f"{artists} - {display}", "fail", str(e)))
        if ctx.stop:
            print(f"!! 凭据失效，停止本歌单剩余 {len(songs) - i} 首: {ctx.stop_reason}",
                  file=sys.stderr)
            break
    print(f"  小计: 成功 {ok}, 跳过 {skip}, 失败 {fail}")


def resolve_favorites_tid(creds: Credentials) -> int:
    for p in get_created_playlists(creds):
        if p.dirid == 201 or p.name == "我喜欢":
            return p.tid
    raise QmcError("未找到「我喜欢」歌单（dirId=201）")


# ----------------------------------------------------------------------------
# 交互式 CLI
# ----------------------------------------------------------------------------

MENU_BANNER = """
╔══════════════════════════════════════════════╗
║   QQ 音乐 解密 / 歌单下载 交互式工具          ║
║   仅限本人账号资源、个人备份用途              ║
╚══════════════════════════════════════════════╝"""

MENU_MAIN = """
  [1] 查看我的歌单（创建 + 收藏）
  [2] 下载「我喜欢」
  [3] 下载指定歌单
  [4] 本地加密文件批量解密
  [5] 本地文件预演 / 格式查看
  [6] 设置（音质 / 输出目录 / 上限 / 标签…）
  [7] 运行自测
  [8] 下载/解密输出格式    当前: {out_format}
  [9] 本地音频格式转换（内置 ffmpeg）
  [10] 帮助
  [0] 退出"""

MENU_SETTINGS = """
  [1] 下载音质优先级  当前: {quality}
  [2] 输出目录        当前: {out_dir}
  [3] 每歌单/每批上限 当前: {limit}
  [4] 覆盖已有文件    当前: {overwrite}
  [5] 写入音频标签    当前: {tag}
  [6] API 调用间隔    当前: {delay}s
  [7] 报错日志文件    当前: {log_file}
  [8] 下载输出格式    当前: {out_format}
  [0] 返回"""


class InteractiveCli:
    def __init__(self, opts: argparse.Namespace):
        self.opts = opts
        self.ctx = BatchContext(opts)
        self._pl_cache: Optional[Tuple[List[PlaylistItem], List[PlaylistItem]]] = None

    # ---- 基础输入 ----
    @staticmethod
    def ask(prompt: str, default: Optional[str] = None) -> Optional[str]:
        try:
            s = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not s and default is not None:
            return str(default)
        return s

    @staticmethod
    def confirm(prompt: str) -> bool:
        ans = InteractiveCli.ask(prompt + " [y/N] ")
        return (ans or "").lower() in ("y", "yes")

    def pause(self):
        try:
            input("\n按回车返回菜单...")
        except (EOFError, KeyboardInterrupt):
            print()

    def _reset_stop(self):
        self.ctx.stop = False
        self.ctx.stop_reason = ""

    def close(self):
        self.ctx.close()

    def _creds(self) -> Optional[Credentials]:
        try:
            return self.ctx.get_creds()
        except QmcError as e:
            print(f"[错误] {e}")
            return None

    # ---- 歌单 ----
    def _all_playlists(self):
        creds = self._creds()
        if creds is None:
            return None
        if self._pl_cache is None:
            try:
                self._pl_cache = (get_created_playlists(creds),
                                  get_collected_playlists(creds))
            except QmcError as e:
                print(f"[错误] {e}")
                return None
        return self._pl_cache

    def show_playlists(self):
        pl = self._all_playlists()
        if pl is None:
            return
        created, collected = pl
        print(f"\n创建的歌单 ({len(created)}):")
        for p in created:
            print(f"  {p.tid:<12} dirId={p.dirid:<4} {p.name}  ({p.song_num} 首)")
        print(f"收藏的歌单 ({len(collected)}):")
        for p in collected:
            print(f"  {p.tid:<12} dirId={p.dirid:<4} {p.name}  ({p.song_num} 首)")

    def choose_playlist(self) -> Optional[Tuple[int, str, int]]:
        pl = self._all_playlists()
        if pl is None:
            return None
        created, collected = pl
        all_items = [(p, "创建") for p in created] + [(p, "收藏") for p in collected]
        if not all_items:
            print("没有可用的歌单。")
            return None
        print()
        for i, (p, kind) in enumerate(all_items, 1):
            print(f"  [{i}] [{kind}] {p.name}  (tid={p.tid}, {p.song_num} 首)")
        print("  [0] 返回")
        ans = self.ask("选择歌单序号: ")
        if not ans or ans == "0":
            return None
        try:
            idx = int(ans)
            if 1 <= idx <= len(all_items):
                p, _ = all_items[idx - 1]
                return p.tid, p.name, p.song_num
        except ValueError:
            pass
        print("[错误] 序号无效")
        return None

    # ---- 动作 ----
    def do_favorites(self):
        creds = self._creds()
        if creds is None:
            return
        self._reset_stop()
        try:
            tid = resolve_favorites_tid(creds)
        except QmcError as e:
            print(f"[错误] {e}")
            return
        total = self.opts.limit or None
        print(f"\n「我喜欢」tid={tid}" + (f"，本次上限 {total} 首" if total else "，全量下载"))
        if not self.opts.limit and not self.confirm("将下载全部歌曲，确认？"):
            print("已取消。")
            return
        try:
            download_playlist_songs(self.ctx, tid, "我喜欢", [])
        except QmcError as e:
            print(f"[错误] {e}")

    def do_playlist(self):
        choice = self.choose_playlist()
        if choice is None:
            return
        tid, name, song_num = choice
        self._reset_stop()
        print(f"\n歌单「{name}」({song_num} 首)" +
              (f"，本次上限 {self.opts.limit} 首" if self.opts.limit else ""))
        if not self.opts.limit and song_num > 20 and not self.confirm("歌单较大，确认下载？"):
            print("已取消。")
            return
        try:
            download_playlist_songs(self.ctx, tid, name, [])
        except QmcError as e:
            print(f"[错误] {e}")

    def _choose_local_source(self, for_info: bool):
        sources: List[Tuple[str, List[str], bool]] = []
        downloads = os.path.expanduser("~/Downloads")
        if os.path.isdir(downloads):
            sources.append((f"Downloads ({downloads})", [downloads], False))
        lib = default_library_dir()
        if lib and os.path.isdir(lib):
            label = "QQ 音乐 duty 缓存库（递归）" if IS_WINDOWS else "QQ 音乐 iMusic 缓存库（递归）"
            sources.append((label, [lib], True))
        print()
        for i, (label, _paths, _rec) in enumerate(sources, 1):
            print(f"  [{i}] {label}")
        print("  [c] 自定义目录/文件")
        print("  [0] 返回")
        ans = self.ask("选择来源: ")
        if ans in (None, "0"):
            return None
        if ans.lower() == "c":
            path = normalize_user_path(self.ask("输入目录或文件路径: ") or "")
            if not path or not os.path.exists(path):
                print("[错误] 路径不存在")
                return None
            if os.path.isfile(path):
                return [path], False
            rec = self.confirm("递归扫描子目录？")
            return [path], rec
        try:
            idx = int(ans)
            if 1 <= idx <= len(sources):
                _label, paths, rec = sources[idx - 1]
                return paths, rec
        except ValueError:
            pass
        print("[错误] 选择无效")
        return None

    def do_local(self, dry_run: bool = False, info_only: bool = False):
        src = self._choose_local_source(for_info=info_only)
        if src is None:
            return
        paths, recursive = src
        files = discover(paths, recursive or self.opts.recursive)
        if not files:
            print("没有找到受支持的文件。")
            return
        print(f"\n发现 {len(files)} 个候选文件")
        if not dry_run and not info_only and len(files) > 10 and not self.confirm("确认处理？"):
            print("已取消。")
            return
        old_dry, old_info = self.opts.dry_run, self.opts.info
        self.opts.dry_run, self.opts.info = dry_run, info_only
        self._reset_stop()
        results: List[Result] = []
        try:
            for i, f in enumerate(files, 1):
                results.append(process_file(f, self.ctx, i, len(files)))
                if self.ctx.stop:
                    print(f"!! 凭据失效，停止后续: {self.ctx.stop_reason}", file=sys.stderr)
                    break
        finally:
            self.opts.dry_run, self.opts.info = old_dry, old_info
        ok = sum(1 for r in results if r.status == "ok")
        skip = sum(1 for r in results if r.status == "skip")
        fail = sum(1 for r in results if r.status == "fail")
        print(f"  本地处理完成: 成功 {ok}, 跳过 {skip}, 失败 {fail}, "
              f"API 调用 {self.ctx.api_calls} 次")

    def do_settings(self):
        while True:
            print(MENU_SETTINGS.format(
                quality=self.opts.quality,
                out_dir=self.opts.out_dir,
                limit=self.opts.limit or "全部",
                overwrite="是" if self.opts.overwrite else "否",
                tag="是" if self.opts.tag else "否",
                delay=self.opts.delay,
                log_file=LOG_FILE or "(不可用)",
                out_format=OUTPUT_FORMATS.get(getattr(self.opts, "out_format", "auto"),
                                               self.opts.out_format),
            ))
            ans = self.ask("选择: ")
            if ans in (None, "0"):
                return
            if ans == "1":
                cur = self.ask(f"音质优先级（逗号分隔）[{self.opts.quality}]: ",
                               self.opts.quality)
                try:
                    self.opts.quality = ",".join(parse_qualities(cur or ""))
                except QmcError as e:
                    print(f"[错误] {e}")
            elif ans == "2":
                cur = self.ask(f"输出目录 [{self.opts.out_dir}]: ",
                               self.opts.out_dir)
                if cur:
                    new_dir = normalize_user_path(cur)
                    try:
                        probe_writable_dir(new_dir)
                        self.opts.out_dir = new_dir
                        print(f"  输出目录: {new_dir}（已确认可写）")
                    except OSError as e:
                        print(f"[错误] 目录不可写，未修改: {new_dir}\n  原因: {e}")
            elif ans == "3":
                cur = self.ask(f"每歌单/每批上限（0=全部）[{self.opts.limit}]: ",
                               str(self.opts.limit))
                try:
                    self.opts.limit = max(0, int(cur or 0))
                except ValueError:
                    print("[错误] 需要数字")
            elif ans == "4":
                self.opts.overwrite = not self.opts.overwrite
                print(f"  覆盖已有文件: {'是' if self.opts.overwrite else '否'}")
            elif ans == "5":
                self.opts.tag = not self.opts.tag
                print(f"  写入音频标签: {'是' if self.opts.tag else '否'}")
            elif ans == "6":
                cur = self.ask(f"API 间隔秒数 [{self.opts.delay}]: ",
                               str(self.opts.delay))
                try:
                    self.opts.delay = max(0.0, float(cur or 0))
                except ValueError:
                    print("[错误] 需要数字")
            elif ans == "7":
                cur = self.ask(f"报错日志文件 [{LOG_FILE or ''}]: ")
                if cur:
                    self.opts.log_file = normalize_user_path(cur)
                    log_info(f"日志路径变更为 {init_logging(self.opts.log_file)}")
                    print(f"  日志文件: {LOG_FILE}")
            elif ans == "8":
                fmts = visible_formats()
                print("  可选格式: " + ", ".join(
                    f"{k}({v})" for k, v in fmts.items()))
                cur = self.ask(f"下载输出格式 [{self.opts.out_format}]: ",
                               self.opts.out_format)
                if cur.strip().lower() in fmts:
                    self.opts.out_format = cur.strip().lower()
                    print(f"  输出格式: {fmts[self.opts.out_format]}")
                elif cur.strip().lower() in ("ogg", "opus"):
                    print("[错误] 当前设置不允许产出 Ogg / Opus"
                          "（界面勾选「允许产出 Ogg」可放开）")
                    self.opts.out_format = "flac"
                else:
                    print("[错误] 格式无效")

    @staticmethod
    def show_help():
        print("""
帮助 / 使用说明
  本工具分两部分：
  1) 本地解密：musicex(.mgg/.mflac)、iMusic 缓存、QMC2 QTag/V1、QMC1 legacy。
  2) 在线下载：我的歌单、「我喜欢」、指定歌单（flac/320/192/128/m4a 等音质）。

命令行等价用法（可脚本化）：
  python3 qqmusic_decrypt.py --list-playlists
  python3 qqmusic_decrypt.py --favorites --limit 1
  python3 qqmusic_decrypt.py --playlist <tid> --quality flac
  python3 qqmusic_decrypt.py ~/Downloads --dry-run
  python3 qqmusic_decrypt.py --favorites --format mp3          # 下载后转 mp3
  python3 qqmusic_decrypt.py --convert --format flac <文件/目录>  # 独立转换普通音频
  python3 qqmusic_decrypt.py --self-test

提示：
  - 格式转换全部使用内置 ffmpeg（无需系统安装）；
  - 歌单下载默认输出到 <输出目录>/<歌单名>/；
  - 重复运行自动 SKIP 已存在文件；
  - authst 过期会提示重新登录 QQ 音乐；
  - 技术原理见 TECHNICAL.md。
仅限本人账号资源、个人备份用途。""")


    def do_format_quick(self):
        """主菜单直达：选择下载/解密输出格式。"""
        fmts = visible_formats()
        print("  可选格式: " + ", ".join(
            f"{k}({v})" for k, v in fmts.items()))
        cur = self.ask(f"输出格式 [{self.opts.out_format}]: ",
                       self.opts.out_format)
        if cur and cur.strip().lower() in fmts:
            self.opts.out_format = cur.strip().lower()
            print(f"  输出格式: {fmts[self.opts.out_format]}")
        elif cur and cur.strip().lower() in ("ogg", "opus"):
            print("[错误] 当前设置不允许产出 Ogg / Opus"
                  "（界面勾选「允许产出 Ogg」可放开）")
        else:
            print("[错误] 格式无效")

    def _ask_change_out_dir(self) -> bool:
        """交互式修改输出目录（带可写性校验）。返回是否成功修改。"""
        cur = self.ask(f"新的输出目录（回车保持 [{self.opts.out_dir}]）: ")
        if not cur or not cur.strip():
            return False
        new_dir = normalize_user_path(cur)
        try:
            probe_writable_dir(new_dir)
        except OSError as e:
            print(f"[错误] 目录不可写，未修改: {new_dir}\n  原因: {e}")
            return False
        self.opts.out_dir = new_dir
        print(f"  输出目录已改为: {new_dir}")
        return True

    def do_convert_interactive(self):
        """交互式：用内置 ffmpeg 转换本地普通音频文件。"""
        if self.opts.out_format == "auto":
            print("当前输出格式为 auto，请先用主菜单 [8] 或设置 [8] 选择目标格式")
            return
        while True:
            print(f"目标格式: {OUTPUT_FORMATS[self.opts.out_format]}")
            print(f"输出目录: {self.opts.out_dir}")
            print("  [1] ~/Downloads")
            print("  [2] 自定义文件 / 目录")
            print("  [3] 修改输出目录")
            print("  [0] 返回")
            ans = self.ask("选择来源: ")
            if ans in (None, "0"):
                return
            if ans == "3":
                self._ask_change_out_dir()
                continue
            if ans == "1":
                paths: List[str] = [os.path.expanduser("~/Downloads")]
                rec = self.opts.recursive
            elif ans == "2":
                raw = self.ask("输入文件或目录路径（支持引号/转义/~/file://）: ")
                p = normalize_user_path(raw or "")
                if not p or not os.path.exists(p):
                    print("[错误] 路径不存在")
                    return
                paths = [p]
                rec = self.confirm("递归扫描子目录？") if os.path.isdir(p) else False
            else:
                print("[错误] 选择无效")
                continue
            break
        files = discover_audio(paths, rec)
        if not files:
            print("没有找到可转换的音频文件。")
            return
        print(f"发现 {len(files)} 个音频文件，当前输出目录: {self.opts.out_dir}")
        cur = self.ask(f"直接回车开始转换，或输入新的输出目录 [{self.opts.out_dir}]: ")
        if cur and cur.strip():
            new_dir = normalize_user_path(cur)
            try:
                probe_writable_dir(new_dir)
                self.opts.out_dir = new_dir
                print(f"  输出目录已改为: {new_dir}")
            except OSError as e:
                print(f"[错误] 目录不可写，继续使用原目录: {e}")
        if len(files) > 5 and not self.confirm("确认开始转换？"):
            print("已取消。")
            return
        try:
            probe_writable_dir(self.opts.out_dir)
        except OSError as e:
            print(f"[错误] 输出目录不可写: {self.opts.out_dir} -> {e}")
            return
        ok, skip, fail = convert_file_list(files, self.opts)
        print(f"  转换完成: 成功 {ok}, 跳过 {skip}, 失败 {fail}")

    def run(self):
        print(MENU_BANNER)
        while True:
            print(MENU_MAIN.format(
                out_format=OUTPUT_FORMATS.get(
                    getattr(self.opts, "out_format", "auto"), "auto")))
            ans = self.ask("\n选择操作: ")
            if ans is None or ans == "0":
                print("再见。")
                return
            try:
                if ans == "1":
                    self.show_playlists()
                elif ans == "2":
                    self.do_favorites()
                elif ans == "3":
                    self.do_playlist()
                elif ans == "4":
                    self.do_local(dry_run=False)
                elif ans == "5":
                    sub = self.ask("  [1] 预演(dry-run)  [2] 格式信息(info): ")
                    if sub == "1":
                        self.do_local(dry_run=True)
                    elif sub == "2":
                        self.do_local(info_only=True)
                elif ans == "6":
                    self.do_settings()
                elif ans == "7":
                    run_self_test()
                elif ans == "8":
                    self.do_format_quick()
                elif ans == "9":
                    self.do_convert_interactive()
                elif ans == "10":
                    self.show_help()
                else:
                    print("[错误] 无效选择，输入 0-10")
            except QmcError as e:
                print(f"[错误] {e}")
                log_error(f"交互操作失败: {e}")
            except Exception as e:  # noqa: BLE001  任何异常都回到菜单，不退出程序
                print(f"[错误] 未预期异常: {e!r}")
                log_error(f"交互操作未预期异常: {e!r}", exc_info=True)
            self.pause()


def run_simple_mode(opts: argparse.Namespace) -> int:
    """简化版：处理当前目录（启动器已 cd 到音乐目录），
    输出固定 ~/Music/QQMusicDecrypted/，完成后按 Enter 退出。"""
    src_dir = os.path.abspath(os.getcwd())
    out_dir = os.path.expanduser("~/Music/QQMusicDecrypted")
    opts.out_dir = out_dir
    # simple 追求速度：默认跳过 ffprobe（每文件省一次子进程启动）。
    # 想看时长可设环境变量 QQMUSIC_SIMPLE_FFPROBE=1
    if os.environ.get("QQMUSIC_SIMPLE_FFPROBE") != "1":
        opts.no_ffprobe = True
    try:
        probe_writable_dir(out_dir)
    except OSError as e:
        print(f"[错误] 输出目录不可写: {out_dir} -> {e}")
        try:
            input("\n按 Enter 退出...")
        except (EOFError, KeyboardInterrupt):
            print()
        return 1
    print(f"输入目录: {src_dir}")
    print(f"输出目录: {out_dir}")
    files = discover([src_dir], False)
    if not files:
        print("当前目录没有找到受支持的文件。")
    else:
        print(f"发现 {len(files)} 个候选文件")
        results: List[Result] = []
        ctx = BatchContext(opts)
        try:
            for i, f in enumerate(files, 1):
                results.append(process_file(f, ctx, i, len(files)))
                if ctx.stop:
                    print(f"!! 凭据失效，停止后续: {ctx.stop_reason}", file=sys.stderr)
                    break
        finally:
            ctx.close()
        ok = sum(1 for r in results if r.status == "ok")
        skip = sum(1 for r in results if r.status == "skip")
        fail = sum(1 for r in results if r.status == "fail")
        print(f"  处理完成: 成功 {ok}, 跳过 {skip}, 失败 {fail}, "
              f"API 调用 {ctx.api_calls} 次")
    try:
        input("\n按 Enter 退出...")
    except (EOFError, KeyboardInterrupt):
        print()
    return 0


# ----------------------------------------------------------------------------
# 版本 / 自动更新 / 遗留文件清理
# ----------------------------------------------------------------------------

APP_VERSION = "1.5.0"
GITHUB_REPO = "JimmyXiao2026/qqmusic-decrypt-x86Mac"
RELEASE_LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASE_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
# GitHub 直连在国内经常断流，下载时按顺序套这些前缀重试（末尾空串=直连）
UPDATE_MIRRORS = (
    "https://fastgit.cc/",
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://github.moeyy.xyz/",
    "",
)
# v1.1.0 发布包里是单文件二进制，后来改成 .app，这些残留由启动逻辑清理
LEGACY_BIN_NAMES = (
    "qqmusic-decrypt-mac", "qqmusic-decrypt-mac-simple",
    "qqmusic-decrypt-mac.exe", "qqmusic-decrypt-mac-simple.exe",
)
# main() 启动清理的结果，供 GUI 启动后写进日志区
LEGACY_CLEANED: List[str] = []


def parse_version(text) -> Tuple[int, ...]:
    """'v1.3.0' / '1.3' / 'v1.3.0-beta' → (1, 3, 0)；解析不出返回空元组。"""
    m = re.search(r"(\d+(?:\.\d+)*)", str(text or ""))
    if not m:
        return ()
    return tuple(int(x) for x in m.group(1).split("."))


def version_newer(cand, cur: str = APP_VERSION) -> bool:
    """cand 是否比 cur 新（按数字段逐段比较，缺位补 0）。"""
    a, b = parse_version(cand), parse_version(cur)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def mirror_urls(url: str) -> List[str]:
    """给一个 GitHub 直链套上所有镜像前缀（含直连兜底）。"""
    return [(m + url) if m else url for m in UPDATE_MIRRORS]


def fetch_latest_release(timeout: int = 8) -> Optional[Dict[str, object]]:
    """查询最新 Release。成功返回 dict，失败返回 None（不抛异常，供 UI 静默处理）。"""
    import json
    import urllib.request

    try:
        req = urllib.request.Request(RELEASE_LATEST_API, headers={
            "User-Agent": f"qqmusic-decrypt/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        })
        with _urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001  网络问题不该让 UI 报错
        log_warning(f"检查更新失败: {e}")
        return None

    assets: Dict[str, str] = {}
    for a in (data.get("assets") or []):
        name = str(a.get("name") or "")
        url = str(a.get("browser_download_url") or "")
        if name and url:
            assets[name] = url
    tag = str(data.get("tag_name") or "").strip()
    return {
        "tag": tag,
        "page": str(data.get("html_url") or RELEASE_PAGE),
        "assets": assets,
        "body": str(data.get("body") or ""),
    }


def pick_update_asset(assets: Dict[str, str]) -> Tuple[str, str]:
    """挑更新包 zip：只有一个发行包，按名字优先，最后退到任意 zip。"""
    order = ["qqmusic-decrypt-macos-x86_64.zip"]
    for name in order:
        if name in assets:
            return name, assets[name]
    for name, url in assets.items():
        if name.lower().endswith(".zip"):
            return name, url
    return "", ""


def download_with_mirrors(url: str, dest: str, progress=None,
                          timeout: int = 30, chunk: int = 262144) -> str:
    """按镜像顺序下载到 dest（先写 .part 再改名）。progress(已下载, 总大小)。返回生效的地址。"""
    import urllib.request

    os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
    last_err: Optional[Exception] = None
    part = dest + ".part"
    for attempt_url in mirror_urls(url):
        try:
            req = urllib.request.Request(attempt_url, headers={
                "User-Agent": f"qqmusic-decrypt/{APP_VERSION}",
            })
            with _urlopen(req, timeout=timeout) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                with open(part, "wb") as f:
                    while True:
                        buf = resp.read(chunk)
                        if not buf:
                            break
                        f.write(buf)
                        got += len(buf)
                        if progress:
                            progress(got, total)
            if total and got < total:
                raise IOError(f"下载不完整 {got}/{total} 字节")
            os.replace(part, dest)
            return attempt_url
        except Exception as e:  # noqa: BLE001  换下一个镜像
            last_err = e
            try:
                os.remove(part)
            except OSError:
                pass
    raise QmcError(f"下载失败（已试 {len(UPDATE_MIRRORS)} 个地址）：{last_err}")


def move_to_trash(path: str) -> bool:
    """把文件移到 ~/.Trash（同名时加时间戳），失败返回 False。"""
    import shutil

    trash = os.path.expanduser("~/.Trash")
    try:
        os.makedirs(trash, exist_ok=True)
    except OSError:
        return False
    base = os.path.basename(path)
    dest = os.path.join(trash, base)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(base)
        dest = os.path.join(trash, f"{stem} {time.strftime('%Y%m%d-%H%M%S')}{ext}")
    try:
        shutil.move(path, dest)
        return True
    except OSError:
        return False


def remove_source_after_ok(src: str, out: str, enabled: bool) -> Optional[str]:
    """按设置「转换完成后删除原文件」把源文件移进废纸篓。

    返回实际移走的路径；没删（未勾选 / 源已不存在 / 输出就是源本身 / 移动失败）返回 None。
    """
    if not enabled or not src:
        return None
    if out and os.path.abspath(out) == os.path.abspath(src):
        return None
    if not os.path.isfile(src):
        return None
    return src if move_to_trash(src) else None


def install_source_file() -> str:
    """记录「用户是从哪个解压目录点开 .command 的」，供首次运行时清理安装残留。"""
    return os.path.join(config_dir(), "install_source.txt")


def read_install_source() -> str:
    try:
        with open(install_source_file(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def clear_install_source() -> None:
    p = install_source_file()
    if os.path.exists(p):
        move_to_trash(p)


def install_leftovers(src_dir: str) -> List[str]:
    """解压目录里可以安全清掉的安装文件（只认已知名字/类型，别的一个都不碰）。"""
    known = {"readme.md", "disclaimer.md", "technical.md", "license",
             "sha256sums.txt", "__macosx"}
    out: List[str] = []
    try:
        entries = sorted(os.listdir(src_dir))
    except OSError:
        return out
    for name in entries:
        low = name.lower()
        p = os.path.join(src_dir, name)
        if low in known or low.endswith(".command") or low.endswith(".app"):
            out.append(p)
    return out


def cleanup_legacy_binaries(dry_run: bool = False) -> List[str]:
    """清理 v1.1.0 遗留的单文件二进制（移进废纸篓，不硬删）。返回处理过的路径。"""
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, "Library", "QQMusicDecrypted")]
    done: List[str] = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for name in LEGACY_BIN_NAMES:
            p = os.path.join(d, name)
            if os.path.isfile(p):
                if dry_run or move_to_trash(p):
                    done.append(p)
                elif not dry_run:
                    log_warning(f"遗留文件无法移入废纸篓，已跳过: {p}")
    return done


def mac_qqmusic_support_dir() -> str:
    """macOS QQ 音乐容器里的数据目录。"""
    return os.path.expanduser(
        "~/Library/Containers/com.tencent.QQMusicMac/Data/Library/"
        "Application Support/QQMusicMac")


def iqmc_cache_dir() -> str:
    """macOS QQ 音乐下载缓存目录（QQMusicMac/iQmc）。"""
    return os.path.join(mac_qqmusic_support_dir(), "iQmc")


def _app_location_dir() -> str:
    """返回 .app 所在的目录（即用户把 .app 放在哪）；源码运行时返回脚本所在目录。"""
    exe = os.path.abspath(sys.executable)
    d = os.path.dirname(exe)
    for _ in range(5):
        parent, tail = os.path.split(d)
        if tail.endswith(".app"):
            return parent
        if not parent or parent == d:
            break
        d = parent
    if getattr(sys, "frozen", False):
        return os.path.dirname(exe)
    return os.path.dirname(os.path.abspath(__file__))


def _dir_has_music(path: str) -> bool:
    """目录第一层是否有受支持的受保护文件（不递归）。"""
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_file() and Path(e.name).suffix.lower() in SUPPORTED_EXTS:
                        return True
                except OSError:
                    continue
    except OSError:
        pass
    return False


def _gui_default_src(opts: argparse.Namespace) -> str:
    """图形界面的默认「音乐目录」。

    优先级：命令行显式路径 → .app 所在目录（把 .app 拖进音乐文件夹就能直接跑）
    → QQ 音乐 iQmc 下载缓存 → 当前目录 → 家目录。
    中间三项只在目录里确实有受保护文件时采用，避免双击后落在下载目录。
    """
    for p in (getattr(opts, "paths", None) or []):
        ap = os.path.abspath(os.path.expanduser(p))
        if os.path.isdir(ap):
            return ap
        if os.path.isfile(ap):
            return os.path.dirname(ap)
    for cand in (_app_location_dir(), iqmc_cache_dir(), os.getcwd()):
        if cand and _dir_has_music(cand):
            return os.path.abspath(cand)
    cwd = os.path.abspath(os.getcwd())
    home = os.path.abspath(os.path.expanduser("~"))
    if cwd not in ("/", home):
        return cwd
    return home


def run_gui(opts: argparse.Namespace) -> int:
    """简单图形界面：选目录 → 点开始 → 看进度与日志。

    Tkinter 只用标准库，打包后无需用户装 Python。UI 在打包版里以窗口形式运行。"""
    ensure_std_streams()
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except Exception as e:  # noqa: BLE001  极少见：Python 未编译 tkinter
        print(f"无法启动图形界面（{e}），改用简化模式。")
        return run_simple_mode(opts)

    import copy
    import queue
    import threading

    start_dir = _gui_default_src(opts)

    root = tk.Tk()
    root.title("QQ 音乐解密")
    root.geometry("800x660")
    root.minsize(720, 580)

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    # ---- 配色：浅色 / 深色两套，apply_theme 统一切换 ----
    P_LIGHT = {
        "bg": "#f4f4f6", "fg": "#1d1d1f", "field": "#ffffff", "border": "#c9c9cf",
        "btn": "#ffffff", "btn_active": "#ececf0", "btn_press": "#dedee3",
        "txt_bg": "#ffffff", "txt_fg": "#22222a", "accent": "#0071e3",
        "ok": "#1a7f37", "fail": "#c62828", "dim": "#777777", "muted": "#666666",
    }
    P_DARK = {
        "bg": "#1c1c1e", "fg": "#e9e9ec", "field": "#2c2c2e", "border": "#3a3a3c",
        "btn": "#333335", "btn_active": "#3f3f42", "btn_press": "#48484b",
        "txt_bg": "#141416", "txt_fg": "#e9e9ec", "accent": "#0a84ff",
        "ok": "#4ade80", "fail": "#ff6b6b", "dim": "#8e8e93", "muted": "#98989d",
    }
    # 这两个控件在 apply_theme 之后才创建，用字典占位
    txt_ref: Dict[str, Any] = {"w": None}
    ver_ref: Dict[str, Any] = {"w": None}
    cur_pal: Dict[str, Any] = {"p": P_LIGHT}   # 当前生效的调色板（Toplevel 要用）

    def apply_theme(dark: bool) -> None:
        """整体切换浅色/深色：ttk 样式 + 日志区 + 文字颜色。"""
        p = P_DARK if dark else P_LIGHT
        cur_pal["p"] = p
        try:
            root.configure(bg=p["bg"])
            style.configure(".", background=p["bg"], foreground=p["fg"],
                            fieldbackground=p["field"], bordercolor=p["border"],
                            lightcolor=p["bg"], darkcolor=p["bg"],
                            troughcolor=p["field"], focuscolor=p["accent"])
            style.configure("TFrame", background=p["bg"])
            style.configure("TLabel", background=p["bg"], foreground=p["fg"])
            style.configure("TCheckbutton", background=p["bg"], foreground=p["fg"],
                            indicatorcolor=p["accent"],
                            indicatorbackground=p["field"],
                            indicatorforeground=p["fg"],
                            upperbordercolor=p["border"],
                            lowerbordercolor=p["border"])
            style.map("TCheckbutton",
                      background=[("active", p["bg"])],
                      indicatorbackground=[("selected", p["accent"]),
                                           ("active", p["field"])],
                      indicatorforeground=[("selected", "#ffffff")],
                      foreground=[("disabled", p["dim"])])
            style.configure("TButton", background=p["btn"], foreground=p["fg"],
                            bordercolor=p["border"], relief="flat")
            style.map("TButton",
                      background=[("pressed", p["btn_press"]), ("active", p["btn_active"]),
                                  ("disabled", p["bg"])],
                      foreground=[("disabled", p["dim"])])
            style.configure("TEntry", fieldbackground=p["field"], foreground=p["fg"],
                            bordercolor=p["border"], insertcolor=p["fg"])
            style.map("TEntry", fieldbackground=[("readonly", p["field"])])
            style.configure("TCombobox", fieldbackground=p["field"], background=p["btn"],
                            foreground=p["fg"], arrowcolor=p["fg"],
                            bordercolor=p["border"], selectbackground=p["field"],
                            selectforeground=p["fg"])
            style.map("TCombobox",
                      fieldbackground=[("readonly", p["field"])],
                      background=[("readonly", p["btn"]), ("active", p["btn_active"])],
                      arrowcolor=[("active", p["fg"])],
                      foreground=[("readonly", p["fg"])])
            root.option_add("*TCombobox*Listbox.background", p["field"])
            root.option_add("*TCombobox*Listbox.foreground", p["fg"])
            root.option_add("*TCombobox*Listbox.selectBackground", p["accent"])
            root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
            style.configure("TProgressbar", background=p["accent"], troughcolor=p["field"],
                            bordercolor=p["border"], lightcolor=p["accent"],
                            darkcolor=p["accent"], thickness=10)
            style.configure("TScrollbar", background=p["btn"], troughcolor=p["bg"],
                            bordercolor=p["bg"], arrowcolor=p["fg"])
            style.map("TScrollbar", background=[("active", p["btn_active"])])
            w = txt_ref["w"]
            if w is not None:
                w.configure(bg=p["txt_bg"], fg=p["txt_fg"], insertbackground=p["fg"],
                            selectbackground=p["accent"], selectforeground="#ffffff",
                            highlightbackground=p["border"], highlightcolor=p["accent"])
                w.tag_configure("ok", foreground=p["ok"])
                w.tag_configure("fail", foreground=p["fail"])
                w.tag_configure("dim", foreground=p["dim"])
            vl = ver_ref["w"]
            if vl is not None:
                vl.configure(foreground=p["muted"])
        except tk.TclError:
            pass

    src_var = tk.StringVar(value=start_dir)
    _init_out = os.path.abspath(os.path.expanduser(
        str(getattr(opts, "out_dir", "") or DEFAULT_OUT_DIR)))
    out_var = tk.StringVar(value=_init_out)
    fmt_var = tk.StringVar(value=visible_formats().get(
        str(getattr(opts, "out_format", "auto") or "auto"),
        OUTPUT_FORMATS["auto"]))
    tag_var = tk.BooleanVar(value=True)
    rec_var = tk.BooleanVar(value=False)
    ogg_var = tk.BooleanVar(value=bool(config_get("allow_ogg", False)))
    del_src_var = tk.BooleanVar(value=bool(config_get("delete_source", False)))
    status_var = tk.StringVar(value="选择音乐目录后点「开始解密」")

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)

    # 目录行
    ttk.Label(frame, text="音乐目录").grid(row=0, column=0, sticky="w", pady=4)
    ttk.Entry(frame, textvariable=src_var).grid(row=0, column=1, sticky="ew", padx=8)

    def pick_src() -> None:
        d = filedialog.askdirectory(initialdir=src_var.get() or start_dir,
                                    title="选择要解密的音乐目录")
        if d:
            src_var.set(d)

    src_btns = ttk.Frame(frame)
    src_btns.grid(row=0, column=2, sticky="w")
    ttk.Button(src_btns, text="选择…", command=pick_src, width=8).pack(side="left")

    def use_iqmc() -> None:
        d = iqmc_cache_dir()
        if os.path.isdir(d):
            src_var.set(d)
            status_var.set("已切到 QQ 音乐下载缓存目录（iQmc）")
        else:
            messagebox.showinfo(
                "没找到缓存目录",
                "没找到 QQ 音乐的下载缓存目录：\n"
                f"{d}\n\n"
                "通常是还没在 QQ 音乐里下载过歌曲，或客户端版本把缓存放到了别处。")

    iqmc_btn = ttk.Button(src_btns, text="QQ缓存", command=use_iqmc, width=8)
    iqmc_btn.pack(side="left", padx=(6, 0))
    if not os.path.isdir(iqmc_cache_dir()):
        iqmc_btn.state(["disabled"])

    ttk.Label(frame, text="输出目录").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(frame, textvariable=out_var).grid(row=1, column=1, sticky="ew", padx=8)

    def pick_out() -> None:
        d = filedialog.askdirectory(initialdir=out_var.get() or os.path.expanduser("~"),
                                    title="选择输出目录")
        if d:
            out_var.set(d)

    ttk.Button(frame, text="选择…", command=pick_out, width=8).grid(row=1, column=2)

    # 选项行
    opt = ttk.Frame(frame)
    opt.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(8, 2))
    ttk.Label(opt, text="输出格式").pack(side="left")
    _fmts = visible_formats()
    fmt_box = ttk.Combobox(opt, textvariable=fmt_var, width=14, state="readonly",
                           values=[_fmts[k] for k in _fmts])
    fmt_box.pack(side="left", padx=(6, 18))
    ttk.Checkbutton(opt, text="写入标签", variable=tag_var).pack(side="left", padx=(0, 18))
    ttk.Checkbutton(opt, text="包含子目录", variable=rec_var).pack(side="left")

    # 深色模式：初值按设置（没设置过就跟系统），勾一下立即生效并记住
    dark_var = tk.BooleanVar(value=resolve_dark_mode())

    def toggle_dark() -> None:
        config_set("dark_mode", bool(dark_var.get()))
        apply_theme(bool(dark_var.get()))
        status_var.set("已切换到深色模式" if dark_var.get() else "已切换到浅色模式")

    ttk.Checkbutton(opt, text="深色模式", variable=dark_var,
                    command=toggle_dark).pack(side="right")

    # 设置行：两项都即时生效并写进设置文件，下次打开保持
    pref = ttk.Frame(frame)
    pref.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(0, 2))

    def toggle_ogg() -> None:
        set_allow_ogg(bool(ogg_var.get()))
        fmts = visible_formats()
        labels = [fmts[k] for k in fmts]
        fmt_box.configure(values=labels)
        if fmt_var.get() not in labels:
            fmt_var.set(fmts["auto"])
        status_var.set("已允许产出 Ogg / Opus" if ALLOW_OGG
                       else "不允许产出 Ogg：Ogg / Opus 源一律转 FLAC")

    ttk.Checkbutton(pref, text="允许产出 Ogg / Opus（兼容性差，默认关闭）",
                    variable=ogg_var, command=toggle_ogg).pack(side="left")

    def toggle_del_src() -> None:
        config_set("delete_source", bool(del_src_var.get()))
        status_var.set("转换成功后会删除原文件（移进废纸篓）" if del_src_var.get()
                       else "保留原文件")

    ttk.Checkbutton(pref, text="转换完成后删除原文件（移进废纸篓）",
                    variable=del_src_var, command=toggle_del_src
                    ).pack(side="left", padx=(18, 0))

    # 按钮行
    bar = ttk.Frame(frame)
    bar.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 6))
    start_btn = ttk.Button(bar, text="开始解密")
    start_btn.pack(side="left")

    # 更新控件（靠右）：默认不自动检查
    upd_box = ttk.Frame(bar)
    upd_box.pack(side="right")
    upd_btn = ttk.Button(upd_box, text="检查更新", width=10)
    upd_btn.pack(side="right", padx=(6, 0))
    auto_upd_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(upd_box, text="启动时检查更新", variable=auto_upd_var,
                    command=lambda: auto_upd_var.get() and check_update(False)
                    ).pack(side="right")
    ver_lbl = ttk.Label(upd_box, text=f"v{APP_VERSION}", foreground="#666666")
    ver_lbl.pack(side="right", padx=(0, 10))
    ver_ref["w"] = ver_lbl

    open_btn = ttk.Button(bar, text="打开输出目录")
    open_btn.pack(side="left", padx=8)

    # 进度
    prog = ttk.Progressbar(frame, mode="determinate", maximum=100)
    prog.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(4, 2))
    status = ttk.Label(frame, textvariable=status_var)
    status.grid(row=6, column=0, columnspan=3, sticky="w")

    # 日志
    log_frame = ttk.Frame(frame)
    log_frame.grid(row=7, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    frame.rowconfigure(7, weight=1)
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)
    txt = tk.Text(log_frame, height=14, wrap="none", state="disabled",
                  font=("Menlo" if sys.platform == "darwin" else "Consolas", 11))
    scroll = ttk.Scrollbar(log_frame, orient="vertical", command=txt.yview)
    hscroll = ttk.Scrollbar(log_frame, orient="horizontal", command=txt.xview)
    txt.configure(yscrollcommand=scroll.set, xscrollcommand=hscroll.set)
    txt.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    hscroll.grid(row=1, column=0, sticky="ew")
    txt.tag_configure("ok", foreground="#1a7f37")
    txt.tag_configure("fail", foreground="#c62828")
    txt.tag_configure("dim", foreground="#777777")
    txt_ref["w"] = txt
    apply_theme(bool(dark_var.get()))

    msg_q: "queue.Queue" = queue.Queue()
    running = {"on": False}

    def ui_log(line: str, tag: Optional[str] = None) -> None:
        txt.configure(state="normal")
        txt.insert("end", line + "\n", tag or ())
        txt.configure(state="disabled")
        txt.see("end")

    # ---- 首次运行：问要不要删掉解压出来的安装文件，然后显示初次使用向导 ----
    def ask_clean_installer() -> None:
        src = read_install_source()
        if not src:
            return
        if not os.path.isdir(src):
            clear_install_source()
            return
        if os.path.abspath(src) == os.path.abspath(_app_location_dir()):
            return  # 就在这个目录里跑（还没装到「应用程序」），不能删自己
        items = install_leftovers(src)
        if not items:
            clear_install_source()
            return
        listing = "\n".join("  " + os.path.basename(p) for p in items[:8])
        if len(items) > 8:
            listing += f"\n  ……共 {len(items)} 项"
        if messagebox.askyesno(
                "删除安装文件",
                "程序已经装进「应用程序」了，解压出来的这些东西还要留着吗？\n\n"
                f"{src}\n{listing}\n\n"
                "选「是」全部移进废纸篓（随时可以恢复），选「否」留着。"):
            moved = 0
            for p in items:
                if move_to_trash(p):
                    moved += 1
            ui_log(f"已把 {moved} 个安装文件移进废纸篓", "dim")
            try:
                if not os.listdir(src):
                    move_to_trash(src)
                    ui_log(f"空目录也一并移入废纸篓：{src}", "dim")
            except OSError:
                pass
        else:
            ui_log(f"保留安装文件：{src}", "dim")
        clear_install_source()

    def show_first_run() -> None:
        if config_get("first_run_done", False):
            return
        dlg = tk.Toplevel(root)
        dlg.title("初次使用")
        dlg.transient(root)
        dlg.resizable(False, False)
        dlg.configure(bg=cur_pal["p"]["bg"])
        body = ttk.Frame(dlg, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="欢迎使用 QQ 音乐解密",
                  font=("Helvetica", 15, "bold")).pack(anchor="w")
        ttk.Label(body, justify="left", wraplength=470,
                  text=("程序已安装到「应用程序」，以后从启动台或「应用程序」里"
                        "直接打开就行。\n\n"
                        "在 QQ 音乐里下载过的歌，选好目录点「开始解密」，"
                        "就能拿到能正常播放的文件。\n\n"
                        "下面两项随时可以在主界面改。")
                  ).pack(anchor="w", pady=(10, 10))
        ogg2 = tk.BooleanVar(value=bool(ogg_var.get()))
        del2 = tk.BooleanVar(value=bool(del_src_var.get()))
        ttk.Checkbutton(body, text="允许产出 Ogg / Opus（默认关闭，兼容性差）",
                        variable=ogg2).pack(anchor="w", pady=2)
        ttk.Checkbutton(body, text="转换完成后删除原文件（移进废纸篓）",
                        variable=del2).pack(anchor="w", pady=2)

        def done() -> None:
            if bool(ogg2.get()) != bool(ogg_var.get()):
                ogg_var.set(bool(ogg2.get()))
                toggle_ogg()
            if bool(del2.get()) != bool(del_src_var.get()):
                del_src_var.set(bool(del2.get()))
                toggle_del_src()
            config_set("first_run_done", True)
            dlg.grab_release()
            dlg.destroy()
            root.focus_force()

        ttk.Button(body, text="开始使用", command=done).pack(anchor="e", pady=(16, 0))
        dlg.protocol("WM_DELETE_WINDOW", done)
        dlg.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - dlg.winfo_width()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - dlg.winfo_height()) // 3
        dlg.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        dlg.grab_set()
        dlg.lift()
        dlg.focus_force()

    class _QWriter:
        """把 print 的每一行送进 UI 队列。"""

        def write(self, s: str) -> int:
            for line in s.splitlines():
                if line.strip():
                    tag = None
                    if "] OK " in line:
                        tag = "ok"
                    elif "] FAIL " in line or "[错误]" in line:
                        tag = "fail"
                    elif "] SKIP " in line:
                        tag = "dim"
                    msg_q.put(("log", line, tag))
            return len(s)

        def flush(self) -> None:
            return None

    def open_out_dir() -> None:
        path = out_var.get().strip()
        if not path:
            return
        os.makedirs(os.path.expanduser(path), exist_ok=True)
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", os.path.expanduser(path)], check=False)
            elif IS_WINDOWS:
                os.startfile(os.path.expanduser(path))  # type: ignore[attr-defined]
            else:
                subprocess.run(["xdg-open", os.path.expanduser(path)], check=False)
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("打开失败", str(e))

    def worker(src_dir: str, out_dir: str, recursive: bool,
               fmt_key: str, want_tag: bool, del_src: bool = False) -> None:
        o = copy.copy(opts)
        o.out_dir = out_dir
        o.recursive = recursive
        o.out_format = fmt_key
        o.tag = want_tag
        o.no_ffprobe = True
        o.simple = True
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = _QWriter()  # type: ignore[assignment]
        try:
            probe_writable_dir(out_dir)
            files = discover([src_dir], recursive)
            msg_q.put(("total", len(files)))
            if not files:
                msg_q.put(("done", (0, 0, 0, 0)))
                return
            ctx = BatchContext(o)
            ok = skip = fail = 0
            try:
                for i, f in enumerate(files, 1):
                    msg_q.put(("cur", i, len(files), os.path.basename(f)))
                    r = process_file(f, ctx, i, len(files))
                    if r.status == "ok":
                        ok += 1
                        # 设置里勾了「转换完成后删除原文件」：成功后把源文件移进废纸篓
                        if del_src and os.path.abspath(r.output or "") != os.path.abspath(f):
                            gone = remove_source_after_ok(f, r.output, True)
                            if gone:
                                msg_q.put(("log", f"  已删除原文件 {os.path.basename(gone)}", "dim"))
                            else:
                                msg_q.put(("log",
                                           f"  原文件删除失败（已保留）{os.path.basename(f)}",
                                           "dim"))
                    elif r.status == "skip":
                        skip += 1
                    elif r.status == "fail":
                        fail += 1
                    msg_q.put(("tick", i, len(files)))
                    if ctx.stop:
                        break
            finally:
                ctx.close()
            msg_q.put(("done", (ok, skip, fail, ctx.api_calls)))
        except Exception as e:  # noqa: BLE001  UI 不因异常消失
            msg_q.put(("error", str(e)))
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            log_error("GUI 任务结束")

    def start() -> None:
        if running["on"]:
            return
        src_dir = os.path.abspath(os.path.expanduser(src_var.get().strip()))
        out_dir = os.path.abspath(os.path.expanduser(out_var.get().strip()))
        if not os.path.isdir(src_dir):
            messagebox.showwarning("目录无效", f"音乐目录不存在：\n{src_dir}")
            return
        fmt_key = "auto"
        for k, label in OUTPUT_FORMATS.items():
            if label == fmt_var.get():
                fmt_key = k
                break
        running["on"] = True
        start_btn.configure(state="disabled")
        prog.configure(value=0)
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        txt.configure(state="disabled")
        ui_log(f"输入目录: {src_dir}", "dim")
        ui_log(f"输出目录: {out_dir}", "dim")
        if del_src_var.get():
            ui_log("设置：转换成功后删除原文件（移进废纸篓）", "dim")
        if not ALLOW_OGG:
            ui_log("设置：不产出 Ogg / Opus，遇 Ogg 源转 FLAC", "dim")
        status_var.set("正在扫描…")
        threading.Thread(target=worker,
                         args=(src_dir, out_dir, rec_var.get(), fmt_key,
                               tag_var.get(), bool(del_src_var.get())),
                         daemon=True).start()

    start_btn.configure(command=start)
    open_btn.configure(command=open_out_dir)

    # ---- 检查更新 / 下载新版 ----
    updating = {"on": False}

    def reveal(path: str) -> None:
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", "-R", path], check=False)
            elif IS_WINDOWS:
                subprocess.run(["explorer", "/select,", os.path.normpath(path)],
                               check=False)
            else:
                subprocess.run(["xdg-open", os.path.dirname(path)], check=False)
        except Exception:  # noqa: BLE001
            pass

    def check_update(interactive: bool) -> None:
        if updating["on"]:
            return
        updating["on"] = True
        upd_btn.configure(state="disabled")
        status_var.set("正在检查更新…")
        ui_log(f"检查更新（当前 v{APP_VERSION}）", "dim")

        def work() -> None:
            info = fetch_latest_release()
            msg_q.put(("upd_info", info, interactive))

        threading.Thread(target=work, daemon=True).start()

    def begin_download(info) -> None:
        name, url = pick_update_asset(info.get("assets") or {})
        if not url:
            updating["on"] = False
            upd_btn.configure(state="normal")
            messagebox.showwarning("无法更新", "这个 Release 里没有可下载的 zip 包。")
            return
        dest = os.path.join(os.path.expanduser("~/Downloads"), name)
        status_var.set(f"正在下载 {name}…")
        prog.configure(mode="determinate", maximum=100, value=0)
        ui_log(f"开始下载 {name}", "dim")

        def work() -> None:
            def cb(got: int, total: int) -> None:
                msg_q.put(("upd_prog", got, total))
            try:
                used = download_with_mirrors(url, dest, cb)
                msg_q.put(("upd_done", dest, used))
            except Exception as e:  # noqa: BLE001
                msg_q.put(("upd_err", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def on_update_info(info, interactive: bool) -> None:
        updating["on"] = False
        upd_btn.configure(state="normal")
        if not info:
            status_var.set(f"检查更新失败（网络不通），当前 v{APP_VERSION}")
            ui_log("检查更新失败：连不上 GitHub", "dim")
            if interactive:
                messagebox.showwarning(
                    "检查更新失败",
                    f"连不上 GitHub，稍后再试。\n当前版本 v{APP_VERSION}")
            return
        tag = str(info.get("tag") or "")
        if not version_newer(tag):
            status_var.set(f"已是最新版本 v{APP_VERSION}")
            ui_log(f"已是最新（远端 {tag or '未知'}）", "ok")
            if interactive:
                messagebox.showinfo("已是最新", f"当前 v{APP_VERSION} 就是最新版。")
            return
        status_var.set(f"发现新版本 {tag}（当前 v{APP_VERSION}）")
        ui_log(f"发现新版本 {tag}（当前 v{APP_VERSION}）", "ok")
        if messagebox.askyesno(
                "发现新版本",
                f"当前版本：v{APP_VERSION}\n最新版本：{tag}\n\n"
                "要下载到「下载」文件夹吗？（约 65MB，走国内镜像加速）\n"
                "下载完退出本程序，解压后用新的 .app 替换旧的即可。"):
            begin_download(info)
        else:
            updating["on"] = False

    upd_btn.configure(command=lambda: check_update(True))

    # v1.1.0 留下的是单文件二进制，当前版本改用 .app，启动时清掉（移进废纸篓）；
    # 实际清理已在 main() 里做过一次，这里只把结果写进界面日志
    if LEGACY_CLEANED:
        ui_log(f"已把 v1.1.0 遗留的 {len(LEGACY_CLEANED)} 个二进制移入废纸篓", "dim")
        for _p in LEGACY_CLEANED:
            ui_log(f"  {_p}", "dim")

    def poll() -> None:
        try:
            while True:
                item = msg_q.get_nowait()
                kind = item[0]
                if kind == "log":
                    ui_log(item[1], item[2])
                elif kind == "total":
                    total = item[1]
                    prog.configure(maximum=max(total, 1), value=0)
                    status_var.set(f"发现 {total} 个文件"
                                   if total else "当前目录没有找到受支持的文件")
                elif kind == "cur":
                    i, total, name = item[1], item[2], item[3]
                    status_var.set(f"[{i}/{total}] {name}")
                elif kind == "tick":
                    prog.configure(value=item[1])
                elif kind == "done":
                    ok, skip, fail, calls = item[1]
                    prog.configure(value=prog.cget("maximum"))
                    status_var.set(f"完成：成功 {ok}　跳过 {skip}　失败 {fail}　"
                                   f"API 调用 {calls} 次")
                    running["on"] = False
                    start_btn.configure(state="normal")
                elif kind == "error":
                    ui_log(f"[错误] {item[1]}", "fail")
                    status_var.set("任务失败，详见上方日志")
                    running["on"] = False
                    start_btn.configure(state="normal")
                elif kind == "upd_info":
                    on_update_info(item[1], item[2])
                elif kind == "upd_prog":
                    got, total = item[1], item[2]
                    if total:
                        prog.configure(maximum=total, value=got)
                        status_var.set("下载中 {:.0f}%  （{:.1f}/{:.1f} MB）".format(
                            got * 100.0 / total, got / 1048576.0, total / 1048576.0))
                    else:
                        status_var.set(f"下载中 {got / 1048576.0:.1f} MB")
                elif kind == "upd_done":
                    dest = item[1]
                    prog.configure(value=prog.cget("maximum"))
                    status_var.set("更新包已下载完成")
                    ui_log(f"更新包已保存：{dest}", "ok")
                    if messagebox.askyesno(
                            "下载完成",
                            f"已保存到：\n{dest}\n\n"
                            "退出本程序后解压这个 zip，用新的 .app 替换旧的就好。\n\n"
                            "现在打开所在文件夹吗？"):
                        reveal(dest)
                elif kind == "upd_err":
                    status_var.set("更新下载失败")
                    ui_log(f"[错误] 更新下载失败：{item[1]}", "fail")
                    messagebox.showwarning("下载失败", str(item[1]))
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001  轮询不能中断
            pass
        root.after(80, poll)

    def on_close() -> None:
        if running["on"] and not messagebox.askokcancel(
                "仍在解密", "任务还在进行，确定要退出吗？"):
            return
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(80, poll)

    def first_time_flow() -> None:
        """先问是否删安装文件，再显示初次使用向导（都只做一次）。"""
        try:
            ask_clean_installer()
            show_first_run()
        except Exception as e:  # noqa: BLE001  向导失败不能拖死主窗口
            log_warning(f"首次使用流程异常（忽略）: {e}")

    def raise_window() -> None:
        """从 Finder / .command 里启动时把窗口顶到最前，避免「打开了却看不到」。"""
        try:
            root.deiconify()
            root.lift()
            root.attributes("-topmost", True)
            root.after(700, lambda: root.attributes("-topmost", False))
            root.focus_force()
        except Exception:  # noqa: BLE001  置前失败不影响使用
            pass

    def watch_system_theme() -> None:
        """设置里没固定深浅色时，跟着系统外观实时切换（系统切浅色，界面跟着变）。"""
        try:
            if config_get("dark_mode", None) is None:
                d = system_is_dark()
                if d != bool(dark_var.get()):
                    dark_var.set(d)
                    apply_theme(d)
        except Exception:  # noqa: BLE001  探测失败不影响使用
            pass
        root.after(5000, watch_system_theme)

    root.after(120, raise_window)
    root.after(1000, watch_system_theme)
    root.after(250, first_time_flow)
    # 冒烟测试/自动化用：设置 QQMUSIC_GUI_AUTOSTART=1 时自动开始
    if os.environ.get("QQMUSIC_GUI_AUTOSTART") == "1":
        root.after(300, start)
    root.mainloop()
    return 0


def run_interactive(opts: argparse.Namespace) -> int:
    cli = InteractiveCli(opts)
    try:
        cli.run()
    finally:
        cli.close()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ensure_std_streams()
    opts = build_arg_parser().parse_args(argv)
    global API_PLATFORM
    # 简化版二进制（进程名含 "simple"）且未指定其他模式时，默认进入简化流程；
    # GUI 二进制（进程名含 "ui"）同理默认进图形界面
    if not opts.simple and not opts.gui:
        _act = (opts.interactive or opts.convert or opts.self_test or
                opts.version or
                opts.debug_tools or opts.list_playlists or opts.playlist or opts.favorites)
        _name = os.path.basename(sys.argv[0]).lower()
        if not _act and "simple" in _name:
            opts.simple = True
        elif not _act and "ui" in _name:
            opts.gui = True
    if opts.platform != "auto":
        API_PLATFORM = opts.platform
    if opts.proxy:
        os.environ["QQMUSIC_PROXY"] = opts.proxy
    # 路径统一归一化（兼容引号/shell 转义/file:// /~/%VAR%，Windows 与 Mac）
    opts.out_dir = normalize_user_path(opts.out_dir)
    if opts.log_file:
        opts.log_file = normalize_user_path(opts.log_file)
    if getattr(opts, "db", ""):
        opts.db = normalize_user_path(opts.db)
    if getattr(opts, "prefs", None):
        opts.prefs = normalize_user_path(opts.prefs)
    if opts.paths:
        opts.paths = [normalize_user_path(p) for p in opts.paths]
    log_path = init_logging(opts.log_file)
    log_info(f"=== 会话开始 pid={os.getpid()} platform={API_PLATFORM} "
             f"is_windows={IS_WINDOWS} log={log_path}")
    if opts.version:
        print(f"qqmusic-decrypt {APP_VERSION}"
              + ("（允许 Ogg）" if ALLOW_OGG else "（不产出 Ogg）"))
        return 0
    if opts.self_test:
        run_self_test()
        return 0
    # 装了新版就顺手清掉 v1.1.0 遗留的单文件二进制（搬进废纸篓，可恢复）
    try:
        LEGACY_CLEANED.extend(cleanup_legacy_binaries())
    except Exception as e:  # noqa: BLE001
        log_info(f"清理遗留二进制失败（忽略）: {e}")
    for _p in LEGACY_CLEANED:
        log_info(f"已清理 v1.1.0 遗留二进制: {_p}")
    if opts.debug_tools:
        print("frozen:", getattr(sys, "frozen", None))
        print("_MEIPASS:", getattr(sys, "_MEIPASS", None))
        base = getattr(sys, "_MEIPASS", None)
        if base:
            try:
                print("MEIPASS top:", sorted(os.listdir(base))[:30])
                bdir = os.path.join(base, "bin")
                if os.path.isdir(bdir):
                    print("MEIPASS bin:", sorted(os.listdir(bdir))[:30])
                    for _f in ("ffmpeg.exe", "ffprobe.exe"):
                        _p = os.path.join(bdir, _f)
                        print(_f, "isfile=", os.path.isfile(_p),
                              "access=", os.access(_p, os.X_OK) if os.path.isfile(_p) else None)
            except Exception as e:  # noqa: BLE001
                print("list err", e)
        for name in ("ffmpeg", "ffprobe"):
            p = tool_path(name)
            print(f"{name}: {p}")
            if p:
                r = subprocess.run([p, "-version"], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30)
                print(f"  rc={r.returncode} out={r.stdout[:80]!r} "
                      f"err={r.stderr[:120]!r}")
        return 0

    if opts.gui:
        return run_gui(opts)

    if opts.simple:
        return run_simple_mode(opts)

    if opts.convert:
        return run_convert_mode(opts)

    # 无参数启动 → 交互式菜单；显式 -i/--interactive 同
    no_args = (argv is None and len(sys.argv) == 1) or (
        argv is not None and len(argv) == 0)
    if opts.interactive or no_args:
        return run_interactive(opts)

    remote_requested = bool(opts.list_playlists or opts.playlist or opts.favorites)
    ctx = BatchContext(opts)
    results: List[Result] = []
    remote_error: Optional[Exception] = None
    try:
        # 1) 本地加密文件解密（显式 paths 才做；缺省目录扫描只在纯本地模式启用）
        files: List[str] = []
        if opts.paths:
            files = discover(list(opts.paths), opts.recursive)
        elif not remote_requested:
            inputs = [os.path.expanduser("~/Downloads")]
            lib = default_library_dir()
            if lib and os.path.isdir(lib):
                inputs.append(lib)
            files = discover(inputs, opts.recursive)
        if opts.limit > 0 and not remote_requested:
            files = files[: opts.limit]
        if files:
            print(f"发现 {len(files)} 个候选文件", file=sys.stderr)
            for i, f in enumerate(files, 1):
                results.append(process_file(f, ctx, i, len(files)))
                if ctx.stop:
                    print(f"!! 凭据失效，停止后续 {len(files) - i} 个文件: "
                          f"{ctx.stop_reason}", file=sys.stderr)
                    break

        # 2) 在线歌单 / 我喜欢
        if remote_requested:
            try:
                creds = ctx.get_creds()
                if opts.list_playlists:
                    print_playlists(creds)
                tasks: List[Tuple[int, str]] = []
                if opts.favorites:
                    tasks.append((resolve_favorites_tid(creds), "我喜欢"))
                for tid in opts.playlist:
                    tasks.append((int(tid), f"歌单{tid}"))
                seen: set = set()
                ordered: List[Tuple[int, str]] = []
                for t in tasks:
                    if t[0] not in seen:
                        seen.add(t[0])
                        ordered.append(t)
                for tid, label in ordered:
                    download_playlist_songs(ctx, tid, label, results)
                    if ctx.stop:
                        break
            except Exception as e:  # noqa: BLE001  在线任务异常不崩溃，记录后退出
                remote_error = e
                print(f"\n[错误] 在线任务失败: {e}", file=sys.stderr)
                log_error(f"在线任务失败: {e!r}", exc_info=True)
    finally:
        ctx.close()

    ok = [r for r in results if r.status == "ok"]
    fail = [r for r in results if r.status == "fail"]
    skip = [r for r in results if r.status == "skip"]
    print(f"\n完成: 成功 {len(ok)}, 跳过 {len(skip)}, 失败 {len(fail)}, "
          f"API 调用 {ctx.api_calls} 次")
    log_info(f"完成: 成功 {len(ok)}, 跳过 {len(skip)}, 失败 {len(fail)}, "
             f"API 调用 {ctx.api_calls} 次")
    if fail:
        for r in fail:
            print(f"  FAIL {r.path}: {r.message}", file=sys.stderr)
            log_error(f"FAIL {r.path}: {r.message}")
        return 1
    if remote_error is not None:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        log_error("未捕获异常", exc_info=True)
        print(f"未捕获异常，已写入日志: {LOG_FILE or '(日志不可用)'}", file=sys.stderr)
        raise
