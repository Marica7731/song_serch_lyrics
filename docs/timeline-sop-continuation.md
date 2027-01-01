# 时间线 SOP 续跑指南

用户指定沿用识别结果时，按[已有歌单和成片的续跑步骤](timeline-number-sop.md#使用已核对的歌单和成片)核对单次运行的 `timeline_request.json`。检查 `--inspect-run` 返回的 `gpt_resume_allowed=false`。尚未提交的工作线会显示 `skipped`，不再调用 `--resume-gpt-run`。已收到提交回执的工作线保留原回执。上传验收以本次选择的实际文件、分 P 顺序及队列回执为准。

这份指南用于检查自动恢复结果和定位未完成的工作线。正常情况下，DOpus 按钮启动的批次协调器会在子进程失败后保留同一运行目录、自动重试并从已完成回执继续；用户不需要重新点击按钮，也不需要人工续跑。续跑不重做已确认完成的 Resolve 渲染、自动语音识别、Biliup 导入或 GPT 发送。只有自动恢复器本身也异常时，才查看本指南定位恢复器故障；不能把给用户手动续跑当作修复。

## 1. 定位并检查一次运行

按钮输出 `TIMELINE_SOP_RUN_ROOT=...`；若黑框提前关闭，先看全局启动日志：

```powershell
Get-Content -LiteralPath 'G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\dopus_launcher_console.log' -Tail 120
```

复制对应运行目录后，在仓库根目录运行只读检查器：

```powershell
py -3.11 scripts/timeline_number_sop.py --inspect-run 'G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>'
```

检查器只读取台账和回执，不改文件、不发送提示词、不调用投稿接口。它显示每条工作线的状态、主要回执和日志路径；不会输出提示词正文、答案或私有 raw 链接。检查器用于核验自动恢复，不替代自动恢复。

## 2. 只继续未完成的工作线

### Resolve → Biliup

- Biliup MCP 发现需验证只读 `get_app_status` 的前端回执；只响应 `server/discover` 的端口不算可用。前端健康调用超时就继续扫描下一个端口。缓存端口的调用发生传输超时后清除缓存；后续调用重新发现。超时的写调用绝不自动重放，先核对原稿件与队列回执。
- 账号读取或导入预检报告 `No running Biliup MCP server found on localhost ports 8765-8780` 时，协调器只在确认 `biliup-app.exe` 进程不存在后才启动 `E:\biliup-app\biliup-app.exe`（或 `BILIUP_APP_EXE`），等待 MCP 最多 20 秒，再重试原来的只读账号读取/未派发预检。进程已存在但 MCP 未就绪时不启动副本，继续同一 lane 的有限重试。检查 `<run-root>\biliup_mcp_app_recovery.json` 与 `logs\biliup_mcp_app_recovery.jsonl`。自动启动不触发验证码、上传控制或投稿；若导入请求曾派发或状态不明，仍须先做实时稿件/队列回读，不能直接重发。
- MCP `LoadProject` 返回空值时，先检查 Resolve 是否在线、当前数据库和 `GetProjectListInCurrentFolder()` 返回的项目名。若列表中有目标项目但加载失败，比较传给 `run_script` 的 Python 字符串码点；中文项目名使用 Unicode 转义后再加载，并回读当前项目名。不要把 MCP 脚本参数中的字符损坏误判为 PowerShell、项目库或 Resolve 服务故障，也不要原样重复错误参数。
- `resolve_render_state.json` 显示渲染完成时，不再启动渲染。
- 只有恢复器接手 Resolve `failed`/`timed_out` lane 并准备续跑时，才对续跑开始时已存在的成片逐事件做一次 ffprobe 流结构与 FFmpeg 完整音视频解码校验，并核对实际解码时长与容器时长（误差不超过 1% 或至少 1 秒的容差）。该次校验用于识别真正缺失/损坏的事件；校验工具不可用或超时则记录未验证并保留原文件，不得判完成或覆盖。正常渲染完成验收和普通成片复用只使用 ffprobe，不执行完整解码；恢复后的最终对账也不重复完整解码。
- 恢复时若协调器把 Resolve 标成失败，但保存的 Resolve 作业回执是 `Complete / 100%`，恢复 worker 仍须按原时间线事件清单复核全部有效成片；这属于崩溃恢复校验，恢复开始时已存在的输出须逐个通过流结构与完整解码验证。由 `short_clip_cleanup` 回执明确确认已删除的短片不计入剩余文件数。复核通过后由恢复 worker 更新 `resolve_render_state.json` 并复用已有成片，不得再排渲染作业。复核失败时保留原错误及每个缺失/损坏事件的明细，再只恢复真正缺少的工作。
- 多时间线共享 Resolve worker 恢复其中一条时间线时，worker 存活期间不并发启动第二个 Resolve 作业；该 worker 结束后，协调器必须继续检查所有失败/超时 lane，不能把活动 lane 的恢复当作整批恢复，也不能漏掉另一条横屏/竖屏时间线。
- 批次监督器重启时，从 `render_recovery/Timeline*_attempt*/resolve_batch_queue_state.json` 与基础队列回执中选择最新有效队列；校验其 worker PID 和启动时间，仍存活就接回同一个 worker 与 job IDs，不能退回旧队列或创建重复渲染。最新恢复回执没有提交任何 job 且 worker 已退出时，按已验证的输出重新规划缺口，不启动基础整时间线计划。恢复计划中的 `valid_outputs` 兼容文件路径列表和数量字段，台账读取失败不能中断 ASR/Biliup 已就绪的续跑。
- 部分渲染恢复使用上面的单次深度校验结果，只渲染缺少或损坏的事件；只要存在任何有效成片，就禁止改用整条时间线重渲染，即使该时间线尚无 Biliup 导入回执。有效输出保持原位，确保从断点附近续跑而不覆盖整条稿件。
- Resolve 脚本连接的短暂断连需在有界窗口内重连；一次 `scriptapp()` 返回空值不能直接结束恢复尝试。连接超时后保留清晰错误和尝试次数，交给同一检查点继续恢复。
- Resolve 恢复遇到 Windows `ERROR_DISK_FULL` / `ENOSPC` 时，协调器保存同一检查点并暂停创建恢复 worker，只轮询原输出卷空间；达到恢复余量后继续缺失/损坏事件。不得用高频失败重试制造无效 Resolve 作业，也不得重渲已验收输出；等待磁盘空间期间其他 lane 继续运行。
- 运行中的批次遇到 Resolve 进程退出，立即发送一次“达芬奇异常退出，自动恢复中”事件通知并记录 `logs/resolve_exit_notice.json`；该通知说明正在恢复，不代表工作流已完成或停止。
- `short_clip_cleanup/<video_id>.json` 显示 `completed` 时，按回执确认短片段成片已删除；不超过 15 秒的事件不得进入识别结果、提示词或导入队列。同来源其他有效片段必须继续导入。
- `biliup_imports/<video_id>.json` 显示 `completed` 且会话和队列实时回读数量完整时，不再重复导入。
- 核对合集路由时，以该回执 `import_result.sessions[]` 中与 `session_id` 一致的活动会话 `fields.season_id` / `section_id`（兼容 camelCase）为实际值；不能把顶层汇总的空值直接解释为无合集，也不能只凭 `route_preview` 宣称实际路由完成。
- 多时间线批次保留每条时间线独立可复制的 V3 小提示词。若实际使用父批次合并提交，按原输入顺序聚合全部子时间线来源 ID，并核对父级清单、完整上下文和新的 `submitted` 回执；若按子时间线分别提交，则逐条核对子提示词、上下文和各自新的 `submitted` 回执，不要求不存在的父级合并文件或回执。无论采用哪条路径，缺少一个子时间线的有效回执都不能算整批 GPT 完成。批次完成报告使用 `timeline_batch_timing_report.md`，分别列出 Resolve 实际渲染、排队等待、Biliup 最终队列回读和 GPT 提交时刻。
- 若 `not_sent` / `failed_before_send` 保存了 `tab_request_id`，先读取该请求和 bridge `/health`。`composer_has_draft` 且无 job ID 时，从同一 GPT 检查点自动覆盖助手生成的旧草稿并重试一次，不要求用户手动清理。其他发送前准备故障最多恢复一次；超过一次就把 GPT lane 记为 failed 并停止该轮，不得无限轮询或阻塞独立的 Resolve、ASR、Biliup lane。只有有 job ID 的不确定发送才轮询原 job；不得为其创建替代 job。用户自己编辑的草稿必须保留。
- 收据停在 `dispatching`、`import_request_in_flight` 或 `reconciling` 时，先从实时 `list_sessions`、`get_session` 和 `list_upload_queue` 读取稿件来源、模板、分P文件名/数量与队列文件名。完整匹配后补齐回执；稿件已存在但只缺少部分文件时，仅向该会话追加实时读回确认缺少的文件；稿件完整而队列缺项时，使用应用的幂等入队操作并重新读取队列。只有连续至少 3 次成功实时读取且累计至少 20 秒确认本次稿件和队列都不存在，才允许一次受限重试。服务暂时离线时保留 `reconciling` 并在服务恢复后继续读取；不得只凭历史回执宣称结果不明，也不得因读回失败盲目重放。客户端 MCP 截止为 60 秒，应用端单工具上限为 45 秒；每来源回读失败按持久化的 15、30、60、120、240、300 秒退避，协调器重启后仍沿用下次重试时刻。导入请求已派发但状态不明时只做回读，不能因退避到期而重放。不要用历史同源投稿核验替代这项单次任务结果追踪。
- 该工作线在所有成片已出现在 Biliup 上传队列时已经完成；不需要等待文件传输或投稿。

### ASR → 私库提示词 → GPT

- 网页补取直接在浏览器打开原会话，运行 `py -3.11 -X utf8 scripts/timeline_songlist_download.py "<run-root>" --recover`。它按原提交回执和完整运行编号在 5 分钟内补取，仅处理新下载，已验收副本不会覆盖。扩展更新前已打开的标签需刷新。原会话关闭、仍在生成、无附件、多个匹配及已点击分别记作 `tab_missing`、`generating`、`no_attachment`、`ambiguous`、`clicked`。收件终态见 `status`，失败时查 `next_action`。网页明确未生成附件时保留 `attachment_unavailable`，不再点击。退出中断后可沿用原点击记录继续检查，不重复执行生产动作。

- 附件接收与提交分开核对。`--inspect-run` 的 `gpt_songlist_receipt` 来自同目录 `chatgpt_songlist_receipt.json`。原件已下载但接收进程中断时，可执行 `py -3.11 -X utf8 scripts/timeline_songlist_download.py "<run-root>" --once` 只复查原提交时间窗内的下载文件，不重发。状态 `ambiguous` 时需核对同源的多份文件，不能按最新文件猜测。
- 续跑保留 `asr_work` 中的分曲 SRT、合并歌词和运行目录中的 ALE/EDL。跨运行缓存统计见 `distributed_asr_run.json` 的 `timeline_srt_cache`。同一段音频在时间线重新排序后可复用相对时间码，必须使用新一轮 ALE/EDL 还原原片位置。

- Timeline SOP 的 ASR wrapper 不再请求 Biliup V3 命名上下文；完整 V3 上下文由独立 GPT lane 根据运行清单与 `G:\VTUBER` 构建并验证。若 MCP 上下文请求超时，只恢复命名/GPT 阶段；不要因 ASR 子进程最终非零就重跑已经有完整 SRT 和来源提示词回执的 ASR。连续失败的计数、错误和下次重试时间保存在 `gpt_v3_context_retry_state.json`，以 15、30、60、120、240、300 秒退避并封顶；重启协调器时沿用该检查点。独立全文件夹识别入口仍默认启用 V3。
- `asr_log_receipt.json` 指向的日志已确认完成时，不重跑 ASR。
- 分布式状态清单由多主机进度回调并发更新；原子 JSON 写入需串行并使用每次唯一的临时文件名，对 Windows 短暂共享冲突做有界即时重试。若某主机状态写入失败，先以任务 ID、可用带时间戳正文和 ASR 完整性回执对账；只补缺少有效正文的任务，不重复识别。
- 主机完成/失败计数在每批内单调递增，`current_task_ids` 依据 `task_started`、`task_retry`、`task_finished` 事件维护。旧运行若出现心跳计数低于此前逐曲完成事件，以同一 job 的有序事件日志核对，不把展示计数回退当作任务重新开始，也不据此重派。
- ASR 回执不完整时，续跑复用已落盘的低质量弱证据 SRT，并仅补跑没有可用 SRT 的任务；弱证据标记继续进入提示词。
- Mac worker 已返回批次结果但本地归档未完成时，只重试同一远端结果回读：常驻会话与单次 worker 的单次 SSH tar 读取均限 30 秒，失败立即无次数上限重试，不重复 ASR。远端批次目录须保留到非空归档及 `result.json`/revision 核验通过；回读未确认时不能清理远端结果或把该批任务重新派发。
- MOSS 单曲时限按同一运行时此前首轮成功样本的加权 RTF 计算，预算为当前音频的预计推理秒数乘 2，冷启动默认最多 300 秒；只有实际超时才允许同一输入重试一次，第二次超时记终态。弱质量、已有 SRT 或单纯缺时间戳不触发重识别。ASR 包装进程与父级批次协调器不设自动尝试次数上限。进程失败、超时或无正文结果都从同一运行目录持续恢复，只补缺少可用 SRT 的输入并复用已完成结果；检查点失败、超时或无正文后立即从同一检查点续跑，不设尝试次数上限或退避。ASR lane 仅在完整性校验通过的终态回执到达后完成，未完成时不发布/提交 GPT；任何失败或跳过都不能作为完成。
- `github_publish_receipt.json` 已确认推送时，不重新发布提示词。
- 缺少或不可读的评论 JSON 是候选证据缺失，不是主提示词发布条件；自动恢复器继续使用完整 V3 提示词，从已完成的识别检查点恢复，不重跑 Resolve 或 Biliup 导入。
- `chatgpt_send_receipt.json` 为本轮新的 `submitted` 且带浏览器任务编号时，该次发送已有终态，不重发。
- 只有 `not_sent`、`failed_before_send`、`rejected_by_server` 等明确证明没有提交的状态，才允许自动重发同一完整提示词。`queued`、`sending`、`submitting`、`unknown_or_failed`、缺失任务编号或其他状态不明情况，必须保存原回执并只轮询同一个浏览器任务编号；不得创建替代任务。若该 job 已返回带 `finished_at` 的 `unknown_or_failed`，立即将 GPT lane 记为 `unknown` 并停止轮询；其他未决状态从发送开始最多核对 90 秒，超时后记 `unknown`、整条 GPT/workflow 保持 `partial`。只有新鲜 `submitted` 或明确的发送前失败回执可恢复；未知状态不能靠循环轮询或再次提交解决。父批次续跑先按子目录真实终态与 submitted 回执补齐滞后的批次清单，再跳过已完成子时间线；若只剩终态不明的 GPT 外部动作，标记为不可自动恢复并以专用退出码停止启动器循环。
- 每次尝试保留独立回执与状态核对日志；只有新鲜 `submitted` 回执才能完成 GPT 工作线，失败、跳过和不确定状态都不能标为完成。
- 每条时间线达到真实完成终态时发送一次中文完成汇总，记录到 `timeline_sop_terminal_notice.json`。父批次仍持有自动续跑时，子进程的暂时失败不得发送“流程未完成”终态消息；只记恢复日志。只有父批次自身真正结束且不能继续恢复时，才发送带实际 lane 状态和后续动作的未完成通知。
- 子进程退出码非零时，`run_timeline_number_sop.bat` 保留本次 `launcher_id`，批次协调器按同一运行目录重连已完成 Resolve 作业，读取已完成识别、清理、导入和 GPT 回执，只恢复未完成部分。自动恢复不设尝试次数上限；检查点失败后立即从同一检查点续跑，不设尝试次数上限或退避。失败或跳过不能作为成功回执。
- `terminal=completed` 不是单独的完成证据。最终化与续跑器必须同时验证 Resolve、ASR、Biliup 导入、网页 GPT 四个必需 lane 已完成，且存在网页桥确认的 `submitted` 回执。普通单时间线使用本运行目录回执；合并提示词允许使用父批次聚合回执，但必须匹配 `batch_id`、`included_timelines` 中的子时间线编号，并覆盖子运行清单的全部 `source_video_ids`。聚合回执只作为同一提交的证据，不复制成子回执、不重复发送或重复通知。父批次同步逐个重验子运行；恢复已提交子运行时，`finished_at` 和批次完成时间取实际提交回执时间，`updated_at` 保留当前对账时间。旧检查点只有提示词或提前写入 `completed` 时，恢复器保留已有产物与回执，将其重开为 partial 并从已完成检查点续跑，不能跳过这轮，也不能重做已确认完成的生产动作。
- GPT 发送必须由默认浏览器桥数据目录下的全局进程间锁跨运行目录串行化，因为不同 Timeline 共用同一个默认浏览器。锁覆盖标签准备、提示词发布/入队及提交回执核对。拿到本轮 `submitted` 回执后立即停止：不得再打开后台页、创建任务或重复发送。收到待处理或状态不明的回执时，只轮询同一任务；只有能证明未提交才允许重试。
- `--resume-gpt-run` 是诊断/维护入口，不是正常生产的人工续跑步骤。仅当自动恢复器本身无法运行时，维护人员才按检查器结果修复恢复器；不要绕过自动恢复去单独手工提交。

若维护人员需要核对单条 GPT 工作线的状态，可使用只读检查器：

```powershell
py -3.11 scripts/timeline_number_sop.py --inspect-run 'G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>'
```

常规按钮运行不需要人工运行续跑命令。恢复器会在父批次 `batch_manifest.json` 保留续跑次数、失败原因、下一次重试时间和状态变化历史，并在运行目录写入 `automatic_resume.jsonl`；手工操作不得重复导入、重新渲染或再次发送已经提交的提示词。

## 3. 可读日志位置

- `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\dopus_launcher_console.log`：DOpus 启动器完整标准输出、标准错误和退出码，适用于黑框快速关闭后的排查。
- `<run-root>\timeline_sop_events.jsonl`：逐阶段、带时间的状态和下一步。
- `<run-root>\biliup_mcp_app_recovery.json` 与 `logs\biliup_mcp_app_recovery.jsonl`：Biliup 应用是否已存在、是否启动及 MCP 就绪/超时回执；不含账号凭据。
- `<run-root>\timeline_sop_failure.log`：未处理异常的完整堆栈。
- `<run-root>\batch_manifest_sync_receipt.json`：续跑后父批次汇总同步结果。
- `<run-root>\logs\resolve_render_worker.log`：Resolve 导出与渲染 worker 输出。
- `<run-root>\logs\asr_wrapper_console.log`：自动语音识别启动器输出及持久日志位置。
- `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`：扩展版本、标签/页面状态、精确发送请求观察和 HTTP 状态码；不含提示词、答案或 Cookie。

## 4. 跨会话交接

把运行目录路径和希望继续的工作线告诉接手者，并说明正式 SOP、当前回执和代码入口，例如：

> 检查 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>` 的自动恢复状态。先读取台账、恢复日志和本机桥状态；保留首次 T0 与已完成工作线，不重复渲染、导入或发送。只有恢复器本身无法继续时才修复代码级恢复故障；不把人工续跑当作完成条件。

时间线编号、原始 T0、累计耗时和已完成工作线都以运行台账与收据为准，不从聊天时间或旧状态缓存推断。

### 耗时报告的维护路由

从 README 的“时间线编号SOP.ouc”入口进入 [时间线编号 SOP](timeline-number-sop.md)，本指南只负责中断后的读回与续跑。最终报告应由 `scripts/timeline_number_sop.py` 在 `_finish_run` 确认所有必需工作线终态后生成；改报告内容先检查 `_write_timing_report`、`RunLedger.record` 和 `inspect_timeline_run`。双机 ASR 的任务/批次事件来自 `app/transcribe/distributed.py` 的 `emit_progress` 和 `distributed_asr_events.jsonl`；上传、预传、模型加载和推理拆分应按原始字段分别报告。

- Windows/CUDA worker 应将逐任务有效推理、模型加载、启动和单曲墙钟回传共享调度器；批次回执和主机摘要累计这些值。结构化主机回执缺少阶段秒数时，才从同一 run 的 `logs/asr_wrapper_console.log` 解析 `ASR_MODEL_READY` 和 `ASR_ADAPTIVE_RESULT`；仅累计 Whisper-JA 760M 的 CUDA 模型加载、启动和 `inference_seconds`，不得将其他设备/模型或旧聊天记录补入。项目级同模型档案优先保留推理速率；没有本轮推理样本时不得用启动批次墙钟覆盖有效档案，取得实测后再平滑更新。新增/修正这一计时口径后，同步维护 `docs/timeline-number-sop.md` 与本续跑指南。
- 双端接近同一时刻可领取末批时，先用两端速率和批次准备时间比较整段剩余队列与对端最短一首的预计完成时间。如果一端能在单批上限内更早跑完全部未开始项，就直接领取整批。其他情况继续按共享队列领取，已经领取或开始推理的任务保留原分配。

- 若外层状态落后，但 `distributed_asr_run.json` 显示完整且每个必需 SRT 与 V3 提示词仍在，可用 `asr_completion_reconciliation_receipt.json` 记录逐项校验、来源哈希和异常；不要伪造或覆盖原始 worker 日志。基于重建摘要续跑时，只有通过 `_parse_asr_terminal_json` 的完整性校验才能完成 ASR lane。
- 双机汇总必须从 `host_dispatch_finished` 和逐任务事件重建，不能把 manifest 中最后一批的 `completed/failed` 当成整端计数。主批次失败只在同 job 的任务 ID 后续出现成功回执时计为已恢复；报告仍分别列出主批次失败与回退成功，不得把失败数折叠为零。若恢复回执提供 `final_successful_dispatch_job_id`，分配、速度和墙钟只统计该派发；失败/重试/超时仍按完整事件累计，端间尾差仍标作待核。
- 若事件显示空闲尾差或单端长尾，核算两端实测速率、当前任务、预留量、共享队列、setup、上传/预传和 ETA。共享队列有未开始任务时，空闲端必须先领取最短的一项并在完成后重新估算；即使活跃端预计更快清空队列，也不能让空闲端直接退出。只重分配未开始项，不抢占运行中任务；不得把尾差只记录而不核查调度原因。

接手相关代码时，先读取当前 SOP、此处的交接路由、目标运行目录的 `timeline_sop_state.json`、ASR 终态日志及 `distributed_asr_run.json`/事件日志，再决定要改哪一层。只修改报告或计时行为时，不重跑 Resolve、Biliup 导入或网页 GPT；不批量回填历史运行。若用户当前要求修正本轮报告，且运行回执证明计时字段错误，可重生成本轮报告并明确保留更正依据。完成代码变更后同步更新 [SOP 的日志与计时章节](timeline-number-sop.md#日志与计时) 和 README 的入口说明，并在交接中写明具体函数、回执路径、已做改动与下一步。

### 2026-10-19 Timeline40 ASR 调度交接

- 本轮路径：`G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\20261019T102604_662805_Timeline40_50844`。Resolve、ASR、Biliup 导入和 GPT 均已有本轮完成回执；不要续跑或重放这些 lane。
- ASR 事件 `asr_work\distributed_asr_events.jsonl` 显示 Mac 首批锁定 3 项；随后在 Mac 仍有长批次运行时，预传锁定 167.767 音频秒任务，而 Windows 预计 7.948 秒结束当前批次、实测速率约 41.72 音频秒/墙钟秒，Mac 当时约 5.42。最终 Windows/Mac 主机墙钟约 69.641/170.954 秒，空闲尾差 101.316 秒，属于待查失衡。没有失败、超时或重试；任务都已有转写证据。
- 本地修复入口：`app/transcribe/distributed.py` 的 `_take_initial_batches`、`_claim_next_batch`、`_claim_shared_batch` 和 `_batch_progress`；Mac 首批收敛到单项速度探针，预传要把当前批剩余 ETA 从对端 ETA 扣除且不得超额预传，远端累计进度不得超过本批计划数。事件 `host_pool_prefetch_deferred` 记录被保留在共享队列的决定。报告修复入口为 `scripts/timeline_number_sop.py` 的 `_write_timing_report`：Windows 推理 0 秒改为未测得、有效事件日志中 0 次重试显示为 0，并从单项批次墙钟补缺失的单曲结束样本。
- 当前运行报告按回执更正并标记调度核查；下次运行检查新预传事件、队列与两端 ETA。仓库原先有多处未提交改动，接手时先检查 `git status` 和本轮 diff，不要清理、重置或提交无关文件。

### 2026-10-20 ASR 自动恢复修复交接

- ASR 包装器与父级批次协调器不设 ASR 尝试次数上限。修复入口是 `scripts/timeline_number_sop.py`：`_asr_wrapper_retry_allowed`、`_asr_wrapper_retry_delay`、`run_timeline_sop` 内的 `schedule_asr_wrapper_retry`，以及 `_has_unresolved_asr_checkpoint` 和 `run_timeline_batch`。失败、超时、无正文或缺少有效终态回执时，沿用同一 run_root 持续续跑；立即从同一检查点重试且不设次数上限或退避，只补缺少可用 SRT 的输入。仅完整性校验通过的 ASR 终态回执能结束 ASR 并允许进入 GPT。
- Mac worker 已返回终态但结果 tar 回读超时的修复入口是 `app/transcribe/distributed.py` 的 `_fetch_remote_session_result_archive`：只读同一远端 `output`，每次请求固定 30 秒，失败立即无次数上限重试；非空 tar、`result.json` 与 revision 校验通过前保留远端目录，不重复推理。Timeline41 的 Windows/CUDA 60 秒模型加载失败是早期单项异常；64.274 分钟派发间隔的直接证据是 06:03:28 的 Mac 恢复回执确认远端 `result.json` 已完成、但本地 `result.tar` 仍为空。旧路径把 worker 运行和 tar 输出放在同一条最长 7200 秒 SSH 调用中，并在读回前清理远端目录。现已拆分 worker 退出与结果回读；该历史长尾属于已修复的恢复器异常，不是正常空闲尾差。
- 计时修复入口是 `RunLedger._record_locked` 与 `_write_batch_timing_report`：续跑后的 lane 墙钟按持久首次开始时间到真实终态回执重算；ASR workflow 回执耗时、最后一次 wrapper 命令耗时、主机末批墙钟和 lane 总墙钟分列。V3 提示词已生成只表示产物就绪；缺少本轮新鲜 GPT `submitted` 回执时，ASR→GPT 和整条 SOP 都不得标完成。
- Timeline41/42 批次报告须按实际子运行回执聚合：保留 41 与 42 各自的子提示词，并核对父级提交提示词的 `included_timelines` 顺序和完整来源 ID 并集；单个时间线的提示词或 GPT 回执不能代替另一条。Resolve/Biliup 终点仍按真实渲染与最后一条完整队列回读证据，不按协调器稍后的状态更新时间计算。
- 回归入口：`tests/test_timeline_number_sop.py`。验证连续三次失败后第四次成功仍可完成、尝试计数 100 仍允许检查点续跑、续跑 lane 使用完整墙钟、ASR 命令耗时不覆盖 lane 墙钟以及批次 Resolve/Biliup/ASR/GPT 分时报告；`tests/test_distributed_asr_remote_readback.py` 验证回读即时无上限重试且保留远端结果。每次改动后跑两个套件及 `git diff --check`。
- Timeline42 本轮目录 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\20261020T045853_662583_Timeline42_25492` 已有 Resolve completed、ASR completed、Biliup 三个来源导入 completed、GPT 新鲜 submitted 回执；不要重渲染、重导入或重提交。当前工作树有大量既存未提交改动，接手先核对 `git status` 与目标 diff，不重置、不混提无关内容。

### 2026-10-20 Timeline41/42 计时复核与队列尾差修复

- Timeline41 的 64.274 分钟间隔曾被报告为异常但未在当时完成代码修复；此处更正责任记录。当前已推送提交 `1cbe62ea33a40cee1348bf501b935ae0b7d75166` 修复 Mac worker 结束后结果归档为空时的恢复器：worker 与结果 tar 回读分离，固定 30 秒单次读取，失败立即无上限重读同一远端 output；归档、`result.json` 与 revision 校验通过前保留远端目录，不重跑已完成识别。CUDA 模型加载超时是独立早期故障，不是 64.274 分钟间隔的直接原因。
- Timeline42 的末次有效派发为 job `0bd446c720c3cc5f`：Windows 54 项、12,988.101 音频秒、417.921 秒主机墙钟、31.0802 音频秒/墙钟秒；Mac 3 项、857.951 音频秒、167.781 秒墙钟、5.1178 音频秒/墙钟秒。Mac 于 05:31:39.727 完成时共享队列还有 34 项未开始；Windows 于 05:35:49.856 完成，空闲尾差 250.129 秒，属于已发现的失衡，不得归为正常。
- 2026-10-25 后续核查发现上述零预算修正仍被 `_claim_next_batch` 的 peer-drain 预判绕过：Timeline52 ASR job `75db8c9397ccc137` 在 Mac 完成时还有 4 项/650.366 音频秒未开始，旧事件预测较快 peer 需 20.013 秒清空，而 Mac 最短项估计 27.473 秒；Windows 实际收尾用时 28.875 秒，Mac 空闲尾差 32.071 秒。现已让空闲端在该分支仍领取最短未开始项，并把 peer-drain 预测写入 `idle_host_peer_drain_estimate`；预传窗口边界不变。调度代码和 SOP 已在提交 `94ed2a57551bb69b335b3c06539435a94b7df0d0` 修正并推送，远端分支读回一致。
- 报告生成器 `scripts/timeline_number_sop.py` 使用分布式事件日志中的最终非空派发重建分配、速度、双端墙钟、最先完成端的队列余量及尾差；单时间线 Resolve 仅按实际 render receipt 计时，Biliup 从首条来源派发到完整分组确认。Timeline42 对应真实窗口为 Resolve `05:09:47.869–05:35:45.088`（1557.219 秒），Biliup `05:19:55.425–05:36:00.721`（965.296 秒）；协调器在 05:36:06 的对账更新时间不计入上述操作时间。批次从 T0 到最后队列确认是 2227.059 秒，不能称作纯 Resolve 耗时。
- Timeline41/42 提示词分别保留为 2/2 与 3/3 来源；父批次 `[41,42]` 合并提示词按原序覆盖五个来源 `TRoDBACLeBw, GJ7OxAZHT8M, 4aAOcJP1ogo, Vs-3c5aOhTk, Rie6VQ8RGa8`，已有本轮 `submitted` 回执，HTTP 200，job `P9UCI7LSnCk0gNcVzEq0v_pr`，时间 `2026-10-20T06:48:04.859+08:00`。这修正了“只提交 42、41 未发”的历史误解；本轮不要重复提交。
- 批次报告现在分别校验子提示词覆盖 `video_id`、`original_title`、`app_template`、`resolved_title_skeleton`，并校验父级上下文顺序；模板值按生成时相同规则去除首尾空白。当前报告实测 Timeline41 `2/2`、Timeline42 `3/3`、父级 `5/5`，全部通过；此前发现的两处模板字符串差异仅是尾随空白，不是提示词缺字段。
- 本轮报告分别落在批次目录与 41/42 子运行目录的 `timeline_batch_timing_report.md`、`timeline_sop_timing_report.md`。代码回归入口为 `tests/test_timeline_number_sop.py` 与 `tests/test_distributed_asr.py`；本次队列补丁不得因为检查点重试而加入固定次数、退避或动态等待。

### 2026-11-03 Timeline65/66 ASR 冷启动速度纠正

- Timeline65/66 批次 `20261103T040226_042995_TimelineBatch_69776` 的 Resolve、ASR、Biliup 与 GPT lane 均已有终态回执；禁止因本次调度代码修复而重渲染、重识别、重导入或重提交。
- 两条时间线的 ASR 分配分别为：Timeline65 Windows/CUDA 135 项、Mac/MPS 25 项，墙钟 881.970/912.779 秒，完成尾差 30.874 秒；Timeline66 Windows/CUDA 11 项、Mac/MPS 4 项，墙钟 93.547/157.531 秒，完成尾差 64.118 秒。Timeline66 结束时共享未开始队列已空，Mac 的剩余批次已领取并运行，不能抢占或重新派发。
- Timeline66 的失衡由 Windows 首批样本引起：有效推理计时为 0，启动受影响的批次墙钟被当作稳态吞吐，覆盖了同模型/同主机档案速度，导致 Mac 对对端 ETA 的估计偏长并预留 3 项。修复入口为 `app/transcribe/distributed.py` 的 `_host_rate_after_batch`：只有有效推理耗时可更新已有同模型速度档案；setup-only 批次保留档案速度，无档案时才使用批次墙钟临时估算。后续监督卡和正式 SOP 已写明这条测速边界。
