# Codex 搜歌提示词与并行识别流程

## 功能说明

本项目会在保留 `网页搜歌提示词*.txt` 的同时，额外生成 `Codex搜歌任务*.md`。TXT 面向网页 AI，输出规则更严格；Markdown 面向 Codex 主线程和子智能体，按编号分块展示质量提示、建议搜索片段和转写文本，并要求子智能体在主结果后给 `Verification` 表，便于主线程复核。

## 使用方法

批量文件夹转写：

```powershell
py -3.11 -m app.cli batch-transcribe-compare "E:\clip\a\目标歌枠文件夹" --recursive --device auto --language auto --parallel-prompt-groups
```

少量单曲文件转写：

```powershell
py -3.11 -m app.cli transcribe-files-compare "E:\clip\a\sample1.mp4" "E:\clip\a\sample2.mp4" --device auto --language auto
```

识别阶段建议：

- 主线程读取发布根目录下的 `Codex搜歌任务*.md`。
- 每个 Markdown 分组分配给一个子智能体，只负责该文件的编号范围。
- 子智能体输出主结果 `text` 代码块，并追加 `Verification` 表，列出关键搜索词、来源和置信度。
- 主线程按全局编号合并所有结果，复查低置信度和 `未确定 - 未确定`。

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

当前样例里单个 7 首 TXT 文件约 16-23 KB；对应 Markdown 适合一个 Codex 子智能体独立搜索，速度和复核成本比较平衡。

## 发布目录

默认 `prompt_publish_root_policy: parent`：

- 只传入一个直播文件夹时，提示词发布到它的父目录，例如 `E:\clip\a`。
- 同时传入多个同级直播文件夹时，提示词发布到共同父目录。
- 如需恢复旧行为，让单个文件夹写回自身目录，改为 `selected_or_common_parent`。

发布根目录常见文件：

- `网页搜歌提示词_频道识别名_第XX组.txt`
- `Codex搜歌任务_频道识别名_第XX组.md`
- `网页搜歌提示词.txt`
- `Codex搜歌任务.md`
- `单曲搜歌提示词.txt`
- `单曲Codex搜歌任务.md`

低频中间产物仍在 `_lyrics_compare/` 或 `_single_song_compare/` 下。

## 文件说明

- `app/songfind/prompt_builder.py`：生成网页 TXT prompt 和 Codex Markdown prompt。
- `app/transcribe/multi_model.py`：批量转写、分组、内部 prompt 写入、并行模式实时发布。
- `app/cli.py`：CLI 参数、发布根目录策略、根目录 prompt 汇总复制。
- `config.yaml`：默认分组大小和发布目录策略。

## 注意事项

- Markdown prompt 是给 Codex 多智能体用的，不替代网页 TXT prompt。
- 子智能体只负责识别，不应修改仓库文件。
- `Verification` 表只保留关键证据，避免拖慢主线程合并。
- 如果转写质量提示显示疑似崩坏，优先要求截图/OCR 或输出未确定。

## 测试说明

快速检查：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
py -3.11 -m app.cli batch-transcribe-compare --help
py -3.11 -m app.cli transcribe-files-compare --help
py -3.11 -c "from app.transcribe.multi_model import _build_prompt_chunk_sizes as f; print({n:f(n,7,7) for n in [7,8,14,21,28]})"
py -3.11 -c "from app.cli import _prompt_publish_root; print(_prompt_publish_root([r'E:\clip\a\folder1']))"
```

真实验证需要用小样本视频目录跑一次 `batch-transcribe-compare`，确认发布根目录同时出现 TXT 和 Markdown prompt。
