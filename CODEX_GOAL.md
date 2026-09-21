# 本轮目标：盯 full-folder 运行（272 切片 15 视频）产出完整搜歌提示词 ✅ 已完成

## 完成记录（2026-09-22，日志 15770_26129）

- 04:59 启动，272 切片 / 15 视频文件夹（ZlUctS2bJT0、b7m-nQ5Ie-I、9iWfcis8L9k、ovsv2lmBcOQ、0xL3ozhRdqw、yprDrzos5n8、wdjOim8JJqY、LO7bXN2rVAM、fHeERjVJl5M、q6_nj1gTA8k、d93Dwg4bum4、GtN4O3bfBOk 等），`--language ja` 双机 ASR。
- 05:03 物化完成 → 05:29 ASR 272/272（0 错误）→ fallback 85 → 弱证据 21 个 large-v3 补转录 → 大提示词 47 视频合并。
- 06:08 CUDA teardown → 校验发现 ovsv2lmBcOQ/V1-0235 缺 SRT → auto_resume：重跑缺失切片 + 12 个弱证据升级 → 最终 resolved=272/272、quality_passed=260、弱证据 12（正文保留），大提示词 61 视频覆盖，**exit 0**。
- GitHub：主流程 48 文件 + resume 62 文件两次发布 push 均被拒（远端有第06组歌单勘误提交）；rebase 后推送 `1010351`，远端 2026-09-22 目录 62 文件确认；飞书完成汇总已发；零人工干预。

## 下一步

- 无待办。等待用户下一批盯运行或歌单核对。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 更早完成记录（摘要）

- 2026-09-20：342 切片批（21724_19727）auto_resume 闭环，76 文件发布（98ff7aa）。
- 2026-09-17：124 切片批，发布脚本 decode bug 根治（5c16cbb）。
- 2026-09-16：Timeline 207 歌单（938d53c）；09-15/16 三轮零人工；09-14 Mac 双机恢复验证。
