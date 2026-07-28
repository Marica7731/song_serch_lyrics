# 目标：按 Codex 标准流程生成 E:\clip\b 歌单

## 目标与范围

- 处理 `E:\clip\b` 中同 stem 的 ALE/EDL、视频目录及评论数据。
- 逐事件核对 ALE/EDL `src_in/src_out`、原始评论 JSON、解析器候选和选择结果。
- 评论只作为候选；歌名、歌手、术力口音源必须用独立网页 URL 核验。
- 评论缺口、时间戳冲突和确有同名歧义的无歌手项，使用目录外音频切片与 ASR 补齐。
- 生成每个视频一份三段式正式歌单及一份完整汇总，并通过生产验证器。

## 禁止事项

- 不等待 DaVinci 生成新的 MP4，不在 `E:\clip\b` 写入临时 WAV/MKV/MP4。
- 不把评论、ASR、智能体猜测或旧批次结果直接当作最终歌名。
- 不修改 ALE/EDL 来掩盖数量或时间戳错误。
- 不永久删除旧临时切片；不属于本轮且不可续跑的切片只允许移入 Windows 回收站。
- 不触碰当前工作树内与本轮无关的用户修改。
- 子智能体不得修改仓库、提交、推送、发布或删除数据。

## 验收条件

- ALE 与 EDL 数量、FPS、事件归属和 source 时间通过严格校验。
- `youtube_comment_raw` 与 `comment_audit` 保存 raw、解析结果、逐事件选择和差异证据。
- 外置工作区使用 `E:\clip\_asr_work\b`；manifest 的任务指纹、音频流、大小和时长完整。
- 所有已确认条目都有能对应歌名和歌手的独立 HTTP(S) URL。
- 术力口统一为 `P主 feat.音源`；歌单及时间戳索引不附作品或版本来源尾注。
- 每个 ALE/EDL 视频有且仅有一份正式歌单；完整汇总 section 数与视频数一致。
- `validate_final_songlists.py --require-all-videos`、相关测试、Python 编译检查和 `git diff --check` 通过。
- 若代码必须修复，只提交本轮相关文件；仓库没有远端时明确报告无法 push/发布。

## 当前状态

- WSL `Ubuntu-24.04` 已恢复并运行。
- 正式仓库为 `C:\Users\终焉\Documents\Codex\song_serch_lyrics`，分支 `song_serch_lyrics`，HEAD `a52441e`；仓库未配置远端。
- `G:\codex-work` 当前没有本项目副本，因此本轮复用现有正式工作树，不新建 clone/worktree。
- 工作树已有与本轮无关修改：`data/indexes/songs.json`、`data/test_inputs.txt`、一个 DOpus `.ouc`、`run_files_transcribe.bat`、`run_folder_transcribe.bat`；必须保留。
- `Timeline 136.ale/.edl` 已严格核对：32 个连续事件，`M1QCGhjZcS8` 25 段、`QGK_NSMRAP8` 7 段，FPS 与 source in/out 对齐，无忽略事件。
- 评论 raw、解析结果和差异审计已写入 `E:\clip\b\youtube_comment_raw` 与 `E:\clip\b\comment_audit`；评论仅作为候选。
- 未等待 DaVinci：在 `E:\clip\_asr_work\b` 物化并验证 25/25 个 WAV，最大时长误差 `0.000021s`；ASR 25/25 完成并生成 4 组网页搜歌提示词。
- 事件 #22 已单独强制日语重跑 ASR，结果仍不足以取得独立曲名来源，因此按门禁保留 `未确认 - 未确认`；其余 31 段均已用独立网页 URL 核实。
- 已生成 2 份单场歌单和 `E:\clip\b\歌单_[2026-07-29]_VTuber_完整汇总.md`；验证结果 `files=2 songs=32 unconfirmed=1 ignored_edl_events=0`。
- 修复音频物化脚本在 GBK 控制台输出日文路径时崩溃的问题；`comment-songlist-mini` 现在默认写出 `comment-mini-latest.json`，文档与实际命令一致。
- 全量回归 `207/207`、Python 编译检查及本轮文件的 `git diff --check` 均通过。

## 下一步

1. 只提交本轮相关代码、测试、工作流文档和 goal；保留所有无关用户修改。
2. 仓库没有远端，因此完成本地提交后明确报告未 push、未发布。
3. DOpus GUI 按钮黑盒验证仍按用户要求由用户自行执行。
