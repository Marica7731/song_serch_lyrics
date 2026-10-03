# 独立外部身份核验

- 核验时间：2026-10-04
- 工具：`.venv/bin/yt-dlp`
- 限制：每次查询 `--flat-playlist --playlist-end 10 --socket-timeout 10`，外层执行超时 30 秒
- 输入：ASR 歌词片段、EDL 编号、公开曲目信息和外部搜索结果
- 禁止输入：历史 GPT 歌单、`gpt_comparison.*`
- 结果仅用于 `scripts/build_independent_songlists.py` 的 `EXTERNAL_OVERRIDES`

| 复合键 | 独立定稿 | 观察到的外部结果 |
|---|---|---|
| `0glJS2YcY4s #03`、`ewSUkz6A5mU #10` | `晩餐歌 / tuki.` | tuki. 官方频道及官方投稿标题使用 `tuki.` |
| `0glJS2YcY4s #05` | `ハロ／ハワユ / ナノウ feat.初音ミク` | `Nanou Official`：`【初音ミクsoft】ハロ／ハワユ【オリジナル】` |
| `0glJS2YcY4s #07`、`X4hbVfD-FrA #09` | `初めての恋が終わる時 / ryo(supercell) feat.初音ミク` | 搜索结果同时出现 `by ryo (supercell)`、`Supercell, ryo, Feat. Hatsune Miku`；ASR/公开曲目只锁定该曲，不使用历史歌单反推 |
| `2-CS5qcuBUc #22`、`ewSUkz6A5mU #04` | `それがあなたの幸せとしても / Heavenz feat.巡音ルカ` | `Heavenz / Experimental Groove`：`Heavenz feat. 巡音ルカ` |
| `ewSUkz6A5mU #05` | `by your side / 小川大輝 feat.初音ミク` | `小川大輝` 频道同名投稿 |
| `iG6Xba3joQ0 #10` | `オツキミリサイタル / じん feat.IA` | `じん OFFICIAL YOUTUBE CHANNEL` 与 `VOCALOIDChannel4th` 的 IA 原始 MV；ASR 候选也命中 IA 版本 |
| `n-0oT8WOzFY #02` | `The Biggest Dreamer / 和田光司` | `FEEL MEE OFFICIAL`：`和田光司「The Biggest Dreamer」MUSIC VIDEO` |
| `9FGofxKmUw8 #03` | `うそつき / つなまる(めざめP) feat.初音ミク` | ASR 歌词检索命中 `うそつき / めざめP / ひつじLv18(cover)`，外部结果同时使用 `つなまる(めざめP)` 与初音ミク；按仓库规则补全 `feat.初音ミク` |
| `X4hbVfD-FrA #11` | `Departures 〜あなたにおくるアイの歌〜 / EGOIST` | `EGOIST Official YouTube Channel` 同名 MV |
| `r7VW5yo2YLc #03` | `不埒な喝采 / ポリスピカデリー feat.可不` | `ポリスピカデリー / Police Piccadilly` 官方投稿 |
| `r7VW5yo2YLc #15` | `ベノム / かいりきベア feat.flower` | `かいりきベア／Kairiki bear`：`【公式】ベノム／かいりきベア feat.flower` |
| `rFkUx21bTxU #18` | `ナーヴ・インパルス / ポリスピカデリー feat.闇音レンリ` | `ポリスピカデリー / Police Piccadilly` 官方投稿明确写出 `feat. 闇音レンリ`；定稿按仓库规则去掉 `feat.` 后空格 |
| `rFkUx21bTxU #43` | `フクロウ 〜フクロウが知らせる客が来たと〜 / KOKIA` | `KOKIA official` 同名长标题投稿 |
| `rFkUx21bTxU #44` | `瞳をとじて / 平井堅` | `平井 堅 YouTube Official Channel`：`平井 堅 『瞳をとじて』MUSIC VIDEO` |
| `rFkUx21bTxU #65` | `ライオン / May'n & 中島愛` | `May'n` 频道同名投稿及 `May'n/中島愛` 现场结果 |
| `rFkUx21bTxU #68` | `いかないで / 想太 feat.歌愛ユキ` | `想太` 频道：`歌愛ユキ「いかないで」(remaster)`；搜索结果明确写出 `想太 feat.歌愛ユキ` |
| `rFkUx21bTxU #80` | `暁の車 / FictionJunction YUUKA` | `FictionJunction Official YouTube Channel` 及 `FictionJunction YUUKA` 结果 |
| `rFkUx21bTxU #81` | `海の声 / 浦島太郎(桐谷健太)` | `au` 官方频道：`「海の声」フルver. / 浦島太郎（桐谷健太）` |
| `rFkUx21bTxU #86` | `magnet / minato feat.初音ミク・巡音ルカ` | 外部结果明确写出 `magnet by minato feat. Hatsune Miku and Megurine Luka` |
| `vkDWARfO3LI #08` | `最後の雨 / 中西保志` | ASR 歌词检索连续命中 `中西保志`；`日本コロムビア 公式YouTube頻道` 有同名官方 MV |
| `xP8v0rrZP_s #04` | `GO!!! / FLOW` | `FLOW Official YouTube Channel` 同名投稿，ASR 检索也命中 |
| `xP8v0rrZP_s #07` | `ニホンノミカタ －ネバダカラキマシタ－ / 矢島美容室` | `avex`：`矢島美容室 / ニホンノミカタ －ネバダカラキマシタ－` |
| `xP8v0rrZP_s #08` | `崖の上のポニョ / 藤岡藤巻と大橋のぞみ` | 独立搜索结果明确包含 `藤岡藤巻と大橋のぞみ`；ASR 锁定该曲 |
| `xP8v0rrZP_s #10` | `Falco -ファルコ- / 島谷ひとみ` | `avex`：`島谷ひとみ / 「Falco -ファルコ-」【OFFICIAL MV FULL SIZE】` |
| `xP8v0rrZP_s #15` | `渡月橋 〜君 想ふ〜 / 倉木麻衣` | `MaiKuraki` 官方频道与多个结果使用该标题；ASR 锁定该曲 |
| `xP8v0rrZP_s #16` | `ANGELUS -アンジェラス- / 島谷ひとみ` | `avex`：`島谷ひとみ / 「ANGELUS -アンジェラス-」【OFFICIAL MV FULL SIZE】` |
| `xP8v0rrZP_s #21` | `盛れ！ミ・アモーレ / Juice=Juice` | ASR 候选命中 `(offvocal) Juice=Juice / 盛れ！ミ・アモーレ` 与现场投稿 |
| `xP8v0rrZP_s #22` | `太陽の楽園～Promised Land～ / 神戸みゆき` | `Release - Topic` 同名结果，标题使用两侧 `～` |
