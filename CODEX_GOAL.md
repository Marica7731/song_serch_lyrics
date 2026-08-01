# 目标：按照标准流程处理 E:\clip\a（音频优先、审计与代码修复）

## 目标与范围

- 处理 `E:\clip\a` 当前批次：`Timeline 141/142` 两组同名 ALE/EDL，18 个视频归属，共 292 个有效事件。
- 先核对 ALE/EDL 事件、原始评论 JSON 与代码解析结果，再确定需要切 WAV/跑 ASR 的真实缺口。
- 外部音频工作区固定为 `E:\clip\_asr_work\a`；本轮指纹一致且音频完整时续跑，不一致的旧切片仅移入回收站。
- 对每个最终歌名和歌手保留独立 URL 证据；日文原曲使用日本官方原标题，术力口统一 `P主 feat.音源`。
- 输出所有单场正式歌单和一份完整汇总，完成数量、时间戳、命名和证据验证。
- 若发现代码缺陷，先加入失败样本测试，再做最小修复并回归。

## 禁止事项

- 不把评论、简介、ASR 或视频 URL 当作歌曲身份的独立证据。
- 不等待 DaVinci，也不在 `E:\clip\a` 生成 MKV/MP4 中间切片。
- 不全量重跑已有完整且指纹一致的 WAV/ASR。
- 不猜测未确认项，不使用罗马音或海外 localized title 替代日文官方原标题。
- 不在主歌单或时间戳后追加动画、电影、游戏、角色、版本等来源尾注。
- 不修改 ALE/EDL、原始评论 JSON、ASR 原文或与本轮无关的用户工作树修改。
- 不执行 DOpus GUI 黑盒验证；本轮按用户要求直接制作歌单。

## 验收条件

- ALE/EDL 配对、视频归属、有效事件数和 source in/out 均有机器可读核对结果。
- `youtube_comment_raw` 与 `comment_audit` 完整生成，raw、parser、选中候选和逐事件判定可以复查。
- 本轮按用户要求使用全量音频优先 ASR；外部 WAV 已按 ALE/EDL 生成，ASR 不等待 DaVinci。
- 每个已确认条目均为 `verified_source`/`verified_asr` 且有独立 `http(s)` URL。
- 单场歌单、两段时间戳索引和证据附录身份一致；完整汇总 section 数和歌曲总数正确。
- `validate_final_songlists.py --require-all-videos`、`validate_songlist_naming.py`、相关测试和 `git diff --check` 通过。
- 只提交本轮代码/文档修复；若无代码改动则不制造空提交。仓库无 remote 时明确报告未 push、未发布。

## 当前状态

- 正式仓库：`C:\Users\终焉\Documents\Codex\song_serch_lyrics`
- 分支：`song_serch_lyrics`
- 起始提交：`0352264`
- 已核对 `Timeline 141/142`：分别 223/69 个有效事件，共 292 个；18 个视频的 EDL event、source in/out、ALE 行均对齐。
- 已生成 18 份原始评论 JSON、`comment_audit` 清单和 raw-vs-parser 逐视频证据；153 段 raw 文本与代码读取数一致，292 个逐段判定，292 个 ALE `Source File Path` 全部可读。
- 外部工作区 manifest 为 `planned=completed=292`，最大音频时长误差 0.02325 秒；全量音频优先 ASR 已完成，最终退出码为 0，未等待 DaVinci。
- 发现并修复一处数字歌名解析偏差（`441 ／ miwa`）；未发现 ALE/EDL 错配。音频优先性能修复包括跳过重复 Demucs/人声分离、OpenAI Whisper 首轮贪心解码，以及质量重跑限为一次 auto 复核并避开不可用 large-v3。
- 已补充 `Source File Path` 审计字段、并行联网核验证据合并器和回归测试；全量单元测试 221/221 通过。
- 工作树已有 5 处与本轮无关的用户修改，必须保留且不纳入提交。

## 当前结果

- 音频优先全流程：18 个视频、292 个 EDL 事件，WAV/SRT 均已落在 `E:\clip\_asr_work\a`，不依赖 DaVinci。
- 三个不重叠联网核验批次合并为 263 条独立 URL 证据；29 条未达到“标题/歌手/音源 + 独立 URL”门槛，最终歌单明确写为 `未确认`。
- 已写出 18 份单视频歌单和 `E:\clip\a\歌单_[2026-08-02]_VTuber_完整汇总.md`；汇总为 18 个视频、292 个切片。
- 解析修复样本：数字歌名 `441 ／ miwa` 不再被误拆为序号；术力口、UTAU 的 `feat.音源` 与日文原标题由最终校验器拦截。

## 收尾

1. 完成最终测试、`git diff --check`、范围审查和本地提交。
2. 仓库没有 remote，因此不 push、不发布；DOpus GUI 黑盒验证由用户自行执行。
