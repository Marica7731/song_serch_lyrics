# ASR-only GPT 歌曲时间戳流程

## 一键入口

标准入口把下载、ASR、匿名提示词发布、GPT 提交、答案回收、排除不确定项和私库归档串成一次可续跑的运行：

```powershell
cd G:\codex-work\song_serch_lyrics
py -3.11 scripts\asr_only_gpt_timestamp.py BV1ZehV6LEMc
```

也可双击仓库根目录的 `run_asr_only_gpt_timestamp.bat`，输入 BV 号。相同 BV 有未完成运行时默认续跑；已经完成时拒绝悄悄覆盖。明确需要独立重做时才传 `--new-run`。

脚本负责：

1. 用 BBDown 下载音频，规范化为 16 kHz 单声道 WAV，再用 `config.yaml` 固定的 Whisper-JA 760M CUDA 环境生成带原生时间戳的 SRT。
2. 只把通用说明和 SRT 放进匿名提示词，通过现有私库发布器发布，再用默认浏览器桥提交到本轮新 GPT 会话。
3. 只在本次任务显式启用答案回读时，等待同一会话的最终回答稳定后收回到运行目录。GPT 标记为不确定的行不会进入最终歌单。
4. 将歌单作为单独文件提交并推送到 `asr_timestamp_results/<BV号>/<运行号>.md`。GPT 不直接持有 GitHub 写权限；本地编排器根据已提交的回答完成归档，并保存提交、SHA 和路径回执。

如确实需要通过 WDC 的 `yt_comment_automation` 发送结果文件，可在同一命令加 `--send-feishu`。默认只归档 GitHub，不发飞书，也不会写入 Bilibili 评论。

## 当前运行与产物

- 每次运行位于 `run_artifacts\single_video_timestamps\<BV号>_<运行号>\`，包含 `run_manifest.json`、追加式 `stage_events.jsonl`、分阶段日志和输入/输出 SHA 回执。
- GPT 的原始回答保存在 `gpt_asr_only_timestamp_result.md`；筛掉明确不确定项后的交付歌单是 `songlist.md`。
- `github_publish_receipt.json` 记录 GPT 输入提示词的发布结果；`chatgpt_send_receipt.json` 记录唯一 GPT job；`gpt_answer_receipt.json` 记录本次答案回读；`github_result_receipt.json` 记录结果文件 commit/push。
- 如果任务在已有 `submitted` 回执后中断，只能继续同一个 job 并回收答案；状态不明或缺少 job ID 时停止重发，保留现场供核对。
- 每个阶段先验证已有文件和回执，再决定是否执行；已完成的下载、ASR、提示词提交或 GitHub 归档会复用，不自动重做。

## GPT 回答回读扩展

答案回读是 ASR-only 流程的专用可选能力。默认 Timeline SOP 请求不带 `capture_answer`，仍以新的 `submitted` 回执作为终态，不等待 GPT 回答。

首次使用或代码更新后，在默认浏览器的 `chrome://extensions` 重载本仓库解包扩展 `scripts\chatgpt_default_browser_extension`。ASR-only 一键入口会在建标签前检查桥回报的扩展版本至少为 1.5.0；未更新时会明确停止，不会提交任务。扩展只回传这次 job 的最终助手正文，桥只接受与已提交 job 对应、目标位于本次运行目录内的回读，并以 SHA-256 和字节数确认。

## 安装与运行依赖

- Windows Python 3.11、BBDown、FFmpeg/FFprobe，以及 `config.yaml` 中固定的 ASR Python 和模型目录。
- 已登录 ChatGPT 的默认浏览器、现有本地桥 `http://127.0.0.1:18765` 和本仓库扩展。
- 现有私库 Git 发布凭据和分支 `song_serch_lyrics`。提示词发布及结果归档都复用仓库 Git 配置，不复制 token 到配置或日志。

首次设置参考 [时间线编号 SOP 的浏览器桥接配置](timeline-number-sop.md#网页-gpt-桥)。

## 与生产 SOP 的边界

该工具只处理用户指定的单个视频音频和 ASR。它不调用 Resolve、Biliup、评论区抓取或 V3 命名上下文。评论时间、标题、频道信息、已知歌单和其他模型输出不进入 GPT 输入；如需比较，必须在 GPT 回答归档后另做评估。它不发布 Bilibili 评论。

Timeline SOP 与本流程共用默认浏览器桥和私库发布器，但普通 Timeline job 不开启答案回读。只有这个 ASR-only 入口向桥提交 `capture_answer=true` 和当前 run 内答案路径。
