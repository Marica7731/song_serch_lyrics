# 本轮目标：恢复评论优先可续跑链路并生成 E:\clip\a 完整歌单

## 目标

在正式仓库 `C:\Users\终焉\Documents\Codex\song_serch_lyrics` 内，定位并修复
“全文件夹识别”和“评论区优先识别”从 DOpus `.ouc` 到 BAT、Python CLI
的闪退/无法续跑问题；基于当前 `E:\clip\a` 的真实 ALE/EDL、视频文件、原始
评论和必要的定向 ASR，生成完整、可复核、可导入的歌单。

## 本轮范围

- 只读审计 `.ouc`、BAT、Python CLI 的参数、cwd、日志、manifest、lock、残留
  进程和退出码，并用可保留输出的命令行复现问题。
- 重新枚举当前 `E:\clip\a` 的 ALE/EDL、视频归属、有效/忽略事件、source
  in/out、重复和断开片段；禁止沿用旧批次计数。
- 评论优先：从 ALE `Source File Path` 与 EDL source in/out 在
  `E:\clip\_asr_work\a`（或同级明确外部临时目录）物化/校验切片，严格按
  输入指纹、事件、时长和 ffprobe 结果续跑。
- 保存并审计原始评论 JSON（顶层、回复、简介）、parser 输出、候选、选中结果
  与 EDL 对齐，输出机器可读 raw/parser/selection/event 审计。
- 仅对非歌单覆盖、同名歧义、时间戳冲突、评论/歌词冲突等真实缺口定向 ASR，
  记录重跑原因与次数；不得把评论或时间对齐单独当作身份确认。
- 生成日文官方原标题、`P主 feat.音源`、EDL source in/out 时间、裸 URL、
  三段 `text` 代码块一致的单视频歌单及 ASCII 英文文件名合并歌单；未确定项
  必须逐条说明原因。

## 禁止事项

- 不创建 worktree、不复制到 G 盘、不把临时 WAV/MKV/MP4/切片写回 `E:\clip\a`。
- 仓库路径冲突和仓库级 `AGENTS.md` 暂不处理；本轮不创建或修改仓库级 `AGENTS.md`。
- 不覆盖、回滚、清理或擅自提交用户已有改动；不删除数据，不修改敏感配置。
- 不创建子智能体或其他分控；本分控不 commit、push、发布、重启生产或执行
  DOpus GUI 黑盒点击。
- 不将旧批次 68/291/292 等计数当作当前事实，不以 HTTP 200、静态缓存或本地
  产物代替当前输入与审计证据。

## 验收条件

- 有可复现的按钮/命令链根因、修复范围、回归测试和完整错误/退出码证据；命令
  行链路稳定后再交给用户自行黑盒点击。
- 有当前 ALE/EDL 与视频枚举、source in/out、重复/忽略项、评论 raw/parser/
  候选/选中/缺口/冲突/多余候选的机器可读审计。
- 有切片 manifest、输入指纹、事件和 ffprobe 一致性证据；ASR 数量、原因与
  输出可追溯。
- 有最终单视频与 ASCII 合并歌单，且相关验证器、unittest、compileall、
  `git diff --check` 和范围检查结果明确。
- 最终报告区分候选、已确认、未确认、输出、未上线/未提交/未验证事项；本分控
  将 diff、测试与证据交总控验收，不标记生产上线。

## 当前状态与下一步

- 状态：本轮交付物已由总控独立复验：24 个视频、386 个 EDL 事件、24/24
  `verified_complete`，最终歌单 24 单场/386 首/0 未确认/0 pending；ASCII 汇总为
  `E:\clip\a\songlist_vtuber_20260809_complete.md`，命名验证为
  `NAMING_VALIDATION_OK sections=24 songs=386`。
- 87 段 ASR 不再重跑；既有外部工作区严格核验为 manifest 87、非空 WAV 87、非空可用
  SRT 87、提示词全部存在、precheck 与 manifest 路径一致。原始持久日志保留
  `-1073740791` teardown 证据；BAT 对该类 teardown 码先严格验证，完整时生成独立
  `exit_code=0` 规范化副本并返回 0；显式验证模式也只读取该日志，真实黑盒返回 0。
- 已修复：title-review 不再在音频物化前让整批 `SystemExit`；普通
  `needs_asr/use_comment` 不能被 `--allow-unconfirmed` 静默降级；blocked 歌单结果使
  writer CLI 返回 2；评论换行、装饰时间戳和双语括号解析均有回归覆盖；BAT 持久化
  日志并保留非零错误。
- 总控回归为 243/243 unittest 通过，compileall 与 `git diff --check` 通过；显式
  `--validate-completed-log` 黑盒仅复用既有日志、不启动 ASR，返回 0 并留下独立
  规范化日志。当前 `E:\clip\a` 另有 1 个无同名 ALE/EDL 的孤立媒体目录
  `xkt2jVteZPo`（32 个文件），未纳入 24 个时间线视频且未删除；manifest 的 87
  条来源均存在，87 条输出均在 `E:\clip\_asr_work\a`。
- 仓库无配置远端；按用户要求本轮不 stage、commit、push，不发布、不重启生产。
  已安装 UserCommand 与仓库模板存在文案/参数漂移，但“全文件夹识别（评论优先）”
  逐字一致且目标按钮均调用同一正式 BAT；本轮不覆盖已安装按钮。剩余仅是用户自行
  决定是否同步安装态并做 GUI 黑盒验证。
