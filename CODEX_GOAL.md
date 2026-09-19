# 本轮目标：盯 full-folder 运行（日志 21724_19727）产出完整搜歌提示词

## 当前目标与范围

- 日志：`C:\Users\终焉\AppData\Local\Temp\song_serch_lyrics_comment_timestamp_21724_19727.log`
- 命令：wrapper 默认参数 + `--language ja` + 双机 ASR（share 0.482），audio_first。
- 2026-09-20 06:07 启动，评论预检中。
- 验收：`Full-folder identify completed with exit code 0`（或 teardown 后校验/auto_resume 闭环）+ 大提示词/小提示词生成 + GitHub 发布 + 飞书完成汇总。

## 处置约定

- 轮询 ≤120s；任何异常必须修代码根治，不许只兜底。
- CUDA teardown 属已知模式，wrapper auto_resume 闭环；发布失败先查远端 non-fast-forward 再 rebase 重发（5c16cbb 已修 decode bug）。
- Mac whisper 解码退化 → 杀 worker 回流 Windows。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 上一轮完成记录：9.17 批 124 切片（10266_22685）✅

- 124/124 resolved，teardown 后 auto_resume 补齐缺提示词视频，exit 0；发布脚本 decode bug 根治（5c16cbb），41 文件发布（7a7b501），291 passed，飞书已发。
- 更早：09-16 Timeline 207 歌单（938d53c）；09-15/16 三轮零人工；09-14 Mac 双机恢复验证。
