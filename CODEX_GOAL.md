# 本轮目标：盯 full-folder 运行（342 切片 21 视频）产出完整搜歌提示词 ✅ 已完成

## 完成记录（2026-09-20，日志 21724_19727）

- 06:07 启动，342 切片 / 21 视频文件夹（S9qBxi-6NGs、U7NdXJpSRm4 -sumica-澄花、l1nlYepHfyc、HZnOr1UqLXw、ddUsP06zzu0、aJ1to02Ft_c、74dBuONRvq8、zJWDdhzGjMc、-Fq3yVsgGvI、aZh4szTcs-I、6VKaYrSJyvs、2c0Dn_OYRKw、NmoyziM9ye4、f09IJrAeNZw、2sJGjelwLNc、rkWFlxQ7GyY、F-broGyPYDo、e6jqKeyoO_k 等），`--language ja` 双机 ASR。
- 06:11 物化完成 → 06:42 ASR 342/342（0 错误）→ fallback 96 → 弱证据 32 个 large-v3 补转录。
- 07:26 CUDA teardown → wrapper 严格校验发现 U7NdXJpSRm4 缺提示词 → auto_resume：342 全复用 + 24 切片补转录（救回 8）→ 最终 resolved=342/342、quality_passed=318、弱证据 24（正文保留），大提示词 56 视频覆盖，**exit 0**。
- GitHub：主流程发布 57 文件 push 被拒（远端有歌单勘误提交），resume 后重新发布 76 文件；rebase 后推送 `d993d77`；飞书完成汇总已发；零人工干预。

## 下一步

- 无待办。等待用户下一批盯运行或歌单核对。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。

---

# 更早完成记录（摘要）

- 2026-09-17：124 切片批（10266_22685）auto_resume 闭环 + 发布脚本 decode bug 根治（5c16cbb）。
- 2026-09-16：Timeline 207 歌单（938d53c）；第二批 108/108 含 Mac 卡死处置。
- 2026-09-15/14：三轮盯运行零人工；Mac 双机恢复验证。
- 2026-09-11：Mac HF 持久模型缓存根治（05529a1）；提示词两阶段规范落地。
