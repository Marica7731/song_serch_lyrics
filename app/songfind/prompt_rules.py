"""Shared web-search rules used by every song-identification prompt."""

from __future__ import annotations


# Keep this rule set in one place so the comment-precheck, merged GPT prompt,
# and gap-only prompt cannot silently drift into different standards.  Search
# pages help the model decide identities, but the user-facing result is only a
# playlist; URLs, query logs, and evidence essays are deliberately excluded.
ONLINE_SEARCH_LADDER_RULES: tuple[str, ...] = (
    "请自行联网搜索歌名与歌手；可以使用歌词站、音乐平台、视频投稿、曲目数据库、歌切档案或其他具有合理置信度的页面，不要求官网，也不要求固定来源数量。",
    "优先把评论候选、ASR 连续歌词、日文原题/假名/罗马字变体组合搜索；短歌名、缺歌手或混合语言时再检查同名歌曲和音源，避免因为首轮没命中就批量写未确定。",
    "网页结果只用于内部判断。输出前仍要检查日文原标题、正式艺人写法、术力口 `P主 feat.音源` 和明显同名冲突；不要把翻唱者、直播主或频道名当作原唱。",
    "只在相关搜索后仍没有合理候选，或多个候选与 ASR/评论互相冲突且无法区分时写 `未确定`；不要为了追求官方链接而扩大未确定范围。",
)


ONLINE_SEARCH_RESULT_RULES: tuple[str, ...] = (
    "最终结果只输出规定格式的歌单，不附 URL、来源名、查询记录、引用编号、证据表或核验散文。",
    "确实无法判断的条目在主歌单和两段索引中统一写 `未确定 - 未确定` / `未确定 / 未确定`；不要另加搜索过程或人工核对章节。",
)
