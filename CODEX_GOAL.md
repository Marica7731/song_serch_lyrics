# 本轮目标：修复 DOpus ASR 日志乱码与 CUDA teardown 收尾

## 当前目标与范围

1. `run_comment_timestamp_precheck.bat` 必须用 UTF-8 控制台和 Python I/O 回显持久日志，使 Windows/Mac 分配、心跳、fallback 与清理信息可直接阅读。
2. 不重跑 ASR；用测试夹具验证包含低质量失败弱证据的完整工作流，在 Python 最终返回 `-1073740791` / `0xC0000409` 时仍可经严格校验归一化为 wrapper exit 0。
3. DOpus 静态验证必须把 UTF-8 环境纳入入口契约，防止后续回归。

## 当前禁止事项

- 不改写 `E:\clip\a`、`E:\clip\_asr_work\a` 或任何现有 SRT/提示词。
- 不运行 ASR，不点击 DOpus GUI，不覆盖或提交用户现有的四个工作区改动。
- 不把缺失正文、缺 manifest 或不完整工作流的 CUDA 异常伪装成成功。

## 当前验收条件

- BAT 明确设置 `chcp 65001`、`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`。
- 完整低质量弱证据夹具可以安全归一化，不完整夹具继续 fail closed。
- 相关测试、全量测试、`git diff --check` 与 DOpus 静态入口验证通过；只提交本轮文件。

## 当前状态

- 已完成：确认用户粘贴的是 2026-08-13 05:42–06:01 的旧实现日志；旧日志在最终 JSON 写出前终止，因此严格归一化失败是正确行为。
- BAT 已固定 UTF-8 控制台与 Python I/O；DOpus 静态契约新增防回归检查，未改写用户工具栏或 UserCommand。
- 完整低质量弱证据 + CUDA teardown 夹具可归一化为 exit 0；缺 SRT/缺最终 JSON 的不完整运行仍 fail closed。
- 验证：相关测试 47 passed；全量测试 273 passed；`compileall`、本轮 `git diff --check`、DOpus 两按钮静态入口验证均通过。未运行 ASR，未改写 `E:\clip\a`。

---

# 上一轮完成记录：监控 E:\clip\a 双端 ASR，并补齐可见进度

## 目标与范围

1. 旁路监控当前“全文件夹识别”任务，不重跑已有切片或 ASR；核实 Windows 与 Mac 的真实分配、处理增量、失败和回传状态。
2. 若任务连续无产物增量且执行链异常，优先沿现有 manifest/SRT 断点续跑，用最短路径生成可直接交给 GPT 搜索的真实提示词。
3. 真实提示词生成后，再修复双端进度不可见以及本轮观察到的不合理行为；Windows 应逐条显示本机进度，Mac 应显示分配、远端启动、逐条或有界心跳、回传和清理状态。
4. Mac 只能使用单次临时根；回传完成或失败后，venv、模型、缓存、WAV、SRT、提示词、manifest、日志和任务目录必须全部清理。只有 Windows 可以保留任务文件。

## 禁止事项

- 不使用隐藏智能体；不在现有任务仍健康推进时终止、重启或重复调度。
- 不覆盖、回滚或提交用户现有的 `data/indexes/songs.json`、`data/test_inputs.txt`、`run_files_transcribe.bat`、`run_folder_transcribe.bat` 改动。
- 不把临时音频切片写入 `E:\clip\a`，不打印 SSH 密钥、token、Cookie 或其他凭据。
- 不因修复代码而阻塞本轮真实提示词交付。

## 验收条件

- 当前 103 段的 Windows/Mac 分配有可复核证据；两端任务均完成或明确回退，SRT/提示词数量与 manifest 对齐。
- 提示词文件不再是假完成：每个必跑事件都有对应 SRT 正文或明确失败占位，完成状态不会反复横跳。
- 后续按钮运行时可以从持久日志直接看见每端分配、完成数、失败数、当前任务、心跳/最近增量、回传及清理结果。
- 远端任务结束后复查 Mac 无任何本轮任务残留。
- 相关单元测试、`compileall`、本轮文件 `git diff --check` 和 DOpus 静态入口验证通过；只提交本轮文件。仓库无 remote 时明确报告无法 push/发布。

## 完成状态

- 2026-08-13 原任务已物化 103/103 个外部 WAV；首轮真实分配为 Windows 68、Mac 35。Mac 远端完成 35/35，Windows 回收质量门通过 31、拒绝 4，远端精确任务根已清空。
- 断点收尾未重跑已完成项目：最终 `resumed=103`、质量通过 98、低质量失败证据 5、空缺 0；`E:\clip\a` 已写出第 01 组 47 段和第 02 组 56 段两份可用提示词，旧 `未完成-` 文件已移除。
- 低质量切片在有限重试后保留最佳 SRT 正文并作为弱证据进入提示词，不再留空、不冒充质量通过，也不在后续点击时无限重跑。
- Windows 逐项事件、Mac 远端阶段/15 秒心跳/逐项事件/回传/质量门/fallback/清理状态均已接入持久日志和运行 manifest。
- 真实 Mac 单 WAV 烟测通过：远端 1/1、质量门 1/1、`cleanup_verified=true`，结束后 `/Users/be/codex-temp/song-serch-lyrics-tasks` 不存在；本地烟测临时目录已删除。
- 测试：Windows Python `pytest -q` 为 271 passed；聚焦事件测试、`compileall`、本轮文件 `git diff --check` 和 DOpus 两按钮静态入口验证均通过。GUI 点击由用户自行验收。
