# 歌曲首尾校准

发布 B 站时间戳时，按钮将完整歌单交给 WDC。长歌单按歌曲行拆分，首段发主评论，其余段落发在同一条评论下。

DOpus 的 ASR时间戳批量识别和单 BV 共用 `build_songlist`。生成新歌单时，程序读取本轮原始单声道 16 kHz WAV，在 GPT 已确认的起点前和终点后各搜索约 42 秒，向曲内最多搜索约 2 秒。根据讲话与音乐的概率变化、能量和频谱起音微调。起点向下取整，终点向上取整。评论沿用歌单起点。

只有起点的条目仍只给起点。候选跨过明显谈话、会导致相邻曲目重叠或音乐变化不足时保留原值。背景音乐、清唱和无缝串烧仍可能误判。已通过哈希校验的歌单沿用既有回执，不重新提交。

在运行目录的 `songlist_receipt.json` 查看 `music_boundary.songs`。按原曲序列出原始秒数 original、检测秒数 detected 和实际采用的秒数 applied。null 表示没有可靠候选。模型不可用时保留原歌单时间并记录原因。

全文件夹识别、评论优先及时间线 SOP 走音频物化时，在 `materialized_audio_slices.json` 旁生成 `music_boundary_report.json`。读取原素材切点两侧各约 12 秒，按 video_id 和 event_number 对照。delta_seconds 为检测点减原 EDL 源时间，正值表示建议向后移。报告仅供复核，不修改 EDL、分 P、切片或渲染。相同计划可复用报告。

## Windows 环境

使用按钮的 Python 3.11 环境，需有支持 CUDA 的 PyTorch、onnx、NumPy 和 SciPy。以 PyTorch CUDA 执行固定模型，无需更换 ONNX Runtime。默认模型路径为 `G:\codex-work\asr_candidate_bench\models\keras_speech_music_cnn.onnx`，可用 `SONG_BOUNDARY_MODEL` 指定已有文件。

模型来自 [OneClickSegmenter-CUDA 的 ONNX 导出](https://github.com/4O4NtFd/OneClickSegmenter-CUDA/tree/main/models)，原模型为 [inaSpeechSegmenter](https://github.com/ina-foss/inaSpeechSegmenter) 的 SpeechMusic CNN，Copyright (c) 2018 Ina (David Doukhan)，MIT。权重不随仓库发布。加载前校验 SHA-256 为 `2c583f765a5d8b084baa4df7d499ec14519a541cfca860fabb00de883c306031`。

## 可选独立对照：CED-mini + 立体声 Mid/Side 排查漏歌与前奏

针对 4 场约 6 小时 16 分钟歌枠的实测表明，独立运行的 `CED-mini` + 双声道 Mid/Side 分段（MIT 来源 `eXl5eQ/youtube-song-segmenter`，已移植到 `G:\codex-work\auto_karaoke_clip_sop\scripts\blind_segmenter.py`）耗时约 159 秒，适合作为现有 **Whisper-JA 760M + GPT 盲测定稿 + SpeechMusic CNN 校准** 的**只读对照工具**：

- 入口模块：`app/songfind/ced_cross_check.py`（单元测试：`tests/test_ced_cross_check.py`）。
- 仅在提供**真实双声道音频**（`channels >= 2`）时运行；单声道 WAV 会明确跳过，不复制成假双声道。
- 仅输出复核提示（`missed_song_candidates` 漏歌候选、`intro_outro_diffs` 前后奏差异、`possible_spoken_truncations` 曲中说白截断短段），**不自动改动歌单时间戳或替换 GPT 认歌**。
