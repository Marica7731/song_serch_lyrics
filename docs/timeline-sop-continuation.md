# 时间线 SOP 续跑指南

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

- `resolve_render_state.json` 显示渲染完成时，不再启动渲染。
- 恢复时若协调器把 Resolve 标成失败，但保存的 Resolve 作业回执是 `Complete / 100%`，必须按原时间线事件清单复核全部预期成片并逐个通过 ffprobe；通过后写入 `logs/resolve_output_reconciliation.json`、恢复完成状态并复用已有成片，不得再排渲染作业。复核失败时保留原错误及每个缺失/损坏事件的明细，再只恢复真正缺少的工作。
- 运行中的批次遇到 Resolve 进程退出，立即发送一次“达芬奇异常退出，自动恢复中”事件通知并记录 `logs/resolve_exit_notice.json`；该通知说明正在恢复，不代表工作流已完成或停止。
- `short_clip_cleanup/<video_id>.json` 显示 `completed` 时，按回执确认短片段成片已删除；低于 15 秒的事件不得进入识别结果、提示词或导入队列。同来源其他有效片段必须继续导入。
- `biliup_imports/<video_id>.json` 显示 `completed` 且会话和队列实时回读数量完整时，不再重复导入。
- 收据停在 `dispatching`、`import_request_in_flight` 或 `reconciling` 时，先从实时 `list_sessions`、`get_session` 和 `list_upload_queue` 读取稿件来源、模板、分P文件名/数量与队列文件名。完整匹配后补齐回执；稿件已存在但只缺少部分文件时，仅向该会话追加实时读回确认缺少的文件；稿件完整而队列缺项时，使用应用的幂等入队操作并重新读取队列。只有连续至少 3 次成功实时读取且累计至少 20 秒确认本次稿件和队列都不存在，才允许一次受限重试。服务暂时离线时保留 `reconciling` 并在服务恢复后继续读取；不得只凭历史回执宣称结果不明，也不得因读回失败盲目重放。不要用历史同源投稿核验替代这项单次任务结果追踪。
- 该工作线在所有成片已出现在 Biliup 上传队列时已经完成；不需要等待文件传输或投稿。

### ASR → 私库提示词 → GPT

- `asr_log_receipt.json` 指向的日志已确认完成时，不重跑 ASR。
- ASR 回执不完整时，续跑复用已落盘的低质量弱证据 SRT，并仅补跑没有可用 SRT 的任务；弱证据标记继续进入提示词。
- `github_publish_receipt.json` 已确认推送时，不重新发布提示词。
- 缺少或不可读的评论 JSON 是候选证据缺失，不是主提示词发布条件；自动恢复器继续使用完整 V3 提示词，从已完成的识别检查点恢复，不重跑 Resolve 或 Biliup 导入。
- `chatgpt_send_receipt.json` 为本轮新的 `submitted` 且带浏览器任务编号时，该次发送已有终态，不重发。
- 只有 `not_sent`、`failed_before_send`、`rejected_by_server` 等明确证明没有提交的状态，才允许自动重发同一完整提示词。`queued`、`sending`、`submitting`、`unknown_or_failed`、缺失任务编号或其他状态不明情况，必须保存原回执并只轮询同一个浏览器任务编号；不得创建替代任务。桥暂不可读时保持未完成并继续对同一任务做状态核对。
- 每次尝试保留独立回执与状态核对日志；只有新鲜 `submitted` 回执才能完成 GPT 工作线，失败、跳过和不确定状态都不能标为完成。
- 每条时间线达到真实完成终态时发送一次中文完成汇总，记录到 `timeline_sop_terminal_notice.json`。父批次仍持有自动续跑时，子进程的暂时失败不得发送“流程未完成”终态消息；只记恢复日志。只有父批次自身真正结束且不能继续恢复时，才发送带实际 lane 状态和后续动作的未完成通知。
- 子进程退出码非零时，`run_timeline_number_sop.bat` 保留本次 `launcher_id`，间隔 5 秒自动调用 `--resume-latest`；批次协调器按同一运行目录重连已完成 Resolve 作业，读取已完成识别、清理、导入和 GPT 回执，只恢复未完成部分。失败或跳过不能作为成功回执。
- GPT 发送必须由运行目录锁串行化。拿到本轮 `submitted` 回执后立即停止：不得再打开后台页、创建任务或重复发送。收到待处理或状态不明的回执时，只轮询同一任务；只有能证明未提交才允许重试。
- `--resume-gpt-run` 是诊断/维护入口，不是正常生产的人工续跑步骤。仅当自动恢复器本身无法运行时，维护人员才按检查器结果修复恢复器；不要绕过自动恢复去单独手工提交。

若维护人员需要核对单条 GPT 工作线的状态，可使用只读检查器：

```powershell
py -3.11 scripts/timeline_number_sop.py --inspect-run 'G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>'
```

常规按钮运行不需要人工运行续跑命令。恢复器会在父批次 `batch_manifest.json` 保留续跑次数、失败原因、下一次重试时间和状态变化历史，并在运行目录写入 `automatic_resume.jsonl`；手工操作不得重复导入、重新渲染或再次发送已经提交的提示词。

## 3. 可读日志位置

- `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\dopus_launcher_console.log`：DOpus 启动器完整标准输出、标准错误和退出码，适用于黑框快速关闭后的排查。
- `<run-root>\timeline_sop_events.jsonl`：逐阶段、带时间的状态和下一步。
- `<run-root>\timeline_sop_failure.log`：未处理异常的完整堆栈。
- `<run-root>\batch_manifest_sync_receipt.json`：续跑后父批次汇总同步结果。
- `<run-root>\logs\resolve_render_worker.log`：Resolve 导出与渲染 worker 输出。
- `<run-root>\logs\asr_wrapper_console.log`：自动语音识别启动器输出及持久日志位置。
- `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`：扩展版本、标签/页面状态、精确发送请求观察和 HTTP 状态码；不含提示词、答案或 Cookie。

## 4. 跨会话交接

把运行目录路径和希望继续的工作线告诉接手者，例如：

> 检查 `G:\codex-work\song_serch_lyrics\run_artifacts\timeline_sop_runs\<run-id>` 的自动恢复状态。先读取台账、恢复日志和本机桥状态；保留首次 T0 与已完成工作线，不重复渲染、导入或发送。只有恢复器本身无法继续时才修复代码级恢复故障；不把人工续跑当作完成条件。

时间线编号、原始 T0、累计耗时和已完成工作线都以运行台账与收据为准，不从聊天时间或旧状态缓存推断。
