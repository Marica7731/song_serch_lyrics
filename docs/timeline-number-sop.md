# Timeline 编号 SOP 按钮

## 使用已核对的歌单和成片

续跑时可以在单条时间线的运行目录放置 `timeline_request.json`。填写与目录名相同的 `run_id` 和所选登录账号的数字 `biliup_uid`。账号仍须通过创作中心验证。未指定账号时沿用原有的单账号选择规则。

用户已提供识别结果时，把覆盖本次全部来源 ID 的歌单快照保存为 `review/songlist.md`，在请求里填入文件的 `songlist_sha256`。协调器会保留已经完成的回执，不再启动识别或发起新的网页提交。尚未发送时，工作线记录为 `skipped`，不会生成虚假的提交回执。运行中途补交歌单时，下一次网页提交前会重新检查。已经发出的请求沿用原任务核对。

指定使用另一个目录的成片时，在 `prepared_imports` 中按来源 ID 填写实际分 P 数。核对文件及曲序后写入 `review/<video_id>.json`，其中 `video_id` 与来源一致，`files` 逐项记录依次上传的绝对路径 `path`、字节数 `size` 和修改时间 `mtime_ns`。只导入这份清单中的文件。未收到清单的来源等待核对，其他来源照常推进。保留原始渲染结果及验收标准，渲染数和上传数分别记录。

复合片段没有文件路径。先从工程导出的 FCPXML 核对内部素材、位置和时长。仅当全部内层片段属于同一来源，才可暂用原素材的无扩展名名称作为复合片段的 Source Name。核对媒体池名称、File Name、ALE 名称和事件数，渲染完成后恢复原名。不要按相邻事件推断来源。

## 入口和交付边界

渲染最终验收逐来源、逐事件核对成片。只有运行目录的 `short_clip_cleanup/<video_id>.json` 明确回执某个短片已删除后，才能从渲染后文件数中排除该事件；回执未完成或事件/文件身份不匹配时仍按缺失处理。Resolve 作业为 `Complete/100%` 但验收计数不符时，先核对清理回执和剩余有效成片，不得仅凭计数差重渲已完成时间线。Biliup `dispatching source=` 事件中的 `files` 必须记录短片清理后的实际导入数，并同时列出渲染总数与排除的短片数；检查点数量使用相同的实际导入数。

DOpus 工具栏按钮“时间线编号SOP”接受单个 1–999 编号、闭区间或编号列表，例如 `23`、`18-21`、`22,23`。编号按输入顺序逐条执行；Resolve 资源按顺序使用，单条运行失败会留存失败回执并继续后面的编号。每个编号有独立运行台账、日志、来源清单和提示词；批次汇总写入 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\_batches\<batch-id>\batch_manifest.json`，单条运行产物写入 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>`。本轮 ASR 外部 WAV、SRT、比较文件和分布式清单也写入同一 run 目录的 `asr_work` 子目录。

批次完成后另生成 `timeline_batch_timing_report.md`。该报告把每条时间线 Resolve 的实际 `render_started_at`/`render_finished_at`、所有实际渲染耗时合计、批次 T0 到最后一条 Biliup 成功队列回读的墙钟、首条 Biliup 派发到末条回执的导入窗口分开列出；GPT submitted 时间独立报告，不计入 Resolve→Biliup 线。Biliup 终点依据来源导入回执与全部 Source Name 分组确认，不用恢复协调器稍后写入的终态时间替代。

单时间线报告也使用相同的实际操作边界：Resolve 耗时从渲染回执的 `render_started_at` 到 `render_finished_at`；Biliup 窗口从第一条 `dispatching source=` 事件到所有来源队列分组确认。Resolve lane 启动到渲染开始的排队/准备时间单独列示；Biliup 窗口内来源成片就绪的等待也保留在窗口内，并可结合逐来源回执区分。协调器后续状态对账时间不能覆盖真实操作终点；不能把批次 T0 到最后一次回读的全线墙钟称为 Resolve 渲染耗时。

ASR 计时在批次报告中单独列出：lane 墙钟从持久台账首次 `started_at` 到真实 ASR 完成回执，包含检查点恢复间隔；ASR 工作流耗时、最后一次包装命令耗时、Windows/CUDA 与 Mac/MPS 末批墙钟、任务分配和空闲尾差分别报告。不能把恢复后一次几秒钟的检查点命令耗时当成整条 ASR lane 用时，也不能把音频时长或模型推理累计时间当成主机墙钟。每条 lane 终止时的 `elapsed_seconds` 从保存的首次开始时间计算到实际终态回执，续跑不能只累计当前进程单调钟。

按钮和自动续跑各输出一张监督目标卡，保存在对应运行目录的 codex_supervision_prompt.txt。批次卡列出各子运行目录。按钮首次启动时将“可直接转发”下一行自动放入 Windows 剪贴板。把它粘贴到一个 Codex 对话即可，该对话接手整轮。控制台不展示卡片，自动续跑不改剪贴板。多时间线只传批次目录，子运行以其中的 batch_manifest.json 为准。本页和续跑指南保留完整监督要求。

接手后按本页推进整轮。运行目录用于查台账和回执，项目代码及临时文件按实际操作归属处理。修改搜歌编排前，核对本项目 Git 根目录并遵守本项目 AGENTS.md。需要修 Biliup 客户端时，先读并遵守 D:\Projects\biliup-app-current\AGENTS.md，核对 Git 根目录后在该项目内修改。已授权且可以执行的修复直接推进。客户端问题用本轮运行目录、稿件或任务 ID、日志及回读证据衔接，其他工作线继续。

监督时先查现有批次锁、Resolve 作业及各 lane 的新鲜回执。复用持锁实例和原检查点。failed、partial、timeout 须修复并续跑未完成项，实际回执才算验收。Biliup 入队后、渲染期间及最终验收前均检查实时队列、预上传与失败日志。上传健康以首个实际进度或完成回执为准。连续预上传失败时按任务 ID、阶段、线路、HTTP 状态和业务码定位共同故障，保留原任务 ID。需要人工重试才能恢复时记为自动恢复缺陷。没有投稿授权时稿件待审核。

Mac ASR worker 已确认批次返回后，结果归档回读只做数据传输，不重做识别。每次归档传输最多等待 30 秒，超时、空归档或 SSH 读取失败后立即、无次数上限地重试同一远端 `output` 回执；不加退避。收到非空归档并校验 `result.json` 与模型 revision 前保留远端批次目录，不能因回传异常清理结果或把已完成/状态不明任务重新分派。常驻会话与单次 worker 都遵守此规则。

**阶段终态必须分开判定**：ASR 命令报告识别与 V3 提示词生成完成，只证明 ASR lane 的完整性校验和提示词产物通过，不代表 GPT 已收到提示词。ASR→GPT 工作线只有在本轮网页桥回读到新的 `submitted` 回执后才完成；没有该回执时整条线保持未完成并从同一检查点继续。最终化、单轮续跑和父批次续跑都必须验证四个必需 lane 与 `submitted` 回执；旧状态仅写着 `terminal=completed` 不能覆盖缺失回执。常规单时间线运行使用本运行目录的回执；合并提示词可由父批次的 GPT `submitted` 回执覆盖子时间线，但必须同时匹配子运行的 `batch_id`、时间线编号和全部来源 ID。聚合回执只用于状态对账，不复制到子目录、不重复发送或重复通知。恢复合并提交后，子运行与父批次的 `finished_at` 使用真实提交回执时间；`updated_at` 单独记录实际对账时间。发现误报终态时，恢复器要保留现有回执、把运行重开为 partial，并从已完成检查点续跑；父批次汇总也要重新验证每个子时间线的终态。父批次对任何非 `completed` 子运行立即从同一检查点续跑，不设尝试次数上限或退避；续跑复用已完成的 Resolve、ASR、Biliup 和 GPT 回执。若 GPT 状态不明，只轮询原浏览器任务，不创建替代提交。外层启动器遇到没有可匹配检查点的 `75` 状态会明确报错退出，不会从入口新建可能重复的批次。

- 双机起批与预传边界：Windows 可按实测速率拿种子批次；Mac 首批最多领 1 项测本轮速度，余项保持未开始并留在共享队列。Mac 预传前先估本批剩余时间，再从对端 ETA 中扣除；只有本批与下一批都能落在对端完成前的剩余窗口内才预留后续任务。若不能放入窗口，写 `host_pool_prefetch_deferred` 并继续当前批次，禁止为预传而拿最小超长任务。每次批次完成或一端空闲时复核两端实测速率、剩余队列、活动任务和预计剩余时间；只调整共享队列中的未开始任务。若 Mac 自动预检在任何 `task_started` 前失败，应将该 seed 退回共享队列；只要仍有未开始任务，每 2 秒重探、最多 30 秒，恢复后 Mac 重新领取仍在共享队列的任务。恢复窗口结束或队列耗尽后，Windows 才对仍缺失项兜底一次。若空闲主机的预测工作窗口归零但共享队列仍有未开始任务，仍领取最短未开始任务，完成后重新估算；零预算不能让主机退出或空等。预传仍遵守窗口约束，不因此强行锁定任务。任何单端长尾和空闲尾差都保留为待查异常。

- 双机速度估算须把模型加载、初始化、上传/预传等待与有效推理时间分开。首批没有有效推理耗时、但已有匹配的同模型/同主机速度档案时，启动批次墙钟不能覆盖该档案；保留档案速度，直到拿到本轮有效推理实测后再平滑更新。没有可用档案时才用批次墙钟作临时估计，并在事件与报告中保留测量口径。

时间线从当前 Resolve 项目自身的 timeline 列表按名称编号正则匹配，例如 `Timeline 23`。匹配不依赖媒体夹目录、媒体夹路径或媒体夹内是否存在同名项目；只接受唯一匹配的项目时间线，编号较长的名字（如 `Timeline 230`）不会误命中 23。

Resolve API worker 必须使用 Resolve 安装目录下配套的 `ResolvePython\ResolvePython.exe`、`ResolvePython\lib\modules` 和 `fusionscript.dll`。默认安装根目录为 `G:\DaVinci Resolve`，可通过 `RESOLVE_INSTALL_ROOT` 覆盖；每次启动前会检查三个路径。不要用系统 Python 代替 Resolve 自带解释器。

### Resolve MCP 项目名的 Unicode 核对

通过 Resolve MCP `run_script` 加载含中文名称的项目时，不要把未转义的中文项目名直接拼进 Python 脚本字符串。本次 `2026-03-04项目` 加载失败，是因为我传入的脚本字符串在 Python 侧变成了错误码点；项目列表中的名称、项目库路径和数据库均正常。改用 `\u9879\u76ee` 转义后，Python 收到的码点与 Resolve 项目列表一致，`LoadProject` 随即成功。这是我构造 MCP 脚本参数时的字符串传递错误，不是 PowerShell 或项目库故障。

遇到类似情况时，先用 `GetProjectListInCurrentFolder()` 读取项目名，再比较目标字符串的实际码点；非 ASCII 名称用 Python Unicode 转义（或等效的 ASCII 安全序列化）传入，并在加载后回读 `GetCurrentProject().GetName()`。名称不完全相同就修正参数，不要重复用同一个错误字符串重试。

每条时间线包含两条互不等待的工作线：

Timeline 编号 SOP 的 ASR wrapper 只负责识别、完整性校验和生成来源级提示词；它跳过内嵌的 Biliup V3 命名上下文 MCP 请求。Timeline GPT lane 再从已完成 ASR 检查点单独构建并核验 V3 提示词，因此命名上下文 MCP 超时只能续跑 GPT/命名阶段，不能被当作 ASR 失败。该 MCP 阶段连续失败时把退避计数和下次重试时间写入运行目录，从 15 秒递增至 300 秒封顶；恢复后继续使用原 ASR、提示词和发布回执。独立运行 `run_comment_timestamp_precheck.bat` 时仍默认启用 V3。

Biliup MCP 端口发现必须在 `server/discover` 后调用只读 `get_app_status`，只有桌面前端真实返回版本状态才算该端可用；发现端点仍响应但 UI 通道超时的实例要跳过并继续扫描 8765–8780。已缓存端口的工具调用发生传输超时后丢弃缓存，让下一次调用重新发现；绝不自动重放超时的写调用，先读取原稿件/队列回执确认状态。账号读取或导入预检明确返回“本机 8765–8780 没有 Biliup MCP”时，协调器检查 MCP 发现结果与 `biliup-app.exe` 进程。只有 MCP 不可发现且应用进程也不存在时，才启动已安装的 `E:\biliup-app\biliup-app.exe`（或 `BILIUP_APP_EXE` 指定路径），最多等待 20 秒确认 MCP 端口就绪，再重试原来的只读账号读取或尚未派发的导入预检。若应用进程已存在但 MCP 尚未就绪，不得再开第二个实例；记录状态并让对应 lane 按原检查点继续有限间隔重试。不能因 MCP 暂时不可用而重复发送已经派发、状态不明的导入；先按现有流程做实时稿件与队列回读。启动状态写入运行目录的 `biliup_mcp_app_recovery.json` 和 `logs/biliup_mcp_app_recovery.jsonl`。自动启动只恢复本地应用服务，不触发验证码、上传控制、投稿或自动投稿设置。

1. **Resolve → Biliup 上传队列**：Resolve 导出同名 ALE/EDL；若本次运行目录已有导出，只有在新鲜回读的 Resolve 时间线编号、名称、项目和唯一 ID 与原回执一致，且 ALE/EDL 文件、解析出的来源事件清单及文件大小均匹配时才复用，不重新导出。缺少回执或身份/事件不一致时停止并保留现有文件，不覆盖。核对 4500 预设、Individual Clips、输出路径和来源后，为每条时间线只建立一个完整时间线渲染任务。`TargetDir` 设为 `E:\clip\a\%{Source Name}`，Resolve 按每个片段的 Source Name 展开到对应来源名称文件夹；保留预设的 Source Name 文件名及 `V1-` 编号。若所有来源目录已存在完整 V1 成片，先逐项核对 ALE/EDL 事件数、文件名、非空状态和 ffprobe；全数有效则记录复用回执，不覆盖或重复渲染，并注明本轮没有新的渲染耗时。FFmpeg 完整音视频解码只在 Resolve 崩溃/失败后从检查点续跑时，对续跑开始时已存在的输出逐项核验一次；普通渲染验收与普通成片复用不做完整解码。只有部分目录有成片或核验失败时才停止渲染线。输出稳定后，先依据 ALE/EDL 删除时长不超过 15 秒的对应成片，再按来源编号和模板路由导入其余有效片段。每个来源都要回读稿件、模板、分 P 数和队列文件；全部有效片段均有完整回执时，这条线完成。终态不要求文件传输完成，也不要求投稿。
2. **自动语音识别 → 私库提示词 → 网页 GPT**：ALE/EDL 写好后立即启动音频优先识别，不等待 Resolve 视频切片。时长不超过 15 秒的事件不进入识别清单，也不进入提示词。命名日期和来源资料使用运行清单与 `G:\VTUBER` 原始来源资料；`E:\clip\a` 仅属于 Resolve 成片和 Biliup 导入。`G:\VTUBER` 中原始文件名的 `[YYYY-MM-DD][video_id]` 日期是来源日期；上层日期目录可能是归档日期，不能因两者不同就触发最后兜底。只有正常清单或来源文件映射确有代码错误时，才按完整视频 ID 回查，并将错误与修复记录到运行日志。低质量分类是启发式证据：保留原 ASR 正文，不把标签当作“无法使用”；续跑只把没有带时间戳正文的切片视为缺失，质量标签不能触发重识别。当前默认 Whisper-JA 760M 使用固定 revision，Windows/CUDA 与 Mac/MPS 输出原生分段时间戳；Cohere-ASR-JA 保留为显式兼容路径，逐曲转录不输出原生歌词时间戳，使用整曲单 cue。已有可用正文按相同输入/模型/解码指纹复用；质量标签不能触发重识别。Windows/CUDA Whisper-JA 单曲预算使用同进程成功首轮 RTF 与校准 RTF 中较慢者，截止为 `max(15 秒, 预计推理秒数 × 3)`，避免一个异常快样本把长歌曲预算压回 15 秒；只有真实超时才立即重试同一首一次，普通错误、低质量标签、短/空文本或缺少原生时间戳均不触发超时重试。Mac MPS Cohere 单曲超时按同 revision 先前成功首轮样本的加权 RTF 估算，截止为 `max(15 秒, 预计推理秒数 × 2)`；无本轮历史时使用同 revision 的 31 首 MPS 配对基准。仅真实超时重试同一首一次，第二次超时记单首失败并继续；每首回执记录预算、两次尝试、重试数及重载耗时。MOSS 单曲超时按同一运行时此前成功样本的加权 RTF 计算，截止为当前音频预计推理时间的 2 倍；冷启动默认上限 300 秒。只有实际超时才允许同一切片再试一次，第二次超时记录终态并继续批次；已有文本/SRT、弱质量标签或缺时间戳本身不触发这类重试。ASR 包装进程与父级批次协调器不设自动尝试次数上限；启动失败、崩溃、总超时和无正文结果都会从同一运行目录持续恢复，只补缺少可用 SRT 的输入并复用已完成结果。检查点失败、超时或无正文后立即从同一检查点续跑，不设尝试次数上限或退避。ASR lane 只有在完整性校验通过的终态回执到达后才算完成，失败或跳过不能作为完成，也不能据此启动 GPT。Whisper large-v3 不进入自动补录，也不阻塞提示词或 GPT。识别完成后生成、发布并发送第三版提示资料 `网页版GPT大搜歌提示词_V3.md`。每个来源都必须带真实原标题、实际路由选中的 APP 模板和完整标题骨架，并在同一 Markdown 末尾生成对应的 V3 标题与完整分 P 名称。稿件当前是否打开、是否已有稿件链接、当前分 P 数是否可读，都不能删掉该来源的命名结果；`part_titles` 以已核实主歌单行为准。发布前重建提示词并核对每个来源各有完整上下文，不能复用旧版 V2 或不完整的历史提示词。合并 V3 已包含各来源提示词正文；发布 GPT 输入时这些来源级小提示词只作完整性校验，不再单独发布或重复发送。私库只发送合并 V3 与可用的合并评论 JSON，通常为两条链接；缺失或无效评论只记警告，提示词仍可发布并发送。提交请求收到真实 2xx 响应且桥回执为 `submitted` 时，GPT 发送线完成；这不是歌单答案完成状态。收到 GPT 附件后，按本项目的核歌流程与 Luna 结果核对，再进入批量标题与投稿。

V3 标题翻译只把原标题中的直播主题正文写入 `translated_title`。`歌枠`、`歌回`、`Karaoke`、`Singing Stream` 等若仅作为独立前缀、后缀、括号标签或 hashtag 出现，是直播类型元数据，必须剔除，不要在标题骨架之外重复保留；合并子提示词中的旧规则不能覆盖此要求。主题/氛围正文照常翻译（例如 `まったり朝の歌配信` → `悠闲的早晨歌唱直播`），具体活动名/企划名保留。

V3 报告发布前按输入顺序核对每个来源的 `video_id`、`original_title`、`app_template` 与 `resolved_title_skeleton`；模板文本按生成时相同的首尾空白标准化规则比较。多时间线批次按实际提交方式验收：父批次合并提交时，检查父级清单、来源顺序、全部必需字段及父级 `submitted` 回执；子时间线分别提交时，逐条检查子提示词、上下文与本轮 `submitted` 回执，不能用一个子回执代替其他子时间线。报告只检查本轮实际使用的提交路径，不把未创建的父级合并提示词或回执报成缺失。

Biliup 标题路由必须保持两套独立设置：命中合集但没有来源专属模板时，使用“命中合集但无专属模板”的标题与 AI 标题设置；没有命中合集时，使用独立配置的万能导入兜底标题与 AI 标题设置。给未命中合集的稿件分配兜底合集/小节只改变合集归属，不能把它变成命中合集路由；不得用“群友推荐”代替无合集兜底。

Biliup 导入回执中的实际合集/分区 ID 优先从 `run_universal_import` 返回的活动会话 `sessions[].fields.season_id` / `section_id` 读取，并兼容 camelCase；不能只读会话摘要的 `seasonId` / `sectionId`，因为该层可能不包含路由字段。回执顶层 ID 必须反映实际会话字段；路由预览只作为预期值，不可用它填补缺失的实际回读。

两条线分别记录开始、检查点、耗时和终态。任何一条线完成都不等待另一条线；整条运行在两条线都达到各自终态后才汇总为完成。时间线生产 SOP 不进行同源投稿核验，不以该核验阻断渲染、导入或发送。

## 飞书通知

- Mac ASR 只推送每条时间线一次最终远端清理结果；分配、进度、质量检查和中间清理事件留在控制台与运行日志。ASR 最终异常中断由 wrapper 通知。`mac_asr_cleanup_notice.json` 用于跨自动恢复去重。
- 网页 GPT 在 `chatgpt_send_receipt.json` 持久化 `submitted` 后发送一次中文成功通知，含提交任务、HTTP 证据、链接数和提示词路径。`gpt_submission_notice.json` 记录通知尝试与结果；通知失败不改变 GPT 提交状态，恢复流程可补发通知但不会重复提交提示词。

提示词只写入两个固定位置：合并后的本地第三版提示词位于 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>\网页版GPT大搜歌提示词_V3.md`；私库副本位于仓库 `published_prompts\<YYYY-MM-DD>\<run-id>\`。ASR 产生的来源级提示词保留在对应 run 的 `asr_work` 子目录。运行回执同时记录本地文件路径和私库目标路径；不得把提示词放到临时桌面、随机目录或其他未约定位置。

流程不修改稿件已有的自动投稿开关；Biliup 会话继续沿用用户设置，开启时应用可能在上传完成后自动投稿。该 SOP 不直接调用投稿接口，并会在回执中区分会话设置与实际投稿状态。Biliup 线的终态是所有成片已出现在上传队列；后续文件传输、GPT 回答和投稿状态都不延长这条线。

## 日志与计时

- T0 是按钮启动编排脚本的时刻；timeline_sop_state.json 保存每条工作线的状态、起始和结束时间、已用秒数、预期检查点和下一步。
- timeline_sop_events.jsonl 为追加式阶段日志；Resolve 单独写 resolve_render_state.json、resolve_export_ready.json 和 timeline_sources.json。
- 所有必需工作线都到达定义终态后，在运行目录生成 `timeline_sop_timing_report.md`；partial/failed 运行不得生成或宣称完整报告。报告逐项列出 T0→终态墙钟、台账累计时间、各 lane 阶段回执窗口与首次开始→终态的生命周期跨度、Resolve 渲染时间、ASR 工作流与分布式协调器时间、Windows/CUDA 和 Mac/MPS 主机墙钟、分配任务数与素材时长、实测速度、批次/任务耗时、可得的推理/加载/上传/预传/清理耗时、队列余量、重试/超时和端间完成尾差。Resolve 渲染窗口以实际 render_started_at→render_finished_at 为准；Biliup 导入窗口以第一条派发→全部来源队列回读/分组确认时间为准。另列的 lane 生命周期跨度从首次 started_at 到终态回执，包含排队、依赖和恢复等待，不能当作工具运行时间。不同口径分别标注；持久 elapsed_seconds 与时间戳跨度不一致时列出差值，回执缺失时写“未测得”，不从聊天记录补数。任何可测端间尾差或明显单任务长尾均作为待查信号，不能直接写成正常。
- Windows/CUDA worker 将逐任务有效推理、模型加载、启动与单曲墙钟回传给共享调度器；批次事件和 `distributed_asr_run.json` 分别累计这些计时。计时报告若结构化主机回执缺少字段，再从本运行 `logs/asr_wrapper_console.log` 汇总 `ASR_MODEL_READY` 与 `ASR_ADAPTIVE_RESULT`；只统计配置的 Whisper-JA 760M CUDA 记录，分别保留模型加载、启动和带 `inference_seconds` 的累计值。其他模型/设备不混入，结构化回执已有值时优先使用；原始日志保留为可追溯证据。
- 同模型/主机吞吐档案优先保存由有效推理耗时得出的音频秒/推理秒，并同时保留本轮墙钟速率与 setup 开销。setup-only 批次可以写入本轮诊断，但不得覆盖仍有效的同模型档案；已有档案保持到本轮拿到推理实测，再按 EWMA 平滑更新。只有不存在可用档案时，才以批次墙钟作临时估算并标记口径。
- 短推理样本按有效推理秒数占最小工作窗口的比例降低 EWMA 权重，避免少量短片抬高速度估计并让慢端一次领取过多工作。
- 双端接近同时可领取末批时，先比较单端处理余下全部任务与对端处理最短一项的预计完成时间。一端能在单批上限内更早完成全部未开始任务时，直接领取整批。其他情况下，预测领取窗口归零的空闲端仍立即领取最短的一项，再按最新实测速率、准备时间和队列余量重估。记录两端 ETA 与分配依据。已领取的任务保留原分配，预传仍遵守上文的对端完成窗口。
- `timeline_sop_state.json` 顶层与 workflow lane 的 `finished_at` 必须表示所有必需 lane 到达终态的时间；GPT 的 `submitted_at` 只表示网页提交时刻，保留在 GPT 回执中，不能覆盖 SOP 终态时间或 workflow 耗时。
- 计时数据入口：`scripts/timeline_number_sop.py` 的 `RunLedger.record`、`_write_timing_report`、`_finish_run` 与 `inspect_timeline_run`；双机 ASR 事件由 `app/transcribe/distributed.py` 的 `emit_progress` 写入 manifest 同目录 `distributed_asr_events.jsonl`。后续若改报告字段或口径，沿这些入口改实现，并同步更新本节与[续跑指南](timeline-sop-continuation.md)；不要另找无关文档存放 SOP 规则。
- 批次的 `batch_manifest.json` 记录每条时间线的执行顺序、独立运行目录、退出码和终态；续跑独立工作线后会按子运行台账同步父批次，并在运行目录写 `batch_manifest_sync_receipt.json`，保留状态变化历史。每条运行均须在退出前将所有工作线写成终态，不把已退出的流程留作“运行中”。
- 识别 wrapper 的日志、Resolve worker 控制台和编排状态都落在 G 盘运行目录。
- 编排控制台逐阶段显示带时间戳的工作线状态；Resolve API worker 的异常写入 `resolve_render_state.json` 和控制台日志。未处理的编排异常保存完整堆栈到 `timeline_sop_failure.log`，并将受影响工作线写成失败或结果不明；进程退出后不得伪报仍在运行。
- 从一次无副作用的启动失败恢复时，可传入 `--original-t0` 和 `--continued-from`；恢复运行保留首次启动时间和累计时长，并将失败尝试编号写入清单。
- 若 ASR→GPT 线已完成或结果不明，不得把它改写成仍在发送；真实提交回执和不确定状态分别保存。只有明确证明此前未提交的状态（`not_sent`、`failed_before_send` 或 `rejected_by_server`）才允许重新发送。已有任务编号但状态不明时，只读取该任务编号的桥回执并保留 `logs/gpt_reconciliation.jsonl`；没有可核对任务编号时保持未完成，不能创建替代提交。跨阶段续跑先用 `py -3.11 scripts/timeline_number_sop.py --inspect-run "<run-root>"` 读取收据和日志索引；操作步骤见 [时间线 SOP 续跑指南](timeline-sop-continuation.md)。
- 每个来源导入在 MCP 调用前持久化来源、目标模板、文件名和现有会话快照。若调用或应用重启导致回执缺失，先用新连接读取 Biliup 会话、稿件分P和上传队列，按来源 URL/文件名、模板及预期数量核对实际结果；匹配到完整稿件后只补齐缺失队列任务，匹配到部分稿件时只向该会话补入确认缺少的文件。只有连续至少 3 次成功的实时读取、累计至少 20 秒都证明稿件与队列均无本次文件，才允许一次受限重试。Biliup 暂时不可读时保留 `reconciling` 状态，并把每来源的重试时间写入导入回执，以 15、30、60、120、240、300 秒退避；导入请求已开始但结果不明时后续只做读回，绝不因退避到期而重放导入。MCP 单次客户端截止为 60 秒，以容纳应用端最多 45 秒工具截止，同时避免客户端继续等待 150 秒。不得仅凭旧回执把可查询结果称为“不确定”，也不得因读回暂时失败而重放导入。这是单次导入请求的结果追踪，不是生产 SOP 的同源投稿核验。
- 同一时间线 12 小时内只能有一个活动入口锁。Resolve 渲染观察上限为 12 小时；超时只记录状态，不取消 Resolve 中的作业。

## 网页歌单附件与时间码

主流程以 `submitted` 结束 GPT 发送计时并释放提交锁。请保留原标签，默认下载目录使用 `D:\Download`。桥的 `/health` 应报告 `songlist_download=true` 和在线扩展 1.6.1 或更新版本。扩展按时间线编号和私库链接中的完整运行编号核对原会话，等生成结束后点击唯一的 `songlist_vtuber_group01_merged.md` 文件卡片下载按钮。点击后 75 秒未收到文件时只补点一次。单视频 ASR-only 的正文回读独立运行。

本地 `scripts/timeline_songlist_download.py` 在提交后独立检查 90 分钟内的新文件，允许浏览器添加重名后缀。按本轮 V3 上下文核对正文来源、顺序、三段文本块和唯一 V3 JSON，回读 SHA-256 后写入 `chatgpt_songlist_receipt.json`。只有 `downloaded` 表示已收到 `网页版GPT歌单_待核对.md`。不覆盖现有文件，不替代歌曲、时间或分 P 审核。缺附件、冲突或超时均不触发再次发送。

每轮保留 ALE/EDL 和 `asr_work/<来源>/_lyrics_compare/srt/`。SRT 是切片内的相对时间，原片时间仍由 ALE/EDL 提供。默认编号流程将带时间码的转写另存为本地文本缓存，不复制音频。新运行在分配任务前按来源 ID、WAV 的 SHA-256、模型 revision 和解码配置指纹匹配。缓存损坏或不匹配时按原流程识别，已有本轮 SRT 不被缓存覆盖。`asr_work/distributed_asr_run.json` 中 `timeline_srt_cache.restored` 为跨运行恢复数，`resumed_count` 包含本轮及跨运行复用。

## 网页 GPT 桥

该流程使用绑定在 `127.0.0.1:18765` 的本机回环桥和默认浏览器扩展，不启动独立浏览器进程。编排器先向桥发送明确的后台标签准备请求；扩展收到这个请求后创建非活动 ChatGPT 标签，并报告扩展版本、标签创建时间。页面脚本发现空白输入框后回报 `page_ready`。编排器收到页面就绪回执后才发布私库提示词并入队；提示词任务携带同一标签请求编号，扩展将任务接到已准备的标签中，不再自行猜测或另开标签。没有 `page_ready` 就不发布私库提示词、不入队，也不记录为派发或等待发送。

每次请求的扩展版本写入 `chatgpt_tab_prepare_receipt.json`、`chatgpt_send_receipt.json` 和桥诊断事件；版本来自处理本次标签请求的扩展工作线程，不用旧的健康快照冒充当前版本。扩展未轮询、标签创建失败或 ChatGPT 输入框未就绪时，回执会记录请求编号、当前阶段、错误类别和版本（若已报告），并明确没有发送提示词。诊断不保存提示词、回答、Cookie、令牌或聊天网址。发送确认可来自页面状态，或来自 `webRequest` 对发送尝试之后的 ChatGPT 对话 POST 请求所观察到的精确 HTTP 响应；扩展只读取状态码和请求编号，不读取请求/响应正文、不阻断、不改写请求，也不自行调用 ChatGPT 接口。HTTP 2xx 且回执为 `submitted` 才是成功。只有 `not_sent`、`failed_before_send` 或 `rejected_by_server` 明确证明没有提交时，自动恢复器才重发同一提示词；状态不明时读取同一个已保存任务编号，不创建替代任务。新的 `submitted` 回执是唯一完成条件，之后停止重发。

默认浏览器配置由多条时间线共享，因此提交锁必须是跨运行目录的进程间锁，存放在 `DEFAULT_BROWSER_BRIDGE_DATA_ROOT` 指定的数据目录中；锁覆盖标签准备、提示词发布/入队及提交回执核对，避免两个运行同时操作同一默认浏览器。不能使用每个 run 私有的锁代替全局锁。

如果 `not_sent` / `failed_before_send` 带有 `tab_request_id`，只说明本次失败发生在发送前，不应每几秒重新创建 ChatGPT 标签。`composer_has_draft` 且无 job ID 时，自动恢复器立即从同一 GPT 检查点再试一次，并用本轮完整提示词替换助手自己留下的未发送草稿；不得因这个草稿等待用户清理。扩展不可用等其他发送前故障最多恢复一次，之后将 GPT lane 明确记为 failed 并停止轮询，不得让循环阻塞整批；Resolve、ASR 与 Biliup 继续独立完成。已有 job ID 或发送状态不明时只核对原 job，不重发。页面上用户自己的未发送内容仍须保留。

首次配置时，在系统默认浏览器的扩展管理页启用开发者模式，并加载本仓库目录 `scripts/chatgpt_default_browser_extension`；这一步只需做一次。扩展代码更新后，重新加载扩展，再从 `http://127.0.0.1:18765/health` 或当次回执确认实际报告的版本；不需要用桌面自动化读取扩展管理页面。默认浏览器需支持 Manifest V3 解包扩展，并登录 ChatGPT。扩展只在自己创建的后台标签页中操作；现有标签页里的草稿不会被触碰。提交可由实际用户消息出现且输入框清空确认，也可由发送尝试后对应的 ChatGPT 对话请求真实 2xx 响应确认；两者均需桥回执 `submitted`。每次尝试单独留痕，只有新的 `submitted` 回执才结束发送工作线；状态不明时只轮询同一个任务、不重发；已结束的 `unknown_or_failed` 立即记为未确认终态，其他不明状态最多核对 90 秒后将 lane 标为 `unknown` 并结束协调，保持 workflow `partial`。

桥和扩展写入同一条诊断链：扩展工作线程启动、轮询次数及任务数、扩展来源校验、标签创建、发送前检查、输入框完整内容匹配、发送点击和完成回执。发送点击前，必须确认输入框规范化后的内容与本次完整提示词一致，并确认发送按钮既未禁用也未被 `aria-disabled` 禁用；不匹配时记为 `failed_before_send`，不点击发送。诊断只保存匹配结果和两侧字符数，不保存提示词。扩展来源诊断只记录安全的形态分类，不记录完整来源字符串。桥接受规范的扩展来源；当 Vivaldi 的服务工作线程请求没有来源头时，只接受浏览器标记为 `cors` 且目标为空的请求，拒绝带网页来源、页面导航和 `no-cors` 请求。持久日志位于 `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`，本机 `http://127.0.0.1:18765/diagnostics` 可读取最近事件。日志只接受固定事件名、阶段、时间线编号、任务编号和页面状态；不会保存提示词、回答、Cookie、令牌或聊天网址。`/health` 每次实时计算并返回检查时间、最近轮询时间、最近轮询任务数和扩展版本；后台扩展状态超过 75 秒、页面状态超过 10 秒即判为过期，不把旧页面状态继续显示为在线。运行回执属于带时间戳的历史记录，不作为当前浏览器状态缓存。扩展的后台控制台也会输出同样的阶段名和错误类别，供定位扩展到桥的连接失败。

旧的 `scripts/setup_chatgpt_web2api.ps1` 和 `scripts/start_chatgpt_web2api.ps1` 入口现已停用，只返回说明且不修改配置、不启动服务或浏览器。GitHub 写入继续走仓库现有的私库发布器，不另存 GitHub 凭据。

需要单独运行“只给 ASR 文本与时间码时，网页 GPT 能否识别歌曲并推断起止点”时，使用 `scripts/asr_only_gpt_timestamp.py <BV号>` 或双击 `run_asr_only_gpt_timestamp.bat`；完整运行与恢复说明见[ASR-only GPT 时间戳流程](asr-only-gpt-timestamp-test.md)。该流程在本地回收本轮新会话回答，并将确定项归档到私库；只有 ASR-only job 显式请求时才回读答案。它不进入本节的 Resolve/Biliup/V3 生产工作线，常规 Timeline SOP 仍以新的 `submitted` 回执为 GPT 线终态，不等待回答。

可在 `config/timeline_sop.local.json` 写入 ChatGPT Project ID，让扩展在后台标签页切换到指定项目；该文件已加入 Git 忽略列表。无 Project ID 时会在后台标签页中新建会话。

桥不可用时识别、Resolve 渲染和 Biliup 导入仍继续；GPT 线只记为失败或不确定，不影响 Resolve→Biliup 线。桥的 `queued`、`offered`、`accepted`、`submitting` 都不是完成；只有 `submitted` 才是发送终态。

## 安装和校验

按钮的可编辑模板位于 `dopus_user_commands/时间线编号SOP.ouc`，入口为 `run_timeline_number_sop.bat`。DOpus 工具栏属于用户配置；修复或更新工作流时只改现有按钮调用的 UserCommand 和后端脚本，不创建工具栏、不新增、移动或重排按钮，也不覆盖 `Buttons/*.dop`。只有用户明确要求调整工具栏时，才使用 `scripts/install_timeline_sop_dopus.ps1`；执行前必须取得并逐项核对用户当时的基线。用 `scripts/validate_dopus_workflow.py` 校验工具栏、仓库与已安装 OUC、BAT 编号传递及脚本入口一致。

## 回执文件

- run_manifest.json：运行编号、时间线编号、运行目录和手动投稿约束。
- resolve_export_ready.json、resolve_render_state.json：ALE/EDL 导出和渲染队列回读。
- asr_log_receipt.json：识别 wrapper 的持久日志路径。
- source_import_plan.json、biliup_imports/<video_id>.json：来源片数与万能导入结果。
- biliup_v3_context.json：实际 APP 模板命名上下文。
- github_publish_receipt.json、chatgpt_tab_prepare_receipt.json、chatgpt_send_receipt.json：私库推送、后台标签创建/页面就绪和网页版 GPT 消息提交证据；回执包含处理本次请求的扩展版本，不保存提示词、回答或 Cookie，也不等待 GPT 答案。

正式歌单文件名为 E:\clip\歌单_[YYYY-MM-DD][Timeline N]_VTuber.md；若已存在则增加时分秒后缀，不覆盖已有文件。
