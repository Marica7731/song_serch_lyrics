# 目标：全量音频 ASR 与评论解析证据导出

## 目标与范围

- `全文件夹识别` 点击后按 ALE/EDL 的全部有效事件，一次性在外部工作区物化 WAV 并进入 ASR，不等待 DaVinci 视频切片。
- 原始评论缓存保留为 `youtube_comment_raw/<video_id>.info.json`；同时导出解析器实际读取的原文、全部解析候选、最终选择结果、ALE/EDL 事件和逐段判定。
- 生成机器可读 JSON 与便于人工比较的 Markdown，支持后续修正解析代码和积累训练样本。
- `全文件评论获取` 也生成同一套评论证据，但不启动 ASR。
- 更新常规工作流文档与 DOpus 静态链路校验。

## 禁止事项

- 本轮只修改代码、测试、文档和仓库内 DOpus 命令模板；不启动生产 ASR，不代点 DOpus GUI。
- 不删除或改写 `E:\clip\a` 的用户歌单、评论 raw JSON、ALE/EDL、视频或现有音频。
- 不在 `E:\clip\a` 生成 MKV/MP4 中间文件；音频默认写到 `E:\clip\_asr_work\a`。
- 不把解析候选当成最终歌名；审计产物只用于比较和训练。

## 验收条件

- 全量入口仍固定为 `--asr-mode all --asr-source audio_first --asr-audio-format wav`。
- 评论 raw、raw 文本提取、代码解析候选、选中候选、EDL/ALE 事件及逐段判定均有明确路径并写入审计 manifest。
- JSON 产物可稳定重跑、UTF-8 编码、字段有 schema 版本；Markdown 可直接查看原文与代码结果。
- 评论获取入口和全量入口均覆盖测试；Python 回归测试、语法检查及仓库 DOpus 静态契约测试通过。
- 只提交本轮相关文件；仓库无 remote 时明确记录未 push。

## 当前状态

- 已实现统一 `comment_audit` 产物，并接入评论获取、评论预检和全文件夹识别三个 CLI 路径。
- `全文件夹识别` 仓库模板固定传入 `--asr-mode all --asr-source audio_first --asr-audio-format wav`；默认 WAV 工作区位于生产根目录外。
- 原始抓取缓存、逐 raw parser 输出、最终选择、ALE/EDL 事件和逐段判定均写入带 SHA-256 与 schema 版本的审计文件。
- Python 语法检查通过；全量回归测试 `166/166` 通过；`git diff --check` 通过。
- 已安装 DOpus UserCommand 尚未覆盖为新仓库模板，安装态严格一致性检查因此失败；GUI 与安装态同步留给用户验证。
- 最终 diff 已审计并提交；未启动实际 ASR、未点击 DOpus GUI、未改写或删除 `E:\clip\a` 用户数据。
