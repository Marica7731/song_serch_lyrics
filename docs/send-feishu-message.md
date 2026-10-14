# 时间线机器人通知

搜歌识别与 ASR 流程通过专用的飞书“时间线”机器人发送消息给当前用户。通知内容不经过总控机器人。

## 触发场景

| 场景 | 触发点 | 消息内容 |
| --- | --- | --- |
| 识别命令整体失败（exit_code ≠ 0） | `run_comment_timestamp_precheck.bat` 失败分支 | 精确到秒的事件时间、中文失败事件、流程开始时间、累计耗时、退出码与持久化日志尾部 12 行 |
| 达芬奇 Resolve 进程退出 | `app/cli.py` Resolve 监控线程，每 15 分钟冷却 | 精确到秒的事件时间、异常事件、流程开始时间、累计耗时与处理建议 |
| CUDA teardown 后严格校验失败 | `run_comment_timestamp_precheck.bat` 的 normalize_teardown 失败分支 | 同第一条 |

每条自动通知统一带有“事件时间（Asia/Taipei，含日期、时分秒和 UTC 偏移）、中文事件、流程开始时间、耗时”；日期字段不得只输出年月日来充当事件时间。ASR 阶段消息的耗时是从本轮流程开始计算的累计耗时，失败通知优先从持久化日志中的首个 `production-stage/started` 事件计算。若日志未记录开始事件，会明确标注开始时间与耗时未记录，不伪造数值。

说明：

- 识别命令失败通知只发一次（wrapper 退出时）。
- Resolve 退出通知有 900 秒冷却，避免每 2 秒轮询一次时重复刷屏；Resolve 重新启动后继续渲染即可，无需重启识别命令。
- 音频优先（audio_first）模式不等待达芬奇渲染，不会触发 Resolve 退出通知；识别失败通知仍然生效。
- 发送失败不会让识别主流程失败：`send_feishu_text` 内部吞掉异常并打日志。

## 发送实现

入口脚本：`scripts/send_feishu_notice.py`，命令行用法：

```bat
py -3.11 -X utf8 scripts\send_feishu_notice.py --log-file "%LOG_FILE%" --exit-code %ERR%
py -3.11 -X utf8 scripts\send_feishu_notice.py --text "自定义内容"
```

核心逻辑（`send_feishu_text`）：

1. 从 Git 忽略的 `config/feishu_timeline.local.json` 读取专用应用的 `app_id` 和 `app_secret`。
2. 从同一份本机配置读取 `recipient_id` 与 `recipient_id_type`，用专用应用获取短期 tenant access token 并发送文本消息。不能把其他应用的 `open_id` 直接用于“时间线”机器人；优先使用同开发者下可共用的 `union_id`，或配置当前应用自己的 `open_id`。官方发送接口也接受 `email` 作为收件人类型，可在无需通讯录读取权限时直接按邮箱发送。
3. 不把 app secret、访问令牌或收件人写入源码、回执或日志；返回中只记录成功消息编号或安全错误类别。
4. 发送异常只回显安全错误到 stderr 并返回失败码，不影响 ASR、提示词或渲染工作。

`app/cli.py` 通过 `from scripts.send_feishu_notice import send_feishu_text` 直接复用同一入口。

## 前置条件

- 飞书“时间线”应用已发布，并拥有 `im:message:send_as_bot` 权限。
- `config/feishu_timeline.local.json` 必须含 `app_id`、`app_secret`、`recipient_id` 与 `recipient_id_type` 字段；该文件已加入 `.gitignore`。`recipient_id_type` 支持 `open_id`、`union_id`、`user_id`、`email`、`chat_id`。
- 不从环境变量 `MY_FEISHU_OPEN_ID` 读取收件人，因为它可能属于其他应用。不得通过命令行参数传递 app secret。

本机配置结构示例（只在本机填写真实值）：

```json
{
  "app_id": "cli_…",
  "app_secret": "本机应用密钥",
  "recipient_id": "on_…",
  "recipient_id_type": "union_id"
}
```

## 验证

手动发一条测试消息：

```bat
py -3.11 -X utf8 scripts\send_feishu_notice.py --text "测试：搜歌识别飞书通知链路正常"
```

成功输出 `feishu notice sent via Timeline bot` 和可用于核对的消息编号；失败时输出不含凭据的错误并返回退出码 2，但不会影响任何正在运行的识别流程。
