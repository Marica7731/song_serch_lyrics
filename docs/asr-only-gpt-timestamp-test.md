# ASR-only GPT 歌曲时间戳流程

## 一键入口

标准入口把下载、ASR、匿名提示词发布、GPT 提交、答案回收、排除不确定项和私库归档串成一次可续跑的运行：

```powershell
cd G:\codex-work\song_serch_lyrics
py -3.11 scripts\asr_only_gpt_timestamp.py BV1ZehV6LEMc
```

也可双击仓库根目录的 `run_asr_only_gpt_timestamp.bat`，输入 BV 号。相同 BV 有未完成运行时默认续跑；已经完成时拒绝悄悄覆盖。明确需要独立重做时才传 `--new-run`。

脚本负责：

1. 用 BBDown 下载音频并规范化为 16 kHz 单声道 WAV，再调用项目已配置的 Whisper-JA 760M 模型（`whisper_transformers:ja_760m`）生成原生时间戳 SRT。运行器校验固定模型 revision 和权重 SHA-256，并要求 Windows CUDA worker 实际返回 `cuda:0`；CUDA 不可用时明确失败，不退回 CPU。默认模型快照和 Python 运行环境路径与 `config.yaml` 的 `paths.whisper_ja_760m_model_path`、`paths.whisper_ja_760m_runtime_python` 一致；可分别用 `SONG_ASR_WHISPER_JA_760M_MODEL` 与 `SONG_ASR_WHISPER_JA_760M_PYTHON` 覆盖。
2. 只把通用说明和 SRT 放进匿名提示词，通过现有私库发布器发布，再用默认浏览器桥提交到本轮新 GPT 会话。
3. 只在本次任务显式启用答案回读时，等待同一会话的最终回答稳定后收回到运行目录。GPT 标记为不确定的行不会进入最终歌单。
4. 将歌单作为单独文件提交并推送到 `asr_timestamp_results/<BV号>/<运行号>.md`。GPT 不直接持有 GitHub 写权限；本地编排器根据已提交的回答完成归档，并保存提交、SHA 和路径回执。
5. 如显式启用 `--publish-comment`，把本轮确定曲目整理成一条可点击的 Bilibili 时间戳评论，通过 WDC `yt_comment_automation.review_cli approve → apply` 发布并回读；评论成功后由同一发布流程向飞书发送成功通知。审核内容来自本轮过滤后的 `songlist.md`，不会直接批准 WDC 中旧的草稿歌单。

默认只归档 GitHub，不发飞书文件，也不发布 Bilibili 评论。单视频或批量任务如获授权要发布评论，可加 `--publish-comment`；评论成功后 WDC 会发送成功通知。结果文件飞书发送是独立动作；单视频或批量入口都必须显式加 `--send-feishu`，默认不发送附件。两种飞书消息分别记录，不能相互代替。

## 只恢复既有运行的 ASR

若一个运行目录的下载与 WAV 回执有效、但 ASR 失败，可用 PowerShell 7 启动 `scripts\resume_asr_only.ps1`。启动器核对 PowerShell 7、BV、run 目录和 manifest，再调用 Windows Python 3.11 的 `--asr-only --resume` 模式；该模式核对 WAV SHA-256，只执行 ASR 并立即退出，不重新下载，也不进入提示词发布、GPT、GitHub 归档、Bilibili 评论或飞书发送。成功后原 `run_id` 保持不变，manifest 的 ASR 阶段记录为 `complete`，整次运行仍保持未完成状态。

```powershell
pwsh -NoProfile -File scripts\resume_asr_only.ps1 `
  -Bvid BV1tVyezBE69 `
  -RunRoot "G:\codex-work\song_serch_lyrics\run_artifacts\single_video_timestamps\BV1tVyezBE69_20261225T211624_b18faf8e"
```

PowerShell 7 是本机启动器，调用 Windows Python 3.11 和项目现有的 Whisper-JA CUDA worker。该流程不调用 WSL。此模式要求保留目录内原 WAV 与 `audio_receipt.json` 匹配，不会创建新运行目录。

## 多视频批次与 DOpus 按钮

从 WDC 的 `data/codex_review` / 当前轮运行记录中确认哪些 BV 没有评论区时间戳歌单后，把完整 BV 号一次性填入 DOpus 的 **ASR时间戳批量识别** 按钮，使用空格、逗号、分号或顿号分隔。按钮会询问是否发布评论；选择“是”后，逐条运行 ASR-only 流程并经 WDC 审核发布、回读评论及发送飞书成功通知。所选 BV 需已有 WDC Codex 审核队列记录；缺记录、内容不一致或状态不明时保留失败回执，不自动创建或重发。批量默认不发送结果文件；只有显式传入 `--send-feishu` 才发送独立结果文件，文件发送和评论成功通知是独立回执。

批次入口：

```powershell
py -3.11 -X utf8 scripts\asr_only_gpt_timestamp_batch.py BVxxxxxxxxxx,BVyyyyyyyyyy --publish-comment
```

不发布评论时省略 `--publish-comment`；默认不发送结果文件。确实需要单独发送文件时显式加 `--send-feishu`。先用 `--dry-run` 查看逐项计划；启用评论时，有效的已完成运行会只补评论交付，不重跑 ASR/GPT。dry-run 不启动 BBDown、ASR、GPT、GitHub、Bilibili 评论或飞书动作。

正式批次按顺序续跑。Whisper-JA CUDA worker 的超时和推理错误按 worker 回执处理，不切换 CPU。音频不超过 5 分钟时一次转写完整 WAV；更长音频拆成 5 分钟核心窗口并在两侧保留 5 秒上下文，逐窗保存带模型、源 WAV、窗口边界和记录哈希的检查点。若单 BV 子流程因 ASR 失败退出，或 ASR 清单仍为 `running` 但记录的识别进程已退出，批次会在确认 WAV 哈希未变、没有部分 SRT/result 且尚无 GPT、评论或飞书后续回执后，自动续跑同一运行目录；每个 BV 最多启动三次单 BV 子流程，重试次数和原因写入批次清单及事件。无法确认进程已退出时不自动重试。只有单 BV 流程、完整 ASR/SRT、同一 GPT 答案回读及远端结果校验均有成功回执，批次才记为成功；重试未成功不得记成成功。所有 BV 都失败时批次终态为 `failed`；部分成功、部分失败或需要核对时为 `partial`。其他阶段失败时继续后续 BV；状态不明的 GPT、评论或飞书动作不重发。旧目录若缺少运行清单，却已有提示词、结果或飞书文件等可能跨出本机的产物，会标成 `review_required`，不重放该 BV，但继续后续 BV。批次清单、事件和每个 BV 的控制台日志写入 `run_artifacts\single_video_timestamp_batches\<batch-id>\`。每个 BV 的 ASR、GPT、歌单与评论/飞书回执仍保存在各自的 `run_artifacts\single_video_timestamps\<BV>_<run-id>\`。

长音频检查点只复用与当前模型 revision、模型 SHA、源 WAV SHA、采样参数和窗口边界完全匹配的记录。每个临时窗口 WAV 在推理后清理，完整源 WAV 保留；没有完整有效 SRT 时，不会提交 GPT 或交付部分转写。

安装按钮到当前已有工具栏（不创建或重排工具栏）：

```powershell
pwsh -NoProfile -File scripts\install_asr_timestamp_dopus.ps1 -ToolbarPath "$env:APPDATA\GPSoftware\Directory Opus\Buttons\Applications.dop"
```

安装器会备份现有工具栏、拒绝重复按钮和本地已编辑的 UserCommand，并在写入前后验证 XML、按钮指向与模板哈希。按钮安装完成后用户可以自行点击；安装器和验证步骤不会启动生产批次。

## 当前运行与产物

- 每次运行位于 `run_artifacts\single_video_timestamps\<BV号>_<运行号>\`，包含 `run_manifest.json`、追加式 `stage_events.jsonl`、分阶段日志和输入/输出 SHA 回执。
- GPT 的原始回答保存在 `gpt_asr_only_timestamp_result.md`；筛掉明确不确定项后的交付歌单是 `songlist.md`。
- `github_publish_receipt.json` 记录 GPT 输入提示词的发布结果；`chatgpt_send_receipt.json` 记录唯一 GPT job；`gpt_answer_receipt.json` 记录本次答案回读；`github_result_receipt.json` 记录结果文件 commit/push。
- `bilibili_comment_message.txt`、`bilibili_comment_receipt.json` 记录启用评论时的正文、rpid、B 站回读和评论成功飞书通知 message_id。
- `feishu_send_receipt.json` 记录独立结果文件发送；它不代替评论成功通知回执。
- 验收提示词发布时，核对 `github_publish_receipt.json` 的 `pushed`、唯一 `raw_links` 与 `prompt_sha256`；结果归档会在 push 后读取私库目标分支并逐字节比对本地 `songlist.md`。验收 `github_result_receipt.json` 时要求 `status=pushed`、`readback_status=verified`、SHA-256 和字节数一致，并核对 `commit`、`branch`、`path`。歌单文件使用 LF 换行，避免 Windows 文本换行转换让本地与远端字节不一致。仅有本地 commit 或 push 命令退出码不足以证明远端文件可读。
- 如果任务在已有 `submitted` 回执后中断，只能继续同一个 job 并回收答案；状态不明或缺少 job ID 时停止重发，保留现场供核对。
- 每个阶段先验证已有文件和回执，再决定是否执行；已完成的下载、ASR、提示词提交或 GitHub 归档会复用，不自动重做。
- WDC 已有与本轮正文相同的 `applied` 评论时，只做实时 `verify` 并恢复本地回执；已有不同评论、`applying` 或状态不明时停止，不覆盖、不重复发布。
- 评论成功通知以 WDC `feishu_notification.status=sent` 和 message_id 为准。独立结果文件发送若状态不明，先核对原消息，不自动重发。

## GPT 回答回读扩展

答案回读是 ASR-only 流程的专用可选能力。默认 Timeline SOP 请求不带 `capture_answer`，仍以新的 `submitted` 回执作为终态，不等待 GPT 回答。

首次使用时，在默认浏览器启用开发者模式并加载本仓库解包扩展 `scripts\chatgpt_default_browser_extension`。扩展代码更新后，需要在扩展管理页重新加载，才能让浏览器使用更新后的脚本；ASR-only 答案回读最低兼容版本为 1.5.2，现有 1.5.3 可用，不以版本号阻止提交。重新打开浏览器只会刷新扩展页面连接，不会重载单独运行的 Python 桥接进程；桥接脚本更新后，需要单独重启监听 `127.0.0.1:18765` 的桥接进程。

发送阶段只有桥返回 `status=submitted` 且带 `job_id` 才记发送成功；重试尝试本身不算成功。批次完成还要求同一 job 的答案回读和 GitHub 结果远端校验。ASR-only 显式启用草稿替换：输入框已有文字不作为失败条件；如果当前标签仍处于旧对话，扩展先启动新聊天，再将输入框全文替换为本轮提示词后发送。Timeline SOP 不启用此选项，仍保留原有空输入框检查。答案回读验收按同一 job 核对：`chatgpt_tab_prepare_receipt.json` 的 `request_id` 必须与 `chatgpt_send_receipt.json` 的 `tab_request_id` 一致；发送回执必须是本轮 `submitted`，并有 `job_id`、`capture_answer=true`。批量验收还会核对该标签号与清单的 `client_request_id`。`gpt_answer_receipt.json` 必须是 `captured`，其 `job_id` 与提交回执一致，且记录的 SHA-256、字节数与 `gpt_asr_only_timestamp_result.md` 实际文件匹配。早期人工试跑允许 `manual_readback`，但要保留同一提交的任务号和文件哈希。回读失败或状态不明时续跑同一 run/job；不能再发一份提示词来代替回执。

## 结果对照

首次 GPT 识别必须保持盲测：提交前不把已知歌单、评论区时间、标题线索或其他模型答案加入提示词。保存本轮原始回答并生成 `songlist.md` 后，才进行独立核验：

1. 用 ASR SRT 检查每个歌名附近的发音、歌词片段和相邻时间码；再回听原始音频对应位置，确认起唱点及可辨认的结束点。
2. 用官方歌单、演出说明或音乐来源核对歌名与歌手。评论区信息只作弱线索，不能单独推翻官方来源或音频证据。
3. 记录 GPT 时间与人工核对时间、偏差秒数、曲名/歌手核对来源及结论。建议表头：`GPT起点 | GPT终点 | 歌曲/歌手 | 音频核对起止 | 偏差 | 曲名证据 | 结论`。若结尾无法可靠判断，按本任务偏好只保留起点，不编造终点。
4. 保留 `gpt_asr_only_timestamp_result.md` 作为 GPT 原答、`songlist.md` 作为自动排除明确不确定项后的结果；人工修订另存为运行目录中的 `result_comparison.md`，不要覆盖原答或自动结果。尚不能确认的曲目继续排除。

## 关闭本轮页面

扩展创建的 GPT 标签需要保持打开，直到答案已回读且上述文件哈希/字节数核验通过；回读失败时不要关闭，以便从同一 job 续跑。完成后只关闭本轮扩展新建的 ChatGPT 标签，不关闭运行前已存在的 ChatGPT 标签。优先用 `gpt_answer_receipt.json` 的 `chatgpt_conversation_id` 与浏览器页面 URL 对应，必要时再结合 `browser_tab_id`、`chatgpt_tab_prepare_receipt.json` 的 `request_id` 和桥诊断里的 `background_tab_created` 事件确认；若无法唯一辨认，就保留页面并记录待核对，不要猜测关闭其他页面。页面关闭不替代或修改 submitted、答案、结果文件等运行回执。

## 安装与运行依赖

- Windows PowerShell 7、Python 3.11、BBDown、FFmpeg/FFprobe、NVIDIA CUDA 驱动、`config.yaml` 指定的 Whisper-JA 760M 模型快照和 Windows worker 环境。ASR-only 的模型身份固定为 `whisper_transformers:ja_760m`；它不会启动 WSL 或选择 MOSS。
- 已登录 ChatGPT 的默认浏览器、现有本地桥 `http://127.0.0.1:18765` 和本仓库扩展。
- 现有私库 Git 发布凭据和分支 `song_serch_lyrics`。提示词发布及结果归档都复用仓库 Git 配置，不复制 token 到配置或日志。

首次设置参考 [时间线编号 SOP 的浏览器桥接配置](timeline-number-sop.md#网页-gpt-桥)。

## 与生产 SOP 的边界

该工具只处理用户指定的视频音频、ASR 时间戳识别和结果交付。它不调用 Resolve、Biliup 草稿导入、评论区抓取或 V3 命名上下文。评论时间、标题、频道信息、已知歌单和其他模型输出不进入 GPT 首轮输入；显式启用评论时，评论正文只使用本轮已归档并过滤不确定项后的歌单生成。

Timeline SOP 与本流程共用默认浏览器桥和私库发布器，但普通 Timeline job 不开启答案回读。只有这个 ASR-only 入口向桥提交 `capture_answer=true` 和当前 run 内答案路径。
