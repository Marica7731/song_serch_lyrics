# 本轮目标：提示词规范落地（两阶段/指纹工作流）+ Mac 模型缓存根治（网络封锁）

## 当前目标与范围

1. 落地 sess_b94bc52d 会话纠正的提示词规范：识别与定名两阶段独立、来源证据分档、歌词指纹量化、三级容错变体、禁止过度规范化。
2. 盯 full-folder 运行（日志 `song_serch_lyrics_comment_timestamp_31195_16412.log`，126 切片）。
3. 根治 Mac worker 任务全失败：huggingface.co 与 hf-mirror.com 均 SSL 重置，模型在线下载不可达。

## 本轮变更（已全部落地）

### 提示词规范（对齐 2026-09-10 用户纠正）
- `prompt_rules.py` LADDER 新增 2 条（两处大提示词 + 身份核验提示词自动生效）：识别与定名两阶段独立（禁止见括号就删/feat. 移歌手字段/擅自统一官方写法）；来源证据分档（官方发行页=署名依据，VocaDB/初音ミクWiki=验证，评论/歌切=仅发现候选）。
- `cli.py` 16.4 精化：歌词指纹量化（清洗后切 3～6 片段 × 8～25 日文字符，避开高撞车泛词）。
- `cli.py` 16.6 改写：三级容错变体搜索（A 原文/B 去错字/C 假名近音，フォニイ→Pony 例）；「搜不到完整原句 ≠ 候选错误」。
- `cli.py` 16.11：临时指纹库条目锚定 16.4 片段规范。
- `comment_precheck.py` 身份核验提示词：规则 6 增加官方写法冲突不擅自改写。

### Mac 模型持久缓存（根治 09-11 worker 8/8 失败）
- 根因链：pip 镜像回退（上轮修复）已生效、worker 正常启动，但 HF_HOME 每任务全新 → 需在线下载 whisper-small-mlx → huggingface.co 与 hf-mirror.com 均 SSL 重置（Mac 系统代理 7897 出口也不通）→ 8 任务逐个失败，return_code=3。
- 修复：Windows 直连 HF 正常 → 下载模型（459MB）→ tar+scp 上传 Mac 持久目录 `/Users/be/codex-temp/song-serch-lyrics-models/hf-hub`（结构 blobs/refs/snapshots 完整）→ `_remote_ephemeral_run_command` 检测持久缓存存在时 `HF_HOME` 指向它并设 `HF_HUB_OFFLINE=1` 离线加载。
- 验证：Mac 端离线 snapshot 解析烟测 SMOKE_OK（真实 worker 用自带 PCM 读取，不依赖 ffmpeg）。

## 验收状态

- 全量 pytest 291 passed；本轮新增/修改断言已含持久缓存与镜像回退。
- 本轮运行：Mac 8+37 任务由 Windows 共享池吸收，交付不受影响；下轮 Mac 恢复双机（持久缓存已就绪）。

## 禁止事项

- 不删除 Mac 持久模型缓存目录（下次任务依赖）。
- 不在提示词文本中恢复「见括号就删」类过度规范化表述。

## 下一步

- 等弱证据补转录 + 大提示词合并 + wrapper exit 0，发飞书完成汇总。

---

# 上一轮完成记录：评论区清洗规则升级（R01-R17 对齐）+ Mac pypi 镜像回退（2026-09-10，c71050c/49d64d6）

- comment_precheck：R03/R05/R07/R08/R15、受保护标题 R09、Re: 保护修复、氏敬语、未配对引号清理；噪音行装饰剥离前拦截。
- distributed：pip 默认源失败回退清华镜像；WSL_UTF8=1 + wsl 警告过滤；result.json 缺失错误附 runtime 日志尾。
- 新增 .gitattributes 统一行尾，归一化 WSL git 历次 CRLF 入库污染（49d64d6）。
- 运行结果：104/104（质量 95+弱证据 9 升级后合并），24 视频大提示词发布且 sha256 与本地一致，auto_resume 闭环 exit 0。

# 更早完成记录（摘要）

- 2026-08-13 前后：BAT UTF-8 控制台 + CUDA teardown 归一化 + DOpus 静态契约（273 passed）。
- 2026-08-13：双端 ASR 可见进度（Windows 逐项/Mac 阶段心跳），103/103 完成，弱证据不再留空（271 passed）。
