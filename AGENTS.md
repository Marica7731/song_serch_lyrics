# AGENTS.md — 搜歌识别项目工作约定

本文件给接手本仓库的 agent 对齐"用户在做什么、该怎么配合"。核心场景是：用户在 Directory Opus 点 `全文件夹识别` 按钮启动 full-folder 流程，然后让 agent **盯**——中间有异常就修、续跑、发飞书，目标是把完整搜歌提示词跑出来。

生产监督期间，用户说“跳过了一个”“卡住了”或“这是事故”即触发处置。除非用户明确要求只读，核对日志后直接修复授权范围内的问题，从原检查点恢复并读回验证，无需用户重复要求。补传、补渲或更改草稿前，先按本轮清单核对来源 ID、会话 ID 和事件编号，并沿用用户已确认的排除项。全局队列或批量窗口中的历史草稿可用于诊断，不能据此纳入本轮恢复。

## 项目在干什么

- 把 VTuber 歌枠直播视频按 DaVinci Resolve 的 EDL/ALE 切成"每首歌一个切片"，对每个切片做 ASR 转写，再生成"网页版 GPT 搜歌提示词"（供 GPT 联网识别歌名/歌手）。
- 用户把 ALE/EDL 丢进 `E:\clip\a`（同时达芬奇渲染出切片视频），点按钮启动。
- 数据根目录：`E:\clip\a`（ALE/EDL、评论缓存、comment_audit、发布提示词）。编号 SOP 的运行日志与 ASR 工作区统一放在仓库可见的 `run_artifacts\timeline_sop_runs\<run-id>`；普通单独识别仍可显式指定 `--asr-work-root`。
- 本机监督脚本、临时测试文件和临时构建产物放在当前搜歌项目工作区的 `run_artifacts/_tmp/<task>`，任务交付后清理该任务专用目录。创建和清理前核对解析后的路径在项目工作区内，禁止使用共享父目录或其他工作区存放本轮临时文件。

## Resolve / Biliup 并行交付

- 端到端步骤和复盘数据见 [docs/parallel-production-sop.md](docs/parallel-production-sop.md)。
- ALE/EDL 一就绪就启动外部 WAV/ASR 和新 V3 提示词；ASR 不等待 DaVinci MP4 渲染结束。
- Resolve 每个源视频文件夹完成后立即按完整 11 位视频 ID 匹配 Biliup 会话并排入、启动上传；不等待同批其他文件夹、ASR、GPT 或最终命名。
- `autoUpload`、`autoStart` 与自动投稿是不同设置。不要把“不投稿”理解成“不开启上传”，不要关闭上传开关后搁置已入队文件。
- Resolve 4500 对每条时间线只建立一个完整时间线的 Individual Clips 渲染任务；`TargetDir` 使用 `E:\clip\a\%{Source Name}`，由 Resolve 按每个片段的 Source Name 展开到对应来源名称文件夹。保留预设的 Source Name 文件名及 `V1-` 编号规则。Biliup 从对应来源文件夹按完整来源 ID 导入；不创建 `_delivery_*` 或别名目录，不重命名/搬移成品视频。
- 若全部来源文件夹已有完整 V1 成片，先核对 ALE/EDL 事件数、文件名及 ffprobe；全数有效时回用并如实记录“本轮未新渲染”，不覆盖或重复渲染。只有部分来源已有文件或核验失败时才报错并保留现场。FFmpeg 完整解码只用于 Resolve 崩溃/失败后的恢复续跑，对恢复开始时已存在的输出逐项核验一次；正常渲染验收和普通成片复用保持 ffprobe 轻量检查。
- 最终完整时间戳歌单副本放在 `E:\clip`；上传进度、ASR/GPT、命名回读、正式投稿分开验收和续跑。
- 监督 Timeline SOP 时，利用渲染或上传间隙主动补归档已定稿的历史歌单，入口为 `python -X utf8 scripts/archive_timeline_songlists.py --publish`。可先省略 `--publish` 查看盘点。只有原投稿回执全覆盖或已有可信定稿依据时才发布。本轮尚未确认的歌单留待下一轮复查，归档独立于生产 SOP 的完成条件。真实来源日期、SHA-256、大小和核验结果随本地及私库副本保存，推送后读回核对。归档不触发投稿。
- 视觉补证是独立于 ASR 的证据车道。取帧只能从 ALE/EDL 指向的原始视频及其源时间范围生成；不得从 ASR 音频切片、渲染切片或 ASR 清单定位截图，也不得把截图处理安排成 ASR 结束后的必经步骤。已知未确认歌目时，按完整来源 ID 和 EDL 事件号独立取帧；ALE/EDL 不含该项时，使用用户确认的原视频绝对时间范围，并在清单中如实标注来源。
- EDL 时长不超过 15 秒的切片不送入 ASR，也不进入 GPT 提示词；Resolve 完成后、Biliup 导入前只删除该事件对应的成片，保留同来源其他有效切片。删除结果写入可追溯回执。
- 使用 `scripts/extract_edl_original_video_evidence.py` 从原视频生成截图与 `original_video_visual_evidence.json`；ALE/EDL 不含目标段时，使用同一命令的 `--video-path`、`--start-seconds`、`--duration-seconds` 和 `--time-source` 参数按原片绝对时间直接取帧。输出根目录须可由视觉审阅代理写入。清单记录原视频路径、来源时间、时间依据、采样设置、截图路径及失败原因。视觉审阅代理可在同一输出根目录写复核报告与歌单副本；不限制为只读权限。视觉失败不得阻塞 ASR、上传或投稿。
- 抽样优先包含片段开头 0、2、5、10、20、30 秒，后续定期间隔和片尾帧；短区间只取有效时间点。视觉模型直接判断图片并写出证据报告；如需文字识别，可作为辅助，但不能把 OCR 结果当作确认，也不能由作词、作曲、制作署名推断演唱者。
- 画面文字只是歌曲识别的辅助线索。标题卡可帮助确认曲名；作词、作曲、制作或字幕署名不能单独证明演唱者。识别提示词必须同时注明这条边界。
- 联动投稿标题沿用固定字段顺序：`联动歌切 YYYY-MM-DD 翻译后的联动名称 频道名 × 频道名 × 频道名`。字段之间使用空格，合作人名之间使用 ` × `；保留短且可识别的名称，删去冗长罗马字别名。稿件标题不得与对话标题混淆。
- 时间线编号 SOP 分别计时两条独立工作线：Resolve→Biliup 线以所有成片进入上传队列为终态；自动语音识别→私库提示词→网页 GPT 线以桥回读 `submitted` 为终态。记录各自起止时间、检查点、耗时和结果；不等待 GPT 回答、文件传输完成或用户投稿。
- 编号 SOP 的文档入口是 README.md 中“时间线编号SOP.ouc”对应的 `docs/timeline-number-sop.md`；中断与跨会话交接见 `docs/timeline-sop-continuation.md`。最终耗时报告的实现入口是 `scripts/timeline_number_sop.py` 的 `_write_timing_report`、`_finish_run`、`inspect_timeline_run`，双机事件入口是 `app/transcribe/distributed.py` 的 `emit_progress`。修改这些行为时沿正式入口读当前回执、改对应代码并同步更新上述 SOP/交接文档，不要随意另找文档或改写历史运行产物。Biliup MCP 端口发现不能只信 `server/discover`：必须先收到只读 `get_app_status` 的桌面前端回执；缓存端口发生传输超时后丢弃端口并在下一次调用重新发现，不自动重放状态不明的写操作。Biliup 账号读取或导入预检若发现 MCP 端口未就绪，先检查应用进程；进程不存在时启动已安装应用并有界等待 MCP，进程存在时不得启动副本。
- 独立 ASR-only GPT 歌曲时间戳流程入口是 `scripts/asr_only_gpt_timestamp.py`，批量入口和 DOpus 按钮为 `scripts/asr_only_gpt_timestamp_batch.py` / `ASR时间戳批量识别`，操作和恢复说明见 `docs/asr-only-gpt-timestamp-test.md`。只把匿名 ASR/SRT 发给 GPT；本地编排器从本轮新会话回收回答、排除明确不确定项，并提交结果到私库 `asr_timestamp_results/`。ASR-only 显式允许输入框已有文字：先进入独立新聊天，再将输入框全文替换成本轮提示词；输入框非空不阻塞提交。Timeline SOP 不启用此选项，保留原有空输入框检查。评论仅在用户显式启用 `--publish-comment` 后，经 WDC `review_cli approve → apply` 发布本轮确定曲目的时间戳评论，并验收实时回读及飞书成功通知；结果 Markdown 文件仅在显式启用 `--send-feishu` 后发送，默认不发附件。批次逐 BV 独立续跑、校验完成回执并保留失败项；重试只有在收到 `submitted`、`job_id`、对应标签请求号及同一答案回读后才算成功；GPT、评论或通知状态不明时不得重复外部动作。默认浏览器扩展的答案回读只对显式 `capture_answer=true` 的 ASR-only job 开启；Timeline SOP 仍以 `submitted` 为 GPT 线终态，不等待答案。不得把 Timeline V3 上下文或 Resolve/Biliup 生产工作流带入单视频流程。
- Mac ASR 的飞书通知只发送本次时间线最终远端清理结果；分配、识别进度、质量检查和中间清理只写控制台/运行日志。ASR 最终异常中断由 wrapper 发异常通知。最终清理通知按时间线运行目录持久化去重，自动恢复不得重复推送。
- 网页 GPT 只有在本轮 `submitted` 回执落盘后才发送一次中文成功通知；通知回执保存在 `gpt_submission_notice.json`，自动恢复读取已提交回执时补发未完成通知，不重复发送 GPT 提示词。一次提交成功后必须关闭本轮所有后续标签页/任务创建路径；所有时间线共用默认浏览器配置，因此 GPT 标签准备、发布与提交必须由默认浏览器桥数据目录下的全局进程间锁串行化。
- DOpus 工具栏“时间线编号SOP”收单个编号、闭区间或编号列表（例如 `23`、`18-21`、`18,20,23`），按输入顺序逐条完成 SOP，某条失败后继续后续编号；每条时间线在同一 Resolve 项目中按时间线名称编号正则精确匹配，不依赖媒体夹路径或媒体夹同名项。每条运行先导出 ALE/EDL 并启动 4500 Individual Clips 渲染，再立即并行启动自动语音识别；不超过 15 秒的事件在识别清单中排除。渲染源文件夹达到 ALE/EDL 预期片数并稳定后，先清理短片段成片，再逐来源调用 Biliup 万能导入路由，核对模板、合集、分 P 数与实时队列。协调进程异常退出时从同一运行目录的已完成检查点自动续跑，不重新执行已确认完成的渲染、导入或提示词提交；每个来源都须有终态回执。各时间线独立写入运行目录，批次另有 `batch_manifest.json` 汇总；Biliup 会话沿用用户设置的自动投稿开关，SOP 不修改该开关，并按实际回执报告投稿状态。
- 双机 ASR 仅领取共享队列中尚未开始的任务。空闲端有可领取项时立即继续。对端清空整个队列的预计时间若明显短于空闲端完成最短单曲的预计时间，空闲端只领取最短的一项，并在 `host_pool_claimed` 的 `idle_host_peer_drain_estimate` 保留双方 ETA、队列音频和判定余量。监督时将这类可解释的末段尾差记录为分配代价，核对实际推理、模型加载、传输、预传等待、超时与重试。严禁抢占运行中任务或重复派发已完成任务。
- 编号 SOP 的最终提示词要在真实 V3 上下文齐备后重新合并；识别完成后用现有私库 Git 发布器推送提示词，并附上可用的评论 JSON 候选证据，再把 raw 链接一次性发到仅绑定 127.0.0.1 的网页 GPT 桥。评论 JSON 缺失或无效时只记警告并跳过评论文件，不得阻挡 V3 提示词发布或 GPT 发送。提交成功只证明用户消息已发送，不代表 GPT 已读取私链；该工作线仍以 `submitted` 为终态，不等待回答或私链读取校验。
- V3 命名上下文必须为每个输入来源生成恰好一项，使用运行清单与 `G:\VTUBER` 原始来源资料中的真实标题、日期、模板路由和展开后标题骨架。`E:\clip\a` 仅作为 Resolve 成片及 Biliup 导入目录，不得作为来源日期或自动语音识别输入。命中合集但没有专属模板时使用独立配置的“命中合集但无专属模板”标题设置；未命中合集时使用独立配置的万能导入兜底标题设置，二者不得串用，也不得把无合集来源默认送到“群友推荐”模板。只有正常清单与来源资料映射因代码问题失败时，才按视频 ID 回查作为最后兜底，并保留错误与恢复记录；错误必须自动修复并重试，不能把失败或跳过记作完成。发布前核对输入与 V3 的 video_id 集合及顺序完全一致，并核对每项全部必需字段。
- 网页 GPT 任务顺序必须是桥就绪后先入队，再由扩展服务工作线程轮询、领取任务并创建非活动 ChatGPT 标签页，最后由页面确认用户消息已提交。工作线程启动不等于领取任务；没有 `extension_pending_polled`/`job_offered` 证据时，不得记为已派发或声称已创建标签。没有标签时先读取本轮实时桥健康状态和诊断日志，不能等待不存在的页面，也不能用旧运行回执推断当前状态。Vivaldi 服务工作线程请求可能省略 `Origin`；仅在浏览器提供 `Sec-Fetch-Mode: cors` 且 `Sec-Fetch-Dest: empty` 时接受无来源头请求，仍拒绝网页来源、页面导航和 `no-cors` 请求。
- 编号 SOP 可创建上传队列并将完整 V3 歌单应用到匹配的本地稿件草稿，且不修改已有会话的自动投稿开关；Biliup 按用户原设置运行。若 Biliup 导入请求状态不明确，必须先查询实时稿件标签与上传队列；只有确认没有导入时才重发，已导入则用回读修复本地回执，禁止制造重复任务。MCP 单次客户端截止为 60 秒，与应用端最长 45 秒工具截止对齐；每来源的导入/回读失败使用持久 15 秒起、最长 300 秒退避，已开始的导入在实时读回证明完成或确认缺失前只做读回，不重放导入。GPT 提示词发送以本轮新的 `submitted` 回执为唯一完成条件；只有明确 `not_sent`、`failed_before_send` 或 `rejected_by_server` 才允许重发。其他未确认状态必须保留原回执并轮询同一浏览器任务编号，不得重复提交；`submitted` 后停止本轮所有标签和提交请求。父批次仍会自动续跑时，不得发送误导性的子流程“未完成”终态消息；Resolve 进程退出应立即发送独立的自动恢复通知。只有恢复器接手 failed/timed_out lane 时，才对恢复开始时已有的成片执行一次逐事件完整解码；若保存作业状态为 `Complete / 100%`，恢复复核通过后直接恢复完成回执，不重复渲染。正常渲染和普通复用仍只做 ffprobe 检查。任何失败或跳过都不得伪装成完整终态。

## 启动方式（用户已配置，勿改）

- Timeline 编号 SOP 通过 `SONG_SERCH_SKIP_BILIUP_TITLE_V3=1` 让 ASR wrapper 跳过内嵌 Biliup 命名上下文请求；来源级 ASR 提示词照常生成，完整 V3 上下文由独立 GPT lane 构建与验证。Biliup MCP 上下文超时只能续跑 GPT/命名阶段，不能把已完成 ASR 误判失败或重启；该阶段连续失败时持久化 15 秒起、最长 300 秒的指数退避，禁止每分钟反复触发同一长超时；独立全文件夹入口默认仍启用 V3。
- DOpus 按钮 `全文件夹识别` → `run_comment_timestamp_precheck.bat <root> --asr-mode all --asr-source audio_first --asr-audio-format wav`。
- 普通全文件夹命令由 `run_comment_timestamp_precheck.bat` 组装时默认带 `--biliup-title-v3 --render-output-root "E:\clip\a"`；Timeline 编号 SOP 的 ASR 子进程通过上述环境变量跳过 V3 上下文阶段。ALE/EDL 工作根目录与 Resolve 源名称输出根目录分开传入。生产命令不得带 `--delete-small-direct-videos-mb`；宽泛删除默认关闭，源视频必须保留。
- 持久化日志：编号 SOP 放在 `run_artifacts\timeline_sop_runs\<run-id>\logs`；独立 wrapper 默认放在仓库 `run_artifacts\asr_logs`。用户可直接从项目目录找到并转发日志。

## "盯"流程的约定（用户明确要求）

1. 用户贴出 wrapper 启动头 + Persistent log 路径 = "帮我盯，有问题自己修"。目标：**产生完整搜歌提示词**（大提示词 `E:\clip\a\网页版GPT大搜歌提示词.md`，多视频合并；单视频直接用该视频小提示词）。
2. 全程可自主：修复代码、重启续跑、发飞书。**不要问"要不要我做"**，直接做。
2.1 只要出现任何异常（崩溃、校验失败、识别错误、评论 429 等），都必须修代码根治，不能只续跑兜底或干等；用户说"盯盯"或只贴日志都同样适用。
3. 轮询日志间隔**不得超过 120 秒**（不要长 sleep 卡住节奏）；异常就诊断修复后 `run_comment_timestamp_precheck.bat` 重启续跑。
3.1 **每轮跑完（成功或失败）都发飞书**：成功 `✅ 完成汇总（视频数/切片数/质量/大提示词路径）`，失败 `🔴 原因 + 已采取动作`。全文件夹识别会将带 Asia/Taipei 事件时间（含日期、时分秒和 UTC 偏移）及 T+ 耗时的阶段通知异步交给 `scripts/send_feishu_notice.py`；不得只用年月日代替事件时间。通知失败不得阻塞 ASR、提示词生成或另一条生产线。提示词发布到当前活动仓库 `published_prompts/`，使用 Windows PowerShell 下的原生 Git 和仓库现有凭据；禁止 WSL、旧 C 盘克隆和跨工作区发布。
4. 用户授权：识别进程异常终止、达芬奇崩溃 → 自行修复 + 续跑 + 发飞书。**允许改代码**。
5. 编号 SOP 的网页 GPT handoff 不得因扩展需要刷新/更新或 assistant 自己留下的 composer 草稿而阻塞目标。先读取本机 bridge 的新鲜 health/diagnostics；扩展在线时由 runner 自动恢复，不要求用户点插件。编号 SOP 自己生成且未提交的草稿可直接由本轮完整提示词覆盖并发送；每次 tab/job 请求使用可追溯的 run/attempt ID，只有本轮新 `submitted` 回执才算完成。未知来源的用户草稿不得被覆盖，但不能因此停住 Resolve、ASR、Biliup 或其他独立 lane。
6. 网页 GPT 共享锁只保护浏览器 tab/job 的短临界区；来源映射、V3 提示词生成和私库发布不得占用共享浏览器锁。上下文请求超时只恢复 GPT lane，不得串行阻塞其他 lane；重试复用已完成的 ASR/Resolve/导入回执。

## 已知的反复出现的问题与处理

- **CUDA teardown 崩溃**：进程收尾时报 `exit_code=-1073740791`（0xC0000409），常见于 fallback 阶段后。ASR 通常已完成（看 `resolved=x/x`），wrapper 会自动跑严格校验；缺 SRT 的切片续跑补齐即可，一般一次续跑就 exit 0。
- **达芬奇 Resolve 崩溃感知**：`_start_resolve_exit_monitor` 守护线程每 30s 检测 `Resolve.exe`，从运行→退出发飞书。**别改动 `b"RESOLVE.EXE" in completed.stdout.upper()` 的大小写比较**（曾因比较小写串恒 False 导致完全无感知）。
- **评论区 HTTP 429**：`scripts/fetch_comments_firefox_cookies.py --all-missing` 用 yt-dlp + Firefox cookie 抓评论，写入 `youtube_comment_raw/<id>.info.json`，再重跑评论预检即可。别用旧 `E:\DOWNLOAD\cookies.txt`（失效）。
- **复合/插入事件缺源**：EDL 行 `src_in=00:00:00:00` 且无 `Source File Path` 时，fallback 到渲染切片 `V1-xxxx_<id>.mp4`（`build_slice_plan` 已处理：源时长超出就整片，否则 `-ss 0` 正常切）。
- **残缺 WAV**：materialize 探测到 0 时长/无音频流自动删了重建（`CorruptOutputError`），不用管。
- **当前 ASR 默认**：`config.yaml` 与 DOpus 全流程入口固定使用 `whisper_transformers:ja_760m`、revision `00daeaf3b79a85c5c52474147cc80b4370deae7f`；Windows 使用既有 Transformers CUDA 环境，Mac 复用既有 Transformers MPS 环境和本地权重。启动与结果回执均核对 revision；运行时缺失或 revision 不符时明确失败，不回退 Whisper Small、Cohere 或 large-v3。该模型输出原生时间戳 token，但时间边界尚无人工真值验证。Cohere 与 MOSS 是历史候选，不是当前默认。
- **双机任务分配**：优化目标是最短端到端墙钟时间，不是两端任务数相同或固定 Windows/Mac 完成比例。使用共享任务队列；Windows 首批有同模型/同设备且 30 天内的速率记录时，最多按约 120 秒预测推理时间选种子批次；无匹配记录时目标约 120 秒音频，至少 2 项、最多 8 项，且最多取初始音频总量的约四分之一（小队列按实际可用任务数分配）。Mac 首批最多领取 1 项作为本轮速度探针，其余未开始任务留在共享队列。后续以本轮各端实测速率动态领取互斥批次，任何一端完成批次或转为空闲时都核对两端速度、队列余量、当前任务和 ETA，再只领取未开始项。Mac 仅当本批预计会在对端当前批次结束前完成，且下批工作能放入剩余窗口时才预传；不能放入时记录 `host_pool_prefetch_deferred` 并把任务留在共享队列，不用最小超长任务强行超额预传。自动模式下 Windows 不等待 Mac 连通性预检，Mac 在自己的首批启动时预检；若预检在任何 `task_started` 前失败，将未开始 seed 退回共享队列，并在队列仍有未开始任务时每 2 秒重探、最多 30 秒，恢复后立即重新参与共享调度；队列耗尽或窗口结束后才由 Windows 对仍缺失项兜底一次。对生产默认 Whisper-JA 760M，Windows 与 Mac worker 都应跨动态批次复用已加载模型；Mac 首批传输与模型启动并行，当前批推理期间最多预打包、上传一个已从共享队列保留的后续批次，下一批开始前核对批次号与任务 ID。预传失败时保留已分配任务并退回批次开始时的普通上传，不丢任务或重复分配。各端完成后只清理本次运行的精确临时目录，原始 WAV 不动。持续记录打包/上传、模型加载、推理、回传、预传等待与清理耗时；分配依据包含本轮速率和启动/传输成本，不把传输视作零成本。质量启发式不触发重复识别。
- **低质量弱证据**：`RESUME_BLOCKING_QUALITY_REASONS` 含 `repeated_phrase`（勿加 `repeated_clause`，会误伤正常重复副歌）。这些是启发式标签，不代表转写不可用；保留主 ASR 正文并把低质量标记写入提示词。
- **续跑与终态**：分布式 ASR 只把缺少带时间戳正文的切片列为待跑；质量启发式只能标注结果，不能触发重识别。音频优先流程保留当前模型配置的空结果复核行为。ASR wrapper、父级批次协调器和启动器在失败、超时或无正文时，立即从同一检查点无次数上限地续跑；只补缺少可用带时间戳正文的输入并复用已完成结果。ASR 检查点恢复不得加入退避或动态等待；只有完整性校验通过的 ASR 终态回执才完成识别并允许进入 GPT。正常运行期间的状态轮询间隔不构成恢复退避。
- **批次计时**：`timeline_sop_timing_report.md` 是单时间线报告；批次最终还要生成 `timeline_batch_timing_report.md`。批次报告分开列各 Resolve 实际渲染起止与合计、批次 T0 到最后 Biliup 队列回读的墙钟、首条导入派发至最后回读的导入窗口，以及单独的 GPT `submitted` 时间。Biliup 终点取每个来源的成功导入/队列回读与完整 Source Name 分组确认，不能用后续协调器记账时间覆盖；重开其它 lane 时复用完成的导入回执，不重开已完成的 Biliup lane。
- **单曲自适应超时**：Windows/CUDA 的 Whisper-JA 760M 使用 `max(同进程成功首轮实测 RTF, 校准 RTF)` 作为估算 RTF，再按 `max(15 秒, 预计秒数 × 4.5)` 设单次推理截止，为 Resolve 并行渲染留出 GPU 争用余量；校准 RTF 为 4069.15 秒音频 / 108.509 秒推理。这样单个异常快样本不会把 273 秒左右的歌曲预算压回 15 秒并误杀。Mac/MPS Whisper-JA 与现有 Cohere worker 仍按同 revision、同设备的首轮样本估算并使用 `max(15 秒, 预计秒数 × 2)`；Mac MPS 冷启动参照为 RTF 0.23684984，来自 Timeline 37/38 的成功首轮样本（4094.949 秒音频 / 969.888 秒推理，Resolve 渲染负载下），失败超时尝试不纳入。不得再用旧的 MPS RTF 0.0534374（来自不匹配的旧记录）。单曲超时后的即时同歌重试仍为一次；第二次真实超时记该首失败并继续，普通推理错误和歌词质量标签不触发重试。包装器/检查点恢复不设尝试次数上限或退避；它与单曲推理截止是两层不同机制。超时样本及重试后才成功的样本不进入后续速率基线；逐首记录预算、实际尝试耗时和重试次数。MOSS C API 另按 `scripts/moss_capi_common.py` 的有界冷启动规则运行。
- **Resolve 批次观察器状态**：同一共享批次只复用一个 Resolve 状态观察器；Resolve 的 `Ready`、`Queued`、`Pending` 是已排队状态，必须记为 `queued`，不能当作超时或据此新建重复渲染。首次观察到 `Rendering` 时写入缺失的 `render_started_at/epoch`，让按来源组导入不被空启动时间永久挡住。原子替换状态回执遇到短暂 `PermissionError` 时使用有限重试；新的 Resolve 状态读回会清除当前回执中过时的观察器错误，并将其保留在 `reconciled_observer_errors`；运行中的状态文件由观察器负责写入，不手工覆盖。
- **Resolve 磁盘空间恢复**：恢复遇到 Windows `ERROR_DISK_FULL` / `ENOSPC` 时，不重复启动失败的恢复 worker；保存原检查点并只轮询输出卷空间，达到恢复余量后再从已验证成片续跑。空间不足期间其他独立 lane 继续运行；恢复不得重渲已完成成片。

## 关键文件

- `run_comment_timestamp_precheck.bat`：wrapper（启动、失败发飞书、CUDA teardown 校验）。
- `app/cli.py`：`full-folder-identify` 主流程 + 大提示词合并（`_merge_gpt_prompt`/`_build_edl_timeline_text`）+ 达芬奇监控。
- `scripts/materialize_edl_audio_slices.py`：ALE/EDL → WAV 切片。
- `app/transcribe/distributed.py`：Windows+Mac 双机 ASR（同模型实测吞吐分配 + Windows 兜底）。
- `scripts/send_feishu_notice.py`：飞书通知（使用专用“时间线”机器人，不复用总控 hub）；收件人标识必须在被忽略的本机配置中明确设置，可使用当前应用 `open_id`、同开发者 `union_id`、`user_id`、`email` 或 `chat_id`，禁止跨应用复用 `MY_FEISHU_OPEN_ID`。
- `scripts/fetch_comments_firefox_cookies.py`：Firefox cookie 抓评论区（解 429）。
- `scripts/upgrade_weak_evidence_asr.py`：对弱证据片段做定向补转录，默认使用 MOSS Q4Mix-v2。
- `docs/send-feishu-message.md`：飞书发送说明。

## 完成判据

- 日志出现 `Full-folder identify completed with exit code 0`，且大提示词/小提示词已生成（`merged_markdown_prompts` 非空）。
- 有 `workflow_finished_at`、`folders`、`results` 汇总。
- 有异常时：修复 + 续跑后 exit 0 才算完成；否则明确写"交付未完成"。

## 测试

`python -m pytest tests/ -q`（当前 278 通过）。改动后必须跑。
