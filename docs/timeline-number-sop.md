# Timeline 编号 SOP 按钮

## 入口和交付边界

DOpus 工具栏按钮“时间线编号SOP”只询问一个 1–999 的时间线编号，例如 18。它依次使用当前 Resolve 项目中名称精确为 Timeline 18 的时间线，并把运行台账、进度事件、ALE/EDL、GPT 回答和每项回执写入 G:\codex-work\_timeline_sop_runs\<run-id>。

工作线并行运行：

1. Resolve 导出同名 ALE/EDL，核对 4500 预设、Individual Clips、输出路径和首段来源，再启动渲染。
2. ALE/EDL 写好后立即启动现有全量音频优先识别 wrapper；初次识别不提前发布缺少最终 Biliup 上下文的提示词。
3. 读取当前唯一未过期账号的 V3 上下文；每个来源视频文件夹达到 EDL 预期片数、文件非空且连续稳定后，调用现有万能导入路由，创建稿件草稿并按应用现有设置加入上传队列。
4. 识别结束后用最终 V3 上下文重新合并提示词，调用既有私库发布器提交提示词和对应评论 JSON，再将全部 raw 链接一次性发到本机网页版 GPT 桥。
5. 保存 GPT 完整回答到运行目录和 E:\clip。所有来源导入成功且回答包含可匹配的完整 V3 JSON 时，调用 Biliup apply_batch_title_markdown 更新本地草稿。

流程不调用 Luna，不调用 set_session_auto_submit、submit_session 或其他投稿接口。投稿由用户检查并手动点击。上传队列任务创建、上传完成、GPT 回答可取回、歌单应用和用户投稿是不同状态；运行台账分别记录它们。

## 日志与计时

- T0 是按钮启动编排脚本的时刻；timeline_sop_state.json 保存每条工作线的状态、起始和结束时间、已用秒数、预期检查点和下一步。
- timeline_sop_events.jsonl 为追加式阶段日志；Resolve 单独写 resolve_render_state.json、resolve_export_ready.json 和 timeline_sources.json。
- 识别 wrapper 的日志、Resolve worker 控制台和编排状态都落在 G 盘运行目录。
- 每个来源导入在 MCP 调用前写 dispatching 回执。若请求超时或响应不明确，不自动重试，避免重复创建稿件；该来源标记为不确定并继续其他来源。
- 同一时间线 12 小时内只能有一个活动入口锁。Resolve 渲染观察上限为 12 小时；超时只记录状态，不取消 Resolve 中的作业。

## 网页 GPT 桥

没有找到一个开箱即用的 Resolve、ASR、私库发布、网页 GPT 和 Biliup 全流程项目。接近的开源项目有 [floflo11/autowebprompt](https://github.com/floflo11/autowebprompt)，可用真实浏览器发送提示、上传本地文件和下载产物；[ToaruPen/Cavendish](https://github.com/ToaruPen/Cavendish) 支持同步等待、附件、ChatGPT 项目和 GitHub 仓库上下文；[Octo-Lex/ChatGPT-Web2API](https://github.com/Octo-Lex/ChatGPT-Web2API) 提供本机兼容接口，当前版本可收发文字但没有文件上传。它们都不包含 Resolve 渲染、现有 ASR、Biliup 路由和投稿边界，因此按钮继续复用本仓库已有 Git 发布器与 Biliup MCP，并由本机 ChatGPT-Web2API 发送已发布的 raw 链接。GitHub 写入继续走仓库现有的 Git 提交和推送流程，不另存 GitHub 凭据。

该桥通过 Chrome DevTools Protocol 控制本地 Chrome；上游标注 MIT 许可证。DOpus/编排进程只连 127.0.0.1:8080，不开放到局域网，不向 GPT 桥传入 GitHub 或 Biliup 凭据。私库 raw 链接仅作为 GPT 消息的内容发送；为确认模型实际读到了私有提示词，发布前会在合并提示词末尾写入一次性随机校验串，用户消息只要求回传校验行而不包含校验串。缺少精确校验行时只保存原始答复，不写正式歌单，也不应用 Biliup 标题草稿。

先运行 scripts/setup_chatgpt_web2api.ps1 安装到 G 盘，再运行 scripts/start_chatgpt_web2api.ps1。首次使用需要在桥的专用 Chrome 配置中由用户登录 ChatGPT；登录状态保存在 G:\codex-work\chatgpt-web2api-data\chrome-profile。可在 config/timeline_sop.local.json 写入 ChatGPT Project ID，让网页版 GPT 使用指定项目；该文件已加入 Git 忽略列表。无 Project ID 时桥会创建普通新会话，私链读取校验仍会阻止不可读链接生成正式歌单。

桥不可用时识别、Resolve 渲染和 Biliup 导入仍继续；私库发送状态会如实标记失败或不确定，不会自动重复发送。HTTP 成功本身不证明私库内容可读；一次性校验串与完整歌单、匹配的 V3 数据同时通过后，才允许写入正式歌单和更新本地稿件草稿。

## 安装和校验

按钮的可编辑模板位于 dopus_user_commands/时间线编号SOP.ouc，入口为 run_timeline_number_sop.bat。运行 scripts/install_timeline_sop_dopus.ps1 时必须用 `-ToolbarPath` 指定用户选定的一个现有 DOpus 工具栏；存在多个候选工具栏时不会猜选，也不会创建新工具栏。安装器只向该工具栏追加同名按钮，保留其他按钮，并在其他候选工具栏已有同名按钮时停止，防止重复入口。修改前原文件会备份到 G:\codex-work\_timeline_sop_backups。用 scripts/validate_dopus_workflow.py 校验活动工具栏、仓库与已安装 OUC、BAT 编号传递及脚本入口一致。

## 回执文件

- run_manifest.json：运行编号、时间线编号、运行目录和手动投稿约束。
- resolve_export_ready.json、resolve_render_state.json：ALE/EDL 导出和渲染队列回读。
- asr_log_receipt.json：识别 wrapper 的持久日志路径。
- source_import_plan.json、biliup_imports/<video_id>.json：来源片数与万能导入结果。
- biliup_v3_context.json：实际 APP 模板命名上下文。
- github_publish_receipt.json、chatgpt_send_receipt.json：私库推送和网页版 GPT 发送/答复证据。
- biliup_draft_apply_receipt.json：GPT 歌单应用到本地稿件草稿的 MCP 回执。

正式歌单文件名为 E:\clip\歌单_[YYYY-MM-DD][Timeline N]_VTuber.md；若已存在则增加时分秒后缀，不覆盖已有文件。
