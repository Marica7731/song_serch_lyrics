# 本轮目标：盯 9.29/9.30 两批 full-folder（E:\clip\a）产出提示词 ✅ 已完成

## 完成记录

### 9.29 批 27890_20608（145 片 / 8 视频）
- 05:16 启动；主阶段 145/145（18 分钟）；fallback 39 中 23 时 teardown → 校验发现 z3kh-TXxEvQ 缺提示词 → auto_resume 补齐，最终 resolved=145/145、quality_passed=135、弱证据 10 升级，exit 0。
- 大提示词 33 视频合并（307KB）；34 文件发布 2026-09-29/a。发布 push 被拒（未推）→ 与 9.30 批一起补推（f302caa）。

### 9.30 批 31440_20064（50 片 / 3 视频）
- 03:52 启动；主阶段 50/50；teardown → auto_resume 闭环，resolved=50/50、quality_passed=48、弱证据 3 升级，exit 0。
- 12 文件发布 2026-09-30/a。视频：CL9eZzxTK2s 20（评论只有歌名无歌手，GPT 补识别）、8j34FINOAw0 18、_zPdClg-7eY 12（评论带英日双语行，双语并排）。

## 质量核对（raw↔候选 diff，全部通过）
- 9.30 三视频：未对齐 raw 行全部为杂谈/待机/感谢/告知（正确过滤），无歌曲丢失。
- 9.29 八视频：大提示词时间轴段与候选列抽检正常。
- 注意：9.29 批的 per-video audit 已被 9.30 批批次清理回收（既定行为），核对以发布产物为准。

## 用户约定更新
- 常规量出提示词（歌单用户自审）；≤3 首小批可直接出歌单。

## 下一步
- 无待办。等待下一批或用户审歌单反馈。

## 禁止事项
- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。
- EDL/ALE/物化一切以项目代码语义为准（见记忆 pipeline-code-first），时间码单位先确认再比较。

---

# 更早完成记录（摘要）

- 09-28：Timeline 218 b 批（三源联拼 47 片，18218_10188）exit 0，13 文件发布；a 目录用残缺 ALE 的错误发布作废；教训落记忆 pipeline-code-first。
- 09-27/22：9.27 批 628 片（28292_32528）+ 7SGn medley 清洗根治（04f9cc0）；09-22 批 272 片（63c5232）。
