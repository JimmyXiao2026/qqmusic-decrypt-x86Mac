## ⚠️ 首次使用：必须先在终端里执行启动脚本

打包的 `.app` 没有 Apple 签名，从网上下载后会被 Gatekeeper 判为“已损坏 / 无法验证开发者”，
**双击是打不开的**。必须先做一次下面这步：

1. 打开「终端」（Terminal）
2. `cd` 到解压出来的目录
3. 执行 `./Open-GUI.command`

```bash
cd ~/Downloads/qqmusic-decrypt-macos-x86_64      # 允许 Ogg 版是 -ogg 结尾的目录
./Open-GUI.command
```

脚本会去掉隔离标记、补上可执行位，然后把界面打开。跑过这一次之后，以后就可以直接双击 `.app` 了。

## 本版两个包，二选一

| 下载 | 行为 | 适合 |
|---|---|---|
| `qqmusic-decrypt-macos-x86_64.zip` | **严格版**：不产出 Ogg。源是 Ogg 容器（`.mgg`/`.mgg0`/`.mgg1`/`.qmcogg`/`.qmc2`）时自动转 FLAC，格式列表里也没有 ogg / opus | 车机、剪辑软件、老播放器 |
| `qqmusic-decrypt-macos-x86_64-ogg.zip` | **允许版**：Ogg 源原样输出 `.ogg`，格式列表里有 ogg / opus 可选 | 自己听、省体积 |

两个包其余功能完全相同。程序名分别是 `QQMusicDecrypt-UI` 与 `QQMusicDecrypt-UI-Ogg`，
靠文件名里的 `ogg` 判断走哪套策略；也可以用环境变量 `QQMUSIC_ALLOW_OGG=1` 临时放开限制。

> 严格版把 Ogg 转 FLAC **不会提升音质**：Vorbis 是有损压缩，转无损只是换容器，体积会涨十几倍
> （实测 3 秒 Ogg 约 9.8KB → FLAC 约 154KB）。转换失败的文件直接记 FAIL，绝不退回写 `.ogg`。
> MP3 与 FLAC 源两种版本都是原样输出，不会转码。

## v1.3.1 修复（同步上游 dylan121322/qqmusic-decrypt）

- **同名不同版本被误判成同一首而跳过**：以前按 `name` 命名并只比文件名，“我们在场”和“我们在场 (和声伴奏)”会撞成同一个文件、第二首直接被当成已存在跳过。现在改用接口 `title` 命名（带 Live / 伴奏 / 和声伴奏等标记），并给下载文件写入 `qqmusic_songmid` 指纹标签；重跑时读标签在下载前就判定同一首，同名不同版本自动另存 `xxx (2).flac`，绝不覆盖。老版本留下的无指纹文件在文件名有歧义时，下载后比对解码 PCM 的 MD5 确证，确证同曲会补写指纹。
- **子进程按 UTF-8 解码**：Windows 非中文 locale（如 cp1252）下 ffprobe 输出的中文标签解码会抛异常，导致读不到指纹、误判成新文件。现在 ffprobe/ffmpeg 子进程统一 `encoding="utf-8", errors="replace"`。

## v1.3.0 新增

- **自动扫描 QQ 音乐缓存**：界面打开时「音乐目录」的默认值按「`.app` 所在目录（且有受保护文件）→ QQ 音乐 iQmc 缓存 → 当前目录 → 家目录」顺序取；输入框右侧新增「QQ缓存」按钮，一键填入
  `~/Library/Containers/com.tencent.QQMusicMac/Data/Library/Application Support/QQMusicMac/iQmc`。
  从 QQ 音乐下过歌的机器，打开就能直接点「开始解密」。
- **检查更新**：按钮行右侧新增版本号、`启动时检查更新` 勾选框（默认关闭）和 `检查更新` 按钮。
  走国内 GitHub 镜像（`fastgit.cc` 优先，失败自动换 `gh-proxy.com` / `ghfast.top` / `github.moeyy.xyz`，最后回退直连），不挂代理也能查。
  发现新版本会先询问，确认后把对应 zip 下载到 `~/Downloads`，再提示你解压替换——
  运行中的 `.app` 不能被自己覆盖，所以不做静默自替换。下载先写 `.part`，完成才改名。
- **自动清理 v1.1.0 遗留二进制**：`~/Library/QQMusicDecrypted/` 下的
  `qqmusic-decrypt-mac`、`qqmusic-decrypt-mac-simple`（含 `.exe` 变体）在程序启动时**移进废纸篓**
  （不硬删，可恢复；重名自动加时间戳），界面日志与运行日志都会记录清理结果。
- 新增 `-V, --version`：输出 `qqmusic-decrypt 1.3.0`（允许版会追加「（允许 Ogg）」）。

## 其他变化

- 图形界面：目录 / 输出目录选择、输出格式下拉、写标签、包含子目录、进度条、当前文件名、彩色日志、完成统计、打开输出目录；
- 把 `.app` 拖进音乐文件夹再双击也能直接用：界面里的「音乐目录」会自动填成它所在的文件夹（该文件夹确实有 `.qmc*`／`.mgg*` 时才生效）；
- 解密核心提速：Static 11.8 → 224 MB/s、Map 5.1 → 223 MB/s、RC4 4.4 → 5.9 MB/s，80MB 的 mflac 端到端约 0.6 秒；
- 启动更快：`.app` 用 onedir 打包，没有 onefile 的临时解压步骤；ffmpeg 以普通文件放在 `Contents/MacOS/bin/`；
- 自带 ffmpeg / ffprobe（x86_64 静态构建），不需要系统安装任何东西，也不依赖 Homebrew。

## 系统要求

macOS Intel（x86_64），macOS 11 及以上。Apple Silicon 机器可通过 Rosetta 2 运行。

## 校验

```bash
shasum -a 256 -c SHA256SUMS.txt
```