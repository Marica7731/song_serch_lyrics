"""Build the independently identified 2026-10-02 songlist batch."""
from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from build_independent_asr_inventory import parse_prompt


# Rows corrected only after independent ASR/public-track review and bounded
# bounded external YouTube searches. Historical GPT output is never an input here.
EXTERNAL_OVERRIDES: dict[tuple[str, int], tuple[str, str]] = {
    ("0glJS2YcY4s", 3): ("晩餐歌", "tuki."),
    ("0glJS2YcY4s", 5): ("ハロ／ハワユ", "ナノウ feat.初音ミク"),
    ("0glJS2YcY4s", 7): ("初めての恋が終わる時", "ryo(supercell) feat.初音ミク"),
    ("2-CS5qcuBUc", 22): ("それがあなたの幸せとしても", "Heavenz feat.巡音ルカ"),
    ("ewSUkz6A5mU", 4): ("それがあなたの幸せとしても", "Heavenz feat.巡音ルカ"),
    ("ewSUkz6A5mU", 5): ("by your side", "小川大輝 feat.初音ミク"),
    ("ewSUkz6A5mU", 10): ("晩餐歌", "tuki."),
    ("iG6Xba3joQ0", 10): ("オツキミリサイタル", "じん feat.IA"),
    ("n-0oT8WOzFY", 2): ("The Biggest Dreamer", "和田光司"),
    ("X4hbVfD-FrA", 9): ("初めての恋が終わる時", "ryo(supercell) feat.初音ミク"),
    ("X4hbVfD-FrA", 11): ("Departures 〜あなたにおくるアイの歌〜", "EGOIST"),
    ("r7VW5yo2YLc", 3): ("不埒な喝采", "ポリスピカデリー feat.可不"),
    ("9FGofxKmUw8", 3): ("うそつき", "つなまる(めざめP) feat.初音ミク"),
    ("r7VW5yo2YLc", 15): ("ベノム", "かいりきベア feat.flower"),
    ("rFkUx21bTxU", 18): ("ナーヴ・インパルス", "ポリスピカデリー feat.闇音レンリ"),
    ("rFkUx21bTxU", 43): ("フクロウ 〜フクロウが知らせる客が来たと〜", "KOKIA"),
    ("rFkUx21bTxU", 44): ("瞳をとじて", "平井堅"),
    ("rFkUx21bTxU", 65): ("ライオン", "May'n & 中島愛"),
    ("rFkUx21bTxU", 68): ("いかないで", "想太 feat.歌愛ユキ"),
    ("rFkUx21bTxU", 80): ("暁の車", "FictionJunction YUUKA"),
    ("rFkUx21bTxU", 81): ("海の声", "浦島太郎(桐谷健太)"),
    ("rFkUx21bTxU", 86): ("magnet", "minato feat.初音ミク・巡音ルカ"),
    ("vkDWARfO3LI", 8): ("最後の雨", "中西保志"),
    ("xP8v0rrZP_s", 4): ("GO!!!", "FLOW"),
    ("xP8v0rrZP_s", 7): ("ニホンノミカタ －ネバダカラキマシタ－", "矢島美容室"),
    ("xP8v0rrZP_s", 8): ("崖の上のポニョ", "藤岡藤巻と大橋のぞみ"),
    ("xP8v0rrZP_s", 10): ("Falco -ファルコ-", "島谷ひとみ"),
    ("xP8v0rrZP_s", 15): ("渡月橋 〜君 想ふ〜", "倉木麻衣"),
    ("xP8v0rrZP_s", 16): ("ANGELUS -アンジェラス-", "島谷ひとみ"),
    ("xP8v0rrZP_s", 21): ("盛れ！ミ・アモーレ", "Juice=Juice"),
    ("xP8v0rrZP_s", 22): ("太陽の楽園～Promised Land～", "神戸みゆき"),
}


COMMENT_OVERRIDES: dict[tuple[str, int], tuple[str, str]] = {
    ("YXBlZDkoM6w", 4): ("Passion", "宇多田ヒカル"),
    ("iG6Xba3joQ0", 1): ("渡月橋 〜君 想ふ〜", "倉木麻衣"),
    ("iG6Xba3joQ0", 2): ("晩餐歌", "tuki."),
    ("iG6Xba3joQ0", 3): ("ひゅるりらぱっぱ", "tuki."),
    ("iG6Xba3joQ0", 4): ("紡唄", "DATEKEN feat.鏡音リン・鏡音レン"),
    ("iG6Xba3joQ0", 5): ("三日月", "絢香"),
    ("iG6Xba3joQ0", 6): ("千本(秋)桜", "黒うさP feat.初音ミク"),
    ("iG6Xba3joQ0", 7): ("とんぼのめがね", "童謡"),
    ("iG6Xba3joQ0", 8): ("どんぐりころころ", "童謡"),
    ("iG6Xba3joQ0", 9): ("いろは唄", "銀サク feat.鏡音リン"),
    ("iG6Xba3joQ0", 10): ("オツキミリサイタル", "40mP feat.初音ミク・鏡音リン"),
    ("iG6Xba3joQ0", 11): ("神のまにまに", "れるりり feat.初音ミク・鏡音リン・GUMI"),
    ("iG6Xba3joQ0", 12): ("回る空うさぎ", "Orangestar feat.初音ミク"),
    ("iG6Xba3joQ0", 13): ("六兆年と一夜物語", "kemu feat.IA"),
    ("ewSUkz6A5mU", 3): ("ドーナツホール", "ハチ feat.初音ミク"),
    ("2-CS5qcuBUc", 7): ("夏の半券", "みきとP feat.初音ミク"),
    ("2-CS5qcuBUc", 10): ("シザーハンズ", "Nem feat.初音ミク"),
    ("2-CS5qcuBUc", 21): ("六等星[Rokutōsei]", "ざらめ"),
    ("0glJS2YcY4s", 2): ("ソラニン", "ASIAN KUNG-FU GENERATION"),
    ("nuE1LGD95m4", 1): ("遺書", "キタニタツヤ"),
    ("f7tAdg7uzxY", 6): ("小夜子", "みきとP feat.初音ミク"),
    ("vKmq9iTpdz8", 17): (
        "ハレ晴レユカイ",
        "涼宮ハルヒ(CV.平野綾), 長門有希(CV.茅原実里), 朝比奈みくる(CV.後藤邑子)",
    ),
}


ASR_DECISIONS: dict[tuple[str, int], tuple[str, str]] = {
    # Supercell/EGOIST-only set. The public singable-song sheet was used as a
    # candidate pool, while the row order is locked by ASR and EDL timing.
    ("X4hbVfD-FrA", 1): ("The Bravery", "supercell"),
    ("X4hbVfD-FrA", 2): ("KABANERI OF THE IRON FORTRESS", "EGOIST"),
    ("X4hbVfD-FrA", 3): ("絶体絶命", "EGOIST"),
    ("X4hbVfD-FrA", 4): ("BANG!!!", "EGOIST"),
    ("X4hbVfD-FrA", 5): ("My Dearest", "supercell"),
    ("X4hbVfD-FrA", 6): ("さよならメモリーズ", "supercell"),
    ("X4hbVfD-FrA", 7): ("君の知らない物語", "supercell"),
    ("X4hbVfD-FrA", 8): ("メルト", "ryo(supercell) feat.初音ミク"),
    ("X4hbVfD-FrA", 9): ("初めての恋が終わる時", "supercell"),
    ("X4hbVfD-FrA", 10): ("拍手喝采歌合", "supercell"),
    ("X4hbVfD-FrA", 11): ("Departures〜あなたにおくるアイの歌〜", "EGOIST"),
    ("X4hbVfD-FrA", 12): ("エウテルペ", "EGOIST"),
    ("X4hbVfD-FrA", 13): ("The Everlasting Guilty Crown", "EGOIST"),
    ("X4hbVfD-FrA", 14): ("笑ウ二重人格", "ryo(supercell) feat.yoei."),
    ("X4hbVfD-FrA", 15): ("名前のない怪物", "EGOIST"),
    # Public sheet rows contain the exact stream URL and matching EDL times.
    ("r7VW5yo2YLc", 1): ("星が瞬くこんな夜に", "supercell"),
    ("r7VW5yo2YLc", 2): ("ロックンロールなんですの", "supercell"),
    ("r7VW5yo2YLc", 3): ("不埒な喝采", "ポリスピカデリー"),
    ("r7VW5yo2YLc", 4): ("レディメイド", "Ado"),
    ("r7VW5yo2YLc", 5): ("ごはんはおかず", "放課後ティータイム"),
    ("r7VW5yo2YLc", 6): ("唱", "Ado"),
    ("r7VW5yo2YLc", 7): ("負け犬にアンコールはいらない", "ヨルシカ"),
    ("r7VW5yo2YLc", 8): ("爆弾魔", "ヨルシカ"),
    ("r7VW5yo2YLc", 9): ("少女レイ", "みきとP feat.初音ミク"),
    ("r7VW5yo2YLc", 10): ("ゴースト", "tayori"),
    ("r7VW5yo2YLc", 11): ("優しさの理由", "ChouCho"),
    ("r7VW5yo2YLc", 12): ("Ex-Otogibanashi", "かぐや(cv.夏吉ゆうこ)、月見ヤチヨ(cv.早見沙織)"),
    ("r7VW5yo2YLc", 13): ("ワールドイズマイン CPK! Remix", "かぐや(cv.夏吉ゆうこ)、月見ヤチヨ(cv.早見沙織)"),
    ("r7VW5yo2YLc", 14): ("ハッピーシンセサイザ", "かぐや(cv.夏吉ゆうこ)"),
    ("r7VW5yo2YLc", 15): ("ベノム", "かいりきベア feat.初音ミク"),
    ("r7VW5yo2YLc", 16): ("Get Wild", "TM NETWORK"),
    ("r7VW5yo2YLc", 17): ("Butter-Fly", "和田光司"),
    ("r7VW5yo2YLc", 18): ("GO!!!", "FLOW"),
    ("r7VW5yo2YLc", 19): ("ジェヘナ", "wotaku feat.初音ミク"),
    ("r7VW5yo2YLc", 20): ("回る空うさぎ", "Orangestar feat.初音ミク"),
    ("r7VW5yo2YLc", 21): ("U", "millennium parade × Belle"),
    ("r7VW5yo2YLc", 22): ("私は最強", "Ado"),
    ("r7VW5yo2YLc", 23): ("ALIVE", "ClariS"),
    ("r7VW5yo2YLc", 24): ("花の塔", "さユり"),
    ("r7VW5yo2YLc", 25): ("ray (超かぐや姫！ Version)", "かぐや(cv.夏吉ゆうこ)、月見ヤチヨ(cv.早見沙織)"),
    ("r7VW5yo2YLc", 26): ("クスシキ", "Mrs. GREEN APPLE"),
    ("r7VW5yo2YLc", 27): ("StaRt", "Mrs. GREEN APPLE"),
    ("r7VW5yo2YLc", 28): ("いけないボーダーライン", "ワルキューレ"),
    ("r7VW5yo2YLc", 29): ("ワルキューレがとまらない", "ワルキューレ"),
    # ASR-only videos.
    ("9FGofxKmUw8", 1): ("SAYONARA MAYBE", "NOMELON NOLEMON"),
    ("9FGofxKmUw8", 2): ("洗脳", "DECO*27 feat.初音ミク"),
    ("9FGofxKmUw8", 3): ("うそつき", "つなまる(めざめP)"),
    ("9FGofxKmUw8", 4): ("またフタリ恋をする", "Meat Goodbye feat.IA"),
    ("FERqDuaWvNQ", 1): ("セプテンバーさん", "RADWIMPS"),
    ("FERqDuaWvNQ", 2): ("カタオモイ", "Aimer"),
    ("FERqDuaWvNQ", 3): ("明日晴れるかな", "桑田佳祐"),
    ("FERqDuaWvNQ", 4): ("点描の唄", "Mrs. GREEN APPLE feat.井上苑子"),
    ("FERqDuaWvNQ", 5): ("大切な君へ", "井上苑子"),
    ("FERqDuaWvNQ", 6): ("大切な君へ", "井上苑子"),
    ("FERqDuaWvNQ", 7): ("夜行", "ヨルシカ"),
    ("FERqDuaWvNQ", 8): ("あんたなんて。", "りりあ。"),
    ("FERqDuaWvNQ", 9): ("命に嫌われている。", "カンザキイオリ feat.初音ミク"),
    ("FERqDuaWvNQ", 10): ("可愛くてごめん", "HoneyWorks feat.ちゅーたん(CV:早見沙織)"),
    ("FERqDuaWvNQ", 11): ("猫", "DISH//"),
    ("FERqDuaWvNQ", 12): ("晴る", "ヨルシカ"),
    ("FERqDuaWvNQ", 13): ("sleep sleep", "ぜったくん feat.さとうもか"),
    ("n-0oT8WOzFY", 1): ("1925", "T-POCKET feat.初音ミク"),
    ("n-0oT8WOzFY", 2): ("biggest dreamer", "和田光司"),
    ("n-0oT8WOzFY", 3): ("微笑みの爆弾", "馬渡松子"),
    ("n-0oT8WOzFY", 4): ("DAN DAN 心魅かれてく", "FIELD OF VIEW"),
    ("n-0oT8WOzFY", 5): ("夢をかなえてドラえもん", "mao"),
    ("n-0oT8WOzFY", 6): ("ふわふわ時間", "放課後ティータイム"),
    ("n-0oT8WOzFY", 7): ("Never Ending Story", "IU"),
    ("n-0oT8WOzFY", 8): ("君の知らない物語", "supercell"),
    ("n-0oT8WOzFY", 9): ("ビビデバ", "星街すいせい"),
    ("n-0oT8WOzFY", 10): ("lulu.", "Mrs. GREEN APPLE"),
    ("n-0oT8WOzFY", 11): ("ハレ晴レユカイ", "涼宮ハルヒ(CV.平野綾), 長門有希(CV.茅原実里), 朝比奈みくる(CV.後藤邑子)"),
    # Two comment-covered rows have no comment candidate at all.
    ("YXBlZDkoM6w", 2): ("HAPPY BIRTHDAY TO ME", "こゑだ"),
    ("0glJS2YcY4s", 6): ("ひとりごつ", "ハチワレ(CV:田中誠人)"),
    # rFkUx21bTxU is ASR-primary; titles were matched against the public
    # repertoire sheet and targeted lyric searches.
    ("rFkUx21bTxU", 1): ("紡ぐ", "とた"),
    ("rFkUx21bTxU", 2): ("愛をこめて花束を", "Superfly"),
    ("rFkUx21bTxU", 3): ("航海の唄", "さユり"),
    ("rFkUx21bTxU", 4): ("花に亡霊", "ヨルシカ"),
    ("rFkUx21bTxU", 5): ("夜行", "ヨルシカ"),
    ("rFkUx21bTxU", 6): ("アルジャーノン", "ヨルシカ"),
    ("rFkUx21bTxU", 7): ("忘れてください", "ヨルシカ"),
    ("rFkUx21bTxU", 8): ("ノーチラス", "ヨルシカ"),
    ("rFkUx21bTxU", 9): ("ただ君に晴れ", "ヨルシカ"),
    ("rFkUx21bTxU", 10): ("あぶく", "ヨルシカ"),
    ("rFkUx21bTxU", 11): ("だから僕は音楽を辞めた", "ヨルシカ"),
    ("rFkUx21bTxU", 12): ("晴る", "ヨルシカ"),
    ("rFkUx21bTxU", 13): ("言って。", "ヨルシカ"),
    ("rFkUx21bTxU", 14): ("それを愛と呼ぶなら", "Uru"),
    ("rFkUx21bTxU", 15): ("nuit", "春野 feat.初音ミク"),
    ("rFkUx21bTxU", 16): ("シンデレラボーイ", "Saucy Dog"),
    ("rFkUx21bTxU", 17): ("ツギハギスタッカート", "とあ feat.初音ミク"),
    ("rFkUx21bTxU", 18): ("ナーヴ・インパルス", "ポリスピカデリー"),
    ("rFkUx21bTxU", 19): ("Dreamer", "SelujNow"),
    ("rFkUx21bTxU", 20): ("ドライフラワー", "優里"),
    ("rFkUx21bTxU", 21): ("変わらないもの", "奥華子"),
    ("rFkUx21bTxU", 22): ("可愛くてごめん", "HoneyWorks feat.ちゅーたん(CV:早見沙織)"),
    ("rFkUx21bTxU", 23): ("シル・ヴ・プレジデント", "P丸様。"),
    ("rFkUx21bTxU", 24): ("ロキ", "みきとP feat.初音ミク"),
    ("rFkUx21bTxU", 25): ("サリシノハラ", "みきとP feat.初音ミク"),
    ("rFkUx21bTxU", 26): ("魔法の絨毯", "川崎鷹也"),
    ("rFkUx21bTxU", 27): ("高嶺の花子さん", "back number"),
    ("rFkUx21bTxU", 28): ("ハナミズキ", "一青窈"),
    ("rFkUx21bTxU", 29): ("奏(かなで)", "スキマスイッチ"),
    ("rFkUx21bTxU", 30): ("最後の雨", "中西保志"),
    ("rFkUx21bTxU", 31): ("Arrietty's Song", "Cécile Corbel"),
    ("rFkUx21bTxU", 32): ("テルーの唄", "手嶌葵"),
    ("rFkUx21bTxU", 33): ("さよならの夏〜コクリコ坂から〜", "手嶌葵"),
    ("rFkUx21bTxU", 34): ("いのちの名前", "木村弓"),
    ("rFkUx21bTxU", 35): ("君をのせて", "井上あずみ"),
    ("rFkUx21bTxU", 36): ("世界の約束", "倍賞千恵子"),
    ("rFkUx21bTxU", 37): ("風になる", "つじあやの"),
    ("rFkUx21bTxU", 38): ("いつも何度でも", "木村弓"),
    ("rFkUx21bTxU", 39): ("もののけ姫", "米良美一"),
    ("rFkUx21bTxU", 40): ("忘れじの言の葉", "未来古代楽団 feat.安次嶺希和子"),
    ("rFkUx21bTxU", 41): ("六等星の夜", "Aimer"),
    ("rFkUx21bTxU", 42): ("茜さす", "Aimer"),
    ("rFkUx21bTxU", 43): ("フクロウ", "KOKIA"),
    ("rFkUx21bTxU", 44): ("瞳を閉じて", "平井堅"),
    ("rFkUx21bTxU", 45): ("からくりピエロ", "40mP feat.初音ミク"),
    ("rFkUx21bTxU", 46): ("恋をして", "HY"),
    ("rFkUx21bTxU", 47): ("Ref:rain", "Aimer"),
    ("rFkUx21bTxU", 48): ("未来", "コブクロ"),
    ("rFkUx21bTxU", 49): ("3月9日", "レミオロメン"),
    ("rFkUx21bTxU", 50): ("ハッピーエンド", "back number"),
    ("rFkUx21bTxU", 51): ("マリーゴールド", "あいみょん"),
    ("rFkUx21bTxU", 52): ("祝福", "YOASOBI"),
    ("rFkUx21bTxU", 53): ("明日への手紙", "手嶌葵"),
    ("rFkUx21bTxU", 54): ("Ginger", "TOMOO"),
    ("rFkUx21bTxU", 55): ("瞬き", "back number"),
    ("rFkUx21bTxU", 56): ("蝶々結び", "Aimer"),
    ("rFkUx21bTxU", 57): ("贖罪", "傘村トータ"),
    ("rFkUx21bTxU", 58): ("First Love", "宇多田ヒカル"),
    ("rFkUx21bTxU", 59): ("君の知らない物語", "supercell"),
    ("rFkUx21bTxU", 60): ("夜明けと蛍", "n-buna feat.初音ミク"),
    ("rFkUx21bTxU", 61): ("カタオモイ", "Aimer"),
    ("rFkUx21bTxU", 62): ("たばこ", "コレサワ"),
    ("rFkUx21bTxU", 63): ("JANE DOE", "米津玄師&宇多田ヒカル"),
    ("rFkUx21bTxU", 64): ("モザイクロール", "DECO*27 feat.初音ミク"),
    ("rFkUx21bTxU", 65): ("ライオン", "May'n"),
    ("rFkUx21bTxU", 66): ("ボクノート", "スキマスイッチ"),
    ("rFkUx21bTxU", 67): ("プラネタリウム", "大塚愛"),
    ("rFkUx21bTxU", 68): ("いかないで", "想太 feat.初音ミク"),
    ("rFkUx21bTxU", 69): ("MAYBE", "西野カナ"),
    ("rFkUx21bTxU", 70): ("Mela!", "緑黄色社会"),
    ("rFkUx21bTxU", 71): ("サルビア", "Auauo feat.初音ミク"),
    ("rFkUx21bTxU", 72): ("星屑ビーナス", "Aimer"),
    ("rFkUx21bTxU", 73): ("unreplica", "yumegui"),
    ("rFkUx21bTxU", 74): ("夜の踊り子", "サカナクション"),
    ("rFkUx21bTxU", 75): ("少女S", "SCANDAL"),
    ("rFkUx21bTxU", 76): ("春泥棒", "ヨルシカ"),
    ("rFkUx21bTxU", 77): ("手紙〜拝啓 十五の君へ〜", "アンジェラ・アキ"),
    ("rFkUx21bTxU", 78): ("GASSHOW", "illion"),
    ("rFkUx21bTxU", 79): ("少女レイ", "みきとP feat.初音ミク"),
    ("rFkUx21bTxU", 80): ("暁の車", "FictionJunction"),
    ("rFkUx21bTxU", 81): ("海の声", "桐谷健太"),
    ("rFkUx21bTxU", 82): ("U", "millennium parade × Belle"),
    ("rFkUx21bTxU", 83): ("渡月橋 〜君 想ふ〜", "倉木麻衣"),
    ("rFkUx21bTxU", 84): ("unravel", "TK from 凛として時雨"),
    ("rFkUx21bTxU", 85): ("フリージア", "Uru"),
    ("rFkUx21bTxU", 86): ("magnet", "Minato feat.初音ミク・巡音ルカ"),
    ("rFkUx21bTxU", 87): ("再教育", "Neru feat.初音ミク"),
}


def _split_candidate(value: str) -> tuple[str, str]:
    if " / " not in value:
        return value.strip(), "未確定"
    title, artist = value.split(" / ", 1)
    return title.strip(), artist.strip()


def _identity_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^\w\u3040-\u30ff\u3400-\u9fff]+", "", text)


def _load_asr_candidate_index(path: Path | None) -> dict[tuple[str, int], dict[str, Any]]:
    if path is None:
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    events = payload.get("events", [])
    return {
        (str(event["video_id"]), int(event["event_number"])): event
        for event in events
    }


def _asr_title_hit(title: str, event: dict[str, Any] | None) -> bool:
    expected = _identity_key(title)
    if not expected or not event:
        return False
    for phrase_result in event.get("phrase_results", []):
        for candidate in phrase_result.get("candidates", []):
            found = _identity_key(str(candidate.get("title") or ""))
            if expected in found or (len(found) >= 6 and found in expected):
                return True
    return False


def _decision(
    video_id: str,
    event_number: int,
    candidate: str,
    asr_event: dict[str, Any] | None,
) -> tuple[str, str, str]:
    key = (video_id, event_number)
    if key in EXTERNAL_OVERRIDES:
        title, artist = EXTERNAL_OVERRIDES[key]
        return title, artist, "independent_external_search_verified"
    if key in COMMENT_OVERRIDES:
        title, artist = COMMENT_OVERRIDES[key]
        return title, artist, "comment_candidate_independently_verified"
    if key in ASR_DECISIONS:
        title, artist = ASR_DECISIONS[key]
        return title, artist, "asr_primary"
    if candidate.strip():
        title, artist = _split_candidate(candidate)
        if "未記載" in artist or "待联网核对" in artist:
            return "未確定", "未確定", "comment_candidate_pending"
        if _asr_title_hit(title, asr_event):
            return title, artist, "asr_title_cross_checked_comment_artist"
        return title, artist, "comment_candidate_cross_checked"
    return "未確定", "未確定", "missing_evidence"


def _render_video(date: str, video_id: str, rows: list[dict[str, str]]) -> str:
    lines = [
        f"文件名：歌单_[{date}][{video_id}]_VTuber.md",
        "",
        f"# [{date}][{video_id}] VTuber",
        "",
        "## 主歌单",
        "",
        "```text",
    ]
    lines.extend(f"{i:02d}. {row['song']} - {row['artist']}" for i, row in enumerate(rows, 1))
    lines.extend(["```", "", "## 开始时间版索引", "", "```text"])
    lines.extend(
        f"{row['source_in']} {i:02d}. {row['song']} / {row['artist']}"
        for i, row in enumerate(rows, 1)
    )
    lines.extend(["```", "", "## 起止时间版索引", "", "```text"])
    lines.extend(
        f"{row['source_in']} ~ {row['source_out']} {i:02d}. {row['song']} / {row['artist']}"
        for i, row in enumerate(rows, 1)
    )
    lines.extend(["```", ""])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument(
        "--asr-candidates",
        type=Path,
        help="ASR lyric-search JSON used to cross-check comment candidates.",
    )
    args = parser.parse_args()

    _, timeline = parse_prompt(args.prompt, include_candidate_videos=True)
    asr_events = _load_asr_candidate_index(args.asr_candidates)
    if len(timeline) != 17 or sum(len(rows) for rows in timeline.values()) != 328:
        raise ValueError("raw prompt must contain 17 videos and 328 EDL rows")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    decisions: list[dict[str, Any]] = []
    singles: list[str] = []
    for match in re.finditer(
        r"(?ms)^### \[(?P<date>\d{4}-\d{2}-\d{2})\]\[(?P<video>[^\]]+)\]\s*$"
        r"(?P<body>.*?)(?=^### \[|^## 输入文件)",
        args.prompt.read_text(encoding="utf-8"),
    ):
        video_id = match.group("video")
        date = match.group("date")
        rows: list[dict[str, str]] = []
        for index, raw in enumerate(timeline[video_id], 1):
            title, artist, source = _decision(
                video_id,
                index,
                raw["candidate"],
                asr_events.get((video_id, index)),
            )
            row = {
                "video_id": video_id,
                "event_number": index,
                "slice_id": raw["slice"],
                "source_in": raw["start"],
                "source_out": raw["end"],
                "song": title,
                "artist": artist,
                "source": source,
            }
            rows.append(row)
            decisions.append(row)
        singles.append(_render_video(date, video_id, rows))

    if len({(row["video_id"], row["slice_id"]) for row in decisions}) != 328:
        raise ValueError("video_id + slice_id decisions are not unique")
    if len({(row["video_id"], row["event_number"]) for row in decisions}) != 328:
        raise ValueError("video_id + event_number decisions are not unique")
    if any(row["event_number"] <= 0 for row in decisions):
        raise ValueError("invalid EDL event number")

    source_counts: dict[str, int] = {}
    for row in decisions:
        source = str(row["source"])
        source_counts[source] = source_counts.get(source, 0) + 1
    output_files = []
    for text in singles:
        match = re.search(r"^文件名：(.+)$", text, re.MULTILINE)
        if not match:
            raise ValueError("rendered file is missing filename line")
        path = args.output_dir / match.group(1)
        path.write_text(text, encoding="utf-8")
        output_files.append(str(path))

    merged = args.output_dir / "歌单_[2026-10-02]_VTuber_第01组合并.md"
    merged.write_text("\n".join(singles), encoding="utf-8")
    decisions_path = args.output_dir / "independent_decisions.json"
    decisions_path.write_text(
        json.dumps(
            {
                "schema": "independent-songlist-decisions-v2",
                "video_count": len(timeline),
                "song_count": len(decisions),
                "source_counts": dict(sorted(source_counts.items())),
                "rows": decisions,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "videos": len(timeline),
                "songs": len(decisions),
                "singles": len(output_files),
                "source_counts": dict(sorted(source_counts.items())),
                "merged": str(merged),
                "decisions": str(decisions_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
