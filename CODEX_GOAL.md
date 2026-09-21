# 本轮目标：盯 full-folder 运行（272 切片 15 视频）产出完整搜歌提示词

## 当前目标与范围

- 日志：`C:\Users\终焉\AppData\Local\Temp\song_serch_lyrics_comment_timestamp_15770_26129.log`
- 命令：wrapper 默认参数 + `--language ja` + 双机 ASR（share 0.482），audio_first。
- 2026-09-22 04:59 启动，首个视频 ZlUctS2bJT0；272 切片 / 15 视频文件夹，05:03 物化完成 ASR 开始。
- 验收：resolved=272/272 + 大提示词/小提示词生成 + teardown 后 auto_resume 闭环 + GitHub 发布 + 飞书完成汇总。

## 处置约定

- 轮询 ≤120s；任何异常必须修代码根治，不许只兜底。
- CUDA teardown 属已知模式，wrapper auto_resume 闭环；push 被拒（non-fast-forward）→ commit 本地变更 → rebase → 重推。
- Mac whisper 解码退化 → 杀 worker 回流 Windows。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 上一轮完成记录：9.20 批 342 切片（21724_19727）✅

- 342/342 resolved，teardown 后 auto_resume 补齐 U7NdXJpSRm4，exit 0；76 文件发布（98ff7aa），零人工，飞书已发。
- 更早：09-17 124 切片批（5c16cbb 修发布脚本 decode bug）；09-16 Timeline 207 歌单；09-15/16 三轮零人工；09-14 Mac 双机恢复验证。
