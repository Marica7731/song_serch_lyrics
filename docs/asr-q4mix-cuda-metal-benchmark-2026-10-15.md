# MOSS Q4Mix-v2：Windows CUDA 与 Mac Metal 基准

日期：2026-10-15（Asia/Taipei）

## 测试对象

- 4 首完整日语歌曲，来自 4 位演唱者；合计音频时长 945.6499 秒（15 分 45.65 秒）。样本不是从任何 ASR 转写结果中挑选。
- Windows 与 Mac 使用同一份 Q4Mix-v2 GGUF，SHA256：`e78bb1427fb78367e4d8c465724b61131f8c53099f0e21afb54b172a11778eb2`。
- Windows GPU：NVIDIA GeForce RTX 5070 Ti，16 GB，WSL2 CUDA 12.8；推理日志确认 `backend: CUDA0`。
- Mac：M5 Metal；Windows 旧 CPU 结果只作为同权重的历史运行时对照。
- 转写质量按官方歌词计算，日语假名读音相同的字词计入匹配；没有使用 small 的结果作为真值或模型强度代理。

## 速度与官方歌词读音匹配

| 运行方式 | 推理秒数 | 推理倍速 | 官方歌词读音 F1 | 读音召回 | 正字 CER | 时间戳音频覆盖 | 时间戳段数 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Windows WSL2 CUDA，生产 worker | 54.945 秒 | 17.21× | 0.92385 | 0.93989 | 0.16719 | 72.978% | 190 |
| Mac M5 Metal | 186.464 秒 | 5.07× | 0.92466 | 0.93989 | 0.16456 | 72.885% | 192 |
| Windows WSL2 CPU，旧 runtime | 650.861 秒 | 1.45× | 0.92015 | 0.93633 | 0.16456 | 73.032% | 195 |

生产 worker 首轮 CUDA 运行总墙钟时间为 64.801 秒，含 54.945 秒推理及 worker 启动、模型加载和请求开销。独立 C API 基准的模型加载为 3.094 秒、推理为 52.467 秒。Mac 表格记录的是推理时间，因此端到端墙钟对比不完全同口径；按两边推理时间比较，CUDA 快约 3.39 倍。

CUDA 与 Metal 的官方读音 F1 相差 0.00081，召回相同；这组结果没有显示 CUDA 后端带来明显的歌词质量退化。样本只有 4 首，因此该差值不应解释为稳定的质量排名。

## 时间戳解释

两端都输出 MOSS 原生时间戳。表中“时间戳音频覆盖”是有效带时间区间的并集占音频时长比例。按两端文本完全相同的 177 个分段比较时间点，起止时间差中位数均为 0 秒，P90 均为 0.04 秒；所有起点、终点差都在 1 秒内，99.4% 的终点差在 0.5 秒内。这说明 Metal 与 CUDA 的时间戳输出高度一致。

跨后端一致不等于绝对边界准确。当前没有人工标注的逐句起止真值，所以本报告不声称时间戳已经达到字幕准确度；后续字幕评测仍需人工核对各歌的起止点或制作小型时间戳真值集。

## 双端分配

按生产 worker 推理时间计算，Windows CUDA 约 17.21 倍实时，Mac Metal 约 5.07 倍实时。初始任务量据此调整为 Windows 约 77%、Mac 约 23%；共享任务池继续按完成进度动态补任务。新校准写入独立的 `moss.q4mix-v2|windows-wsl2-cuda|mac-metal` profile，不读取旧 CPU、小模型或 MLX 的吞吐记录。

按这 4 首的平均长度（3.94 分钟）估算，128 首约含 8.41 小时音频，理想均衡分配约为 Windows 99 首、Mac 29 首，预测墙钟约 22.6 分钟，另有启动和传输开销。此数是小样本外推，不能当作昨晚 128 首任务的复测结果。昨晚双端 small 的 37 分钟是用户提供的实测速度参照；它与本次不同模型、不同任务批次，不能用于评判歌词质量。

## 运行库验证

- WSL2 能通过 Windows 驱动看到 RTX 5070 Ti，CUDA C++ runtime 已编译为 `sm_120` 并完成 kernel smoke test。
- 项目 worker 使用 `.runtime/moss/wsl-cuda/lib/libmoss_td.so`；已通过该部署路径完成 4 首识别，worker 回报 `wsl2-cuda`，启动日志实际选择 `CUDA0`。
- 权重与 Mac 完全相同；报告中的读音匹配参考 `fresh_oct12_20261015/official_lyrics.json` 的官方歌词。
- 完整原始逐首结果：`G:\codex-work\asr_candidate_bench\results\moss_q4mix_v2_windows_cuda_fresh.json`；正式 worker 路径复测：`G:\codex-work\asr_candidate_bench\results\moss_q4mix_v2_windows_cuda_worker_fresh.json`。
