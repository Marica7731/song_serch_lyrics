# Codex 常规歌单整理流程

## 2026-10-17 当前 ASR 生产模型

- 当前生产模型固定为 `whisper_transformers:ja_760m`，revision `00daeaf3b79a85c5c52474147cc80b4370deae7f`。DOpus「全文件夹识别」、评论预检生成的定向命令及文件夹/文件/父文件夹转写入口均显式指定该模型；Windows 使用已安装的 CUDA 环境，Mac 使用已安装的 MPS 环境和本地权重。
- 模型或运行环境缺失、revision 不匹配时应明确报错，不得回退到 Whisper Small、Whisper Medium、Cohere、MOSS 或 large-v3。模型变更需更新主按钮、辅助入口、配置、回归测试和本文档。
- 质量启发式只给转写加标记，不把已有带时间戳正文重新投递。只有真正缺失、没有可用时间戳正文或明确推理失败时才进入受限补跑。

## 2026-07-29 音频优先与联网核验流程

- `全文件夹识别` 固定使用 `--asr-mode all --asr-source audio_first --asr-audio-format wav`：先核对原始评论 JSON 与 ALE/EDL，再从 ALE `Source File Path` 按全部有效 EDL 事件一次性批量生成外部 WAV，随后逐视频自动完成全量 ASR。
- `评论优先识别` 固定使用 `--asr-mode needs_asr --asr-source audio_first`：采用同一批量音频链路，但只生成并识别评论未覆盖、评论时间戳错误/冲突，以及“缺歌手且联网确认存在同名歧义”的事件。缺歌手但同名无歧义时只联网补全歌手，不切 WAV。
- 两个入口都不等待 DaVinci 视频切片，不在 `E:\clip\a` 生成 MKV/MP4 中间产物；默认工作区为 `E:\clip\_asr_work\a`。
- 音频优先入口把 ALE/EDL 已切好的 WAV 视为最终 ASR 输入，默认关闭 Demucs/htdemucs 人声分离，并将 GPU 队列默认限制为 2 个 worker；对同一批短切片再次分离没有收益，反而会把首轮 ASR 拖慢。若确实需要分离，应在代码中显式增加 opt-in，而不是让全量按钮隐式执行。
- `全文件评论获取` 仍是只获取评论/简介的轻量入口，不隐式启动 ASR。
- 两个入口都会保留 `youtube_comment_raw\<VIDEO_ID>.info.json`，并生成 `comment_audit\manifest.json`、`comment_audit\comment_raw_vs_parser.md` 与逐视频 `*.raw_vs_parser.json`，把原文、代码解析候选、选中候选、ALE/EDL 事件和逐段判定并排保存。
- 原始 JSON 中的 YouTube `macroMarkersListItemRenderer` 章节与普通评论、简介并列解析；章节里已有完整时间戳歌单时不得漏掉后再白跑 ASR。
- 每一条 `use_comment` 都必须写入 `GPT评论候选歌名歌手联网核验.md` 和 `comment_audit\comment_identity_review_template.json`。核验可使用音乐平台、视频投稿、歌词库及可信曲目/歌切档案等具有合理置信度的网站，不强求官网或固定来源数量；结果模板只回填规范歌名与歌手，不回填 URL、查询记录或证据说明。
- 评论缺歌手/术力口音源时会先生成 `GPT歌单归属核对_无歌手同名歧义.md` 和 `comment_audit\comment_title_reviews_template.json`。核对完成后保存结果为根目录 `comment_title_reviews.json` 并继续；`ambiguous=false` 回填补全后的歌手，`ambiguous=true` 列出至少两个不同歌手的同名候选。若仍无法区分，可显式写 `ambiguous=false, needs_asr=true`，只把该事件投入定向 ASR。尚未核对的 title-review 事件会单独跳过并继续留在提示词中，不再让其他已有 `needs_asr` 决定的事件停在 WAV 物化之前，也绝不把全部缺歌手项目无条件投入 ASR。
- `py -3.11 scripts\query_itunes_title_matches.py "歌名1" "歌名2"` 可列出 Apple Music 中标题完全匹配的候选和直达 URL，供同名核对使用；它只提供候选，不会把翻唱自动误判成另一首作品，也不会自动写 `comment_title_reviews.json`。
- 外部 WAV 工作区以本轮事件、源路径、源文件大小/mtime、时间码和输出格式生成任务指纹。指纹一致且 WAV 完整时续跑；不属于本轮或指纹不一致的旧切片目录只移入 Windows 回收站，不永久删除。批次清理同时覆盖本工具旧版生成的 `audio_timeline*_gaps_*`、`asr_results_*_YYYYMMDD`、`retry_*_YYYYMMDD` 工作根，但必须同时满足严格目录名、工具生成结构、完整扫描和“不含本轮视频 ID”四项门禁；未知或归属无法确认的目录保留，并写入 `workspace_batch_prune.json`。评论 raw、审计 JSON 和日志不作为临时切片清理。
- 历史记录：2026-10-15 曾将默认 ASR 设为 MOSS Q4Mix-v2；该默认已于 2026-10-17 由上面的当前生产模型取代。旧权重和旧基准只用于历史比较，不是当前入口的回退目标。
- `openai_whisper` 仅在独立评测命令明确指定时运行。低质量切片保留质量标记并进入歌词联网核验；不能仅凭质量启发式自动重新识别，也不能把速度指标当成最终歌名确认。
- 续跑只把真正缺失 SRT、没有可用时间戳正文或明确推理失败的项目列为补跑项。已有带时间戳正文的项目即使有重复、异语噪声或低日文比例标记，也保留原结果并继续搜歌流程；不得因质量标签循环投递。只有真实超时按当前模型的有界预算重试同一首一次。
- 全流程必须连续推进：评论/章节联网核验与存疑 ASR 可并行，单条失败只进入未确认队列，不能阻塞其余歌单；每阶段都要报告绝对开始时间、完成数/总数和剩余异常，不能等待用户再次发命令才进入下一阶段。
- 歌单合并必须复用历史正确的“重复 `文件名：歌单_[日期][视频ID]_VTuber.md` + 完整逐视频正文”格式，并以 biliup 实际导入解析器验证 section 数和命名行总数。
- Windows 是唯一允许保留远端任务文件的端点。Mac 协作端的 WAV、SRT、prompt、日志、manifest 和临时目录限制在单次任务目录；结果回传 Windows 后删除该精确目录并二次探测。Windows 发起远端任务时必须使用 `wsl.exe --exec ssh` 和 WSL `~/.ssh/config`。2026-10-15 同一 Q4Mix-v2 权重、四首完整歌曲实测 Windows WSL2 CPU 为 1.45 倍实时、Mac M5 Metal 为 5.07 倍实时；分配吞吐按模型名隔离，旧 small 模型速度记录不适用于新权重。任务完成后需验证远端清理。

### 联网核验与输出约定（2026-08-12）

“未确认”不能表示第一轮搜索没有直接命中。评论候选、ASR 和其他 GPT 答案都只是候选输入；模型应把候选歌名/歌手、连续 ASR 歌词、日文原题/假名/罗马字变体组合搜索，并在短歌名、缺歌手或混合语言时检查同名歌曲与音源。可使用任何具有合理置信度的网站，不要求官网或固定来源数量。

网页结果只用于内部判断。最终输出不包含 URL、来源名、建议搜索片段、查询记录、证据表或核验散文；只有相关搜索后仍无合理候选，或同名候选与 ASR/评论冲突且无法区分时，才在三段歌单的同一编号位置统一写 `未确定`。最终格式继续执行日文原标题、术力口 `P主 feat.音源`（无空格）和时间戳不附歌曲来源尾注。

## 功能说明

这个流程用于把直播切片目录整理成每个视频一份完整歌单文件。目标是优先利用 YouTube 评论区、简介或已存在时间戳歌单，只有缺歌单或缺片段时才跑本地 ASR 和搜歌。

常规生产根目录保留最终歌单，以及用户明确要求长期保留的评论训练证据：

```text
歌单_[YYYY-MM-DD][VIDEO_ID]_VTUBER.md
youtube_comment_raw\<VIDEO_ID>.info.json
comment_audit\manifest.json
comment_audit\comment_raw_vs_parser.md
comment_audit\<VIDEO_ID>.raw_vs_parser.json
```

过程 prompt、ASR 结果和截图清单只作为中间证据保留在对应视频目录的 `_lyrics_compare/`、`_single_song_compare/` 或外部 `_asr_work`；评论 raw 与 parser 审计是可复用训练证据，不属于应清理的临时 prompt。

## 评论 raw 与代码结果审计

每次 `全文件夹识别` 或 `全文件评论获取` 都会刷新以下稳定路径：

- `youtube_comment_raw\<VIDEO_ID>.info.json`：抓取到的完整原始缓存，包含顶层评论、楼中楼响应、简介和原始 YouTube 数据。
- `comment_audit\<VIDEO_ID>.raw_vs_parser.json`：该视频的训练样本。字段包括 raw JSON 路径、SHA-256、解析器实际读取的每段原文、每段原文的全部 parser 输出、最终选中候选、ALE/EDL 事件、ALE `Source File Path`、逐段 `use_comment/needs_title_review/needs_asr` 判定、`reason_code`、独立证据和额外候选。
- `comment_audit\manifest.json`：本轮全部视频的机器可读索引，带 `schema_version=1`、Timeline ALE/EDL 路径和逐视频产物路径。
- `comment_audit\comment_raw_vs_parser.md`：人工查看版；每段 raw 原文下面紧跟代码解析结果，再列最终选择及 ALE/EDL 逐段对齐。

审计文件不是最终歌名结论。parser 输出与评论候选仍可能错误；它们的用途是让代码优化前后可以对同一 raw、同一 EDL 事件做可重复比较。需要改解析规则时，应先把失败样本加入测试，再修改 parser，最后比较 `*.raw_vs_parser.json` 的字段变化。

只抓评论、不跑 ASR：

```powershell
python -m app.cli comment-songlist-mini E:\clip\a
```

全量音频 ASR：

```powershell
python -m app.cli full-folder-identify E:\clip\a `
  --asr-mode all `
  --asr-source audio_first `
  --asr-audio-format wav `
  --asr-work-root E:\clip\_asr_work\a `
  --device auto `
  --models whisper_transformers:ja_760m `
  --primary-model whisper_transformers.ja_760m `
  --parallel-transcribe-workers 2
```

无显式模型参数时使用 `config.yaml` 中配置的 `whisper_transformers:ja_760m`。生产入口显式传入该模型，避免配置漂移；其他候选只可在独立评测命令中明确指定。`--parallel-transcribe-workers` 可以显式覆盖默认并发。

若不显式指定目录，评论 raw 默认写入 `<root>\youtube_comment_raw`，审计结果默认写入 `<root>\comment_audit`，WAV 默认写入 `<root parent>\_asr_work\<root name>`。

## 最少输入

以后走 Codex 常规链路时，最少给这些信息：

```text
视频父目录: E:\clip\a
EDL:
- D:\Download\Timeline 36.edl: 剩余视频
- D:\Download\Timeline 37.edl: 緋那ちび
备注: 目录名形如 [日期][YouTube_ID]VTuber标题
```

如果 EDL 对应关系不是文件名能看出来的，需要补一句人工映射，例如“Timeline 37 是绯那，Timeline 36 是剩下所有”。

如果根目录里有多个 ALE/EDL，优先把同一条时间线导出成同名文件，例如 `Timeline 42.ale` + `Timeline 42.edl`、`Timeline 43.ale` + `Timeline 43.edl`。评论区预检工具会自动按 stem 配对，不会把不同时间线混在一起。

如果某个新增视频文件夹没有给对应 EDL 或明确时间戳文件，不要为了补齐而直接跑整个文件夹识别。先把该视频标为阻塞，并向用户索要对应的 EDL/时间戳文件；拿到时间后再只处理无法由评论、简介或已有候选覆盖的片段。

## Codex 优先链路

1. 枚举父目录下一级视频文件夹，从目录名解析 `YYYY-MM-DD`、`YouTube_ID`、VTuber 名。
2. 解析 EDL：每条事件读取 `event_no, src_in, src_out, rec_in, rec_out`；本链路最终歌单时间戳统一使用 `src_in/src_out`，也就是原视频内部时间。匹配评论时保留 EDL 帧位并读取 ALE `FPS` 做精确偏差计算，仅在最终 Markdown 展示时降到秒。ALE 数据行数与 EDL 事件数不一致时立即报错，禁止按位置静默错配。`rec_in/rec_out` 只用于定位剪辑工程 Timeline 全局位置，不进入最终歌单索引。
3. 不需要等待本地渲染完成才抓候选歌单。只要 ALE/EDL 能解析出 YouTube ID，就先用普通 YouTube 网页请求读取网页内嵌简介，并用 `youtubei/v1/next` 拉评论和楼中楼；同时把原始结果缓存到根目录 `youtube_comment_raw\<VIDEO_ID>.info.json`。后续判断必须对照这个原始 JSON 和 EDL 时间，不允许只相信预检输出摘要。
   缓存文件存在不代表评论已抓取：空白/损坏 JSON 必须重抓并把失败写进 `fetch_error`，不能静默当作“没有评论候选”。首轮预检后，若评论候选未覆盖 EDL 或抓取失败，立即并行运行 `scripts/fetch_comments_firefox_cookies.py --all-missing --raw-dir <root>\youtube_comment_raw --precheck <root>\comment_audit\precheck_latest.json`；随后重跑预检并确认 raw JSON、逐视频审计与最终 GPT 输入来自同一批更新后的缓存。不要等 ASR 完成才补评论抓取。
4. 评论或简介只作为候选来源。最终仍要按项目 prompt 规则联网二次核验：修正错字、艺名大小写、原曲作者、VOCALOID/UTAU/CeVIO 原始音源，不把翻唱者、直播主、链接或评论作者写进歌手栏。
5. 评论候选解析会先做本地低风险清洗：兼容全角数字/冒号、同一行多个时间戳、`开始；结束 歌名 / 歌手` 这类全角分号起止范围、时间戳与曲目分成两行、多种分隔符 `/／|｜￤∣丨`、开闭幕章节过滤、数字/小数歌名保护和 `DISH//` 这类正式斜杠保护。范围中的第二个时间只作为结束时间，不能被拆成下一首歌的开始时间。
6. 有候选歌单时，先按“单条评论/简介”分别解析候选，不把多个人写的时间轴混合成一份歌单；再逐条对照原始 JSON 与 EDL `src_in/src_out`。`use_comment` 只代表时间对齐且字段看起来完整，可用于跳过 ASR；它不代表歌名歌手正确，也不能直接进入最终歌单。
7. 评论完整覆盖且歌手/音源字段齐全时，评论优先链路可以不跑 ASR；全量入口才跑全部 ASR。两条链路最终都逐首联网规范化歌名、歌手和术力口音源，但不要求返回来源。评论未覆盖或时间对不上时只把对应事件加入 ASR 队列；缺歌手/缺术力口音源时先进入联网同名核对，只有确有同名歧义才加入 ASR。网络上没有其他同名歌曲时不标存疑，直接补全歌手。
8. 评论解析会清理低风险艺名噪声，例如尾部 `さん/様`、歌名前的 `【うろ覚え】`、`09≫` 这类曲序号、artist 字段里的 `原キー` 或前置作品名。`原キー`、`うろ覚え`、`途中まで` 这类元信息不能当作歌手齐全；先进入同名核对，不能靠可信来源唯一确定时才把对应切片加入 ASR。
9. 没有候选歌单或候选明显是推荐视频/章节/脏数据时，对相关视频文件夹跑本地转写提示词。
10. 候选歌单只是缺少少量 EDL 片段时，只对缺口事件对应的事件做识别，不跑整个文件夹；对齐结果要保留缺口事件号、时间段和文件名。评论优先按钮会直接用 ALE `Source File Path` 与 EDL `src_in/src_out` 在外部 ASR 工作区生成 16kHz 单声道 WAV，然后立即跑 ASR，不等待达芬奇渲染视频切片。只有显式选择 `--asr-source rendered_video` 时才回到视频等待路径。
11. ASR 子任务失败或超时后即使写了 fallback prompt，也不能把该切片当作完成；根目录预检 MD 必须保留 `未完成-` 前缀和标题里的 `ASR未完成`，直到该切片产生可用 SRT 或被人工确认忽略。
12. 评论区条目无论是否时间对齐，都只是候选。联网规范化后的修正可写入根目录 `comment_event_overrides.json`，按 `video_id -> EDL event_number` 记录 `title`、`artist`；`evidence` 仅作为可选内部审计字段，不再是生成歌单的强制项。不要直接手改最终 Markdown 来绕过 ALE/EDL 对齐和三段一致性校验。
   不同事件批次可以并行核对；冲突项回到待处理队列，不阻塞其他视频。
13. 最终根目录只保留每个视频一个 `歌单_*.md` 和必要时一个 `网页版GPT评论预检大提示词.md` / `网页版GPT大搜歌提示词.md`。不要再把大量 `Codex搜歌任务_*.md`、`网页搜歌提示词_*.txt` 长期散落在根目录；需要网页版 GPT 大上下文时合成一个大提示词文件。
14. 最终歌单与两段时间戳索引都不写作品、动画、电影、游戏、角色或版本“歌曲来源”尾注。术力口/UTAU/CeVIO 原曲的歌手栏必须统一为 `P主 feat.音源`，`feat.` 后不留空格；翻唱者不能替代原曲作者和原始音源。
15. 全文件夹识别的生产 DOpus 命令（包括 CUDA teardown 后续跑）必须启用 `--biliup-title-v3`。启动时从 ALE/EDL 确认视频 ID、日期，并经本机 Biliup MCP 对每个来源解析实际模板路由和完整命名上下文；批量查询失败时逐视频重试。稿件页面是否打开、当前稿件是否存在、稿件分 P 数是否已知，都不能改变 V3 输入来源集合或导致标题项缺失。缺少模板上下文时先修复实际来源路由（合集来源按合集模板；无合集来源走配置的通用推荐模板），不得将来源归入缺项列表后继续发布不完整提示词。大搜歌任务保留原有 ASR、评论候选、联网歌词核实和三段 Markdown；同一 Markdown 文件末尾附唯一 V3 JSON。`part_titles` 按已核实 `主歌单` 的 `NN. 歌名 - 歌手` 行一对一原样映射，让 Biliup 能提取歌曲标签；禁止拆分直播标题或凭空补分 P。稿件分 P 数仅用于导入前核对，不得阻止完整歌单与 V3 JSON 的生成。隔离测试可额外传 `--no-publish-github`，避免归档测试产物。

ASR + 独立分控对话识别的分组粒度、长尾处理和实测效率结论见 [codex_song_identification_prompts.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_song_identification_prompts.md)。后续会被 `E:\clip\a` 清理掉但值得复用的疑难歌词线索，提交到 [codex_difficult_lyrics.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_difficult_lyrics.md)。

## DOpus 手动链路

DOpus 按钮仍保留给手动或临时场景：

- 少量单曲文件：用 `单曲识别（拖入文件）`，输出 `单曲搜歌提示词.txt`；单曲入口不自动删除 5MB 以下文件。
- 明确要转写一个或多个视频文件夹：用 `批量识别（选中文件夹）`；点击时会删除选中文件夹内 5MB 以下直属视频切片，不生成 `Codex搜歌任务*.md`，并在多文件夹时按每组最多 3 个文件夹、首数尽量均衡生成 `网页版GPT批量识别大提示词_第XX组.md`，同一场不会拆到两个大 MD。
- 只测试评论区/简介时间戳歌单获取：用 `全文件评论获取`；点击后只输出 `评论区时间戳歌单_mini.md` 候选预览，只含主歌单和开始时间索引，不生成 ASR targets、不跑 ASR，也禁止直接作为最终歌单上传。
- 常规大任务优先用 `全文件夹识别`：左键是全量视频 ASR 复核；右键/评论优先先按 ALE/EDL 的视频 ID 抓取并缓存原始评论 JSON，再用 EDL source 时间核对评论候选。评论完整且歌手/音源齐全的切片直接写入预检，不进入 ASR 队列；无确认信源的切片从 ALE/EDL 源文件切成外部 WAV 后立即局部 ASR，不等待达芬奇。缺 ALE/EDL 会报错；音频中间产物默认放在 `E:\clip\_asr_work\a`，不写入 `E:\clip\a`。

本项目维护四类常规 DOpus 入口：`全文件夹识别`、`全文件评论获取`、`批量识别（选中文件夹）`、`单曲识别（拖入文件）`。另有第五个 `.ouc` 模板 `全文件夹识别（评论优先）.ouc`，工具栏显示为 `评论优先识别`，作为全文件夹识别的省算力变体单独维护和校验。旧的当前文件夹、整层父目录、任务合并按钮不再维护；确实需要时直接走 CLI。

Codex 常规链路不默认走 DOpus。只有评论/简介没有歌单、EDL 对齐缺项或用户要单曲兜底时，才调用 CLI 生成临时 prompt。

### DOpus 按钮调用链与额度边界

DOpus 工具栏按钮只负责把当前目录或选择项交给已安装的 UserCommand；实际调用链如下：

```text
Applications.dop 工具栏按钮
  → %APPDATA%\GPSoftware\Directory Opus\UserCommands\*.ouc
  → 仓库根目录 run_*.bat
  → python -m app.cli ...
```

- `全文件评论获取` → `run_comment_songlist_mini.bat` → `comment-songlist-mini` → `youtube_comment_raw + comment_audit`
- `全文件夹识别` → `run_comment_timestamp_precheck.bat` → `full-folder-identify --asr-mode all --asr-source audio_first --asr-audio-format wav`（按 ALE/EDL 全量生成外部 WAV，不等待视频切片）
- `评论优先识别` → `run_comment_timestamp_precheck.bat` → `full-folder-identify --asr-mode needs_asr`（默认 `--asr-source audio_first`，外部 WAV 优先）

这三条链路都不会调用 Codex CLI、ChatGPT API 或消耗 Codex 对话额度。评论获取仍需要能访问 YouTube；ASR 使用本机配置的 Whisper 后端和显卡/CPU；最终歌名联网核验仍由人工或另一个可用的网页模型完成。即使 Codex 没有额度，按钮仍能抓评论、生成预检/mini、运行本地 ASR 和生成网页提示词。

静态验收至少确认：

1. `Applications.dop` 中按钮调用的是 UserCommand 名称，不是过期的内嵌脚本。
2. 仓库 `dopus_user_commands/*.ouc` 与 `%APPDATA%` 已安装版本一致且 XML 可解析。
3. 全量 `.ouc` 固定传入 `--asr-mode all --asr-source audio_first --asr-audio-format wav`；评论优先 `.ouc` 固定传入 `--asr-mode needs_asr --asr-source audio_first`；评论获取 `.ouc` 明确显示 `comment_audit` 证据目录。
4. `.bat` 能从任意当前目录 `pushd "%~dp0"` 回仓库并把 Python 退出码原样返回。唯一例外是已知 CUDA teardown 码 `-1073740791` / `3221226505`：只有独立校验器确认同一批 manifest、全部非空 WAV/SRT、网页提示词与 precheck 一致且完整后，才写出保留原日志的独立 `exit_code=0` 规范化副本并返回 0；任何缺项仍保持失败。
5. `tests/test_cli.py` 的 DOpus 模式测试通过；评论按钮的批处理入口至少对一个真实根目录跑出 `comment-songlist-mini` 成功结果。

以后无需 Codex 参与即可用下面的本地验收命令复查完整调用链。它会解析当前活动 `Applications.dop`、核对已安装 `.ouc` 与仓库模板字节一致、确认 `.ouc` 内的绝对 BAT 路径就是当前仓库、检查模式参数和退出码透传、拒绝显式 Codex/ChatGPT/OpenAI API 调用，并执行从已安装 `.ouc` 实际解析出的 BAT 路径，对真实目录运行 mini 黑盒：

```powershell
py -3.11 scripts\validate_dopus_workflow.py --run-mini-root E:\clip\a --timeout-seconds 180
```

成功标志为 `DOPUS_VALIDATION_OK commands=3 mini=yes`；JSON 中还必须有 `exit_code=0`、视频数、完成数、待核数和评论曲目总数。静态配置校验和 mini 黑盒覆盖 `全文件评论获取`、`全文件夹识别`、`评论优先识别` 三条链，不覆盖 `批量识别（选中文件夹）` 与 `单曲识别（拖入文件）` 两个模板，也不模拟 GUI 鼠标点击；GUI 布局或点击手感仍可由用户在 Directory Opus 中单独验收。

## EDL 与歌单数量不一致

以本地切片数量和 EDL 事件数作为第一校验：

- `全文件夹识别` 要求 `EDL 数量 == 本地切片数量`，评论歌单数量只作为候选质量信号；即使评论候选完整，也会继续跑 ASR，最终由评论时间戳、ASR、直接查看原视频画面或截图多模态复核，以及官方/可信来源交叉核对。
- `评论歌单数量 < EDL/本地切片数量`：评论缺歌，通常就是本地切片有内容但评论区没写。先按 EDL 缺口列出事件、时间段和事件号。文件小于 `5 MB` 不能单凭体积删除：只有 `ffprobe` 明确认定它含视频流，并且业务上确认是短空片段或误切片时才删除；外部音频 WAV/FLAC 或探测失败的媒体一律保留。其余真实缺口直接加入 ASR 队列，不重新识别整个文件夹。
- `评论歌单数量 > EDL/本地切片数量`：先确认是不是把多条评论/简介混合了，或把 MC、スパチャ、开场/结束说明当成歌曲。只有最佳单条评论/简介仍然真实多歌，且能根据评论时间准确定位原视频片段时，才提示补切并加入单曲 ASR 队列；无法定位时提示用户确认是否需要补切。
- `本地切片数量 > EDL/评论歌单数量`：本地多切片。逐个检查多出的文件；小于 `5 MB` 也必须先探测媒体流并核对业务内容，只有确认含视频流且确属短空片段或误切片时才删除。音频文件、探测失败或无法确认的文件不删；其余内容走单曲识别。
- `EDL 数量 > 本地切片数量`：EDL 有片段但本地缺文件。直接提示用户缺本地切片，等待用户补切或确认忽略。用户人工确认属于误切片/废片段时，在根目录写 `ignore_edl_events.txt`，每行一个事件，例如 `Timeline 118 #289`；之后代码会从 ALE/EDL 分组源头排除该事件，不等待对应本地切片、不进入 ASR 队列、不回填旧 SRT，也不写进最终歌单。

删除多余小文件前必须确认目标路径在本次视频文件夹内，使用 PowerShell `Remove-Item -LiteralPath` 删除单个文件，不做递归删除。DOpus 的自动清理同样只删除 ffprobe 已确认含视频流的小媒体；外部音频 WAV/FLAC 和探测失败项会输出 `kept small media` 并保留。小于 `5 MB` 的普通短视频通常没有足够歌词上下文，默认不跑 ASR；但从 ALE/EDL 恢复的外部音频切片不受此体积规则影响。

如果 EDL 有事件、本地没有视频切片，但 ALE 的 `Source File Path` 仍指向完好的原始视频，可按 EDL 的全局事件号、60fps 源入点和源出点恢复外部音频 WAV。默认工作区是输入根目录同级的 `_asr_work\<根目录名>`；显式 `--output-dir` 可改到其他盘。先做 dry-run，核对计划数量、原片路径与目标事件，再显式加 `--execute`：

```powershell
py -3.11 scripts\materialize_edl_audio_slices.py E:\clip\a `
  --edl "E:\clip\a\Timeline 124.edl" `
  --ale "E:\clip\a\Timeline 124.ale" `
  --video-id h3mL2ea00KI `
  --video-id rWiIahvYjgY `
  --output-dir E:\clip\_asr_work\a `
  --manifest E:\clip\_asr_work\a\materialized_h3_rwi.json

py -3.11 scripts\materialize_edl_audio_slices.py E:\clip\a `
  --edl "E:\clip\a\Timeline 124.edl" `
  --ale "E:\clip\a\Timeline 124.ale" `
  --video-id h3mL2ea00KI `
  --video-id rWiIahvYjgY `
  --output-dir E:\clip\_asr_work\a `
  --manifest E:\clip\_asr_work\a\materialized_h3_rwi.json `
  --execute
```

成功标志为 `MATERIALIZE_OK`。manifest 必须是 `status=complete`，并且 `planned == completed == 结果条数`；每段还会通过 ffprobe 检查音频流、实际时长和文件大小。manifest 会分别保留 EDL 计算出的 `duration_seconds`、ffprobe 得到的 `actual_duration_seconds` 和两者的 `duration_error_seconds`，不能让探测结果覆盖预期值；任一片段的绝对时长偏差超过 0.1 秒即失败。完成摘要还会输出最大/平均绝对时长偏差。默认命名为 `V1-<EDL全局事件号>_<video_id>.wav`，不会在 `E:\clip\a` 生成 MKV；需要兼容旧手工链路时才显式使用 `--audio-format mkv`。

## 输出文件格式

每个完整歌单 Markdown 固定只包含：

- 网页 GPT 输出载荷：将完整文件保存为可下载 `.md` 附件，附件使用短 ASCII 英文名；正文仍保留标准中文文件名行、日文歌名和原有代码块结构。若当前环境无法创建附件且没有可访问的私库上传目标，只返回短状态，不得把大文件以内联文本展开。
- 标准文件名行：`文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`
- 一级标题：`# [YYYY-MM-DD][VIDEO_ID] VTuber`
- `## 主歌单` 与第一个 `text` 代码块：只放 `NN. 歌名 - 歌手`
- `## 开始时间版索引` 与第二个 `text` 代码块：`开始时间 NN. 歌名 / 歌手`
- `## 起止时间版索引` 与第三个 `text` 代码块：`开始时间 ~ 结束时间 NN. 歌名 / 歌手`

三个代码块的条目数、编号、歌名和歌手必须完全一致。不得再追加 YouTube 链接、来源、对齐说明、规范化备注、人工核对节或未确定汇总；主歌单禁止写评论作者、网页名、引用编号、罗马字翻译或非官方括号说明。

日文歌曲必须以日本官方发行页、艺人官网或日本区正式发行页显示的原标题和官方艺人写法定稿。评论内若在日文歌单后附有 `[en]`/English translation，解析器只采用前面的原文歌单；海外商店将 `祝福` 显示成 `The Blessing`、将 `青のすみか` 显示成 `Where Our Blue Is` 之类的 localized title，不能作为最终标题。官方原标题本身采用拉丁字母（例如 `IRIS OUT`、`Fallen`）时应原样保留，不能反向臆造日文名。最终验证器会拦截已知本地化别名；新出现的拉丁字母候选仍必须人工核对其官方原标题。

时间戳索引统一用 EDL `src_in/src_out` 对齐结果生成，也就是 EDL 事件行前两个时间码，对应原视频内部时间。`rec_in/rec_out` 是 Timeline 全局时间，只用于定位剪辑工程里的事件，不用于最终歌单索引。若评论区时间与 `src_in` 明显偏移，先走 ASR 或人工确认，不直接定稿。索引只用于核对和投稿工具参考，不改变主结果的编号、歌名和歌手规范。主结果不带来源；纯歌曲索引行不追加来源。

## 定稿歌单归档

- Timeline SOP 有空档时主动盘点历史下载。用 `python -X utf8 scripts/archive_timeline_songlists.py` 只读盘点，用 `python -X utf8 scripts/archive_timeline_songlists.py --publish` 补齐本地与 GitHub。脚本按来源 ID 集合匹配 Download 和运行清单，逐项校验主歌单、两个时间索引、V3 分 P 及 ALE/EDL，使用同来源的原始评论审计作对照。可用 `--since YYYYMMDD` 调整扫描范围。
- 批次全部来源能从原导入关联到最终投稿成功回执时可直接归档。若已有可信定稿依据但日志缺失，可传 `--evidence <JSON>`，以完整运行目录名为键并简述依据。版本有冲突、仍有待确认项、或缺少定稿证据时留待后续。归档独立于生产 SOP 的完成条件。
- 用户要求归档时，只归档已核对完成的最终完整歌单；原始下载来源文件保持不变，最终本地交付副本保存到 `E:\clip`。
- 归档目录日期取来源视频日期，不取下载时间或运行时间；多日合并歌单使用覆盖的来源日期范围。私库归档放在 `songlists/<YYYY-MM-DD或日期范围>/`；单视频使用 `歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`，合并歌单使用 `歌单_[YYYY-MM-DD或日期范围]_VTuber_第NN组合并.md`。
- 在同目录的 `歌单_[YYYY-MM-DD或日期范围]_归档记录.md` 记录来源路径、来源与归档副本 SHA-256、文件大小、验证结果和必要的修正依据。目标文件已存在且哈希相同则复用；哈希不同先查来源和回执，不静默覆盖。
- `published_prompts/<date>/<run-id>/` 是提示词归档目录，不能代替 `songlists/` 歌单归档。
- 定稿分 P 以本地 Biliup 的 `归档投稿回执 v1` 为准。它在提交成功后记录原草稿会话、账号、来源 ID、BV/AV，以及每个已发送分 P 的标题、CID 和原文件名。归档程序用原导入回执对照文件顺序，再用 ALE/EDL 核对时间。下载歌单可用于保留翻译和说明，已有三段索引及 V3 同步使用正式分 P。有全套本地投稿回执时，可以直接生成含分 P 和时间索引的定稿归档。旧日志缺分 P 时保留本地来源明确的逐项更正记录，归档无需读取 B 站。
- 同一 BV/AV 有多次成功提交时，按回执时间取最后一次，包括换标签页后的 BV 编辑。回执没有原文件名时，可用原导入文件序和完全一致的 CID 顺序确认对应关系。重新切分后，以最后一次成功提交的分 P 和修改后的 ALE/EDL 核对时间。
- 用明确路径只暂存歌单和对应归档记录，避免带入工作区其他改动。推送到私库后，从远端读回文件并核对 SHA-256 和大小；本地提交成功不等于远端归档完成。
- 歌单归档不投稿；正式投稿仍由用户手动操作。

## 最终署名的 feat. 排版

- 官方发行资料用于确认曲名、主艺人与客演者；官方曲名即使写成 `春を待つ (feat. 倚水)`，最终歌单仍按项目字段格式写成 `春を待つ - Islet feat. 倚水`。把真正的客演者放在主艺人后的歌手字段，不把 `feat.` 留在曲名段，也不要丢掉主艺人或客演者。
- 只移动客演字段，不因此删掉曲名中其他属于正式原标题的括号；普通版本说明或制作说明仍按既有规则处理。

## 测试说明

快速检查根目录最终交付：

```powershell
Get-ChildItem -LiteralPath 'E:\clip\a' -File -Filter '歌单_*.md' |
  Select-Object Name,Length |
  Sort-Object Name
```

程序化核对每份最终歌单的三段数量、曲目一致性和 EDL `src_in/src_out`：

```powershell
py -3.11 scripts\validate_final_songlists.py E:\clip\a
```

检查根目录没有遗留过程 prompt：

```powershell
Get-ChildItem -LiteralPath 'E:\clip\a' -File |
  Where-Object { $_.Name -like 'Codex搜歌任务_*.md' -or $_.Name -like '网页搜歌提示词_*.txt' }
```

全文件夹严格识别：

```powershell
python -m app.cli full-folder-identify E:\clip\b --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --videos-per-prompt 3
```

评论优先按钮的等价命令（默认音频优先，不等待达芬奇）。逐个视频执行时重复 `--video-id`：

```powershell
python -m app.cli full-folder-identify E:\clip\a --video-id 5E7xztWEwPM --asr-mode needs_asr --asr-source audio_first --asr-work-root E:\clip\_asr_work\a --asr-audio-format wav --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --videos-per-prompt 3
```

当本地视频文件夹尚未生成时，音频优先链路会把 `E:\clip\_asr_work\a\[日期][VIDEO_ID]ASR音频切片` 作为该视频的 ASR 根目录，不会因为缺少达芬奇文件夹而跳过。旧版同视频的 `恢复切片` 目录会整体迁移到新名称，保留可续跑 WAV/SRT/prompt；确认不属于本轮且符合工具生成结构的旧工作根才移入 Windows 回收站。

轻量测试前两个视频，不跑 ASR、不请求模型识别歌名：

```powershell
python -m app.cli comment-timestamp-precheck E:\clip\b --limit-videos 2 --output "E:\clip\b\网页版GPT评论预检大提示词_测试.md"
```

只抓评论区/简介时间戳歌单 mini 版：

```powershell
python -m app.cli comment-songlist-mini E:\clip\b --output "E:\clip\b\评论区时间戳歌单_mini.md"
```

命令会同时把完整机器可读结果写入 `E:\clip\b\comment-mini-latest.json`；如需改路径可加 `--json-output`。用紧凑清单查看所有真实缺口、EDL 事件号、源起止时间和本地文件；脚本会主动把 Windows 标准输出切到 UTF-8，默认代码页为 GBK/CP936 时也不会因日文路径崩溃：

```powershell
py -3.11 scripts\summarize_comment_gaps.py E:\clip\b\comment-mini-latest.json --events
```

把当前预检结果拆成每视频、每批 8～12 个文件的可恢复 ASR 清单：

```powershell
py -3.11 scripts\write_asr_batches.py E:\clip\a\comment-mini-latest.json --output-dir E:\clip\a\asr_batches --batch-size 10
```

只执行清单中的一个批次，不扫描整文件夹、不删除小文件：

```powershell
py -3.11 scripts\run_asr_manifest_batch.py E:\clip\a\asr_batches\manifest.json --video-id ScQcqcgRjO8 --batch 1 --timeout-seconds 1800
```

`comment_candidate_complete` 只表示评论时间戳覆盖完整，不能直接当作正式歌名。每个事件仍需完成联网规范化或 ASR 判定并进入 `verified_source/verified_asr`，之后才能写正式三段式歌单：

```powershell
py -3.11 scripts\write_comment_complete_songlists.py E:\clip\a\comment-mini-latest.json --video-id L9RMOuVzM8A --output-dir E:\clip\a --info-dir E:\clip\a\youtube_comment_raw
```

如果该视频的 `needs_asr` 缺口已经由音频 ASR 和联网结果逐段核实，使用显式的 `--allow-needs-asr` 写入；输出仍只包含规范三段歌单，不会把未核实的占位当成完成：

```powershell
py -3.11 scripts\write_comment_complete_songlists.py E:\clip\_asr_work\a\comment_precheck_20260727.json --video-id TDKYjLOh1m8 --root-dir E:\clip\a --output-dir E:\clip\a --info-dir E:\clip\a\youtube_comment_raw --allow-needs-asr
```

缺少整份歌单时，对该视频文件夹跑本地转写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\目标视频文件夹" --recursive --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --num-workers 1 --parallel-prompt-groups --no-publish-prompts --no-codex-prompts
```

单个缺口或多余切片大于等于 `5 MB` 时，走单曲识别：

```powershell
py -3.11 -m app.cli transcribe-files-compare "E:\clip\a\目标视频文件夹\V1-xxxx_....mp4" --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --no-publish-prompts --no-codex-prompts
```

常规链路默认加 `--no-publish-prompts --no-codex-prompts`，让过程 prompt 只保留网页模型需要的 TXT/MD 预检文件。音频优先的 WAV、manifest 和缓存放在 `E:\clip\_asr_work\a`（或 `--asr-work-root` 指定的位置）；`E:\clip\a` 根目录只放最终 `歌单_*.md` 和必要的网页 GPT 预检文件。

Windows 上 faster-whisper 子进程偶尔会返回 `3221226505`，但已经写出可解析的 `job_*_result.json`。批处理器会校验 `prompt_items` 后接受这类可用结果并记录警告；只有没有可用结果时才进入失败/重试，避免把可恢复的 ASR 误报为缺口。

## 本次样例结果

2026-06-22 处理 `E:\clip\a` 的 8 个视频：

- 评论区找到且 EDL 数量一致：323、からくりんね、松永依織、Figaro、來-Ray-
- 评论区未找到可用歌单，走 ASR + 独立分控对话联网识别：明日夢かなえ、緋那ちび
- 评论区找到 8 首但 EDL 有 10 段：Neonoah；按 `Timeline 38.edl` 只对 event 005/006 两个缺口片段做单曲识别
- 根目录最终保留 8 个 `歌单_*.md`
- 根目录过程 prompt 已删除，证据保留在对应 `_lyrics_compare/`

## 允许“未确认”的完整交付

当 raw comment JSON、本地切片 ASR、画面和公开曲目资料都不足以唯一确认歌曲时，不要猜测曲名。先把已经确认的结果写入根目录的 `comment_event_overrides.json`，键固定为 `video_id + EDL event_number`；剩余条目用 `--allow-unconfirmed` 显式输出：

```powershell
py -3.11 scripts\write_comment_complete_songlists.py `
  E:\clip\a\comment-mini-latest.json `
  --video-id jaEsX_Qinkk `
  --output-dir E:\clip\a `
  --info-dir E:\clip\a\youtube_comment_raw `
  --allow-unconfirmed
```

该模式只把确实缺少或仍带未决标记的字段改为 `未确认`，不会改变已确认的歌名/歌手；占位会在主歌单和两段索引的同一编号位置出现，不再追加人工核对段落。

全量交付必须同时允许显式占位并要求所有 ALE/EDL 视频都有且只有一份正式歌单：

```powershell
py -3.11 scripts\validate_final_songlists.py E:\clip\a `
  --allow-unconfirmed `
  --require-all-videos
```

验收输出必须同时包含 `files`、`songs`、`unconfirmed`；少一份视频、三段式条目不一致、时间范围不等于 EDL `src_in/src_out`、或未加 `--allow-unconfirmed` 却仍有占位，都会失败关闭。

默认生产校验不再要求最终 Markdown 附带独立证据 URL；只校验三段式结构、身份一致性、术力口 `feat.音源`、ALE/EDL 覆盖与 `src_in/src_out`。如需复核旧格式证据门禁，可显式使用 `--require-verified-evidence`（完整验证器）或 `--require-evidence`（命名验证器）。

如果用户明确取消某个切片的上传并要求从本地和歌单删除，应把对应全局事件写入根目录 `ignore_edl_events.txt`，例如：

```text
; 用户明确取消
Timeline 124 #110
Timeline 124 #375
```

预检、ASR 队列、正式歌单生成器和正式歌单验证器都会从源头排除这些事件。不要仅手改 Markdown，否则下次生成会重新出现；也不要修改原始 ALE/EDL 来掩盖用户排除记录。

## DOpus 按钮链复核

无需点击 GUI 即可先验证活动工具栏、已安装 UserCommand、仓库模板、绝对 BAT 路径、固定模式参数、退出码透传，以及是否误接入 Codex/ChatGPT/OpenAI API：

```powershell
py -3.11 scripts\validate_dopus_workflow.py `
  --run-mini-root E:\clip\a `
  --timeout-seconds 180
```

动态 mini 黑盒不是直接写死调用仓库 BAT；验证器会从已安装 `.ouc` 中解析实际 BAT 入口再执行，并检查返回 JSON 的视频数、完成数、待核对数和评论歌曲数。

最终 GUI 正向验收由用户在 DOpus 打开目标目录后点击“全文件评论获取”。验收时核对：

1. 活动 `Applications.dop` 上按钮可见且可点击；
2. 运行窗口正常结束，没有 Codex/ChatGPT 登录或额度提示；
3. 目标目录生成或刷新评论 mini JSON/Markdown；
4. 动态结果与上述验证器的 `mini_blackbox` 字段一致。

“全文件夹识别”和“评论优先识别”可能启动长时间 ASR，不应用于日常按钮冒烟测试。
