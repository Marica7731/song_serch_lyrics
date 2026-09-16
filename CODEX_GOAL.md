# 本轮目标：盯 full-folder 运行（124 切片，QmhtW4owfOE/HE6y8_EjDbk/gbWjGxyH2nA 等）产出完整搜歌提示词

## 当前目标与范围

- 日志：`C:\Users\终焉\AppData\Local\Temp\song_serch_lyrics_comment_timestamp_10266_22685.log`
- 命令：wrapper 默认参数 + `--language ja`（强制日语）+ 双机 ASR（remote share 0.482）。
- 规模：MATERIALIZE 124 切片，前三个视频 QmhtW4owfOE（15）、HE6y8_EjDbk（19）、gbWjGxyH2nA（…）。
- 验收：`Full-folder identify completed with exit code 0` + 大提示词/小提示词生成（merged_markdown_prompts 非空）+ 飞书完成汇总。

## 处置约定

- 轮询 ≤120s；任何异常（崩溃/校验失败/识别错误/评论 429）必须修代码根治，不许只兜底续跑。
- CUDA teardown（exit -1073740791）属已知模式，wrapper auto_resume 自动补齐续跑，确认 resume 生效即可。
- Mac whisper 解码退化（CPU 满载无输出）→ 杀 worker 让任务回流 Windows，勿等超时。
- 每轮跑完（成功或失败）发飞书；提示词发布 GitHub（git 必须经 WSL /usr/bin/git，bash -c 包裹）。

## 当前状态

- 2026-09-17 04:40 启动，评论预检已过、音频物化进行中（124 切片）。
- 下一步：轮询物化进度 → ASR 分配 → 等待完成/异常。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较。
- RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 上一轮完成记录：Timeline 207 歌单直接交付（2026-09-16，938d53c）

- 6awkPHVlbNk（Neonoah 碧生ねの）评论区候选 12 首 + EDL Timeline 207 对齐，跳过提示词直接出歌单三索引格式，推送 GitHub（rebase 运行进程提交后 938d53c），飞书已发。

# 更早完成记录（摘要）

- 2026-09-15/16：三轮盯运行零人工（111/111、108/108 含 Mac 卡死杀 worker 回流处置、34/34）。
- 2026-09-14：Mac 双机恢复实战验证（49/41 失败任务吸收后归零）。
- 2026-09-11：Mac HF 持久模型缓存根治（05529a1）；提示词两阶段规范落地。
- 2026-09-10：评论区清洗 R01-R17 升级 + Mac pypi 镜像回退（c71050c/49d64d6）；126 切片全量识别 0 未确定。
