"""Shared web-search rules used by every song-identification prompt."""

from __future__ import annotations


# Keep this rule set in one place so the comment-precheck, merged GPT prompt,
# and gap-only prompt cannot silently drift into different standards.  Search
# pages help the model decide identities, but the user-facing result is only a
# playlist; URLs, query logs, and evidence essays are deliberately excluded.
JAPANESE_LYRIC_SEARCH_RULE = (
    "需要用日文歌词确认曲目时，挑选 2 到 4 句有辨识度的连续歌词分别精确搜索，并明确查歌ネット（包括 Global 页面）、其他歌词站和普通网页。没有命中只表示本次检索未找到；必须区分页面未收录、当前无法访问和没有可检索歌词，不能把其中一种推断成另外两种。"
)

FEATURED_ARTIST_FORMAT_RULE = (
    "确认曲名、主艺人与真正的客演者后，最终歌单统一把客演者放进歌手字段，格式为 `歌名 - 主艺人 feat. 客演者`；"
    "官方发行页即使把客演写在曲名里或括号中，也不要把它留在歌名字段，更不能丢掉主艺人或客演者。"
    "例如官方曲名 `春を待つ (feat. 倚水)`、艺人 `Islet`，最终写成 `春を待つ - Islet feat. 倚水`；"
    "`紋白蝶 feat.石原慎也(Saucy Dog) - 東京スカパラダイスオーケストラ` 应写成 "
    "`紋白蝶 - 東京スカパラダイスオーケストラ feat.石原慎也(Saucy Dog)`。"
    "这里只规范客演字段位置，不删除曲名中其他属于正式原标题的括号；普通合作艺人没有客演证据时不要硬写 `feat.`。"
)

ONLINE_SEARCH_LADDER_RULES: tuple[str, ...] = (
    "请自行联网搜索歌名与歌手；可以使用歌词站、音乐平台、视频投稿、曲目数据库、歌切档案或其他具有合理置信度的页面，不要求官网，也不要求固定来源数量。",
    "优先把评论候选、ASR 连续歌词、日文原题/假名/罗马字变体组合搜索；短歌名、缺歌手或混合语言时再检查同名歌曲和音源，避免因为首轮没命中就批量写未确定。",
    JAPANESE_LYRIC_SEARCH_RULE,
    "网页结果只用于内部判断。输出前仍要检查日文原标题、正式艺人写法、术力口 `P主 feat.音源` 和明显同名冲突；不要把翻唱者、直播主或频道名当作原唱。",
    "只在相关搜索后仍没有合理候选，或多个候选与 ASR/评论互相冲突且无法区分时写 `未确定`；不要为了追求官方链接而扩大未确定范围。",
    FEATURED_ARTIST_FORMAT_RULE,
    "来源证据分档：官方投稿说明、官网、正式发行页（KARENT、流媒体配信页等）可作最终署名依据；VocaDB、初音ミク Wiki 等数据库可验证术力口身份；评论区、歌切档案、他人整理歌单只能用于发现候选，不得作为最终署名依据。",
)


ONLINE_SEARCH_RESULT_RULES: tuple[str, ...] = (
    "最终结果只输出规定格式的歌单，不附 URL、来源名、查询记录、引用编号、证据表或核验散文。",
    "确实无法判断的条目在主歌单和两段索引中统一写 `未确定 - 未确定` / `未确定 / 未确定`；不要另加搜索过程或人工核对章节。",
)
