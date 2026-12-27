# music_id_local

> 2026-07-27：DOpus 的 `全文件夹识别` 与 `评论优先识别` 均改为外部 WAV 音频优先链路。前者固定传入 `--asr-mode all --asr-source audio_first`，一次性批量恢复全部有效 EDL 事件后自动跑完全量 ASR；后者固定传入 `--asr-mode needs_asr --asr-source audio_first`，只恢复评论缺口/冲突事件。两者都不等待 DaVinci 视频切片，也不在生产目录生成 MKV/MP4 中间产物。`全文件评论获取` 仍保持只抓评论。

本地离线歌曲识别工具，优先做歌名识别，识别不稳或失败时自动导出歌词，方便人工检索。当前生产 ASR 固定为 Whisper-JA 760M revision `00daeaf3b79a85c5c52474147cc80b4370deae7f`：Windows 使用 CUDA、Mac 使用 MPS，复用两端已部署的同一权重和 Transformers 环境。模型输出原生分段时间戳；时间边界尚未用人工标注验证。Cohere-ASR-JA、Faster-Whisper、OpenAI Whisper 与 MOSS Q4Mix-v2 保留为显式对照或兼容运行，不作为默认回退。

Resolve 渲染、ALE/EDL→ASR/GPT 与 Biliup 文件上传的并行生产流程见 [并行生产 SOP](docs/parallel-production-sop.md)。ASR 可在 ALE/EDL 就绪后先行；Biliup 应在每个成品文件夹完成后立即开始上传，无需等待 GPT 命名或整批渲染结束。投稿是独立于文件上传的步骤。

## 当前实现状态

- 已实现：目录扫描、FFmpeg 抽音频、Demucs runner 封装、Silero VAD 分段、Whisper 歌词转写、歌词检索、旋律分支基础实现、双通道融合、失败歌词导出、CSV/JSON/TXT 输出、缓存与断点续跑
- 当前 ASR 默认权重是 `whisper_transformers:ja_760m`，固定为 revision `00daeaf3b79a85c5c52474147cc80b4370deae7f`；Windows 使用本地 Transformers CUDA worker，Mac 使用已部署的 Transformers MPS worker。Mac 端只传输本轮 WAV 与 worker，不逐轮传输模型权重。
- 已做降级：如果 `demucs` 不在 PATH，会直接回退为使用原始音频；如果 RMVPE 未接入，旋律分支用 `librosa.pyin` 做基础 F0 提取；如果索引只有歌词，也能工作
- 后续建议增强：真正接入 RMVPE 官方推理、FAISS 持久化索引、多进程批处理、FunASR/SenseVoice 原生 backend、评测脚本细化

## 安装

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
py -3.11 -m pip install -r requirements.txt
```

额外要求：

- 安装 FFmpeg，并确保 `ffmpeg` 在 PATH 中
- 如果要启用 Demucs CLI，请安装 `demucs`
- 如果要跑 faster-whisper，首次会下载模型

## 模型和缓存目录

默认把大模型和缓存尽量放到 `D:`，避免占 C 盘。你当前环境可以访问其他盘，所以项目已经按这个方向配置。

运行前可选设置：

```powershell
$env:MUSIC_ID_MODEL_DIR = "F:\music_id_models"
$env:MUSIC_ID_CACHE_DIR = "F:\music_id_cache"
$env:MUSIC_ID_OUTPUT_DIR = "C:\Users\终焉\Documents\Codex\song_serch_lyrics\data\outputs"
```

也可以直接修改 [config.yaml](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/config.yaml) 中的 `paths`。

## 本地曲库格式

歌曲库可先只有歌词。每首歌支持 `.json` 或 `.txt`。

### JSON 示例

```json
{
  "song_id": "uuid-or-empty",
  "title": "song title",
  "artist": "artist name",
  "lyrics_raw": "日语歌词全文",
  "lyrics_kana": "",
  "lyrics_phoneme": "",
  "melody_ref": "",
  "audio_ref": "",
  "melody_vector": []
}
```

### TXT 示例

- 文件名作为 `title`
- 文件内容作为 `lyrics_raw`

## CLI

构建曲库：

```powershell
py -3.11 -m app.cli build-db --songs-dir .\data\songs --out .\data\indexes
```

识别单个视频：

```powershell
py -3.11 -m app.cli identify .\samples\input.mp4 --top-k 10
```

批量识别整个文件夹：

```powershell
py -3.11 -m app.cli batch-identify .\videos --top-k 10 --recursive
```

指定 fallback 引擎：

```powershell
py -3.11 -m app.cli batch-identify .\videos --fallback-engine faster_whisper
py -3.11 -m app.cli batch-identify .\videos --fallback-engine funasr
py -3.11 -m app.cli batch-identify .\videos --fallback-engine sensevoice
```

只导出失败项歌词：

```powershell
py -3.11 -m app.cli export-unidentified-lyrics .\videos --engine faster_whisper
```

只跑歌词导出，不做歌名识别：

```powershell
py -3.11 -m app.cli batch-transcribe-lyrics .\videos --engine faster_whisper
```

批量转写并输出搜歌提示词：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language auto --num-workers 1 --parallel-prompt-groups
```

一次处理多个文件夹时，按参数顺序串行执行，避免多个文件夹同时占 GPU：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\folder1" "E:\clip\a\folder2" --recursive --device auto --parallel-prompt-groups
```

如果直接传入父目录，例如 `E:\clip\a`，程序会先判断它本身是否有视频文件：

- 如果 `E:\clip\a` 下直接有视频，就按这个目录作为一个任务跑
- 如果 `E:\clip\a` 下没有直接视频，就自动展开为一级子文件夹，并按子文件夹串行跑
- 这样不会把整个父目录合并成一个递归大任务，也不会一次性开出大量提示词窗口

如果你想强制指定语言：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language en
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language ja
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language auto
```

也可以直接把一个或多个“里面直接有 mp4/mkv 等视频”的歌枠文件夹拖到 [run_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_folder_transcribe.bat) 上运行。这个入口是安全的选中文件夹入口，会拒绝 `E:\clip\a` 这类父目录，避免误扫整层目录。

本项目现在维护以下 7 个 DOpus 用户命令：

ASR-only 歌曲时间戳按钮及其批量子流程使用 MOSS Transcribe-Diarize Base Q4Mix v2（`moss_q4mix_v2`）的 WSL2 CUDA 运行时；模型 SHA-256 与 CUDA `cuda0` 后端校验通过后才会生成 ASR 回执。Timeline SOP 的模型配置独立且保持不变。详细运行与回执说明见 [ASR-only GPT 时间戳流程](docs/asr-only-gpt-timestamp-test.md)。

- [全文件夹识别.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件夹识别.ouc)：常规大任务全量入口；当前面板、拖入或选中一个根目录后，要求根目录先存在同名 `Timeline *.ale/*.edl` 对。启动时先抓 YouTube 评论区/简介时间戳并生成 `网页版GPT评论预检大提示词_第XX组.md`，随后按 ALE/EDL 生成外部 WAV，并以 `--asr-mode all --asr-source audio_first --asr-audio-format wav` 对所有匹配切片跑 ASR，不等待本地视频切片渲染稳定。需要“评论完整就跳过 ASR”的省算力模式时，用独立的 `评论优先识别` 按钮或 CLI `--asr-mode needs_asr`。这个入口不再额外生成 `网页版GPT批量识别大提示词_第XX组.md`。
- [全文件夹识别（评论优先）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件夹识别（评论优先）.ouc)：显示名为 `评论优先识别` 的省算力入口；同样先生成评论预检 MD，但以 `--asr-mode needs_asr --asr-source audio_first` 只跑评论未覆盖、时间戳错位/冲突，以及联网确认存在同名歧义的缺歌手切片。缺歌手但网络上没有其他同名歌时，直接补全规范歌手，不切 WAV。它直接从 ALE/EDL 源文件切出外部 WAV，不等待达芬奇视频切片。
- [全文件评论获取.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件评论获取.ouc)：只测试评论区/简介时间戳歌单获取；当前面板、拖入/选中一个根目录，或拖入/选中该目录下任意 `.ale/.edl` 文件后，实时抓 YouTube 评论区/简介，直接输出 `评论区时间戳歌单_mini.md`，内容按 `歌单_*.md` mini 格式排列，只含主歌单和开始时间索引，不跑 ASR。
- [批量识别（选中文件夹）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/批量识别（选中文件夹）.ouc)：明确要转写一个或多个视频文件夹时使用；支持拖入文件夹或选中文件夹，按目标顺序串行进入同一个父进程队列，点击时删除 5MB 以下直属视频切片，并在多文件夹时按每组最多 3 个文件夹、首数尽量均衡额外生成 `网页版GPT批量识别大提示词_第XX组.md`。
- [单曲识别（拖入文件）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/单曲识别（拖入文件）.ouc)：用于少量单曲视频文件或缺口片段；输出无编号 `歌名 - 歌手` 的单曲 prompt。单曲入口不会按 5MB 规则自动删除文件。
- [时间线编号SOP.ouc](dopus_user_commands/时间线编号SOP.ouc)：输入单个 Resolve 时间线编号（`23`）、连续范围（`18-21`）或编号列表（`22,23`），按顺序逐条运行；一条失败后仍继续后续编号。每条时间线按当前 Resolve 项目内的名称编号正则匹配，不依赖媒体夹路径。Resolve→Biliup 线在全部成片出现在上传队列时完成；ASR→私库提示词→网页 GPT 线在默认浏览器确认消息已提交时完成。两条线独立推进，不等待 GPT 答案、上传传输完成或投稿。ASR 包装器与父级协调器会从本轮检查点立即、无次数上限地自动续跑；每次只补跑没有可用带时间戳正文的输入并复用已完成结果，不设置恢复退避（正常状态轮询间隔除外）。只有收到完整性校验通过的 ASR 回执才进入提示词/GPT 阶段，失败和跳过不会被报为完成。所有运行日志、ASR 临时产物和合并提示词都保存在仓库可见的 `run_artifacts\timeline_sop_runs\<run-id>`；私库副本保存在仓库的 `published_prompts\<date>\<run-id>`。所有必需工作线到达终态后，运行目录生成 `timeline_sop_timing_report.md`，包括 ASR 总耗时、双机墙钟与尾差、任务分配/速度及可获得的加载、传输和预传时间；冷启动只有 setup 而无推理实测时保留匹配的同模型速度档案；partial/failed 不生成完整报告，任何可测尾差均需调查。此按钮本身不调用投稿接口。Biliup 会话沿用用户当前的自动投稿开关；若已开启，应用可能在上传完成后自动投稿，运行回执会如实记录。若账号读取或导入预检发现本机没有 Biliup MCP，协调器会在确认应用进程不存在后启动已安装的 Biliup 并有限等待服务就绪；已有进程时不启动副本。工作流和计时台账见 [时间线编号 SOP 文档](docs/timeline-number-sop.md)。中断后先用 `--inspect-run` 查看收据，再按[续跑指南](docs/timeline-sop-continuation.md)继续单条未完成工作线。
- [ASR时间戳批量识别.ouc](dopus_user_commands/ASR时间戳批量识别.ouc)：从 WDC 任务记录确认没有评论区时间戳歌单的 BV 后，一次输入多个 BV，依次运行 BBDown、ASR、匿名网页 GPT 时间戳识别、排除不确定曲目与私库归档；按钮会询问是否发布评论。显式选择后，每条评论经 WDC 审核、发布与实时回读，并由 WDC 发送成功通知。所选 BV 需已有 WDC Codex 审核队列记录；缺失、内容不一致或状态不明时保留失败回执，不自动创建或重发。结果文件默认不发送；只有显式传入 `--send-feishu` 才单独发送。已完成回执校验通过的项目会跳过；启用评论时，有效旧运行会执行评论补交，不会重跑 ASR/GPT；单项失败会留档并继续后续 BV。用 `scripts\asr_only_gpt_timestamp_batch.py --dry-run <BV列表>` 可先检查执行计划；运行清单和日志位于 `run_artifacts\single_video_timestamp_batches\`。操作与恢复说明见 [ASR-only GPT 时间戳流程](docs/asr-only-gpt-timestamp-test.md)。

- 时间线计时报告分别列出 Resolve 实际渲染回执窗口、Biliup 首次派发到全来源队列确认窗口，以及从 lane 首次启动到终态回执的完整生命周期；后者包含排队/依赖等待，不作为工具执行耗时。
- 时间线按钮通过本机回环桥和扩展，在当前默认浏览器配置中创建非活动 ChatGPT 标签并发送私库链接。顺序是“编排器明确请求准备标签 → 扩展创建非活动标签 → 页面确认空白输入框就绪 → 发布私库提示词并入队 → 扩展把任务接到该标签 → 确认输入框内容与完整提示词一致且发送按钮启用 → 确认提交回执”；没有就绪回执就不发布、不入队，也不声称已派发。标签准备回执、发送回执和桥诊断都记录处理本次请求的扩展版本。Vivaldi 省略来源头时，仅接受浏览器提供的跨站、`cors`、空目标 fetch 元数据，并记录安全的来源与请求形态分类。流程不启动新浏览器、不读取 Cookie 或令牌，也不需要 Computer Use 查看插件版本；扩展更新后只需在扩展管理页重新加载。发送成功可由页面确认出现新用户消息且输入框清空，或由扩展为本次发送尝试观察到精确 ChatGPT 对话请求的真实 HTTP 2xx 响应并取得桥 `submitted` 回执；`queued`、`offered`、`accepted`、`submitting` 都不是完成，也不等待 GPT 答案。扩展和桥的诊断写入 `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`，本机 `http://127.0.0.1:18765/diagnostics` 可查看；日志不包含提示词、回答或聊天网址，只记录输入框文本是否匹配和字符数。`/health` 返回当前检查时间、最近轮询时间、轮询到的任务数及扩展版本；扩展状态超过 75 秒、ChatGPT 页面探测超过 10 秒后过期。磁盘回执是带时间戳的历史记录，不是实时缓存。旧的独立 Chrome 安装/启动脚本已停用。

- 每次运行记录处理本次标签准备请求的扩展版本，版本从扩展本次轮询和标签准备回执读取，不以扩展管理页面或旧的 `/health` 快照推断。扩展先响应显式标签准备请求、回报 `background_tab_created`；页面就绪后再回报 `chatgpt_tab_page_ready`，编排器收到 `page_ready` 后才发布提示词并排队。没有该回执就记为未发送。

旧的 `日语歌曲批量转写_(当前文件夹)`、`日语歌曲批量转写_(整层父目录)`、`搜歌任务合并为网页版GPT大提示词` 不再作为本项目维护按钮。需要同类能力时直接走 CLI，避免 DOpus 按钮越来越多。

多个选中文件夹会进入同一个父进程队列，按参数顺序串行跑；每个文件夹内部使用隐藏单视频 worker 队列，并由 `songfind.parallel_transcribe_workers` 限制并发。默认配置 `songfind.prompt_publish_root_policy: parent` 会把提示词集中写到视频文件夹的上层目录；例如只拖入 `E:\clip\a\某个歌枠文件夹`，也会在 `E:\clip\a` 生成提示词。

DOpus 选中文件夹按钮核心逻辑：

```vbscript
If cmd.files.count > 0 Then
    ' 拖到按钮上的项目在 command.files 里；这里只接收文件夹
    For Each dirItem In cmd.files
        If dirItem.is_dir Then targetText = targetText & CStr(dirItem.realpath) & vbCrLf
    Next
End If

If folderCount = 0 Then
    ' 没有拖入项时，回退到文件列表里的选中文件夹
    Set selectedDirs = clickData.func.sourcetab.selected_dirs
    For Each dirItem In selectedDirs
        targetText = targetText & CStr(dirItem.realpath) & vbCrLf
    Next
End If

' 将 targetText 写入 UTF-8 临时文件，然后只把清单路径传给 bat
cmd.RunCommand """C:\Users\终焉\Documents\Codex\song_serch_lyrics\run_folder_transcribe.bat"" --targets-file """ & tempFile & """"
```

`选中文件夹` 按钮如果既没有拖入文件夹，也没有选中文件夹，只会在 DOpus 脚本输出里提示错误，不会把当前目录当参数传入。按钮会把真实目录写入 UTF-8 临时清单并用 `--targets-file` 调用 bat，避免 `#`、`&`、日文符号或结尾反斜杠导致 Windows 命令行碎裂。

DOpus 脚本会先在 `%TEMP%\music_id_local_dopus_launch_locks` 创建 45 秒短锁，避免拖入多个文件夹时同一批目标被按钮重复触发出多个窗口。bat 入口仍会根据目标清单内容创建运行锁；运行锁会记录 owner PID，只有原进程仍存活才判定为重复任务。如果进程异常丢失，下一次启动会自动清理死锁并继续运行；如果重复窗口已经被打开，它会直接退出，不再停在 `Press any key`。

选中文件夹入口内部实际执行时会加安全参数：

```text
--direct-only --no-expand-parent-folders --require-direct-videos
```

所以如果 DOpus 按钮误传了 `E:\clip\a`，程序会直接报错拒绝；即使父目录里偶然有 `动态.mp4` 这类直属视频，只要它同时包含有视频的子文件夹，也会被判定为父目录并拒绝。

这个模式当前的输出约定是：

- 每个视频只输出 `1` 个 `.srt`，来自第一个模型
- `.srt` 会收进 `_lyrics_compare/srt/`，不再散在视频旁边
- 常用的 `网页搜歌提示词*.txt` 会直接写到配置指定的发布根目录；默认是传入视频文件夹的共同父目录，单个文件夹也写到父目录。多文件夹批量按钮还会按每组最多 3 个文件夹、首数尽量均衡生成 `网页版GPT批量识别大提示词_第XX组.md`，DOpus 按钮默认不再生成或发布 `Codex搜歌任务*.md`
- 每个视频会在 `_lyrics_compare/screenshots/<视频名>/` 下保留约每 40 秒一张的截图，不做 OCR
- 文件夹内 1 个 `_lyrics_compare/合并歌词.txt`
- 默认不再输出 `transcription_summary.csv/json` 和 `screenshot_manifest.json`（可在 `config.yaml` 打开）
- 按钮只生成给网页模型使用的 prompt；`use_comment` 只说明评论时间与 ALE/EDL 对齐，不代表歌名歌手正确。网页模型应自行用具有合理置信度的网站校正标题、歌手和术力口音源，但最终歌单不附 URL、来源、查询记录或证据表。ASR 只用于评论未覆盖、时间戳错位/冲突，以及联网确认存在同名歧义的缺歌手项目。
- 原始 `*.info.json` 内的 YouTube 章节也会作为候选歌单解析；所有评论/章节候选都会进入联网核验输入。音乐平台、视频投稿、歌词库和可信曲目档案等均可用于内部判断，不要求官网或固定来源数量，也不能只凭评论定稿。
- Whisper-JA 760M 是当前生产默认模型，输出原生分段时间戳。时间边界尚未用人工标注真值验证；不要把“有原生时间戳”表述成“字幕时间已验证准确”。
- 显式指定 MOSS Q4Mix-v2 时，没有可解析的带时间戳正文才会以 `language=auto` 对同一权重复核一次；质量标签本身不会触发重跑。Whisper large-v3 已从自动质量重试中退役，不再增加无界等待。
- 显式指定 MOSS 时，生产推理按该运行环境中此前首轮样本的加权实时因子估算单曲耗时：当前音频秒数 ×（此前推理总秒数 ÷ 此前音频总秒数）。每次超时预算为估算值的 2 倍；超时只对同一曲重试一次，第二次超时后记录终态并继续批次；超时与重试耗时不进入基线。该 MOSS 兼容路径的运行统计与 Cohere 分开。
- 缺歌手项目先写入 `GPT歌单归属核对_无歌手同名歧义.md`；核对结果保存为 `comment_title_reviews.json`。无同名歧义时直接补全；存在同名歧义，或搜索后仍无法区分而明确写入 `needs_asr: true` 时，仅把该事件加入 WAV/ASR。尚未核对的缺歌手事件会单独跳过，不再阻塞其他已有 `needs_asr` 决定的切片继续物化和转写。
- 外部 WAV 通过任务指纹续跑；不属于本轮或源文件/时间码已变化的旧切片移入 Windows 回收站，不直接抹除。批次启动还会识别本工具旧版生成的 `audio_timeline*_gaps_*`、`asr_results_*_YYYYMMDD` 与 `retry_*_YYYYMMDD` 工作根：只有严格命名、生成结构完整、扫描完成且不含本轮视频 ID 时才整目录移入回收站；未知目录、结构不完整目录和当前批次产物一律保留，并在 `workspace_batch_prune.json` 记录。最终歌单和时间戳不附作品来源尾注；术力口统一写作 `P主 feat.音源`，`feat.` 后无空格。
- `全文件夹识别` 只生成并持续更新 `网页版GPT评论预检大提示词_第XX组.md`；提示词要求网页模型将完整合并 Markdown 保存为可下载附件，附件使用短 ASCII 文件名，正文继续保留标准中文文件名行、日文原标题及固定歌单结构；无法创建附件时只返回短状态，不得把大文件以内联文本展开。文件内每个视频是一个 `# [YYYY-MM-DD][VIDEO_ID] VTuber` section。每个 section 只能包含标准文件名行、标题、`## 主歌单`、`## 开始时间版索引`、`## 起止时间版索引` 和三个 `text` 代码块；不得追加来源、修正备注、人工核对节或未确定汇总。三段条目数必须严格等于 EDL source in/out 对齐条数，额外评论不得擅自增加分 P；同一场不会被拆到两个大 MD。旧版残留的 `网页版GPT批量识别大提示词*.md` 会在全文件夹识别结束时归档到 `_旧预检提示词备份`
- Codex 并行识别的专门说明见 [docs/codex_song_identification_prompts.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_song_identification_prompts.md)
- Codex 常规歌单整理优先走评论区/简介候选、EDL 对齐和独立交叉核验。DOpus 只作为手动转写入口。完整流程见 [docs/codex_regular_songlist_workflow.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_regular_songlist_workflow.md)
- 最终完整时间戳歌单在 `E:\clip` 留存本地交付副本。只有用户明确要求归档时，才按来源视频日期（多日合并按日期范围）归档到私库 `songlists/<日期>/`；这与提示词副本 `published_prompts/<date>/<run-id>` 分开，归档不等于投稿，也不是每轮 SOP 的完成条件。归档步骤见 [常规歌单整理流程](docs/codex_regular_songlist_workflow.md)。
- 疑难歌词、原创曲、ASR 错词和错位时间戳的长期线索见 [docs/codex_difficult_lyrics.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_difficult_lyrics.md)

单曲文件入口的输出约定是：

- 常用 prompt 写到这些视频文件共同父目录下的 `单曲搜歌提示词.txt`
- DOpus 单曲按钮默认不再生成 `单曲Codex搜歌任务.md`
- 内部 SRT、截图、合并歌词、缓存写到共同父目录下的 `_single_song_compare/`
- prompt 主结果要求网页 AI 输出无编号的 `歌名 - 歌手`，适合少量单曲临时识别

评论区预检大提示词入口的输出约定是：

- 默认扫描根目录下所有同名 `.ale/.edl` 对，例如 `Timeline 42.ale` 自动配 `Timeline 42.edl`
- 默认按每组最多 3 个视频文件夹输出 `网页版GPT评论预检大提示词_第XX组.md`；3 个以内时输出单个 `网页版GPT评论预检大提示词.md`。分组不会拆分同一场视频，并按 EDL/本地/评论首数估算负载做平铺，避免第 01 组过大、最后一组只剩很少歌曲
- `全文件评论获取` 不生成 GPT 预检提示词、不生成 ASR targets、不跑 ASR；只输出 `评论区时间戳歌单_mini.md`，每场直接给 `文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`、主歌单 `text` 代码块和开始时间索引 `text` 代码块。按钮可直接在 `E:\clip\a` 这种根目录点击，也可选中/拖入 `Timeline 69.ale`、`Timeline 69.edl` 等文件，脚本会取其父目录并扫描该目录下全部同名 `.ale/.edl` 对
- 评论候选解析吸收了线上 YouTube 评论清洗脚本的低风险规则：全角时间戳、折叠时间轴、两行时间轴、多分隔符、开闭幕章节过滤、数字/小数歌名保护和正式斜杠保护
- EDL 输出给歌单/提示词的时间戳取每条事件前两个时间码 `src_in/src_out`，也就是原视频内部时间；后两个 `rec_in/rec_out` 只作为 Timeline 全局定位参考
- 人工确认的误切片可以在根目录写入 `ignore_edl_events.txt`、`ignored_edl_events.txt` 或 `忽略EDL事件.txt`，每行一个事件，例如 `Timeline 118 #289`。这些事件会从 ALE/EDL 分组源头排除，不计入等待切片数、不进入 ASR 队列、不回填已有 SRT，也不会出现在评论 mini 歌单或预检正文里
- 预检大提示词不会输出空壳视频：同一视频如果没有 EDL/ALE 对齐、没有评论候选、也没有已完成 ASR prompt，会从大提示词分组中剔除；如果全部视频都是空壳，CLI 直接报错，不生成无效 MD。确实无法判断的条目只在三段歌单的原编号位置统一写 `未确定`，不另加人工核对节或未确定汇总
- `全文件夹识别` 默认可提前启动：先放 ALE/EDL 后点按钮，DaVinci 继续渲染也可以；普通 `全文件夹识别` 按 `--asr-mode all` 全量跑 ASR，程序会每 2 秒检查一次，持续等待每个视频文件夹出现并达到 `EDL数 == 本地切片数`，且文件大小/mtime 稳定 8 秒后才开始该文件夹队列。`评论优先识别` 按 `--asr-mode needs_asr --asr-source audio_first` 运行，先按 ALE/EDL 的视频 ID 抓取评论/简介并写入 `<root>\youtube_comment_raw\<VIDEO_ID>.info.json`，再用原始 JSON 候选逐条对照 EDL `source in/source out`；评论完整覆盖且歌名歌手/术力口音源齐全的切片不进入 ASR 队列，缺口则从 ALE `Source File Path` 直接生成外部 `E:\clip\_asr_work\a` 下的 WAV 后立即转写，不等待达芬奇。评论缺失、缺歌手、缺歌名、缺音源、原始 JSON 与预检摘要冲突或时间对不上的切片，只加入对应事件的外部音频队列，不因为局部错位把整场误投递。只有显式 `--asr-source rendered_video` 才恢复视频切片等待/稳定检查；ASR 每完成一首或一个 prompt 分组，会立刻同步进同一套评论预检 MD。评论优先模式启动后会先输出 ASR 队列概览，显示每个视频的 `EDL/use_comment/needs_asr/extra/ASR/global`；如果没有可跳过的视频，会明确提示本轮实际等同全量 ASR。ASR 控制台进度会在 `prompt ready`、`started transcription job` 和 `progress` 行显示 `video=...`、`folder=当前文件夹/总文件夹`、`folder_progress=当前文件夹 ASR 切片进度` 和 `total_progress=整批 ASR 切片队列总进度`。
- 批量/全文件夹 ASR 中途闪退后再次点击按钮会逐切片扫描 `_lyrics_compare/srt/` 里已有的 primary `.srt`，可用 SRT 会直接转换成 prompt item 回填到原顺序位置，只对确实缺失或没有带时间戳正文的切片重新跑 ASR；低质量启发式只标注并保留转写，不把已有正文重新派发。`全文件夹识别` 在初始评论预检后会把本轮 ASR 队列内目标的可用 SRT 同步进预检 MD，并写明 `ASR 未完成：已回填可用 SRT NN/MM；仍缺 MM 个切片`，避免只看文件大小判断进度。单曲识别不做跳过，仍按原文件重跑
- Windows 上的远端 ASR SSH 调用固定使用 `wsl.exe --exec ssh`，以 WSL `~/.ssh/config`、agent 和密钥链为准；禁止用 Windows OpenSSH 的失败结果判断 Mac 不可达。双机任务按同模型、同 revision、对应设备的实测吞吐和每首音频时长分配，不按歌曲首数均分；当前目标是 Windows 预计比 Mac 晚完成约 5%，Mac 无有效结果的项目由 Windows 兜底。旧 Q4Mix-v2 的 77%/23% 是该模型历史配置记录，不是当前通用分配规则。完整识别质量、吞吐和时间轴覆盖结果见 [ASR 双端性能报告](docs/asr-q4mix-cuda-metal-benchmark-2026-10-15.md)。
- 评论少于 EDL/本地数、缺歌手或明显错位时，会在预检 MD 中标出风险；评论解析按单条评论/简介独立择优，不会把多个人写的时间轴混成一份歌单
- 也可以直接用 CLI：

```powershell
py -3.11 -m app.cli full-folder-identify "E:\clip\b" --video-id VIDEO_ID --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --parallel-transcribe-workers 3 --videos-per-prompt 3 --asr-mode needs_asr --asr-source audio_first --asr-work-root "G:\codex-work\song_serch_lyrics\run_artifacts\manual_asr\b" --asr-audio-format wav
py -3.11 -m app.cli full-folder-identify "E:\clip\b" --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --parallel-transcribe-workers 3 --videos-per-prompt 3 --asr-mode all --asr-work-root "G:\codex-work\song_serch_lyrics\run_artifacts\manual_asr\b"
py -3.11 -m app.cli comment-timestamp-precheck "E:\clip\b" --limit-videos 2 --output "E:\clip\b\网页版GPT评论预检大提示词_测试.md"
py -3.11 -m app.cli comment-songlist-mini "E:\clip\b" --output "E:\clip\b\评论区时间戳歌单_mini.md"
```

如果你想显式指定模型列表，可以这样写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --num-workers 1 --parallel-prompt-groups
```

### 并行分组提示词模式

默认配置里 `songfind.parallel_prompt_groups: true`。现在采用单视频隐藏任务队列：父进程保留为唯一驻场窗口，每个隐藏子进程只处理 1 个视频。转写层面默认最多同时运行 `songfind.parallel_transcribe_workers: 3` 个隐藏 worker，避免拖入大文件夹时同时拉起太多 Whisper/FFmpeg 进程导致整机卡死；AI prompt 文件按 `songfind.prompt_split_threshold: 7` 和 `songfind.prompt_target_items: 7` 切分：7 首以内不拆，超过 7 首后按约 7 首一组均分。该分组配置只描述应用生成提示词的默认值；Codex 子 Agent 与独立分控对话没有固定数量、可见性或输出格式限制。

行为规则：

- 1 首：按原流程输出 `_lyrics_compare/网页搜歌提示词.txt`
- 2 首及以上：转写层面固定按单视频任务排队，例如 7 首就是 7 个隐藏任务，默认最多同时跑 2 个
- AI prompt 层面按“每个文件约 7 首”拆分，例如 7 首输出 1 组，14 首输出 7+7，21 首输出 7+7+7，28 首输出 7+7+7+7；这个数量只影响提示词文件内容，不等同于同时转写进程数
- 隐藏任务不会弹出新控制台；主窗口会持续打印 `progress: 已完成/总数 (百分比)`、当前完成文件、正在运行数量和已生成 prompt 数量
- Windows 下隐藏 worker 会挂到父进程的 Job Object；关闭主窗口或父进程退出时，未完成的隐藏 worker 会一起终止，不再继续后台占 GPU
- 每个 prompt 分组启动时会先在发布根目录写出 TXT 占位文件，内容显示“正在生成”和本组进度；分组完成后自动覆盖成正式提示词
- 分组会避免很小的尾巴和单独落单的最后一组，同时把每个提示词文件控制在约 7 首；例如 27 首会拆成 7+7+7+6
- 分组编号全局连续，例如第一组到 `10`，第二组就从 `11` 继续
- 每组 TXT prompt 只要求网页模型用一个 `text` 代码块输出完整主结果，并在代码块末尾多留一个空行；未确定项保留在原编号位置，不再输出第二个文件清单代码块
- DOpus 按钮默认不输出 Markdown 任务文件；需要人工拆给其他工具时，使用网页 TXT prompt 或显式 CLI 参数另行生成
- 如果你在后续对话补充某个未确定编号的 `歌名 - 歌手`，prompt 会按标准写法采用你的补充，并重新输出本组完整歌单，禁止只回复单个补充项
- 术力口/VOCALOID 曲会提示网页模型优先找原创曲，不把翻唱当原唱；歌手栏写 `P主或作者 feat.原始音源歌姬/声库`
- 普通组合、双人组、多人歌手或联合艺人不会强制使用 `feat.`，按官方写法用 `、`、`/`、`&` 等连接
- 数字、小数或符号开头的歌名会被提示为合法标题并要求原样保留，例如 `8.32 - *Luna`，避免网页模型把 `8.32` 当编号或噪声洗掉
- 官方歌名或歌手名自带的圆括号会要求保留；注音、罗马字、英文对照、翻译、演唱说明这类非官方补充会要求删除
- 歌名、艺名、大小写或原曲名义明显不标准时，会要求网页模型按官方/原曲标准写法修正，并优先使用原唱、原曲作者或原创发表名义
- 日本个人歌手、声优、演员、艺人有常用日文艺名、汉字名或假名名义时，歌手栏会优先使用日文标准写法，例如 `GLAMOROUS SKY - 中島美嘉`；但 `Aimer`、`LiSA`、`YOASOBI`、`RADWIMPS`、`Vaundy` 这类正式主名本来就是拉丁字母的艺名或团体名会按其大小写保留
- VOCALOID/UTAU/CeVIO 多音源用 `・` 连接，例如 `鏡音リン・鏡音レン`；动画、电影、游戏、企划、角色/声优或版本信息只能用于内部识别，不追加到最终歌名或歌手后
- `僕のヒーローアカデミア`、`我的英雄学院`、`ヒロアカ`、`My Hero Academia` 相关歌曲会作为例外处理，即使能确认动画来源，也不追加 `[TVアニメ ...]` 或作品名备注，只输出 `歌名 - 歌手`
- 角色歌会先区分基础歌名与正式演唱名义；只有正式发行名义本身就是角色名/声优名时才写进歌手字段，作品、角色说明和版本来源不另加尾注
- 每个隐藏任务只负责 1 个视频；某个 prompt 分组内的所有视频都完成后，会立刻把可复制给网页 AI 的 `网页搜歌提示词_频道识别名_第XX组.txt` 写到发布根目录，父进程最后只汇总内部 `合并歌词.txt` 和 `截图清单.txt`
- 重新运行前，旧的根目录 prompt 不会直接删除，而会移动到 `_旧搜歌提示词备份/<时间戳>/`；内部 `_lyrics_compare` 的旧 prompt 会复制到 `_lyrics_compare/_旧输出备份/<时间戳>/`
- 正式 prompt 已经存在时，运行中的占位文件不会覆盖它；只有新的正式 prompt 生成后才会替换，并且替换前会保留备份
- `.srt` 覆盖前也会自动备份到同级目录的 `_旧输出备份/<时间戳>/`，避免单个视频重跑结果变差时完全没有退路
- 如果某段转写出现明显幻觉，例如反复输出 `サウンドゥ ホドリ`、`🐯` 出现 2 次以上、大量 emoji、外文噪声、短句循环或 `んんん` 这类单字重复，程序会按 `songfind.quality_retry_max_attempts` 最多重跑，默认只额外重跑 1 次；如果首轮转写已经超过 `songfind.quality_retry_time_budget_sec`，默认 120 秒，则跳过低质重跑，避免单个坏片段拖住整批任务
- 每个隐藏单视频任务有 `songfind.parallel_job_timeout_sec` 超时兜底，默认 600 秒；超时或子进程失败时会重试一次，仍失败才在 prompt 中写入“转写超时/失败”的占位线，整批任务继续生成提示词
- 提示词会在每个文件下追加 `转写质量提示`。`转写疑似崩坏` 表示歌词证据基本不可用，可直接结合视频画面或截图多模态复核，也可保留未确定；`转写疑似污染` 表示日文段落混入多段外语/异文字，优先重跑或只把稳定日文短句当弱线索；`转写疑似循环` 表示同一长句重复出现，不能把重复段当作完整歌词；`英文占比异常` 表示日语唱段可能被 ASR 误译/幻觉成英文，只能当弱线索，必须用日文歌词或可信页面交叉验证。

如果需要临时关闭多窗口模式：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --no-parallel-prompt-groups
```

## 输出文件

时间线编号 SOP 每轮保留在 `run_artifacts/timeline_sop_runs/<run-id>/`。原片时间看根目录的 ALE、EDL，切片相对时间看 `asr_work/<来源>/_lyrics_compare/srt/*.srt`，合并文本在同级 `合并歌词.txt`。同轮续跑优先用现有 SRT。新一轮默认 Whisper-JA 760M 识别可从本地 `run_artifacts/timeline_srt_cache/` 复用同来源、同 WAV 内容、同模型版本和解码配置的带时间码文本。

网页版歌单自动下载需要在默认浏览器重载 **Timeline SOP ChatGPT Handoff 1.6.0**，并允许文件直接保存到 `D:\Download`。提交成功后保留该后台页，附件下载和回读独立进行，最多 90 分钟。运行目录内的 `网页版GPT歌单_待核对.md` 是下载原件副本，`chatgpt_songlist_receipt.json` 记录接收状态。文件仍需核对，不自动应用标题或投稿。详见[附件与时间码](docs/timeline-number-sop.md#网页歌单附件与时间码)。

- `identified_results.csv`
- `unidentified_lyrics.csv`
- `batch_results.json`
- `lyrics_exports/<视频名>.txt`
- `视频名.whisper_transformers.ja_760m.srt`
- `_lyrics_compare/合并歌词.txt`
- `_lyrics_compare/screenshots/...`
- `_lyrics_compare/截图清单.txt`
- `_lyrics_compare/srt/...`
- `网页搜歌提示词.txt`
- `网页搜歌提示词_KOTATS_第01组.txt`、`网页搜歌提示词_sumic_第01组.txt`

失败或不稳定结果会额外导出：

- 原始歌词
- kana
- 搜索建议关键词

## 识别逻辑

- `top1_score >= success_threshold` => `identified`
- 分数不足但歌词可用 => `lyrics_only`
- 完全无有效结果 => `failed`
- `top1_score - top2_score < ambiguous_margin` 时，即使识别到歌，也会额外导出歌词

## 关键模块

- [app/cli.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/cli.py)
- [app/pipeline.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/pipeline.py)
- [app/db/build_index.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/db/build_index.py)
- [app/batch/result_writer.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/batch/result_writer.py)

## 常见问题

1. `demucs` 未安装怎么办？

项目会自动降级为直接使用原始音频继续后续流程，但识别稳定性会下降。

2. 旋律分支为什么没直接用 RMVPE 官方模型？

本版先保证本地可运行和接口稳定，RMVPE runner 已经留出入口，当前用 `librosa.pyin` 做基础 F0 提取。后续可以替换 [app/melody/rmvpe_runner.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/melody/rmvpe_runner.py)。

3. 为什么识别不到歌名？

这个工具默认依赖本地曲库，不连接在线曲库。曲库只有歌词时，歌词通道仍可工作；要提升命中率，需要补充更多本地歌词和参考音频。

4. 现在推荐用哪些模型？

当前生产默认只跑：

- `whisper_transformers.ja_760m`

两端使用同一固定 revision 的 Whisper-JA 760M，Windows 使用 CUDA，Mac 使用 MPS。它同时输出歌词文本和原生分段时间戳；时间边界尚未用人工标注验证。

5. 现在会额外产出哪些搜歌辅助文件？

`batch-transcribe-compare` 运行时，常用的搜歌提示词会直接发布到 `songfind.prompt_publish_root_policy` 指定的根目录；默认 `parent` 表示单个视频文件夹也发布到父目录，多文件夹发布到共同父目录。并行分组模式下，每个分组完成后对应 TXT/MD prompt 就会出现在根目录，不必等全部视频结束。低频产物保留在各任务目录的 `_lyrics_compare` 里：

- `_lyrics_compare/screenshots/...`
- `_lyrics_compare/截图清单.txt`
- `_lyrics_compare/srt/...`
- `网页搜歌提示词.txt`（只有单个 prompt 时，这就是可复制给网页 AI 的文件）
- `网页搜歌提示词_频道识别名_第XX组.txt`
- DOpus 按钮默认不再生成 `Codex搜歌任务*.md`

其中：

- 1 首时，根目录的 `网页搜歌提示词.txt` 直接就是可复制的 prompt
- 2 首及以上会按每个 prompt 文件约 7 首自动拆分，并尽量均分每组工作量；转写层面使用单视频隐藏任务队列，同时运行数默认限制为 2
- prompt 文件数量不再硬限制为 8 组；限制的是每个 prompt 文件约包含 7 个视频的歌词，转写任务也不再按 prompt 分组捆绑
- prompt 文件会先以占位内容出现，避免长时间看不到文件；占位文件第一行会写 `本组搜歌提示词正在生成中，暂时不要发给 AI。`
- 如果已有正式 prompt，新的占位内容不会覆盖旧正式 prompt；旧 prompt 会在开始清理时归档到 `_旧搜歌提示词备份`，正式覆盖时也会二次备份
- 多文件夹模式会按文件夹顺序串行跑，避免多个文件夹同时占 GPU
- 选中文件夹入口不会自动展开父目录，不递归扫描子目录，并要求每个传入目录下直接有视频；如果目录还包含有视频的子文件夹，会按父目录拒绝，避免误跑整层 `E:\clip\a`
- 如需有意处理父目录下所有一级视频文件夹，请用 `run_parent_folder_transcribe.bat` 或 CLI 不加 `--require-direct-videos`
- 单文件夹和多文件夹模式都会把提示词集中发布到管理根目录，例如在 `E:\clip\a` 下生成 `网页搜歌提示词_KOTATS_第01组.txt`
- 拆分模式下根目录只放真正要复制给 AI 的 prompt 文件，不再额外生成索引 txt/md；内部索引仍保留在 `_lyrics_compare/网页搜歌提示词.txt`
- 编号会全局连续，不会每个分组从 01 重新开始
- prompt 示例：7 首生成 1 个 prompt，14 首拆成 7+7，21 首拆成 7+7+7，28 首拆成 7+7+7+7，40 首拆成 7+7+7+7+6+6
- 普通 TXT prompt 会要求网页模型最终先输出主结果 `text` 代码块；全文件夹分组大 MD 会进一步要求网页模型把每个视频包装成完整 `歌单_*.md` 内容。网页模型自行搜索具有合理置信度的网站，评论区只作候选；最终只返回歌单，不返回建议搜索片段、URL、来源或查询过程
- 用户补充未确定项后，prompt 会要求网页模型重新输出完整编号范围，保留已确认行并替换补充行，不能只输出补充的单项
- 术力口/VOCALOID 曲会优先要求原创曲和原始音源歌姬，例如 `秘蜜〜黒の誓い〜 - ひとしずくP feat.鏡音リン・鏡音レン`
- prompt 会要求标准化官方歌名和歌手名：保留官方括号，删除非官方注音/罗马字/英文对照，按原唱或原曲作者优先，不把翻唱者或直播主误写成歌手
- 日本个人艺人有日文标准名时会优先使用日文名，例如 `MIKA NAKASHIMA` 规范为 `中島美嘉`；日本/中国/韩国等 CJK 艺名、汉字名、假名名义内部不加空格，例如 `秦基博`、`大塚愛`、`澤田空海理`；官方拉丁字母艺名或团体名则保留原大小写和英文单词空格，例如 `ONE OK ROCK`
- 在最终标准歌单里，主歌单、开始时间索引和起止时间索引都不再输出作品、角色/声优或版本来源；三段只保留一致的歌名与歌手
- 评论区/简介只提供候选，不能直接成为最终歌名。网页搜索只用于内部判断；最终三个代码块之后不再追加独立证据。术力口缺少 `feat.音源`、三段身份不一致、编号/时间戳与 ALE/EDL 不一致时最终验证失败；如需兼容旧证据门禁可显式给验证器加 `--require-verified-evidence`
- `僕のヒーローアカデミア`、`我的英雄学院`、`ヒロアカ`、`My Hero Academia` 相关歌曲不追加作品来源尾注，例如输出 `空に歌えば - amazarashi`，不输出 `[TVアニメ 僕のヒーローアカデミア]`
- `screenshots/...` 和 `截图清单.txt` 只提供辅助截图，不参与 OCR 和自动判断

## 本次相关文件清单

- [app/transcribe/multi_model.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/transcribe/multi_model.py)：批量转写主流程、单视频隐藏 worker 队列、主窗口进度回报、Windows Job Object 关闭联动、提示词按 `prompt_target_items` 拆分、分组 prompt 完成即发布、低质转写检测与有时间预算的自动重跑、单视频子进程超时/失败重试一次后占位兜底、SRT/prompt 覆盖前备份、可关闭 Codex Markdown prompt，以及阻止占位 prompt 覆盖已有正式 prompt；普通和并行入口都支持 `files_override`，会逐切片跳过已有可用 SRT、只重跑缺失/污染切片；已有 SRT 回填也支持 `files_override`，全文件夹入口会只回填当前有效 ASR 文件清单，避免被人工忽略事件的旧 SRT 污染预检 MD；音频输入会直接交给 ASR，启用人声分离时也不会先把 WAV 再抽取一遍；全文件夹入口会传入切片级 ASR 文件清单和整批 ASR 进度上下文，所以日志同时显示当前文件夹进度和 `total_progress`；会识别 `🐯` 噪声、混入外语/西里尔字母、短句循环和单字重复崩坏；与 `app.cli` 连接。
- [app/songfind/prompt_builder.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/songfind/prompt_builder.py)：生成给网页模型使用的搜歌 prompt；负责连续编号、单一主结果 `text` 代码块、用户补充后完整歌单重输、末尾空行、完整 ASR 转写、合理置信度网页核对、术力口原始音源、日文原标题/歌手标准化、非官方注音与来源尾注删除，以及 `转写疑似崩坏` / `转写疑似污染` / `转写疑似循环` / `英文占比异常` 的质量提示。
- [app/songfind/comment_precheck.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/songfind/comment_precheck.py)：评论区时间戳预检；扫描根目录同名 ALE/EDL 对、按 ALE 视频 ID 分组、抓 YouTube 评论区/简介时间戳，兼容全角/折叠/两行时间轴和多分隔符候选，支持根目录 `ignore_edl_events.txt` 人工忽略误切事件、严格数量校验、按首数平铺预检 MD 分组、过滤明显非歌曲时间戳、按 EDL source in/out 双向时间核对并做切片级 `use_comment/needs_asr` 判定、额外评论候选记录、文件夹 targets 和切片 targets，并把评论区/简介标成需线上规范化的候选；也支持 `评论区时间戳歌单_mini.md` 这种只含主歌单和开始时间索引的评论获取测试输出。
- [app/cli.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/cli.py)：CLI 参数入口；支持父目录展开、多个文件夹串行处理、根目录 prompt 归档清理/命名/发布、`full-folder-identify`、`comment-songlist-mini`、`--targets-file`、`--language` 语言覆盖、`--parallel-prompt-groups`、`--no-codex-prompts`、`--delete-small-direct-videos-mb`、`--merged-md-folders-per-file`、默认 `--asr-mode needs_asr` 的切片级音频优先 ASR 兜底、`--asr-source`/`--asr-work-root`/`--asr-audio-format`、显式 `--asr-mode all` 全量复核、评论优先队列概览、`--direct-only`、`--require-direct-videos` 和内部子进程命令。
- [config.yaml](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/config.yaml)：默认启用并行 prompt 模式，并配置 prompt 每组目标数量、最多同时运行隐藏 worker 数、每个隐藏 worker 内部线程数、低质重跑次数/时间预算和单视频子进程超时阈值。
- [run_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_folder_transcribe.bat)：DOpus/拖拽选中文件夹入口；支持一次传入多个视频文件夹，按文件夹串行运行；支持 `--targets-file` 目标清单以避开 Windows 命令行路径转义问题；调用锁守卫做同批目标去重，拒绝无直接视频的父目录，并按每组最多 3 个文件夹、首数尽量均衡生成批量大 MD。
- [run_files_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_files_transcribe.bat)：DOpus/拖拽单曲视频文件入口；支持一次传入多个视频文件，按文件列表运行转写；输出 `单曲搜歌提示词.txt`，prompt 不要求编号，只要求 `歌名 - 歌手`。
- [run_comment_songlist_mini.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_comment_songlist_mini.bat)：DOpus 全文件评论获取入口；传入一个根目录，调用 `comment-songlist-mini`，只抓评论区/简介时间戳歌单并写出 mini 版 Markdown，不跑 ASR。
- [scripts/transcribe_lock_guard.ps1](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/scripts/transcribe_lock_guard.ps1)：批处理运行锁守卫；根据 targets 文件内容对应的锁目录记录 `owner_pid.txt`、`started.txt` 和 `targets.txt`，重复启动时先检查 owner PID 是否仍存活，死进程锁会自动清理，避免中断后同一文件夹一直“没反应”。
- [run_parent_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_parent_folder_transcribe.bat)：显式父目录入口；用于确认要处理 `E:\clip\a` 这类父目录下所有一级视频文件夹的场景。
- [run_comment_timestamp_precheck.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_comment_timestamp_precheck.bat)：全文件夹识别入口；传入一个根目录后调用 `full-folder-identify`，严格校验 ALE/EDL，先抓评论区/简介时间戳；全量按钮传入 `--asr-mode all --asr-source audio_first --asr-audio-format wav`，由 ALE/EDL 生成外部 WAV 并处理所有匹配切片，不等待本地视频切片稳定；独立的 `评论优先识别` 通过 `全文件夹识别（评论优先）.ouc` 传入 `--asr-mode needs_asr --asr-source audio_first`，只处理评论证据未覆盖的目标；ASR 每完成一首或一个 prompt 分组就同步回同一套评论预检 MD。
- [dopus_user_commands/全文件评论获取.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件评论获取.ouc)：DOpus 评论获取测试用户命令模板；支持拖入一个根目录、选中一个根目录或当前面板目录，拒绝一次多个根目录，并调用 `run_comment_songlist_mini.bat`。
- [dopus_user_commands/批量识别（选中文件夹）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/批量识别（选中文件夹）.ouc)：DOpus 选中文件夹/拖入文件夹用户命令模板；用 `command.files` 接收拖到按钮上的文件夹，用 `selected_dirs` 读取真实选中目录，并用不溢出的短锁拦截同批重复触发；实际安装位置是 `C:\Users\终焉\AppData\Roaming\GPSoftware\Directory Opus\UserCommands\`。
- [dopus_user_commands/单曲识别（拖入文件）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/单曲识别（拖入文件）.ouc)：DOpus 单曲视频文件用户命令模板；用 `command.files` 接收拖到按钮上的视频文件，用 `selected_files` 读取真实选中文件，并调用 `run_files_transcribe.bat` 生成无编号 prompt。
- [dopus_user_commands/全文件夹识别.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件夹识别.ouc)：DOpus 全文件夹识别用户命令模板；支持拖入一个根目录、选中一个根目录或当前面板目录，拒绝一次多个根目录；调用 `run_comment_timestamp_precheck.bat --asr-mode all`，作为全量 ASR 入口。评论优先省算力入口使用独立按钮 `评论优先识别`，内部调用 `全文件夹识别（评论优先）.ouc`。
- [dopus_user_commands/全文件夹识别（评论优先）.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/全文件夹识别（评论优先）.ouc)：DOpus `评论优先识别` 用户命令模板；调用同一 wrapper，以 `--asr-mode needs_asr --asr-source audio_first` 只处理评论证据不足的目标。
- [scripts/validate_dopus_workflow.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/scripts/validate_dopus_workflow.py)：DOpus 配置校验器；检查活动 `应用.dop`/`Applications.dop` 到已安装用户命令、仓库 `.ouc` 模板和 BAT/CLI 参数的关系。当前静态检查覆盖 `全文件评论获取`、`全文件夹识别`、`评论优先识别` 和 `时间线编号SOP` 四条链，不覆盖批量文件夹和单曲两个模板；对应测试为 [tests/test_validate_dopus_workflow.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/tests/test_validate_dopus_workflow.py)，全文件夹识别模式参数另有 `tests/test_cli.py` 用例。
- [scripts/validate_asr_completion.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/scripts/validate_asr_completion.py)：`run_comment_timestamp_precheck.bat` 调用的完成态/teardown 校验器；确认产物完整后才允许将特定 CUDA teardown 退出码规范化为成功。

6. 为什么现在不走 API 自动搜歌？

当前实测下来，网页模型自己联网搜索的结果更稳。项目已经收口到“本地转写 + 输出通用网页 prompt”的流程，不再默认走 API 自动搜歌。

7. 遇到 `サウンドゥ ホドリ` 这类垃圾转写怎么办？

时间线 SOP 的 audio-first Q4Mix 流程会保留带时间戳正文的低质量结果并附质量标签，不因启发式标签重跑；无正文结果只做一次同权重语言自动复核，仍为空时按本轮输入/模型/解码指纹记为终态。独立批量入口仍可按其显式质量重试配置运行有限复核；它不会改变时间线 SOP 的待跑判定。

## 盯流程约定（给接手 agent）

用户在 Directory Opus 点 `全文件夹识别` 启动 full-folder 流程后，会把 wrapper 开头 + 持久化日志路径贴过来，让 agent **盯到完整搜歌提示词生成**。约定见 `AGENTS.md`，要点：

- **目标**：`E:\clip\a\网页版GPT大搜歌提示词.md`。V3 按钮对单视频也生成包含 ASR/搜歌输入、Biliup 上下文和嵌入式命名 JSON 协议的完整提示词；仅未启用 V3 的旧调用保留单视频小提示词捷径。
- 大提示词继续要求原有 `主歌单`、`开始时间版索引`、`起止时间版索引` 三段 Markdown。全文件夹识别按钮会启用 Biliup v3 预检：从 ALE/EDL 获取视频 ID 和日期，再经本机只读 MCP 匹配 VTUBER 来源资料及 APP 模板；单个来源/模板未匹配时会明确列出 ID，ASR、评论候选和联网搜歌仍继续，且提示词禁止为缺项猜测 APP 模板或生成可导入 JSON。只有真实匹配到上下文的稿件才生成对应 V3 命名项。只有 MCP 匹配到已打开稿件标签页时才提供该稿件真实 P 数；ALE/EDL 事件数不冒充稿件分 P 数。最终歌单 Markdown 末尾嵌入唯一 v3 JSON 代码块，`part_titles` 逐行来源于确认后的 `主歌单`（`NN. 歌名 - 歌手`），保留日文曲名/歌手/编号，禁止拆分直播标题。导入完整 Markdown 后预览并确认才会改名。
- **可自主**：修代码、`run_comment_timestamp_precheck.bat` 重启续跑、发飞书（`scripts/send_feishu_notice.py`）。不要问"要不要做"。
- **常见异常**：CUDA teardown（-1073740791）崩收尾→续跑即可；评论区 429→`scripts/fetch_comments_firefox_cookies.py --all-missing`；弱证据→`scripts/upgrade_weak_evidence_asr.py`。
- **完成判据**：日志 `Full-folder identify completed with exit code 0` + `merged_markdown_prompts` 非空 + `workflow_finished_at` 写入。
