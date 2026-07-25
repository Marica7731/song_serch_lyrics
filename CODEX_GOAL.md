# CODEX Goal

## 目标

完整处理 `E:\clip\a`：

1. 优先交付评论已完整覆盖的视频正式歌单，并按项目规范校正歌名、歌手、原作者和合成音源。
2. 用 raw JSON、ALE、EDL 对照代码预检结果，修正时间戳解析、候选选择和对齐缺陷。
3. 对评论不足的切片保留 `未完成-`，后续只对真实缺口运行 ASR。
4. 验证 Directory Opus 按钮不依赖 Codex/ChatGPT 额度，并整理可复用调用链和验收方法。

## 范围

- 仓库：`C:\Users\终焉\Documents\Codex\song_serch_lyrics`
- 生产数据：`E:\clip\a`
- Directory Opus：已安装 UserCommand 与当前活动 `Applications.dop`
- 保留工作区开始前已有的未提交修改，不覆盖、不混入本轮提交。

## 验收条件

- 每份正式歌单包含标题、YouTube、来源/对齐说明、主结果、开始索引、起止索引。
- 三段曲目数量、编号、歌名、歌手一致，数量等于对应 EDL 事件数；索引使用 EDL `src_in/src_out`。
- raw JSON 的起止时间范围不会把结束时间误当下一首开始时间。
- EDL 帧用于内部偏差比较；ALE/EDL 行数不等时立即报错。
- 未完成分组保留 `未完成-` 前缀；完成分组自动去掉。
- DOpus 活动按钮调用已安装 UserCommand；UserCommand 调用本地 BAT/CLI，不调用 Codex CLI 或 ChatGPT API。
- 相关单元测试、真实生产预检、正式歌单验证器和评论 BAT 入口通过。

## 当前状态

- 状态：阶段性交付完成，整体任务仍进行中。
- 3 对 ALE/EDL 共 556 个事件；ALE/EDL 行数逐对一致，29 个视频 ID 与 29 份 raw JSON 全部一致。
- 23 个已完成视频的 23 份正式歌单已写入 `E:\clip\a`，共 358 首；歌名/歌手已联网规范化并通过三段式 EDL 校验。
- 其余 6 个视频共 198 个事件：评论或已核验 ASR 覆盖 95 段，仍有 103 个 `needs_asr` 事件，不混入本批正式歌单。
- 10 份评论预检中第 02、06、07、10 组完成并无前缀；第 01、03、04、05、08、09 组保留 `未完成-`。
- 已修复：
  - 直接预检入口漏加 `未完成-` 前缀；
  - `开始；结束 歌名 / 歌手` 被拆分后导致后续歌名整体错位；
  - 挑战演唱备注导致艺人字段解析失败；
  - EDL 帧在偏差比较前被丢弃；
  - ALE/EDL 行数不等时静默按位置继续。
  - 多条完整评论候选只按时间偏差选源，导致选中“时间略近但缺歌手”的评论；现在覆盖数相同时优先元数据完整度；
  - `アンコール` 被通用前缀清洗误删，导致歌名/歌手错位；
  - 标题末尾的平衡括号歌手（例如 `プロポーズ (なとり)`）被尾部装饰清理误删右括号；现在只剥离不匹配的闭括号；
  - 一整行只有多个时间戳的感想评论被误当成歌曲；现在三个及以上时间戳仍粘连时直接拒绝该候选；
  - 单个 ASR 已确认缺口只能手改最终 Markdown；现在支持按 `video_id + EDL event_number` 的 `comment_event_overrides.json`，并对缺失事件、冲突和不完整元数据失败关闭。
- mt55 已按 raw JSON 重新对齐：排除非 EDL 切片《犬のおまわりさん》，恢复 `Lovers`、两次 `ray` 到末尾《青春の輪郭》的 10 首。
- DOpus 活动 `Applications.dop` 已改为调用已安装 UserCommand，并补入独立“评论优先识别”按钮；本轮以代码链路黑盒通过为验收，GUI 点击由用户后续自行验收。
- `L9RMOuVzM8A` event 18 已用本地 Whisper medium 歌词与原作者页面交叉确认是 `rain stops, good-bye / におP feat.初音ミク`；该场现为 23/23，并保留 event 17/18 两次演唱。
- `j3TnVsrL4Xk` 的 4 个缺口已完成局部 ASR 并核验，现为 21/21；对应正式歌单已生成。
- `giyE03G1hdc` 的 3 个缺口已完成局部 ASR；event 96 已确认，event 81 和 95 因同歌词多版本仍保留待人工听伴奏，现为 31/33。
- `ScQcqcgRjO8` 的 18 个缺口已完成两批局部 ASR：18/18 个非空 SRT、失败 0；其中 16 首已由连续歌词唯一匹配并写入事件覆盖，event 12 和 18 仍待人工听音。
- 剩余 6 个视频的 103 个缺口已重新分组；优先使用现有 ASR 与评论元数据，再只对仍有本地切片的真实缺口运行 ASR。

## 验证证据

- 生产预检：`video_count=29`、`comment_complete_count=23`、`needs_check_count=6`；未完成视频共 198 段，`use_comment=95`、剩余 `needs_asr=103`。
- mini 黑盒 BAT：`video_count=29`、`comment_complete_count=23`、`needs_check_count=6`、`comment_song_total=450`、退出码 0；减少的 1 条是此前从裸时间戳感想评论误解析出的假歌曲。
- 正式歌单验证器：`VALIDATION_OK files=23 songs=358 root=E:\clip\a`。
- `tests/test_comment_precheck.py`：88 tests passed；全套：140 tests passed。
- `tests/test_cli.py`：27 tests passed。
- DOpus：仓库与已安装的 3 个相关 `.ouc` 字节一致；15 个仓库/安装 `.ouc` XML 全部可解析；活动 `Applications.dop` XML 可解析。

## 下一步

1. 人工听伴奏或做音频指纹确认 `giyE03G1hdc` event 81、95 与 `ScQcqcgRjO8` event 12、18；其余真实缺口继续按事件有界运行 ASR，再生成对应正式歌单。
2. DOpus GUI 正向点击不再作为本轮阻塞项；用户后续自行验收界面即可。
3. 本轮只提交相关代码、测试、验证器、工作流和目标文档；仓库没有 Git remote，无法 push。
