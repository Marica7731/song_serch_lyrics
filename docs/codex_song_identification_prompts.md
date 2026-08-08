# 网页搜歌提示词与并行识别流程

## 功能说明

本项目默认生成 `网页搜歌提示词*.txt`，DOpus 按钮不再生成 `Codex搜歌任务*.md`。TXT 面向网页 AI，输出规则更严格，并明确要求 ASR 用于定位本地唱段，线上歌词页/官方页/音乐平台作为强核对来源，评论区/简介只作为最低置信候选。

## 2026-08-02 未确认门槛修订

前一轮出现二十余首“未确认”，但另一份 GPT 结果已经能用歌名、歌词和公开曲目页找到对应。这说明流程把“第一轮没有直接命中”误当成了最终失败，而不是证据真的不存在。以后所有评论、合并大提示词和缺口搜歌提示词统一执行以下门槛：

1. **三轮检索后才能未确认**：第一轮精确歌名（含候选歌手/P主）+ 视频 ID/频道；第二轮从 ASR 抽取 6-12 个连续且不常见的歌词词组并加引号搜索；第三轮尝试日文原题、假名、常见罗马字/英文变体，并补音乐平台、作者 YouTube/Niconico、歌词库或 VocaDB。至少走两类独立来源，不能因“没有官网”或第一轮无结果停止。
2. **扩大可接受来源但不降低身份门槛**：作者/歌手投稿、明确显示曲目与艺人的音乐平台页、发行商页面、歌词库、VocaDB、可信曲目/歌切档案均可作为独立证据；空搜索页、相似标题、评论本身和视频特征码不能算证据。页面必须明确显示歌名与正式艺人，且与 ASR/报幕不冲突。
3. **短歌名和语言异常要换检索方式**：缺歌手、韩/中/英混合、ASR 只有一行或语言识别异常时，先做语言变体、作者/频道和歌词片段搜索；若能排除同名歧义并有明确曲目页，直接补全歌手，不批量送入未确认。
4. **每个网页模型或独立分控必须回传检索账本**：`status=confirmed|provisional|unresolved`、至少 3 组实际查询、命中 URL、歌词/曲目原文、排除的同名候选和原因。主会话只把三轮均无唯一候选，或证据冲突无法消解的条目写成 `未确定`；`provisional` 不能静默写进最终歌单，也不能用空泛“搜不到”结束。
5. **格式约束仍然优先**：日文原曲使用日本官方原标题，禁止罗马音/海外 localized title；术力口、UTAU、CeVIO 始终写 `P主 feat.音源`（`feat.` 后无空格）；最终歌单和时间戳不追加歌曲来源尾注。

缺口提示词可由脚本按任意预检 JSON 生成，不再只能处理旧的三个特征码：

```powershell
py -3.11 scripts\build_unconfirmed_search_prompts.py E:\clip\_asr_work\a E:\clip\a\unknown_search.md `
  --precheck E:\clip\a\comment_audit\precheck_verified_latest.json
```

脚本生成的每条任务都带 ASR 头尾片段、三轮查询要求、来源类型和结构化回填字段；ASR 过长时保留开头与结尾，避免把最容易命中的副歌截掉。

## 使用方法

批量文件夹转写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\目标歌枠文件夹" --recursive --device auto --language auto --parallel-prompt-groups --no-codex-prompts
```

少量单曲文件转写：

```powershell
py -3.11 -m app.cli transcribe-files-compare "E:\clip\a\sample1.mp4" "E:\clip\a\sample2.mp4" --device auto --language auto --no-codex-prompts
```

识别阶段建议：

- 主线程读取发布根目录下的 `网页搜歌提示词*.txt`，按分组交给网页 GPT 或人工核对。
- 用户明确要求并行时，在本仓库创建用户可见的 Luna Max 独立分控对话，直接把对应 TXT prompt 内容作为任务输入，不依赖额外 Markdown 文件；不使用隐藏子智能体。
- 分控输出主结果 `text` 代码块，并追加关键搜索词、来源和置信度，供主线程复核；分控只读，不直接修改仓库、提交或发布。
- 主线程按全局编号合并所有结果，复查低置信度和 `未确定 - 未确定`。
- 日文原曲以日本官方发行页的原标题和官方艺人写法为准。禁止把评论 `[en]` 翻译段、罗马音标题或海外商店 localized title 写入最终歌单；官方原标题本来就是拉丁字母时原样保留。

## 拆分策略

默认配置：

```yaml
songfind:
  prompt_split_threshold: 7
  prompt_target_items: 7
  prompt_publish_root_policy: "parent"
```

- `prompt_split_threshold: 7`：7 首以内不拆分。
- `prompt_target_items: 7`：超过 7 首后按约 7 首一组均分，避免尾组只有 1 首。
- 样例：14 首拆成 `7+7`，21 首拆成 `7+7+7`，28 首拆成 `7+7+7+7`，27 首拆成 `7+7+7+6`。

当前样例里单个 7 首 TXT 文件约 16-23 KB；这个粒度适合网页 GPT 或一个 Luna Max 独立分控对话搜索，速度和复核成本比较平衡。

## 实测结论

2026-06-21 在 `E:\clip\a` 的 KOTATSU、明日夢かなえ、LiLY 样例上做过一次实际测试：

- KOTATSU 第 01 组同一 7 首，单个分控处理 7 首用约 103 秒，7/7 正确，输入约 8912 tokens。
- 同一组拆成 3+4 两个分控，慢的一组约 117 秒，7/7 正确，输入约 11881 tokens。
- 同一组拆成 7 个单项分控，7/7 正确，但受并发槽和检索长尾影响，最长单项约 340 秒，输入约 26726 tokens。
- 因此默认仍保持 7 首一组：它在速度、token 和复核成本之间最稳。不要默认把一组拆成 7 个单项分控。
- 推荐长尾兜底：如果某个 7 首分组超过 3-5 分钟仍没有结果，主线程再只拆低置信度或疑难编号给额外分控复核。

样例识别准确率观察：

- LiLY 两组 14 首：14/14 歌曲识别正确。
- KOTATSU 第 01、02 组已返回 14 首：14/14 正确；第 02 组耗时约 8 分 46 秒，属于长尾。
- 明日夢かなえ四组 28 首：歌曲本体约 26/28 正确；错误集中在短片段或转写误导项，例如 `ヒバナ` 被误判为其他歌曲、`to U` 被误判为 `花の名`。
- 部分结果需要主线程做格式规范化，例如角色/版本尾注、`=LOVE`、`&`、`long ver.` 这类官方写法或用户约定。

ASR 模型测试：

- 环境：RTX 5070 Ti，`openai-whisper 20250625`，SHUNA 前 7 个视频，关闭 Demucs 和截图，只测 openai-whisper 转写与搜索片段生成。
- `small`：模型加载约 4.94 秒，7 个视频转写约 91.47 秒。
- `medium`：模型加载约 8.54 秒，7 个视频转写约 149.20 秒。
- `small` 约快 1.63 倍，但歌词关键词更容易出现误听、外文噪声或核心词缺失；`medium` 对搜歌关键词更稳。
- 当前默认不建议改成 `small`。`small` 适合时间优先的粗筛；正式搜歌提示词仍建议用 `openai_whisper.medium`。
- 本地 `openai-whisper 20250625` 已包含 `turbo` / `large-v3-turbo` 模型名；官方说明 `turbo` 是 large-v3 的优化版，速度更快、精度轻微下降。但本机未缓存 `turbo.pt`，首次测试会下载新模型，需单独安排。

## 2026-06-23 常规链路效率复盘

样本：`E:\clip\a` 下 `Timeline 39.edl` 和 `Timeline 40.edl` 对应的 6 个视频、73 个切片。最终输出 6 个 `歌单_*.md`，根目录不保留过程 prompt。

本次最快路径不是“全部 ASR + 全部分控”，而是分层处理：

1. 主线程先解析视频目录名、YouTube ID、本地切片数量和 EDL 事件数量。
2. 主线程用普通网页请求读取 YouTube 评论区/简介候选，不用 `yt-dlp`，避免和下载任务冲突。
3. 评论区或简介能覆盖完整数量时，也只作为候选；全文件夹按钮仍会跑 ASR，再做二次核验和格式规范化。
4. 评论区/简介只缺 1-2 段时，缺口信息保留在预检 MD；单独补洞时对缺口切片跑 `transcribe-files-compare --no-publish-prompts --no-codex-prompts`。
5. 完全没有可用候选时，对该视频文件夹跑 `batch-transcribe-compare --no-publish-prompts --no-codex-prompts`；用户要求并行时，按每组约 5-7 首交给网页 GPT 或 Luna Max 独立分控对话识别。
6. 主线程在分控搜索时继续做 EDL 对齐、输出文件整理、低置信项复核和最终格式统一。

本次多分控分工结论：

- 7 首左右一组仍是默认最优粒度；14 首拆成 `7+7`，23 首会均分成类似 `6+6+6+5`，比 23 个单项分控更省 token，也更容易复核。
- 孤立缺口适合单曲分控。例如 `空閑環` 第 02 段、`すとらてぃあ` 第 03 段都只跑单文件识别，速度和成本明显优于整文件夹重跑。
- 长尾不要直接重跑整组。超过 3-5 分钟仍未确定时，只拆低置信编号或疑难歌词片段给新的独立分控复核。
- 主线程必须复核评论区歌单。评论区/简介是最低置信候选，仍要用 ASR、线上歌词页、官方页或音乐平台修正错字、大小写、角色/CV、VOCALOID 原始音源、重复曲和原创曲。
- `E:\clip\a` 是临时交付区，最终只放 `歌单_*.md`。疑难歌词、效率总结和流程沉淀保存到项目 `docs/`，不要依赖 `E:\clip\a` 长期存在。

本次主要困难：

- 评论区缺项：`すとらてぃあ` 评论区缺第 03 段，需要单曲 ASR 补齐。
- 简介缺项：`空閑環` 简介时间戳缺第 02 段，需要单曲 ASR 补齐。
- EDL source time 异常：`Timeline 40` 中 `空閑環` event 005 source time 重置，必须用简介时间戳和本地切片顺序校正。
- 原创曲检索弱：澄花原创曲如 `いじわるさん`、`ちょっと待って！`、`きにぴ` 不一定有歌词站，普通关键词噪声很大。
- 短片段和重复曲：Cö shu Nie 连续短段与重复 `give it back` 不能按曲名自动去重。
- 缺完整外部基准：`緋那ちび` 没有可用评论/简介歌单，只能逐段 ASR 反查，并保留关键证据。

疑难歌词和错词检索线索长期保存在 [docs/codex_difficult_lyrics.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_difficult_lyrics.md)。

2026-06-23 分 P 名补正规则：

- `feat.` 统一放在歌手栏，例如 `ヒステリックナイトガール - PSYQUI feat. Such`，不要写成 `ヒステリックナイトガール feat. Such - PSYQUI`。
- 角色、声优或版本演唱名义放在歌手后面，例如 `空の箱 - トゲナシトゲアリ (井芹仁菜、河原木桃香)`，不要放进歌名括号里。
- 来源/作品信息不进入序号分 P 名；需要补来源时只放最终歌单的时间戳索引 `来源` 列或正文备注。
- 术力口/VOCALOID/UTAU/CeVIO 必须按 `歌名 - P主 feat.音源`，例如 `メランコリック - Junky feat.鏡音リン`；只写 P 主或作者、缺少音源时不得定稿。

## 发布目录

默认 `prompt_publish_root_policy: parent`：

- 只传入一个直播文件夹时，提示词发布到它的父目录，例如 `E:\clip\a`。
- 同时传入多个同级直播文件夹时，提示词发布到共同父目录。
- 如需恢复旧行为，让单个文件夹写回自身目录，改为 `selected_or_common_parent`。

发布根目录常见文件：

- `网页搜歌提示词_频道识别名_第XX组.txt`
- `网页搜歌提示词.txt`
- `单曲搜歌提示词.txt`
- DOpus 按钮默认不生成 `Codex搜歌任务*.md` 或 `单曲Codex搜歌任务.md`

低频中间产物仍在 `_lyrics_compare/` 或 `_single_song_compare/` 下。

## 文件说明

- `app/songfind/prompt_builder.py`：生成网页 TXT prompt，并降低线上歌词站置信度。
- `app/transcribe/multi_model.py`：批量转写、分组、内部 prompt 写入、并行模式实时发布。
- `app/cli.py`：CLI 参数、发布根目录策略、根目录 prompt 汇总复制。
- `config.yaml`：默认分组大小和发布目录策略。

## 注意事项

- DOpus 按钮默认只产网页 TXT/评论预检 MD；用户要求并行时，直接把 TXT prompt 内容分派给用户可见的 Luna Max 独立分控对话。
- 分控只负责识别，不应修改仓库文件、提交或发布。
- `Verification` 表只保留关键证据，避免拖慢主线程合并。
- 如果转写质量提示显示疑似崩坏，优先要求截图/OCR 或输出未确定。
- 主线程必须复核低置信度项、短片段项和长尾组，不要把分控输出直接当最终答案。

## 测试说明

快速检查：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
py -3.11 -m app.cli batch-transcribe-compare --help
py -3.11 -m app.cli transcribe-files-compare --help
py -3.11 -c "from app.transcribe.multi_model import _build_prompt_chunk_sizes as f; print({n:f(n,7,7) for n in [7,8,14,21,28]})"
py -3.11 -c "from app.cli import _prompt_publish_root; print(_prompt_publish_root([r'E:\clip\a\folder1']))"
```

真实验证需要用小样本视频目录跑一次 `batch-transcribe-compare --no-codex-prompts`，确认发布根目录只出现网页 TXT prompt，不出现 `Codex搜歌任务*.md`。
