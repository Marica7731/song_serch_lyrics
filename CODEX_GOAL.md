# 本轮目标：盯 full-folder 运行（124 切片 9 视频）产出完整搜歌提示词 ✅ 已完成

## 完成记录（2026-09-17，日志 10266_22685）

- 04:40 启动，124 切片 / 9 视频（QmhtW4owfOE 翠雨しの、HE6y8_EjDbk、gbWjGxyH2nA、ENKHvzjGJTs、AjWNh2OHCYo、rPwxH-D9ygc、J8T8YpljRnY、aqL9I3BWXq0、exnbw76NGhQ），`--language ja` 双机 ASR。
- 05:03 ASR 124/124 resolved（quality_passed=110），大提示词合并 22 视频；随后 CUDA teardown（exit -1073740791）。
- wrapper 严格校验发现 QmhtW4owfOE 缺提示词 → auto_resume 自动补齐 9 任务，最终 124/124、quality_passed=115、弱证据 9（large-v3 补转录，正文保留）、大提示词 31 视频覆盖，**exit 0**。
- GitHub 发布：修复发布脚本 decode bug 后手动重跑发布 41 文件，rebase 远端勘误（e283ae2）后推送 `5c16cbb`；pytest 291 passed；飞书完成汇总已发。

## 本轮根治修复（5c16cbb）

- `scripts/publish_prompts_github.py`：`_wsl_git` 已把 stdout/stderr 解码为 str，但 add/push 失败分支又调 `.decode()` → AttributeError 掩盖真实 push non-fast-forward 原因。已改为直接字符串切片。

## 下一步

- 无待办。等待用户下一批盯运行或歌单核对。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较。
- RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 更早完成记录（摘要）

- 2026-09-16：Timeline 207 歌单直接交付（938d53c）；第二批盯运行 108/108 含 Mac 卡死杀 worker 回流。
- 2026-09-15/14：三轮盯运行零人工；Mac 双机恢复实战验证。
- 2026-09-11：Mac HF 持久模型缓存根治（05529a1）；提示词两阶段规范落地。
- 2026-09-10：评论区清洗 R01-R17 升级 + Mac pypi 镜像回退；126 切片全量识别 0 未确定。
