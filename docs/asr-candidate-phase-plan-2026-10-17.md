# ASR 候选评测阶段记录

更新于：2026-10-17 22:15（Asia/Taipei）
状态：Timeline36 ASR 最终选型和生产路由更新已完成。最终采用 Whisper-JA 760M 固定 revision `00daeaf3b79a85c5c52474147cc80b4370deae7f`，复用 Windows CUDA 与 Mac MPS 已部署模型；完整候选总榜 29 个排名配置中列第 1。八首 GPT 盲搜三模型均报告 8/8，因原始搜索快照不全只作并列佐证。DOpus 活动按钮到生产 BAT 的静态校验通过；完整测试为 588 passed、3 subtests passed。用户尚未手动启动生产批次，因此不声称线上/实际批次验收。没有重跑旧 186 项、旧 Q4Mix 的 15 项，也未下载模型、启动 Resolve/SOP/Biliup。

## 当前最终选型交接

- 旧官方歌词读音分保留为候选筛选与综合排序证据，Whisper-JA 760M 为第一名（F1 0.764；综合参考分 78.01），Cohere Transcribe Q8 第二（76.40），Cohere-ASR-JA 最新微调第三（74.83）；Whisper Small 73.04 仅作历史参照、不参与候选排名。旧分数不能冒充本轮 GPT 搜歌结果。:codex-annotation{index="1"}
- GPT 盲搜八首：Whisper-JA 760M、Cohere-ASR-JA、Cohere Transcribe Q8 均各自报告 8/8 找到目标；缺完整原始回答与搜索快照，无法重算正式 Top-k，因此不以命中数打破平局。
- 生产模型路由已更新为 `whisper_transformers:ja_760m` / `whisper_transformers.ja_760m`，固定 revision 如上。DOpus 主运行和续跑、文件夹/单文件/父文件夹批量入口、CLI 默认、`config.yaml`、独立识别器回退、Windows CUDA worker、Mac MPS worker 均使用同一模型；无自动 Small/Cohere/large-v3 回退。Mac 端复用已存在权重和 MPS 环境。
- DOpus 静态校验读取了活动 `Applications.dop`、已安装 `全文件夹识别.ouc`，确认其调用当前仓库 BAT；BAT 主跑和续跑均固定 Whisper-JA 760M 并显式保留 `E:\clip\a` 成片根目录。`pytest tests/ -q`：588 passed、3 subtests passed。
- 下一步由用户手动启动生产按钮；届时检查本轮回执中的模型标识、revision、CUDA/MPS 设备与耗时。当前代码验证不等于生产批次在线验收。Resolve 输出目标仍为 `E:\clip\a\%{Source Name}`。

## 上一阶段交接（历史：2026-10-17 18:30）

## 2026-10-17 18:30 阶段交接（历史，已由当前选型替代）

- Cohere-ASR-JA revision `8f1794e22b802731bdbf8ce53ff08f96a5af2bb4` 已有 31 样本双机结果：Windows CUDA 23/23、Mac MPS 8/8，31/31 有文本、0 次重试；F1 0.700、P 0.635、R 0.780。Timeline36 的 4.98 分钟为吞吐均衡参考 ETA，不是整批实跑墙钟。
- Whisper Small 仅沿用历史数据：31 样本质量 F1 0.758、P 0.716、R 0.805；整条 Timeline36 186/186 的生产 ASR 双机墙钟 36.31 分钟。31 项 raw CUDA 推理合计 3.16 分钟不是生产时长；没有重跑 Small。
- 生产入口已改到 Cohere-ASR-JA 固定 revision，Windows 使用 CUDA Transformers，本地配置指向 G 盘已部署权重；Mac 使用已部署权重和 MPS 环境。主 DOpus 命令、自动续跑命令、批量入口和 CLI 默认均已切换。用户会手动启动生产流程后确认实际回执。
- Cohere-ASR-JA 没有原生歌词行时间戳，输出 SRT 使用整曲单 cue。字幕草稿候选为 Whisper-JA 760M：31/31 样本提供原生时间戳且结构检查通过，但没有人工时间边界真值。阶段总榜、Small 对照和时间戳说明见 [Timeline36 模型阶段排名报告](timeline36-model-selection-2026-10-16.md)。

## Cohere-ASR-JA-Lite 检查点（2026-10-17 17:38（Asia/Taipei））

- Resolve MCP 于 17:38:49 回读 Timeline36 Job `f5d6dffd-9a85-412c-b20f-baf0d40bc5b7` 为 Rendering、26%，项目为 `2026-03-04项目`；唯一输出模板仍是 `E:\clip\a\%{Source Name}`。
- attempt07 无有效成绩：Windows 0/23（FP16 attention mask 常量溢出），Mac 0/8（错误 Python 环境）；无完成输出，不计分。
- attempt08 的 Cohere-ASR-JA-Lite 同一权重修订 `4c100172298efe8771f10ecccfee6e47a83e77cb` 已完成 23 CUDA + 8 MPS。Windows 6400.0 秒音频、183.411 秒推理、220.7 秒墙钟；Mac 1828.0 秒音频、513.278 秒推理、530.7 秒墙钟。31/31 首轮均返回文本，失败 0、实际重试 0，音频复制 0 B；Mac 权重 revision 与候选目录记录一致。
- 实测配对墙钟 `8.88` 分钟。按实测设备吞吐相加并理想重新分配负载，Timeline36 参考 ETA `25.50` 分钟；若沿用本次固定 23:8 分片比例，则按 31 首实际配对墙钟缩放约 `53.55` 分钟。前者是均衡调度预测，后者更贴近本次实际分片，不将其混写为同一种“实测时间”。
- 官方歌词评分使用 30 首可评分单曲（1 段多歌混剪排除）：日语读音 P `0.615`、覆盖召回 R `0.704`、F1 `0.657`；70/20/10 阶段分 `71.14/100`，当前表内为第 8 名。模型无原生歌词时间戳。Mac 第 3、5 首用时超过逐曲 2x 参考预算，但两首均完整返回；本模型测试监督器没有实际触发该预算重试，记录为稳定性时限风险，不能写成已重试。
- 证据位于 `run_artifacts/model_benchmark_20261016_011314/candidate_results/paired_cohere_asr_ja_lite_20261017/attempt08/`；评分来源见 `official_lyrics_quality_timeline36_summary.csv` 与 `official_lyrics_quality_timeline36.csv`。
## 历史检查点（2026-10-17 14:55 台北；已被上方最新检查点更新）

- 最终候选池不是这两款独占：现有主报告包含 27 个完成双机并完成歌词读音评分的有效配置，另有 Whisper Small 的次要参照。最终比较范围为这些既有结果加上本轮两款；其他未运行候选不再启动。
- `cohere_transcribe_03_2026` 原始 Transformers 配置仍为 not_run；此前 Cohere Transcribe 03 GGUF Q8 与 ONNX INT8 是不同部署对照，后者计时受 pytest 负载污染，不覆盖原始配置的测试。本轮使用与官方锁定修订权重哈希一致的 AEmotionStudio 镜像，并在报告注明镜像来源及校验值；不用哈希不一致的 ModelScope 镜像。
- `cohere_asr_ja_lite` 已有 CUDA 单机结果，但缺相同样本的 Mac 配对。本轮仍按冻结的 Windows CUDA 23 + Mac MPS 8 不交叠样本配置形成新配对记录，旧单机结果只作旁证。
- 两台机器均在线，当前无候选 ASR 在跑。G 盘余量 441.07 GiB，Mac 系统盘余量 714 GiB；两端环境可用、音频路径可复用，目前尚未开始传输候选权重，也未复制音频。
- Resolve MCP `launch_resolve` 返回“Resolve did not respond within 60s”；随后 PowerShell 曾短暂读到 PID 12696，但这既未证明 MCP 已连通，也未证明项目打开或渲染。用户刚确认当前没有 Resolve 进程；本轮尚未开始 ASR 计时或渲染负载计时。
- Whisper Small 追加对照待核：报告显示 CUDA 31/31 和“3.48 分钟”，但要先从原始逐项记录重建它表示的是逐项耗时之和还是整批墙钟，并与用户提到的 Timeline36 约 37 分钟生产记录核对；之后按用户要求做一次 CUDA 23 + Mac MPS 8 双机旁证，不参与主榜排名。
- 下一步：核实 Small 原始回执和可用权重；部署所需权重到 Mac 候选目录；恢复 Resolve MCP 对既有项目/Timeline36/Job4/精确 `E:\clip\a\` 目标的读回，再启动本轮 GPU 配对运行。每个模型的 T+10/T+15 检查即时记账，速度明显超出既定 ETA 参考时停止，不做无界重跑；最后用全部 27 个既有有效结果加两款 Cohere 重排总榜，Small 仅作旁证。

当前检查点：Reazon CTC 四个分支已完成 31/31 双机配对；LFM2.5-Audio-JP 已有 31/31 CUDA 单机结果，待补 Mac MPS 配对。Reazon 新分支评分已并入总榜，当前配对配置 27 项。Mac 8 首均为单次时间戳 TypeError 后纯文本回退成功，不是质量门禁重试；音频传输 0 B，权重一次传输 2,477,946,880 B。Mac 可用 721 GiB；旧评测 WAV 重复约 646 MB。Resolve 实际输出为 E:\clip\a\，本轮至少 17.45 分钟与渲染重叠。Reazon Zipformer、Zipformer BPE、HuBERT CTC、HuBERT BPE 已完成；下一项是 LFM2.5-Audio-JP Mac MPS 配对。生产配置仍未切换。

## 评测口径

- 固定使用 `candidate_runner_sample_manifest_31_reviewed.json` 中的 31 段样本。样本覆盖历史上被质量门禁卡住的 Small/Q4Mix 难例、日英混唱、经典曲目和控制样本；旧批次和旧 Q4Mix 的 15 项不重跑。
- 各模型的歌词质量按官方歌词的日语读音对齐计分，使用精确率、覆盖率召回率的 F1；同音异字按读音匹配。Small 只列为次要参照，不作质量真值。歌词时间戳准确度单独报告，不并入搜歌分。
- 同一基础权重的运行格式/精度转换归入部署对照，不当作新微调权重；MOSS Q8Mix 与 F32 对照官方基础模型，Q4Mix-v2 含静音鲁棒性 QAT 权重改动，单独保留为候选。[仓库说明](https://huggingface.co/Luigi/moss-transcribe-diarize-zhtw-gguf)。
- 综合参考分：读音质量 70%、速度 20%、首轮稳定性 10%。速度分为 `100 / (1 + Timeline36 双机 ETA / 80 分钟)`；稳定性按 31 项首轮完成比例折算。80 分钟是当前生产筛选参考，不是替代实测数据的保证。
- 单曲自适应时限：`预计秒数 = 当前歌曲音频秒数 ×（此前推理总秒数 ÷ 此前音频总秒数）`；正常预算为预计值的 2 倍，冷启动使用有界预算。单项超时只允许再试一次，第二次超时即记录该项终态，不因质量启发式把已有 SRT 再投递。
- 双机均衡 ETA 使用两端实测吞吐之和估算总音频时长；它是负载均衡预测，不是实测整批墙钟。报告同时列出真实配对墙钟。样本分给不同设备时，不能用该分工直接比较 Windows 与 Mac 的逐首质量差异。

## MOSS Transcribe-Diarize 历史运行结论（已终止，不重跑）

模型：`OpenMOSS-Team/MOSS-Transcribe-Diarize`，仓库修订 `704aa4a9c304e8520be88901e0d1960158ef5b15`，权重 SHA256 `9a0ceb4ab7330357db3ff583dba8d83625d5b733b00e1d55d6970e11b07026c4`。Windows 与 Mac 权重哈希一致。

- Windows：RTX 5070 Ti CUDA，15/15 完成；音频 67.82 分钟、推理 11.95 分钟，汇总 RTF 0.176。最后一个样本于 03:17:37 完成。
- Mac：MPS，12/16 完成；音频 50.42 分钟、推理 55.80 分钟，汇总 RTF 1.107。03:18:16 续接时跳过前三项；03:33:53 在样本 6 完成后为做质量检查而暂停。重启后于 03:37:51 再续接，明确跳过前六项。第 7 项 3.49 分钟（预估 3.87、上限 7.73），第 8 项 7.60 分钟（预估 4.34、上限 8.68），第 9 项 1.00 分钟（预估 1.65、上限 3.29），第 10 项 5.56 分钟（预估 4.48、上限 8.95），第 11 项 6.74 分钟（预估 6.30、上限 12.61），第 12 项 6.92 分钟（预估 6.06、上限 12.12）；六项均在 2 倍上限内首轮完成，无重试。
- Mac 第 3 项耗时 5.51 分钟，超过自适应预算 5.28 分钟约 0.23 分钟，但在终止信号前已写出完整转写，按有效的超预算完成保留，不重跑。
- 当前均衡 ETA 暂估 125.75 分钟，基于 Windows CUDA 15 项和 Mac MPS 12 项的实测吞吐；它是吞吐相加估算，不是整批实测。04:00 质量重算的四模型同样本 23 首读音 F1 宏平均为：MOSS 0.7758（P 0.7517 / R 0.8191）、Q4Mix-v2 0.7696（P 0.7316 / R 0.8305）、Whisper-JA 0.7252（P 0.6755 / R 0.8100）、Small 参考 0.7280（P 0.6943 / R 0.7832）。比较集排除一段多歌跨度和一条 Q4Mix 无可评分文本；MPS 第 11–12 首在评分后完成，尚未加入质量重算，余下 4 首未完成，当前仍是阶段检查点。
- 该 MOSS 阶段记录中的 Resolve 状态与 G 盘测试渲染目录均为历史事故材料，不代表当前渲染任务或获准输出路径。所有后续 ASR 并行渲染必须使用 `E:\clip\a\%{Source Name}`，不得为测试另设输出目录。

## Cohere-ASR-JA v0.1 双机评测（attempt01，完成）

模型：`efwkjn/cohere-asr-ja-v0.1@e8f78d2e3fa45586ac669bc1802d4852c2340aca`，Windows 与 Mac 使用同一权重 SHA256 `5d41557e4a97320622e461cdf437d2e6525a71f6fa936990cf15d9eeac5d1c97`，推理 dtype 均为 bf16。

- 分配：Windows CUDA 23/23，Mac MPS 8/8，样本并集 31/31、无重叠；两端首轮全部完成，失败 0、重试 0。
- 双机实际墙钟：1.415 分钟（10:05:05.679–10:06:30.557 台北时间）。Windows 处理 6,400.02 秒音频 / 推理 64.18 秒；Mac 处理 1,828.00 秒音频 / 推理 37.52 秒。
- Timeline36 均衡吞吐短 ETA：**5.57 分钟**，按 `49,644.65 ÷ (CUDA 音频秒/推理秒 + MPS 音频秒/推理秒) ÷ 60` 计算；这是双机实测速率外推，不是 186 首整批实跑。
- 官方歌词读音质量：30 首可评分单曲，宏平均 P 0.589、R 0.734、F1 **0.654**；含 70/20/10 阶段权重的暂时综合分 **74.45/100**。一段多歌混剪暂不计入；未做人耳复听，所以该分只表示官方歌词读音相似度，不代表音频支持已人工确认。
- 原生歌词时间戳：0/31；字幕时间轴能力不合格为本候选尚未证明的能力，不能据此宣称其具有逐词字幕时间轴。
- 文件与存储：音频复制 0 字节，Mac 直接复用 `/Users/be/asr_candidate_bench/runs/omniasr_ctc_1b_20261017_attempt01/inputs` 的既有 WAV。模型权重向 Mac 部署一次 4,131,863,008 字节并通过 SHA256；本轮文本/JSONL 与日志以 G 盘运行目录为准。
- 渲染并行：Resolve API 读到 Timeline36 Job `95c0ccee-ef4a-4abe-a8ce-c05f1dbc76bc` 在配对前活跃（09:53、12%），配对后仍活跃（34%）；实时任务 `TargetDir` 为 `E:\clip\a\`，时间线名为 Timeline 36。历史四个队列项中三项为 Complete，当前项 Rendering；没有创建 G 盘测试渲染路径。

## Cohere-ASR-JA 最新社区日语微调双机评测（attempt01，完成）

模型：`efwkjn/cohere-asr-ja@8f1794e22b802731bdbf8ce53ff08f96a5af2bb4`。CUDA 与 MPS 使用同一固定修订，模型权重 SHA256 `b436d43eb17cdcfca54d44f2ae1c867303403c2cfc83ca0cb03019aa134c0b0b`。

- 分配：Windows CUDA 23/23，Mac MPS 8/8，31/31 并集、无重叠；首轮完成 31、失败 0、重试 0。
- 双机墙钟：1.236 分钟（台北时间 10:24:02.857272–10:25:17.034604）。Windows 推理 56.32 秒处理 6400.02 秒音频；Mac 推理 34.80 秒处理 1828.00 秒音频。
- Timeline36 均衡吞吐短 ETA：**4.98 分钟**，按 `49,644.65 ÷ (CUDA 音频秒/推理秒 + MPS 音频秒/推理秒) ÷ 60` 计算；不是 186 首整批实跑。
- 官方歌词读音质量：30 首可评分单曲，宏平均 P 0.635、R 0.780、F1 **0.700**；阶段综合分 **77.81/100**。一段多歌混剪暂不计分；未做人耳复听。
- 原生歌词时间戳：0/31。
- 音频与磁盘：Mac 复用既有 8 条 WAV 路径，本轮音频传输/复制 0 B；模型权重传输一次 4,131,863,008 B，SHA256 已核对。Mac 只回传 JSONL 与 8 个小型文本结果。
- Mac 只读空间盘点：`asr_candidate_bench/runs` 约 19.70 GB，`models` 约 20.71 GB；runs 下 111 个 WAV 路径对应 32 份唯一内容，重复副本约 646.47 MB。Mac 数据卷当时可用约 724 GiB。重复 WAV 是旧运行目录按模型复制输入造成的，不是本轮传输；本轮继续使用共享输入路径。
- Resolve 并行：Job `95c0ccee-ef4a-4abe-a8ce-c05f1dbc76bc` 在配对前 51%、配对后 55% 均为 Rendering；Timeline36 输出仍为 `E:\clip\a\` 来源名路径，未创建测试输出目录。

## MOSS 官方歌词读音质量检查（23 首四模型同样本检查点）

最新四模型同样本检查点共 23 首，读音 F1 采用逐首 P/R 调和平均后宏平均：MOSS 0.7758，Q4Mix-v2 0.7696，Whisper-JA-760M 0.7252，Small 参考 0.7280。MOSS 尚有 4 首 Mac 样本未完成，当前数值不作最终 31 首排名；Small 只作参考。

## 已核实的历史双机结果与账面修正

- Fun-ASR-Nano ModelScope 镜像已有 Windows CUDA 15 项、Mac MPS 16 项，样本并集 31/31；Resolve Job25 的渲染重叠记录也已存在。矩阵的 `cuda_rerun_status` 曾误标 `NOT_RUN`，现更正为 `paired_cuda_partition_15_of_31`，实际双机完成状态与渲染证据保留不变；无需重跑。
- OmniASR v2 CTC 300M、CTC 1B、LLM 300M 各已有 Windows CUDA 15 项和 Mac MPS 16 项，三组都是 disjoint union 31/31。其双机完成和 Resolve 渲染状态原本已正确记录；CUDA 单列仍表示只覆盖 CUDA 分区 15/31，不代表缺少 Mac 配对。
- 其他完成项以 `full_candidate_cuda_rerun_matrix.csv` 与逐项 JSONL 回执为准；旧质量分、Small 输出和失败门禁不互相替代。

## 当前已有分数（非最终排名）

既有 16 个已计分候选按上述 70/20/10 口径的暂时排序中，Whisper-JA-760M 为 80.37，Cohere Transcribe Q8 为 79.10，旧 Q4Mix-v2 为 74.01。此表还未纳入当前 MOSS 完整结果及所有待测候选，因此不能据此锁定生产模型。

## 生产续跑修复

生产 MOSS 识别改用此前成功样本的累计音频时长和累计推理时长估算单曲预算，并将超时重试限定为一次；弱质量标签不再被当成缺失结果，已有时间戳 SRT 不会因此反复派发。修复已通过焦点测试和全套测试：571 个测试通过，另有 3 个子测试通过；`git diff --check` 通过。尚未把候选模型切换为生产模型。

## 下一步

- 本轮候选阶段已结束，不继续评测未运行候选。生产配置已切换到 Cohere-ASR-JA；用户手动运行后，如提供新鲜日志，只核对实际模型 revision、运行设备、ASR 墙钟与问题回执。
- 不重跑 Whisper Small，不重跑 Q4Mix 186 项，也不重新运行已经完成的候选配置。
