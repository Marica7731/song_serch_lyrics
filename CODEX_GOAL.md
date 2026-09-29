# 本轮目标：盯 E:\clip\b 批 full-folder 运行（Timeline 218 正确版，47 切片三源）产出提示词

## 当前目标与范围

- 日志：`C:\Users\终焉\AppData\Local\Temp\song_serch_lyrics_comment_timestamp_18218_10188.log`
- **结构（2026-09-28 已核实，来自完整 ALE 47 行）**：三源联拼歌枠接力——001-024 whDfBlBB6hc（來-Ray-）、025-039 CaMXUMLuP1Q（翠雨しの弾き語り）、040-047 5D0CiP4WxDo（HoshiHo）。
- 用户 2026-09-28 03:21 手动启动标准管线；我职责：只读盯日志 + 完成后核对（raw↔候选 diff + 提示词抽检）+ 飞书，不改数据。
- 验收：47/47 resolved + 大提示词生成 + 发布 GitHub + 飞书汇总（歌单由用户自审，我只出提示词——新约定：常规量出提示词，≤3 首小批可直接出歌单）。

## ⚠️ 本轮事故记录（Timeline 218，必读防止重犯）

我此前用 E:\clip\a 的**残缺 ALE（3 行 Data）**+ 自己手搓 ffmpeg 处理该时间线，犯三个错：
1. 没读 `build_slice_plan`（ALE 行数必须=事件数；src=源内位置；Source File Path 是源权威）就动手；
2. 把 6:56:53 读成"6 分 56 秒"与 2:33:52 比大小，编造"时间线超源"的错误结论（实为三源联拼，各自自洽）；
3. 未反证就发布 4 组提示词（published_prompts/2026-09-28/a，08a8c33）——**该发布作废，以本批 b 目录跑的结果为准**。
教训已落记忆 `pipeline-code-first.md`（含压缩后自举清单）。单视频/小任务也必须走项目管线代码。

## 处置约定

- 轮询 ≤120s；异常修代码根治；CUDA teardown → auto_resume 闭环；push 拒 → rebase 重推。
- 启动后先预估完成时间发飞书（用户要求）。
- 盯=质量核对优先：每视频 raw 评论↔解析候选逐项 diff、audit code_slice_decisions 覆盖、大提示词歌名抽检。

## 禁止事项

- 不删 Mac 持久模型缓存 /Users/be/codex-temp/song-serch-lyrics-models/hf-hub。
- 不改 Resolve 监控 `RESOLVE.EXE` 大小写比较；RESUME_BLOCKING_QUALITY_REASONS 不加 repeated_clause。
- 不删除/覆盖 E:\clip\a 下我错误生成的 47 个 WAV 与 SRT（含 24 个正常+23 个空文件）——待用户处置。

---

# 已完成：9.27 批 a 目录 628 切片（28292_32528）✅

- 628/628 resolved（Mac IP 变更 .5→.4 修复 config 后双机恢复，resumed=116）；quality_passed=579、弱证据 49 已升级；大提示词 99 文件合并；7SGn medley 清洗根治（22→100 候选，04f9cc0，295 passed）。
- 更早：09-22 272 片批（63c5232）；09-20 342 片批（98ff7aa）；09-17 发布 decode bug 根治（5c16cbb）；09-16 Timeline 207 歌单。
