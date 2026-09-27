# 本轮目标：盯 full-folder 运行（628 切片，历史最大批）产出完整搜歌提示词

## 当前目标与范围

- 日志：`C:\Users\终焉\AppData\Local\Temp\song_serch_lyrics_comment_timestamp_28292_32528.log`
- 命令：wrapper 默认参数 + `--language ja` + 双机 ASR（share 0.482），audio_first。
- 2026-09-27 19:51 启动；评论预检 19:59 完成（抓取阶段约 8 分钟）；物化 628 切片进行中（首个视频 GhmXXkwoXOQ）。
- **完成时间预估（已发飞书，修正版）：22:30～23:00（保守上限 23:30）**。初版 23:20～00:20 偏保守（全流程线性外推）；修正按分阶段实测吞吐：ASR 主阶段 ~10.5 切片/分（342→31min、272→26min 两批一致）、fallback 吞吐 ~3.5/分、弱证据升级 ~2/分。

## 处置约定（用户新增要求：启动后先预估完成时间发飞书）

- 轮询 ≤120s；任何异常必须修代码根治，不许只兜底。
- CUDA teardown 属已知模式，wrapper auto_resume 闭环；push 被拒 → commit → rebase → 重推。
- 完成后发飞书汇总 + 提示词发布 GitHub。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 上一轮完成记录：9.22 批 272 切片（15770_26129）✅

- 272/272，teardown 后 resume 补齐 ovsv2lmBcOQ 缺 SRT，exit 0；62 文件发布（63c5232），零人工。
- 更早：09-20 342 切片批（98ff7aa）；09-17 124 切片批（5c16cbb 修发布 decode bug）；09-16 Timeline 207 歌单。
