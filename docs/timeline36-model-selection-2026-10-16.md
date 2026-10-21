# Timeline36 ASR 模型阶段排名

> 最近更新：2026-10-17 23:08（Asia/Taipei）；已完成全候选复核、最终模型选择和生产入口切换，并补充双机调度开销核对。

## 最终模型选择与生产入口（2026-10-17 22:15 台北时间）

- **最终选择：Whisper-JA 760M，同一权重同时用于 Windows CUDA 与 Mac MPS。**在 29 个完成双机样本与官方歌词读音评分的排名配置中列第 1，综合参考分 78.01/100，F1 0.764（P 0.706、R 0.833），31 样本双机墙钟 3.79 分钟，按两端实测速率计算的 Timeline36 均衡 ETA 为 14.72 分钟。ETA 是参考估算，不是 186 首生产实跑承诺。
- Whisper-JA 760M 的原始配对回执只有 31 项（Windows CUDA 15、Mac MPS 16）；本地没有该模型完整 168/186 项运行回执。19:22 的 186/186 记录属于 Cohere-ASR-JA，不能当作 Whisper-JA 的全批结果；14.72 分钟是配对样本外推参考，不是完整运行实测。
- 全候选排名中第二名为 Cohere Transcribe 03-2026 GGUF Q8（76.40），第三名为 Cohere-ASR-JA 最新社区微调（74.83）。Whisper Small 的 73.04/100 与 186 项 36.31 分钟只作历史参照，不进入候选排名，也不作为质量真值。旧评分仍用于挑选与排序候选；本轮 GPT 盲搜成绩独立列示，不把旧分伪装成实际搜歌结果。:codex-annotation{index="1"}
- 本轮三模型八首盲搜记录中，Whisper-JA 760M、Cohere-ASR-JA 与 Cohere Transcribe Q8 均报告 8/8 找到目标；原始回答正文和搜索结果快照未完整留存，无法可靠复算 Top-1/Top-3，故此项是并列佐证，不能单独区分胜者。综合选择 Whisper-JA 依据是它在完整候选排名中的最高官方歌词读音分与可接受的实测吞吐，而不是 Small 相似度或 GPT 命中数。
- 选择同一模型部署到两端：旧 31 首测试在不同设备上分片，不能据此证明 Windows 与 Mac 应使用不同模型；当前证据不足以支持分机型模型分工。
- 生产路由已改为固定 `efwkjn/whisper-ja-760M@00daeaf3b79a85c5c52474147cc80b4370deae7f`。DOpus 主按钮和自动续跑、单文件/文件夹/父文件夹入口、CLI 默认、`config.yaml`、独立识别器的回退分支、Windows CUDA worker、Mac MPS worker 均使用此模型与 revision；Mac 已有模型文件和 MPS 环境，不重下权重、不逐轮传模型。任何权重或 revision 缺失都明确报错，不回退到 Small、Cohere 或 large-v3。Resolve 输出路径仍为 `E:\clip\a\%{Source Name}`。
- DOpus 活动工具栏 → 已安装 `全文件夹识别.ouc` → `run_comment_timestamp_precheck.bat` 的静态校验通过；BAT 主跑与自动续跑都显式固定模型、revision 所属 runtime 及 `E:\clip\a` 输出根。完整测试集 **588 passed，3 subtests passed**；DOpus 路由校验 `DOPUS_VALIDATION_OK commands=1`。Windows CUDA 为 torch 2.11.0+cu128、RTX 5070 Ti；Mac 权重与既有 MPS Python 文件已存在。
- 只完成代码、配置、模型文件和静态入口核验，用户尚未手动启动生产批次；因此这不是生产运行验收。没有重跑旧 186 项、旧 Q4Mix 的 15 项，也没有启动 Resolve、SOP 或 Biliup。
- 双端 worker 均按同 revision 的已测吞吐设定单曲预算 `max(15 秒, 预计秒数 × 2)`，只对真实超时重试一次；质量启发式只标注，不触发重识别。Whisper-JA 输出原生时间戳 token，但本项目尚无人工标注的时间边界误差验证。

## 历史检查点：ASR 复核与评分修订（2026-10-17 20:42 台北时间）

本节记录 20:42 的阶段状态；后续最终选型见上方。本节不代表当前生产配置。

### 186 项双机时长与分配

- 原始回执为 186/186 有转写、0 项待处理。任务集合为 Windows 127 项、Mac 59 项，交集 0、并集 186。
- 主 ASR 阶段：19:24:52.825–19:50:54.466，**26分01.641秒**。Windows 127 项于 19:28:17.788 结束，用时 **3分24.953秒**；Mac 59 项于 19:50:51.021 结束，用时 **25分58.188秒**。Windows 提前结束 **22分33.235秒**，这一轮明显被 Mac 分片拖住。
- 历史 manifest 的 mac.completed=186 是整批清理终态误写进主机计数；可信 Mac 计数是 remote_completed=59 和 59 个 attempted/evidence_task_ids。后续代码已修正为让整批终态归 coordinator。
- 实际音频时长分配为 Windows 33,981.114 秒（68.45%）、Mac 15,663.527 秒（31.55%）；对应实测速率分别为 165.7995 与 10.0524 音频秒/墙钟秒，相差 **16.49 倍**；按每端墙钟比 Mac 25:58.188 ÷ Windows 3:24.953 = **7.58 倍**。前者按音频量归一，后者是实际等待时间。当时 127:59 分工失衡，Windows 空闲而 Mac 继续处理。
- 当前代码已改为共享任务池，不再按历史比例把整批任务静态切开。协调器只在 Windows 内存中保留未领取任务；每台主机在批次结束后按本轮实测吞吐继续领取互斥批次，某一端结束后，存活端可领取剩余任务。历史速率只允许来自同模型、同设备且 30 天内的记录，用于选择首批大小；没有匹配记录时按冷启动音频预算启动。后续批次使用当前运行速率，不借用其他模型的速率。
- 这不是“每端先跑一首”：首批目标为约 120 秒的音频工作量，至少 2 项、最多 8 项，并限制在初始音频总量的约 25% 内；任务数下限可能使短歌样本的首批超过 120 秒音频。这个冷启动目标是音频秒数，不是墙钟秒数，也不是模型质量门槛。
- 双机没有“等两边 WAV 全部上传完才启动 ASR”的屏障。自动模式下，Mac 连通性探测和必要的旧远端任务目录清理现在在 Mac 自己的首批 worker 内执行；Windows 不等它，先启动本地 CUDA 批次。Mac 预检失败时，不上传音频，Mac 已领取但未完成的任务交给 Windows 兜底。`required` 模式仍保留先探测、不可用就立即失败的语义。探测的 SSH 连接超时参数是 8 秒，外层进程超时最多 13 秒；单条 SSH 清理命令上限 30 秒。
- Mac 的每个批次按“本地打包 → 上传 → 远端解包/推理/打包回传 → 远端清理 → 本地解包/清理”串行执行；下一批上传不会与上一批 Mac 推理重叠。因此，传输不能先验视为零开销。近期代码已在每批回执记录打包秒数、输入归档字节数、上传秒数与 MiB/s、远端往返秒数、清理秒数和总批次墙钟；旧 19:22 运行没有这些分项实测，不能用它证明传输可忽略。
- Mac 上传的是临时任务副本。远端 worker 退出时删除该批任务目录，Windows 侧也删除该批 transfer staging；源 WAV、已有 SRT 和 ASR 结果目录不会被这一步删除。每个任务在本轮共享池中只领取一次；若结果缺失，再按现有规则进入 Windows 兜底，不会因为切换批次而重新上传同一任务。
- 本模块唯一显式 `time.sleep` 是远端清理未确认时的 3 秒间隔，最多 3 次（累计最多 9 秒）；不是推理等待。该结论只针对 `app/transcribe/distributed.py`，不代表 DOpus 按钮或 Timeline SOP 其他脚本没有自己的等待。
- 这套批次调度尚未证明是最短墙钟方案：它仍串行化 Mac 自己的批次传输与推理。目标函数应是最小化两端完整端到端阶段的 `max(Windows 墙钟, Mac 墙钟)`，把 WAV 传输、模型启动/加载、推理、结果回传和清理都计入；下一步应按本轮实际每批成本决定是否预取下一批、是否继续给 Mac 分配工作，不能只看推理吞吐或把“动态”当成“高效”。
- 按本轮两端实测速率相加，186 项无调度开销吞吐下界为 49,644.641 ÷ (165.7995+10.0524) = 282.309 秒，即 **4分42.309秒**。当前单条超时规则使用此前同模型音频/推理秒数的滚动 RTF，按当前音频时长乘 2，下限 15 秒、最多重试 1 次。对一个 302.633 秒切片按冷启动参考 RTF 34.8038/1,828 计算，单次预算为 15 秒；一次重试最多另加 30 秒生成等待。因此理想吞吐下界加一轮重试预算为 **5分12.309秒，另加重启/加载时间**。这是明确假设下的算术下界，不是本轮实测或预计用时。
- Windows 127 条回执记录 0 次重试；Mac 汇总没有逐项重试计数，不能证明本轮是否对那一首执行了重试，也不能从 26分01.641秒中准确扣除一个慢歌耗时。Mac worker 文件晚于本轮启动时间，不能倒推当前重试代码在本轮全程已生效。

### GPT 的异常评价与六首难例

- 六首 Cohere SRT 全部存在。以下是 SRT 正文字符组成，能提示噪声，不能代替歌词准确率；英文也可能是原歌词。

  | 样本 | 歌曲 | Cohere 正文（日文/拉丁/标点） | Small 正文（日文/拉丁/标点） |
  |---|---|---:|---:|
  | V1-0013 | [空の青さを知る人よ](https://www.uta-net.com/song/274155/) | 515 / 0 / 776 | 513 / 42 / 0 |
  | V1-0046 | [今すぐKiss Me](https://www.uta-net.com/song/731/) | 184 / 963 / 221 | 318 / 226 / 24 |
  | V1-0092 | [群青](https://www.uta-net.com/song/290004/) | 545 / 413 / 341 | 690 / 0 / 0 |
  | V1-0109 | [渋谷川](https://www.uta-net.com/song/205636/) | 387 / 8 / 1,207 | 497 / 6 / 4 |
  | V1-0114 | [W-KEYAKIZAKAの詩](https://www.uta-net.com/song/227213/) | 366 / 0 / 1,200 | 547 / 8 / 0 |
  | V1-0149 | [Family Song](https://www.uta-net.com/song/234134/) | 273 / 0 / 1,163 | 375 / 0 / 0 |

- 当前官方歌词计分集与六首的交集只有 V1-0046《今すぐKiss Me》。该首 P/R/F1：当前 Cohere **0.380/0.706/0.494**，Whisper-JA **0.700/0.822/0.756**，Cohere Q8 **0.637/0.716/0.674**，Small 参考 **0.762/0.892/0.822**。这支持“Cohere 在这一首难例上精确率偏低”，但不能外推到另外五首或全批；Small 是参照，不是真值。
- GPT 所说的“41 个长重复异常、其中 28 个未警告”目前不能逐项复算。本地 quality_label_audit.json 对这 186 份输出使用另一套规则，标出 75 个 repeated_phrase、8 个 mixed_foreign_noise、5 个 low_japanese_ratio，共 88 个告警。两套异常定义不一致，不能直接比较 41 与 75；缺少 GPT 的逐样本清单，也无法验证其中 28 个是否漏报。六首正文都有日文字符，所以“完全没有日文内容”不成立；V1-0109、0114、0149 的正文标点占比确实很高。
- 31 样本总体分数中，Whisper-JA F1/P/R 为 0.764/0.706/0.833；Cohere Transcribe Q8 为 0.731/0.717/0.745；当前 Cohere 为 0.700/0.635/0.780。前两款值得继续比较，但六首难例目前只有 V1-0046 有官方真值分数。要据这六首决定生产替换，应让前三者在同一组六首上配对评分；不能把 Small 或标点占比当标准答案。

### 综合分修订

- 旧 70% F1 + 20% 速度 + 10% 完成率代理有问题：完成率不等于首轮稳定性，而且 Cohere 全批实跑显示短 ETA 不可靠。本版改为 **总分 = 80% × 官方歌词读音 F1 + 20% × 速度分 V**，V = 100/(1+Timeline36 ETA/80)。缺失数和重试次数单列，不换算成质量分。
- 候选 F1 来自同一批 30 首可评分单曲；速度分仍基于 31 样本吞吐 ETA，是阶段参考，不是 186 首实跑保证。Cohere 31 样本短 ETA 为 4.98 分钟，本轮 186 项旧分配下实际 26分01.641秒；新共享池代码尚未经全批实跑验证。因此新综合分是暂定比较，不据此宣布生产胜者。
- Whisper Small 按新公式为 73.04/100（F1 0.741、V 68.78），仍不参加候选排名。质量比较官方歌词读音；没有人工听审，也不把 Small 当真值。

### V3 GPT 链接数修复

本轮 GPT 回执中的 32 个链接是发布器缺陷：V3 大提示词已包含各视频内容，但发布器仍额外发布 30 个逐歌曲提示词分片；另外两项是 V3 大提示词和评论 JSON。scripts/publish_prompts_github.py 已修复：完整 V3 只发布这两项，legacy 模式仍保留单视频提示词。回归测试覆盖 V3 两链接与 legacy 发布；没有再次向 GitHub 或 GPT 发送内容。

## Whisper Small 31样本复核（2026-10-17 19:13 台北时间）

- 旧的31样本分数已撤下后重算。质量来源是首次生产运行归档：published_prompts/2026-10-15/20261015T025650_187781_Timeline36_43076/网页版GPT大搜歌提示词_V3.md，SHA-256 7f1eb9e691b606c43d7245af38347802a7d5a372ba0d55acdddd0bd311657b83。用户给的 GitHub raw 地址当前返回404；本次只依据项目内这个本地归档文件，不声称远端校验成功。
- 冻结清单31个 sample ID 全部找到，且每个转写标签都精确为 existing_srt.faster_whisper.small。其中30首单曲各有一份官方歌词真值；V1-0057_Ow8Nzfiad6k 是四曲串烧，对应四份整曲歌词，但没有可核验的逐曲分界，因此不把它硬算成一首单曲。计分分母为30首，不是31首。
- 按与候选榜相同的读音标准做逐首宏平均：P=0.6894，R=0.8010，F1=0.7410，读音 CER=0.4716。汉字/假名异写按读音归一；没有人工听审，结果是转写文本对官方歌词读音的自动比较。
- 全批范围：归档提示词含186项 Small 转写，但逐项官方歌词真值只覆盖冻结的31个样本 ID；因此不计算或外推186项全批 P/R/F1。186/186 的36.31分钟只作为整批耗时。
- 速度来自另一轮同模型生产实跑：18:26 运行的 Whisper Small 双机处理186/186项。任务主处理时间为19:10:40.985–19:46:59.291，即36.31分钟；wrapper ASR阶段从19:10:37计至19:46:59，为36.54分钟。表中采用36.31分钟主处理墙钟，不把31样本CUDA推理小计误当成生产时间。
- 参照综合分按本版公式计算：0.80×74.10 + 0.20×68.78 = 73.04。其中 F1 是官方歌词读音匹配的调和平均，V 是速度分；首轮重试数单列，不再用完成率代理稳定性。
- 复算明细见 run_artifacts/model_benchmark_20261016_011314/whisper_small_archived_prompt_31_rescore.csv 与 whisper_small_archived_prompt_31_rescore_summary.json；ASR质量总明细和汇总表已替换为本次结果。没有重跑ASR、没有启动Resolve、没有改生产配置。


## 历史选型与交接（截至 2026-10-17 18:30；排名已由本次复核更新）

- 当时旧公式下阶段榜为 Whisper-JA 760M 第1、Cohere Transcribe Q8 第2、Cohere-ASR-JA 最新社区微调第3；用户此前选择 Cohere-ASR-JA 是历史生产选择。本次只更新评分口径、排名和证据说明，没有切换生产模型；本节后续配置记录是当时交接，不代表本次在线验收。
- Cohere-ASR-JA 使用固定权重 revision `8f1794e22b802731bdbf8ce53ff08f96a5af2bb4`。已完成的 31 样本双机测试为 Windows CUDA 23/23、Mac MPS 8/8，31/31 均有转写；配对样本质量 F1 0.700、精确率 P 0.635、召回率 R 0.780。表中 1.24 分钟为该样本双机记录，4.98 分钟为吞吐均衡的 Timeline36 参考 ETA，不是 186 首整轮实跑结果。
- Whisper Small 旧分已作废并重算：31个指定音频条目全部在首次生产 V3 提示词中找到，且31项转写标签均为 existing_srt.faster_whisper.small。其中30首单曲可评分，另1段四曲串烧因没有可核验的逐曲边界不混入单曲分；读音宏平均 P=0.6894、R=0.8010、F1=0.7410，CER=0.4716。评分对照官方歌词读音，未做人工听审。
- 生产入口已改为 Cohere-ASR-JA：DOpus 全流程按钮的主运行和自动续跑、单文件/文件夹批量入口、CLI 默认与本地配置均固定到相同权重；Windows 指向已存在的 CUDA Transformers 环境，Mac 分发器复用已部署的 MPS 环境和权重。输入音频仍按既有流程传输，模型不逐轮传输。Resolve 输出模板没有改动。
- Cohere-ASR-JA 不提供原生歌词行时间戳，SRT 只能用整首覆盖 cue 保存文本，不能直接作为逐句字幕。若要字幕草稿，首选 Whisper-JA 760M：31/31 样本都有原生时间戳且通过结构检查；但本次没有人工时间边界真值，所以“有时间戳”不等于“字幕时间精确”。MOSS Q4Mix-v2 的时间戳覆盖审计只有 8 首，覆盖率 78.14%，也没有绝对边界误差验证。
- 生产配置已写入工作区，尚未由用户手动启动实际生产验证；模型选择和代码改动不冒充运行验收。用户接下来可手动跑生产按钮，回传日志后再对照启动回执确认实际模型、设备和耗时。

## 历史现场记录（2026-10-17 15:50；过期快照，仅作故障证据）

- Reazon CTC 四个分支已完成同一组双机配对，31/31 转写；30 首单曲使用同一官方歌词读音评分。其结果见下方 Reazon 分项和阶段排名。
- 本轮尝试以生产 Resolve worker 启动 Timeline 36 渲染：15:44:58 启动，15:45:02（4.07 秒）失败，错误为 `Resolve is not running with an open project`。虽有 Resolve.exe（PID 12696），Resolve Python API 的 `scriptapp("Resolve")` 未连接成功；没有 ALE/EDL 或新渲染回执，不能算渲染已开始。
- 15:49:26 用户从 DOpus 生产按钮再次启动 Timeline36。至 15:50:18，SOP lane 和 Resolve queue 仍分别停在 `running/starting` 与 `preparing`，队列没有 jobs，输出仍为原有 186 个文件；ResolvePython worker (PID 37232) 仍存活，没有 ALE/EDL ready receipt 或新成片。按目前证据，这是卡在 Resolve worker 初始化，尚无终态崩溃回执，但也没有开始渲染。ASR lane 尚未启动。
- 代码核验发现生产切换不能只改模型名：DOpus 按钮链最终调用 `run_comment_timestamp_precheck.bat`，其中 `--models`、`--primary-model` 和 `--remote-asr-model` 均写死 MOSS Q4Mix；Mac 分发器当前仅对 MOSS 走 MOSS C API，其他模型统一映射到 MLX Whisper worker。新胜者需适配并验证 Windows 与 Mac 的实际生产运行时，之后再核验按钮入口。
- 本次卡点发生在 ASR 开始前。Resolve worker 调用 `dvr.scriptapp("Resolve")` 等 API 时没有单次调用超时；180 秒外层重连期限无法中断一条尚未返回的 API 调用。不能把该卡点归因于 ASR 模型，也不能把当前状态标成渲染已运行。
- Resolve MCP 状态请求在本地 5 秒调用上限内未返回；没有再次等待其内部 60 秒。E:\clip\a 当前可见 186 个 V1 MP4、合计约 34.46 GiB，最新写入为 14:11；这只能证明已有成片，不证明 15:45 有渲染负载。
- Cohere Transcribe 03-2026 官方 revision 仍未下载/运行：官方 HF 仓库访问受限，现有 ModelScope 镜像哈希不匹配，镜像和第三方 Q8/ONNX 结果分别记录，不能冒充官方权重。Cohere-ASR-JA-Lite 有 CUDA 输出；attempt05 的 Mac MPS 端发生 Metal 原生崩溃，因此目前没有有效双机结果。
- 2026-10-17 18:30现场快照（历史状态，非当前状态）：当时模型推理进程为空。之后已有 Whisper Small 186/186项双机整批记录，见本节Small参照行；旧磁盘余量不再作为当前数据。
- Small 质量复核现已改用归档大提示词中的既有转写；本次不补跑 23 CUDA + 8 MPS 的 Small 双机参考，具体分数和时间口径见文首补订及总表。

### Reazon CTC 家族（2026-10-17 本轮配对）

同一冻结 31 样本；Windows CUDA 23 首、Mac MPS 8 首，样本互不重叠。质量为 30 首单曲官方歌词日语读音宏平均，多歌混剪不计分。
- Reazon Japanese Zipformer：CUDA 23/23 + MPS 8/8，31/31；双机墙钟 1.02 分钟；Timeline36 均衡 ETA 6.17 分钟；P 0.731、R 0.500、F1 0.594。
- Reazon Japanese Zipformer BPE：CUDA 23/23 + MPS 8/8，31/31；双机墙钟 1.02 分钟；Timeline36 均衡 ETA 6.15 分钟；P 0.698、R 0.434、F1 0.535。
- Reazon Japanese HuBERT CTC：CUDA 23/23 + MPS 8/8，31/31；双机墙钟 0.51 分钟；Timeline36 均衡 ETA 3.07 分钟；P 0.632、R 0.577、F1 0.604。
- Reazon Japanese HuBERT BPE：CUDA 23/23 + MPS 8/8，31/31；双机墙钟 0.51 分钟；Timeline36 均衡 ETA 3.06 分钟；P 0.641、R 0.564、F1 0.600。
- HuBERT CTC attempt03 的 Mac 端缺少 preprocessor_config.json，属于部署同步故障；attempt04 逐文件 SHA 校验并补齐配置后完成配对。attempt03 不参与计时或模型分数。
- 四组音频复制均为 0 B。HuBERT CTC 补传配置 82,330 B；HuBERT BPE 首次传权重 386,895,632 B。
- Resolve 输出路径保持 E:\clip\a\ 来源名目录。API 回读当前返回空项目状态；本轮通过 13:35 的任务界面回执、Resolve 进程和 13:46 后的生产输出文件时间戳证明实际渲染与 ASR 重叠。

<!-- paired-stage-snapshot:end -->

历史排名快照：2026-10-17 18:30（Asia/Taipei）。表中 29 个配置完成 31 样本双机分片与官方歌词读音评分；未完成候选没有被打零分，也不在名次中。当时阶段交接选用第 3 名 Cohere-ASR-JA；该决定现已由本文顶部的最终选型替代。完整候选池记录见 [阶段计划](asr-candidate-phase-plan-2026-10-17.md) 与 `run_artifacts/model_benchmark_20261016_011314/full_candidate_cuda_rerun_matrix.csv`。

## 历史评测检查点（2026-10-17 17:38（Asia/Taipei））

- attempt07 因运行时错误 0/31，无排名效力；attempt08 已完成 Cohere-ASR-JA-Lite 的真实双机配对，31/31 首轮有文本。
- 实测配对墙钟 8.88 分钟；全 186 首预计时间分开报告：吞吐均衡理想 ETA 25.50 分钟；保持本次固定 23 CUDA + 8 MPS 分区则约 53.55 分钟。31 首样本等分没有实际跑整条 Timeline36。
- 官方歌词读音质量：P 0.615、R 0.704、F1 0.657；阶段综合分 71.14/100，第 8 名。30 首单曲计分、1 段多歌混剪不计分；Small 仍只作旁证。
- Mac 第 3、5 首高于按既往累计吞吐计算的单首 2x 参考预算，但均有完整转写；attempt08 没实施中断/重试，故实际重试为 0，报告保留这两次超预算事实。模型不输出原生时间戳。

## 设备与评测数据快照（2026-10-17 17:38）

- Reazon 成绩和权重传输字节数见上方配对快照及下方排名表；输入 WAV 沿用已有路径，没有逐模型复制音频。
- Windows RTX 5070 Ti 可用 CUDA 环境和 LFM2.5 的本机权重缓存均已存在。Mac MPS 可用，但当前 ASR venv 没有 liquid-audio；独立部署准备正在进行，不改动 FunASR 等现有环境。
- 当前配对评测不启动 Small。Whisper Small 仍只作为旁证行，不作为歌词质量真值或生产排名基准。

## 评分与时间口径

质量分按官方歌词读音精确率 P 与覆盖召回率 R 的调和平均 F1=2PR/(P+R) 计算，同音异字按读音匹配。综合分为 80%×(100×F1)+20%×V，V=100/(1+Timeline36 ETA/80)。完成率、缺失和重试次数单列，不计入综合分。Small 不参与候选排名；其质量来自首次生产 V3 提示词中的31个指定样本（30首可评分单曲 + 1段四曲串烧排除），186/186项36.31分钟只作实测速度参照。时间戳精度另列，不进入搜歌分。

“31 首双机墙钟”是候选模型样本并行期间实际经过的时间；Small 参照行另列186项整批实测。候选 ETA 由双端吞吐计算，仍是阶段估计；本次 Cohere 186项旧分配实测26分01.641秒证明旧短 ETA不能当全批保证。Timeline36音频总量为827.411分钟；80分钟只作为速度分变换刻度，不是淘汰线。

## 已完成配对候选排名

下表的29个排名配置均完成31样本双机分片，P/R/F1来自同一批30首可评分单曲。Whisper Small另列为不排名参照：质量来自首次生产V3提示词的31个指定条目（30首单曲计分），速度来自另一轮186/186双机整批实测36.31分钟；跨运行参照分不与候选名次混排。候选的Timeline36短ETA仍是吞吐参考，不是整批实跑。

| 排名 | 模型 | 新综合分 /100（暂定） | 官方歌词读音质量（F1；P/R） | 双机样本实测墙钟 | Timeline36 短 ETA / 速度分 | 覆盖与重试证据（不计分） |
|---:|---|---:|---|---:|---|---|
| 1 | Whisper-JA 760M | **78.01** | 0.764；P 0.706 / R 0.833 | 3.79 分钟 | 14.72 分钟 / 84.5 | 31/31 首轮，0 次有记录重试 |
| 2 | Cohere Transcribe 03-2026 GGUF Q8（社区转换） | **76.40** | 0.731；P 0.717 / R 0.745 | 2.22 分钟 | 9.31 分钟 / 89.6 | 31/31 首轮，0 次有记录重试 |
| 3 | Cohere-ASR-JA 最新社区日语微调 | **74.83** | 0.700；P 0.635 / R 0.780 | 1.24 分钟 | 4.98 分钟 / 94.1 | 31/31 首轮，0 次有记录重试；186项实测26:01.641，旧分配127/59；Mac逐项重试数缺失 |
| 4 | MOSS Q4Mix-v2（不完整） | **72.09** | 0.775；P 0.733 / R 0.822 | 25.53 分钟 | 78.50 分钟 / 50.5 | 30/31 首轮，1 次有记录重试 |
| 5 | Cohere-ASR-JA v0.1（社区日语微调） | **71.02** | 0.654；P 0.589 / R 0.734 | 1.42 分钟 | 5.57 分钟 / 93.5 | 31/31 首轮，0 次有记录重试 |
| 6 | Cohere-ASR-JA-Lite 社区日语低秩版 | **67.73** | 0.657；P 0.615 / R 0.704 | 8.88 分钟 | 25.50 分钟 / 75.8 | 31/31 首轮，0 次有记录重试 |
| 7 | Reazon Japanese HuBERT CTC | **67.58** | 0.604；P 0.632 / R 0.577 | 0.51 分钟 | 3.07 分钟 / 96.3 | 31/31 首轮，0 次有记录重试 |
| 8 | Reazon Japanese HuBERT BPE | **67.26** | 0.600；P 0.641 / R 0.564 | 0.51 分钟 | 3.06 分钟 / 96.3 | 31/31 首轮，0 次有记录重试 |
| 9 | SenseVoiceSmall (FunAudioLLM; 与 Whisper Small 不同) | **67.15** | 0.604；P 0.684 / R 0.540 | 0.86 分钟 | 4.98 分钟 / 94.1 | 31/31 首轮，0 次有记录重试 |
| 10 | Reazon Japanese Zipformer | **66.09** | 0.594；P 0.731 / R 0.500 | 1.02 分钟 | 6.17 分钟 / 92.8 | 31/31 首轮，0 次有记录重试 |
| 11 | Kotoba-Whisper v2.0 | **65.94** | 0.608；P 0.612 / R 0.604 | 4.87 分钟 | 12.47 分钟 / 86.5 | 31/31 首轮，0 次有记录重试 |
| 12 | ReazonSpeech NeMo v2 | **61.87** | 0.644；P 0.697 / R 0.599 | 18.12 分钟 | 74.56 分钟 / 51.8 | 23/31 首轮，8 次有记录重试 |
| 13 | BuzzASR Japanese | **61.65** | 0.570；P 0.698 / R 0.481 | 5.32 分钟 | 19.71 分钟 / 80.2 | 31/31 首轮，0 次有记录重试 |
| 14 | Reazon Japanese Zipformer BPE | **61.37** | 0.535；P 0.698 / R 0.434 | 1.02 分钟 | 6.15 分钟 / 92.9 | 31/31 首轮，0 次有记录重试 |
| 15 | OmniASR CTC-300M v2 | **60.02** | 0.509；P 0.536 / R 0.484 | 0.91 分钟 | 2.89 分钟 / 96.5 | 31/31 首轮，0 次有记录重试 |
| 16 | OmniASR LLM-300M v2 | **56.18** | 0.543；P 0.515 / R 0.574 | 13.20 分钟 | 45.63 分钟 / 63.7 | 31/31 首轮，0 次有记录重试 |
| 17 | Qwen3-ASR-1.7B | **53.61** | 0.556；P 0.613 / R 0.509 | 29.64 分钟 | 95.19 分钟 / 45.7 | 31/31 首轮，0 次有记录重试 |
| 18 | OmniASR CTC-1B（独立官方权重） | **53.12** | 0.428；P 0.558 / R 0.348 | 1.53 分钟 | 4.75 分钟 / 94.4 | 31/31 首轮，0 次有记录重试 |
| 19 | Qwen3-ASR-1.7B-JA 专名版 | **51.51** | 0.511；P 0.653 / R 0.420 | 30.60 分钟 | 70.57 分钟 / 53.1 | 31/31 首轮，0 次有记录重试 |
| 20 | Ruby-ASR-1.7B Subtitle | **44.71** | 0.447；P 0.698 / R 0.329 | 36.67 分钟 | 98.71 分钟 / 44.8 | 31/31 首轮，0 次有记录重试 |
| 21 | Ruby-ASR-1.7B Verbatim | **43.10** | 0.429；P 0.660 / R 0.317 | 39.87 分钟 | 102.25 分钟 / 43.9 | 31/31 首轮，0 次有记录重试 |
| 22 | OmniASR CTC-1B v2 | **40.69** | 0.277；P 0.319 / R 0.245 | 1.56 分钟 | 6.35 分钟 / 92.6 | 31/31 首轮，0 次有记录重试 |
| 23 | Qwen3-ASR Anime-Galgame 1.7B | **39.89** | 0.384；P 0.570 / R 0.289 | 33.72 分钟 | 94.39 分钟 / 45.9 | 31/31 首轮，0 次有记录重试 |
| 24 | OmniASR CTC-300M（独立官方权重） | **39.66** | 0.255；P 0.497 / R 0.172 | 1.17 分钟 | 3.09 分钟 / 96.3 | 31/31 首轮，0 次有记录重试 |
| 25 | Cohere Transcribe 03-2026 官方权重 | **26.03** | 0.102；P 0.200 / R 0.068 | 4.09 分钟¹ | 9.53 分钟 / 89.4 | 31/31 有文本；0 次样本级重试 |
| 26 | Fun-ASR Nano-HF 2512 官方 HF | **17.21** | 0.053；P 0.093 / R 0.038 | 7.70 分钟 | 43.32 分钟 / 64.9 | 30/31 首轮，1 次有记录重试 |
| 27 | Qwen3-ASR-0.6B | **13.73** | 0.035；P 0.092 / R 0.021 | 26.23 分钟 | 66.36 分钟 / 54.7 | 31/31 首轮，0 次有记录重试 |
| 28 | Qwen3-ASR Anime-Galgame 0.6B | **11.05** | 0.011；P 0.705 / R 0.005 | 23.72 分钟 | 77.30 分钟 / 50.9 | 31/31 首轮，0 次有记录重试 |
| 29 | VocalParse | **9.31** | 0.079；P 0.058 / R 0.122 | 122.43 分钟 | 455.07 分钟 / 15.0 | 31/31 首轮，0 次有记录重试 |
| 参照 | Whisper Small（不排名） | **73.04** | 0.741；P 0.689 / R 0.801（30首单曲计分；第31个样本为无逐曲边界的四曲串烧，排除） | 186/186项整批：36.31分钟 | 186/186项整批：36.31分钟 / 实测速度分 68.8 | 186/186有结果；33条Windows重试告警，Mac逐项重试数未汇总 |

¹ 4.09 分钟含一次首样本前 CUDA 模型加载错误与恢复。Mac 推理于 18:02:12 结束，CUDA 有效推理从 18:02:35 才开始，故两端有效推理没有重叠；本数只作端到端准备/处理记录，不当作双机实测速度。Small 的 3.48 分钟旧报告值不能从其原始 JSONL 重现：原始逐项推理合计为 3.16 分钟、首末记录跨度为 2.94 分钟，且两者都不包含完整生产流程。

### 旧 186 项 Q4Mix 运行记录

首轮耗时 **79.45 分钟**，186 项中 171 项通过门禁；另有 14 项已生成带时间戳 SRT、只是被质量启发式标弱，1 项没有可用 SRT。后续 attempt 2–6 又把这 15 项全部重新派发，没有增加可接受结果。六次 attempt 的处理时长合计 **117.55 分钟**，整轮墙钟 **128.17 分钟**，最终仍有 15 项未通过，因此这不是 79 分钟完成的成功记录；128.17 分钟只是观察到的未完成时长。旧流程没有重试次数上限，不能给出有限的最坏总时长；这不是“估算 99,999 小时”，也不能把 128.17 分钟当作完成时间。重复派发来自门禁把“有输出但质量标签弱”当成“输出缺失”；旧 15 项本轮不重跑。逐条证据和原始计时见[运行证据审计](timeline36-asr-evidence-audit-2026-10-16.md)。

## MOSS Transcribe-Diarize 运行结论（不重跑）

- attempt01 于 03:05:18 启动。T+10（03:15:18）时 Windows 11/15、Mac 2/16；按当时实测速率计算的 Timeline36 ETA 为 116.82 分钟，超过 80 分钟参考线，正确动作应是当时停止。我没有停止，任务又拖了数小时；最终仅完成 Windows 15/15、Mac 12/16，共 27/31，不是完整候选成绩。
- attempt02 于 06:18 在 Resolve 未渲染时启动，用户要求后停止；8 条回执不作有效负载成绩。
- MOSS Transcribe-Diarize 本阶段按速度筛选失败记录，不再启动。它与总榜中的 MOSS Q4Mix-v2 是不同候选；Q4Mix-v2 的既有 31 样本成绩仅保留为历史结果，不重跑旧 186 项或其中 15 项。

## Parakeet CTC 1.1B JA 运行结论（T+15 速度筛除）

- 首次启动因 NeMo 环境错误于 08:31:57 终止，0 首输出；修正隔离环境后，attempt02 于 08:33:50.898 启动，RTX 5070 Ti CUDA 23 首 + Mac MPS 8 首，样本互不重叠，音频复制 0 字节。
- 08:49:07.131（T+15.27）时完成 22/31（CUDA 14/23、MPS 8/8）；按已完成音频吞吐计算 Timeline36 ETA 为 131.15 分钟，超过 80 分钟参考线，监督器当即停止双端进程。此候选不继续跑余下样本，也不重跑旧任务。
- 对 22 条已有输出离线计分，其中 21 条属于可评分单曲：官方日语读音精确率 0.5581、覆盖召回率 0.3669、F1 0.4427。该分数是部分样本快照，不是完整 31 首排名成绩；Parakeet 不进入排名表。模型在两端使用同一仓库修订 `81b954e9d79da985572028fbe42a7e3c93313dfd`，Windows 权重 SHA256 `323c75f869d1e74b2182672017b1c51d05b217f0ba561aae8737bdfc379c59f2`。
- Parakeet 基础版和 GAL 版均已按 T+15 速度筛除，不再重跑。下一项为 ReazonSpeech NeMo v2；继续使用冻结样本、Windows CUDA 23 + Mac MPS 8 分配和共享 Mac 音频路径。

## 尚未纳入总榜

矩阵共记录 35 个独立权重/微调候选；未完成完整双机质量排名的项目保留在这里，不赋零分。部署格式对照在独立权重阶段之后进行。

| 独立权重候选 | 当前回执 |
|---|---|
| fun_asr_nano_2512_modelscope (fun_asr_nano_2512_modelscope) | paired_complete; Windows CUDA 15/15 + Mac MPS 16/16; verified disjoint input SHA union 31/31; pair wall 19.512 min; no native timestamps |
| fun_asr_mlt_nano_2512 (fun_asr_mlt_nano_2512) | speed_screen_failed_partial |
| moss_transcribe_diarize (moss_transcribe_diarize) | Windows CUDA 15/15; Mac MPS 9/16; union 24/31; same revision and weight SHA; balanced ETA 124.86 min is throughput estimate only. |
| cohere_transcribe_03_2026 (cohere_transcribe_03_2026) | not_run |
| lfm2_5_audio_1_5b_jp (lfm2_5_audio_1_5b_jp) | CUDA 31/31 exists but is not a dual-machine paired result; Mac MPS deployment and paired timing pending |
| parakeet_ctc_1_1b_ja (parakeet_ctc_1_1b_ja) | attempt02 terminal 2026-10-17T08:49:07.922+08:00; speed cutoff; CUDA 14/23 + MPS 8/8, union 22/31; T+15.27 Timeline36 ETA 131.15 min; 21 scoreable samples P/R/F1 0.5581/0.3669/0.4427; excluded from complete ranking |
| parakeet_ctc_1_1b_ja_gal (parakeet_ctc_1_1b_ja_gal) | attempt01 speed_cutoff; 15.36 min elapsed; CUDA 15/23 + MPS 8/8, union 23/31; Timeline36 ETA 125.73 min; weights SHA256 verified both hosts; audio copied 0 bytes |
| omniasr_llm_300m (omniasr_llm_300m) | attempt03: Windows CUDA 23/23 + Mac MPS 5/8, union 28/31; wall 15.35 min; T+10 ETA 76.94 min; T+15 ETA 99.68 min; stopped by 80-min speed screen; quality unscored and not rank-eligible; 0 audio copied |

未完成部署对照：23 项；清单和权重父项见 full_candidate_cuda_rerun_matrix.csv。

- moss_q8mix → moss_transcribe_diarize：available；not_run
- moss_f32 → moss_transcribe_diarize：available；not_run
- fun_asr_nano_2512_hf → fun_asr_nano_2512：available_hash_verified_21_files；paired_complete_with_runner_error; Windows CUDA 15/15 + Mac MPS 16/16; disjoint union 31/31; pair wall 14.448 min; combined-throughput Timeline36 reference 46.786 min; phonetic CER 1.0900 P 0.0970 R 0.0356 F1 0.0521; 2 Mac timeout retries both succeeded; Mac wrapper exit 1 after all rows due terminal-summary NameError; no failed or missing samples
- fun_asr_nano_2512_vllm → fun_asr_nano_2512：verify repository revision and files；not_run
- fun_asr_nano_2512_gguf_q4 → fun_asr_nano_2512：verify repository revision and files；not_run
- fun_asr_nano_2512_gguf_q5 → fun_asr_nano_2512：verify repository revision and files；not_run
- fun_asr_nano_2512_gguf_q8 → fun_asr_nano_2512：verify repository revision and files；not_run
- qwen3_asr_0_6b_gguf_q4 → qwen3_asr_0_6b：verify repository revision and files；not_run
- qwen3_asr_0_6b_gguf_q8 → qwen3_asr_0_6b：verify repository revision and files；not_run
- qwen3_asr_0_6b_onnx_int4 → qwen3_asr_0_6b：verify repository revision and files；not_run
- qwen3_asr_1_7b_gguf_q4 → qwen3_asr_1_7b：verify repository revision and files；not_run
- qwen3_asr_1_7b_gguf_q8 → qwen3_asr_1_7b：verify repository revision and files；not_run
- qwen3_asr_1_7b_onnx_int4 → qwen3_asr_1_7b：verify repository revision and files；not_run
- cohere_asr_ja_gguf_f16 → cohere_asr_ja：verify repository revision and files；not_run
- cohere_asr_ja_gguf_q8 → cohere_asr_ja：verify repository revision and files；not_run
- cohere_asr_ja_gguf_q6 → cohere_asr_ja：verify repository revision and files；not_run
- cohere_asr_ja_gguf_q4 → cohere_asr_ja：verify repository revision and files；not_run
- lfm2_5_audio_1_5b_jp_gguf_q8 → lfm2_5_audio_1_5b_jp：verify repository revision and files；not_run
- lfm2_5_audio_1_5b_jp_gguf_q4 → lfm2_5_audio_1_5b_jp：verify repository revision and files；not_run
- parakeet_ctc_1_1b_ja_gal_gguf → parakeet_ctc_1_1b_ja_gal：verify repository revision and files；not_run
- reazonspeech_nemo_v2_gguf → reazonspeech_nemo_v2：verify repository revision and files；not_run
- kotoba_whisper_v2_1_punctuation → kotoba_whisper_v2_0：verify repository revision and files；not_run
- cohere_transcribe_03_2026_onnx_int8 → cohere_transcribe_03_2026：downloaded at pinned revision; four model files SHA256-verified；attempt03 outputs complete: Windows 15/15, Mac 16/16, disjoint union 31/31; 26 complete and 5 token-capped partial; 0 failed; paired wall 22.013 min; quality eligible, timing rank-ineligible due to 42.3 sec pytest overlap; one clean timing pair still required

Cohere 官方 Transcribe 仓库仍有访问门控；已有 ModelScope 镜像哈希与官方 HF 修订不一致，因此镜像不能冒充官方权重。Cohere-ASR-JA-Lite 已由作者定制低秩引擎完成 attempt08 配对并进入当前排名；其均衡 ETA 25.50 分钟是速度参考，不代表本次固定 23:8 分片只需该时长。

## 下一步

- 本轮评测与代码选型收尾：不续跑 MOSS、不重跑 Small、不追加其他候选。生产配置已切到 Cohere-ASR-JA 固定 revision；用户按原有 DOpus 生产按钮手动运行后，再用新鲜日志回执核实模型和设备。此处保留这一运行验收待用户提供结果，不把它写成已经在线验证。
- 如需逐行字幕，单独评估 Whisper-JA 760M 的人工时间边界误差；本报告现有的原生时间戳结构检查不足以证明字幕时轴准确。
## 存储事故核算（2026-10-17 05:48 台北）

- G 盘模型评测目录下 15 个 Resolve 测试输出目录共占 **511.308 GiB**，包含 1,918 个 MP4；这些目录中没有日志或非 MP4 文件。测试输出多轮另存，造成大量重复媒体文件。这是本轮评测的额外渲染产物，不是 SRT 文本。
- E:\clip\A 当前有 186 个视频、34.65 GiB。G 盘 render_output 也有 186 个同名视频，其中 185 个字节数相同；另一轮完整输出有 186 个同名视频，其中 180 个字节数相同。这里只做了文件名与字节数比较，没有声称全文件哈希完全一致。
- G 盘 asr_candidate_bench 约占 127.79 GiB，主要是模型权重缓存、下载缓存与运行环境；results 目录约 0.031 GiB，candidate_results 约 4.832 GiB。
- 根因是模型/重跑压力任务使用独立的 G 盘渲染输出目录并保留旧轮次，没有遵循 Resolve 生产输出模板 E:\clip\a\%{Source Name}，也没有限制测试渲染副本的保留量。这是配置与产物清理错误；用户不应为此删除生产文件。
- 本次尝试删除 G 盘测试渲染目录被系统安全策略拦截，未删除任何文件；当时 G 盘可用空间仍为 6.78 GiB。E:\clip\A 未被修改。




## 2026-10-17 第二批四首实际搜歌盲测（21:43，Asia/Taipei）

本节追加 GPT 按第一批结果要求增加的四首样本。ASR 输出用匿名甲/乙/丙提交，提示中不含标题、歌手、视频标题或 ID；音频输入是同卷 NTFS 硬链接，未复制音频。四首合计 908.100 秒。样本为：

| 样本 | 曲目 |
|---|---|
| V1-0149 / CASE_E | Family Song |
| V1-0013 / CASE_F | 空の青さを知る人よ |
| V1-0046 / CASE_G | 今すぐKiss Me |
| V1-0058 / CASE_H | 蛍 |

### CUDA 推理回执

三款模型均在 RTX 5070 Ti CUDA 上完成 4/4，使用同一组音频哈希：

| 模型 | 本批墙钟 | 完成 | GPU / 版本 |
|---|---:|---:|---|
| Whisper-JA 760M | 9.620 秒 | 4/4 | CUDA；revision 00daeaf3b79a85c5c52474147cc80b4370deae7f |
| Cohere-ASR-JA 最新社区日语微调 | 15.965 秒 | 4/4 | CUDA；revision 8f1794e22b802731bdbf8ce53ff08f96a5af2bb4 |
| Cohere Transcribe 03-2026 GGUF Q8 社区转换 | 12.443 秒 | 4/4 | CUDA；revision 4e98a8c31c95a92d651e60e3bfae4fe29fc6e026 |

以上是这四首单独批次的运行墙钟，不是 31 首或 Timeline36 的生产 ETA，也没有把首次模型加载条件统一成可直接比较的性能榜。Q8 首次启动因未显式给出 30 秒分块参数而进入自动 VAD 初始化并报错，没有有效输出；修正参数后 attempt02 四首完整、exit 0、无自动重试。Q8 权重和 CrispASR CUDA 运行包在本地已存在，本轮没有下载模型或音频。

### GPT 盲搜返回

GPT 对三份匿名结果的最终识别均报告 4/4 找到目标歌曲。桥的 HTTP 200 提交回执只证明提示已提交，不包含 GPT 回答正文；下表是我在对应答复页读回后整理的摘要。原始搜索结果页没有持久化，故将命中数标为 GPT 报告值，不把其自述位置冒充独立核验的 Top-k。按提示词搜索组计数，第二批分别为：

| 模型 | 最终找到 | 搜索组数（E/F/G/H） | 审核备注 |
|---|---:|---:|---|
| Whisper-JA 760M（匿名甲） | 4/4 | 2 / 1 / 2 / 2，共 7 | 未发现把“歌詞”等 ASR 外通用词追加到查询中的违规；结果位置没有独立、可复现的检索快照。 |
| Cohere-ASR-JA（匿名乙） | 4/4 | 2 / 1 / 2 / 2，共 7 | CASE_E 有一个查询在 ASR 词句外追加了通用词“歌詞”；因此该次搜索不能作为严格“只凭 ASR 文本”的证据，其他六组符合。 |
| Cohere Transcribe Q8（匿名丙） | 4/4 | 1 / 1 / 1 / 2，共 5 | CASE_G 首次结果是翻唱，原唱 LINDBERG 据 GPT 报告排在结果第 5；CASE_H 首次来源不可靠，第二组才找到官方歌词页。故 5 组不能简单等同于 4 次可靠首击。 |

第一批四首的 GPT 答复也报告三款模型各 4/4；桥只保存了提交回执，第一批答复正文同样未归档。两批合看，三款均为 8/8 的 GPT 报告识别记录。但样本是刻意挑选的困难案例，不是随机抽样；二元“最终能否找到”出现天花板效应，无法据此估计全 Timeline36 的搜索成功率。搜索组数只是查询成本参考，不等于 Top-1/Top-3 排名分。GPT 对部分结果位置的描述互相矛盾，缺少可独立复现的搜索结果快照，因此本节不伪造正式 Top-k 分数。

### 与原阶段排名合看

原 31 首官方歌词读音分仍可用于候选筛选和综合参考，但不冒充这次 GPT 实际搜歌结果：Whisper-JA 760M 的 F1 为 0.764、Q8 为 0.731、Cohere-ASR-JA 为 0.700；本轮 GPT 两批的最终搜到数均为 8/8。现有证据支持 Whisper-JA 760M 仍是这三者中最稳妥的评测领先候选；Q8 在第二批用更少搜索组找到目标，但存在翻唱/来源可信度问题；Cohere-ASR-JA 有一次查询超出纯 ASR 线索约束。第二批没有改变官方读音计分，也不足以单独决定生产切换；当前生产配置不在本次盲测中改动。

可核验回执：stage1 与 stage2 的 GPT 提交状态、模型标签映射和提交时间分别见本目录的 gpt_submission_receipts.json、stage2/gpt_submission_receipts.json；ASR 每首耗时与设备见 whisper_ja_760m.jsonl、cohere_asr_ja.jsonl、stage2/q8_results_attempt02/stage2_run_summary.json。第二批 WAV 哈希与原路径见 stage2/stage2_input_manifest.json。

## 双机分配算法修正（2026-10-17）

先前仓库版本确实使用了“每端先跑一小批、剩余任务留在共享池”的动态调度；更早的改动把它退化成按历史吞吐比例一次性固定分片，并错误地把固定分片描述成优化。这里更正这项记录。

本次实现面向**最短双机完工时间**，而不是为了“动态”而动态。旧实现让每端先跑单独一项；这会让 Mac 为极小批次单独打包、传输并启动 worker，固定开销占比过高，现已改为两端并行启动成批任务。若有同一模型修订、同一设备且最近 30 天内的历史吞吐，只用它估算首批约 2 分钟墙钟工作量；它不决定总量比例，也不替代本轮速度。没有匹配历史时，每端首批按约 120 秒音频量组成；任务队列允许时首批至少两项。首批音频目标原则上不超过初始队列的四分之一，最小任务数可能在小队列中超过此目标；较长任务留在共享池。这里的 2 分钟是批次大小估算，不是等待时间。

两端首批同时启动，不设置“等两端都结束再计算”的会合点。每个端点完成自己的首批后立即记录本轮吞吐并领取下一批；快的一端因此可以在慢的一端仍运行时接走共享任务。后续批次按本轮设备吞吐和 Mac 传输、启动、模型加载及结果回传开销自适应调整，工作量目标约为 2–5 分钟墙钟，每批最多 64 项。这样用较大的首批摊薄远端固定开销，同时保留共享尾队列用于实时重平衡。

领取批次时，两端按预计处理时间而不是任务数量折算工作量。两端仍在处理时，一次领取最多取剩余未开始音频的一半，另一端完成当前批次后仍能接手共享池；一端退出或故障后，存活端可一次领取剩余工作，避免空等。正在处理的单项不抢占，任务只会被一个主机领取；失败项不重新放回主队列，继续由现有的一次 Windows 兜底处理。

本轮吞吐使用指数平滑更新，以吸收 Resolve 等并发负载对 Windows 速度的影响；Mac 有单独的推理耗时和批次开销证据时，两者分别估算。旧的跨模型吞吐档案和 `remote_share` 固定比例参数不参与调度。一个批次完成后立即分配下一批，不额外空等；同伴退出或故障后，存活端直接排空共享队列。失败项不放回主队列，仍由现有的一次 Windows 兜底处理。

验证范围：离线调度测试覆盖了同模型同设备历史记录仅影响首批大小、跨模型/过期记录不参与首批、冷启动多项成批、当前吞吐决定后续批次大小、首批完成后立即从共享池继续取任务、两端不重复领取、队列排空、单端失效后另一端继续，以及 Mac 批次开销对后续预算的影响。此次没有启动 ASR、Resolve 或生产任务；新调度的实际双机吞吐仍需由下一次正常运行回执验证。
