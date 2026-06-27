# Codex 常规歌单整理流程

## 功能说明

这个流程用于把直播切片目录整理成每个视频一份完整歌单文件。目标是优先利用 YouTube 评论区、简介或已存在时间戳歌单，只有缺歌单或缺片段时才跑本地 ASR 和搜歌。

常规输出只放最终歌单：

```text
歌单_[YYYY-MM-DD][VIDEO_ID]_VTUBER.md
```

过程 prompt、ASR 结果和截图清单只作为中间证据保留在对应视频目录的 `_lyrics_compare/` 或 `_single_song_compare/`，不要长期散落在 `E:\clip\a` 根目录。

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

如果某个新增视频文件夹没有给对应 EDL 或明确时间戳文件，不要为了补齐而直接跑整个文件夹识别。先把该视频标为阻塞，并向用户索要对应的 EDL/时间戳文件；拿到时间后再只处理无法由评论、简介或已有候选覆盖的片段。

## Codex 优先链路

1. 枚举父目录下一级视频文件夹，从目录名解析 `YYYY-MM-DD`、`YouTube_ID`、VTuber 名。
2. 解析 EDL：每条事件读取 `event_no, src_in, src_out, rec_in, rec_out`；输出给单个视频歌单时默认使用 `src_in/src_out`，输出合并总时间线时使用 `rec_in/rec_out`。
3. 不需要等待本地渲染完成才抓候选歌单。只要视频文件夹名里已经有 YouTube ID，就先用普通 YouTube 网页请求读取网页内嵌简介，并用 `youtubei/v1/next` 拉第一页评论；不用 `yt-dlp`，避免和下载任务冲突。
4. 评论或简介只作为候选来源。最终仍要按项目 prompt 规则二次核验：修正错字、艺名大小写、原曲作者、VOCALOID/UTAU/CeVIO 原始音源，不把翻唱者、直播主、链接或评论作者写进歌手栏。
5. 有候选歌单时，先按数量和时间戳对齐 EDL 与本地 `V1-xxxx` 文件；数量一致才生成完整歌单。
6. 没有候选歌单时，才对相关视频文件夹跑本地转写提示词，再把每组 5-7 首交给子智能体并行搜索。
7. 候选歌单只是缺少少量 EDL 片段时，只对缺口事件对应的 `V1-xxxx` 单文件做识别，不跑整个文件夹；对齐结果要保留缺口事件号、时间段和文件名。
8. 最终根目录只保留每个视频一个 `歌单_*.md`；过程 prompt 如果临时发布到根目录，完成后删除根目录副本。

ASR + 子智能体识别的分组粒度、长尾处理和实测效率结论见 [codex_song_identification_prompts.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_song_identification_prompts.md)。后续会被 `E:\clip\a` 清理掉但值得复用的疑难歌词线索，提交到 [codex_difficult_lyrics.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_difficult_lyrics.md)。

## DOpus 手动链路

DOpus 按钮仍保留给手动或临时场景：

- 少量单曲文件：用 `日语歌曲单曲识别_(拖入文件)`，输出 `单曲搜歌提示词.txt` 和 `单曲Codex搜歌任务.md`。
- 明确要转写一个或多个视频文件夹：用 `日语歌曲批量转写_(选中文件夹)` 或 `日语歌曲批量转写_(当前文件夹)`。
- 明确要跑完整父目录：用 `日语歌曲批量转写_(整层父目录)`。
- 已有大量分组 prompt 且准备走网页版 GPT 大上下文时：用 `搜歌任务合并为网页版GPT大提示词`，选中 `Codex搜歌任务*.md`、`网页搜歌提示词*.txt` 和对应 `Timeline *.edl/*.ale`，生成一个 `网页版GPT大搜歌提示词.md`。

Codex 常规链路不默认走 DOpus。只有评论/简介没有歌单、EDL 对齐缺项或用户要单曲兜底时，才调用 CLI 生成临时 prompt。

## EDL 与歌单数量不一致

以本地切片数量和 EDL 事件数作为第一校验：

- `EDL 数量 == 本地切片数量 == 评论歌单数量`：直接进入二次核验和最终歌单生成。
- `评论歌单数量 < EDL/本地切片数量`：评论缺歌。先按时间戳定位缺少的 EDL 事件、时间段和 `V1-xxxx` 文件；如果缺口文件小于 `5 MB`，按明显短空片段或误切片直接删除，不进入单曲识别；如果大于等于 `5 MB`，只对这些缺口单文件做单曲识别，不重新识别整个文件夹。
- `评论歌单数量 > EDL/本地切片数量`：评论多歌。列出多出的评论编号和时间戳，提示用户确认是否原视频未切出对应片段。
- `本地切片数量 > EDL/评论歌单数量`：本地多切片。逐个检查多出的文件大小：小于 `5 MB` 视为明显短空片段或误切片，直接删除；大于等于 `5 MB` 不删，走单曲识别。
- `EDL 数量 > 本地切片数量`：EDL 有片段但本地缺文件。直接提示用户缺本地切片，等待用户补切或确认忽略。

删除多余小文件前必须确认目标路径在本次视频文件夹内，使用 PowerShell `Remove-Item -LiteralPath` 删除单个文件，不做递归删除。小于 `5 MB` 的片段通常没有足够歌词上下文，默认不跑 ASR。

## 输出文件格式

每个完整歌单 Markdown 至少包含：

- 标题：`[YYYY-MM-DD][VIDEO_ID] VTuber`
- YouTube 链接
- 来源：评论作者、简介、ASR + Codex 搜索等
- 对齐：使用哪个 EDL、事件范围、本地切片范围、数量是否一致
- 主结果 `text` 代码块：只放 `NN. 歌名 - 歌手`
- 时间戳索引 `text` 代码块：主结果后空一行追加两份索引。第一份为开始时间版，格式 `开始时间 NN. 歌名 / 歌手`；第二份为起止时间版，格式 `开始时间 ~ 结束时间 NN. 歌名 / 歌手`。有动画、电影、游戏、CM 等来源时，在歌手后用 tab 追加 `「来源」`，例如 `0:30:06 01. 歌名 / 歌手	「TVアニメ XXX」` 和 `0:30:06 ~ 0:32:30 01. 歌名 / 歌手	「TVアニメ XXX」`。
- 规范化备注：只列有实际修正价值的错字、原曲作者、音源、大小写或低置信项

主结果禁止写链接、评论作者、证据说明、网页名、引用编号、罗马字翻译或非官方括号说明。

时间戳索引用评论区时间戳或 EDL `src_in/src_out` 对齐结果生成。若评论区缺歌而由 ASR 补齐，仍按该切片的 EDL 起止点写入索引；若评论区时间与 EDL 明显偏移，以 EDL 对齐后的切片时间为准。索引只用于核对和投稿工具参考，不改变主结果的编号、歌名和歌手规范。主结果不带来源；纯歌曲索引行不追加来源。

## 测试说明

快速检查根目录最终交付：

```powershell
Get-ChildItem -LiteralPath 'E:\clip\a' -File -Filter '歌单_*.md' |
  Select-Object Name,Length |
  Sort-Object Name
```

检查根目录没有遗留过程 prompt：

```powershell
Get-ChildItem -LiteralPath 'E:\clip\a' -File |
  Where-Object { $_.Name -like 'Codex搜歌任务_*.md' -or $_.Name -like '网页搜歌提示词_*.txt' }
```

缺少整份歌单时，对该视频文件夹跑本地转写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\目标视频文件夹" --recursive --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --num-workers 1 --parallel-prompt-groups --no-publish-prompts
```

单个缺口或多余切片大于等于 `5 MB` 时，走单曲识别：

```powershell
py -3.11 -m app.cli transcribe-files-compare "E:\clip\a\目标视频文件夹\V1-xxxx_....mp4" --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --no-publish-prompts
```

Codex 常规链路默认加 `--no-publish-prompts`，让过程 prompt 只保留在视频目录内部的 `_lyrics_compare/` 或 `_single_song_compare/`。`E:\clip\a` 根目录只放最终 `歌单_*.md`；DOpus 手动链路需要根目录过程文件时，可以不加这个参数。

## 本次样例结果

2026-06-22 处理 `E:\clip\a` 的 8 个视频：

- 评论区找到且 EDL 数量一致：323、からくりんね、松永依織、Figaro、來-Ray-
- 评论区未找到可用歌单，走 ASR + 子智能体联网识别：明日夢かなえ、緋那ちび
- 评论区找到 8 首但 EDL 有 10 段：Neonoah；按 `Timeline 38.edl` 只对 event 005/006 两个缺口片段做单曲识别
- 根目录最终保留 8 个 `歌单_*.md`
- 根目录过程 prompt 已删除，证据保留在对应 `_lyrics_compare/`
