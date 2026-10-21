# Timeline36 ASR 输出与门禁核查

核查日期：2026-10-16（Asia/Taipei）

本轮运行：`20261015T205138_Timeline36_61848`

模型：MOSS Q4Mix-v2

## 已核实的产出数量

ASR 清单要求 186 个切片。最终分布式回执记载 `completed_count=185`、`quality_passed_count=171`、`low_quality_evidence_count=14`、`remaining_task_ids=1`。逐项检查这 14 个 `low_quality_evidence` 对应的最终 SRT，14 份都存在并含有时间戳字幕段；缺失项只有 `V1-0138_VlOs6c77jIU.wav`。

因此，“171 条”是门禁通过数，不是实际生成 SRT 的数量。实际有 185 份带时间戳正文的 SRT；其中 14 份被质量启发式标为弱证据，另 1 份没有生成 SRT。

## 14 份被门禁标弱的 SRT

下表的原因来自 `asr_wrapper_console.log` 中的逐项门禁记录；段数由对应最终 SRT 的时间区间计数。原因是启发式标签，不等同于与官方歌词逐字/读音对比后的准确率结论。

| 切片 | 门禁标签 | SRT 时间段数 |
|---|---|---:|
| `V1-0020_MSlCD1TGqiE.wav` | `repeated_phrase` | 78 |
| `V1-0032_Ow8Nzfiad6k.wav` | `repeated_phrase` | 77 |
| `V1-0041_Ow8Nzfiad6k.wav` | `mixed_foreign_noise` | 56 |
| `V1-0050_Ow8Nzfiad6k.wav` | `mixed_foreign_noise` | 63 |
| `V1-0052_Ow8Nzfiad6k.wav` | `repeated_phrase` | 76 |
| `V1-0055_Ow8Nzfiad6k.wav` | `mixed_foreign_noise` | 53 |
| `V1-0056_Ow8Nzfiad6k.wav` | `mixed_foreign_noise` | 45 |
| `V1-0057_Ow8Nzfiad6k.wav` | `mixed_foreign_noise` | 20 |
| `V1-0061_Ow8Nzfiad6k.wav` | `repeated_phrase` | 72 |
| `V1-0076_bA7oVacBruQ.wav` | `mixed_foreign_noise` | 48 |
| `V1-0083_RA-jwd8B4xY.wav` | `repeated_phrase` | 34 |
| `V1-0086_RA-jwd8B4xY.wav` | `low_japanese_ratio` | 80 |
| `V1-0108_iKffRAFnBi8.wav` | `repeated_phrase` | 37 |
| `V1-0166_Roa7xl78Fnc.wav` | `mixed_foreign_noise` | 43 |

标签分布为：7 条 `mixed_foreign_noise`、6 条 `repeated_phrase`、1 条 `low_japanese_ratio`。证据可以确定这 14 条不是“没有跑出内容”；也可以确定将其作为缺失项反复重跑是错误的门禁/续跑行为。现有回执没有把这 14 条逐一对照官方歌词和对应音频，所以不能据此宣称 14 条内容都准确，也不能宣称 14 条内容都低准确率。需要用官方歌词读音和音频覆盖逐条评分，才能判断正文质量。

## 唯一没有 SRT 的切片

缺失任务为 `V1-0138_VlOs6c77jIU.wav`，音频时长 232.217 秒。归档提示词把该切片对应的评论候选列为“創造 / 星野源”；这只是来源映射线索，不作为转写正确性的真值。

运行日志记录 MOSS 主识别没有返回可解析的时间戳段；后续同语言复核及一次 `language=auto` 复核仍没有时间戳段，因此没有 SRT 文件。代码中的 `text` 是从解析出的时间戳段拼接而成；若解析结果为空，传回的 `text` 也为空。底层原始 `transcript_markers` 虽会在进程内返回，但失败路径没有将它落盘，现有日志和回执不能证明原始模型输出究竟是空字符串，还是含有未被时间戳解析器识别的文字。

所以可下的结论是：**没有可用的带时间戳转写正文，SRT 未生成。** 现有证据不能进一步断言“音频没有歌词”“模型完全不支持这段音频”，也不能断言“其实识别出了完整歌词、只是时间戳丢了”。要回答这两种情况，必须有原始模型输出或独立候选对同一切片的结果；不能把空 SRT解释成音频无歌词。

## 耗时与续跑影响

- attempt 1：79.45 分钟，终态为 15 项未通过；当时已有 185 份带时间戳 SRT，其中 14 份被标弱，1 份缺失。
- 后续 attempt 2–6 又处理这些门禁未接受项；attempt 6 的持久化清单实际把 14 份既有弱 SRT 和 1 份缺失项全部重新投递，没有产生新的可接受结果。
- 六个 attempt 的逐项 `elapsed_minutes` 相加为 117.55 分钟；现有候选报告写为 117.94 分钟，二者相差 0.39 分钟。计时 JSON 本身记录的 attempt 1 ASR 子阶段为 77.22 分钟，attempt 1 外层计时为 79.45 分钟。按首个 attempt 开始至 attempt 6 结束计算，墙钟为 128.17 分钟。后续报告应分别保留这些口径，不把它们混称为同一个“ASR 时长”。

因此，说“跑了约 118–122 分钟却一条都没跑出来”不符合文件事实：14 项早已产生带时间戳的 SRT，真正没有 SRT 的是 1 项。与此同时，这轮耗时严重超出预期也成立：重跑 14 条没有改善输出，且唯一缺失项仍未解决；128.18 分钟不能作为合格完成时间。

## 证据位置

- 计数、任务 ID、SRT 路径：`run_artifacts/timeline_sop_runs/20261015T205138_Timeline36_61848/asr_work/distributed_asr_run.json`
- 各次尝试和时间：`run_artifacts/timeline_sop_runs/20261015T205138_Timeline36_61848/asr_attempt_timing.json`
- 门禁原因及无时间戳错误：`run_artifacts/timeline_sop_runs/20261015T205138_Timeline36_61848/logs/asr_wrapper_console.log`
- 最终 SRT：同一运行目录下各切片目录中的 `_lyrics_compare/srt/`
- 解析和失败处理：`scripts/moss_capi_worker.py`、`scripts/moss_capi_common.py`、`app/lyrics/asr_runner.py`
