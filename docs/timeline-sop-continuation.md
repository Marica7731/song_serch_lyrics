# 时间线 SOP 续跑指南

这份指南用于一条或多条工作线中断后继续处理。续跑按运行目录里的收据逐线判断，不重新执行整条 DOpus 按钮，不重跑已经完成的 Resolve 渲染、ASR、Biliup 导入或 GPT 发送。

## 1. 定位并检查一次运行

按钮输出 `TIMELINE_SOP_RUN_ROOT=...`；若黑框提前关闭，先看全局启动日志：

```powershell
Get-Content -LiteralPath 'G:\codex-work\_timeline_sop_runs\dopus_launcher_console.log' -Tail 120
```

复制对应运行目录后，在仓库根目录运行只读检查器：

```powershell
py -3.11 scripts/timeline_number_sop.py --inspect-run 'G:\codex-work\_timeline_sop_runs\<run-id>'
```

检查器只读取台账和回执，不改文件、不发送提示词、不调用投稿接口。它显示每条工作线的状态、主要回执、各日志路径是否存在，以及 GPT 线是否有充分证据证明尚未发送；不会输出提示词正文、答案或私有 raw 链接。

## 2. 只继续未完成的工作线

### Resolve → Biliup

- `resolve_render_state.json` 显示渲染完成时，不再启动渲染。
- `biliup_imports/<video_id>.json` 显示 `completed` 时，不再重复导入。
- 收据停在 `dispatching`、`import_request_in_flight` 或 `reconciling` 时，先从实时 `list_sessions`、`get_session` 和 `list_upload_queue` 读取稿件来源、模板、分P文件名/数量与队列文件名。完整匹配后补齐回执；稿件已存在但只缺少部分文件时，仅向该会话追加实时读回确认缺少的文件；稿件完整而队列缺项时，使用应用的幂等入队操作并重新读取队列。只有连续至少 3 次成功实时读取且累计至少 20 秒确认本次稿件和队列都不存在，才允许一次受限重试。服务暂时离线时保留 `reconciling` 并在服务恢复后继续读取；不得只凭历史回执宣称结果不明，也不得因读回失败盲目重放。不要用历史同源投稿核验替代这项单次任务结果追踪。
- 该工作线在所有成片已出现在 Biliup 上传队列时已经完成；不需要等待文件传输或投稿。

### ASR → 私库提示词 → GPT

- `asr_log_receipt.json` 指向的日志已确认完成时，不重跑 ASR。
- `github_publish_receipt.json` 已确认推送时，不重新发布提示词。
- 缺少或不可读的评论 JSON 是候选证据缺失，不是主提示词发布条件；修复后从 GPT 续跑入口重新发布 V3 提示词并发送，不重跑 ASR、Resolve 或 Biliup 导入。
- `chatgpt_send_receipt.json` 为 `submitted` 或 `rejected_by_server` 时，该次发送已有终态，不重发。
- `sending`、`unknown_or_failed` 或状态不一致属于发送结果不明。按 `job_id` 只读检查本机桥任务和 `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`。默认不重发；页面或扩展的精确 HTTP 响应到达后，桥会更新真实结果。若用户明确授权重复测试，可加 `--allow-ambiguous-repeat`；续跑会把旧回执移入 `chatgpt_send_attempts/` 并保留为历史，只发起这一次授权尝试，不做自动重试。
- 仅当检查器报告 `gpt_resume_allowed: true` 时，才可从仓库根目录续接这一条工作线：

```powershell
py -3.11 scripts/timeline_number_sop.py --resume-gpt-run 'G:\codex-work\_timeline_sop_runs\<run-id>'
```

这个命令复用已验证的 ASR 与私库发布收据，只执行 GPT 工作线。如果检查器报告不允许续接，先查清原任务状态，不用重新运行整条时间线。续跑结束后会按子运行台账回写父批次 `batch_manifest.json`，并在当前运行目录写入 `batch_manifest_sync_receipt.json`；之前的批次状态与各运行状态变化会保存在 `continuation_history`。

## 3. 可读日志位置

- `G:\codex-work\_timeline_sop_runs\dopus_launcher_console.log`：DOpus 启动器完整标准输出、标准错误和退出码，适用于黑框快速关闭后的排查。
- `<run-root>\timeline_sop_events.jsonl`：逐阶段、带时间的状态和下一步。
- `<run-root>\timeline_sop_failure.log`：未处理异常的完整堆栈。
- `<run-root>\batch_manifest_sync_receipt.json`：续跑后父批次汇总同步结果。
- `<run-root>\logs\resolve_render_worker.log`：Resolve 导出与渲染 worker 输出。
- `<run-root>\logs\asr_wrapper_console.log`：自动语音识别启动器输出及持久日志位置。
- `G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl`：扩展版本、标签/页面状态、精确发送请求观察和 HTTP 状态码；不含提示词、答案或 Cookie。

## 4. 跨会话交接

把运行目录路径和希望继续的工作线告诉接手者，例如：

> 继续 `G:\codex-work\_timeline_sop_runs\<run-id>` 的 GPT 工作线。先运行 `--inspect-run`，保持首次 T0 和已完成工作线不变；只按收据继续安全未完成的步骤。发送状态不明时只查原任务和桥日志，不重发。

时间线编号、原始 T0、累计耗时和已完成工作线都以运行台账与收据为准，不从聊天时间或旧状态缓存推断。
