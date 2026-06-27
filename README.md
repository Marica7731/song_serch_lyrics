# music_id_local

本地离线歌曲识别工具，优先做歌名识别，识别不稳或失败时自动导出歌词，方便人工检索。当前实用主线已经收敛到 Windows + Python CLI 下的 `openai_whisper.medium` 单模型转写，并保留后端扩展接口。当前主流程支持 `ja`、`en` 和 `auto` 语言模式。

## 当前实现状态

- 已实现：目录扫描、FFmpeg 抽音频、Demucs runner 封装、Silero VAD 分段、Whisper 歌词转写、歌词检索、旋律分支基础实现、双通道融合、失败歌词导出、CSV/JSON/TXT 输出、缓存与断点续跑
- 已做降级：如果 `demucs` 不在 PATH，会直接回退为使用原始音频；如果 RMVPE 未接入，旋律分支用 `librosa.pyin` 做基础 F0 提取；如果索引只有歌词，也能工作
- 后续建议增强：真正接入 RMVPE 官方推理、FAISS 持久化索引、多进程批处理、FunASR/SenseVoice 原生 backend、评测脚本细化

## 安装

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
py -3.11 -m pip install -r requirements.txt
```

额外要求：

- 安装 FFmpeg，并确保 `ffmpeg` 在 PATH 中
- 如果要启用 Demucs CLI，请安装 `demucs`
- 如果要跑 faster-whisper，首次会下载模型

## 模型和缓存目录

默认把大模型和缓存尽量放到 `D:`，避免占 C 盘。你当前环境可以访问其他盘，所以项目已经按这个方向配置。

运行前可选设置：

```powershell
$env:MUSIC_ID_MODEL_DIR = "F:\music_id_models"
$env:MUSIC_ID_CACHE_DIR = "F:\music_id_cache"
$env:MUSIC_ID_OUTPUT_DIR = "C:\Users\终焉\Documents\Codex\song_serch_lyrics\data\outputs"
```

也可以直接修改 [config.yaml](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/config.yaml) 中的 `paths`。

## 本地曲库格式

歌曲库可先只有歌词。每首歌支持 `.json` 或 `.txt`。

### JSON 示例

```json
{
  "song_id": "uuid-or-empty",
  "title": "song title",
  "artist": "artist name",
  "lyrics_raw": "日语歌词全文",
  "lyrics_kana": "",
  "lyrics_phoneme": "",
  "melody_ref": "",
  "audio_ref": "",
  "melody_vector": []
}
```

### TXT 示例

- 文件名作为 `title`
- 文件内容作为 `lyrics_raw`

## CLI

构建曲库：

```powershell
py -3.11 -m app.cli build-db --songs-dir .\data\songs --out .\data\indexes
```

识别单个视频：

```powershell
py -3.11 -m app.cli identify .\samples\input.mp4 --top-k 10
```

批量识别整个文件夹：

```powershell
py -3.11 -m app.cli batch-identify .\videos --top-k 10 --recursive
```

指定 fallback 引擎：

```powershell
py -3.11 -m app.cli batch-identify .\videos --fallback-engine faster_whisper
py -3.11 -m app.cli batch-identify .\videos --fallback-engine funasr
py -3.11 -m app.cli batch-identify .\videos --fallback-engine sensevoice
```

只导出失败项歌词：

```powershell
py -3.11 -m app.cli export-unidentified-lyrics .\videos --engine faster_whisper
```

只跑歌词导出，不做歌名识别：

```powershell
py -3.11 -m app.cli batch-transcribe-lyrics .\videos --engine faster_whisper
```

批量转写并输出搜歌提示词：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --num-workers 1 --parallel-prompt-groups
```

一次处理多个文件夹时，按参数顺序串行执行，避免多个文件夹同时占 GPU：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\folder1" "E:\clip\a\folder2" --recursive --device auto --parallel-prompt-groups
```

如果直接传入父目录，例如 `E:\clip\a`，程序会先判断它本身是否有视频文件：

- 如果 `E:\clip\a` 下直接有视频，就按这个目录作为一个任务跑
- 如果 `E:\clip\a` 下没有直接视频，就自动展开为一级子文件夹，并按子文件夹串行跑
- 这样不会把整个父目录合并成一个递归大任务，也不会一次性开出大量提示词窗口

如果你想强制指定语言：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language en
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language ja
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --language auto
```

也可以直接把一个或多个“里面直接有 mp4/mkv 等视频”的歌枠文件夹拖到 [run_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_folder_transcribe.bat) 上运行。这个入口是安全的选中文件夹入口，会拒绝 `E:\clip\a` 这类父目录，避免误扫整层目录。

如果你确实想对 `E:\clip\a` 这种父目录下的所有一级视频文件夹批量跑，改用 [run_parent_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_parent_folder_transcribe.bat)。

如果你在 Directory Opus 里用按钮，用户命令文件在：

- [日语歌曲批量转写_(当前文件夹).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲批量转写_(当前文件夹).ouc)
- [日语歌曲批量转写_(选中文件夹).ouc](/C:/Users/终焉/AppData/Roaming/GPSoftware/Directory%20Opus/UserCommands/日语歌曲批量转写_(选中文件夹).ouc)
- [日语歌曲单曲识别_(拖入文件).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲单曲识别_(拖入文件).ouc)
- [日语歌曲批量转写_(整层父目录).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲批量转写_(整层父目录).ouc)
- [搜歌评论区预检并生成网页版GPT大提示词.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/搜歌评论区预检并生成网页版GPT大提示词.ouc)
- [搜歌任务合并为网页版GPT大提示词.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/搜歌任务合并为网页版GPT大提示词.ouc)

几个 DOpus 入口的区别：

- `日语歌曲批量转写_(当前文件夹)`：现在也是通用安全脚本；优先处理拖到按钮上的文件夹，其次处理文件列表选中文件夹，最后才处理当前面板文件夹。如果最后回退到 `E:\clip\a` 这类父目录，Python 侧仍会拒绝运行
- `日语歌曲批量转写_(选中文件夹)`：支持两种用法，既可以选中文件列表里的多个视频文件夹后点击按钮，也可以把一个或多个视频文件夹直接拖到按钮上；按钮会优先读取 `clickData.func.command.files` 的拖入项，没有拖入项时再读取 `clickData.func.sourcetab.selected_dirs`
- `日语歌曲单曲识别_(拖入文件)`：用于少量单曲视频文件；可以把一个或多个 `.mp4/.mkv/.webm/.flv/.avi/.mov` 直接拖到按钮上，也可以选中文件后点击按钮；输出 `单曲搜歌提示词.txt` 和 `单曲Codex搜歌任务.md`，网页 AI 仍只需返回无编号的 `歌名 - 歌手`，Codex 任务会额外要求给简短校验证据
- `日语歌曲批量转写_(整层父目录)`：不看鼠标选中项，显式处理当前面板所在父目录，命令参数是 `"{sourcepath}\."`；只有确认要跑完整层目录时才用
- `搜歌评论区预检并生成网页版GPT大提示词`：常规大任务优先入口；当前面板、拖入或选中一个根目录后，扫描同名 `Timeline *.ale/*.edl` 对，抓 YouTube 评论区/简介时间戳，数量和歌手完整时跳过 ASR，缺口和多余项写进 `网页版GPT评论预检大提示词.md` 的 ASR 队列建议
- `搜歌任务合并为网页版GPT大提示词`：选中或拖入多个 `Codex搜歌任务*.md`、`网页搜歌提示词*.txt`、`*.edl`、`*.ale` 后，生成一个 `网页版GPT大搜歌提示词.md`，用于直接上传给网页版 GPT，并要求它按最终歌单 Markdown 格式输出每个视频的歌单
- 多个选中文件夹会进入同一个父进程队列，按参数顺序串行跑；每个文件夹内部使用隐藏单视频 worker 队列，并由 `songfind.parallel_transcribe_workers` 限制并发
- 默认配置 `songfind.prompt_publish_root_policy: parent` 会把提示词集中写到视频文件夹的上层目录；例如只拖入 `E:\clip\a\某个歌枠文件夹`，也会在 `E:\clip\a` 生成提示词。如果要恢复旧行为，让单个文件夹写回自身目录，可改成 `selected_or_common_parent`
- 如果在 `E:\clip\a` 同时选中两个歌枠文件夹，输出的 `网页搜歌提示词_频道识别名_第XX组.txt` 和 `Codex搜歌任务_频道识别名_第XX组.md` 会集中写到 `E:\clip\a`

DOpus 选中文件夹按钮核心逻辑：

```vbscript
If cmd.files.count > 0 Then
    ' 拖到按钮上的项目在 command.files 里；这里只接收文件夹
    For Each dirItem In cmd.files
        If dirItem.is_dir Then targetText = targetText & CStr(dirItem.realpath) & vbCrLf
    Next
End If

If folderCount = 0 Then
    ' 没有拖入项时，回退到文件列表里的选中文件夹
    Set selectedDirs = clickData.func.sourcetab.selected_dirs
    For Each dirItem In selectedDirs
        targetText = targetText & CStr(dirItem.realpath) & vbCrLf
    Next
End If

' 将 targetText 写入 UTF-8 临时文件，然后只把清单路径传给 bat
cmd.RunCommand """C:\Users\终焉\Documents\Codex\song_serch_lyrics\run_folder_transcribe.bat"" --targets-file """ & tempFile & """"
```

`选中文件夹` 按钮如果既没有拖入文件夹，也没有选中文件夹，只会在 DOpus 脚本输出里提示错误，不会把当前目录当参数传入。`当前文件夹` 命令则会在没有拖入项/选中项时回退当前面板目录。两个入口都会把真实目录写入 UTF-8 临时清单并用 `--targets-file` 调用 bat，避免 `#`、`&`、日文符号或结尾反斜杠导致 Windows 命令行碎裂。

DOpus 脚本会先在 `%TEMP%\music_id_local_dopus_launch_locks` 创建 45 秒短锁，避免拖入多个文件夹时同一批目标被按钮重复触发出多个窗口。bat 入口仍会根据目标清单内容创建运行锁；运行锁会记录 owner PID，只有原进程仍存活才判定为重复任务。如果进程异常丢失，下一次启动会自动清理死锁并继续运行；如果重复窗口已经被打开，它会直接退出，不再停在 `Press any key`。

选中文件夹入口内部实际执行时会加安全参数：

```text
--direct-only --no-expand-parent-folders --require-direct-videos
```

所以如果 DOpus 按钮误传了 `E:\clip\a`，程序会直接报错拒绝；即使父目录里偶然有 `动态.mp4` 这类直属视频，只要它同时包含有视频的子文件夹，也会被判定为父目录并拒绝。

这个模式当前的输出约定是：

- 每个视频只输出 `1` 个 `.srt`，来自第一个模型
- `.srt` 会收进 `_lyrics_compare/srt/`，不再散在视频旁边
- 常用的 `网页搜歌提示词*.txt` 和 `Codex搜歌任务*.md` 会直接写到配置指定的发布根目录；默认是传入视频文件夹的共同父目录，单个文件夹也写到父目录
- 每个视频会在 `_lyrics_compare/screenshots/<视频名>/` 下保留约每 40 秒一张的截图，不做 OCR
- 文件夹内 1 个 `_lyrics_compare/合并歌词.txt`
- 默认不再输出 `transcription_summary.csv/json` 和 `screenshot_manifest.json`（可在 `config.yaml` 打开）
- 同时生成给网页模型使用的 TXT prompt 和给 Codex 多智能体分派使用的 Markdown prompt
- Codex 并行识别的专门说明见 [docs/codex_song_identification_prompts.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_song_identification_prompts.md)
- Codex 常规歌单整理优先走评论区/简介候选、EDL 对齐和子智能体核验；DOpus 只作为手动转写入口。完整流程见 [docs/codex_regular_songlist_workflow.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_regular_songlist_workflow.md)
- 疑难歌词、原创曲、ASR 错词和错位时间戳的长期线索见 [docs/codex_difficult_lyrics.md](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/docs/codex_difficult_lyrics.md)

单曲文件入口的输出约定是：

- 常用 prompt 写到这些视频文件共同父目录下的 `单曲搜歌提示词.txt`
- Codex 多智能体用的 Markdown 写到共同父目录下的 `单曲Codex搜歌任务.md`
- 内部 SRT、截图、合并歌词、缓存写到共同父目录下的 `_single_song_compare/`
- prompt 主结果要求网页 AI 输出无编号的 `歌名 - 歌手`，适合少量单曲临时识别

合并大提示词入口的输出约定是：

- 默认输出到所选文件共同父目录下的 `网页版GPT大搜歌提示词.md`
- 如果同名文件已存在，会先按既有 prompt 备份规则移动到 `_旧搜歌提示词备份/<时间>/`
- 输入文件只接受 `.md/.txt/.edl/.ale`；DOpus 按钮会忽略其它项目
- 生成的大提示词会要求网页版 GPT 输出每个视频的最终 Markdown：主歌单 `NN. 歌名 - 歌手`，然后追加开始时间版和起止时间版两份时间戳索引
- 也可以直接用 CLI：

```powershell
py -3.11 -m app.cli merge-gpt-prompt "E:\clip\b\Codex搜歌任务_xxx.md" "E:\clip\b\Timeline 57.edl"
```

评论区预检大提示词入口的输出约定是：

- 默认扫描根目录下所有同名 `.ale/.edl` 对，例如 `Timeline 42.ale` 自动配 `Timeline 42.edl`
- 默认输出到根目录下的 `网页版GPT评论预检大提示词.md`
- EDL 输出时间戳取每条事件后两个时间码 `rec_in/rec_out`；前两个 `src_in/src_out` 只用于和评论区原直播时间做偏差校验
- `评论数 == EDL数 == 本地切片数` 且每行有歌手时标记 `comment_ok`，不启动 ASR
- 评论少于 EDL/本地数时，列出缺口 EDL 段作为 ASR 队列；评论多于 EDL/本地数时，列出多余评论时间戳作为补切/单曲 ASR 队列候选
- 也可以直接用 CLI：

```powershell
py -3.11 -m app.cli comment-timestamp-precheck "E:\clip\b"
py -3.11 -m app.cli comment-timestamp-precheck "E:\clip\b" --limit-videos 2 --output "E:\clip\b\网页版GPT评论预检大提示词_测试.md"
```

如果你想显式指定模型列表，可以这样写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --num-workers 1 --parallel-prompt-groups
```

### 并行分组提示词模式

默认配置里 `songfind.parallel_prompt_groups: true`。现在采用单视频隐藏任务队列：父进程保留为唯一驻场窗口，每个隐藏子进程只处理 1 个视频。转写层面默认最多同时运行 `songfind.parallel_transcribe_workers: 2` 个隐藏 worker，避免拖入大文件夹时同时拉起太多 Whisper/FFmpeg 进程导致整机卡死；AI prompt 文件按 `songfind.prompt_split_threshold: 7` 和 `songfind.prompt_target_items: 7` 切分：7 首以内不拆，超过 7 首后按约 7 首一组均分。这个粒度来自现有 KOTATSU/明日夢/LiLY 样例：单组约 16-23 KB，适合一个 Codex 子智能体独立搜索并返回校验证据。

行为规则：

- 1 首：按原流程输出 `_lyrics_compare/网页搜歌提示词.txt`
- 2 首及以上：转写层面固定按单视频任务排队，例如 7 首就是 7 个隐藏任务，默认最多同时跑 2 个
- AI prompt 层面按“每个文件约 7 首”拆分，例如 7 首输出 1 组，14 首输出 7+7，21 首输出 7+7+7，28 首输出 7+7+7+7；这个数量只影响提示词文件内容，不等同于同时转写进程数
- 隐藏任务不会弹出新控制台；主窗口会持续打印 `progress: 已完成/总数 (百分比)`、当前完成文件、正在运行数量和已生成 prompt 数量
- Windows 下隐藏 worker 会挂到父进程的 Job Object；关闭主窗口或父进程退出时，未完成的隐藏 worker 会一起终止，不再继续后台占 GPU
- 每个 prompt 分组启动时会先在发布根目录写出 TXT 和 Markdown 占位文件，内容显示“正在生成”和本组进度；分组完成后自动覆盖成正式提示词
- 分组会避免很小的尾巴和单独落单的最后一组，同时把每个提示词文件控制在约 7 首；例如 27 首会拆成 7+7+7+6
- 分组编号全局连续，例如第一组到 `10`，第二组就从 `11` 继续
- 每组 TXT prompt 都要求网页模型先用一个 `text` 代码块输出主结果，并在代码块末尾多留一个空行；如果有 `未确定 - 未确定`，会要求它再输出第二个 `text` 代码块列出对应编号和文件名，方便定位问题视频
- 每组 Markdown prompt 面向 Codex 多智能体：按 `### 编号. 文件名` 分块，包含质量提示、建议搜索片段和转写文本；子智能体输出主结果代码块后，还要给 `Verification` 表，方便主线程复核和合并
- 如果你在后续对话补充某个未确定编号的 `歌名 - 歌手`，prompt 会要求网页模型先尝试校验官方写法；查不到可靠来源但你给了明确结果时，直接采用你的补充，并重新输出本组完整歌单，禁止只回复单个补充项
- 术力口/VOCALOID 曲会提示网页模型优先找原创曲，不把翻唱当原唱；歌手栏写 `P主或作者 feat. 原始音源歌姬/声库`
- 普通组合、双人组、多人歌手或联合艺人不会强制使用 `feat.`，按官方写法用 `、`、`/`、`&` 等连接
- 数字、小数或符号开头的歌名会被提示为合法标题并要求原样保留，例如 `8.32 - *Luna`，避免网页模型把 `8.32` 当编号或噪声洗掉
- 官方歌名或歌手名自带的圆括号会要求保留；注音、罗马字、英文对照、翻译、演唱说明这类非官方补充会要求删除
- 歌名、艺名、大小写或原曲名义明显不标准时，会要求网页模型按官方/原曲标准写法修正，并优先使用原唱、原曲作者或原创发表名义
- 日本个人歌手、声优、演员、艺人有常用日文官方艺名、汉字名或假名名义时，歌手栏会优先使用日文标准写法，例如 `GLAMOROUS SKY - 中島美嘉 [映画 NANA]`；但 `Aimer`、`LiSA`、`YOASOBI`、`RADWIMPS`、`Vaundy` 这类官方主名本来就是拉丁字母的艺名或团体名会按官方大小写保留
- VOCALOID/UTAU/CeVIO 多音源会要求用 `・` 连接，例如 `鏡音リン・鏡音レン`；如果动画、电影、游戏、企划、角色/声优或版本演唱名义能帮助确认歌曲，可以在歌手后追加规范方括号，例如 `[TVアニメ XXX]`、`[角色名、声优名]`，但不会把 `[1]`、`[歌ネット]`、链接或搜索证据写进主结果
- `僕のヒーローアカデミア`、`我的英雄学院`、`ヒロアカ`、`My Hero Academia` 相关歌曲会作为例外处理，即使能确认动画来源，也不追加 `[TVアニメ ...]` 或作品名备注，只输出 `歌名 - 歌手`
- 角色歌会先区分基础歌名和演唱名义补充：如果官方页面把角色名、声优名或版本说明放在歌名括号里，prompt 会要求把这段移到歌手后的方括号，例如 `空の箱（井芹仁菜、河原木桃香） - トゲナシトゲアリ` 输出为 `空の箱 - トゲナシトゲアリ [井芹仁菜、河原木桃香]`；只有官方发行名义本身就是角色名时，才写成 `歌名 - 角色名(CV:声优) [作品名]`
- 每个隐藏任务只负责 1 个视频；某个 prompt 分组内的所有视频都完成后，会立刻把可复制给网页 AI 的 `网页搜歌提示词_频道识别名_第XX组.txt` 和可交给 Codex 子智能体的 `Codex搜歌任务_频道识别名_第XX组.md` 写到发布根目录，父进程最后只汇总内部 `合并歌词.txt` 和 `截图清单.txt`
- 重新运行前，旧的根目录 prompt 不会直接删除，而会移动到 `_旧搜歌提示词备份/<时间戳>/`；内部 `_lyrics_compare` 的旧 prompt 会复制到 `_lyrics_compare/_旧输出备份/<时间戳>/`
- 正式 prompt 已经存在时，运行中的占位文件不会覆盖它；只有新的正式 prompt 生成后才会替换，并且替换前会保留备份
- `.srt` 覆盖前也会自动备份到同级目录的 `_旧输出备份/<时间戳>/`，避免单个视频重跑结果变差时完全没有退路
- 如果某段转写出现明显幻觉，例如反复输出 `サウンドゥ ホドリ`、`🐯` 出现 2 次以上、大量 emoji、外文噪声、短句循环或 `んんん` 这类单字重复，程序会按 `songfind.quality_retry_max_attempts` 最多重跑，默认只额外重跑 1 次；如果首轮转写已经超过 `songfind.quality_retry_time_budget_sec`，默认 120 秒，则跳过低质重跑，避免单个坏片段拖住整批任务
- 每个隐藏单视频任务有 `songfind.parallel_job_timeout_sec` 超时兜底，默认 600 秒；超时或子进程失败时会杀掉该文件的子任务，并在 prompt 中写入“转写超时/失败”的占位线，整批任务继续生成提示词
- 提示词会在每个文件下追加 `转写质量提示`。`转写疑似崩坏` 表示歌词证据基本不可用，网页模型应索要截图/OCR或输出未确定；`英文占比异常` 表示日语唱段可能被 ASR 误译/幻觉成英文，只能当弱线索，必须用日文歌词或可信页面交叉验证。

如果需要临时关闭多窗口模式：

```powershell
py -3.11 -m app.cli batch-transcribe-compare .\videos --recursive --no-parallel-prompt-groups
```

## 输出文件

- `identified_results.csv`
- `unidentified_lyrics.csv`
- `batch_results.json`
- `lyrics_exports/<视频名>.txt`
- `视频名.openai_whisper.medium.srt`
- `_lyrics_compare/合并歌词.txt`
- `_lyrics_compare/screenshots/...`
- `_lyrics_compare/截图清单.txt`
- `_lyrics_compare/srt/...`
- `网页搜歌提示词.txt`
- `网页搜歌提示词_KOTATS_第01组.txt`、`网页搜歌提示词_sumic_第01组.txt`

失败或不稳定结果会额外导出：

- 原始歌词
- kana
- 搜索建议关键词

## 识别逻辑

- `top1_score >= success_threshold` => `identified`
- 分数不足但歌词可用 => `lyrics_only`
- 完全无有效结果 => `failed`
- `top1_score - top2_score < ambiguous_margin` 时，即使识别到歌，也会额外导出歌词

## 关键模块

- [app/cli.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/cli.py)
- [app/pipeline.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/pipeline.py)
- [app/db/build_index.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/db/build_index.py)
- [app/batch/result_writer.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/batch/result_writer.py)

## 常见问题

1. `demucs` 未安装怎么办？

项目会自动降级为直接使用原始音频继续后续流程，但识别稳定性会下降。

2. 旋律分支为什么没直接用 RMVPE 官方模型？

本版先保证本地可运行和接口稳定，RMVPE runner 已经留出入口，当前用 `librosa.pyin` 做基础 F0 提取。后续可以替换 [app/melody/rmvpe_runner.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/melody/rmvpe_runner.py)。

3. 为什么识别不到歌名？

这个工具默认依赖本地曲库，不连接在线曲库。曲库只有歌词时，歌词通道仍可工作；要提升命中率，需要补充更多本地歌词和参考音频。

4. 现在推荐用哪些模型？

当前建议默认只跑：

- `openai_whisper.medium`

它现在就是默认主力模型。当前版本更强调“人声分离 + 单模型稳定跑通 + 生成网页搜歌 prompt”。

5. 现在会额外产出哪些搜歌辅助文件？

`batch-transcribe-compare` 运行时，常用的搜歌提示词会直接发布到 `songfind.prompt_publish_root_policy` 指定的根目录；默认 `parent` 表示单个视频文件夹也发布到父目录，多文件夹发布到共同父目录。并行分组模式下，每个分组完成后对应 TXT/MD prompt 就会出现在根目录，不必等全部视频结束。低频产物保留在各任务目录的 `_lyrics_compare` 里：

- `_lyrics_compare/screenshots/...`
- `_lyrics_compare/截图清单.txt`
- `_lyrics_compare/srt/...`
- `网页搜歌提示词.txt`（只有单个 prompt 时，这就是可复制给网页 AI 的文件）
- `网页搜歌提示词_频道识别名_第XX组.txt`
- `Codex搜歌任务.md`（只有单个 Markdown prompt 时，这就是可交给 Codex 的任务文件）
- `Codex搜歌任务_频道识别名_第XX组.md`

其中：

- 1 首时，根目录的 `网页搜歌提示词.txt` 和 `Codex搜歌任务.md` 直接就是可复制的 prompt
- 2 首及以上会按每个 prompt 文件约 7 首自动拆分，并尽量均分每组工作量；转写层面使用单视频隐藏任务队列，同时运行数默认限制为 2
- prompt 文件数量不再硬限制为 8 组；限制的是每个 prompt 文件约包含 7 个视频的歌词，转写任务也不再按 prompt 分组捆绑
- prompt 文件会先以占位内容出现，避免长时间看不到文件；占位文件第一行会写 `本组搜歌提示词正在生成中，暂时不要发给 AI。`
- 如果已有正式 prompt，新的占位内容不会覆盖旧正式 prompt；旧 prompt 会在开始清理时归档到 `_旧搜歌提示词备份`，正式覆盖时也会二次备份
- 多文件夹模式会按文件夹顺序串行跑，避免多个文件夹同时占 GPU
- 选中文件夹入口不会自动展开父目录，不递归扫描子目录，并要求每个传入目录下直接有视频；如果目录还包含有视频的子文件夹，会按父目录拒绝，避免误跑整层 `E:\clip\a`
- 如需有意处理父目录下所有一级视频文件夹，请用 `run_parent_folder_transcribe.bat` 或 CLI 不加 `--require-direct-videos`
- 单文件夹和多文件夹模式都会把提示词集中发布到管理根目录，例如在 `E:\clip\a` 下生成 `网页搜歌提示词_KOTATS_第01组.txt` 和 `Codex搜歌任务_KOTATS_第01组.md`
- 拆分模式下根目录只放真正要复制给 AI 的 prompt 文件，不再额外生成索引 txt/md；内部索引仍保留在 `_lyrics_compare/网页搜歌提示词.txt` 和 `_lyrics_compare/Codex搜歌任务.md`
- 编号会全局连续，不会每个分组从 01 重新开始
- prompt 示例：7 首生成 1 个 prompt，14 首拆成 7+7，21 首拆成 7+7+7，28 首拆成 7+7+7+7，40 首拆成 7+7+7+7+6+6
- TXT prompt 会要求网页模型最终先输出主结果 `text` 代码块；若存在未确定项，再追加一个 `text` 代码块列出未确定文件。Markdown prompt 会要求 Codex 子智能体在主结果后补 `Verification` 表，方便主线程检查来源和置信度
- 用户补充未确定项后，prompt 会要求网页模型重新输出完整编号范围，保留已确认行并替换补充行，不能只输出补充的单项
- 术力口/VOCALOID 曲会优先要求原创曲和原始音源歌姬，例如 `秘蜜〜黒の誓い〜 - ひとしずくP feat. 鏡音リン・鏡音レン`
- prompt 会要求标准化官方歌名和歌手名：保留官方括号，删除非官方注音/罗马字/英文对照，按原唱或原曲作者优先，不把翻唱者或直播主误写成歌手
- 日本个人艺人有日文标准名时会优先使用日文名，例如 `MIKA NAKASHIMA` 规范为 `中島美嘉`；官方拉丁字母艺名或团体名则保留原大小写
- 来源、角色/声优或版本演唱名义可以作为尾部方括号进入主结果，例如 `歌名 - 歌手 [ゲーム XXX]`、`歌名 - 歌手 [角色名、声优名]`；方括号禁止用于网页名、引用编号、搜索证据或解释
- `僕のヒーローアカデミア`、`我的英雄学院`、`ヒロアカ`、`My Hero Academia` 相关歌曲不追加作品来源尾注，例如输出 `空に歌えば - amazarashi`，不输出 `[TVアニメ 僕のヒーローアカデミア]`
- `screenshots/...` 和 `截图清单.txt` 只提供辅助截图，不参与 OCR 和自动判断

## 本次相关文件清单

- [app/transcribe/multi_model.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/transcribe/multi_model.py)：批量转写主流程、单视频隐藏 worker 队列、主窗口进度回报、Windows Job Object 关闭联动、提示词按 `prompt_target_items` 拆分、分组 prompt 完成即发布、低质转写检测与有时间预算的自动重跑、单视频子进程超时/失败占位兜底、SRT/prompt 覆盖前备份，以及阻止占位 prompt 覆盖已有正式 prompt；会识别 `🐯` 噪声、短句循环和单字重复崩坏；与 `app.cli` 连接。
- [app/songfind/prompt_builder.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/songfind/prompt_builder.py)：生成给网页模型使用的搜歌 prompt；负责连续编号、主结果 `text` 代码块、未确定文件定位 `text` 代码块、用户补充后完整歌单重输、末尾空行、术力口原创曲、官方歌名/歌手标准化、官方括号保留、非官方补充删除、规范作品来源/角色声优/版本演唱名义方括号、`我的英雄学院` 相关歌曲不加作品尾注、角色歌格式，以及 `转写疑似崩坏` / `英文占比异常` 的质量提示。
- [app/songfind/comment_precheck.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/songfind/comment_precheck.py)：评论区时间戳预检；扫描根目录同名 ALE/EDL 对、按 ALE 视频 ID 分组、抓 YouTube 评论区/简介时间戳、判断 `comment_ok` / `needs_asr`，并生成单个网页版 GPT 预检大提示词。
- [app/cli.py](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/app/cli.py)：CLI 参数入口；支持父目录展开、多个文件夹串行处理、根目录 prompt 归档清理/命名/发布、`--targets-file`、`--language` 语言覆盖、`--parallel-prompt-groups`、`--no-parallel-prompt-groups`、`--direct-only`、`--require-direct-videos` 和内部子进程命令。
- [config.yaml](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/config.yaml)：默认启用并行 prompt 模式，并配置 prompt 每组目标数量、最多同时运行隐藏 worker 数、每个隐藏 worker 内部线程数、低质重跑次数/时间预算和单视频子进程超时阈值。
- [run_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_folder_transcribe.bat)：DOpus/拖拽选中文件夹入口；支持一次传入多个视频文件夹，按文件夹串行运行；支持 `--targets-file` 目标清单以避开 Windows 命令行路径转义问题；调用锁守卫做同批目标去重，并拒绝无直接视频的父目录。
- [run_files_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_files_transcribe.bat)：DOpus/拖拽单曲视频文件入口；支持一次传入多个视频文件，按文件列表运行转写；输出 `单曲搜歌提示词.txt`，prompt 不要求编号，只要求 `歌名 - 歌手`。
- [scripts/transcribe_lock_guard.ps1](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/scripts/transcribe_lock_guard.ps1)：批处理运行锁守卫；根据 targets 文件内容对应的锁目录记录 `owner_pid.txt`、`started.txt` 和 `targets.txt`，重复启动时先检查 owner PID 是否仍存活，死进程锁会自动清理，避免中断后同一文件夹一直“没反应”。
- [run_parent_folder_transcribe.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_parent_folder_transcribe.bat)：显式父目录入口；用于确认要处理 `E:\clip\a` 这类父目录下所有一级视频文件夹的场景。
- [run_comment_timestamp_precheck.bat](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/run_comment_timestamp_precheck.bat)：评论区预检入口；传入一个根目录，调用 `comment-timestamp-precheck` 生成 `网页版GPT评论预检大提示词.md`。
- [dopus_user_commands/日语歌曲批量转写_(当前文件夹).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲批量转写_(当前文件夹).ouc)：DOpus 通用安全用户命令模板；优先拖入项，其次选中文件夹，最后当前文件夹，并统一通过 `--targets-file` 调用 bat；内置 45 秒短锁，避免拖入多文件夹时重复弹窗；短锁 key 使用不溢出的浮点累加哈希，兼容长日文路径。
- [dopus_user_commands/日语歌曲批量转写_(选中文件夹).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲批量转写_(选中文件夹).ouc)：DOpus 选中文件夹/拖入文件夹用户命令模板；用 `command.files` 接收拖到按钮上的文件夹，用 `selected_dirs` 读取真实选中目录，并用不溢出的短锁拦截同批重复触发；实际安装位置是 `C:\Users\终焉\AppData\Roaming\GPSoftware\Directory Opus\UserCommands\`。
- [dopus_user_commands/日语歌曲单曲识别_(拖入文件).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲单曲识别_(拖入文件).ouc)：DOpus 单曲视频文件用户命令模板；用 `command.files` 接收拖到按钮上的视频文件，用 `selected_files` 读取真实选中文件，并调用 `run_files_transcribe.bat` 生成无编号 prompt。
- [dopus_user_commands/日语歌曲批量转写_(整层父目录).ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/日语歌曲批量转写_(整层父目录).ouc)：DOpus 整层父目录用户命令模板；用于有意跑完整层父目录，不用于普通多选文件夹。
- [dopus_user_commands/搜歌评论区预检并生成网页版GPT大提示词.ouc](/C:/Users/终焉/Documents/Codex/song_serch_lyrics/dopus_user_commands/搜歌评论区预检并生成网页版GPT大提示词.ouc)：DOpus 评论区预检用户命令模板；支持拖入一个根目录、选中一个根目录或当前面板目录，拒绝一次多个根目录，并调用 `run_comment_timestamp_precheck.bat`。

6. 为什么现在不走 API 自动搜歌？

当前实测下来，网页模型自己联网搜索的结果更稳。项目已经收口到“本地转写 + 输出通用网页 prompt”的流程，不再默认走 API 自动搜歌。

7. 遇到 `サウンドゥ ホドリ` 这类垃圾转写怎么办？

新版会自动判断这类输出为低质转写；其中 `🐯` 出现 2 次以上会触发低质重跑，但默认最多额外重跑 1 次，且首轮超过 120 秒会跳过重跑。你仍然可以保留当前 DOpus 按钮用法；如果已有旧提示词文件，需要重新跑对应文件夹或单独重跑问题视频所在分组，新的提示词才会替换掉旧垃圾文本。
