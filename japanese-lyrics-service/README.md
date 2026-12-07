# 日语歌词检索服务

服务接收已经生成的日语 ASR 转写，使用参考歌词正文识别作品。索引用于召回歌词，作品字段用于提供权威署名和发行信息。翻唱和不同录音可以归到同一个作品，下游可以从返回的来源链接复查。服务可作为独立 HTTP 进程使用，支持 Python 3.11 和 SQLite。

## 本地运行

在本目录运行。数据库路径和导入来源由调用者明确指定；导入命令读本地 JSONL。

```powershell
python -B service.py --db catalogue.sqlite3 import catalogue.jsonl
python -B service.py --db catalogue.sqlite3 stats
python -B service.py --db catalogue.sqlite3 serve --port 8768
```

使用已经整理的 LRCLIB SQLite 做本机验证时，可以直接启动内存索引。源 SQLite 以只读方式打开，启动后可用同一个 `/v1/identify` 接收 ASR。

```powershell
python -B service.py serve-snapshot --snapshot <SQLite> --inventory <固定歌单快照> --coverage <覆盖报告> --credits <署名回执> --include-reviewed-variants
```

`serve` 默认只绑定回环地址，适用于本地验证。云端将 `JAPANESE_LYRICS_DB` 设为持久卷上目录库的绝对路径，并使用环境已有的 WSGI 服务、HTTPS 和访问控制。以 Linux 上的 [Gunicorn](https://gunicorn.org/run/) 为例，从本目录启动：

```sh
gunicorn --bind 0.0.0.0:8080 'service:configured_application()'
```

导入进程和读取服务可以打开同一文件；部署多个读取实例时可按版本分发各自的完整目录库。

## 导入约定

每行是一个歌词来源记录。下面是自编的示例数据。真实数据保留来源及许可范围，作品 ID 由已核对的数据提供方分配，并在后续导入复用。同名作品可以使用不同作品 ID。

```json
{"language":"ja","provider":"demo","source_id":"demo-lyrics","source_url":"https://example.com/lyrics","lyrics":"青いポストに手紙を入れる\n月のボタンをそっと押した\n遠い灯台が三度まばたく\n折り紙の船が朝を運ぶ","work":{"id":"demo-work","title":"試験曲","artist":"参考アーティスト","release":"試験シングル","sources":{"title":"https://example.com/release","artist":"https://example.com/release","release":"https://example.com/release"}}}
```

- `work.title` 是用于识别的标准名称；`work.artist` 和 `work.release` 可在获得可核实资料后补齐。`work.sources` 为各字段提供在线依据。已有来源的字段收到冲突值时整批回滚，便于人工核对。
- 相同的 `provider` 和 `source_id` 可重复导入。歌词修订会替换该记录的旧索引。来源与作品的映射发生冲突时整批回滚。
- `stats` 和 `GET /healthz` 返回作品数、字段都具备来源的作品数和歌词记录数。曲库规模按作品 ID 计算。

## ASR 调用

`POST /v1/identify` 接受 JSON `{"segments":["日语转写第一段","第二段"]}`。发送真实转写分段，保留短句和长句各自的边界。相同段落去重，先用四字符索引召回，再按多段相似证据排序，按作品合并多个版本。

一段 SRT 内有多首歌时，可发送 `timed_segments`，每项包含 `start`、`end` 和 `text`，时间是相对片段开头的秒数。接口在滑动窗口内检索，`matches` 按出现顺序返回有重复歌词证据的作品及大致区间，同时返回各自的正式署名、发行与歌词来源。

| 状态 | 含义 |
| --- | --- |
| `confirmed` | 有歌词匹配，歌名、署名和发行字段均有独立可核对的来源。 |
| `work_identified` | 匹配到作品，尚缺至少一项字段来源。无来源的歌手或发行字段返回空值。 |
| `needs_review` | 独立歌词证据不足，或多个作品得分过近。 |

返回包含候选作品或其参考来源，以及通过匹配的 ASR 段数。曲库不可读时返回 HTTP 503。识别服务不保存查询正文，也不触发 ASR、Biliup 或网页 GPT。

调用方可传入 `"include_web_handoff": true`。遇到 `needs_review` 且有实际 ASR 正文时，响应附带 `handoff.action=search_web` 和 `handoff.prompt`。调用方可把提示词交给现有联网搜歌流程，用原始片段查找库外歌曲，并核对正式曲名、演唱署名和发行出处。核实后用导入命令补曲库，保留出处。

生产验收使用未参与规则调整的跨时间线真实转写，先固定测试输入及曲库版本，再用定稿歌单逐一对照。分母保留全部合格样本及拒识项，另报曲库覆盖、原唱或发行署名正确率和缺曲误收率。

`evaluate.py --db catalogue.sqlite3` 从标准输入读取 JSON 对象，其中 `cases` 是评测数组。每项填入唯一的 `id`、原始 ASR `segments` 和来自归档的 `expected`（`id`、`title`、`artist`，有依据时补 `release`）。故意缺曲的对照项可将 `expected` 设为 `null`。报告分别给出全部曲目样本的作品命中、标准曲名及署名命中、发行字段齐全的命中，以及缺曲对照的误收。省略 `--db` 时，可在同一输入对象内提交 `references` 数组，在内存中导入并评测。

## 验证

Culua 覆盖检查使用固定的线上去重清单作为分母，优先检查已有 ASR 归档的条目，再查其他作品。在线查询命中同名同署名且返回日语歌词正文时记为 `japanese_lyric_found`。未命中、署名不符、缺少歌手，以及暂未查询都单独保留。审计数据库只记录结果、参考 ID 和时间。它与实际检索曲库独立，线上取到歌词不等于已完成入库、权威元数据核验或 ASR 识别验收。

```powershell
python -B audit_coverage.py --library culua --inventory data/coverage-inventory-20261206T101038Z.json --asr-evidence data/culua-asr-archive-evidence-20261206.json --db data/culua-coverage.sqlite3
```

命令按清单版本逐项保存结果。用原参数继续，可从检查点续跑；追加 `--report-only` 只读回已有结果。

曲目资料以核对后的归档和定稿歌单逐步补齐。保存作品与已有 ASR、正式发行资料的对应关系。GPT 可以根据转写找候选和协助核对，最终记录保留可复查的出处。

`replay_archive.py --evidence <已核对的对应清单> --run-root <ASR 运行根目录> --songlists <定稿歌单目录>` 检查清单中的原始 SRT 是否可回放。追加 `--db <已建立的歌词库>` 后，用原有 SRT 字幕段提交检索，再用对应的定稿歌单判分。报告保留未能读取的归档项和具体原因，SRT 正文只在运行内存中使用。归档检查里的可回放数量用于衡量验收样本的可用性。

LRCLIB 用于验证能否取到参考歌词。它的线上搜索按曲名、艺人及专辑查询，返回的日语歌词可用于自建索引的匹配测试。正式评测使用实际 ASR 输入和独立的发行资料核验演唱署名，逐条保留搜索候选与依据。

```powershell
python -B -m unittest -v
```

## 本地 LRCLIB 快照整理

`data/` 保存本地数据，Git 只跟踪程序与文档。用 `snapshot_audit.py` 对照已核对的真实歌词回执，再用 `reduce_snapshot.py --probe` 检查已知曲目。完整裁减指定同目录的替换文件，进度写入其 `prune_checkpoint`，同参数可续跑。带时间轴歌词与纯歌词经规范化比较后相同的，保留纯歌词和原有 YAML；正文有差异时都保留。

替换文件完成初次检查后，用 `prune_confirmed_chinese.py --sample` 核验本地的真实正反例，再对替换文件使用 `--apply` 排除高置信的中文歌词并回收空间。歌词含假名或韩文、有已核对日语 ASR 或语言仍有歧义的记录继续保留。纯器乐与确实无歌词的记录在第一次裁减时排除。验收统计 SQLite 曲目行、歌词行与文件字节数。曲目行可能含同一作品的不同版本。

用 `audit_local_coverage.py --snapshot <SQLite> --inventory <固定歌单快照> --aliases <已核对的别名回执> --output <覆盖报告>` 对两个全库逐首核对。报告只在身份匹配且能读到日语歌词时计数。缺字段、仅曲名可对上、无可验证日语正文，以及相同归一化标题与署名对应多个清单条目的情况分别列出。报告用于计算本地参考歌词可用性；正式发行署名与 ASR 识别准确率单独验收。只有 YAML 歌词时，使用 PyYAML 读取歌词正文。

`replay_snapshot_coverage.py` 读取本地覆盖报告、快照、归档 ASR 和定稿歌单。它在内存里为已验证的歌词建临时检索索引，先用原始 ASR 查询，再按定稿逐段判分。报告分别统计参考歌词存在及缺失时的命中、拒识和误认。这个回放用于评估作品识别，不能独立证明原唱或发行署名。

`audit_published_asr.py` 用视频 ID 和完整起止秒数，将 `published_prompts/` 的 ASR 转写和定稿歌单关联。已有 SRT 回放的片段、同一片段出现多种转写、定稿冲突和作品映射歧义均单独计数。回执存源文件相对路径、分段和转写摘要。用 `replay_snapshot_coverage.py --published-evidence <回执> --prompts <归档目录>` 可回读转写、核验摘要并单独判分。这个入口使用提示词内已经截断的转写和空白分隔的片段，原始 SRT 回放结果单独保留。

```powershell
python -B -X utf8 audit_published_asr.py --inventory <固定歌单快照> --previous <已有SRT回执> --prompts ../published_prompts --songlists ../songlists --output <发布提示词ASR回执>
```

有已核对的跨歌单曲名或署名时，可为归档审计加上 `--coverage <覆盖报告>` 和 `--credits <署名回执>`。作品必须能从完整标题和署名唯一回到小库作品及同一条歌词引用，别名对应的歌词 ID 随回执记录。

`compare_ordered_matches.py` 使用同一批歌词和 ASR 样本，把连续、按顺序命中的歌词片段作为额外的核对证据。报告与基线逐段对照，分别统计有参考歌词和没有参考歌词时的正确命中、误认和拒识。该实验没有切换检索服务的默认匹配规则。

基线来自发布提示词时，实验使用同一份 `--published-evidence`、`--prompts` 和 `--credits`。可加 `--approximate`，使用 RapidFuzz 对 ASR 与歌词中的短句做近似对齐，检查按顺序命中的多个独立片段。实验结果另报两种方法共同命中及补查的误认。

用 `review_same_title.py` 复核同曲名、不同署名的样本。只有经发行商或作者来源核对的对应关系才进别名回执。`replay_snapshot_coverage.py --credits <署名回执>` 会核对清单 ID、本地歌词记录 ID、曲名和署名。通过后给该记录附上官方出处；有已核正式发行出处时再补发行字段。

`compare_lyric_versions.py` 用相同的归档样本对照每首作品一份参考歌词与多份正文版本。额外版本需要和原记录的曲名、署名一致，并与已有歌词有足够正文重合；纯格式差异不会重复建索引。只有另附发行出处、且已确认是同一歌手异名的回执，才用于合并跨歌单作品。角色名、合作歌手、翻唱和不同录音的署名单独保留。

`calibrate_asr_confidence.py` 需要 scikit-learn。它用作品 ID 的固定哈希把归档样本分为训练、阈值校准和验收三组，同一作品的回放只进入一组。报告分别给出确认率、确认后的准确率和覆盖全部样本的正确率。事后核实的标题和署名异名进入别名回执，原验收分数保留，后续另用未参与核对的新样本验收。

`replay_new_archives.py` 验证尚未进入历史评测的时间线。每次用 `--archive <运行目录> <定稿歌单>` 指定一组归档，可重复传入。程序按来源视频 ID、EDL 起止时间和事件编号对应原始 SRT。检索只读取 ASR，判分使用定稿里的曲名和歌手。报告包含因无法唯一对应而排除的行数、精确署名参考是否存在、原始判定与有序判定的逐段结果，以及历史评测未出现相同规范化曲名的子集。既有报告按本次输入的版本留存，事后核实的对应关系以新回执补充。

```powershell
python -B -X utf8 replay_new_archives.py --snapshot <SQLite> --coverage <覆盖报告> --previous <历史ASR对应清单> --credits <已核对回执> --output <新回放报告> --archive <运行目录> <定稿歌单>
```

已有覆盖报告和新增的经核验别名回执时，可给 `audit_local_coverage.py` 加上 `--baseline <原覆盖报告> --baseline-aliases <原别名回执> --aliases <更新后的别名回执>`。程序按新增的 LRCLIB 记录 ID 读取并核验日语歌词，逐项补齐原覆盖报告中的未命中项。原清单 ID 和分母继续用于统计。输出包含原报告、别名回执的 SHA-256，以及变更前后状态。较早的报告没有别名回执摘要，使用当时保留的回执作为输入。

`search_snapshot_asr.py` 批量检查已有目录未覆盖的歌曲能否从本地快照直接找到。快照内的 `tracks_fts` 只索引曲名、歌手和专辑。该工具按原始 SRT 提取歌词片段，对现有 SQLite 做一次只读歌词遍历，给整批 ASR 同时找候选，随后用连续且有序的歌词片段排序。定稿只在最后对照曲名和歌手。报告分别列出前 1、3、10 位命中，以及原目录有无精确参考的结果。快照来源的艺人和专辑作为候选证据，官方字段须有已核对的出处。

```powershell
python -B -X utf8 search_snapshot_asr.py --snapshot <SQLite> --replay <已核验的回放报告> --credits <同版本署名回执> --run-root <ASR运行目录> --output <候选报告>
```

两个歌单的条目指向同一条已核对的歌词记录时，检索索引为这条歌词保留一个作品 ID，并保留两个歌单中的曲名与署名用于判分。只给出处已核对且指向该条歌词记录的作品附上发行资料。回执可提供 `officialTitle` 或 `officialArtist` 作为正式展示字段。仅凭同名曲不会共用作品 ID；同名的不同歌手录音继续各自参与检索。

`audit_artist_aliases.py` 使用艺人或发行方已证实的跨语言署名补齐歌词来源。输入清单的 `artists` 每项包含 `name`、`aliases` 和 `source`。程序通过快照现有的歌手字段索引查已核实的署名，只接受原歌单里的同名曲目和可读的日语歌词。多条候选的歌词内容明显冲突时，保留原缺口。输出作为新增的别名回执，可交给覆盖审计的增量入口。艺人资料只确认证据覆盖到的歌手署名，正式曲名与发行盘仍需对应的发行资料。

```powershell
python -B -X utf8 audit_artist_aliases.py --snapshot <SQLite> --baseline <原覆盖报告> --review <原别名回执> --profiles <已核实的艺人资料> --output <新别名回执>
```

`audit_release_metadata.py` 用指定的 iTunes 专辑 ID 获取日、美两地的歌曲发行资料。只有两地返回同一录音 ID、专辑 ID、演唱者 ID、碟轨位置和时长时才使用两种曲名。本地歌词须对上这组曲名、歌手、发行盘及录音时长。对已有歌词的条目，只有当前引用的歌词记录本身通过核对才补正式发行资料。报告记录缺失、歧义和新增的来源链接。

```powershell
python -B -X utf8 audit_release_metadata.py --snapshot <SQLite> --baseline <原覆盖报告> --review <原别名回执> --album <iTunes专辑ID> --output <新版回执>
```

可重复传入 `--album`。生成回执后，通过覆盖审计的增量入口统计新增歌词覆盖。

`discover_release_albums.py --artist <署名> --output <发行清单>` 可按明确的艺人署名核对日本区发行 ID。可重复传 `--artist`，并使用 `--exclude-manifest` 排除已经处理的专辑；输出可供发行核对脚本的 `--manifest` 参数复用。

搜索返回同名艺人时，可用 `--approved-artists <已核对的艺人页清单>` 指定艺人。JSON 的 `artists` 每项填写 `artistName`、`artistId` 和 Apple Music 艺人页 `source`，需要时附上已经核对的 `storeNames`。程序回读艺人 ID 和站内署名后才收录发行候选。

运行 `audit_release_metadata.py` 时可同时提供 `--archive-credits <已有回放署名回执>` 和 `--archive-output <新回放署名回执>`。新回执合并当次已校验的发行资料，保留已核实的发行出处及归档署名。

`audit_karent_releases.py` 可按 KARENT 的曲目页核对正式发行及客演署名。输入发行 ID 或艺人 ID，程序将固定歌单的完整曲名和署名与发行方曲目对应，再从同一艺人署名下找与发行方正文一致的本地歌词。这样可找到使用罗马字标题的歌词记录。回执保存出处、曲序、正文摘要和本地引用 ID。多个歌单署名只有经过同一首正式曲目的核对，才可共用引用。页面解析使用 Beautiful Soup。

`--include-older` 沿艺人页的发行目录翻页，`--exclude-review` 跳过已有回执里的专辑。`--producer-aliases` 接受含 `name`、`aliases` 和 `source` 的已核对艺人资料。收录别名时仍逐首核验发行及歌词。

发行页只有曲目和署名时，可用 `--allow-release-only` 核对同一发行盘内曲名与署名均相符的本地日语歌词。回执标出这类依据，能逐首核对发行方歌词正文的记录优先。

批量核对已选的专辑清单时，可传 `--manifest <专辑清单.json>`，读取 `albums` 中的 `collectionId`。报告记录清单摘要、两地曲表读齐的专辑数和实际配对的录音数。归档回放另保存正常检索入口实际返回的结果及出处，用 `endpoint_results` 查看同时返回曲名、歌手和发行资料的样本。归档定稿用于核对作品身份，发行字段以随响应返回的来源复核。

归档旧署名可写入对应歌词记录回执的 `archiveArtistAliases`，每一项提供 `artist` 和 `source`。这个关联只应用于已核对的该首曲和该条歌词记录，正式返回仍使用已核实的展示署名。

发售资料只在日本区可核对时，可用 `--japanese-only`。按日本区发布的歌名、歌手、发行盘和时长对照本地记录。歌词语言判定读取歌词正文，YAML 标题或标签里的假名不计作歌词证据。

已选参考歌词和发行资料来自同一首歌的不同记录时，可用 `--allow-equivalent-lyrics` 核对。两条记录须对上发行方署名和曲名，日语歌词正文也须高度一致。用于核对发行的记录另存为 `releaseEvidenceReferenceId`，继续使用原来已验证的歌词引用。若多个发行盘都符合，保留为待复核。

置信度对比可在 `calibrate_asr_confidence.py` 附加 `--compare-kana`。两组使用同一候选和同一按作品划分的数据，第二组额外检查正文中已有的假名及其顺序。假名通道忽略汉字，不推定汉字读音。阈值由校准组取得，报告分别记录留出组的确认数量、正确数量和拒识数量。

请求带上 `include_web_handoff: true` 时，歌词证据不足的结果可以携带至多三个本地候选及歌词来源。作品已匹配但缺少正式署名或发行资料时，交接提示词会保留已匹配的作品和待核字段。候选只供复核，自动确认所需的证据保持原门槛。归档报告另外统计拒识样本的正确作品是否出现在这些候选中。

完整归档回放可追加 `--include-review-candidates`。报告为拒识片段单独统计有候选、定稿作品在候选中，以及定稿作品排第一的数量。自动确认与候选覆盖分别计算。

`audit_catalogue_annotations.py` 核对曲名和署名尾部的点歌或演唱备注，例如 `※JOYSOUND`、`（練習）` 和 `（少し）`。去掉已知备注后，以完整曲名和署名匹配已有覆盖记录，只有唯一的参考歌词通过回读才关联。覆盖报告保留原曲目 ID、曲名、署名、分母及逐条来源。ASR 回放中的 `expected_work` 记录原歌单作品 ID，`expected_index_work` 记录通过参考歌词核实后对应的索引作品 ID。

```powershell
python -B -X utf8 audit_catalogue_annotations.py --snapshot <SQLite> --baseline <已有覆盖报告> --output <附备注关联的覆盖报告>
```

已经用发行页逐首核对的作品可用 `--reviewed-links <回执 JSON>` 应用。数组中的每条回执包含 `target`、`reference`、`creditSource` 和 `releaseSource`。两边记录原目录名、条目 ID、曲名和署名，且参考一侧必须记录已核对的 `track_id`。更换已有歌词来源时，目标一侧也需记录原 `track_id`。报告分别计数新增覆盖和更换来源，保留原歌单字段以及核对依据。翻唱发行的署名和专辑可记录在证据中，索引使用经核对的参考版本。

回放可加 `--include-reviewed-variants`。同一作品原先核对过的翻唱歌词如果与正式版本高度一致且仍有可检索差异，可按同一作品 ID 加入索引。正式曲名、署名和发行仍取已核对的主版本，命中的歌词来源随结果返回。

若发行方确认同一作品发行了精简版本，可用 `audit_public_lyric_match.py` 将候选引用与公开歌词页对照。只输出曲目信息、正文摘要和重合率。逐首回执的 `verified_variant` 可记录通过核验的版本 ID、双方正文摘要和来源。建索引时会重新核对本地正文摘要及与原版的重合度。

`replay_new_archives.py --compare-timed` 根据定稿与 EDL 对照审计单曲和同段串烧。串烧检索使用完整 SRT，定稿边界只用于归档归属与判分。

`review_daily_setlist.py` 可为缺署名条目生成逐首回执。清单填写已核对的专场视频 ID、完整标题、艺人、艺人出处和发行页曲目。程序检查歌单详情中的全部演唱是否能按原曲名和秒数回到这个专场，并确认只有一条已验证的歌词引用。生成的回执附上源歌单和演唱秒数。同名条目如果还包含这个专场之外的演唱，保留原状态。

```powershell
python -B -X utf8 review_daily_setlist.py --coverage <已有覆盖报告> --manifest <专场及正式发行清单> --output <逐首回执>
```
