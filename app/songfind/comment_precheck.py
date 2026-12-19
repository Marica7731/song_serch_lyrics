"""YouTube comment timestamp precheck for large web-GPT song prompts."""
from __future__ import annotations

import json
import hashlib
import html
import re
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Collection

from app.songfind.prompt_rules import ONLINE_SEARCH_LADDER_RULES, ONLINE_SEARCH_RESULT_RULES
from app.songfind.short_slice_policy import MINIMUM_ASR_SLICE_SECONDS


STANDARD_VIDEO_FOLDER_RE = re.compile(r"\[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<id>[A-Za-z0-9_-]{11})\]")
LOOSE_VIDEO_ID_RE = re.compile(r"\[(?P<id>[A-Za-z0-9_-]{11})\]")
DATE_RE = re.compile(r"\[(?P<date>\d{4}-\d{2}-\d{2}|\d{8})\]")
EDL_EVENT_RE = re.compile(
    r"^\s*(?P<num>\d{3,})\s+\S+\s+\S+\s+\S+\s+"
    r"(?P<src_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<src_out>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<rec_in>\d{2}:\d{2}:\d{2}:\d{2})\s+"
    r"(?P<rec_out>\d{2}:\d{2}:\d{2}:\d{2})"
)
TIMESTAMP_RE = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
INDEX_RE = re.compile(
    r"^\s*(?:"
    r"[⟦［\[]\s*#?[\d０-９]{1,3}\s*[⟧］\]]\s*"
    r"|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]\s*"
    r"|[#＃]?[\d０-９]{1,3}[)）、:：]\s*"
    r"|[#＃][\d０-９]{1,3}[.．]\s*"
    r"|[\d０-９]{2,3}[.．]\s*"
    r"|[\d０-９][.．](?!\d)\s*"
    r"|[#＃]?[\d０-９]{1,3}\s+"
    r")"
)
TIMESTAMP_TOKEN_RE = re.compile(r"(?<!\d)(?:[\[【(（]\s*)?\d{1,2}:\d{2}(?::\d{2})?(?:\s*[\]】)）])?(?!\d)")
BRACKET_OPEN = "([{（［【「『"
BRACKET_CLOSE = ")]}）］】」』"
SEPARATOR_CHARS = "/／|｜￤∣丨"
ASR_PROMPT_STATUS_PREFIX = "__ASR_STATUS__:"
TERMINAL_LOW_QUALITY_STATUS = "ASR \u5b8c\u6210\uff08\u542b\u4f4e\u8d28\u91cf\u5931\u8d25\u8bc1\u636e\uff09"
INCOMPLETE_PRECHECK_PREFIX = "未完成-"
COMMENT_ARTIST_OVERRIDES_FILE = "comment_artist_overrides.json"
COMMENT_EVENT_OVERRIDES_FILE = "comment_event_overrides.json"
COMMENT_TITLE_REVIEWS_FILE = "comment_title_reviews.json"
IGNORED_EDL_EVENTS_FILE_NAMES = (
    "ignore_edl_events.txt",
    "ignored_edl_events.txt",
    "忽略EDL事件.txt",
)
IGNORED_SMALL_SLICE_MAX_SECONDS = MINIMUM_ASR_SLICE_SECONDS

# Known overseas-store localizations and romaji aliases that must never enter a
# Japanese-original final songlist. This is deliberately an exact table:
# official Japanese titles such as "IRIS OUT" legitimately use Latin letters.
NONCANONICAL_LOCALIZED_SONG_IDENTITIES = {
    ("show", "ado"): ("唱", "Ado"),
    ("the blessing", "yoasobi"): ("祝福", "YOASOBI"),
    ("peace sign", "kenshi yonezu"): ("ピースサイン", "米津玄師"),
    ("peace sign", "米津玄師"): ("ピースサイン", "米津玄師"),
    ("scar", "tatsuya kitani"): ("スカー", "キタニタツヤ"),
    ("scar", "キタニタツヤ"): ("スカー", "キタニタツヤ"),
    ("where our blue is", "tatsuya kitani"): ("青のすみか", "キタニタツヤ"),
    ("where our blue is", "キタニタツヤ"): ("青のすみか", "キタニタツヤ"),
    ("always be with you xd", "tatsuya kitani"): ("ずうっといっしょ！", "キタニタツヤ"),
    ("always be with you xd", "キタニタツヤ"): ("ずうっといっしょ！", "キタニタツヤ"),
    ("kaikai kitan", "eve"): ("廻廻奇譚", "Eve"),
    ("akuma no ko", "ai higuchi"): ("悪魔の子", "ヒグチアイ"),
    ("akuma no ko", "ヒグチアイ"): ("悪魔の子", "ヒグチアイ"),
    ("departures ~anata ni okuru ai no uta~", "egoist"): (
        "Departures ～あなたにおくるアイの歌～",
        "EGOIST",
    ),
    ("namae no nai kaibutsu", "egoist"): ("名前のない怪物", "EGOIST"),
}

SYNTH_ARTIST_COMPLETIONS = {
    ("病名恋ワズライ", "HoneyWorks"): "HoneyWorks feat.GUMI",
    ("みむかゥわナイストライ", "ぬぬぬぬぬぬぬぬぬぬぬぬぬぬぬぬ"): "ぬぬぬぬぬぬぬぬぬぬぬぬぬぬぬぬ feat.初音ミク",
    ("千本桜", "黒うさP"): "黒うさP feat.初音ミク",
    ("シャルル", "バルーン"): "バルーン feat.flower",
    ("パメラ", "須田景凪"): "バルーン feat.flower",
    ("ダブルラリアット", "アゴアニキp"): "アゴアニキ feat.巡音ルカ",
    ("サンドリヨン 10th Anniversary", "シグナルp"): "Dios/シグナルP feat.初音ミク・KAITO",
    ("カガリビト", "millstones"): "millstones feat.初音ミク",
    ("臨界ダイバー", "うみろ(こじろー)"): "うみろ(こじろー) feat.flower",
    ("抜錨", "ナナホシ管弦楽団"): "ナナホシ管弦楽団 feat.巡音ルカ",
    ("テオ", "omoi"): "Omoi feat.初音ミク",
    ("1925", "t-pocket"): "T-POCKET feat.初音ミク",
    ("1925", "冨田悠斗(とみー/t-pocket)"): "T-POCKET feat.初音ミク",
    ("蜜月アン・ドゥ・トロワ", "dateken"): "DATEKEN feat.鏡音リン",
    ("rain stops, good-bye", "におp"): "におP feat.初音ミク",
    ("ハチスは夏に背を向けて", "メル"): "メル feat.IA",
    ("さようなら、花泥棒さん", "メル"): "メル feat.初音ミク",
    ("flos", "r sound design"): "R Sound Design feat.初音ミク",
    ("ロミオとシンデレラ", "doriko"): "doriko feat.初音ミク",
    ("ワールド・ランプシェード", "buzzg"): "buzzG feat.GUMI",
    ("しわ", "buzzg"): "buzzG feat.GUMI",
    ("heal me", "*luna"): "*Luna feat.マクネナナ",
    ("君の神様になりたい。", "カンザキイオリ"): "カンザキイオリ feat.初音ミク",
    ("深海少女", "ゆうゆ"): "ゆうゆ feat.初音ミク",
    ("ドレミファロンド", "40mp"): "40mP feat.初音ミク",
    ("あの夏のいつかは", "*luna"): "*Luna feat.音街ウナ・鏡音レン",
    ("アスノヨゾラ哨戒班", "orangestar"): "Orangestar feat.IA",
    ("8.32", "*luna"): "*Luna feat.flower",
    ("あの夏が飽和する。", "カンザキイオリ"): "カンザキイオリ feat.鏡音レン",
    ("ハロ/ハワユ", "ナノウ"): "ナノウ feat.初音ミク",
    ("ハロ／ハワユ", "ナノウ"): "ナノウ feat.初音ミク",
    ("六兆年と一夜物語", "kemu"): "kemu feat.IA",
    ("サマータイムレコード", "じん"): "じん feat.IA",
    ("Surges", "orangestar"): "Orangestar feat.IA",
    ("雨き声残響", "orangestar"): "Orangestar feat.IA",
    ("サリシノハラ", "みきとp"): "みきとP feat.初音ミク",
    ("サリシノハラ - piano ver.", "みきとp"): "みきとP feat.初音ミク",
    ("サリシノハラ - Piano Ver.", "みきとp"): "みきとP feat.初音ミク",
    ("トリノコシティ", "40mp"): "40mP feat.初音ミク",
    ("からくりピエロ", "40mp"): "40mP feat.初音ミク",
    ("恋愛裁判", "40mp"): "40mP feat.初音ミク",
    ("ラプンツェル", "nbuna"): "n-buna feat.初音ミク",
    ("夜明けと蛍", "nbuna"): "n-buna feat.初音ミク",
    ("ウミユリ海底譚", "nbuna"): "n-buna feat.初音ミク",
    ("ウミユリ海底譚", "ナブナ"): "n-buna feat.初音ミク",
    ("メリュー", "nbuna"): "n-buna feat.初音ミク",
    ("アイロニ", "すこっぷ"): "すこっぷ feat.初音ミク",
    ("夢町コントラスト", "電ポルp"): "電ポルP feat.GUMI",
    ("モニタリング", "deco*27"): "DECO*27 feat.初音ミク",
    ("夏に去りし君を想フ", "baker"): "baker feat.歌愛ユキ",
    ("シリョクケンサ", "40mp"): "40mP feat.GUMI",
    ("妄想感傷代償連盟", "deco*27"): "DECO*27 feat.初音ミク",
    ("just a game", "takamatt"): "takamatt feat.GUMI",
    ("ワールドイズマイン", "ryo"): "ryo(supercell) feat.初音ミク",
    ("ワールドイズマイン", "supercell"): "ryo(supercell) feat.初音ミク",
    ("ローリンガール", "wowaka"): "wowaka feat.初音ミク",
    ("メルト", "ryo"): "ryo(supercell) feat.初音ミク",
    ("メルト", "supercell"): "ryo(supercell) feat.初音ミク",
    ("odds&ends", "ryo"): "ryo(supercell) feat.初音ミク",
    ("odds&ends", "ryo(supercell)"): "ryo(supercell) feat.初音ミク",
    ("odds&ends", "supercell"): "ryo(supercell) feat.初音ミク",
    ("calc.", "ジミーサムp"): "ジミーサムP feat.初音ミク",
    ("Calc.", "ジミーサムp"): "ジミーサムP feat.初音ミク",
    ("少女レイ", "みきとp"): "みきとP feat.初音ミク",
    ("mrs. pumpkinの滑稽な夢", "ハチ"): "ハチ feat.初音ミク",
    ("Mrs. Pumpkinの滑稽な夢", "ハチ"): "ハチ feat.初音ミク",
    ("神っぽいな", "ピノキオピー"): "ピノキオピー feat.初音ミク",
    ("アストロノーツ", "ぽわぽわp"): "ぽわぽわP feat.初音ミク",
    ("アストロノーツ", "椎名もた"): "椎名もた(ぽわぽわP) feat.初音ミク",
    ("henceforth", "orangestar"): "Orangestar feat.IA",
    ("Hanceforth", "orangestar"): "Orangestar feat.IA",
    ("快晴", "orangestar"): "Orangestar feat.IA",
    ("とても素敵な六月でした", "eight"): "Eight feat.初音ミク",
    ("夜もすがら君想ふ", "西沢さんp"): "TOKOTOKO(西沢さんP) feat.GUMI",
    ("夜もすがら君想ふ", "tokotoko(西沢さんp)"): "TOKOTOKO(西沢さんP) feat.GUMI",
    ("夕景イエスタデイ", "じん"): "じん feat.IA",
    ("ワンダーランドと羊の歌", "ハチ"): "ハチ feat.初音ミク",
    ("自由に捕らわれる。", "カンザキイオリ"): "カンザキイオリ feat.初音ミク",
    ("glow", "keeno"): "keeno feat.初音ミク",
    ("翡翠のまち", "メル"): "メル feat.初音ミク",
    ("深海のリトルクライ", "sasakureuk"): "sasakure.UK feat.土岐麻子",
    ("深海のリトルクライ", "sasakure.uk"): "sasakure.UK feat.土岐麻子",
    ("No Logic", "ジミーサムp"): "ジミーサムP feat.巡音ルカ",
    ("Starduster", "ジミーサムp"): "ジミーサムP feat.初音ミク",
    ("夜明けと蛍 - Piano Ver.", "nbuna"): "n-buna feat.初音ミク",
    ("背景、夏に溺れる", "nbuna"): "n-buna feat.初音ミク",
    ("拝啓、夏に溺れる", "nbuna"): "n-buna feat.初音ミク",
    ("プロポーズ", "内緒のピアス"): "内緒のピアス feat.可不",
    ("アンノウン・マザーグース", "wowaka"): "wowaka feat.初音ミク",
    ("心壊サミット", "deco*27"): "DECO*27 feat.初音ミク",
    ("命に嫌われている", "カンザキイオリ"): "カンザキイオリ feat.初音ミク",
    ("命に嫌われている。", "カンザキイオリ"): "カンザキイオリ feat.初音ミク",
    ("ラヴィ", "すりぃ"): "すりぃ feat.鏡音レン",
    ("妄想スケッチ", "40mp"): "40mP feat.初音ミク",
    ("キャットフード", "doriko"): "doriko feat.初音ミク",
    ("ピエロ", "kei"): "KEI feat.初音ミク",
    ("ビエロ", "kei"): "KEI feat.初音ミク",
    ("地球最後の告白を", "kemu"): "kemu feat.GUMI",
    ("Fire◎Flower", "absorb"): "halyosy feat.鏡音レン",
    ("Fire◎Flower", "halyosy(absorb)"): "halyosy feat.鏡音レン",
    ("脱法ロック", "neru"): "Neru feat.鏡音レン",
    ("或る化け猫の恋物語", "nem"): "Nem feat.鏡音レン",
    ("カゲロウデイズ", "じん"): "じん feat.初音ミク",
    ("カダロウデイズ", "じん"): "じん feat.初音ミク",
    ("チルドレンレコード", "じん"): "じん feat.IA",
    ("夜咄ディセイブ", "じん"): "じん feat.IA",
    ("夜話ディセイブ", "じん"): "じん feat.IA",
    ("如月アテンション", "じん"): "じん feat.IA",
    ("空想フォレスト", "じん"): "じん feat.IA",
    ("アヤノの幸福理論", "じん"): "じん feat.IA",
    ("ロスタイムメモリー", "じん"): "じん feat.IA",
    ("独りんぼエンヴィー", "電ポルp"): "電ポルP feat.初音ミク",
    ("独りんぼエンヴィー - Piano Ver.", "電ポルp"): "電ポルP feat.初音ミク",
    ("独りんぼエンヴィー -Piano Ver.", "電ポルp"): "電ポルP feat.初音ミク",
    ("独りんぼエンビィー", "電ポルp"): "電ポルP feat.初音ミク",
    ("曖昧劣情Lover", "電ポルp"): "電ポルP feat.flower",
    ("Lap Tap Love", "電ポルp"): "電ポルP feat.初音ミク",
    ("従属ふりったー", "電ポルp"): "電ポルP feat.初音ミク",
    ("心象カスケード", "電ポルp"): "電ポルP feat.flower",
    ("トエト", "トラボルタ"): "トラボルタ feat.巡音ルカ",
    ("Just Be Friends", "dixieflatline"): "Dixie Flatline feat.巡音ルカ",
    ("フラジール", "ぬゆり"): "ぬゆり feat.GUMI",
    ("クイーンオブハート", "奏音69"): "奏音69 feat.巡音ルカ",
    ("回る空うさぎ", "orangestar"): "Orangestar feat.初音ミク",
    ("Alice in 冷凍庫", "orangestar"): "Orangestar feat.IA",
    ("僕は初音ミクとキスをした", "みきとp"): "みきとP feat.初音ミク",
    ("京都ダ菓子屋センソー", "みきとp"): "みきとP feat.flower",
    ("ラプラスショコラ", "kai"): "Kai feat.初音ミク",
    ("ド屑", "なきそ"): "なきそ feat.歌愛ユキ",
    ("レッド・パージ！！！", "p.i.n.a."): "P.I.N.A. feat.鏡音リン・鏡音レン",
    ("かなしばりに遭ったら", "あばらや"): "あばらや feat.歌愛ユキ・ナースロボ＿タイプT",
    ("愛して愛して愛して", "きくお"): "きくお feat.初音ミク",
    ("おくすり飲んで寝よう", "もちうつね"): "もちうつね feat.初音ミク",
    ("きゅうくらりん", "いよわ"): "いよわ feat.可不",
    ("朱色の砂浜", "みきとp"): "みきとP feat.GUMI",
    ("刹那プラス", "みきとp"): "みきとP feat.初音ミク",
    ("いーあるふぁんくらぶ", "みきとp"): "みきとP feat.GUMI・鏡音リン",
    ("劣等上等", "giga"): "Giga feat.鏡音リン・鏡音レン",
    ("君はいなせなガール", "石風呂"): "石風呂 feat.IA・miki",
    ("ハッピーシンセサイザ", "easypop"): "EasyPop feat.巡音ルカ・GUMI",
    ("ロケットサイダー", "ナユタン星人"): "ナユタン星人 feat.初音ミク",
    ("君の脈で踊りたかった", "ピコン"): "ピコン feat.初音ミク",
    ("幽霊東京", "ayase"): "Ayase feat.初音ミク",
    ("シニカルナイトプラン", "ayase"): "Ayase feat.初音ミク",
    ("いかないで", "想太"): "想太 feat.歌愛ユキ",
    ("トゥインクル", "junky"): "Junky feat.鏡音リン",
    ("メランコリック", "junky"): "Junky feat.鏡音リン",
    ("ベノム", "かいりきベア"): "かいりきベア feat.flower",
    ("Flyer!", "chinozo"): "Chinozo feat.FloweR",
    ("タイムマシン", "1640mp"): "1640mP feat.初音ミク",
    ("天ノ弱", "164"): "164 feat.GUMI",
    ("サマータイムレコード", "自然の敵p(じん)"): "じん feat.IA",
    ("今はいいんだよ。", "mimi"): "MIMI feat.可不",
    ("心拍数♯0822", "蝶々p"): "蝶々P feat.初音ミク",
    ("愛言葉Ⅳ", "deco*27"): "DECO*27 feat.初音ミク",
    ("ブリキノダンス", "日向電工"): "日向電工 feat.初音ミク",
    ("エゴロック", "すりぃ"): "すりぃ feat.鏡音レン",
    ("天樂 -双響-", "ゆうゆ"): "ゆうゆ feat.鏡音リン・鏡音レン",
    ("マカロン", "atols"): "ATOLS feat.初音ミク",
    ("初めての恋が終わる時", "ryo"): "ryo(supercell) feat.初音ミク",
}

COMMENT_TITLE_NORMALIZATIONS = {
    ("噓月", "ヨルシカ"): "嘘月",
    ("ラフ•メイカー", "BUMP OF CHICKEN"): "ラフ・メイカー",
    ("rain stops,good-bye", "におp"): "rain stops, good-bye",
    ("さよなら花泥棒さん", "メル"): "さようなら、花泥棒さん",
    ("secret base~君がくれたもの~", "zone"): "secret base ～君がくれたもの～",
    ("ビエロ", "kei"): "ピエロ",
    ("カダロウデイズ", "じん"): "カゲロウデイズ",
    ("夜話ディセイブ", "じん"): "夜咄ディセイブ",
    ("命に嫌われている", "カンザキイオリ feat.初音ミク"): "命に嫌われている。",
    ("生きてることがつらいなら", "森山直太朗"): "生きてることが辛いなら",
    ("エンドレス•サマー", "NEWS"): "エンドレス・サマー",
}

COMMENT_ARTIST_NORMALIZATIONS = {
    "superfry": "Superfly",
    "claris": "ClariS",
    "honeywork": "HoneyWorks",
    "はるこたつぶとん倶楽部": "はる こたつぶとん倶楽部♧",
}

COMMENT_SONG_NORMALIZATIONS = {
    (
        "アイワナムチュー feat. asmi, すりぃ",
        "MAISONdes",
    ): ("アイワナムチュー", "MAISONdes feat.asmi・すりぃ"),
    (
        "いーあるふぁんくらぶ",
        "みきとP feat.GUMI,鏡音リン",
    ): ("いーあるふぁんくらぶ", "みきとP feat.GUMI・鏡音リン"),
    ("シャルル", "バルーン feat.v flower"): ("シャルル", "バルーン feat.flower"),
    ("pon de beach", "我那覇響"): ("Pon De Beach", "我那覇響(CV:沼倉愛美)"),
    ("夏祭り", "whiteberry"): ("夏祭り", "JITTERIN'JINN"),
    ("ハッピー・ジャムジャム", "しまじろう"): ("ハッピー・ジャムジャム", "M・S・J"),
    ("イケナイ太陽", "orangerange"): ("イケナイ太陽", "ORANGE RANGE"),
    ("together", "あきよしふみえの"): ("Together", "あきよしふみえ"),
    ('don\'t say "lazy"', "放課後ティータイム"): ('Don\'t say "lazy"', "桜高軽音部"),
    ("don't say “lazy”", "放課後ティータイム"): ('Don\'t say "lazy"', "桜高軽音部"),
    ("フォニイ", "ツミキ"): ("フォニイ", "ツミキ feat.可不"),
}

TITLE_ARTIST_COMPLETIONS = {
    "かえるの合唱": "合唱曲",
    "かえるの唄": "合唱曲",
    "ふるさと": "童謡・唱歌",
}

TRAILING_ARTIST_COMPLETIONS = {
    "カントリー・ロード": "本名陽子",
    "天城越え": "石川さゆり",
}

SYNTH_PRODUCER_ALIASES = {
    "*luna",
    "19'ssoundfactory",
    "40mp",
    "aqu3ra",
    "atols",
    "baker",
    "buzzg",
    "deco*27",
    "dixieflatline",
    "doriko",
    "dateken",
    "easypop",
    "eight",
    "giga",
    "halyosy",
    "jimmythumbp",
    "kai",
    "kei",
    "kemu",
    "mimi",
    "neru",
    "nem",
    "nbuna",
    "orangestar",
    "rsounddesign",
    "sasakure.uk",
    "sasakureuk",
    "syudou",
    "takamatt",
    "wotaku",
    "wowaka",
    "あばらや",
    "いよわ",
    "きくお",
    "なきそ",
    "ぬゆり",
    "ryo",
    "すこっぷ",
    "すりぃ",
    "じん",
    "におp",
    "みきとp",
    "ゆうゆ",
    "カラスヤサボウ",
    "カンザキイオリ",
    "西沢さんp",
    "ジミーサムp",
    "ナノウ",
    "ナブナ",
    "ハチ",
    "ピノキオピー",
    "メル",
    "keeno",
    "tokotoko(西沢さんp)",
    "ぽわぽわp",
    "椎名もた",
    "柊キライ",
    "梅とら",
    "蝶々p",
    "トラボルタ",
    "電ポルp",
    "日向電工",
    "内緒のピアス",
    "奏音69",
    "石風呂",
    "もちうつね",
}

SYNTH_VOICE_KEYWORDS = (
    "初音ミク",
    "鏡音リン",
    "鏡音レン",
    "巡音ルカ",
    "MEIKO",
    "KAITO",
    "GUMI",
    "IA",
    "可不",
    "結月ゆかり",
    "音街ウナ",
    "歌愛ユキ",
    "重音テト",
    "ずんだもん",
    "flower",
    "v flower",
    "VY1",
    "洛天依",
    "星界",
)
SONG_SOURCE_SUFFIX_RE = re.compile(r"\s+「[^」]+」\s*$")
FEATURED_ARTIST_IN_TITLE_RE = re.compile(r"(?i)(?:^|[\s(（])(?:feat\.|ft\.|featuring\b)\s*\S")

# R09（参照 Marica7731/yt-comment-automation 的 RULES.md）：这些符号是正式歌名或
# credit 的一部分（DISH// 的 //、♡、ryo(supercell) 的括号 credit），任何清洗步骤
# 都不得删改；命中后字段清洗只保留原文，歌名/歌手拆分也跳过无空格分隔符的兜底拆分。
PROTECTED_COMMENT_TITLE_FRAGMENTS = (
    "DISH//",
    'Don\'t say "lazy"',
    "God knows...",
    "ハロ／ハワユ",
    "ハロ/ハワユ",
    "ryo(supercell)",
    "ryo（supercell）",
    "ナノウ(ほえほえP)",
    "ナノウ（ほえほえP）",
    "ツインテールは20歳まで♡",
)


# R08（参照 RULES.md）：结束语与点歌请求行。解析时需在装饰剥离前按原文拦下，
# 否则「1,2曲リクエスト」的 1, 会被当成序号剥掉而漏判。
NOISE_REQUEST_LINE_RE = re.compile(r"(?:締め|[0-9０-９]+[,，、]\s*[0-9０-９]+\s*曲\s*リクエスト)")


def _has_protected_comment_title(text: str) -> bool:
    value = text or ""
    return any(fragment in value for fragment in PROTECTED_COMMENT_TITLE_FRAGMENTS)


@dataclass(frozen=True)
class TimelineEvent:
    index: int
    timeline: str
    video_id: str
    source_name: str
    rec_in: str
    rec_out: str
    src_in: str
    src_out: str
    src_in_timecode: str = ""
    src_out_timecode: str = ""
    frame_rate: float = 0.0


@dataclass(frozen=True)
class CommentSong:
    time: str
    title: str
    artist: str
    raw: str
    time_inherited: bool = False
    segment_end: str = ""

    @property
    def has_artist(self) -> bool:
        return bool(self.artist and self.artist != "未記載")


@dataclass(frozen=True)
class ExtraComment:
    time: str
    title: str
    artist: str
    reason: str
    raw: str = ""


@dataclass(frozen=True)
class CommentEventOverride:
    title: str
    artist: str
    evidence: str = ""


@dataclass(frozen=True)
class CommentTitleReview:
    ambiguous: bool
    needs_asr: bool = False
    title: str = ""
    artist: str = ""
    evidence: str = ""
    same_title_matches: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SliceDecision:
    index: int
    source_in: str
    source_out: str
    local_file_path: str
    matched_comment: str
    song: str
    artist: str
    decision: str
    reason: str
    event_number: int = 0
    reason_code: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class VideoPrecheck:
    video_id: str
    date: str
    folder_name: str
    expected_count: int
    local_file_count: int
    comment_song_count: int
    missing_artist_count: int
    decision: str
    reasons: list[str]
    events: list[TimelineEvent]
    comment_songs: list[CommentSong]
    folder_path: Path | None = None
    fetch_error: str = ""
    comment_json_path: Path | None = None
    slice_decisions: list[SliceDecision] = field(default_factory=list)
    extra_comments: list[ExtraComment] = field(default_factory=list)
    excluded_comment_indices: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class TimelinePair:
    stem: str
    edl: Path
    ale: Path


def _normalize_timeline_name(value: str) -> str:
    match = re.search(r"(?i)timeline\s*(\d+)", value or "")
    if match:
        return f"Timeline {int(match.group(1))}"
    number = (value or "").strip()
    if number.isdigit():
        return f"Timeline {int(number)}"
    return (value or "").strip()


def _parse_ignored_edl_event_line(line: str) -> tuple[str, int] | None:
    value = (line or "").strip().replace("＃", "#")
    if not value or value.startswith("//") or value.startswith(";"):
        return None
    timeline_match = re.search(r"(?i)timeline\s*(\d+)", value)
    numbers = [int(item) for item in re.findall(r"(?<!\d)(\d{1,6})(?!\d)", value)]
    if timeline_match and numbers:
        return (f"Timeline {int(timeline_match.group(1))}", numbers[-1])
    if value.startswith("*") and numbers:
        return ("*", numbers[-1])
    if len(numbers) >= 2:
        return (f"Timeline {numbers[0]}", numbers[1])
    if len(numbers) == 1:
        return ("*", numbers[0])
    return None


def _load_ignored_edl_events(root: Path) -> set[tuple[str, int]]:
    ignored: set[tuple[str, int]] = set()
    for filename in IGNORED_EDL_EVENTS_FILE_NAMES:
        path = root / filename
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            parsed = _parse_ignored_edl_event_line(line)
            if parsed is not None:
                ignored.add(parsed)
    return ignored


def _is_ignored_edl_event(timeline: str, event_number: int, ignored_edl_events: set[tuple[str, int]] | None) -> bool:
    if not ignored_edl_events:
        return False
    normalized_timeline = _normalize_timeline_name(timeline)
    return (normalized_timeline, event_number) in ignored_edl_events or ("*", event_number) in ignored_edl_events


def prepare_comment_timestamp_prompt(
    root_dir: str | Path,
    edl_path: str | Path | None = None,
    ale_path: str | Path | None = None,
    output_path: str | Path | None = None,
    video_ids: list[str] | None = None,
    limit_videos: int | None = None,
    fetch_comments: bool = True,
    comment_json_dir: str | Path | None = None,
    max_time_drift_seconds: int = 120,
    videos_per_prompt: int | None = None,
    strict: bool = False,
    asr_targets: str = "needs_asr",
    asr_prompt_files_by_video_id: dict[str, list[str]] | None = None,
    required_asr_video_ids: Collection[str] | None = None,
    comment_audit_dir: str | Path | None = None,
    local_folders_by_video_id: dict[str, str | Path] | None = None,
    publish_prompts: bool = True,
) -> dict[str, Any]:
    root = Path(root_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"root_dir not found: {root}")
    timeline_pairs = _resolve_timeline_pairs(root, edl_path, ale_path)
    out = Path(output_path).resolve() if output_path else root / "网页版GPT评论预检大提示词.md"
    ignored_edl_events = _load_ignored_edl_events(root)

    folders = _discover_video_folders(root)
    # Audio-first runs materialize a complete, independently auditable slice
    # set outside E:\clip\a.  Prefer those folders for local-count and file
    # mapping checks; a partially rendered DaVinci folder must not make a
    # complete audio run fail strict precheck (for example 22 MP4 vs 23 WAV).
    local_folders = dict(folders)
    if local_folders_by_video_id:
        local_folders.update(
            {
                video_id: Path(folder).resolve()
                for video_id, folder in local_folders_by_video_id.items()
                if folder
            }
        )
    events = _group_all_timeline_pairs(timeline_pairs, ignored_edl_events=ignored_edl_events)
    selected_ids = _select_video_ids(local_folders, events, video_ids, limit_videos)
    checks: list[VideoPrecheck] = []
    artist_overrides = _load_comment_artist_overrides(root)
    event_overrides = _load_comment_event_overrides(root)
    title_reviews = _load_comment_title_reviews(root)
    comment_json_root = Path(comment_json_dir).resolve() if comment_json_dir else None
    for video_id in selected_ids:
        folder = local_folders.get(video_id)
        grouped_events = events.get(video_id, [])
        comment_songs: list[CommentSong] = []
        fetch_error = ""
        comment_json_path: Path | None = None
        cached_comment_path = _comment_info_json_path(comment_json_root, video_id)
        if fetch_comments:
            try:
                sources, comment_json_path = _load_or_fetch_comment_song_sources(
                    video_id, comment_json_root
                )
                comment_songs = _select_best_comment_songs(sources, grouped_events)
                comment_songs = _apply_comment_artist_overrides(
                    video_id, comment_songs, artist_overrides
                )
                comment_songs = _complete_known_synth_artists(comment_songs)
            except Exception as exc:  # noqa: BLE001 - source gaps are audit data, not workflow gates.
                fetch_error = f"{type(exc).__name__}: {exc}"
                comment_json_path = cached_comment_path
        elif cached_comment_path is not None:
            try:
                comment_json_path = cached_comment_path
                sources = _load_info_json_timestamp_song_sources(cached_comment_path)
                comment_songs = _select_best_comment_songs(sources, grouped_events)
                comment_songs = _apply_comment_artist_overrides(video_id, comment_songs, artist_overrides)
                comment_songs = _complete_known_synth_artists(comment_songs)
            except Exception as exc:  # noqa: BLE001 - cached parse failure is audit data.
                fetch_error = f"{type(exc).__name__}: {exc}"
        checks.append(
            _build_video_precheck(
                video_id,
                folder,
                grouped_events,
                comment_songs,
                fetch_error,
                max_time_drift_seconds=max_time_drift_seconds,
                comment_json_path=comment_json_path,
                event_overrides=event_overrides.get(video_id),
                title_reviews=title_reviews.get(video_id),
                include_audio_files=video_id in (local_folders_by_video_id or {}),
            )
        )

    if strict:
        _raise_strict_precheck_errors(root, timeline_pairs, selected_ids, checks)

    output_paths = (
        _write_precheck_prompts(
            root,
            timeline_pairs,
            checks,
            out,
            videos_per_prompt=videos_per_prompt,
            asr_prompt_files_by_video_id=asr_prompt_files_by_video_id,
            required_asr_video_ids=required_asr_video_ids,
        )
        if publish_prompts
        else []
    )
    prompt_checks = [
        item
        for item in checks
        if _has_precheck_prompt_payload(item, asr_prompt_files_by_video_id)
    ]
    asr_targets_path, asr_file_targets_path, asr_command = _write_asr_followup_files(root, checks, mode=asr_targets)
    title_review_prompt = _write_comment_title_review_prompt(root, checks)
    identity_review_prompt = _write_comment_identity_review_prompt(root, checks)
    comment_audit = (
        _write_comment_audit_bundle(root, timeline_pairs, checks, comment_audit_dir)
        if comment_audit_dir
        else {}
    )

    return {
        "root_dir": str(root),
        "timeline_pairs": [
            {"stem": pair.stem, "edl": str(pair.edl), "ale": str(pair.ale)}
            for pair in timeline_pairs
        ],
        "ignored_edl_events": [
            {"timeline": timeline, "event": event_number}
            for timeline, event_number in sorted(ignored_edl_events)
        ],
        "output": str(output_paths[0]) if output_paths else "",
        "outputs": [str(path) for path in output_paths],
        "asr_targets": str(asr_targets_path) if asr_targets_path else "",
        "asr_file_targets": str(asr_file_targets_path) if asr_file_targets_path else "",
        "asr_command": str(asr_command) if asr_command else "",
        "title_review_prompt": str(title_review_prompt) if title_review_prompt else "",
        "identity_review_prompt": str(identity_review_prompt) if identity_review_prompt else "",
        "comment_audit": comment_audit,
        "video_count": len(checks),
        "prompt_video_count": len(prompt_checks),
        "skipped_empty_prompt_count": len(checks) - len(prompt_checks),
        "verified_complete_count": sum(1 for item in checks if item.decision == "verified_complete"),
        "comment_candidate_complete_count": sum(
            1 for item in checks if item.decision == "comment_candidate_complete"
        ),
        "needs_asr_count": sum(1 for item in checks if item.decision == "needs_asr"),
        "needs_title_review_count": sum(
            1 for item in checks if item.decision == "needs_title_review"
        ),
        "items": [
            {
                "video_id": item.video_id,
                "source_video_url": f"https://www.youtube.com/watch?v={item.video_id}",
                "date": item.date,
                "folder_name": item.folder_name,
                "expected_count": item.expected_count,
                "effective_expected_count": _precheck_prompt_expected_count(item),
                "excluded_short_slice_count": item.expected_count - _precheck_prompt_expected_count(item),
                "local_file_count": item.local_file_count,
                "comment_song_count": item.comment_song_count,
                "excluded_comment_indices": item.excluded_comment_indices,
                "missing_artist_count": item.missing_artist_count,
                "decision": item.decision,
                "reasons": item.reasons,
                "fetch_error": item.fetch_error,
                "comment_json_path": str(item.comment_json_path) if item.comment_json_path else "",
                "use_comment_count": sum(1 for decision in item.slice_decisions if decision.decision == "use_comment"),
                "needs_asr_slice_count": sum(1 for decision in item.slice_decisions if decision.decision == "needs_asr"),
                "needs_title_review_slice_count": sum(
                    1
                    for decision in item.slice_decisions
                    if decision.decision == "needs_title_review"
                ),
                "extra_comment_count": len(item.extra_comments),
                "slice_decisions": [_slice_decision_to_dict(decision) for decision in item.slice_decisions],
                "extra_comments": [_extra_comment_to_dict(comment) for comment in item.extra_comments],
            }
            for item in checks
        ],
    }


def prepare_comment_songlist_mini(
    root_dir: str | Path,
    output_path: str | Path | None = None,
    video_ids: list[str] | None = None,
    limit_videos: int | None = None,
    fetch_comments: bool = True,
    comment_json_dir: str | Path | None = None,
    max_time_drift_seconds: int = 120,
    comment_audit_dir: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(root_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"root_dir not found: {root}")
    timeline_pairs = _resolve_timeline_pairs(root, None, None)
    out = Path(output_path).resolve() if output_path else root / "评论区时间戳歌单_mini.md"
    ignored_edl_events = _load_ignored_edl_events(root)

    folders = _discover_video_folders(root)
    events = _group_all_timeline_pairs(timeline_pairs, ignored_edl_events=ignored_edl_events)
    selected_ids = _select_video_ids(folders, events, video_ids, limit_videos)
    checks: list[VideoPrecheck] = []
    artist_overrides = _load_comment_artist_overrides(root)
    event_overrides = _load_comment_event_overrides(root)
    title_reviews = _load_comment_title_reviews(root)
    comment_json_root = Path(comment_json_dir).resolve() if comment_json_dir else None
    for video_id in selected_ids:
        folder = folders.get(video_id)
        grouped_events = events.get(video_id, [])
        comment_songs: list[CommentSong] = []
        fetch_error = ""
        comment_json_path: Path | None = None
        cached_comment_path = _comment_info_json_path(comment_json_root, video_id)
        if fetch_comments:
            try:
                sources, comment_json_path = _load_or_fetch_comment_song_sources(
                    video_id, comment_json_root
                )
                comment_songs = _select_best_comment_songs(sources, grouped_events)
                comment_songs = _apply_comment_artist_overrides(
                    video_id, comment_songs, artist_overrides
                )
                comment_songs = _complete_known_synth_artists(comment_songs)
            except Exception as exc:  # noqa: BLE001 - source gaps are audit data, not workflow gates.
                fetch_error = f"{type(exc).__name__}: {exc}"
                comment_json_path = cached_comment_path
        elif cached_comment_path is not None:
            try:
                comment_json_path = cached_comment_path
                sources = _load_info_json_timestamp_song_sources(cached_comment_path)
                comment_songs = _select_best_comment_songs(sources, grouped_events)
                comment_songs = _apply_comment_artist_overrides(video_id, comment_songs, artist_overrides)
                comment_songs = _complete_known_synth_artists(comment_songs)
            except Exception as exc:  # noqa: BLE001 - cached parse failure is audit data.
                fetch_error = f"{type(exc).__name__}: {exc}"
        checks.append(
            _build_video_precheck(
                video_id,
                folder,
                grouped_events,
                comment_songs,
                fetch_error,
                max_time_drift_seconds=max_time_drift_seconds,
                comment_json_path=comment_json_path,
                event_overrides=event_overrides.get(video_id),
                title_reviews=title_reviews.get(video_id),
            )
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_comment_songlist_mini(root, checks).rstrip() + "\n", encoding="utf-8")
    comment_audit = (
        _write_comment_audit_bundle(root, timeline_pairs, checks, comment_audit_dir)
        if comment_audit_dir
        else {}
    )
    title_review_prompt = _write_comment_title_review_prompt(root, checks)
    identity_review_prompt = _write_comment_identity_review_prompt(root, checks)
    return {
        "root_dir": str(root),
        "output": str(out),
        "comment_audit": comment_audit,
        "title_review_prompt": str(title_review_prompt) if title_review_prompt else "",
        "identity_review_prompt": str(identity_review_prompt) if identity_review_prompt else "",
        "ignored_edl_events": [
            {"timeline": timeline, "event": event_number}
            for timeline, event_number in sorted(ignored_edl_events)
        ],
        "video_count": len(checks),
        "comment_candidate_complete_count": sum(
            1 for item in checks if item.decision == "comment_candidate_complete"
        ),
        "verified_complete_count": sum(
            1 for item in checks if item.decision == "verified_complete"
        ),
        "needs_check_count": sum(1 for item in checks if item.decision != "verified_complete"),
        "comment_song_total": sum(item.comment_song_count for item in checks),
        "items": [
            {
                "video_id": item.video_id,
                "source_video_url": f"https://www.youtube.com/watch?v={item.video_id}",
                "date": item.date,
                "folder_name": item.folder_name,
                "expected_count": item.expected_count,
                "effective_expected_count": _precheck_prompt_expected_count(item),
                "excluded_short_slice_count": item.expected_count - _precheck_prompt_expected_count(item),
                "local_file_count": item.local_file_count,
                "comment_song_count": item.comment_song_count,
                "excluded_comment_indices": item.excluded_comment_indices,
                "missing_artist_count": item.missing_artist_count,
                "decision": item.decision,
                "reasons": item.reasons,
                "fetch_error": item.fetch_error,
                "use_comment_count": sum(1 for decision in item.slice_decisions if decision.decision == "use_comment"),
                "needs_asr_slice_count": sum(1 for decision in item.slice_decisions if decision.decision == "needs_asr"),
                "extra_comment_count": len(item.extra_comments),
                "slice_decisions": [_slice_decision_to_dict(decision) for decision in item.slice_decisions],
                "extra_comments": [_extra_comment_to_dict(comment) for comment in item.extra_comments],
            }
            for item in checks
        ],
    }


def _slice_decision_to_dict(item: SliceDecision) -> dict[str, Any]:
    evidence_url = independent_verification_url(item.evidence)
    return {
        "index": item.index,
        "event_number": item.event_number,
        "source_in": item.source_in,
        "source_out": item.source_out,
        "local_file_path": item.local_file_path,
        "matched_comment": item.matched_comment,
        "song": item.song,
        "artist": item.artist,
        "decision": item.decision,
        "reason": item.reason,
        "reason_code": item.reason_code,
        "evidence": item.evidence,
        "identity_evidence_url": evidence_url,
        "identity_status": (
            "verified"
            if item.decision in {"verified_source", "verified_asr"}
            else "needs_identity_verification"
            if item.decision == "use_comment"
            else item.decision
        ),
    }


def _write_comment_title_review_prompt(
    root: Path,
    checks: list[VideoPrecheck],
) -> Path | None:
    asr_identity_review_codes = {
        "missing_artist_review_needs_asr",
        "missing_artist_same_title_ambiguous",
    }
    pending = [
        (item, decision)
        for item in checks
        for decision in item.slice_decisions
        if decision.decision == "needs_title_review"
        or decision.reason_code in asr_identity_review_codes
    ]
    if not pending:
        return None
    audit_dir = root / "comment_audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = root / "GPT歌单归属核对_无歌手同名歧义.md"
    template_path = audit_dir / "comment_title_reviews_template.json"
    template: dict[str, dict[str, dict[str, Any]]] = {}
    lines = [
        "# 评论歌名归属与同名歧义核对",
        "",
        "## 目标",
        "",
        "下面各事件的评论已有歌名，但缺歌手或术力口音源。逐条联网搜索正式曲名、原唱/P主/音源。",
        "只有搜索到至少两个不同歌手的同名歌曲时，才标记 `ambiguous: true` 并进入 WAV/ASR；",
        "若未发现不同歌手的同名歌曲，写 `ambiguous: false`，直接补全标准歌手，不切 WAV。",
        "可使用具有合理置信度的网站，不要求官网、独立来源数量或返回 URL。",
        "",
        "## 输出要求",
        "",
        f"只输出一个可保存为 `{COMMENT_TITLE_REVIEWS_FILE}` 的 JSON 对象。不得省略任何视频或事件。",
        "`ambiguous: true` 时 `same_title_matches` 至少列出两个不同歌手，URL 可留空；",
        "`ambiguous: false` 时必须填写核验后的 `title` 与完整 `artist`，"
        "`same_title_matches` 留空数组；评论歌名有错字时必须在 `title` 中修正。",
        "术力口歌手必须写成 `P主 feat.音源`，`feat.` 后不留空格。",
        "",
        "## 待核对事件",
        "",
        "| 视频ID | EDL事件 | source in/out | 评论歌名 | 当前歌手 |",
        "| --- | ---: | --- | --- | --- |",
    ]
    for item, decision in pending:
        lines.append(
            f"| {item.video_id} | {decision.event_number} | "
            f"{decision.source_in} ~ {decision.source_out} | "
            f"{decision.song or '未記載'} | {decision.artist or '未記載'} |"
        )
        if decision.reason_code == "missing_artist_review_needs_asr":
            template_payload = {
                "ambiguous": False,
                "needs_asr": True,
                "title": decision.song,
                "artist": "",
                "evidence": decision.evidence,
                "same_title_matches": [],
            }
        elif decision.reason_code == "missing_artist_same_title_ambiguous":
            template_payload = {
                "ambiguous": True,
                "title": decision.song,
                "artist": "",
                "evidence": decision.evidence,
                "same_title_matches": [],
            }
        else:
            template_payload = {
                "ambiguous": None,
                "title": decision.song,
                "artist": "",
                "evidence": "",
                "same_title_matches": [],
            }
        template.setdefault(item.video_id, {})[str(decision.event_number)] = template_payload
    lines.extend(
        [
            "",
            "## JSON 模板",
            "",
            "```json",
            json.dumps(template, ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    )
    prompt_path.write_text("\n".join(lines), encoding="utf-8")
    template_path.write_text(
        json.dumps(template, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return prompt_path.resolve()


def _write_comment_identity_review_prompt(
    root: Path,
    checks: list[VideoPrecheck],
) -> Path | None:
    pending = [
        (item, decision)
        for item in checks
        for decision in item.slice_decisions
        if decision.decision == "use_comment"
    ]
    prompt_path = root / "GPT评论候选歌名歌手联网核验.md"
    audit_dir = root / "comment_audit"
    template_path = audit_dir / "comment_identity_review_template.json"
    if not pending:
        prompt_path.unlink(missing_ok=True)
        template_path.unlink(missing_ok=True)
        return None

    audit_dir.mkdir(parents=True, exist_ok=True)
    template: dict[str, dict[str, dict[str, str]]] = {}
    lines = [
        "# 评论候选歌名与歌手联网核验",
        "",
        "## 规则",
        "",
        "1. 评论只提供候选；每条都要联网核对歌名、正式艺人和时间对应。",
        "2. 可使用歌词站、音乐平台、视频投稿、曲目数据库、歌切档案或其他具有合理置信度的网站；不要求官网或固定来源数量。",
        "3. 最终 JSON 只需返回规范歌名和歌手，不要返回来源、URL、查询记录或证据说明。",
        *ONLINE_SEARCH_LADDER_RULES[:-1],
        "4. 术力口/VOCALOID/UTAU/CeVIO 必须写成 `P主 feat.音源`，`feat.` 后无空格。",
        "5. 禁止在歌名或歌手后追加动画、电影、游戏、角色、版本等歌曲来源尾注。",
        "6. 日文原曲必须使用日本官方发行页的原标题和官方艺人写法；禁止采用评论中的 `[en]` 翻译段、罗马音标题或海外商店本地化标题。只有官方原标题本来就是拉丁字母，或切片可证明演唱的是独立发行的 English Version，才保留英文。不同官方页面写法不一致时，按正式发行页写法回填，不得擅自改写或强行统一。",
        "7. 输出按 `video_id -> event_number -> {title, artist}` 回填模板；无法合理确认时保留空值并交给 ASR。",
        "",
        f"- 待核验：{len(pending)} 条",
        f"- 回填模板：`{template_path}`",
        "",
    ]
    for item, decision in pending:
        video_url = f"https://www.youtube.com/watch?v={item.video_id}"
        lines.extend(
            [
                f"## {item.video_id} / EDL 事件 #{decision.event_number}",
                "",
                f"- 来源视频：{video_url}",
                f"- EDL source：`{decision.source_in} ~ {decision.source_out}`",
                f"- 评论候选：`{decision.song} / {decision.artist}`",
                f"- 原始匹配评论：`{decision.matched_comment}`",
                "",
            ]
        )
        template.setdefault(item.video_id, {})[str(decision.event_number)] = {
            "title": decision.song,
            "artist": decision.artist,
        }
    prompt_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    template_path.write_text(
        json.dumps(template, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return prompt_path.resolve()


def _extra_comment_to_dict(item: ExtraComment) -> dict[str, str]:
    return {
        "time": item.time,
        "title": item.title,
        "artist": item.artist,
        "reason": item.reason,
        "raw": item.raw,
    }


def _comment_song_to_dict(item: CommentSong) -> dict[str, str]:
    payload = {
        "time": item.time,
        "title": item.title,
        "artist": item.artist,
        "raw": item.raw,
    }
    if item.time_inherited:
        payload["time_inherited"] = True
        payload["segment_end"] = item.segment_end
    return payload


def _timeline_event_to_dict(item: TimelineEvent) -> dict[str, Any]:
    return {
        "event_number": item.index,
        "timeline": item.timeline,
        "video_id": item.video_id,
        "source_name": item.source_name,
        "source_in": item.src_in,
        "source_out": item.src_out,
        "record_in": item.rec_in,
        "record_out": item.rec_out,
        "source_in_timecode": item.src_in_timecode,
        "source_out_timecode": item.src_out_timecode,
        "frame_rate": item.frame_rate,
    }


def _write_comment_audit_bundle(
    root: Path,
    timeline_pairs: list[TimelinePair],
    checks: list[VideoPrecheck],
    audit_dir: str | Path,
) -> dict[str, Any]:
    """Persist raw comment text and every parser decision for training/auditing."""
    audit_root = Path(audit_dir).resolve()
    audit_root.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc).isoformat()
    manifest_items: list[dict[str, Any]] = []
    ale_source_paths: dict[tuple[str, int], str] = {}
    for pair in timeline_pairs:
        try:
            source_paths = _parse_ale_source_file_paths(pair.ale)
            edl_rows = parse_edl_events(pair.edl)
            for row, source_path in zip(edl_rows, source_paths, strict=False):
                try:
                    event_number = int(row["index"])
                except (KeyError, TypeError, ValueError):
                    continue
                ale_source_paths[(pair.stem, event_number)] = source_path
        except (OSError, ValueError):
            # The regular precheck validates the pair first. Keep the audit
            # writer best-effort so an optional path column cannot hide the
            # raw/parser comparison itself.
            continue
    markdown_lines = [
        "# 评论区 raw 与代码解析结果对照",
        "",
        f"- schema_version：1",
        f"- 生成时间（UTC）：{generated_at}",
        f"- 根目录：`{root}`",
        f"- 审计目录：`{audit_root}`",
        "",
        "原始抓取缓存始终保留在 `youtube_comment_raw/<video_id>.info.json`；本目录只提取解析器实际读取的文本、全部代码解析候选、最终选择和 ALE/EDL 对齐结果，便于修正代码与积累训练样本。",
    ]
    for pair in timeline_pairs:
        markdown_lines.append(f"- Timeline：`{pair.stem}`；EDL=`{pair.edl}`；ALE=`{pair.ale}`")

    for check in checks:
        raw_path = check.comment_json_path.resolve() if check.comment_json_path else None
        raw_texts: list[str] = []
        raw_error = ""
        raw_sha256 = ""
        raw_size = 0
        if raw_path and raw_path.is_file():
            try:
                raw_bytes = raw_path.read_bytes()
                raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                raw_size = len(raw_bytes)
                raw_data = json.loads(raw_bytes.decode("utf-8-sig"))
                raw_texts = _extract_info_json_comment_texts(raw_data)
            except Exception as exc:  # noqa: BLE001 - audit must preserve parse failures.
                raw_error = f"{type(exc).__name__}: {exc}"

        raw_rows = []
        for text_index, raw_text in enumerate(raw_texts, 1):
            parsed_songs = _parse_timestamp_songs([raw_text])
            raw_rows.append(
                {
                    "text_index": text_index,
                    "raw_text": raw_text,
                    "code_parser_output": [_comment_song_to_dict(song) for song in parsed_songs],
                }
            )

        item_payload = {
            "schema_version": 1,
            "generated_at_utc": generated_at,
            "video_id": check.video_id,
            "folder_name": check.folder_name,
            "comment_raw_json": str(raw_path) if raw_path else "",
            "comment_raw_sha256": raw_sha256,
            "comment_raw_size_bytes": raw_size,
            "comment_raw_read_error": raw_error,
            "raw_text_count": len(raw_rows),
            "raw_texts": raw_rows,
            "code_selected_comment_songs": [
                _comment_song_to_dict(song) for song in check.comment_songs
            ],
            "edl_ale_events": [
                {
                    **_timeline_event_to_dict(event),
                    "source_file_path": ale_source_paths.get((event.timeline, event.index), ""),
                }
                for event in check.events
            ],
            "code_slice_decisions": [
                _slice_decision_to_dict(decision) for decision in check.slice_decisions
            ],
            "code_extra_comments": [
                _extra_comment_to_dict(comment) for comment in check.extra_comments
            ],
            "code_video_decision": check.decision,
            "code_reasons": check.reasons,
            "fetch_error": check.fetch_error,
        }
        item_path = audit_root / f"{check.video_id}.raw_vs_parser.json"
        item_path.write_text(
            json.dumps(item_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest_items.append(
            {
                "video_id": check.video_id,
                "folder_name": check.folder_name,
                "comment_raw_json": str(raw_path) if raw_path else "",
                "audit_json": str(item_path),
                "raw_text_count": len(raw_rows),
                "selected_comment_song_count": len(check.comment_songs),
                "edl_ale_event_count": len(check.events),
                "slice_decision_count": len(check.slice_decisions),
                "decision": check.decision,
                "fetch_error": check.fetch_error,
                "comment_raw_read_error": raw_error,
            }
        )

        markdown_lines.extend(
            [
                "",
                f"## {check.video_id} {check.folder_name}".rstrip(),
                "",
                f"- 原始 JSON：`{raw_path or '未生成'}`",
                f"- 逐视频审计 JSON：`{item_path}`",
                f"- raw 文本：{len(raw_rows)}；选中候选：{len(check.comment_songs)}；ALE/EDL 事件：{len(check.events)}",
                f"- 代码判定：`{check.decision}`",
            ]
        )
        if check.fetch_error or raw_error:
            markdown_lines.append(
                f"- 错误：{check.fetch_error or raw_error}"
            )
        for raw_row in raw_rows:
            markdown_lines.extend(
                [
                    "",
                    f"### raw 文本 #{raw_row['text_index']}",
                    "",
                    "<pre>",
                    html.escape(raw_row["raw_text"]),
                    "</pre>",
                    "",
                    "代码对该 raw 文本的解析：",
                    "",
                    "```text",
                ]
            )
            parsed_rows = raw_row["code_parser_output"]
            if parsed_rows:
                for index, song in enumerate(parsed_rows, 1):
                    markdown_lines.append(
                        f"{index:02d}. {song['time']} {song['title']} / {song['artist'] or '未記載'}"
                    )
            else:
                markdown_lines.append("未解析出时间戳歌曲。")
            markdown_lines.append("```")

        markdown_lines.extend(["", "### 代码最终选择", "", "```text"])
        if check.comment_songs:
            for index, song in enumerate(check.comment_songs, 1):
                markdown_lines.append(
                    f"{index:02d}. {song.time} {song.title} / {song.artist or '未記載'}"
                )
        else:
            markdown_lines.append("未选择评论候选。")
        markdown_lines.extend(["```", "", "### ALE/EDL 与逐段代码判定", "", "```text"])
        for index, event in enumerate(check.events, 1):
            decision = (
                check.slice_decisions[index - 1]
                if index <= len(check.slice_decisions)
                else None
            )
            if decision and decision.event_number != event.index:
                decision = next(
                    (
                        candidate
                        for candidate in check.slice_decisions
                        if candidate.event_number == event.index
                    ),
                    None,
                )
            if decision:
                source_path = ale_source_paths.get((event.timeline, event.index), "")
                markdown_lines.append(
                    f"{index:02d}. [{event.timeline} #{event.index:03d}] "
                    f"{event.src_in} ~ {event.src_out} | {decision.decision} | "
                    f"{decision.song or '未确定'} / {decision.artist or '未記載'} | "
                    f"{decision.reason} | ALE Source File Path={source_path or '未读取'}"
                )
            else:
                source_path = ale_source_paths.get((event.timeline, event.index), "")
                markdown_lines.append(
                    f"{index:02d}. [{event.timeline} #{event.index:03d}] "
                    f"{event.src_in} ~ {event.src_out} | 未生成逐段判定 | "
                    f"ALE Source File Path={source_path or '未读取'}"
                )
        markdown_lines.append("```")

    markdown_path = audit_root / "comment_raw_vs_parser.md"
    markdown_path.write_text("\n".join(markdown_lines).rstrip() + "\n", encoding="utf-8")
    manifest_path = audit_root / "manifest.json"
    manifest = {
        "schema_version": 1,
        "generated_at_utc": generated_at,
        "root_dir": str(root),
        "audit_dir": str(audit_root),
        "markdown": str(markdown_path),
        "timeline_pairs": [
            {"stem": pair.stem, "edl": str(pair.edl), "ale": str(pair.ale)}
            for pair in timeline_pairs
        ],
        "item_count": len(manifest_items),
        "items": manifest_items,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "audit_dir": str(audit_root),
        "manifest": str(manifest_path),
        "markdown": str(markdown_path),
        "item_count": len(manifest_items),
    }


def _write_precheck_prompts(
    root: Path,
    timeline_pairs: list[TimelinePair],
    checks: list[VideoPrecheck],
    output_path: Path,
    videos_per_prompt: int | None = None,
    asr_prompt_files_by_video_id: dict[str, list[str]] | None = None,
    required_asr_video_ids: Collection[str] | None = None,
) -> list[Path]:
    output_path = _normal_precheck_output_path(output_path)
    embeddable_checks = [
        item
        for item in checks
        if _has_precheck_prompt_payload(item, asr_prompt_files_by_video_id)
    ]
    if not embeddable_checks:
        raise ValueError("没有可生成网页 GPT 预检提示词的视频：所有视频都缺少 EDL/ALE 对齐、评论候选和已完成 ASR。")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not videos_per_prompt or videos_per_prompt <= 0 or len(embeddable_checks) <= videos_per_prompt:
        prompt = build_precheck_prompt(
            root,
            timeline_pairs,
            embeddable_checks,
            full_video_count=len(checks),
            asr_prompt_files_by_video_id=asr_prompt_files_by_video_id,
            required_asr_video_ids=required_asr_video_ids,
        )
        return [
            _write_status_precheck_prompt(
                output_path,
                prompt,
                embeddable_checks,
                asr_prompt_files_by_video_id,
                required_asr_video_ids=required_asr_video_ids,
            )
        ]

    outputs: list[Path] = []
    groups = _balanced_precheck_groups(embeddable_checks, videos_per_prompt)
    total_parts = len(groups)
    for part_idx, chunk in enumerate(groups):
        chunk_path = output_path.with_name(f"{output_path.stem}_第{part_idx + 1:02d}组{output_path.suffix}")
        prompt = build_precheck_prompt(
            root,
            timeline_pairs,
            chunk,
            part_number=part_idx + 1,
            total_parts=total_parts,
            full_video_count=len(checks),
            asr_prompt_files_by_video_id=asr_prompt_files_by_video_id,
            required_asr_video_ids=required_asr_video_ids,
        )
        outputs.append(
            _write_status_precheck_prompt(
                chunk_path,
                prompt,
                chunk,
                asr_prompt_files_by_video_id,
                required_asr_video_ids=required_asr_video_ids,
            )
        )
    return outputs


def _normal_precheck_output_path(path: Path) -> Path:
    if path.name.startswith(INCOMPLETE_PRECHECK_PREFIX):
        return path.with_name(path.name.removeprefix(INCOMPLETE_PRECHECK_PREFIX))
    return path


def _incomplete_precheck_output_path(path: Path) -> Path:
    normal = _normal_precheck_output_path(path)
    return normal.with_name(f"{INCOMPLETE_PRECHECK_PREFIX}{normal.name}")


def _is_precheck_group_incomplete(
    checks: list[VideoPrecheck],
    asr_prompt_files_by_video_id: dict[str, list[str]] | None,
    required_asr_video_ids: Collection[str] | None = None,
) -> bool:
    return _asr_group_title_status(
        checks,
        asr_prompt_files_by_video_id,
        required_asr_video_ids=required_asr_video_ids,
    ).startswith("ASR未完成")


def _write_status_precheck_prompt(
    normal_path: Path,
    prompt: str,
    checks: list[VideoPrecheck],
    asr_prompt_files_by_video_id: dict[str, list[str]] | None,
    *,
    required_asr_video_ids: Collection[str] | None = None,
) -> Path:
    normal_path = _normal_precheck_output_path(normal_path)
    incomplete_path = _incomplete_precheck_output_path(normal_path)
    if _is_precheck_group_incomplete(
        checks,
        asr_prompt_files_by_video_id,
        required_asr_video_ids=required_asr_video_ids,
    ):
        target_path = incomplete_path
        stale_path = normal_path
    else:
        target_path = normal_path
        stale_path = incomplete_path
    target_path.write_text(prompt.rstrip() + "\n", encoding="utf-8")
    if stale_path != target_path and stale_path.exists():
        stale_path.unlink()
    return target_path


def _precheck_song_weight(item: VideoPrecheck) -> int:
    return max(item.expected_count, item.local_file_count, item.comment_song_count, 1)


def _balanced_precheck_groups(items: list[VideoPrecheck], max_folders_per_group: int) -> list[list[VideoPrecheck]]:
    if max_folders_per_group <= 0 or len(items) <= max_folders_per_group:
        return [items]
    group_count = (len(items) + max_folders_per_group - 1) // max_folders_per_group
    groups: list[dict[str, Any]] = [{"items": [], "songs": 0} for _ in range(group_count)]
    weighted_items = [
        (idx, item, _precheck_song_weight(item))
        for idx, item in enumerate(items)
    ]
    weighted_items.sort(key=lambda entry: (entry[2], -entry[0]), reverse=True)
    for idx, item, song_count in weighted_items:
        available = [group for group in groups if len(group["items"]) < max_folders_per_group]
        target = min(available, key=lambda group: (group["songs"], len(group["items"])))
        target["items"].append((idx, item))
        target["songs"] += song_count
    return [
        [item for _idx, item in sorted(group["items"], key=lambda entry: entry[0])]
        for group in groups
        if group["items"]
    ]


def _has_precheck_prompt_payload(
    item: VideoPrecheck,
    asr_prompt_files_by_video_id: dict[str, list[str]] | None = None,
) -> bool:
    if _precheck_prompt_events(item):
        return True
    if not item.events and _precheck_prompt_comment_songs(item):
        return True
    if asr_prompt_files_by_video_id is None:
        return False
    return bool(_select_embeddable_asr_prompt_files(asr_prompt_files_by_video_id.get(item.video_id, [])))


def _precheck_prompt_events(item: VideoPrecheck) -> list[TimelineEvent]:
    excluded = {
        decision.event_number
        for decision in item.slice_decisions
        if decision.decision == "ignored_small_slice" and decision.event_number > 0
    }
    return [event for event in item.events if event.index not in excluded]


def _precheck_prompt_comment_songs(item: VideoPrecheck) -> list[CommentSong]:
    excluded = set(item.excluded_comment_indices)
    return [song for index, song in enumerate(item.comment_songs) if index not in excluded]


def _precheck_prompt_expected_count(item: VideoPrecheck) -> int:
    return len(_precheck_prompt_events(item))


def _raise_strict_precheck_errors(
    root: Path,
    timeline_pairs: list[TimelinePair],
    selected_ids: list[str],
    checks: list[VideoPrecheck],
) -> None:
    errors: list[str] = []
    if not timeline_pairs:
        errors.append(f"根目录缺少同名 .edl/.ale 对：{root}")
    if not selected_ids:
        errors.append("ALE/EDL 未匹配到任何视频 ID")
    for item in checks:
        valid_event_count = _precheck_prompt_expected_count(item)
        if not item.folder_path or not item.folder_path.is_dir():
            errors.append(f"{item.video_id}: 根目录缺少对应视频文件夹")
        if item.expected_count <= 0:
            errors.append(f"{item.video_id}: ALE/EDL 未匹配到切片")
        if valid_event_count > 0 and item.local_file_count <= 0:
            errors.append(f"{item.video_id}: 本地视频切片为 0")
        if item.local_file_count != valid_event_count:
            errors.append(
                f"{item.video_id}: EDL 有效事件数 {valid_event_count}（原始 {item.expected_count}）"
                f"与本地切片数 {item.local_file_count} 不一致"
            )
    if errors:
        raise ValueError("严格预检失败：\n" + "\n".join(f"- {line}" for line in errors))


def _resolve_timeline_pairs(root: Path, edl_path: str | Path | None, ale_path: str | Path | None) -> list[TimelinePair]:
    if edl_path or ale_path:
        if not edl_path or not ale_path:
            raise ValueError("--edl and --ale must be provided together")
        edl = Path(edl_path).resolve()
        ale = Path(ale_path).resolve()
        if not edl.is_file():
            raise FileNotFoundError(f"EDL not found: {edl}")
        if not ale.is_file():
            raise FileNotFoundError(f"ALE not found: {ale}")
        return [TimelinePair(stem=edl.stem, edl=edl, ale=ale)]

    edls = {path.stem: path.resolve() for path in root.glob("*.edl")}
    ales = {path.stem: path.resolve() for path in root.glob("*.ale")}
    stems = sorted(set(edls) & set(ales))
    if not stems:
        raise FileNotFoundError(f"No same-stem .edl/.ale pairs found under {root}")
    return [TimelinePair(stem=stem, edl=edls[stem], ale=ales[stem]) for stem in stems]


def _discover_video_folders(root: Path) -> dict[str, Path]:
    folders: dict[str, Path] = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        video_id = _extract_video_id(child.name)
        if video_id:
            folders[video_id] = child
    return folders


def parse_edl_events(path: Path) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        match = EDL_EVENT_RE.match(line)
        if not match:
            continue
        events.append(
            {
                "index": str(int(match.group("num"))),
                "src_in": _format_timecode(match.group("src_in")),
                "src_out": _format_timecode(match.group("src_out")),
                "rec_in": _format_timecode(match.group("rec_in")),
                "rec_out": _format_timecode(match.group("rec_out")),
                "src_in_timecode": match.group("src_in"),
                "src_out_timecode": match.group("src_out"),
            }
        )
    if not events:
        raise ValueError(f"No EDL events found in {path}")
    return events


def _parse_ale_rows(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = text.splitlines()
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    in_data = False
    for line in lines:
        if line.strip() == "Column":
            header = None
            continue
        if header is None and "\t" in line and "Name" in line.split("\t"):
            header = line.split("\t")
            continue
        if line.strip() == "Data":
            in_data = True
            continue
        if not in_data or not header or not line.strip():
            continue
        cells = line.split("\t")
        rows.append({name: cells[idx] if idx < len(cells) else "" for idx, name in enumerate(header)})
    if not rows:
        raise ValueError(f"No ALE data rows found in {path}")
    return rows


def parse_ale_sources(path: Path) -> list[str]:
    rows = _parse_ale_rows(path)
    sources = [row.get("Name") or row.get("Display Name") or "" for row in rows]
    if not any(sources):
        raise ValueError(f"No ALE source names found in {path}")
    return sources


def _parse_ale_source_file_paths(path: Path) -> list[str]:
    """Return ALE source paths in row order for audit evidence."""
    return [row.get("Source File Path") or row.get("UNC") or "" for row in _parse_ale_rows(path)]


def parse_ale_frame_rate(path: Path) -> float:
    for line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        if line.strip() == "Column":
            break
        key, separator, value = line.partition("\t")
        if separator and key.strip().upper() == "FPS":
            try:
                frame_rate = float(value.strip())
            except ValueError:
                break
            if frame_rate > 0:
                return frame_rate
    return 0.0


def _group_all_timeline_pairs(
    pairs: list[TimelinePair],
    ignored_edl_events: set[tuple[str, int]] | None = None,
) -> dict[str, list[TimelineEvent]]:
    groups: dict[str, list[TimelineEvent]] = {}
    for pair in pairs:
        pair_groups = group_events_by_video(
            parse_edl_events(pair.edl),
            parse_ale_sources(pair.ale),
            pair.stem,
            ignored_edl_events=ignored_edl_events,
            frame_rate=parse_ale_frame_rate(pair.ale),
        )
        for video_id, events in pair_groups.items():
            groups.setdefault(video_id, []).extend(events)
    return groups


def group_events_by_video(
    edl_events: list[dict[str, str]],
    ale_sources: list[str],
    timeline: str,
    ignored_edl_events: set[tuple[str, int]] | None = None,
    frame_rate: float = 0.0,
) -> dict[str, list[TimelineEvent]]:
    if len(edl_events) != len(ale_sources):
        raise ValueError(
            f"{timeline}: EDL event count {len(edl_events)} does not match ALE row count {len(ale_sources)}"
        )
    groups: dict[str, list[TimelineEvent]] = {}
    for pos, event in enumerate(edl_events):
        event_number = int(event["index"])
        if _is_ignored_edl_event(timeline, event_number, ignored_edl_events):
            continue
        source = ale_sources[pos] if pos < len(ale_sources) else ""
        video_id = _extract_video_id(source) or "UNKNOWN"
        timeline_event = TimelineEvent(
            index=event_number,
            timeline=timeline,
            video_id=video_id,
            source_name=source,
            rec_in=event["rec_in"],
            rec_out=event["rec_out"],
            src_in=event["src_in"],
            src_out=event["src_out"],
            src_in_timecode=event.get("src_in_timecode", ""),
            src_out_timecode=event.get("src_out_timecode", ""),
            frame_rate=frame_rate,
        )
        groups.setdefault(video_id, []).append(timeline_event)
    return groups


def _select_video_ids(
    folders: dict[str, Path],
    events: dict[str, list[TimelineEvent]],
    video_ids: list[str] | None,
    limit_videos: int | None,
) -> list[str]:
    if video_ids:
        selected = [item for item in video_ids if item in folders or item in events]
    else:
        selected = [item for item in events if item != "UNKNOWN"]
        selected += [item for item in folders if item not in events]
    if limit_videos and limit_videos > 0:
        selected = selected[:limit_videos]
    return selected


def _build_video_precheck(
    video_id: str,
    folder: Path | None,
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    fetch_error: str,
    max_time_drift_seconds: int,
    comment_json_path: Path | None = None,
    event_overrides: dict[int, CommentEventOverride] | None = None,
    title_reviews: dict[int, CommentTitleReview] | None = None,
    include_audio_files: bool = False,
) -> VideoPrecheck:
    expected_count = len(events)
    local_file_count = _count_video_files(folder, include_audio=include_audio_files) if folder else 0
    comment_songs = _complete_known_synth_artists(comment_songs)
    comment_songs = _prefer_complete_artist_candidates(
        comment_songs,
        expected_count,
        events,
        max_time_drift_seconds,
    )
    slice_decisions, extra_comments = _build_slice_decisions(
        events,
        comment_songs,
        folder,
        max_time_drift_seconds=max_time_drift_seconds,
        include_audio_files=include_audio_files,
    )
    slice_decisions = _apply_comment_event_overrides(
        video_id,
        slice_decisions,
        event_overrides,
    )
    slice_decisions = _apply_comment_title_reviews(
        video_id,
        slice_decisions,
        title_reviews,
    )
    ignored_event_numbers = {
        decision.event_number
        for decision in slice_decisions
        if decision.decision == "ignored_small_slice" and decision.event_number > 0
    }
    alignment_field = _choose_comment_alignment_field(events, comment_songs, max_time_drift_seconds)
    matched_comment_indices = _best_comment_indices_for_events(
        events,
        comment_songs,
        max_time_drift_seconds,
        alignment_field=alignment_field,
    )
    excluded_comment_indices = sorted(
        {
            comment_index
            for event_index, event in enumerate(events)
            if event.index in ignored_event_numbers
            and event_index < len(matched_comment_indices)
            and (comment_index := matched_comment_indices[event_index]) is not None
        }
    )
    eligible_expected_count = sum(
        decision.decision != "ignored_small_slice" for decision in slice_decisions
    )
    missing_artist_count = sum(
        1
        for item in slice_decisions
        if item.reason in {"评论候选缺歌手", "评论候选缺音源"}
    )
    needs_asr_count = sum(1 for item in slice_decisions if item.decision == "needs_asr")
    needs_title_review_count = sum(
        1 for item in slice_decisions if item.decision == "needs_title_review"
    )
    use_comment_count = sum(1 for item in slice_decisions if item.decision == "use_comment")
    ignored_small_count = sum(1 for item in slice_decisions if item.decision == "ignored_small_slice")
    reasons: list[str] = []
    if fetch_error:
        reasons.append(f"评论区抓取失败：{fetch_error}")
    if folder is None and eligible_expected_count:
        reasons.append("根目录未找到该视频 ID 对应的视频文件夹；仅影响本地 ASR 执行，不影响 ALE/EDL 评论覆盖判定")
    if folder is not None and eligible_expected_count and local_file_count == 0:
        reasons.append("对应视频文件夹内未找到视频切片文件；仅影响本地 ASR 执行，不影响 ALE/EDL 评论覆盖判定")
    if expected_count and needs_asr_count:
        reasons.append(f"切片级评论覆盖不足：{needs_asr_count} 段需要 ASR，{use_comment_count} 段可直接用评论")
    if needs_title_review_count:
        reasons.append(
            f"评论有歌名但缺歌手/音源：{needs_title_review_count} 段须先联网核对同名歧义，"
            "未核对前不进入 ASR"
        )
    if ignored_small_count:
        reasons.append(f"已排除 {ignored_small_count} 段不超过 {MINIMUM_ASR_SLICE_SECONDS:g} 秒的短片段")
    if extra_comments:
        reasons.append(f"发现 {len(extra_comments)} 条未匹配到 EDL 段的额外评论候选，已单独列出")
    if local_file_count and eligible_expected_count and local_file_count < eligible_expected_count:
        reasons.append(f"本地有效切片数量少 {eligible_expected_count - local_file_count} 个；仅影响本地 ASR 执行，不影响 ALE/EDL 评论覆盖判定")
    if local_file_count and eligible_expected_count and local_file_count > eligible_expected_count:
        reasons.append(f"本地切片数量多 {local_file_count - eligible_expected_count} 个；多余切片按大小规则处理")
    if not comment_songs:
        reasons.append("未抓到可用评论区时间戳歌单")
    if missing_artist_count:
        reasons.append(f"评论区有 {missing_artist_count} 行缺歌手/音源")
    if expected_count == 0:
        reasons.append("ALE/EDL 未匹配到该视频切片")
    complete_comment_candidates = (
        expected_count > 0
        and slice_decisions
        and all(
            item.decision in {"use_comment", "verified_source", "ignored_small_slice"}
            for item in slice_decisions
        )
        and not fetch_error
    )
    verified_complete = complete_comment_candidates and all(
        item.decision in {"verified_source", "ignored_small_slice"}
        for item in slice_decisions
    )
    decision = (
        "verified_complete"
        if verified_complete
        else "comment_candidate_complete"
        if complete_comment_candidates
        else "needs_title_review"
        if needs_title_review_count
        else "needs_asr"
    )
    if decision in {"verified_complete", "comment_candidate_complete"}:
        reasons = [reason for reason in reasons if not reason.startswith("发现 ")]
    if decision == "comment_candidate_complete":
        reasons.append("评论候选仅完成时间对齐，歌名和歌手尚未完成联网规范化")
    date = ""
    folder_name = ""
    if folder:
        folder_name = folder.name
        date = _extract_video_date(folder.name)
    elif events:
        folder_name = Path(events[0].source_name).stem
        date = _extract_video_date(events[0].source_name)
    return VideoPrecheck(
        video_id=video_id,
        date=date,
        folder_name=folder_name,
        expected_count=expected_count,
        local_file_count=local_file_count,
        comment_song_count=len(comment_songs),
        missing_artist_count=missing_artist_count,
        decision=decision,
        reasons=reasons,
        events=events,
        comment_songs=comment_songs,
        folder_path=folder,
        fetch_error=fetch_error,
        comment_json_path=comment_json_path,
        slice_decisions=slice_decisions,
        extra_comments=extra_comments,
        excluded_comment_indices=excluded_comment_indices,
    )


def _load_comment_artist_overrides(root: Path) -> dict[str, dict[str, str]]:
    path = root / COMMENT_ARTIST_OVERRIDES_FILE
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{COMMENT_ARTIST_OVERRIDES_FILE} must be a JSON object")
    overrides: dict[str, dict[str, str]] = {}
    for video_id, entries in data.items():
        if not isinstance(video_id, str) or not isinstance(entries, dict):
            continue
        normalized_entries: dict[str, str] = {}
        for title, artist in entries.items():
            if not isinstance(title, str) or not isinstance(artist, str):
                continue
            title_key = _normalize_override_key(title)
            artist_value = artist.strip()
            if title_key and artist_value:
                normalized_entries[title_key] = artist_value
        if normalized_entries:
            overrides[video_id] = normalized_entries
    return overrides


def _load_comment_event_overrides(
    root: Path,
) -> dict[str, dict[int, CommentEventOverride]]:
    path = root / COMMENT_EVENT_OVERRIDES_FILE
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{COMMENT_EVENT_OVERRIDES_FILE} must be a JSON object")
    overrides: dict[str, dict[int, CommentEventOverride]] = {}
    for video_id, entries in data.items():
        if not isinstance(video_id, str) or not video_id.strip() or not isinstance(entries, dict):
            raise ValueError(
                f"{COMMENT_EVENT_OVERRIDES_FILE}: every video entry must be an object"
            )
        video_overrides: dict[int, CommentEventOverride] = {}
        for event_key, payload in entries.items():
            try:
                event_number = int(event_key)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{COMMENT_EVENT_OVERRIDES_FILE}: invalid event number {event_key!r} "
                    f"for {video_id}"
                ) from exc
            if event_number <= 0 or not isinstance(payload, dict):
                raise ValueError(
                    f"{COMMENT_EVENT_OVERRIDES_FILE}: event {event_key!r} for {video_id} "
                    "must be a positive-numbered object"
                )
            title = _clean_song_or_artist_part(str(payload.get("title", "")))
            artist = _clean_artist_part(str(payload.get("artist", "")))
            evidence = str(payload.get("evidence", "")).strip()
            candidate = CommentSong("", title, artist, "")
            if not title or not _is_semantically_complete_artist(candidate):
                raise ValueError(
                    f"{COMMENT_EVENT_OVERRIDES_FILE}: event {event_number} for {video_id} "
                    "must contain a complete title and artist"
                )
            naming_error = final_song_identity_error(title, artist)
            if naming_error:
                raise ValueError(
                    f"{COMMENT_EVENT_OVERRIDES_FILE}: event {event_number} for {video_id}: "
                    f"{naming_error}"
                )
            video_overrides[event_number] = CommentEventOverride(
                title=title,
                artist=artist,
                evidence=evidence,
            )
        if video_overrides:
            overrides[video_id] = video_overrides
    return overrides


def _load_comment_title_reviews(
    root: Path,
) -> dict[str, dict[int, CommentTitleReview]]:
    path = root / COMMENT_TITLE_REVIEWS_FILE
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{COMMENT_TITLE_REVIEWS_FILE} must be a JSON object")
    reviews: dict[str, dict[int, CommentTitleReview]] = {}
    for video_id, entries in data.items():
        if not isinstance(video_id, str) or not video_id.strip() or not isinstance(entries, dict):
            raise ValueError(
                f"{COMMENT_TITLE_REVIEWS_FILE}: every video entry must be an object"
            )
        video_reviews: dict[int, CommentTitleReview] = {}
        for event_key, payload in entries.items():
            try:
                event_number = int(event_key)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: invalid event number {event_key!r} "
                    f"for {video_id}"
                ) from exc
            if event_number <= 0 or not isinstance(payload, dict):
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_key!r} for {video_id} "
                    "must be a positive-numbered object"
                )
            if not isinstance(payload.get("ambiguous"), bool):
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                    "must contain boolean ambiguous"
                )
            ambiguous = bool(payload["ambiguous"])
            raw_needs_asr = payload.get("needs_asr", False)
            if not isinstance(raw_needs_asr, bool):
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                    "needs_asr must be boolean"
                )
            needs_asr = bool(raw_needs_asr)
            if ambiguous and needs_asr:
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                    "cannot set both ambiguous and needs_asr"
                )
            title = _clean_song_or_artist_part(str(payload.get("title", "")))
            artist = _clean_artist_part(str(payload.get("artist", "")))
            evidence = str(payload.get("evidence", "")).strip()
            raw_matches = payload.get("same_title_matches", [])
            if not isinstance(raw_matches, list):
                raise ValueError(
                    f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                    "same_title_matches must be a list"
                )
            matches: list[tuple[str, str]] = []
            for item in raw_matches:
                if not isinstance(item, dict):
                    continue
                match_artist = _clean_artist_part(str(item.get("artist", "")))
                match_url = independent_verification_url(str(item.get("url", "")))
                if match_artist:
                    matches.append((match_artist, match_url))
            if needs_asr:
                if not title:
                    raise ValueError(
                        f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                        "needs_asr requires the unresolved title"
                    )
            elif ambiguous:
                distinct_artists = {
                    _normalize_override_key(match_artist)
                    for match_artist, _url in matches
                }
                if len(matches) < 2 or len(distinct_artists) < 2:
                    raise ValueError(
                        f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                        "ambiguous=true requires at least two distinct same-title artists"
                    )
            else:
                if not title:
                    raise ValueError(
                        f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                        "ambiguous=false requires the verified title"
                    )
                candidate = CommentSong("", "", artist, "")
                if not _is_semantically_complete_artist(candidate):
                    raise ValueError(
                        f"{COMMENT_TITLE_REVIEWS_FILE}: event {event_number} for {video_id} "
                        "ambiguous=false requires a complete artist"
                    )
            video_reviews[event_number] = CommentTitleReview(
                ambiguous=ambiguous,
                needs_asr=needs_asr,
                title=title,
                artist=artist,
                evidence=evidence,
                same_title_matches=tuple(matches),
            )
        if video_reviews:
            reviews[video_id] = video_reviews
    return reviews


def _apply_comment_title_reviews(
    video_id: str,
    slice_decisions: list[SliceDecision],
    reviews: dict[int, CommentTitleReview] | None,
) -> list[SliceDecision]:
    reviews = reviews or {}
    updated: list[SliceDecision] = []
    seen: set[int] = set()
    for current in slice_decisions:
        if current.reason_code != "missing_artist_review":
            updated.append(current)
            continue
        review = reviews.get(current.event_number)
        if review is None:
            updated.append(
                replace(
                    current,
                    decision="needs_title_review",
                    reason=(
                        "评论已有歌名但缺歌手/音源；须先联网核对是否存在同名歌曲，"
                        "未核对前不切 WAV"
                    ),
                )
            )
            continue
        seen.add(current.event_number)
        if review.needs_asr:
            updated.append(
                replace(
                    current,
                    decision="needs_asr",
                    reason=(
                        "评论有歌名但独立来源仍不足，先定向 ASR，再与歌词/官方来源联合核对归属"
                    ),
                    reason_code="missing_artist_review_needs_asr",
                    evidence=review.evidence,
                )
            )
            continue
        if review.ambiguous:
            evidence = "；".join(
                f"{artist} {url}"
                for artist, url in review.same_title_matches
            )
            updated.append(
                replace(
                    current,
                    decision="needs_asr",
                    reason="联网核对发现不同歌手的同名歌曲，须用歌词 ASR 判定归属",
                    reason_code="missing_artist_same_title_ambiguous",
                    evidence=evidence,
                )
            )
            continue
        verified_title = review.title or current.song
        naming_error = final_song_identity_error(verified_title, review.artist)
        if naming_error:
            raise ValueError(
                f"{COMMENT_TITLE_REVIEWS_FILE}: event {current.event_number} for "
                f"{video_id}: {naming_error}"
            )
        updated.append(
            replace(
                current,
                song=verified_title,
                artist=review.artist,
                decision="verified_source",
                reason=f"联网核对未发现同名歧义并补全歌手：{review.evidence}",
                reason_code="unique_title_artist_verified",
                evidence=review.evidence,
            )
        )
    known_events = {item.event_number for item in slice_decisions}
    unknown = sorted(set(reviews) - known_events)
    if unknown:
        raise ValueError(
            f"{COMMENT_TITLE_REVIEWS_FILE}: {video_id} contains reviews for "
            f"unknown EDL events: {unknown}"
        )
    # Parser improvements (for example newly reading YouTube chapter labels)
    # may fill an artist that was missing when the review file was created.
    # Keeping that valid old review must not make a resumed batch fail.
    return updated


def _apply_comment_event_overrides(
    video_id: str,
    slice_decisions: list[SliceDecision],
    overrides: dict[int, CommentEventOverride] | None,
) -> list[SliceDecision]:
    if not overrides:
        return slice_decisions
    updated = list(slice_decisions)
    by_event: dict[int, list[int]] = {}
    for position, decision in enumerate(updated):
        by_event.setdefault(decision.event_number, []).append(position)
    for event_number, override in overrides.items():
        positions = by_event.get(event_number, [])
        if len(positions) != 1:
            raise ValueError(
                f"{COMMENT_EVENT_OVERRIDES_FILE}: event {event_number} for {video_id} "
                f"matched {len(positions)} EDL rows; expected exactly 1"
            )
        position = positions[0]
        current = updated[position]
        if current.decision not in {"use_comment", "needs_asr", "verified_source"}:
            raise ValueError(
                f"{COMMENT_EVENT_OVERRIDES_FILE}: event {event_number} for {video_id} "
                f"cannot replace decision {current.decision!r}"
            )
        reason = f"已用独立来源按事件核验：{override.evidence}"
        updated[position] = replace(
            current,
            matched_comment=f"[event override] {override.title} / {override.artist}",
            song=override.title,
            artist=override.artist,
            decision="verified_source",
            reason=reason,
            reason_code="verified_event_override",
            evidence=override.evidence,
        )
    return updated


def _apply_comment_artist_overrides(
    video_id: str,
    comment_songs: list[CommentSong],
    overrides: dict[str, dict[str, str]],
) -> list[CommentSong]:
    video_overrides = overrides.get(video_id)
    if not video_overrides:
        return comment_songs
    updated: list[CommentSong] = []
    changed = False
    for song in comment_songs:
        if song.has_artist:
            updated.append(song)
            continue
        artist = video_overrides.get(_normalize_override_key(song.title))
        if not artist:
            updated.append(song)
            continue
        updated.append(replace(song, artist=artist))
        changed = True
    return updated if changed else comment_songs


def _normalize_override_key(text: str) -> str:
    return re.sub(r"\s+", "", _clean_song_or_artist_part(text)).casefold()


def _complete_known_synth_artists(comment_songs: list[CommentSong]) -> list[CommentSong]:
    updated: list[CommentSong] = []
    changed = False
    for song in comment_songs:
        normalized_song = _normalize_comment_song_fields(song)
        completed_artist = (
            _known_title_artist_completion(normalized_song.title, normalized_song.artist)
            or _known_synth_artist_completion(normalized_song.title, normalized_song.artist)
            or _separated_synth_artist_completion(
                normalized_song.title,
                normalized_song.artist,
            )
        )
        artist = _normalize_feat_spacing(completed_artist or normalized_song.artist)
        if artist != normalized_song.artist:
            normalized_song = replace(normalized_song, artist=artist)
        if normalized_song != song:
            updated.append(normalized_song)
            changed = True
        else:
            updated.append(song)
    return updated if changed else comment_songs


def _normalize_comment_song_fields(song: CommentSong) -> CommentSong:
    title = _clean_song_or_artist_part(song.title)
    artist = _clean_artist_part(song.artist)
    title, artist = _known_comment_song_normalization(title, artist)
    title = _known_comment_title_normalization(title, artist)
    return replace(song, title=title, artist=artist)


def _known_comment_song_normalization(title: str, artist: str) -> tuple[str, str]:
    title_key = _normalize_synth_key(title)
    artist_key = _normalize_synth_key(artist)
    for (known_title, known_artist), normalized in COMMENT_SONG_NORMALIZATIONS.items():
        if title_key == _normalize_synth_key(known_title) and artist_key == _normalize_synth_key(known_artist):
            return normalized
    return title, artist


def _known_comment_title_normalization(title: str, artist: str) -> str:
    title_key = _normalize_synth_key(title)
    artist_key = _normalize_synth_key(artist)
    for (known_title, known_artist), normalized_title in COMMENT_TITLE_NORMALIZATIONS.items():
        if title_key == _normalize_synth_key(known_title) and artist_key == _normalize_synth_key(known_artist):
            return normalized_title
    return title


def _known_title_artist_completion(title: str, artist: str) -> str:
    if artist and artist != "未記載":
        return ""
    title_key = _normalize_synth_key(title)
    for known_title, completed_artist in TITLE_ARTIST_COMPLETIONS.items():
        if title_key == _normalize_synth_key(known_title):
            return completed_artist
    return ""


def _known_synth_artist_completion(title: str, artist: str) -> str:
    title_key = _normalize_synth_key(title)
    artist_key = _normalize_synth_key(artist)
    for (known_title, known_artist), completed_artist in SYNTH_ARTIST_COMPLETIONS.items():
        if title_key == _normalize_synth_key(known_title) and artist_key == _normalize_synth_key(known_artist):
            return completed_artist
    return ""


def _normalize_feat_spacing(artist: str) -> str:
    value = re.sub(r"\b(?:ft|feat|featuring)\.?\s+", "feat.", artist, flags=re.IGNORECASE)
    return re.sub(r"\bfeat\.\s+", "feat.", value, flags=re.IGNORECASE)


def _separated_synth_artist_completion(title: str, artist: str) -> str:
    producer, voices = _split_synth_producer_and_voices(artist)
    if not producer or not voices:
        return ""
    known = _known_synth_artist_completion(title, producer)
    if known:
        return known
    return f"{producer} feat.{voices}"


def _split_synth_producer_and_voices(artist: str) -> tuple[str, str]:
    if not artist or "feat." in artist.casefold():
        return "", ""
    match = re.match(r"^\s*(?P<producer>.+?)\s*[／/]\s*(?P<voices>.+?)\s*$", artist)
    if not match:
        return "", ""
    producer = _clean_song_or_artist_part(match.group("producer"))
    voices = _normalize_synth_voice_list(match.group("voices"))
    if not producer or not voices:
        return "", ""
    if not any(keyword.casefold() in voices.casefold() for keyword in SYNTH_VOICE_KEYWORDS):
        return "", ""
    return producer, voices


def _normalize_synth_voice_list(text: str) -> str:
    value = re.sub(r"\s*[（(]\s*\d{4}\s*年\s*[）)]\s*", "", text)
    value = _clean_song_or_artist_part(value)
    value = re.sub(r"\s*(?:,|，|、|／|/|・|･)\s*", "・", value)
    value = re.sub(r"\s+", " ", value).strip(" ・")
    return value


def _is_semantically_complete_artist(song: CommentSong) -> bool:
    if not song.has_artist:
        return False
    if _is_artist_metadata_only(song.artist):
        return False
    if _known_synth_artist_completion(song.title, song.artist):
        return False
    artist_key = _normalize_synth_key(song.artist)
    return not (artist_key in SYNTH_PRODUCER_ALIASES and "feat." not in song.artist.casefold())


def final_song_identity_error(title: str, artist: str) -> str:
    """Return the production-blocking naming error for one final song identity."""
    title = (title or "").strip()
    artist = (artist or "").strip()
    if "\t" in title or "\t" in artist or SONG_SOURCE_SUFFIX_RE.search(title) or SONG_SOURCE_SUFFIX_RE.search(artist):
        return "时间戳和主歌单均禁止追加歌曲来源尾注"
    if not title or not artist:
        return "歌名或歌手为空"
    if FEATURED_ARTIST_IN_TITLE_RE.search(title):
        return "客演者必须放在歌手字段，格式为 主艺人 feat. 客演者；歌名只保留歌曲本体"
    normalized_identity = (
        unicodedata.normalize("NFKC", title).casefold(),
        unicodedata.normalize("NFKC", artist).casefold(),
    )
    canonical_identity = NONCANONICAL_LOCALIZED_SONG_IDENTITIES.get(normalized_identity)
    if canonical_identity:
        canonical_title, canonical_artist = canonical_identity
        return (
            "日文原曲禁止使用罗马音或海外商店本地化标题；"
            f"应写成「{canonical_title} - {canonical_artist}」"
        )
    spaced_feat = re.search(r"\bfeat\.(?P<space>\s+)(?P<voice>.+)$", artist, flags=re.IGNORECASE)
    if spaced_feat:
        producer = artist[: spaced_feat.start()].strip()
        voice = spaced_feat.group("voice")
        is_known_synth_producer = _normalize_synth_key(producer) in SYNTH_PRODUCER_ALIASES
        has_synth_voice = any(
            keyword.casefold() in voice.casefold()
            for keyword in SYNTH_VOICE_KEYWORDS
        )
        if is_known_synth_producer or has_synth_voice:
            return "术力口 feat. 后禁止空格，必须写成 P主 feat.音源"
    if not _is_semantically_complete_artist(CommentSong("", title, artist, "")):
        if _known_synth_artist_completion(title, artist):
            return "术力口歌手缺少音源，必须写成 P主 feat.音源"
        artist_key = _normalize_synth_key(artist)
        if artist_key in SYNTH_PRODUCER_ALIASES and "feat." not in artist.casefold():
            return "术力口歌手缺少音源，必须写成 P主 feat.音源"
        return "歌手字段不完整"
    return ""


def has_independent_verification_evidence(evidence: str) -> bool:
    """Require an auditable external source URL, not a comment or bare ASR claim."""
    return bool(independent_verification_url(evidence))


def independent_verification_url(evidence: str) -> str:
    match = re.search(r"https?://[^\s]+", evidence or "", flags=re.IGNORECASE)
    return match.group(0).rstrip(".,;，。；）)]}") if match else ""


def _is_artist_metadata_only(artist: str) -> bool:
    value = _normalize_section_marker(_clean_song_or_artist_part(artist))
    if not value:
        return True
    return bool(
        re.fullmatch(
            r"(?:原キー|原key|key|キー|男性キー|女性キー|うろ覚え|曖昧|途中まで|ワンコーラス|ショートver\.?|shortver\.?|short|はなうたワンフレーズver\.?|acappella|アカペラ)",
            value,
            flags=re.I,
        )
    )


def _normalize_synth_key(text: str) -> str:
    value = _clean_song_or_artist_part(text)
    value = value.replace("Ｐ", "P").replace("ｐ", "p")
    return re.sub(r"[\s　・･._\-／/]+", "", value).casefold()


def _build_slice_decisions(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    folder: Path | None,
    max_time_drift_seconds: int,
    include_audio_files: bool = False,
) -> tuple[list[SliceDecision], list[ExtraComment]]:
    local_files = _direct_video_files_for_precheck(folder, include_audio=include_audio_files)
    local_files_by_event = _direct_video_files_by_event_index(local_files)
    decisions: list[SliceDecision] = []
    alignment_field = _choose_comment_alignment_field(events, comment_songs, max_time_drift_seconds)
    matched_indices = _best_comment_indices_for_events(
        events,
        comment_songs,
        max_time_drift_seconds,
        alignment_field=alignment_field,
    )
    used_comment_indices = {idx for idx in matched_indices if idx is not None}
    unused_comment_indices = set(range(len(comment_songs))) - used_comment_indices
    for event_idx, event in enumerate(events):
        local_file = local_files_by_event.get(event.index)
        if local_file is None and not local_files_by_event and event_idx < len(local_files):
            local_file = local_files[event_idx]
        local_file_path = str(local_file.resolve()) if local_file else ""
        candidate_index = matched_indices[event_idx] if event_idx < len(matched_indices) else None
        if _event_duration_seconds(event) <= IGNORED_SMALL_SLICE_MAX_SECONDS:
            decisions.append(
                SliceDecision(
                    index=event_idx + 1,
                    source_in=event.src_in,
                    source_out=event.src_out,
                    local_file_path=local_file_path,
                    matched_comment="",
                    song="",
                    artist="",
                    decision="ignored_small_slice",
                    reason=f"片段不超过 {IGNORED_SMALL_SLICE_MAX_SECONDS:g} 秒，不进入 ASR/GPT",
                    event_number=event.index,
                    reason_code="ignored_small_slice",
                )
            )
            continue
        if candidate_index is None:
            timestamp_mismatch = bool(unused_comment_indices)
            decisions.append(
                SliceDecision(
                    index=event_idx + 1,
                    source_in=event.src_in,
                    source_out=event.src_out,
                    local_file_path=local_file_path,
                    matched_comment="",
                    song="",
                    artist="",
                    decision="needs_asr",
                    reason=(
                        "存在未对齐评论候选，疑似评论时间戳错误或切片边界冲突"
                        if timestamp_mismatch
                        else "评论歌单未覆盖该 EDL 事件"
                    ),
                    event_number=event.index,
                    reason_code=(
                        "timestamp_mismatch"
                        if timestamp_mismatch
                        else "comment_uncovered"
                    ),
                )
            )
            continue
        song = comment_songs[candidate_index]
        if not song.has_artist:
            decision = "needs_asr"
            reason = "评论候选缺歌手"
            reason_code = "missing_artist_review"
        elif not _is_semantically_complete_artist(song):
            decision = "needs_asr"
            reason = "评论候选缺音源"
            reason_code = "missing_artist_review"
        elif not song.title:
            decision = "needs_asr"
            reason = "评论候选缺歌名"
            reason_code = "comment_uncovered"
        else:
            decision = "use_comment"
            reason = "评论时间与 EDL source 对齐且歌名歌手齐全"
            reason_code = "comment_candidate"
        decisions.append(
            SliceDecision(
                index=event_idx + 1,
                source_in=event.src_in,
                source_out=event.src_out,
                local_file_path=local_file_path,
                matched_comment=f"{song.time} {song.title} / {song.artist if song.artist else '未記載'}",
                song=song.title,
                artist=song.artist,
                decision=decision,
                reason=reason,
                event_number=event.index,
                reason_code=reason_code,
            )
        )
    extras: list[ExtraComment] = []
    for idx, song in enumerate(comment_songs):
        if idx in used_comment_indices:
            continue
        reason = "未匹配到任何 EDL source 起点，作为额外评论候选保留"
        if _is_near_any_event_source_out(song.time, events):
            reason = "接近某个 EDL source out，疑似下一段起点或章节边界，不作为当前切片直用候选"
        else:
            seconds = _time_to_seconds(song.time)
            containing = [
                part for part, event in enumerate(events, 1)
                if _timecode_to_precise_seconds(event.src_in_timecode or event.src_in, event.frame_rate)
                < seconds < _timecode_to_precise_seconds(event.src_out_timecode or event.src_out, event.frame_rate)
            ]
            if len(containing) == 1:
                reason = f"候选位于现有 P{containing[0]} 内；用该段 SRT/音频核对是否连唱，勿顺延后续分 P"
        extras.append(
            ExtraComment(
                time=song.time,
                title=song.title,
                artist=song.artist,
                reason=reason,
                raw=song.raw,
            )
        )
    return decisions, extras


def _best_comment_indices_for_events(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    max_time_drift_seconds: int,
    alignment_field: str = "src_in",
) -> list[int | None]:
    if not events:
        return []
    if not comment_songs:
        return [None] * len(events)

    def drift_for(event_idx: int, song_idx: int) -> float | None:
        event = events[event_idx]
        source_time = event.src_out if alignment_field == "src_out" else event.src_in
        source_timecode = (
            event.src_out_timecode if alignment_field == "src_out" else event.src_in_timecode
        ) or source_time
        song = comment_songs[song_idx]
        if song.time_inherited and song.segment_end:
            # Medley 継承条目は実タイムスタンプを持たない。有効区間
            # [段首, segment_end) に EDL イベントが収まれば一致とみなす。
            start_s = _time_to_seconds(song.time)
            end_s = _time_to_seconds(song.segment_end)
            event_s = _timecode_to_precise_seconds(source_timecode, frame_rate=event.frame_rate)
            if None not in (start_s, end_s, event_s) and start_s <= event_s < end_s:
                # ペナルティ付き一致：実タイムスタンプ条目（drift≈0〜数秒）を
                # 優先させつつ、区间内のイベントへも候補として紐づく。
                return 60.0
        drift = _comment_source_drift_seconds(
            song.time,
            source_timecode,
            frame_rate=event.frame_rate,
        )
        if drift is None or drift > max_time_drift_seconds:
            return None
        return drift

    @lru_cache(maxsize=None)
    def best(event_idx: int, song_idx: int) -> tuple[int, float]:
        if event_idx >= len(events) or song_idx >= len(comment_songs):
            return (0, 0)
        best_score = best(event_idx + 1, song_idx)
        skip_comment_score = best(event_idx, song_idx + 1)
        if _alignment_score_better(skip_comment_score, best_score):
            best_score = skip_comment_score
        drift = drift_for(event_idx, song_idx)
        if drift is not None:
            next_matches, next_total = best(event_idx + 1, song_idx + 1)
            match_score = (next_matches + 1, next_total + drift)
            if _alignment_score_better(match_score, best_score):
                best_score = match_score
        return best_score

    matched: list[int | None] = [None] * len(events)
    event_idx = 0
    song_idx = 0
    while event_idx < len(events) and song_idx < len(comment_songs):
        target_score = best(event_idx, song_idx)
        drift = drift_for(event_idx, song_idx)
        if drift is not None:
            next_matches, next_total = best(event_idx + 1, song_idx + 1)
            match_score = (next_matches + 1, next_total + drift)
            if match_score == target_score:
                matched[event_idx] = song_idx
                event_idx += 1
                song_idx += 1
                continue
        skip_comment_score = best(event_idx, song_idx + 1)
        if skip_comment_score == target_score:
            song_idx += 1
            continue
        event_idx += 1
    return matched


def _alignment_score_better(left: tuple[int, float], right: tuple[int, float]) -> bool:
    left_matches, left_total = left
    right_matches, right_total = right
    if left_matches != right_matches:
        return left_matches > right_matches
    return left_total < right_total


def _choose_comment_alignment_field(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    max_time_drift_seconds: int,
) -> str:
    if not events or not comment_songs:
        return "src_in"
    in_score = _greedy_alignment_score(events, comment_songs, "src_in", max_time_drift_seconds)
    out_score = _greedy_alignment_score(events, comment_songs, "src_out", max_time_drift_seconds)
    in_matches, in_total = in_score
    out_matches, out_total = out_score
    if out_matches > in_matches or (out_matches == in_matches and out_matches > 0 and out_total < in_total):
        return "src_out"
    return "src_in"


def _ordered_alignment_score(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    field: str,
    max_time_drift_seconds: int,
) -> tuple[int, float]:
    matches = 0
    total = 0.0
    for event, song in zip(events, comment_songs, strict=False):
        source_time = event.src_out if field == "src_out" else event.src_in
        source_timecode = (
            event.src_out_timecode if field == "src_out" else event.src_in_timecode
        ) or source_time
        drift = _comment_source_drift_seconds(song.time, source_timecode, frame_rate=event.frame_rate)
        if drift is None or drift > max_time_drift_seconds:
            total += max_time_drift_seconds + 1
            continue
        matches += 1
        total += drift
    return matches, total


def _direct_video_files_for_precheck(
    folder: Path | None,
    *,
    include_audio: bool = False,
) -> list[Path]:
    if not folder:
        return []
    exts = {".mp4", ".mkv", ".mov", ".webm", ".m4v"}
    if include_audio:
        exts.update({".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus"})
    try:
        return sorted(
            [item for item in folder.iterdir() if item.is_file() and item.suffix.lower() in exts],
            key=lambda item: item.name.lower(),
        )
    except OSError:
        return []


def _direct_video_files_by_event_index(files: list[Path]) -> dict[int, Path]:
    mapped: dict[int, Path] = {}
    for file_path in files:
        index = _video_file_event_index(file_path)
        if index > 0:
            mapped[index] = file_path
    return mapped


def _video_file_event_index(file_path: Path) -> int:
    match = re.match(r"^V\d+-(\d{1,6})", file_path.name, re.IGNORECASE)
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


def _event_duration_seconds(event: TimelineEvent) -> float:
    source_in = _timecode_to_precise_seconds(
        event.src_in_timecode or event.src_in,
        event.frame_rate,
    )
    source_out = _timecode_to_precise_seconds(
        event.src_out_timecode or event.src_out,
        event.frame_rate,
    )
    return max(0.0, source_out - source_in)


def _extract_video_id(text: str) -> str:
    standard = STANDARD_VIDEO_FOLDER_RE.search(text)
    if standard:
        return standard.group("id")
    loose = LOOSE_VIDEO_ID_RE.search(text)
    return loose.group("id") if loose else ""


def _extract_video_date(text: str) -> str:
    standard = STANDARD_VIDEO_FOLDER_RE.search(text)
    if standard:
        return standard.group("date")
    match = DATE_RE.search(text)
    if not match:
        return ""
    value = match.group("date")
    if len(value) == 8:
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value


def _prefer_complete_artist_candidates(
    comment_songs: list[CommentSong],
    expected_count: int,
    events: list[TimelineEvent] | None = None,
    max_time_drift_seconds: int = 120,
) -> list[CommentSong]:
    if expected_count <= 0:
        return comment_songs
    with_artist = [item for item in comment_songs if _is_semantically_complete_artist(item)]
    if len(with_artist) >= expected_count:
        if events:
            original_matches = _comment_event_match_count(comment_songs, events, max_time_drift_seconds)
            complete_matches = _comment_event_match_count(with_artist, events, max_time_drift_seconds)
            if complete_matches < original_matches:
                return comment_songs
        return with_artist
    return comment_songs


def _time_drift_reasons(
    events: list[TimelineEvent],
    comment_songs: list[CommentSong],
    max_time_drift_seconds: int,
) -> list[str]:
    if not events or not comment_songs or len(events) != len(comment_songs):
        return []
    alignment_field = _choose_comment_alignment_field(events, comment_songs, max_time_drift_seconds)
    drifted: list[str] = []
    for idx, (event, song) in enumerate(zip(events, comment_songs, strict=False), 1):
        source_time = event.src_out if alignment_field == "src_out" else event.src_in
        source_timecode = (
            event.src_out_timecode if alignment_field == "src_out" else event.src_in_timecode
        ) or source_time
        drift = _comment_source_drift_seconds(song.time, source_timecode, frame_rate=event.frame_rate)
        if drift is None:
            continue
        if drift > max_time_drift_seconds:
            drifted.append(
                f"{idx:02d} 段评论时间 {song.time} 与 EDL {alignment_field} "
                f"{source_time} 相差 {drift:.3f}s"
            )
    if not drifted:
        return []
    return [f"评论区时间戳与 EDL source 时间偏差过大：{'；'.join(drifted)}"]


def _comment_source_drift_seconds(
    comment_time: str,
    source_time: str,
    frame_rate: float = 0.0,
) -> float | None:
    comment_seconds = _time_to_seconds(comment_time)
    source_seconds = _timecode_to_precise_seconds(source_time, frame_rate)
    # Compound clips can export a zero source time even when comment timestamps are valid.
    if source_seconds == 0 and comment_seconds > 0:
        return None
    return abs(comment_seconds - source_seconds)


def _is_near_any_event_source_out(comment_time: str, events: list[TimelineEvent], max_drift_seconds: int = 30) -> bool:
    comment_seconds = _time_to_seconds(comment_time)
    if comment_seconds <= 0:
        return False
    for event in events:
        source_out = _timecode_to_precise_seconds(
            event.src_out_timecode or event.src_out,
            event.frame_rate,
        )
        if source_out and abs(comment_seconds - source_out) <= max_drift_seconds:
            return True
    return False


def _timecode_to_seconds(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    if len(parts) == 4:
        hours, minutes, seconds, _frames = parts
        return hours * 3600 + minutes * 60 + seconds
    return _time_to_seconds(value)


def _timecode_to_precise_seconds(value: str, frame_rate: float = 0.0) -> float:
    parts = [int(part) for part in value.split(":")]
    if len(parts) == 4:
        hours, minutes, seconds, frames = parts
        base = hours * 3600 + minutes * 60 + seconds
        return base + (frames / frame_rate if frame_rate > 0 else 0.0)
    return float(_time_to_seconds(value))


def _count_video_files(folder: Path | None, *, include_audio: bool = False) -> int:
    if not folder:
        return 0
    exts = {".mp4", ".mkv", ".mov", ".webm", ".m4v"}
    if include_audio:
        exts.update({".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus"})
    return sum(1 for item in folder.iterdir() if item.is_file() and item.suffix.lower() in exts)


def fetch_youtube_timestamp_songs(video_id: str) -> list[CommentSong]:
    return _select_best_comment_songs(fetch_youtube_timestamp_song_sources(video_id), [])


def fetch_youtube_timestamp_song_sources(video_id: str) -> list[list[CommentSong]]:
    sources, _raw_info = fetch_youtube_timestamp_song_sources_with_raw(video_id)
    return sources


def _load_or_fetch_comment_song_sources(video_id: str, comment_json_dir: Path | None) -> tuple[list[list[CommentSong]], Path | None]:
    comment_json_path = _comment_info_json_path(comment_json_dir, video_id)
    if comment_json_path:
        try:
            cached_info = json.loads(comment_json_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            cached_info = None
        if _has_info_json_source_text(cached_info):
            return _comment_song_sources_from_texts(_extract_info_json_comment_texts(cached_info)), comment_json_path

    sources, raw_info = fetch_youtube_timestamp_song_sources_with_raw(video_id)
    if not _has_info_json_source_text(raw_info):
        raise RuntimeError(
            f"{video_id} 评论缓存为空或不完整，匿名刷新也没有返回评论、简介或章节文本；"
            "未将空响应覆盖到缓存"
        )
    if comment_json_dir is None:
        return sources, None

    comment_json_dir.mkdir(parents=True, exist_ok=True)
    output_path = (comment_json_dir / f"{video_id}.info.json").resolve()
    output_path.write_text(json.dumps(raw_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return sources, output_path


def _has_info_json_source_text(data: Any) -> bool:
    return bool(_extract_info_json_comment_texts(data))


def fetch_youtube_timestamp_song_sources_with_raw(video_id: str) -> tuple[list[list[CommentSong]], dict[str, Any]]:
    url = f"https://www.youtube.com/watch?v={video_id}&hl=ja&persist_hl=1"
    html = _http_get(url)
    api_key = _extract_re(html, r'"INNERTUBE_API_KEY":"([^"]+)"')
    client_version = _extract_re(html, r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"') or "2.20260601.00.00"
    initial_data = _extract_json_after(html, "ytInitialData")
    continuation = _find_comments_continuation(initial_data)
    comments: list[str] = []
    comments_response: dict[str, Any] | None = None
    reply_responses: list[dict[str, Any]] = []
    if continuation:
        comments_response = _fetch_youtube_continuation(api_key, client_version, continuation)
        comments.extend(_extract_comment_texts(comments_response))
        reply_texts, reply_responses = _fetch_comment_reply_texts_with_responses(
            api_key,
            client_version,
            comments_response,
        )
        comments.extend(reply_texts)
    descriptions = _extract_description_candidates(initial_data)
    texts = [*comments, *descriptions]
    raw_info = {
        "id": video_id,
        "webpage_url": url,
        "description": "\n\n".join(descriptions),
        "comments": [{"text": text} for text in comments],
        "raw": {
            "initial_data": initial_data,
            "comments_response": comments_response,
            "reply_responses": reply_responses,
        },
    }
    return _comment_song_sources_from_texts(texts), raw_info


def _comment_info_json_path(comment_json_dir: Path | None, video_id: str) -> Path | None:
    if comment_json_dir is None or not comment_json_dir.is_dir():
        return None
    path = comment_json_dir / f"{video_id}.info.json"
    return path.resolve() if path.is_file() else None


def _load_info_json_timestamp_song_sources(path: Path) -> list[list[CommentSong]]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return _comment_song_sources_from_texts(_extract_info_json_comment_texts(data))


def _extract_info_json_comment_texts(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []
    texts: list[str] = []
    comments = data.get("comments")
    if isinstance(comments, dict):
        comment_items = list(comments.values())
    elif isinstance(comments, list):
        comment_items = comments
    else:
        comment_items = []
    for item in comment_items:
        text = _extract_info_json_comment_text(item)
        if text:
            texts.append(text)
    description = data.get("description")
    if isinstance(description, str) and description.strip():
        texts.append(description)
    texts.extend(_extract_info_json_chapter_texts(data))
    return list(dict.fromkeys(texts))


def _extract_info_json_chapter_texts(data: Any) -> list[str]:
    """Extract timestamped YouTube chapter labels from yt-dlp raw player JSON."""

    rows: list[tuple[str, str]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            marker = value.get("macroMarkersListItemRenderer")
            if isinstance(marker, dict):
                timestamp = _extract_info_json_text_value(
                    marker.get("timeDescription")
                )
                title = _extract_info_json_text_value(marker.get("title"))
                if timestamp and title and TIMESTAMP_RE.fullmatch(timestamp.strip()):
                    rows.append((timestamp.strip(), title.strip()))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(data)
    deduped = list(dict.fromkeys(rows))
    if not deduped:
        return []
    deduped.sort(key=lambda row: _time_to_seconds(row[0]))
    return ["\n".join(f"{timestamp} {title}" for timestamp, title in deduped)]


def _extract_info_json_comment_text(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    for key in ("text", "text_ext", "content", "message", "body", "comment"):
        text = _extract_info_json_text_value(item.get(key))
        if text:
            return text
    return ""


def _extract_info_json_text_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("text", "simpleText", "content"):
            text = _extract_info_json_text_value(value.get(key))
            if text:
                return text
    if isinstance(value, list):
        parts = [_extract_info_json_text_value(item) for item in value]
        return "".join(part for part in parts if part).strip()
    return ""


def _comment_song_sources_from_texts(texts: list[str]) -> list[list[CommentSong]]:
    sources: list[list[CommentSong]] = []
    for comment in texts:
        songs = _dedupe_comment_songs(_parse_timestamp_songs([comment]))
        if songs:
            sources.append(songs)
    return _with_merged_ordered_comment_source(sources)


def _select_best_comment_songs(sources: list[list[CommentSong]], events: list[TimelineEvent]) -> list[CommentSong]:
    if not sources:
        return []
    if not events:
        return max(sources, key=lambda songs: (len(songs), sum(1 for song in songs if song.has_artist)))
    expected = len(events)
    alignment_sources = [_alignment_comment_songs(source) for source in sources]
    alignment_sources = [source for source in alignment_sources if source]
    if alignment_sources:
        sources = alignment_sources
    return min(
        sources,
        key=lambda songs: (
            -_comment_event_match_count(songs, events),
            abs(len(songs) - expected),
            sum(1 for song in songs if not song.has_artist),
            _comment_event_total_drift(songs, events),
            -len(songs),
        ),
    )


def _alignment_comment_songs(songs: list[CommentSong]) -> list[CommentSong]:
    return sorted(
        [song for song in songs if not _is_alignment_noise_comment_song(song)],
        key=lambda song: (_time_to_seconds(song.time), _song_key(song.title), _song_key(song.artist)),
    )


def _is_alignment_noise_comment_song(song: CommentSong) -> bool:
    if re.search(r"(?:https?://|www\.|\b(?:youtu\.be|youtube\.com|discord\.gg)\b)", song.title, re.I):
        return True
    if song.has_artist:
        return _is_non_song_section_pair(song.title, song.artist) or _is_obviously_non_song_activity_title(song.title)
    return (
        _is_obviously_non_song_text(song.title)
        or _is_obviously_non_song_title_candidate(song.title)
        or _is_obviously_non_song_activity_title(song.title)
    )


def _with_merged_ordered_comment_source(sources: list[list[CommentSong]]) -> list[list[CommentSong]]:
    merged = _merge_ordered_comment_song_sources(sources)
    if not merged:
        return sources
    largest_source_len = max((len(source) for source in sources), default=0)
    if len(merged) <= largest_source_len:
        return sources
    return [merged, *sources]


def _merge_ordered_comment_song_sources(sources: list[list[CommentSong]]) -> list[CommentSong]:
    long_sources = [source for source in sources if len(source) >= 10]
    if len(long_sources) < 2:
        return []
    merged: list[CommentSong] = []
    last_seconds = -1
    for source in sorted(long_sources, key=lambda songs: _time_to_seconds(songs[0].time)):
        start_seconds = _time_to_seconds(source[0].time)
        end_seconds = _time_to_seconds(source[-1].time)
        if start_seconds <= last_seconds:
            continue
        if end_seconds <= start_seconds:
            continue
        merged.extend(source)
        last_seconds = end_seconds
    return _dedupe_comment_songs(merged) if len(merged) >= 20 else []


def _comment_event_total_drift(songs: list[CommentSong], events: list[TimelineEvent]) -> int:
    if not songs or not events:
        return 10**9
    in_matches, in_total = _greedy_alignment_score(events, songs, "src_in", 120)
    out_matches, out_total = _greedy_alignment_score(events, songs, "src_out", 120)
    unmatched_penalty = abs(len(songs) - len(events)) * 10_000
    in_penalty = (len(events) - in_matches) * 10_000
    out_penalty = (len(events) - out_matches) * 10_000
    return min(in_total + in_penalty, out_total + out_penalty) + unmatched_penalty


def _comment_event_alignment_score(
    songs: list[CommentSong],
    events: list[TimelineEvent],
    max_time_drift_seconds: int = 120,
) -> tuple[int, float]:
    in_score = _greedy_alignment_score(events, songs, "src_in", max_time_drift_seconds)
    out_score = _greedy_alignment_score(events, songs, "src_out", max_time_drift_seconds)
    return max(in_score, out_score, key=lambda item: (item[0], -item[1]))


def _comment_event_match_count(songs: list[CommentSong], events: list[TimelineEvent], max_time_drift_seconds: int = 120) -> int:
    if not songs or not events:
        return 0
    matches, _total = _comment_event_alignment_score(songs, events, max_time_drift_seconds)
    return matches


def _greedy_alignment_score(
    events: list[TimelineEvent],
    songs: list[CommentSong],
    field: str,
    max_time_drift_seconds: int,
) -> tuple[int, float]:
    matched_indices = _best_comment_indices_for_events(events, songs, max_time_drift_seconds, alignment_field=field)
    matches = sum(1 for idx in matched_indices if idx is not None)
    total = 0.0
    for event_idx, song_idx in enumerate(matched_indices):
        if song_idx is None:
            total += max_time_drift_seconds + 1
            continue
        event = events[event_idx]
        source_time = event.src_out if field == "src_out" else event.src_in
        source_timecode = (
            event.src_out_timecode if field == "src_out" else event.src_in_timecode
        ) or source_time
        drift = _comment_source_drift_seconds(
            songs[song_idx].time,
            source_timecode,
            frame_rate=event.frame_rate,
        )
        total += drift if drift is not None else max_time_drift_seconds + 1
    return matches, total


def _http_get(url: str) -> str:
    req = urllib.request.Request(url, headers=_headers())
    with _urlopen_with_retry(req) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={**_headers(), "Content-Type": "application/json"})
    with _urlopen_with_retry(req) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _urlopen_with_retry(req: urllib.request.Request, retries: int = 2) -> Any:
    for attempt in range(retries + 1):
        try:
            return urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as exc:
            if attempt >= retries or exc.code not in {429, 500, 502, 503, 504}:
                raise
            time.sleep(_retry_after_seconds(exc, attempt))
    raise RuntimeError("unreachable urlopen retry state")


def _retry_after_seconds(exc: urllib.error.HTTPError, attempt: int) -> float:
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), 30.0)
        except ValueError:
            pass
    return min(2.0 * (attempt + 1), 10.0)


def _fetch_youtube_continuation(api_key: str, client_version: str, continuation: str) -> dict[str, Any]:
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": client_version,
                "hl": "ja",
                "gl": "JP",
            }
        },
        "continuation": continuation,
    }
    return _http_post_json(f"https://www.youtube.com/youtubei/v1/next?prettyPrint=false&key={api_key}", payload)


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
    }


def _extract_re(text: str, pattern: str) -> str:
    match = re.search(pattern, text)
    return match.group(1) if match else ""


def _extract_json_after(text: str, marker: str) -> Any:
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"{marker} not found")
    start = text.find("{", idx)
    if start < 0:
        raise ValueError(f"{marker} object start not found")
    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : pos + 1])
    raise ValueError(f"{marker} object end not found")


def _find_comments_continuation(data: Any) -> str:
    for item in _walk_dicts(data):
        endpoint = item.get("continuationEndpoint")
        if not isinstance(endpoint, dict):
            continue
        token = endpoint.get("continuationCommand", {}).get("token")
        if token and _looks_like_comments_continuation(item):
            return token
    for item in _walk_dicts(data):
        token = item.get("continuationCommand", {}).get("token")
        if token:
            return token
    return ""


def _looks_like_comments_continuation(item: dict[str, Any]) -> bool:
    text = json.dumps(item, ensure_ascii=False)
    return "comment" in text.lower() or "コメント" in text


def _fetch_comment_reply_texts(
    api_key: str,
    client_version: str,
    comments_response: dict[str, Any],
    max_continuations: int = 20,
) -> list[str]:
    comments, _responses = _fetch_comment_reply_texts_with_responses(
        api_key,
        client_version,
        comments_response,
        max_continuations=max_continuations,
    )
    return comments


def _fetch_comment_reply_texts_with_responses(
    api_key: str,
    client_version: str,
    comments_response: dict[str, Any],
    max_continuations: int = 20,
) -> tuple[list[str], list[dict[str, Any]]]:
    comments: list[str] = []
    responses: list[dict[str, Any]] = []
    seen: set[str] = set()
    pending = _extract_comment_reply_continuation_tokens(comments_response)
    while pending and len(seen) < max_continuations:
        token = pending.pop(0)
        if token in seen:
            continue
        seen.add(token)
        response = _fetch_youtube_continuation(api_key, client_version, token)
        responses.append(response)
        comments.extend(_extract_comment_texts(response))
        for next_token in _extract_comment_reply_continuation_tokens(response):
            if next_token not in seen:
                pending.append(next_token)
    return comments, responses


def _extract_comment_reply_continuation_tokens(data: Any) -> list[str]:
    tokens: list[str] = []
    for item in _walk_dicts(data):
        replies = item.get("commentRepliesRenderer")
        if not isinstance(replies, dict):
            continue
        contents = replies.get("contents")
        if not isinstance(contents, list):
            continue
        for content in contents:
            if not isinstance(content, dict):
                continue
            renderer = content.get("continuationItemRenderer")
            if not isinstance(renderer, dict):
                continue
            token = renderer.get("continuationEndpoint", {}).get("continuationCommand", {}).get("token")
            if token:
                tokens.append(token)
    return tokens


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _extract_comment_texts(data: dict[str, Any]) -> list[str]:
    comments: list[str] = []
    for item in _walk_dicts(data):
        payload = item.get("commentEntityPayload")
        if not isinstance(payload, dict):
            continue
        content = payload.get("properties", {}).get("content", {}).get("content")
        if isinstance(content, str):
            comments.append(content)
    return comments


def _extract_description_candidates(data: Any) -> list[str]:
    texts: list[str] = []
    for item in _walk_dicts(data):
        simple_text = item.get("simpleText")
        if isinstance(simple_text, str) and _is_timestamp_candidate_text(simple_text):
            texts.append(simple_text)
        runs = item.get("runs")
        if isinstance(runs, list):
            joined = "".join(run.get("text", "") for run in runs if isinstance(run, dict))
            if _is_timestamp_candidate_text(joined):
                texts.append(joined)
    return list(dict.fromkeys(texts))


def _is_timestamp_candidate_text(text: str) -> bool:
    value = _normalize_comment_text(text)
    if not TIMESTAMP_RE.search(value):
        return False
    remainder = TIMESTAMP_RE.sub("", value)
    remainder = re.sub(r"[\s\u3000\[\]【】()（）<>＜＞:：;；,，.。~～\-—–−_/／|｜￤∣丨♪♫♬♩▶▷►▸▹・･●○◆◇■□]+", "", remainder)
    return bool(re.search(r"[A-Za-zぁ-んァ-ヶ一-龯々]", remainder))


def _parse_timestamp_songs(comments: list[str]) -> list[CommentSong]:
    songs: list[CommentSong] = []
    for comment in comments:
        comment = _prefer_original_language_comment_section(comment)
        comment_songs: list[CommentSong] = []
        anchor_time: str | None = None
        confirmed_entries = 0
        for raw_line in _merge_split_timeline_lines(comment):
            line = raw_line.strip()
            if len(list(TIMESTAMP_RE.finditer(line))) >= 3:
                continue
            match = TIMESTAMP_RE.search(line)
            if not match:
                # 構造化セトリ（medley 連唱）では「毎区間の先頭行にだけタイムスタンプ」
                # があり、残りは序号+曲名/歌手の行になる（例: 02.	天ノ弱/164）。
                # こうした行を捨てると 100 曲のセトリから 22 曲しか候補に届かない。
                # 直前の確定条目の段落開始時刻を継承して候補に足す。
                inherited = _parse_setlist_entry_without_timestamp(line, anchor_time)
                if inherited is not None:
                    comment_songs.append(inherited)
                continue
            tail = re.sub(
                r"^\s*[;；~～\-—–−:：]+\s*(?:(?:\d{1,2}):)?\d{1,2}:\d{2}(?!\d)",
                "",
                line[match.end() :],
            )
            # 装饰剥离会把「1,2曲リクエスト」的 1, 当序号吃掉，需先按原文拦噪音行。
            if tail.strip() and NOISE_REQUEST_LINE_RE.fullmatch(tail.strip()):
                continue
            tail = _strip_leading_timeline_decorations(tail)
            tail = _strip_leading_timeline_decorations(
                _strip_comment_index_prefix(tail)
            ).strip()
            if not tail:
                tail = _strip_trailing_timeline_decorations(line[: match.start()])
                tail = _strip_leading_timeline_decorations(
                    _strip_comment_index_prefix(tail)
                ).strip()
            if not tail or _is_obviously_non_song_text(tail):
                continue
            title, artist = _split_title_artist(tail)
            if (
                _is_bad_song_field(title)
                or _is_bad_song_field(artist)
                or _is_non_song_section_pair(title, artist)
                or _is_obviously_non_song_activity_title(title)
            ):
                continue
            if artist == "未記載" and _is_obviously_non_song_title_candidate(title):
                continue
            normalized_time = _normalize_comment_time(match.group(0))
            comment_songs.append(CommentSong(time=normalized_time, title=title, artist=artist, raw=line))
            anchor_time = normalized_time
            confirmed_entries += 1
        # Medley 継承条目の有効区間は「段首～次の確定条目の開始」。
        # 後ろから走査して各継承条目に segment_end を埋める（コメント境界を跨がない）。
        next_confirmed = ""
        for idx in range(len(comment_songs) - 1, -1, -1):
            song = comment_songs[idx]
            if song.time_inherited:
                if next_confirmed:
                    comment_songs[idx] = replace(song, segment_end=next_confirmed)
            else:
                next_confirmed = song.time
        songs.extend(comment_songs)
    return songs


def _parse_setlist_entry_without_timestamp(
    line: str, anchor_time: str | None
) -> CommentSong | None:
    """Resolve a timestamp-less structured-setlist row into a candidate.

    Medley setlists written by channel owners put a real timestamp only on the
    first row of each segment (``01. 0:09:11 ヒバナ/DECO*27``) and leave the
    timestamp column empty for the rows that follow (``02.	天ノ弱/164``).
    The plain timestamp parser drops those rows, losing ~78% of a 100-song
    list.  A row qualifies for inheritance only once the same comment has
    produced a confirmed timestamp entry (proof we are following a structured
    setlist row rather than chatter) and the remaining text looks like a
    song/artist pair or an explicitly quoted bare title.
    """
    if anchor_time is None:
        return None
    candidate = _strip_leading_timeline_decorations(
        _strip_comment_index_prefix(_strip_leading_timeline_decorations(line))
    ).strip()
    if not candidate or len(candidate) > 80:
        return None
    if TIMESTAMP_RE.search(candidate):
        return None
    if NOISE_REQUEST_LINE_RE.fullmatch(candidate):
        return None
    if _is_dated_activity_announcement(candidate):
        return None
    if "/" in candidate:
        title, artist = _split_title_artist(candidate)
    else:
        stripped_quotes = _strip_wrapping_title_quotes(candidate)
        if stripped_quotes == candidate:
            return None
        title, artist = stripped_quotes, "未記載"
    if not title:
        return None
    if (
        _is_bad_song_field(title)
        or _is_bad_song_field(artist)
        or _is_non_song_section_pair(title, artist)
        or _is_obviously_non_song_activity_title(title)
    ):
        return None
    if artist == "未記載" and _is_obviously_non_song_title_candidate(title):
        return None
    return CommentSong(
        time=anchor_time, title=title, artist=artist, raw=line, time_inherited=True
    )


def _is_dated_activity_announcement(text: str) -> bool:
    """Reject dated schedule/event announcements before splitting date slashes as song credits."""
    has_date = re.search(r"(?<!\d)\d{1,2}\s*(?:/|月)\s*\d{1,2}", text or "")
    has_activity = re.search(
        r"(?:次回|定期配信|出演|歌枠リレー|リレー|誕生日|音楽フェス|フェス|イベント|お知らせ|告知)",
        text or "",
    )
    return bool(has_date and has_activity)


def _strip_wrapping_title_quotes(text: str) -> str:
    """Peel up to 3 layers of wrapping quote brackets from a bare title.

    Mirrors yt-comment-automation ``strip_loose_edge_title_quotes`` (7a4407b):
    setlists like 「aiko縛り」 wrap every entry in full-width quotes; only a
    fully paired wrap is removed so intentional inner brackets survive.
    """
    value = (text or "").strip()
    for _ in range(3):
        nxt = re.sub(r"^[「『｢《〈【]+", "", value)
        nxt = re.sub(r"[」』｣》〉】]+$", "", nxt).strip()
        if nxt == value:
            break
        value = nxt
    return value


def _prefer_original_language_comment_section(comment: str) -> str:
    """Drop a trailing English translation when an original timestamp list exists."""
    value = _normalize_comment_text(comment)
    marker = re.search(
        r"(?im)^\s*\[(?:en|english(?:\s+translation)?)\]\s*:?\s*$",
        value,
    )
    if not marker:
        return value
    original_section = value[: marker.start()].rstrip()
    if _is_timestamp_candidate_text(original_section):
        return original_section
    return value


def _split_title_artist(text: str) -> tuple[str, str]:
    parsed = _extract_song_artist_core(text)
    if parsed:
        return parsed
    return _clean_song_or_artist_part(text), "未記載"


def _strip_comment_index_prefix(text: str) -> str:
    """Remove a display index without deleting a numeric song title.

    A line such as ``001 銀河鉄道999`` has a plain numeric index, while
    ``441 ／ miwa`` uses the number as the actual title.  The generic index
    regex cannot distinguish these by digits alone, so a number immediately
    followed by a song/artist separator is preserved.
    """
    value = text or ""
    if re.match(r"^\s*\d{1,3}\s+[/／|｜￤∣丨]", value):
        return value
    return INDEX_RE.sub("", value, count=1)


def _normalize_comment_text(text: str) -> str:
    return (
        _normalize_timeline_marker_chars(text or "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u00a0", " ")
        .replace("\u200b", "")
    )


def _normalize_timeline_marker_chars(text: str) -> str:
    return (
        (text or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        .replace("：", ":")
        .replace("．", ".")
        .replace("＃", "#")
    )


def _split_collapsed_timeline_line(line: str) -> list[str]:
    source = _normalize_timeline_marker_chars(line or "").strip()
    if not source:
        return []
    positions: list[int] = []
    previous_match: re.Match[str] | None = None
    for match in TIMESTAMP_TOKEN_RE.finditer(source):
        token = re.sub(r"^[\[【(（]\s*|\s*[\]】)）]$", "", match.group(0))
        if TIMESTAMP_RE.fullmatch(token):
            between = source[previous_match.end() : match.start()] if previous_match else ""
            is_range_end = previous_match is not None and bool(
                re.fullmatch(r"\s*[;；~～\-—–−:：]+\s*", between)
            )
            if not is_range_end:
                positions.append(match.start())
            previous_match = match
    positions = sorted(set(positions))
    if len(positions) == 1:
        timestamp_start = positions[0]
        prefix = source[:timestamp_start].strip()
        if prefix and _is_song_ordinal_placeholder(prefix):
            return [prefix, source[timestamp_start:].strip()]
    if len(positions) <= 1:
        return [source]
    result: list[str] = []
    if positions[0] > 0:
        prefix = source[: positions[0]].strip()
        if prefix:
            result.append(prefix)
    for idx, start in enumerate(positions):
        end = positions[idx + 1] if idx + 1 < len(positions) else len(source)
        chunk = source[start:end].strip()
        if chunk:
            result.append(chunk)
    return result


def _split_collapsed_timeline_lines(text: str) -> list[str]:
    lines: list[str] = []
    normalized = _normalize_comment_text(text)
    for line in normalized.splitlines():
        value = re.sub(r"[ \t]+", " ", line).strip()
        if not value:
            continue
        lines.extend(_split_collapsed_timeline_line(value))
    return lines


def _merge_split_timeline_lines(text: str) -> list[str]:
    raw_lines = [_strip_weird_leading_chars(item) for item in _split_collapsed_timeline_lines(text)]
    raw_lines = [item for item in raw_lines if item]
    merged: list[str] = []
    idx = 0
    while idx < len(raw_lines):
        line = raw_lines[idx]
        next_line = raw_lines[idx + 1] if idx + 1 < len(raw_lines) else ""
        next2_line = raw_lines[idx + 2] if idx + 2 < len(raw_lines) else ""
        next3_line = raw_lines[idx + 3] if idx + 3 < len(raw_lines) else ""
        # Some YouTube comments put the artist on a new line beginning with
        # ``/``. Keep that artist attached to the timestamped title; otherwise
        # the title is treated as artist-less and a neighboring song can be
        # assigned to the next EDL event.
        line_tail = _strip_leading_timeline_decorations(line)
        continuation = _strip_leading_timeline_decorations(next_line)
        line_parsed = _extract_song_artist_core(line_tail) if line_tail else None
        if (
            TIMESTAMP_RE.search(line)
            and line_tail
            and (not line_parsed or line_parsed[1] == "未記載")
            and re.match(r"^[/／]\s*\S", continuation)
        ):
            timestamp = _extract_primary_timestamp(line)
            if timestamp:
                merged.append(f"{timestamp} {line_tail} {continuation}")
                idx += 2
                continue
        if (
            _is_index_only_line(line)
            and _is_start_timestamp_marker_line(next_line)
            and _is_timestamp_only_line(next2_line)
            and next3_line
            and not _is_timestamp_only_line(next3_line)
            and not _is_obviously_non_song_text(next3_line)
        ):
            timestamp = _extract_primary_timestamp(next_line)
            if timestamp:
                merged.append(f"{timestamp} {next3_line}")
                idx += 4
                continue
        if _is_song_artist_only_line(line) and _is_timestamp_only_line(next_line):
            timestamp = _extract_primary_timestamp(next_line)
            if timestamp:
                merged.append(f"{timestamp} {line}")
                idx += 2
                continue
        if (
            _is_timestamp_only_line(line)
            and next_line
            and not _is_timestamp_only_line(next_line)
            and not _is_obviously_non_song_text(next_line)
            and re.match(r"^[/／]\s*\S", _strip_leading_timeline_decorations(next2_line))
        ):
            timestamp = _extract_primary_timestamp(line)
            if timestamp:
                title = _strip_leading_timeline_decorations(next_line)
                artist = _strip_leading_timeline_decorations(next2_line)
                merged.append(f"{timestamp} {title} {artist}")
                idx += 3
                continue
        if _is_timestamp_only_line(line) and _is_timestamp_only_line(next_line):
            # A comment may contain a decorative note timestamp immediately
            # before the real song timestamp, for example
            # ``3:09:18 🥱`` followed by ``🐈‍⬛3:09:29`` and the title.  The
            # note is not an event; attach the title to the nearest real
            # timestamp instead of shifting it backward.
            timestamp_source = next_line if _is_decorative_timestamp_note(line) else line
            timestamp = _extract_primary_timestamp(timestamp_source)
            if timestamp and next2_line and not _is_timestamp_only_line(next2_line) and not _is_obviously_non_song_text(next2_line):
                merged.append(f"{timestamp} {next2_line}")
                idx += 3
                continue
        if _is_timestamp_only_line(line):
            timestamp = _extract_primary_timestamp(line)
            if timestamp and next_line and not _is_timestamp_only_line(next_line) and not _is_obviously_non_song_text(next_line):
                merged.append(f"{timestamp} {next_line}")
                idx += 2
                continue
        merged.append(line)
        idx += 1
    return merged


def _strip_weird_leading_chars(text: str) -> str:
    return re.sub(r"^[\s\uFE0F\u200E\u200F\u2060\u00A0\u3000]+", "", text or "").strip()


def _is_index_only_line(text: str) -> bool:
    value = _strip_weird_leading_chars(_normalize_timeline_marker_chars(text or ""))
    return bool(re.fullmatch(r"#?\d{1,3}[.)、:：]?", value))


def _is_song_ordinal_placeholder(text: str) -> bool:
    value = _strip_weird_leading_chars(_normalize_timeline_marker_chars(text or ""))
    return bool(
        re.fullmatch(
            r"(?:第\s*)?(?:\d{1,3}|[一二三四五六七八九十百千]+)\s*曲目",
            value,
            flags=re.I,
        )
    )


def _is_start_timestamp_marker_line(text: str) -> bool:
    value = _strip_weird_leading_chars(_normalize_timeline_marker_chars(text or ""))
    value = re.sub(r"^[\u200d\u2b1b♪♫♬♩▶▷►▸▹>|・･●○◆◇■□\s]+", "", value).strip()
    return bool(re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?\s*[~～]", value))


def _is_timestamp_only_line(text: str) -> bool:
    value = _strip_weird_leading_chars(_normalize_timeline_marker_chars(text or ""))
    value = re.sub(r"^[\u200d\u2b1b♪♫♬♩▶▷►▸▹>|・･●○◆◇■□\s]+", "", value).strip()
    # 整个行由 1~N 个 H?:MM:SS 时间戳经分隔符相连（如 3:53～8:37、1:01:33～1:05:43、
    # 0:30-1:00）：直接整体匹配，避免逐个剥前缀时把残留 M:SS 误当序号截断。
    if re.fullmatch(
        r"\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:[~～\-—–−:：,，、;；]\s*|\s+)\d{1,2}:\d{2}(?::\d{2})?)*",
        value,
    ):
        return True
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)*", value):
        return True
    return bool(TIMESTAMP_RE.search(value) and not _strip_leading_timeline_decorations(value))


def _is_decorative_timestamp_note(text: str) -> bool:
    value = _normalize_timeline_marker_chars(text or "")
    match = TIMESTAMP_RE.search(value)
    if not match:
        return False
    prefix = value[: match.start()]
    suffix = value[match.end() :]
    if re.search(r"[📌📍📝]", prefix):
        return True
    # A non-empty suffix made solely of emoji/formatting is a note marker,
    # not a song title.  Keep ordinary timestamp-only lines unchanged.
    return bool(suffix.strip()) and not re.search(r"[A-Za-zぁ-んァ-ヶ一-龯々]", suffix)


def _extract_primary_timestamp(text: str) -> str:
    match = TIMESTAMP_RE.search(_normalize_timeline_marker_chars(text or ""))
    return match.group(0) if match else ""


def _is_song_artist_only_line(text: str) -> bool:
    value = _strip_leading_timeline_decorations(text)
    if not value or TIMESTAMP_RE.search(value) or _is_timestamp_only_line(value) or _is_obviously_non_song_text(value):
        return False
    return _extract_song_artist_core(value) is not None


def _strip_leading_timeline_decorations(text: str) -> str:
    value = _normalize_timeline_marker_chars(text or "").strip()
    for _ in range(4):
        original = value
        value = re.sub(r"^[\]】)）⟧］」』]+\s*", "", value).strip()
        value = re.sub(r"^(?:[\[【(（]\s*)?\d{1,2}:\d{2}(?::\d{2})?\s*(?:[\]】)）])?(?:[\s\u3000]*[;；,，、~～\-—–−:：]+\s*)?", "", value).strip()
        # Re: 回复标记后跟非字母才剥离（保护 RE:I AM 这类以缩写开头的歌名）。
        value = re.sub(r"^(?:Re\s*[:：]\s*(?![A-Za-z])|【\s*\d{1,3}\s*】\s*|\[\s*\d{1,3}\s*\]\s*|\(\s*\d{1,3}\s*\)\s*)", "", value, flags=re.I).strip()
        value = re.sub(r"^\d{1,3}\s*(?:曲\s*[\/／]|[,，\-—–−:：]\s*|[.)．。、]\s+)", "", value).strip()
        value = re.sub(r"^[\u200d\u2b1b\u2600-\u27BF\U0001F300-\U0001FAFF\uFE0F♪♫♬♩▶▷►▸▹>|・･●○◆◇■□├└│┃┏┗┣┳┻━─┬┴┌┐┘┤┼→⇒\s]+", "", value).strip()
        if value == original:
            break
    return value.strip(" \t-–—:：.、")


def _strip_trailing_timeline_decorations(text: str) -> str:
    value = _normalize_timeline_marker_chars(text or "").strip()
    for _ in range(4):
        original = value
        value = re.sub(r"\s*[\[【(（]+\s*$", "", value).strip()
        value = _strip_unmatched_trailing_closing_brackets(value)
        value = re.sub(r"\s*[;；,，、~～\-—–−:：]+\s*$", "", value).strip()
        value = re.sub(r"\s*[\u2600-\u27BF\U0001F300-\U0001FAFF\uFE0F♪♫♬♩▶▷►▸▹>|・･●○◆◇■□├└│┃┏┗┣┳┻━─┬┴┌┐┘┤┼→⇒]+\s*$", "", value).strip()
        if value == original:
            break
    return value.strip(" \t-–—:：.、")


def _strip_unmatched_trailing_closing_brackets(text: str) -> str:
    value = (text or "").strip()
    pairs = {
        ")": "(",
        "）": "（",
        "]": "[",
        "］": "［",
        "】": "【",
        "」": "「",
        "』": "『",
        "⟧": "⟦",
    }
    while value and value[-1] in pairs:
        closer = value[-1]
        opener = pairs[closer]
        if value.count(opener) >= value.count(closer):
            break
        value = value[:-1].rstrip()
    return value


def _contains_japanese(text: str) -> bool:
    return bool(re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", text or ""))


def _contains_latin(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text or ""))


def _looks_like_latin_annotation(text: str) -> bool:
    value = (text or "").strip()
    if not value or not _contains_latin(value) or _contains_japanese(value):
        return False
    return bool(re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9 .,:'’\"“”&+_\-/!?~～()[\]（）［］#＃♯♭★☆♪♫♡♥◎・･=×∞]+", value))


def _strip_trailing_latin_annotation(text: str) -> str:
    value = (text or "").strip()
    match = re.search(r"([\s\u3000]*)[(（［\[]([^()（）\[\]［］]{1,120})[)）］\]]\s*$", value)
    if not match:
        return value
    before = value[: match.start()].strip()
    content = match.group(2).strip()
    separator = match.group(1)
    # Parenthesized Latin text is a bilingual annotation when it follows a
    # Japanese field directly (``さユり(Mikazuki)``) or is separated from the
    # field by whitespace.  Preserve canonical Latin artist names whose
    # parentheses are part of the credit, such as ``ryo(supercell)``.
    if before and _looks_like_latin_annotation(content) and (separator or _contains_japanese(before)):
        return before
    return value


def _clean_song_or_artist_part(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "")
    value = re.sub(r"[\u200B-\u200F\u202A-\u202E\u2060\uFEFF]", "", value)
    if _has_protected_comment_title(value):
        # R09：受保护正式标题的符号是歌名一部分，禁止任何删改。
        return value.strip()
    value = _strip_trailing_latin_annotation(value)
    value = re.sub(
        r"\s*[（(]\s*(?:ショート\s*ver\.?|short\s*ver\.?|short|ワンコーラス|はなうたワンフレーズ\s*ver\.?)\s*[）)]\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    ).strip()
    # R07：删除歌名末尾「只唱一部分」表演备注括号（（少し）（1番のみ）等）。
    value = re.sub(
        r"\s*[（(]\s*(?:少し|ちょっと|うろ覚え|練習|途中まで|[0-9０-９]+\s*番\s*のみ)\s*[）)]\s*$",
        "",
        value,
    ).strip()
    # R15：删除歌名末尾发行年份/日期括号（(2019)、（2019年）、(2019/05/05)）。
    value = re.sub(
        r"\s*[\[［（(]\s*(?:18|19|20|21)\d{2}\s*(?:年)?(?:\s*[./\-]\s*\d{1,2}){0,2}\s*日?\s*[\]］）)]?\s*$",
        "",
        value,
    ).strip()
    # A bilingual timestamp list often wraps only the Japanese title in one
    # display quote pair. Remove that wrapper while preserving nested or
    # multi-part quoted official titles.
    value = re.sub(r"^「([^「」]+)」$", r"\1", value).strip()
    value = re.sub(r"^『([^『』]+)』$", r"\1", value).strip()
    value = re.sub(r"^【([^【】]+)】$", r"\1", value).strip()
    # Timestamp comments sometimes carry display-only labels such as
    # ``No01.`` or a bare hashtag before the actual song title.
    value = re.sub(r"^\s*No\.?\s*\d{1,3}\s*[.．、:：\-—–−]?\s*", "", value, flags=re.I)
    value = re.sub(r"^\s*[#＃]\s*(?=\S)", "", value)
    # Some timestamp lists prefix titles with a visual track number, for
    # example ``09≫ノンブレス・オブリージュ``.  It is not part of the title.
    value = re.sub(r"^\s*\d{1,3}\s*[≫>]\s*", "", value)
    value = re.sub(r"^\s*[【\[(（]\s*(?:うろ覚え|曖昧|途中まで|ワンコーラス|short\s*ver\.?|short|アカペラ)\s*[】\])）]\s*", "", value, flags=re.I)
    # R05：剥离包裹整个字段的一对 ASCII 单引号（'PPPP' → PPPP）；
    # 只有开引号的写法（'Til Tuesday）不动。
    value = re.sub(r"^'([^']{1,120})'$", r"\1", value).strip()
    # 行首未配对的 ASCII 双引号是 setlist 条目包裹残留；成对引号包裹的正规歌名
    # （"Alstroemeria"）保持原样。
    if value.startswith('"'):
        rest = value[1:].strip()
        if rest and '"' not in rest:
            value = rest
    # R03：剥离〔10〕式全角括号序号前缀。
    value = re.sub(r"^〔[0-9０-９]{1,3}〕\s*", "", value)
    # encore/アンコール 后随空格时是出场位置标记；作歌名的「アンコール」后无空格，不受影响。
    value = re.sub(r"^(?:encore|アンコール)[\s\u3000]+", "", value, flags=re.I)
    duplicate_parenthetical = re.fullmatch(r"(.+?)\s*[\(（]\s*(.+?)\s*[\)）]", value.strip())
    if duplicate_parenthetical and _song_key(duplicate_parenthetical.group(1)) == _song_key(duplicate_parenthetical.group(2)):
        value = duplicate_parenthetical.group(1).strip()
    preserve_trailing_double_slash = bool(re.search(r"[A-Za-z0-9)\]）]//\s*$", value))
    value = re.sub(r"^\s*(?:\d{1,3}\s*[\-—–−]|[#＃]\s*\d{1,3}\s*[.)．。、:：\-—–−]?)\s*", "", value, flags=re.I).strip()
    value = re.sub(r"^[\[［]+", "", value).strip()
    if "[" not in value and "［" not in value:
        value = re.sub(r"[\]］]+$", "", value).strip()
    value = re.sub(r"^[\-—–−/／|｜￤∣丨:：;；]+|[\-—–−/／|｜￤∣丨:：;；]+$", "", value).strip()
    if preserve_trailing_double_slash and not value.endswith("//"):
        value = f"{value}//"
    return value


def _clean_artist_part(text: str) -> str:
    value = _clean_song_or_artist_part(text)
    leading_work = re.match(r"^\s*(?:[『「【][^』」】]{1,80}[』」】]\s*)+(?P<artist>.+)$", value)
    if leading_work and leading_work.group("artist").strip():
        value = leading_work.group("artist").strip()
    romanized_with_japanese = re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9 .,:'’\"“”&+_\-/!?~～#＃♯♭★☆♪♫♡♥◎・･=×∞]+\s*[\(（]([^()（）]{1,80})[\)）]", value)
    if (
        romanized_with_japanese
        and _contains_japanese(romanized_with_japanese.group(1))
        and not _is_artist_parenthetical_note(romanized_with_japanese.group(1))
    ):
        value = romanized_with_japanese.group(1).strip()
    duplicate_parenthetical = re.fullmatch(r"(.+?)\s*[\(（]\s*(.+?)\s*[\)）]", value)
    if duplicate_parenthetical and _song_key(duplicate_parenthetical.group(1)) == _song_key(duplicate_parenthetical.group(2)):
        value = duplicate_parenthetical.group(1).strip()
    value = re.sub(
        r"\s*[\[［【(（]\s*(?:\d{4}\s*年?|\d{4}[./-]\d{1,2}(?:[./-]\d{1,2})?)\s*(?:[\]］】)）])?\s*$",
        "",
        value,
    ).strip()
    value = re.sub(r"\s*[❄✨⭐★☆]*\s*(?:チャレンジ|challenge)\s*$", "", value, flags=re.I).strip()
    value = re.sub(r"\s*(?:[\[【(（]\s*)?(?:Original Song|Original|オリジナル(?:曲)?|弾き語り(?:初披露)?|初披露|初公開|途中まで|ワンコーラス|チャレンジ|挑戦枠?)(?:\s*[\]】)）])?\s*$", "", value, flags=re.I).strip()
    value = re.sub(r"\s*【[^】]{1,120}】\s*$", "", value).strip()
    value = re.sub(r"\s+([A-Za-z0-9 .,'’\"!?&+_\-]+(?:\s*[\/／|｜￤∣丨]\s*[A-Za-z0-9 .,'’\"!?&+_\-]+)+)\s*$", lambda m: "" if _contains_japanese(value[: m.start()]) else m.group(0), value).strip()
    value = re.sub(r"\s*[\u2600-\u27BF\U0001F300-\U0001FAFF\uFE0F♪♫♬♩]+$", "", value).strip()
    value = re.sub(r"\s*(?:さん|様|氏)\s*$", "", value).strip()
    value = re.sub(r"\s*[\u2600-\u27BF\U0001F300-\U0001FAFF\uFE0F♪♫♬♩]+$", "", value).strip()
    value = re.sub(r"(?<=[ぁ-んァ-ヶ一-龯々])\s+(?=[ぁ-んァ-ヶ一-龯々])", "", value)
    nunu = re.fullmatch(r"(?P<name>ぬ{8,})(?:\s+feat\.(?P<voice>.+))?", value, flags=re.I)
    if nunu:
        voice = _normalize_synth_voice_list(nunu.group("voice") or "")
        value = "ぬ" * 16 + (f" feat.{voice}" if voice else "")
    value = _known_comment_artist_normalization(value)
    if _is_artist_metadata_only(value):
        return "未記載"
    return value


def _known_comment_artist_normalization(artist: str) -> str:
    key = re.sub(r"[\s\u3000・･._\-／/]+", "", artist or "").casefold()
    return COMMENT_ARTIST_NORMALIZATIONS.get(key, artist)


def _is_artist_parenthetical_note(text: str) -> bool:
    return bool(
        re.fullmatch(
            r"(?:Original Song|Original|オリジナル(?:曲)?|弾き語り(?:初披露)?|初披露|初公開|途中まで|ワンコーラス|チャレンジ|挑戦枠?)",
            (text or "").strip(),
            flags=re.I,
        )
    )


def _split_with_metadata(text: str) -> str:
    value = (text or "").strip()
    match = _find_spaced_delimiter_outside_brackets(value, "|｜￤∣丨")
    if not match:
        return _clean_artist_part(value)
    artist = _clean_artist_part(value[: match[0]])
    metadata = _clean_song_or_artist_part(value[match[0] + match[1] :]).strip("[]【】")
    return f"{artist} [{metadata}]" if artist and metadata else artist


def _extract_song_artist_core(text: str) -> tuple[str, str] | None:
    raw = re.sub(r"\s*[\(（]\s*\d{4}\s*(?:[\/.\-年]\s*\d{1,2})\s*(?:[\/.\-月]\s*\d{1,2})?\s*日?\s*[\)）]\s*$", "", (text or "").strip())
    if not raw:
        return None
    trailing_known = _split_known_trailing_artist(raw)
    if trailing_known:
        return trailing_known
    delimiter = _find_spaced_double_slash_outside_brackets(raw)
    if delimiter > 0:
        parsed = (_clean_song_or_artist_part(raw[:delimiter]), _split_with_metadata(raw[delimiter + 2 :]))
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    delimiter_match = _find_spaced_delimiter_outside_brackets(raw, SEPARATOR_CHARS)
    if delimiter_match:
        idx, length = delimiter_match
        parsed = (_clean_song_or_artist_part(raw[:idx]), _split_with_metadata(raw[idx + length :]))
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    # Prefer the first hyphen outside title/annotation brackets. Bilingual
    # comments commonly use ``「日文标题」 - 日文歌手 (Romanized - Artist)``;
    # a greedy ``.+ - .+`` match otherwise consumes the second hyphen inside
    # the Latin annotation and contaminates both fields.
    delimiter_match = _find_spaced_delimiter_outside_brackets(raw, "-—–−")
    if delimiter_match:
        idx, length = delimiter_match
        parsed = (_clean_song_or_artist_part(raw[:idx]), _split_with_metadata(raw[idx + length :]))
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    match = re.match(r"^(.+)\s+[-—–−]\s+(.+)$", raw)
    if match:
        parsed = (_clean_song_or_artist_part(match.group(1)), _split_with_metadata(match.group(2)))
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    match = re.match(r"^(.+?)\s+by\s+(.+)$", raw, flags=re.I)
    if match and (len(match.group(2).strip()) >= 3 or _contains_japanese(match.group(2))):
        parsed = (_clean_song_or_artist_part(match.group(1)), _split_with_metadata(match.group(2)))
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    # 受保护标题（如 ハロ/ハワユ、DISH//）内部的单字分隔符不是歌名/歌手分界，
    # 跳过无空格分隔符的兜底拆分和末尾括号 credit 拆分；带空格的显式分隔符仍正常拆。
    protected_title = _has_protected_comment_title(raw)
    if not protected_title:
        idx = _find_last_delimiter_outside_brackets(raw, SEPARATOR_CHARS)
        if idx > 0 and idx < len(raw) - 1:
            parsed = (_clean_song_or_artist_part(raw[:idx]), _split_with_metadata(raw[idx + 1 :]))
            if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
                return parsed
    trailing_artist = re.match(r"^(.+?)\s*[\(（]([^()（）]{1,80})[\)）]\s*$", raw)
    if (
        trailing_artist
        and not protected_title
        and not _looks_like_latin_annotation(trailing_artist.group(2))
    ):
        parsed = (
            _clean_song_or_artist_part(trailing_artist.group(1)),
            _clean_artist_part(trailing_artist.group(2)),
        )
        if not _is_bad_song_field(parsed[0]) and not _is_bad_song_field(parsed[1]):
            return parsed
    return None


def _split_known_trailing_artist(text: str) -> tuple[str, str] | None:
    normalized = re.sub(r"\s+", " ", (text or "").strip())
    for title, artist in TRAILING_ARTIST_COMPLETIONS.items():
        if normalized == f"{title} {artist}":
            return title, artist
    return None


def _find_spaced_double_slash_outside_brackets(text: str) -> int:
    source = text or ""
    depth = 0
    for idx in range(len(source) - 1):
        ch = source[idx]
        if ch in BRACKET_OPEN:
            depth += 1
        elif ch in BRACKET_CLOSE:
            depth = max(0, depth - 1)
        elif depth == 0 and source[idx : idx + 2] == "//" and _is_space(source[idx - 1 : idx]) and _is_space(source[idx + 2 : idx + 3]):
            return idx
    return -1


def _find_spaced_delimiter_outside_brackets(text: str, delimiters: str) -> tuple[int, int] | None:
    source = text or ""
    depth = 0
    for idx, ch in enumerate(source):
        if ch in BRACKET_OPEN:
            depth += 1
        elif ch in BRACKET_CLOSE:
            depth = max(0, depth - 1)
        elif depth == 0 and ch in delimiters and _is_space(source[idx - 1 : idx]) and _is_space(source[idx + 1 : idx + 2]):
            return idx, 1
    return None


def _find_last_delimiter_outside_brackets(text: str, delimiters: str) -> int:
    source = text or ""
    depth = 0
    found = -1
    for idx, ch in enumerate(source):
        if ch in BRACKET_OPEN:
            depth += 1
        elif ch in BRACKET_CLOSE:
            depth = max(0, depth - 1)
        elif depth == 0 and ch in delimiters:
            found = idx
    return found


def _is_space(text: str) -> bool:
    return bool(re.fullmatch(r"[\s\u3000]", text or ""))


def _is_bad_song_field(text: str) -> bool:
    value = (text or "").strip()
    if not value or re.fullmatch(r"(歌名|歌手|编号|未確定|未确定)", value, flags=re.I):
        return True
    if TIMESTAMP_RE.fullmatch(value):
        return True
    if re.fullmatch(r"[\W_]+", value, flags=re.UNICODE):
        return True
    if re.fullmatch(r"(talk|mc|雑談|聊天|感想|开场|開始|结束|終了|告知|返场|休息)", value, flags=re.I):
        return True
    # R08：结束语与点歌请求行不是歌曲。
    if NOISE_REQUEST_LINE_RE.fullmatch(value):
        return True
    normalized = _normalize_section_marker(value)
    if re.search(r"(蜘蛛襲来\d*|\d+名達成|達成|休憩|告知|superchat|スパチャ|拍手|乾杯|雑談|mc)$", normalized, flags=re.I):
        return True
    return False


def _normalize_section_marker(text: str) -> str:
    return re.sub(r"[\s\u3000_\-—–−/／|｜￤∣丨:：;；,，.。!！?？~～・･]+", "", text or "").lower()


def _is_non_song_section_marker(text: str) -> bool:
    key = _normalize_section_marker(text)
    return bool(re.fullmatch(r"(opening|open|op|start|starting|intro|introduction|幕開け|開幕|開始|オープニング|声入り|ご挨拶|挨拶|アナウンス|自己紹介|closing|close|end|ending|ed|outro|閉幕|終幕|終了|エンディング)", key))


def _is_non_song_section_pair(title: str, artist: str) -> bool:
    return bool(title and artist and _is_non_song_section_marker(title) and _is_non_song_section_marker(artist))


def _is_obviously_non_song_schedule_text(text: str) -> bool:
    """Reject schedule/live metadata that the timestamp parser can split as a song."""
    value = (text or "").strip()
    if not value:
        return False
    date_pattern = r"(?<!\d)(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2})(?!\d)"
    if re.fullmatch(date_pattern, value):
        return True
    return bool(
        re.search(date_pattern, value)
        and re.search(
            r"\b(?:live|ao\s+vivo|schedule|stream|sexta-feira|saturday|sunday|friday)\b",
            value,
            flags=re.I,
        )
    )


def _is_obviously_non_song_activity_label(text: str) -> bool:
    """Reject recurring stream/activity labels that are not song titles."""
    value = (text or "").strip()
    if _is_song_ordinal_placeholder(value):
        return True
    if value.count("スタンプ") >= 2:
        return True
    return bool(
        re.fullmatch(
            r"(?:"
            r"[^\r\n]{0,80}販売開始\)?|イラストお披露目|あくび(?:\s*\d+)?(?:[（(].*)?|"
            r"待機|わこチョま|おっチョまでした[!！]?|はじまり|おわり|talk\s*part\s*\d+|"
            r"感想(?:パート)?|じゃんけん|ジャンケン|"
            r"MC\s*\d+|OP|ED|本編開始|"
            r"\d{1,8}\s*人(?:達成|登録)?[🎉!！👏✨]*|"
            r"(?:歌ってみた動画|来週の予定|[^\r\n]{0,60}(?:縛り|ノンストップ))[^\r\n]{0,60}(?:の話|について|やりたい)?|"
            r"[^\r\n]{0,60}[:：]\s*(?:START|END|開始|終了)"
            r")",
            value,
            flags=re.I,
        )
    )


def _is_obviously_non_song_text(text: str) -> bool:
    value = _strip_weird_leading_chars(text)
    if not value:
        return True
    # Standalone viewer translations/comments can carry a timestamp but are
    # not part of the Japanese setlist.  In this dataset the Korean lines use
    # viewer-language words such as "cover/song/audio" and contain no Japanese
    # script; filter those without rejecting ordinary bilingual song rows.
    if (
        re.search(r"[가-힣]", value)
        and not re.search(r"[ぁ-んァ-ヶ一-龯々]", value)
        and re.search(r"(?:커버|노래|음원|좋|어디)", value)
    ):
        return True
    if _is_obviously_non_song_schedule_text(value) or _is_obviously_non_song_activity_label(value):
        return True
    if re.fullmatch(r"(開始|结束|終了|end|start|talk|talk[_-]?\d+|mc|雑談|聊天|感想|告知|返场|休息|声入り|ご挨拶|挨拶|アナウンス|自己紹介|幕開け|スパチャ読み|スパチャ|superchat|エンドカード|endcard)", value, flags=re.I):
        return True
    if re.fullmatch(
        r"(?:開始|开场|结束|終了|start|end)[\s\u3000\u2600-\u27BF\u2B00-\u2BFF\U0001F300-\U0001FAFF\uFE0F]*",
        value,
        flags=re.I,
    ):
        return True
    if re.fullmatch(r"(?:配信開始|音量注意|こんばんは[～〜ー]*|おつ[\wぁ-んァ-ヶ一-龯々ー～〜!！()（）*・･:：\s]*|お疲れ(?:さま|様)?[～〜ー!！]*)", value, flags=re.I):
        return True
    if re.match(r"^(?:宣伝|告知|お知らせ)[)）:：\s]", value):
        return True
    if re.search(r"(?:宣伝|告知|お知らせ)\s*$", value):
        return True
    if value.startswith("編集中です"):
        return True
    if re.fullmatch(r'".+"', value):
        return True
    return False


def _is_obviously_non_song_title_candidate(text: str) -> bool:
    value = _normalize_section_marker(text)
    if not value:
        return True
    if _is_obviously_non_song_schedule_text(text) or _is_obviously_non_song_activity_label(text):
        return True
    if value.startswith("おつ"):
        return True
    if re.fullmatch(r"(?:良い|いい|よい|良き|最高|神|好き|すき|泣いた|泣ける)", (text or "").strip(), flags=re.I):
        return True
    if re.fullmatch(r"(配信)?start|starting|op|ed|edtalk|optalk|talk\d*|mc|雑談|告知|お知らせ|声入り|ご挨拶|挨拶|アナウンス|自己紹介|幕開け|スタート|またね[ー〜～!！]*|アカペラver|はのは[ー〜～]*|スパチャ読み|スパチャ|superchat|エンドカード|endcard", value, flags=re.I):
        return True
    if re.fullmatch(r"(?:こんばんは|こんばんわ|おはよう(?:ございます)?|こんにちは)[\s\u3000\u2600-\u27BF\u2B00-\u2BFF\U0001F300-\U0001FAFF\uFE0F]*", (text or "").strip(), flags=re.I):
        return True
    if re.fullmatch(r"(?:配信開始|音量注意|こんばんは[～〜ー]*|おつ[\wぁ-んァ-ヶ一-龯々ー～〜!！()（）*・･:：\s]*|お疲れ(?:さま|様)?[～〜ー!！]*)", (text or "").strip(), flags=re.I):
        return True
    raw = text or ""
    if len(raw) >= 18 and re.search(
        r"(?:ちゃん|さん|くん|良すぎ|よすぎ|すぎて|しました|でした|ですね|ですよ|ありがとう|おつかれ|お疲れ|最高|晩酌|寄り酔い|するする|with\s+JOY子)",
        raw,
        flags=re.I,
    ):
        return True
    if re.search(r"[\U0001F300-\U0001FAFF]", raw) and len(raw) >= 12:
        return True
    return bool(
        re.search(
            r"(?:トーク|配信|コメント|アーカイブ|歌ってほしい|歌唱検知|かわい|好き|鼻詰まり|照れ顔|最近|オケだけ|ざっぶーん|歌枠|リアクション|ハモリ|ライブ行って|イメージ|印象|共通点|接点|生放送|武道館|コラボ予定|チケット|キービジュアル|ジャケット写真|グッズ|スクショ|誕生日|ニッポン放送|写真投稿|試験|頑張る)",
            text or "",
            flags=re.I,
        )
    )


def _is_obviously_non_song_activity_title(text: str) -> bool:
    if _is_obviously_non_song_activity_label(text):
        return True
    if re.fullmatch(r"\s*またね[ー〜～!！]*\s*", text or "", flags=re.I):
        return True
    if re.fullmatch(r"\s*[A-Za-zぁ-んァ-ヶ一-龯々ー・\s]{2,}\s*[→⇒]\s*[A-Za-zぁ-んァ-ヶ一-龯々ー・\s]{2,}\s*", text or ""):
        return True
    return bool(
        re.search(
            r"(?:歌枠|リアクション|ハモリ|ライブ行って|イメージ|印象|共通点|接点|生放送|生配信|出演|武道館|コラボ予定|チケット|キービジュアル|ジャケット写真|グッズ|スクショ|誕生日|ニッポン放送|写真投稿|試験|頑張る|声がかかる|自己啓発|放送📻|スパチャ読み|スパチャ|superchat|エンドカード|endcard)",
            text or "",
            flags=re.I,
        )
    )


def _song_key(text: str) -> str:
    value = _strip_trailing_latin_annotation(text or "")
    value = _normalize_timeline_marker_chars(value)
    value = re.sub(r"\s+", "", value).lower()
    return re.sub(r"[\[\]（）()【】「」『』\"'“”‘’・･,，.。:：;；!！?？~～\-—–−_/／|｜￤∣丨]", "", value)


def _is_near_duplicate_song(left: CommentSong, right: CommentSong) -> bool:
    if _song_key(left.title) != _song_key(right.title):
        return False
    return abs(_time_to_seconds(left.time) - _time_to_seconds(right.time)) <= 3


def _dedupe_comment_songs(songs: list[CommentSong]) -> list[CommentSong]:
    deduped: list[CommentSong] = []
    for song in songs:
        duplicate_index = next(
            (
                idx
                for idx, existing in enumerate(deduped)
                if _is_near_duplicate_song(existing, song)
                and (existing.artist == song.artist or existing.has_artist or song.has_artist)
            ),
            None,
        )
        if duplicate_index is not None:
            existing = deduped[duplicate_index]
            if song.has_artist and not existing.has_artist:
                deduped[duplicate_index] = song
            continue
        deduped.append(song)
    return deduped


def build_precheck_prompt(
    root: Path,
    timeline_pairs: list[TimelinePair],
    checks: list[VideoPrecheck],
    part_number: int = 1,
    total_parts: int = 1,
    full_video_count: int | None = None,
    asr_prompt_files_by_video_id: dict[str, list[str]] | None = None,
    required_asr_video_ids: Collection[str] | None = None,
) -> str:
    title_suffix = f" 第 {part_number}/{total_parts} 组" if total_parts > 1 else ""
    group_asr_status = _asr_group_title_status(
        checks,
        asr_prompt_files_by_video_id,
        required_asr_video_ids=required_asr_video_ids,
    )
    if group_asr_status:
        title_suffix = f"{title_suffix}【{group_asr_status}】"
    lines: list[str] = [
        f"# 网页版 GPT 评论区预检大搜歌提示词{title_suffix}",
        "25. 日文原曲必须使用日文原标题和标准艺人写法；禁止把罗马音、评论区 `[en]` 翻译或海外 localized title 当作最终歌名。官方原题本来就是拉丁字母时保持原样。",
        "",
        "## 任务",
        "",
        "请以本地 ASR 歌词和独立联网检索为主，结合下面的 Timeline 对齐结果和 YouTube 评论区/简介时间戳候选（仅作低权重辅助线索，主观且可能误认或写错字，不得跳过搜索直接采信），输出最终歌单 Markdown。可使用具有合理置信度的网站，不要求官网或附带来源；只有存在无法消解的冲突时才写未确定。",
        "",
        "## 固定输出格式",
        "",
        "0. 最终回答只允许输出可直接保存的 Markdown 文件内容。禁止写开场说明、处理进度、识别总结、证据散文、`我会...`、`已完成...`、`现在进入...` 等对话文字。",
        "0.1 输出载荷协议：即使输入包含多个视频，最终也只生成一个完整的合并 Markdown 文件，并作为可下载附件返回；附件实际文件名使用短 ASCII 英文名 `songlist_vtuber_group01_merged.md`。不要在聊天正文或代码块中展开文件内容。如果当前环境无法创建附件，且没有明确提供并可访问的私库上传目标，只返回单行 `ATTACHMENT_UNAVAILABLE`，不得回退为内联长文本、部分正文或长摘要。",
        "0.2 附件文件名使用 ASCII 仅为确保下载兼容；文件正文内部仍按标准保留每个视频自己的三个 ` ```text ` 代码块、中文标准文件名行和日文原标题。",
        "0.3 英文文件名不等于英文翻译：正文中的日文原标题、艺人名和 `文件名：` 行全部保持项目标准。",
        "1. 合并文件第一行写 `文件名：歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md`；每个视频 section 仍必须从行首重复写 `文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`，前面禁止加 `#`、`##`、列表符号、引用符或代码块标记。",
        "2. 每个视频 section 必须包含标准文件名行、标题、`## 主歌单`、`## 开始时间版索引`、`## 起止时间版索引` 与对应三个 `text` 代码块；不要写来源核对、链接、证据表或查询过程，也不能把多个视频的编号混成一个歌单。",
        "3. 主歌单只写 `NN. 歌名 - 歌手`；两段时间戳索引只写时间、编号、歌名和歌手。三个代码块全部禁止作品、动画、电影、游戏、角色、版本等歌曲来源尾注，并必须使用完全相同的歌名和歌手。",
        "4. 开始时间版索引固定写 `开始时间 NN. 歌名 / 歌手`，不追加任何来源。",
        "5. 起止时间版索引固定写 `开始时间 ~ 结束时间 NN. 歌名 / 歌手`，不追加任何来源。",
        "6. 时间戳以 EDL 的 source in/out 为准，也就是每个原视频内部时间；record in/out 只作为 Timeline 全局定位参考，不用于最终歌单索引。",
        "7. `use_comment` 只表示评论时间与 EDL 对齐、可跳过 ASR，不表示歌名歌手已经确认。请逐首联网核对；P主/术力口曲只写 P主、作曲者或投稿者但没有音源时必须补成 `P主 feat.音源`，禁止把翻唱者写成歌手。",
        "7.1 `needs_title_review` 表示评论已有歌名但缺歌手/音源。先联网搜索同名歌曲：未发现不同歌手的同名歌曲时直接补全歌手，不切 WAV；只有确有不同歌手同名歧义时才用 ASR 歌词判定归属。",
        "8. 主歌单、开始时间索引、起止时间索引的条目数必须严格等于该视频 EDL source in/out 对齐条数；额外评论候选只参考“已忽略/待核对的额外评论候选”，禁止照抄成额外编号。若评论候选落在同一段内，核对本段 SRT/音频；确认连唱时在同一个分 P 标题中按顺序保留两首歌，并注明各自源时间。证据不足时单列待核对候选。后续标题按各自 EDL 段对齐。",
        "9. 可使用歌词站、音乐平台、视频投稿、曲目数据库或歌切档案核对；不要求官网或固定来源数量，网页结果不写进歌单。",
        "10. 判定为 `needs_asr` 的视频，只代表其中列出的 `needs_asr` 切片需要 ASR 或人工补充；`use_comment` 切片联网找到合理且无冲突的结果后可直接定稿。",
        "11. 术力口/VOCALOID/UTAU/CeVIO/歌声合成曲必须按 `P主 feat.音源` 写法；评论区常会只写 `ナノウ`、`DECO*27`、`Orangestar`、`DATEKEN`、`buzzG`、`じん`、`MIMI`、`ゆうゆ`、`ryo` 等 P主名，这种缺音源评论一律视为不完整，不能直接照抄。不要把翻唱者、直播主、频道名写成原唱。",
        "12. 日本/中国/韩国等 CJK 艺名、汉字名、假名名义内部不要插入空格，例如必须写 `秦基博`、`大塚愛`、`澤田空海理`，禁止写成 `秦 基博`、`大塚 愛`、`澤田 空海理`；英文艺名按官方单词空格保留，例如 `ONE OK ROCK`。",
        "13. RADWIMPS 的 `前前前世` 和 `スパークル` 很容易混淆，不能只凭歌手或《君の名は。》来源判断；必须用歌词关键词核对：`前前前世` 常见线索是 `前前前世から僕は`，`スパークル` 常见线索是 `まだこの世界は僕を飼いならしてたいみたいだ`。",
        "14. 易混曲必须二次判定：凡是同一歌手、同一作品、同一系列、同一动画/电影、同一歌枠高频曲之间可能混淆的条目，必须先从 ASR 中抽取 2 到 4 句较独特的连续歌词片段逐项命中；如果 ASR 命中的歌词明显属于 A 曲，而评论候选、模型直觉或常见歌单倾向 B 曲，以歌词命中为准。只有歌手、作品、曲风或标题候选对得上，但歌词没有命中时，不能定稿，必须写未确定。",
        *ONLINE_SEARCH_LADDER_RULES,
        "15. 输出前逐项自检 ASR 歌词、独立检索网页结果与评论线索是否明显冲突，并逐首核对官方曲名用字、大小写、前导符号（如 `#`）及歌手写法（含 P主尾缀）；不得直接照抄评论区或打包多首查询的摘要定稿。有合理且无冲突的候选即可定稿，不要因为没有官方链接而扩大未确定范围。",
        *ONLINE_SEARCH_RESULT_RULES,
        "16. 主歌单和时间戳索引不要写链接、证据编号、网页名、评论作者或修正备注。即使修正了评论候选，最终仍只输出固定三段歌单。",
        "17. 生成前必须自检歌名、歌手、编号对应关系、评论候选和 ASR 是否存在无法消解的冲突；只有这种条目才在三个代码块的原编号位置统一写未确定。不要另生成人工核对节、未确定汇总、搜歌文件、来源附录或证据表。",
        "",
        "## 输入文件",
        "",
        f"- 根目录：{root}",
        f"- Timeline 对数：{len(timeline_pairs)}",
        f"- 本提示词视频数：{len(checks)}",
    ]
    if full_video_count is not None and total_parts > 1:
        lines.append(f"- 全部视频数：{full_video_count}")
    for pair in timeline_pairs:
        lines.append(f"- {pair.stem}: EDL={pair.edl} / ALE={pair.ale}")
    lines.extend([
        "",
        "## 预检汇总",
        "",
        "| 视频ID | 日期 | Timeline | EDL数(原始/有效) | 本地文件数 | 评论候选数(有效) | 缺歌手 | 判定 | 原因 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for item in checks:
        reasons = _precheck_reason_summary(item)
        timelines = ", ".join(sorted({event.timeline for event in item.events})) or "-"
        prompt_comments = _precheck_prompt_comment_songs(item)
        lines.append(
            f"| {item.video_id} | {item.date or '-'} | {timelines} | {item.expected_count}/{_precheck_prompt_expected_count(item)} | {item.local_file_count} | "
            f"{len(prompt_comments)} | {item.missing_artist_count} | {_display_precheck_decision(item.decision)} | {reasons} |"
        )
    for item in checks:
        asr_prompt_files = (
            None
            if asr_prompt_files_by_video_id is None
            else asr_prompt_files_by_video_id.get(item.video_id, [])
        )
        lines.extend(
            _format_video_section(
                item,
                asr_prompt_files=asr_prompt_files,
                asr_required=(
                    item.video_id in set(required_asr_video_ids)
                    if required_asr_video_ids is not None
                    else None
                ),
            )
        )
    return "\n".join(lines)


def _asr_group_title_status(
    checks: list[VideoPrecheck],
    asr_prompt_files_by_video_id: dict[str, list[str]] | None,
    *,
    required_asr_video_ids: Collection[str] | None = None,
) -> str:
    if not checks:
        return ""
    asr_prompt_files_by_video_id = asr_prompt_files_by_video_id or {}
    required_ids = (
        {str(video_id) for video_id in required_asr_video_ids if str(video_id)}
        if required_asr_video_ids is not None
        else None
    )
    complete_count = 0
    incomplete_count = 0
    for item in checks:
        asr_prompt_files = asr_prompt_files_by_video_id.get(item.video_id, [])
        prompt_files = _select_embeddable_asr_prompt_files(asr_prompt_files)
        asr_title_status = _asr_prompt_title_status(
            asr_prompt_files,
            expected_count=_precheck_prompt_expected_count(item),
        )
        is_required = item.video_id in required_ids if required_ids is not None else item.decision == "needs_asr"
        if not is_required and not prompt_files and not asr_title_status:
            continue
        if asr_title_status:
            incomplete_count += 1
            continue
        if prompt_files:
            complete_count += 1
        else:
            incomplete_count += 1
    total = complete_count + incomplete_count
    if total <= 0:
        return ""
    if incomplete_count:
        return f"ASR未完成 {complete_count}/{total}"
    return f"ASR完成 {complete_count}/{total}"


def build_comment_songlist_mini(root: Path, checks: list[VideoPrecheck]) -> str:
    lines: list[str] = []
    for item in checks:
        lines.extend(_format_comment_songlist_mini_section(item))
    return "\n".join(lines)


def _format_comment_songlist_mini_section(item: VideoPrecheck) -> list[str]:
    date = item.date or "YYYY-MM-DD"
    filename = f"歌单_[{date}][{item.video_id}]_VTuber.md"
    title = f"[{date}][{item.video_id}] VTuber"
    reasons = _precheck_reason_summary(item)
    lines = [
        f"文件名：{filename}",
        "",
        f"# {title}",
        "",
        f"来源核对：评论区/简介时间戳自动抓取 mini 版；判定={_display_precheck_decision(item.decision)}；{reasons}",
        "",
        "```text",
    ]
    song_rows = _comment_songlist_mini_rows(item)
    if song_rows:
        for idx, time, title_text, artist in song_rows:
            lines.append(f"{idx:02d}. {title_text} - {artist}")
    else:
        lines.append("01. 未抓到可用评论区时间戳候选 - 未記載")
    lines.extend(["```", "", "```text"])
    if song_rows:
        for idx, time, title_text, artist in song_rows:
            lines.append(f"{time} {idx:02d}. {title_text} / {artist}")
    else:
        lines.append("未抓到可用评论区时间戳候选。")
    lines.extend(["```", ""])
    return lines


def _precheck_reason_summary(item: VideoPrecheck) -> str:
    if item.reasons:
        return "；".join(item.reasons)
    if item.decision in {"comment_ok", "comment_candidate_complete"}:
        return "评论候选数量完整；无需 ASR，仍需网页核对标准歌名与歌手"
    if item.decision == "verified_complete":
        return "每一段歌名与歌手均已完成联网核对"
    if item.decision == "needs_title_review":
        return "评论已有歌名但缺歌手/音源；须先联网核对同名歧义，未核对前不切 WAV"
    return "评论候选不完整；需 ASR/人工补充"


def _comment_songlist_mini_rows(item: VideoPrecheck) -> list[tuple[int, str, str, str]]:
    if item.slice_decisions:
        raw_rows: list[tuple[str, str, str]] = []
        for decision in item.slice_decisions:
            if decision.decision == "ignored_small_slice":
                continue
            title = decision.song.strip() if decision.song else "未确定"
            artist = decision.artist.strip() if decision.artist else "未記載"
            raw_rows.append((decision.source_in, title, artist))
        return [(idx, time, title, artist) for idx, (time, title, artist) in enumerate(raw_rows, 1)]
    return [
        (idx, song.time, song.title, song.artist if song.artist else "未記載")
        for idx, song in enumerate(item.comment_songs, 1)
    ]


def _format_video_section(
    item: VideoPrecheck,
    asr_prompt_files: list[str] | None = None,
    *,
    asr_required: bool | None = None,
) -> list[str]:
    title = item.folder_name or item.video_id
    prompt_events = _precheck_prompt_events(item)
    prompt_comments = _precheck_prompt_comment_songs(item)
    prompt_expected_count = len(prompt_events)
    excluded_short_count = item.expected_count - prompt_expected_count
    asr_title_status = _asr_prompt_title_status(asr_prompt_files or [], expected_count=prompt_expected_count)
    if asr_required and not asr_title_status and not _select_embeddable_asr_prompt_files(asr_prompt_files or []):
        asr_title_status = "ASR未完成"
    if asr_title_status:
        title = f"{title}【{asr_title_status}】"
    reason_text = "；".join(item.reasons) if item.reasons else "评论候选已覆盖全部 EDL 段且歌名、歌手齐全；跳过 ASR，仅进行线上标准名义核对"
    lines = [
        "",
        f"## {title}",
        "",
        f"- 视频ID：{item.video_id}",
        f"- 判定：{_display_precheck_decision(item.decision)}",
        f"- 原因：{reason_text}",
        f"- 切片统计：EDL 原始 {item.expected_count}；有效 {prompt_expected_count}；不超过 {MINIMUM_ASR_SLICE_SECONDS:g} 秒已排除 {excluded_short_count}；use_comment {sum(1 for decision in item.slice_decisions if decision.decision == 'use_comment')}；needs_title_review {sum(1 for decision in item.slice_decisions if decision.decision == 'needs_title_review')}；needs_asr {sum(1 for decision in item.slice_decisions if decision.decision == 'needs_asr')}；extra_comment {len(item.extra_comments)}",
        "",
        "### EDL source in/out 对齐（视频内时间）",
        "",
        "```text",
    ]
    for idx, event in enumerate(prompt_events, 1):
        lines.append(f"{idx:02d}. [{event.timeline} #{event.index:03d}] {event.src_in} ~ {event.src_out}")
    lines.extend(["```", "", "### EDL record in/out 参考（Timeline 全局时间）", "", "```text"])
    for idx, event in enumerate(prompt_events, 1):
        lines.append(f"{idx:02d}. [{event.timeline} #{event.index:03d}] {event.rec_in} ~ {event.rec_out}")
    lines.extend(["```", "", "### 最低置信评论区/简介时间戳候选（不得直接定稿）", "", "```text"])
    if prompt_comments:
        for idx, song in enumerate(prompt_comments, 1):
            artist = song.artist if song.artist else "未記載"
            suffix = " [多余候选，需核对是否漏切或评论误标]" if idx > prompt_expected_count else ""
            lines.append(f"{idx:02d}. {song.time} {song.title} / {artist}{suffix}")
    else:
        lines.append("未抓到可用评论区时间戳候选。")
    lines.extend(["```"])
    if item.slice_decisions:
        lines.extend(["", "### 切片级判定", "", "```text"])
        for decision in item.slice_decisions:
            if decision.decision == "ignored_small_slice":
                continue
            detail = decision.matched_comment if decision.matched_comment else "未匹配评论"
            lines.append(
                f"{decision.index:02d}. {decision.source_in} ~ {decision.source_out} "
                f"{decision.decision}；reason_code={decision.reason_code or '-'}；"
                f"{decision.reason}；{detail}"
            )
        lines.extend(["```"])
    if item.extra_comments:
        lines.extend(["", "### 已忽略/待核对的额外评论候选", "", "```text"])
        for idx, comment in enumerate(item.extra_comments, 1):
            artist = comment.artist if comment.artist else "未記載"
            lines.append(f"{idx:02d}. {comment.time} {comment.title} / {artist}；{comment.reason}")
        lines.extend(["```"])
    queue_lines = _format_asr_queue_suggestions(item)
    if queue_lines:
        lines.extend(["", "### ASR 队列建议", "", "```text", *queue_lines, "```"])
    if asr_prompt_files is not None and (
        bool(asr_required)
        or (asr_required is None and item.decision == "needs_asr")
        or _select_embeddable_asr_prompt_files(asr_prompt_files)
    ):
        lines.extend(_format_asr_prompt_section(asr_prompt_files, expected_count=prompt_expected_count))
    return lines


def _asr_prompt_title_status(asr_prompt_files: list[str], *, expected_count: int | None = None) -> str:
    prompt_files = _select_embeddable_asr_prompt_files(asr_prompt_files)
    for value in asr_prompt_files:
        if not value.startswith(ASR_PROMPT_STATUS_PREFIX):
            continue
        status = value.removeprefix(ASR_PROMPT_STATUS_PREFIX).strip()
        if status.startswith(TERMINAL_LOW_QUALITY_STATUS):
            continue
        if any(marker in status for marker in ("失败", "超时", "缺可用 SRT", "低质量")):
            return "ASR未完成"
        if "ASR 完成" in status:
            continue
        match = re.search(r"将从\s*(\d+)\s*开始重跑", status)
        if match:
            return f"ASR未完成 从{int(match.group(1)):02d}重跑"
        match = re.search(r"将从\s*(\d+)\s*/\s*(\d+)\s*开始转写", status)
        if match:
            return f"ASR未完成 从{int(match.group(1)):02d}/{int(match.group(2)):02d}转写"
        if "ASR 未完成" in status:
            return "ASR未完成"
    if any(_asr_prompt_file_has_incomplete_marker(path) for path in prompt_files):
        return "ASR未完成"
    if expected_count and len(prompt_files) >= expected_count:
        return ""
    return ""


def _format_asr_prompt_section(asr_prompt_files: list[str], *, expected_count: int | None = None) -> list[str]:
    prompt_files = _select_embeddable_asr_prompt_files(asr_prompt_files)
    lines = ["", "### 本地 ASR 提示（随运行增量写入）", ""]
    status_lines = [
        value.removeprefix(ASR_PROMPT_STATUS_PREFIX).strip()
        for value in asr_prompt_files
        if value.startswith(ASR_PROMPT_STATUS_PREFIX)
    ]
    has_incomplete_status = any(
        (
            not line.startswith(TERMINAL_LOW_QUALITY_STATUS)
            and (
                ("ASR 未完成" in line and "ASR 完成" not in line)
                or any(marker in line for marker in ("失败", "超时", "缺可用 SRT", "低质量"))
            )
        )
        for line in status_lines
    ) or any(_asr_prompt_file_has_incomplete_marker(path) for path in prompt_files)
    if expected_count and len(prompt_files) >= expected_count and not has_incomplete_status:
        status_lines = [f"ASR 完成：已回填 {len(prompt_files)}/{expected_count}。"]
    if status_lines:
        lines.extend(["```text", *[line for line in status_lines if line], "```", ""])
    if not prompt_files:
        if status_lines:
            return lines
        return [*lines, "```text", "尚未完成 ASR；该视频文件夹转写完成后会自动写入这里。", "```"]
    for idx, prompt_path in enumerate(prompt_files, 1):
        path = Path(prompt_path)
        lines.extend(
            [
                f"#### ASR prompt {idx:02d}: {path.name}",
                "",
                "```text",
                _fence_text(_extract_asr_prompt_evidence(path.read_text(encoding="utf-8", errors="replace"))),
                "```",
                "",
            ]
        )
    return lines


def _extract_asr_prompt_evidence(text: str) -> str:
    lines = (text or "").splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("文件:"):
            return "\n".join(lines[idx:]).strip()
    return (text or "").strip()


def _select_embeddable_asr_prompt_files(paths: list[str]) -> list[str]:
    selected: list[str] = []
    for value in paths:
        if not value:
            continue
        if value.startswith(ASR_PROMPT_STATUS_PREFIX):
            continue
        path = Path(value)
        if path.name.endswith("_索引.txt"):
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "转写文本:" not in text:
            continue
        selected.append(str(path.resolve()))
    return selected


def _asr_prompt_file_has_incomplete_marker(path_value: str) -> bool:
    path = Path(path_value)
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    markers = (
        "转写失败",
        "转写超时",
        "单独重跑该文件",
        "[fallback.失败]",
        "[fallback.超时]",
    )
    return any(marker in text for marker in markers)


def _fence_text(text: str) -> str:
    return (text or "").replace("```", "``\\`")


def _display_precheck_decision(decision: str) -> str:
    if decision in {"comment_ok", "comment_candidate_complete"}:
        return "comment_candidate_complete"
    return decision


def _format_asr_queue_suggestions(item: VideoPrecheck) -> list[str]:
    if item.decision != "needs_asr":
        return []
    if item.slice_decisions:
        return [
            f"{decision.index:02d}. {decision.reason}：{decision.source_in} ~ {decision.source_out}"
            for decision in item.slice_decisions
            if decision.decision == "needs_asr"
        ]
    suggestions: list[str] = []
    if not item.comment_songs:
        for idx, event in enumerate(item.events, 1):
            suggestions.append(f"{idx:02d}. 缺评论候选：[{event.timeline} #{event.index:03d}] {event.src_in} ~ {event.src_out}")
        return suggestions
    if len(item.comment_songs) < len(item.events):
        for idx, event in enumerate(item.events[len(item.comment_songs) :], len(item.comment_songs) + 1):
            suggestions.append(f"{idx:02d}. 评论缺口：[{event.timeline} #{event.index:03d}] {event.src_in} ~ {event.src_out}")
    if len(item.comment_songs) > len(item.events):
        for idx, song in enumerate(item.comment_songs[len(item.events) :], len(item.events) + 1):
            suggestions.append(f"{idx:02d}. 评论多出：{song.time} {song.title} / {song.artist}；先核对是否漏切或评论误标，确认漏切后再加入单曲 ASR 队列")
    for idx, song in enumerate(item.comment_songs, 1):
        if not song.has_artist:
            suggestions.append(f"{idx:02d}. 缺歌手：{song.time} {song.title}；需要 ASR/网页核对补足歌手")
    return suggestions


def _write_asr_followup_files(root: Path, checks: list[VideoPrecheck], mode: str = "needs_asr") -> tuple[Path | None, Path | None, Path | None]:
    mode = (mode or "needs_asr").strip().lower()
    if mode not in {"needs_asr", "all", "none"}:
        raise ValueError("asr_targets must be one of: needs_asr, all, none")
    if mode == "none":
        return None, None, None
    targets = []
    file_targets = []
    for item in checks:
        if not item.folder_path or not item.folder_path.is_dir():
            continue
        if mode == "all":
            targets.append(item.folder_path)
            file_targets.extend(decision.local_file_path for decision in item.slice_decisions if decision.local_file_path)
        elif item.decision == "needs_asr":
            needed_files = [
                decision.local_file_path
                for decision in item.slice_decisions
                if decision.decision == "needs_asr" and decision.local_file_path
            ]
            if needed_files:
                targets.append(item.folder_path)
                file_targets.extend(needed_files)
    targets = list(dict.fromkeys(targets))
    file_targets = list(dict.fromkeys(file_targets))
    if not targets:
        (root / "ASR需要转写_文件夹targets.txt").unlink(missing_ok=True)
        (root / "ASR需要转写_切片targets.txt").unlink(missing_ok=True)
        (root / "下一步_本地ASR命令.txt").unlink(missing_ok=True)
        return None, None, None
    targets_path = root / "ASR需要转写_文件夹targets.txt"
    file_targets_path = root / "ASR需要转写_切片targets.txt"
    command_path = root / "下一步_本地ASR命令.txt"
    targets_path.write_text("\n".join(str(path) for path in targets) + "\n", encoding="utf-8")
    if file_targets:
        file_targets_path.write_text("\n".join(str(path) for path in file_targets) + "\n", encoding="utf-8")
        command = (
            f'cd /d "{Path(__file__).resolve().parents[2]}"\n'
            f'python -m app.cli transcribe-files-compare --targets-file "{file_targets_path}" '
            "--models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m "
            "--device cuda --language auto --num-workers 1 --no-publish-prompts\n"
        )
        command_path.write_text(command, encoding="utf-8")
    else:
        file_targets_path.unlink(missing_ok=True)
        command_path.unlink(missing_ok=True)
    return targets_path, file_targets_path if file_targets else None, command_path if file_targets else None


def _format_timecode(value: str) -> str:
    hour, minute, second, _frame = value.split(":")
    return f"{int(hour)}:{minute}:{second}"


def _normalize_comment_time(value: str) -> str:
    parts = value.split(":")
    if len(parts) == 2:
        return f"0:{int(parts[0]):02d}:{parts[1]}"
    return f"{int(parts[0])}:{parts[1]}:{parts[2]}"


def _time_to_seconds(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    if len(parts) != 3:
        return 0
    return parts[0] * 3600 + parts[1] * 60 + parts[2]
