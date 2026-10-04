# AGENTS.md — 搜歌识别项目工作约定

本文件给接手本仓库的 agent 对齐"用户在做什么、该怎么配合"。核心场景是：用户在 Directory Opus 点 `全文件夹识别` 按钮启动 full-folder 流程，然后让 agent **盯**——中间有异常就修、续跑、发飞书，目标是把完整搜歌提示词跑出来。

## 项目在干什么

- 把 VTuber 歌枠直播视频按 DaVinci Resolve 的 EDL/ALE 切成"每首歌一个切片"，对每个切片做 ASR 转写，再生成"网页版 GPT 搜歌提示词"（供 GPT 联网识别歌名/歌手）。
- 用户把 ALE/EDL 丢进 `E:\clip\a`（同时达芬奇渲染出切片视频），点按钮启动。
- 数据根目录：`E:\clip\a`（ALE/EDL、评论缓存、comment_audit、发布提示词）；ASR 工作区 `E:\clip\_asr_work\a`（外部 WAV、SRT、_lyrics_compare、distributed manifest）。

## Resolve / Biliup 并行交付

- 端到端步骤和复盘数据见 [docs/parallel-production-sop.md](docs/parallel-production-sop.md)。
- ALE/EDL 一就绪就启动外部 WAV/ASR 和新 V3 提示词；ASR 不等待 DaVinci MP4 渲染结束。
- Resolve 每个源视频文件夹完成后立即按完整 11 位视频 ID 匹配 Biliup 会话并排入、启动上传；不等待同批其他文件夹、ASR、GPT 或最终命名。
- `autoUpload`、`autoStart` 与自动投稿是不同设置。不要把“不投稿”理解成“不开启上传”，不要关闭上传开关后搁置已入队文件。
- 保持 Resolve 4500 预设的源名称文件名和 `E:\clip\a\[源名称]` 输出路径；不创建 `_delivery_*` 或硬链接别名，不重命名/搬移成品视频。
- 最终完整时间戳歌单副本放在 `E:\clip`；上传进度、ASR/GPT、命名回读、正式投稿分开验收和续跑。

## 启动方式（用户已配置，勿改）

- DOpus 按钮 `全文件夹识别` → `run_comment_timestamp_precheck.bat <root> --asr-mode all --asr-source audio_first --asr-audio-format wav`。
- 实际命令：`python -m app.cli full-folder-identify "E:\clip\a" --models faster_whisper:small --primary-model faster_whisper.small --device cuda --language auto --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 --delete-small-direct-videos-mb 5 --remote-asr auto --remote-asr-host daily-song-list-mac --remote-asr-share 0.482 --asr-mode all --asr-source audio_first`。
- 持久化日志：`%TEMP%\song_serch_lyrics_comment_timestamp_<随机>.log`。用户会把这个日志路径发过来让"盯"。

## "盯"流程的约定（用户明确要求）

1. 用户贴出 wrapper 启动头 + Persistent log 路径 = "帮我盯，有问题自己修"。目标：**产生完整搜歌提示词**（大提示词 `E:\clip\a\网页版GPT大搜歌提示词.md`，多视频合并；单视频直接用该视频小提示词）。
2. 全程可自主：修复代码、重启续跑、发飞书。**不要问"要不要我做"**，直接做。
2.1 只要出现任何异常（崩溃、校验失败、识别错误、评论 429 等），都必须修代码根治，不能只续跑兜底或干等；用户说"盯盯"或只贴日志都同样适用。
3. 轮询日志间隔**不得超过 120 秒**（不要长 sleep 卡住节奏）；异常就诊断修复后 `run_comment_timestamp_precheck.bat` 重启续跑。
3.1 **每轮跑完（成功或失败）都发飞书**：成功 `✅ 完成汇总（视频数/切片数/质量/大提示词路径）`，失败 `🔴 原因 + 已采取动作`。提示词自动发布 GitHub 私密仓库 Marica7731/song_serch_lyrics（published_prompts/ 目录；git 必须经 WSL /usr/bin/git）。
4. 用户授权：识别进程异常终止、达芬奇崩溃 → 自行修复 + 续跑 + 发飞书。**允许改代码**。

## 已知的反复出现的问题与处理

- **CUDA teardown 崩溃**：进程收尾时报 `exit_code=-1073740791`（0xC0000409），常见于 fallback 阶段后。ASR 通常已完成（看 `resolved=x/x`），wrapper 会自动跑严格校验；缺 SRT 的切片续跑补齐即可，一般一次续跑就 exit 0。
- **达芬奇 Resolve 崩溃感知**：`_start_resolve_exit_monitor` 守护线程每 30s 检测 `Resolve.exe`，从运行→退出发飞书。**别改动 `b"RESOLVE.EXE" in completed.stdout.upper()` 的大小写比较**（曾因比较小写串恒 False 导致完全无感知）。
- **评论区 HTTP 429**：`scripts/fetch_comments_firefox_cookies.py --all-missing` 用 yt-dlp + Firefox cookie 抓评论，写入 `youtube_comment_raw/<id>.info.json`，再重跑评论预检即可。别用旧 `E:\DOWNLOAD\cookies.txt`（失效）。
- **复合/插入事件缺源**：EDL 行 `src_in=00:00:00:00` 且无 `Source File Path` 时，fallback 到渲染切片 `V1-xxxx_<id>.mp4`（`build_slice_plan` 已处理：源时长超出就整片，否则 `-ss 0` 正常切）。
- **残缺 WAV**：materialize 探测到 0 时长/无音频流自动删了重建（`CorruptOutputError`），不用管。
- **低质量弱证据**：`RESUME_BLOCKING_QUALITY_REASONS` 含 `repeated_phrase`（勿加 `repeated_clause`，会误伤正常重复副歌）。要救弱证据：`python scripts/upgrade_weak_evidence_asr.py --work-root E:\clip\_asr_work\a --device cuda`（large-v3 补转录，约 8 分钟）。

## 关键文件

- `run_comment_timestamp_precheck.bat`：wrapper（启动、失败发飞书、CUDA teardown 校验）。
- `app/cli.py`：`full-folder-identify` 主流程 + 大提示词合并（`_merge_gpt_prompt`/`_build_edl_timeline_text`）+ 达芬奇监控。
- `scripts/materialize_edl_audio_slices.py`：ALE/EDL → WAV 切片。
- `app/transcribe/distributed.py`：Windows+Mac 双机 ASR（实测吞吐动态分配 + 共享工作池）。
- `scripts/send_feishu_notice.py`：飞书通知（复用 `G:\codex-work\feishupy_deve` hub，不改那个仓库）。
- `scripts/fetch_comments_firefox_cookies.py`：Firefox cookie 抓评论区（解 429）。
- `scripts/upgrade_weak_evidence_asr.py`：弱证据 large-v3 补转录。
- `docs/send-feishu-message.md`：飞书发送说明。

## 完成判据

- 日志出现 `Full-folder identify completed with exit code 0`，且大提示词/小提示词已生成（`merged_markdown_prompts` 非空）。
- 有 `workflow_finished_at`、`folders`、`results` 汇总。
- 有异常时：修复 + 续跑后 exit 0 才算完成；否则明确写"交付未完成"。

## 测试

`python -m pytest tests/ -q`（当前 278 通过）。改动后必须跑。
