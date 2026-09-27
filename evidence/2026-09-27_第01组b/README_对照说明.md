# b组第01批对照说明（2026-09-27，3视频/47切片）

## 流程

1. GPT 版（`GPT参考版_歌单_b组第01组_merged.md`，47条）为底，本地逐片回读 ASR（提示词附文 + 本地 srt）独立验证。
2. 修正 6 处后由 `gen_songlist_b01.py` 生成；`verify_songlist_b01.py` 通过（三段一致/时间戳单调/跨视频一致；11 首与第04~08批共现曲目字节级一致，0 WARN）。

## GPT 版修正明细（6处）

### 归属/署名错误（ASR+VocaDB 裁决）
- **CaMXUMLuP1Q #07 君が夜の海に還るまで = キタニタツヤ feat.初音ミク**（GPT 沿用评论的旧 P 名「こんにちは谷田さん」）：
  こんにちは谷田さん 是 キタニタツヤ 的旧名义（2016 投稿时），VocaDB/Uta-Net/JOYSOUND 现行署名均为 キタニタツヤ。
- **whDfBlBB6hc #06 ジェンガ = 40mP feat.初音ミク&GUMI**（GPT 漏 GUMI）：VocaDB 本家条目 vocals=初音ミク+GUMI。
- **whDfBlBB6hc #09/#CaMX #02 ワールドイズマイン・メルト = ryo(supercell) feat.初音ミク**（GPT 写 ryo）：跨批规范（batch07 同曲写法）。

### 写法归一
- **whDfBlBB6hc #19 フタリボシ = 40mP feat.初音ミク&GUMI**（GPT 用・分隔；官方投稿「【初音ミク・GUMI】フタリボシ」）。
- **whDfBlBB6hc #11 Blood = Azari feat.flower**（GPT 写 feat.v flower；与全库 flower 音源写法归一）。

## GPT 版核证通过（重点条目，均有 ASR 锚点或权威来源）
- 海蛍=香椎モイミ feat.花隈千冬（VocaDB）；プラネテス=seiza feat.初音ミク（VocaDB）；エリカの憂い=香椎モイミ feat.星界（CeVIO，萌娘百科/歌词站核证，ASR「他人の瞳に映った私の姿は偽物だ」吻合）；
- 曖昧さ回避=ポリスピカデリー feat.闇音レンリ（EXIT TUNES 专辑署名，UTAU传说曲，ASR「急いでいる訳はぶら下がる運命が」吻合）；
- 早春賦=ザ・チルドレン starring 平野綾&白石涼子&戸松遥（絶対可憐チルドレン ED）；明正ロマン=亜沙 feat.重音テト（VocaDB）；シエレトワール=蝶々P feat.初音ミク（VocaDB）；
- ディア=Reol（2024）；ヴァニタス=青栗鼠 feat.歌愛ユキ（VocaDB）；FOCUS=KIRA feat.GUMI（VocaDB，音源 Synthesizer V AI Megpoid）；Blood=Azari feat.flower（2021，歌词锚点吻合）；
- CaMX #05/06/08/10 主播报幕自证（スキャンダルさん/羊文学さん/あたらよさん/エミリアさん）；#11 -ERROR=nikI feat.Lily（VocaDB '-ERROR'）；#14/15 fix・crack=keeno feat.初音ミク（VocaDB）；
- 5D0 全部评论候选经 ASR 核证：key to my heart 官方即小写（mora/ORICON）；夢は終わらない ～こぼれ落ちる時の雫～=吉田由香里（テイルズ オブ ファンタジア）；bonny ebony black swan=love solfege（vo.Rose Panna）；太陽が呼んでいる=加藤いづみ（サモンナイト3 OP）。

## 备注
- CaMX 额外评论候选（歌枠リレー告知）非歌曲，未收录。
- whDf #17 评论「iron maiden」为评论者联想，与歌名识别无关；ASR「面積の公式言えますか」=ロストワンの号哭。
