# 目标：E:\clip\a 完整歌单与音频优先 DOpus 工作流

## 目标与范围

- 核对 `E:\clip\a` 的原始评论 JSON、ALE/EDL `src_in/src_out` 与 ASR 证据，生成可直接导入命名工具的逐视频歌单和完整合并歌单。
- 中间音频只写入 `E:\clip\_asr_work\a`，不在生产目录生成 MKV/MP4 中间物。
- 修复评论优先/全文件夹识别链路；按用户后续明确授权同步已安装的 DOpus UserCommand，但不执行 GUI 点击。
- 禁止无证据猜测、禁止把 EDL 事件号当歌单序号、禁止删除用户生产文件。

## 验收条件

- 逐视频歌单数量、三段命名/时间索引与有效 EDL 事件严格一致。
- 合并歌单采用历史正确的重复 `文件名：` + 完整逐视频正文格式，并通过 biliup 当前实际解析器。
- `全文件夹识别` 批量恢复全部有效事件的外部 WAV；`评论优先识别` 只恢复缺口/冲突事件；两者均不等待 DaVinci 视频切片。
- 代码回归测试、DOpus 安装态静态链路验证通过；GUI 点击由用户自行验证。

## 当前状态

- 11 个视频、222 个有效事件全部生成正式歌单；校验为 `files=11 songs=222 unconfirmed=0 ignored_edl_events=0`。
- `l64ztRsS6XI` 已按 `event 12 → 歌单 01` 至 `event 38 → 歌单 27` 整表重建，修复旧结果错位；第 09 首修正为 `青 - 164 feat. GUMI`。
- `igsLpt3R58E` 的 10 个缺口和 `_V2TtbsnmHo` 的 1 个缺口均已补全；原 31 个未确认项全部闭合。
- `歌单_[2026-07-27]_VTuber_第01组合并.md` 与 `歌单_[2026-07-27]_VTuber_完整汇总.md` 均已重建。biliup 当前解析器确认 11 个 section、222 条命名行。
- `全文件夹识别` 已固定为 `--asr-mode all --asr-source audio_first`；`评论优先识别` 为 `--asr-mode needs_asr --asr-source audio_first`。
- 两份已安装 DOpus UserCommand 已同步；活动 `应用.dop` → UserCommand → BAT 静态链路验证通过。
- Python 回归测试 164 项通过；biliup 导入解析器测试通过。

## 下一步

- 审查并只提交本轮相关文件。仓库无 remote，无法 push 或线上发布。
- 用户从 DOpus 实际点击两个 ASR 按钮完成最终 GUI 黑盒验证。
