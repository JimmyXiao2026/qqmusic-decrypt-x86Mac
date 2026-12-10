## ⚠️ 首次使用：必须先在终端里执行启动脚本

打包的 `.app` 没有 Apple 签名，从网上下载后会被 Gatekeeper 判为“已损坏 / 无法验证开发者”，
**双击是打不开的**。必须先做一次下面这步：

1. 打开「终端」（Terminal）
2. `cd` 到解压出来的目录
3. 执行 `./Open-GUI.command`

```bash
cd ~/Downloads/qqmusic-decrypt-macos-x86_64
./Open-GUI.command
```

脚本会去掉隔离标记、补上可执行位，**把 `.app` 安装到「应用程序」文件夹**，注册给系统，然后把界面打开。
每一步都在终端里打印结果，日志同时写到 `~/Library/Application Support/QQMusicDecrypt/install.log`。
装好之后从启动台或「应用程序」里直接打开就行，解压目录可以整个删掉（界面第一次打开时会问你删不删）。

## v1.5.0 变更

- **换了应用图标**：紫粉渐变的双八分音符，随包内置 `.icns`（16 到 1024 全尺寸），装进「应用程序」后 Dock 和启动台都显示新图标，不再是 PyInstaller 默认图标。
- **新增深色模式**：界面右上角「深色模式」勾选框，一键切换整套配色（窗口、输入框、按钮、下拉框、进度条、滚动条、日志区文字颜色都跟着变）。首次打开按系统外观决定；没手动改过时跟随系统，系统切深色界面 5 秒内自动跟着变；手动改过就固定，写进 `config.json` 的 `dark_mode`。
- 窗口标题、`--version` 同步为 1.5.0。
- 深色模式判断用 `defaults read -g AppleInterfaceStyle`（深色返回 `Dark`，浅色该键不存在），不弹自动化授权框、不引入 PyObjC；每 5 秒跟一次系统外观，手动勾过之后就不再跟随。
- `Open-GUI.command` 与 v1.4.1 完全相同（安装 → 注册 → 打开，日志在 `~/Library/Application Support/QQMusicDecrypt/install.log`），这一版没有改动安装逻辑。

## v1.4.1 修复

- **安装不再静默失败**：`Open-GUI.command` 每一步都打印结果，`ditto` 失败自动改用 `cp -R`，复制后校验 `Contents/MacOS` 是否完整；旧版把错误全丢进 `/dev/null`，装不上时终端只留一句「可能没有权限」。
- **安装后用 `lsregister` 注册 app**：以前装进「应用程序」后启动台/聚焦要等系统自己扫，可能几分钟内搜不到，看起来像没装上。
- **窗口自动置前**：从 Finder / 终端启动时把主窗口 `lift` + 短暂置顶 + 取焦点，「装完没反应」里有一半是窗口开在别的窗口后面。
- **安装日志**：统一写到 `~/Library/Application Support/QQMusicDecrypt/install.log`，出问题直接看这个文件。

## 只有一个包，两个开关

| 开关（界面里勾选，随时能改） | 默认 | 作用 |
|---|---|---|
| 允许产出 Ogg / Opus | 关 | 关闭时 Ogg 容器（`.mgg`/`.mgg0`/`.mgg1`/`.qmcogg`/`.qmc2`）一律转 FLAC，格式下拉里也没有 ogg/opus；打开后原样输出 `.ogg`/`.opus` |
| 转换完成后删除原文件 | 关 | 打开后每个成功的文件把源文件移进废纸篓（可恢复） |
| 深色模式 | 跟随系统 | 勾上立即切深色并记住；取消回浅色。没手动动过时跟随系统外观 |

三项都存在 `~/Library/Application Support/QQMusicDecrypt/config.json`，下次启动保持；
第一次打开界面会有「初次使用」小窗把前两项讲一遍。也可以用环境变量 `QQMUSIC_ALLOW_OGG=1` 临时覆盖。

> 把 Ogg 转 FLAC **不会提升音质**：Vorbis 是有损压缩，转无损只是换容器，体积会涨十几倍
> （实测 3 秒 Ogg 约 9.8KB → FLAC 约 154KB）。转换失败的文件直接记 FAIL，绝不退回写 `.ogg`。
> MP3 与 FLAC 源默认原样输出，不会转码。

## v1.4.0 变更

- **启动脚本自动安装**：`Open-GUI.command` 现在会把 `.app` 装进「应用程序」（`/Applications` 不可写时退回 `~/Applications`），用临时名整体替换，不会留下半个 `.app`。装完直接打开界面，以后从启动台/「应用程序」打开即可。
- **合并成一个包**：不再分「严格版 / 允许 Ogg 版」。是否产出 Ogg 变成界面开关，所有功能只有一个 `QQMusicDecrypt-UI.app`，Releases 只有一个 zip。
- **两个界面开关**（都写在 `~/Library/Application Support/QQMusicDecrypt/config.json`，随时可改、重启保持）：
  「允许产出 Ogg / Opus」默认关（Ogg 源一律转 FLAC，下拉里不列 ogg/opus）；「转换完成后删除原文件」默认关（成功后把源文件移进废纸篓）。
- **初次使用向导**：安装后第一次打开界面，先问要不要把解压出来的安装文件移进废纸篓（只认 `.app`、`.command`、`README/TECHNICAL/DISCLAIMER/LICENSE/SHA256SUMS.txt`，音乐文件绝对不碰），再显示一个说明窗，把上面两项讲一遍并让你先勾好。
- 剩余版本号文字（窗口标题、`--version`）跟着设置走，不再靠文件名判断。

## v1.3.0 新增

- **同名不同版本不再被误判成同一首而跳过**（同步上游 dylan121322/qqmusic-decrypt）：以前按 `name` 命名并只比文件名，“我们在场”和“我们在场 (和声伴奏)”会撞成同一个文件、第二首直接被当成已存在跳过。现在改用接口 `title` 命名（带 Live / 伴奏 / 和声伴奏等标记），并给下载文件写入 `qqmusic_songmid` 指纹标签；重跑时读标签在下载前就判定同一首，同名不同版本自动另存 `xxx (2).flac`，绝不覆盖。老版本留下的无指纹文件在文件名有歧义时，下载后比对解码 PCM 的 MD5 确证，确证同曲会补写指纹。
- **子进程统一按 UTF-8 解码**：Windows 非中文 locale（如 cp1252）下 ffprobe 输出的中文标签解码会抛异常，导致读不到指纹、误判成新文件。现在 ffprobe / ffmpeg 子进程一律 `encoding="utf-8", errors="replace"`。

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