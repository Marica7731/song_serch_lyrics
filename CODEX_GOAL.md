# 本轮目标：评论区清洗规则升级（对齐 yt-comment-automation R01-R17）+ Mac ASR 装包失败根治

## 当前目标与范围

1. 参照 `G:\codex-work\yt-comment-automation`（RULES.md R01~R17 唯一权威规则源）升级本项目 `_parse_timestamp_songs` 链路的评论清洗，提升歌曲候选质量。
2. 盯本轮 full-folder 运行（日志 `song_serch_lyrics_comment_timestamp_17133_20844.log`），异常根治。
3. Mac `primary failed=17` 根因诊断 + 代码修复（不许只兜底续跑）。

## 本轮变更（已全部落地）

### 评论清洗升级（app/songfind/comment_precheck.py）
- R05：剥离包裹整个字段的一对 ASCII 单引号（`'PPPP'` → `PPPP`）；只有开引号的 `'Til Tuesday` 不动。
- 新增：行首未配对 ASCII 双引号残留剥离（成对包裹的正规歌名保留）。
- R03：剥离 `〔10〕` 式全角括号序号前缀。
- R07：删除歌名末尾表演备注括号（（少し）（ちょっと）（うろ覚え）（練習）（途中まで）（N番のみ））。
- R15：删除歌名末尾发行年份/日期括号（(2019)、（2019年））。
- R08：拦截噪音行 `締め` / `1,2曲リクエスト`（在装饰剥离前按原文拦，否则 1, 被当序号吃掉漏判）。
- 新增：encore/アンコール 后随空格时作为出场标记剥离（作歌名的アンコール不受影响）。
- R09：新增受保护正式标题表（DISH//、Don't say "lazy"、ハロ/ハワユ、ryo(supercell)、ナノウ(ほえほえP)、ツインテールは20歳まで♡ 等）；命中后字段清洗不删改，且跳过无空格分隔符的兜底拆分（修复 ハロ/ハワユ 被拆成 ハロ/ハワユ 的隐患）。
- 修复 bug：`_strip_leading_timeline_decorations` 的 `Re:` 回复标记剥离增加 `(?! [A-Za-z])` 保护，不再把 `RE:I AM` 剥成 `I AM`（参照项目 v2.9.1 同款修复）。
- R16：歌手敬语剥离增加 `氏`。
- 未移植 R14（注音假名括号剥离）：本项目要求日文正式原标题，`奏（かなで）` 这类假名括号常是官方标题的一部分，盲删违背本项目身份规则。

### Mac ASR 装包失败根治（app/transcribe/distributed.py）
- 根因（Mac 上实测复现）：venv 创建 OK，但 `pip install mlx-whisper==0.4.3` 访问 pypi.org 全部 SSL 重置（SSLEOFError），PyPI 不可达；runtime_setup 失败 → 无 result.json → 17 任务全失败。清华 TUNA/阿里云镜像实测 200 可达，镜像安装实测 MIRROR_PIP_OK。
- 修复：远端 ephemeral run 命令默认源失败后自动回退清华镜像重试一次。
- 可诊断性：`WSL_UTF8=1` + stderr 过滤 wsl.exe 代理警告（之前把 manifest 里的真实错误冲成乱码）；result.json 缺失时错误信息附带回传 tar 内 runtime.stderr/stdout、worker.stderr 日志尾。

## 验收状态

- 新增 13 个测试（评论解析 11 + distributed 2 处断言），全量 `pytest -q` 291 passed（原 278）。
- 本轮 full-folder 运行：ASR resolved=104/104（质量通过 94、低质量弱证据 10，进入 large-v3 自动补转录）；Mac 17 个任务由 Windows 共享池吸收，交付不受影响；下轮起 Mac 恢复双机。
- Mac 修复已实测：镜像 pip 安装成功（MIRROR_PIP_OK）。

## 禁止事项

- 不改动 DOpus 按钮/`run_comment_timestamp_precheck.bat` 启动链。
- 不动正在运行进程的工作区数据（E:\clip\a、E:\clip\_asr_work\a）。
- 不提交 secrets、运行日志、E 盘产物。

## 下一步

- 等弱证据补转录 + 大提示词合并完成，验证 `Full-folder identify completed with exit code 0` 与大提示词文件，发飞书完成汇总。

---

# 上一轮完成记录：修复 DOpus ASR 日志乱码与 CUDA teardown 收尾（2026-08-13 前后完成）

- BAT 固定 UTF-8 控制台与 Python I/O；DOpus 静态契约含 UTF-8 防回归检查。
- 完整低质量弱证据 + CUDA teardown 夹具可归一化为 wrapper exit 0；不完整运行 fail closed。
- 验证：相关测试 47 passed；全量 273 passed；compileall、git diff --check、DOpus 两按钮静态入口验证通过。

# 上上轮完成记录：监控双端 ASR 并补齐可见进度（2026-08-13）

- 103/103 物化完成，Windows 68 + Mac 35 全部完成，Mac 远端清理 verified。
- 两份提示词（第 01 组 47 段、第 02 组 56 段）产出，弱证据不再留空。
- Windows 逐项事件、Mac 阶段/心跳/回传/清理状态全部接入持久日志；271 passed。
