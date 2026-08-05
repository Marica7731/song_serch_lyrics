# 目标：强制 GPT 输出可保存的 ASCII 英文 Markdown 歌单（2026-08-06）

## 目标与范围

- 本轮目标：修正 GPT 歌单生成提示词与生成入口，使网页 GPT 最终产物优先成为可下载的短 ASCII 英文 `.md` 文件；无法创建附件时，使用唯一一个四反引号 Markdown 代码块承载完整文件，禁止把正文拆散到聊天叙述中。
- 不改歌名、歌手、时间戳、评论 JSON、ALE/EDL 或 ASR 结果；本轮不重跑 ASR、评论抓取或 DaVinci。
- 由分控对话按既有内容先生成 `E:\clip\a` 的 5 个单视频歌单和 1 个 ASCII 英文名合并歌单；只核对文件结构、section 拼接和三段代码块数量，不做歌名歌手正确性复核。

- 基于 `D:\Download\vtuber_songlists_6groups` 的可识别结果，修正评论预检、合并 GPT、联网缺口搜歌三类提示词，避免把第一轮搜索失败误报成大范围未确认。
- 统一要求三轮搜索、两类独立来源、ASR 连续歌词/曲目命中和结构化检索账本；只有确实无唯一候选或证据冲突无法消解才保留 `未确定`。
- 保留既有生产约束：日文官方原标题、术力口 `P主 feat.音源`、时间戳不追加歌曲来源、评论和 GPT 答案只作候选。
- 不修改用户的 DOpus 按钮配置，不改 `E:\clip\a` 原始评论 JSON、ALE/EDL、ASR 原文或最终歌单内容。
- 先加入提示词回归测试，再运行目标测试、编译检查和 diff 审查；无 remote 时只提交本地，不伪称已推送。

### 本轮提示词验收

- `_build_merged_gpt_prompt`、`_build_merged_web_prompt_markdown` 和 `build_precheck_prompt` 都必须明确：附件名使用短 ASCII 英文名、聊天回退使用单一四反引号容器、正文内部保留标准 `text` 代码块、正文外不得出现解释性聊天文字。
- 回归断言必须覆盖“英文文件名不等于英文翻译”，避免把日文原标题/艺人名错误翻译成英文。
- 目标测试、`compileall`、`git diff --check` 通过后再提交；仓库无 remote 时不声称 push。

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
- 三类提示词都包含三轮检索、来源回退、同名排除、`status`/查询账本和严格未确认门槛。
- 缺口搜歌脚本能接收任意预检 JSON，并保留 ASR 头尾，不能只处理旧的三个特征码或截掉尾部副歌。
- 日文原标题、术力口 `feat.音源` 和“provisional 不得静默定稿”规则有回归断言。
- 目标单元测试、脚本测试、`compileall` 和 `git diff --check` 通过；用户 DOpus `.ouc` 修改仍未被 stage。

## 当前状态

- 正式仓库：`C:\Users\终焉\Documents\Codex\song_serch_lyrics`
- 分支：`song_serch_lyrics`
- 起始提交：`aabada3`（音频优先与联网核验流程修复）
- 已核对 `Timeline 141/142`：分别 223/69 个有效事件，共 292 个；18 个视频的 EDL event、source in/out、ALE 行均对齐。
- 已生成 18 份原始评论 JSON、`comment_audit` 清单和 raw-vs-parser 逐视频证据；153 段 raw 文本与代码读取数一致，292 个逐段判定，292 个 ALE `Source File Path` 全部可读。
- 外部工作区 manifest 为 `planned=completed=292`，最大音频时长误差 0.02325 秒；全量音频优先 ASR 已完成，最终退出码为 0，未等待 DaVinci。
- 发现并修复一处数字歌名解析偏差（`441 ／ miwa`）；未发现 ALE/EDL 错配。音频优先性能修复包括跳过重复 Demucs/人声分离、OpenAI Whisper 首轮贪心解码，以及质量重跑限为一次 auto 复核并避开不可用 large-v3。
- 已补充 `Source File Path` 审计字段、并行联网核验证据合并器和回归测试；全量单元测试 221/221 通过。
- 工作树已有 5 处与本轮无关的用户修改，必须保留且不纳入提交。

## 当前结果

- 音频优先全流程：18 个视频、292 个 EDL 事件，WAV/SRT 均已落在 `E:\clip\_asr_work\a`，不依赖 DaVinci。
- 上一轮 `E:\clip\a` 已按用户删除脏数据后收敛为 18 个视频、291 个有效事件、0 个未确认；该结果作为流程回归基线，不在本轮重新生成。
- 本轮已新增共享 `app/songfind/prompt_rules.py`，并接入评论预检、合并 GPT、合并网页 Markdown；缺口搜歌脚本已支持 `--precheck` 和更完整 ASR 片段。
- 已完成提示词/脚本/文档修改；222 个单元测试、compileall 与 `git diff --check` 均通过，待提交本地 commit；仓库无 remote，不 push、不发布。

## 收尾

1. 已完成目标测试、`git diff --check`、范围审查；提交本地 commit。
2. 仓库没有 remote，因此不 push、不发布；DOpus GUI 黑盒验证由用户自行执行。
