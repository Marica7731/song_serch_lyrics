# Timeline 编号 SOP 按钮

## 入口和交付边界

DOpus 工具栏按钮“时间线编号SOP”接受单个 1–999 编号、闭区间或编号列表，例如 `23`、`18-21`、`22,23`。编号按输入顺序逐条执行；Resolve 资源按顺序使用，单条运行失败会留存失败回执并继续后面的编号。每个编号有独立运行台账、日志、来源清单和提示词；批次汇总写入 `G:\codex-work\_timeline_sop_runs\_batches\<batch-id>\batch_manifest.json`，单条运行产物写入 `G:\codex-work\_timeline_sop_runs\<run-id>`。

时间线从当前 Resolve 项目自身的 timeline 列表按名称编号正则匹配，例如 `Timeline 23`。匹配不依赖媒体夹目录、媒体夹路径或媒体夹内是否存在同名项目；只接受唯一匹配的项目时间线，编号较长的名字（如 `Timeline 230`）不会误命中 23。

Resolve API worker 必须使用 Resolve 安装目录下配套的 `ResolvePython\ResolvePython.exe`、`ResolvePython\lib\modules` 和 `fusionscript.dll`。默认安装根目录为 `G:\DaVinci Resolve`，可通过 `RESOLVE_INSTALL_ROOT` 覆盖；每次启动前会检查三个路径。不要用系统 Python 代替 Resolve 自带解释器。

每条时间线包含两条互不等待的工作线：

1. **Resolve → Biliup 上传队列**：Resolve 导出同名 ALE/EDL，核对 4500 预设、Individual Clips、输出路径和首段来源后启动渲染。所有预期成片都稳定存在后，按来源编号和模板路由导入 Biliup；当所有成片都能在对应 Biliup 上传队列中回读到时，这条线完成。终态不要求文件传输完成，也不要求投稿。
2. **ASR → 私库提示词 → 网页 GPT**：ALE/EDL 写好后立即启动全量音频优先识别，不等待 Resolve 视频切片。ASR 完成后，将各来源提示词合并到运行目录，按既定私库路径发布，再把私有 raw 链接交给默认浏览器中的 ChatGPT 扩展发送。页面出现新用户消息、输入框清空且桥回执为 `submitted` 时，这条线完成；不等待 GPT 回答，也不依赖 Biliup 导入。

两条线分别记录开始、检查点、耗时和终态。任何一条线完成都不等待另一条线；整条运行在两条线都达到各自终态后才汇总为完成。时间线生产 SOP 不进行同源投稿核验，不以该核验阻断渲染、导入或发送。

提示词只写入两个固定位置：合并后的本地提示词位于 `G:\codex-work\_timeline_sop_runs\<run-id>\网页版GPT大搜歌提示词.md`；私库副本位于仓库 `published_prompts\<YYYY-MM-DD>\<run-id>\`。ASR 产生的来源级提示词保留在各自来源目录。运行回执同时记录本地文件路径和私库目标路径；不得把提示词放到临时桌面、随机目录或其他未约定位置。

流程不调用 Luna，不调用 set_session_auto_submit、submit_session 或其他投稿接口。投稿由用户检查并手动点击。Biliup 线的终态是所有成片已出现在上传队列；后续文件传输、GPT 回答和投稿状态都不延长这条线。

## 日志与计时

- T0 是按钮启动编排脚本的时刻；timeline_sop_state.json 保存每条工作线的状态、起始和结束时间、已用秒数、预期检查点和下一步。
- timeline_sop_events.jsonl 为追加式阶段日志；Resolve 单独写 resolve_render_state.json、resolve_export_ready.json 和 timeline_sources.json。
- 批次的 `batch_manifest.json` 记录每条时间线的执行顺序、独立运行目录、退出码和终态；每条运行均须在退出前将所有工作线写成终态，不把已退出的流程留作“运行中”。
- 识别 wrapper 的日志、Resolve worker 控制台和编排状态都落在 G 盘运行目录。
- 编排控制台逐阶段显示带时间戳的工作线状态；Resolve API worker 的异常写入 `resolve_render_state.json` 和控制台日志。未处理的编排异常保存完整堆栈到 `timeline_sop_failure.log`，并将受影响工作线写成失败或结果不明；进程退出后不得伪报仍在运行。
- 从一次无副作用的启动失败恢复时，可传入 `--original-t0` 和 `--continued-from`；恢复运行保留首次启动时间和累计时长，并将失败尝试编号写入清单。
- 若 ASR→GPT 线已完成或结果不明，不得把它改写成仍在发送；真实提交回执和不确定状态分别保存。仅在有回执证明消息尚未提交时，才可对该线做恢复操作。
- 每个来源导入在 MCP 调用前写 dispatching 回执。若请求超时或响应不明确，不自动重试创建同一稿件；该来源标记为不确定并继续其他来源。这是单次导入请求的结果追踪，不是生产 SOP 的同源投稿核验。
- 同一时间线 12 小时内只能有一个活动入口锁。Resolve 渲染观察上限为 12 小时；超时只记录状态，不取消 Resolve 中的作业。

## 网页 GPT 桥

该流程没有使用独立的 ChatGPT Web2API 服务。按钮启动的只是绑定在 127.0.0.1:18765 的本机回环转发服务。正确顺序是：桥健康并确认当前版本的扩展工作线程在线；在发布私库提示词前完成扩展预检；发布后将提示词任务入队；扩展后台轮询取得任务，创建非活动 ChatGPT 标签，并在标签创建后向桥确认；页面脚本认领任务、提交用户消息并回报确认。不能在入队前等待 GPT 标签页就绪，因为该标签页由扩展取得的任务触发创建。桥不要求页面预先打开，但会在私库发布和任务入队前验证扩展版本和最近心跳；扩展未就绪时直接记为“未发送”，不发布提示词、不创建队列任务、不等待页面。没有后台标签时，先查桥诊断中的 `extension_pending_polled`、`background_tab_created`、`job_offered` 或 `extension_pending_rejected`：没有后台标签创建确认，就表示页面脚本没有被调用、没有发送。不得把“工作线程启动”“任务入队”或“扩展领取任务”记成“标签已创建”或“已派发”。流程不启动新的浏览器进程，不读取 Cookie 或令牌，也不把提示词内容写入桥日志。GPT 线只确认浏览器确实提交了用户消息，不读取或等待回答。

首次配置时，在系统默认浏览器的扩展管理页启用开发者模式，并加载本仓库目录 `scripts/chatgpt_default_browser_extension`；这一步只需做一次。每次代码更新后，在扩展管理页重新加载该扩展，让浏览器工作线程使用当前目录里的新版本。默认浏览器需支持 Manifest V3 解包扩展，并登录 ChatGPT。扩展只在自己创建的后台标签页中操作；现有标签页里的草稿不会被触碰。每条任务只在实际用户消息出现并确认输入框清空后回报提交成功。发送前失败和发送后结果不明分别记账，不自动重发。

桥和扩展写入同一条诊断链：扩展工作线程启动、轮询次数及任务数、扩展来源校验、标签创建、发送前检查、发送点击和完成回执。扩展来源诊断只记录安全的形态分类，不记录完整来源字符串。桥接受规范的扩展来源；当 Vivaldi 的服务工作线程请求没有来源头时，只接受浏览器标记为 `cors` 且目标为空的请求，拒绝带网页来源、页面导航和 `no-cors` 请求。持久日志位于 `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`，本机 `http://127.0.0.1:18765/diagnostics` 可读取最近事件。日志只接受固定事件名、阶段、时间线编号、任务编号和页面状态；不会保存提示词、回答、Cookie、令牌或聊天网址。`/health` 每次实时计算并返回检查时间、最近轮询时间、最近轮询任务数和扩展版本；后台扩展状态超过 75 秒、页面状态超过 10 秒即判为过期，不把旧页面状态继续显示为在线。运行回执属于带时间戳的历史记录，不作为当前浏览器状态缓存。扩展的后台控制台也会输出同样的阶段名和错误类别，供定位扩展到桥的连接失败。

旧的 `scripts/setup_chatgpt_web2api.ps1` 和 `scripts/start_chatgpt_web2api.ps1` 入口现已停用，只返回说明且不修改配置、不启动服务或浏览器。GitHub 写入继续走仓库现有的私库发布器，不另存 GitHub 凭据。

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
- github_publish_receipt.json、chatgpt_send_receipt.json：私库推送和网页版 GPT 消息提交证据；发送回执记录桥健康检查时间，不保存一份可能被误认为实时状态的浏览器状态快照，也不等待 GPT 答案。

正式歌单文件名为 E:\clip\歌单_[YYYY-MM-DD][Timeline N]_VTuber.md；若已存在则增加时分秒后缀，不覆盖已有文件。
