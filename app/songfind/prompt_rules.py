"""Shared online-search gates used by every song-identification prompt."""

from __future__ import annotations


# Keep this rule set in one place so the comment-precheck, merged GPT prompt,
# and gap-only search prompt cannot silently drift into different standards.
ONLINE_SEARCH_LADDER_RULES: tuple[str, ...] = (
    "联网核验门槛：在写 `未确定` 前，必须至少完成三轮检索、至少两类独立来源；第一轮无官网结果不能直接结束。",
    "第一轮用精确歌名（含评论候选歌手/P主）+ 视频特征码、频道或投稿者搜索；第二轮从 ASR 抽取 6-12 个连续且不常见的歌词词组，用引号搜索并加候选歌手/语言；第三轮分别尝试日文原题、假名、常见罗马字/英文变体，并补充平台或作者投稿关键词。",
    "可接受的独立身份来源包括作者/歌手的 YouTube 或 Niconico 投稿、发行商或音乐平台明确曲目页、歌词库、VocaDB、可信曲目/歌切档案。没有独立歌词页不等于没有结果：页面必须明确显示具体歌名与艺人；空搜索页、仅相似标题、仅评论或仅视频特征码不能算证据。",
    "短歌名、缺歌手、韩/中/英混合、ASR 只有一行或语言识别异常时，必须先做语言变体、作者/频道、歌词片段和平台检索；能排除同名歧义且来源与 ASR 不冲突时直接补全歌手，不得批量标未确定。",
    "已有 GPT、评论或其他智能体答案只能作候选；可以复用其中的明确曲名、歌手和 URL，但仍要对照 ASR/EDL 片段并检查日文原标题、术力口音源和同名冲突。",
    "每条核验记录必须返回 `status=confirmed|provisional|unresolved`、至少 3 组实际查询、命中的 URL、命中歌词或曲目原文、排除的同名候选；只有三轮均无唯一候选，或证据互相冲突且无法消解时，才允许 `unresolved`/`未确定`。",
)


ONLINE_SEARCH_RESULT_RULES: tuple[str, ...] = (
    "最终已确认条目必须给出至少 1 个实际命中的独立 URL 和一句歌词/曲目原文命中说明；`provisional` 不能直接写进无备注的最终歌单。",
    "未确定条目必须同时列出三轮查询、命中/排除结果和未决原因，不能只写‘搜不到’、‘ASR 不清楚’或‘没有官网’。",
)
