# 本轮目标：盯 10.02 批 full-folder（14645_32179，328 片/17 视频）产出提示词 ✅ 已完成

## 完成记录（2026-10-02，日志 14645_32179）

- 15:45 启动；主阶段 328/328（33 分钟，双机 268/60 分配）；fallback 74 个；teardown → 校验发现 n-0oT8WOzFY/V1-0070 缺 SRT → auto_resume：resolved=328/328、quality_passed=310、弱证据 18（两轮 large-v3：24→18），大提示词 68 视频合并覆盖，exit 0（17:14）。
- 发布：两轮 55+69 文件 rebase 推送（4014f9b/bfbb5a2）。
- 质量核对（17 视频全过）：带歌单视频候选与 raw 行数匹配；iG6Xba3joQ0 评论 16 首（全缺歌手）与 13 切片时间逐一吻合；无歌单 6 视频以 ASR 为主。零人工。

## 用户约定

- 常规量出提示词（歌单用户自审）；≤3 首小批可直接出歌单。
- 启动后先预估完成时间发飞书。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。
- EDL/ALE/物化一切以项目代码语义为准（见记忆 pipeline-code-first），时间码单位先确认再比较。

---

# 更早完成记录（摘要）

- 09-30：晚批 65 片/5 视频（5424_14388）exit 0，17 文件发布；b 批 eSrjDXgBNC0 13 片（12772_15518，起止区间歌单格式全对上）；9.29/9.30 两批 145+50 片（27890/31440）。
- 09-28：Timeline 218 b 批三源联拼 47 片教训落记忆 pipeline-code-first。
- 09-27：628 片大批 + 7SGn medley 清洗根治（04f9cc0）。
