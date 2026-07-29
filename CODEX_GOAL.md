# 目标：按照标准流程制作 E:\clip\a 歌单

## 目标与范围

- 处理 `E:\clip\a` 当前批次：一个 `[2026-07-29][jss7rd19rzk]...` 视频目录，以及 `Timeline 138/139` 两组同名 ALE/EDL。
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
- 只有 `needs_asr`/同名歧义/时间戳冲突项进入外部 WAV 与 ASR；或明确证明评论已完整覆盖、无需 ASR。
- 每个已确认条目均为 `verified_source`/`verified_asr` 且有独立 `http(s)` URL。
- 单场歌单、两段时间戳索引和证据附录身份一致；完整汇总 section 数和歌曲总数正确。
- `validate_final_songlists.py --require-all-videos`、`validate_songlist_naming.py`、相关测试和 `git diff --check` 通过。
- 只提交本轮代码/文档修复；若无代码改动则不制造空提交。仓库无 remote 时明确报告未 push、未发布。

## 当前状态

- 正式仓库：`C:\Users\终焉\Documents\Codex\song_serch_lyrics`
- 分支：`song_serch_lyrics`
- 起始提交：`d38f27d`
- 已核对 `Timeline 138/139`：分别 40/43 个有效事件，共 83 个；6 个视频的 EDL 事件号和 source in/out 与 ALE 完全一致。
- 已生成 6 份原始评论 JSON、`comment_audit` 清单和 raw-vs-parser 逐视频证据；评论覆盖 62 个事件，其余 21 个事件进入外部 WAV/ASR。
- 外部工作区 `E:\clip\_asr_work\a` 已生成 21 个 WAV 和 21 个 SRT；GPU ASR 正常结束，事件 31 首次超时后自动重跑成功。
- 83 个事件全部完成独立 URL 身份核验：6/6 视频 `verified_complete`，`needs_check=0`。
- 已生成 6 份单场歌单和 `歌单_[2026-07-29]_VTuber_完整汇总.md`；目录验证为 6 个文件、83 首、未确认 0，完整汇总命名验证为 6 个 section、83 首。
- 全量单元测试 211/211 通过；本轮发现并修复全文件夹入口默认使用 CPU 的问题，默认值改为 `auto`，可用时使用 CUDA。
- 工作树已有 5 处与本轮无关的用户修改，必须保留且不纳入提交。

## 下一步

1. 本轮生产、验证、范围审查和本地提交均已完成。
2. 仓库没有 remote，因此不 push、不发布；向用户交付歌单、审计、ASR 与验证证据。
