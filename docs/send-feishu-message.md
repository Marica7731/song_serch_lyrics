# 搜歌识别进程异常时发送飞书通知

本项目在识别/ASR 流程异常时，会把消息发到你的飞书（默认发给本人 open_id）。
发送链路**复用**独立仓库 `G:\codex-work\feishupy_deve` 的飞书 hub，本项目**不修改、不依赖发布** feishupy_deve 的代码，只通过 importlib 动态加载它现成的发送函数。

参考文档 `G:\codex-work\feishupy_deve\docs\send-feishu-message.md` 在该仓库当前版本里不存在，
本文档按 feishupy_deve 实际可用的入口（`feishu_yt_plus/send_codex_brief.py` +
`feishu_yt_plus/feishu_hub.py` 的 `send_feishu_message_to_open_id`）编写。

## 触发场景

| 场景 | 触发点 | 消息内容 |
| --- | --- | --- |
| 识别命令整体失败（exit_code ≠ 0） | `run_comment_timestamp_precheck.bat` 失败分支 | `🔴 搜歌全文件夹识别失败 exit_code=N` + 持久化日志尾部 12 行 |
| 达芬奇渲染等待时 Resolve 进程退出 | `app/cli.py` 渲染等待循环，`rendered_video` 模式下每 15 分钟冷却 | `⚠️ 达芬奇 Resolve 进程已退出…` + 待渲染视频 ID |
| CUDA teardown 后严格校验失败 | `run_comment_timestamp_precheck.bat` 的 normalize_teardown 失败分支 | 同第一条 |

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

1. 用 importlib 从 `G:\codex-work\feishupy_deve\feishu_yt_plus\feishu_hub.py` 加载 hub 模块（只加载，不启动其主循环）。
2. 调用 `hub.send_feishu_message_to_open_id(text)` 发文本消息给配置好的 open_id（feishupy_deve 的 `MY_FEISHU_OPEN_ID` 或环境变量）。
3. 任何异常只回显到 stderr，返回失败码，不影响调用方。

`app/cli.py` 通过 `from scripts.send_feishu_notice import send_feishu_text` 直接复用同一入口。

## 前置条件

- feishupy_deve 仓库保持在 `G:\codex-work\feishupy_deve`，且该环境（Python 依赖 `lark_oapi`、飞书 app 凭据）可用。该仓库自己的运行时依赖与其 README 一致。
- 若 feishupy_deve 路径变更，修改 `scripts/send_feishu_notice.py` 顶部的 `FEISHUY_DEVE_HUB` 常量。

## 验证

手动发一条测试消息：

```bat
py -3.11 -X utf8 scripts\send_feishu_notice.py --text "测试：搜歌识别飞书通知链路正常"
```

成功输出 `feishu notice sent`；失败时输出异常到 stderr 并返回退出码 2，但不会影响任何正在运行的识别流程。
