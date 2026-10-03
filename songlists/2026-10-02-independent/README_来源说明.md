# 2026-10-02 独立歌单来源说明

- 输出：17 个单视频 Markdown、1 个合并 Markdown，共 328 首。
- 原始时间轴：`published_prompts/2026-10-02/a/网页版GPT大搜歌提示词.md`
- 主要证据：EDL/ALE 时间轴、328 行 ASR 库存、ASR 歌词检索候选、公开曲目信息、独立外部搜索。
- 评论区/简介只作为最低优先级候选；只有经 ASR 或独立外部检索确认后才进入定稿。
- 识别阶段未读取历史 GPT 歌单。`gpt_comparison.*` 仅在独立结果封存并完成校验后生成。
- 独立证据分布：ASR 主证 147、ASR 命中评论歌手交叉 66、独立外部检索 31、独立评论核验 21、仅评论候选 63。
- 最终校验：18 个文件命名通过，17 sections / 328 songs，三段身份与时间一致，328 个 `(video_id, slice_id)` 复合键唯一，未确定 0；`event_number` 仅用于三段序号和 EDL 对齐。
- 最终历史盲对比：51 行差异；未使用历史结果反向覆盖独立 decisions。

生成与复核脚本：

- `scripts/build_independent_asr_inventory.py`
- `scripts/build_asr_lyric_candidates.py`
- `scripts/build_independent_songlists.py`
- `scripts/compare_independent_songlists.py`
- `evidence/2026-10-02_第01组/independent/external_identity_verification.md`
