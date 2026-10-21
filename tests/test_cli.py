import tempfile
import unittest
import contextlib
import io
import json
import hashlib
import tempfile
import subprocess
from pathlib import Path
import sys
import os
import inspect
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli import (
    _archive_full_folder_legacy_merged_prompts,
    _archive_full_folder_precheck_outputs,
    _asr_files_for_video,
    _base_parser,
    _default_asr_work_root,
    _assert_comment_complete_not_queued,
    _balanced_prompt_entry_groups,
    _build_biliup_v3_context,
    _build_edl_timeline_text,
    _build_merged_gpt_prompt,
    _build_merged_web_prompt_markdown,
    _merge_gpt_prompt,
    _comment_refresh_video_ids,
    _deleted_event_indices_by_video_id,
    _emit_production_stage,
    _emit_production_stage_once,
    _finish_firefox_comment_refresh,
    _filter_deleted_small_asr_targets,
    _full_folder_ready_targets,
    _full_folder_queue_overview_lines,
    _full_folder_runner_config_overrides,
    _resolve_full_folder_wait_targets,
    _select_full_folder_asr_target_ids,
    _select_full_folder_srt_prefill_target_ids,
    _title_review_notice,
    _asr_slice_count_for_video,
    _select_embeddable_web_prompt_files,
    _start_firefox_comment_refresh,
    _validate_video_file_targets,
    _vtuber_source_dates,
    _record_weak_evidence_upgrade_not_scheduled,
    _write_merged_web_prompt_markdowns,
    main,
)


class AsrDefaultModelTests(unittest.TestCase):
    def test_full_folder_defaults_to_same_whisper_ja_760m_on_windows_and_mac(self):
        args = _base_parser().parse_args(["full-folder-identify", "E:\\clip\\test"])

        self.assertIsNone(args.models)
        self.assertEqual(args.remote_asr_model, "whisper_transformers:ja_760m")
        self.assertAlmostEqual(args.remote_asr_share, 0.333)
from app import cli as cli_module
from app.songfind.comment_precheck import CommentSong, TimelineEvent, prepare_comment_timestamp_prompt
from app.transcribe.multi_model import batch_transcribe_compare_parallel_windows


class BatchMergedPromptTests(unittest.TestCase):
    def test_vtuber_source_dates_recovers_source_video_from_nested_archive_folder(self):
        video_id = "aaa11111111"
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp)
            nested_source = (
                source_root
                / "2026-10-12"
                / "channel"
                / "originals"
                / f"[{video_id}] source.mp4"
            )
            nested_source.parent.mkdir(parents=True)
            nested_source.touch()

            with mock.patch("app.cli.VTUBER_SOURCE_ROOT", source_root):
                dates = _vtuber_source_dates([video_id])

        self.assertEqual(dates, {video_id: "2026-10-12"})

    def test_vtuber_source_date_uses_filename_date_not_archive_folder_date(self):
        video_id = "aaa11111111"
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp)
            nested_source = (
                source_root
                / "2026-10-13"
                / "channel"
                / f"[2026-10-08][{video_id}] source.mp4"
            )
            nested_source.parent.mkdir(parents=True)
            nested_source.touch()

            with mock.patch("app.cli.VTUBER_SOURCE_ROOT", source_root):
                dates = _vtuber_source_dates([video_id])

        self.assertEqual(dates, {video_id: "2026-10-08"})

    def test_weak_evidence_upgrade_is_not_automatically_scheduled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_root = root / "asr"
            run_root = root / "run"
            with mock.patch.object(cli_module.subprocess, "Popen") as popen:
                state = _record_weak_evidence_upgrade_not_scheduled(work_root, run_root, weak_count=16)

            self.assertEqual(state["status"], "not_scheduled")
            self.assertFalse(state["prompt_handoff_blocking"])
            self.assertEqual(state["weak_count"], 16)
            self.assertIn("heuristic evidence", state["reason"])
            popen.assert_not_called()
            saved = json.loads((run_root / "logs" / "weak_evidence_upgrade_state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "not_scheduled")
            self.assertEqual(saved["weak_count"], 16)

    def test_comment_refresh_selects_only_undercovered_sources(self):
        self.assertEqual(
            _comment_refresh_video_ids({
                "items": [
                    {"video_id": "aaa11111111", "expected_count": 3, "comment_song_count": 0},
                    {"video_id": "bbb22222222", "expected_count": 2, "comment_song_count": 2},
                    {"video_id": "ccc33333333", "expected_count": 1, "comment_song_count": 0, "fetch_error": "HTTP 429"},
                    {"video_id": "aaa11111111", "expected_count": 4, "comment_song_count": 1},
                ]
            }),
            ["aaa11111111", "ccc33333333"],
        )

    def test_comment_refresh_success_rebuilds_comment_evidence_in_single_v3_prompt(self):
        video_id = "3WqAc_eNwpA"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 7.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 7.ale").write_text(
                "Column\nName\tTracks\nData\n"
                f"[2026-10-08][{video_id}]Figaro.mp4\tV1\n",
                encoding="utf-8",
            )
            raw_dir = root / "youtube_comment_raw"
            audit_dir = root / "comment_audit"
            audit_dir.mkdir()
            raw_dir.mkdir()
            (raw_dir / f"{video_id}.info.json").write_text(
                json.dumps({
                    "id": video_id,
                    "comments": [{"text": "older context", "author": "original author", "cid": "old-cid"}],
                    "description": "",
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (root / f"[2026-10-08][{video_id}] Figaro").mkdir()
            initial = prepare_comment_timestamp_prompt(
                root,
                fetch_comments=False,
                comment_json_dir=raw_dir,
                comment_audit_dir=audit_dir,
                publish_prompts=False,
            )
            self.assertEqual(_comment_refresh_video_ids(initial), [video_id])

            temporary = tempfile.TemporaryDirectory(prefix="firefox-comment-refresh-", dir=audit_dir)
            staging_dir = Path(temporary.name)
            (staging_dir / f"{video_id}.info.json").write_text(
                json.dumps({
                    "id": video_id,
                    "description": "",
                    "comments": [
                        {"text": "older context", "author": "fetched duplicate", "cid": "new-cid"},
                        {
                            "text": "0:08:53 Evidence Song / Evidence Artist",
                            "author": "comment author",
                            "cid": "timestamp-cid",
                            "timestamp": 1728330000,
                        },
                    ],
                    "chapters": [],
                    "comment_fetch_status": "complete",
                    "comment_fetch_count": 1,
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            log_path = audit_dir / "firefox_comment_refresh.log"
            log_handle = log_path.open("a", encoding="utf-8")
            state = {
                "process": mock.Mock(),
                "log_handle": log_handle,
                "log_path": log_path,
                "video_ids": [video_id],
                "staging_dir": staging_dir,
                "comment_json_dir": raw_dir,
                "temporary": temporary,
            }
            state["process"].wait.return_value = 0
            self.assertIn("merged_videos_1_comments_2", _finish_firefox_comment_refresh(state))

            final = prepare_comment_timestamp_prompt(
                root,
                fetch_comments=False,
                comment_json_dir=raw_dir,
                comment_audit_dir=audit_dir,
                publish_prompts=False,
            )
            raw_path = raw_dir / f"{video_id}.info.json"
            raw_hash = hashlib.sha256(raw_path.read_bytes()).hexdigest()
            cached_comments = json.loads(raw_path.read_text(encoding="utf-8"))["comments"]
            audit = json.loads((audit_dir / f"{video_id}.raw_vs_parser.json").read_text(encoding="utf-8"))
            self.assertEqual(final["items"][0]["comment_song_count"], 1)
            self.assertEqual(final["items"][0]["slice_decisions"][0]["song"], "Evidence Song")
            self.assertEqual(audit["comment_raw_sha256"], raw_hash)
            self.assertEqual(audit["raw_text_count"], 2)
            self.assertEqual(cached_comments[0], {"text": "older context", "author": "original author", "cid": "old-cid"})
            self.assertEqual(cached_comments[1]["author"], "comment author")
            self.assertEqual(cached_comments[1]["cid"], "timestamp-cid")
            self.assertEqual(cached_comments[1]["timestamp"], 1728330000)

            asr_prompt = root / "asr.txt"
            asr_prompt.write_text("ASR transcript evidence\n", encoding="utf-8")
            with mock.patch(
                "scripts.materialize_edl_audio_slices.parse_ale_rows",
                return_value=[{"Name": f"[2026-10-08][{video_id}]Figaro.mp4"}],
            ), mock.patch(
                "scripts.materialize_edl_audio_slices.timecode_to_seconds",
                side_effect=[0, 20],
            ), mock.patch(
                "app.songfind.comment_precheck.parse_edl_events",
                return_value=[{"index": 1, "src_in_timecode": "00:00:00:00", "src_out_timecode": "00:00:20:00"}],
            ), mock.patch(
                "app.songfind.comment_precheck.parse_ale_frame_rate",
                return_value=60,
            ):
                timeline = _build_edl_timeline_text(root, [video_id])
            self.assertIn("Evidence Song", timeline)
            merged_path = root / "merged_v3.md"
            result = _merge_gpt_prompt(
                [str(asr_prompt)],
                output=str(merged_path),
                timeline_text=timeline,
                biliup_context={"items": [{"video_id": video_id}], "naming_prompt": "V3 naming context"},
            )
            text = merged_path.read_text(encoding="utf-8")
            self.assertEqual(Path(result["output"]), merged_path.resolve())
            self.assertIn("Evidence Song / Evidence Artist", text)
            self.assertEqual(text.count("## 输入文件"), 1)

    def test_comment_refresh_timeout_never_overwrites_canonical_cache(self):
        video_id = "3WqAc_eNwpA"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "youtube_comment_raw"
            audit_dir = root / "comment_audit"
            raw_dir.mkdir()
            audit_dir.mkdir()
            canonical = raw_dir / f"{video_id}.info.json"
            original = json.dumps({"id": video_id, "comments": [{"text": "old canonical comment"}]})
            canonical.write_text(original, encoding="utf-8")
            temporary = tempfile.TemporaryDirectory(prefix="firefox-comment-refresh-", dir=audit_dir)
            staging_dir = Path(temporary.name)
            (staging_dir / f"{video_id}.info.json").write_text(
                json.dumps({"id": video_id, "comments": [{"text": "new staged comment"}]}),
                encoding="utf-8",
            )
            log_path = audit_dir / "firefox_comment_refresh.log"
            state = {
                "process": mock.Mock(),
                "log_handle": log_path.open("a", encoding="utf-8"),
                "log_path": log_path,
                "video_ids": [video_id],
                "staging_dir": staging_dir,
                "comment_json_dir": raw_dir,
                "temporary": temporary,
            }
            state["process"].wait.side_effect = [
                subprocess.TimeoutExpired("fetch", 0.01),
                0,
            ]
            self.assertEqual(_finish_firefox_comment_refresh(state, timeout_seconds=0.01), "timed_out")
            state["process"].terminate.assert_called_once()
            self.assertEqual(canonical.read_text(encoding="utf-8"), original)
            self.assertFalse(staging_dir.exists())

    def test_comment_refresh_launch_uses_staging_cache_not_canonical_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "comment_audit" / "firefox_comment_refresh.log"
            with mock.patch("app.cli.subprocess.Popen") as popen, contextlib.redirect_stdout(io.StringIO()):
                state = _start_firefox_comment_refresh(["3WqAc_eNwpA"], root / "youtube_comment_raw", log_path)
            try:
                command = popen.call_args.args[0]
                raw_dir = Path(command[command.index("--raw-dir") + 1])
                self.assertEqual(raw_dir, state["staging_dir"])
                self.assertNotEqual(raw_dir, (root / "youtube_comment_raw").resolve())
                self.assertIn("--video-id", command)
            finally:
                _finish_firefox_comment_refresh(state, timeout_seconds=0)

    def test_production_stage_notice_is_timestamped_and_dispatched_without_waiting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            notice_log = Path(temp_dir) / "feishu.log"
            with mock.patch("app.cli._PRODUCTION_NOTICE_LOG", notice_log), mock.patch(
                "app.cli.subprocess.Popen"
            ) as popen, mock.patch("app.cli.time.monotonic", return_value=120.0), contextlib.redirect_stdout(
                io.StringIO()
            ) as output:
                _emit_production_stage(
                    "ASR",
                    "started",
                    "slices=38",
                    100.0,
                    notify=True,
                )

            logged = output.getvalue()
            self.assertIn('"elapsed_seconds": 20.0', logged)
            self.assertIn('"timestamp_taipei":', logged)
            self.assertIn("Feishu notification dispatched: ASR/started", logged)
            self.assertTrue(popen.called)
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.STDOUT)
            self.assertEqual(popen.call_args.args[0][1:3], ["-X", "utf8"])
            self.assertIn("[dispatch]", notice_log.read_text(encoding="utf-8"))
            self.assertFalse(popen.return_value.wait.called)

    def test_production_stage_notification_spawn_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            notice_log = Path(temp_dir) / "feishu.log"
            with mock.patch("app.cli._PRODUCTION_NOTICE_LOG", notice_log), mock.patch(
                "app.cli.subprocess.Popen", side_effect=OSError("spawn failed")
            ), contextlib.redirect_stdout(io.StringIO()) as output:
                _emit_production_stage("ASR", "started", "slices=1", 0.0, notify=True)

            self.assertIn("Feishu notification spawn failed", output.getvalue())
            self.assertIn("[spawn-error]", notice_log.read_text(encoding="utf-8"))

    def test_final_mac_cleanup_notice_is_dispatched_once_across_recovery(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            notice_log = Path(temp_dir) / "production_feishu_notices.log"
            with mock.patch("app.cli._PRODUCTION_NOTICE_LOG", notice_log), mock.patch(
                "app.cli.subprocess.Popen"
            ) as popen, contextlib.redirect_stdout(io.StringIO()):
                first = _emit_production_stage_once(
                    "Mac ASR 远端清理结果",
                    "completed",
                    "清理状态=clean；尝试次数=0",
                    100.0,
                    receipt_name="mac_asr_cleanup_notice.json",
                )
                second = _emit_production_stage_once(
                    "Mac ASR 远端清理结果",
                    "completed",
                    "清理状态=clean；尝试次数=0",
                    100.0,
                    receipt_name="mac_asr_cleanup_notice.json",
                )

            self.assertTrue(first)
            self.assertFalse(second)
            popen.assert_called_once()
            receipt = json.loads((Path(temp_dir) / "mac_asr_cleanup_notice.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "dispatched")

    def test_edl_timeline_respects_selected_video_ids(self):
        selected_id = "aaa11111111"
        other_id = "bbb22222222"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline.ale").write_text("fixture", encoding="utf-8")
            (root / "Timeline.edl").write_text("fixture", encoding="utf-8")
            audit_dir = root / "comment_audit"
            audit_dir.mkdir()
            (audit_dir / "selected.raw_vs_parser.json").write_text(
                json.dumps({
                    "video_id": selected_id,
                    "source_video_url": f"https://youtu.be/{selected_id}",
                    "slice_decisions": [],
                }),
                encoding="utf-8",
            )
            (audit_dir / "other.raw_vs_parser.json").write_text(
                json.dumps({
                    "video_id": other_id,
                    "source_video_url": f"https://youtu.be/{other_id}",
                    "slice_decisions": [],
                }),
                encoding="utf-8",
            )
            ale_rows = [
                {"Name": f"[2026-10-03][{selected_id}] selected.mp4"},
                {"Name": f"[2026-10-03][{other_id}] other.mp4"},
            ]
            events = [
                {"index": 1, "src_in_timecode": "00:00:00:00", "src_out_timecode": "00:00:10:00"},
                {"index": 2, "src_in_timecode": "00:00:10:00", "src_out_timecode": "00:00:20:00"},
            ]
            with mock.patch("scripts.materialize_edl_audio_slices.parse_ale_rows", return_value=ale_rows), \
                    mock.patch("scripts.materialize_edl_audio_slices.timecode_to_seconds", side_effect=[0, 20, 20, 40]), \
                    mock.patch("app.songfind.comment_precheck.parse_edl_events", return_value=events), \
                    mock.patch("app.songfind.comment_precheck.parse_ale_frame_rate", return_value=60):
                text = _build_edl_timeline_text(root, [selected_id])

        self.assertIn(f"### [2026-10-03][{selected_id}]", text)
        self.assertIn(f"https://youtu.be/{selected_id}", text)
        self.assertNotIn(other_id, text)
        self.assertNotIn(f"https://youtu.be/{other_id}", text)

    def test_merged_gpt_prompt_preserves_songlist_and_uses_biliup_context_for_v3_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "网页搜歌提示词_第01组.txt"
            prompt.write_text("ASR prompt\n", encoding="utf-8")
            biliup_context = {
                "items": [{
                    "video_id": "djQmHDF960c",
                    "submission_url": "",
                    "source_url": "https://www.youtube.com/watch?v=djQmHDF960c",
                    "original_title": "歌枠 お披露目",
                    "template_name": "测试模板",
                    "app_template": "${template_title}${index}[${date}]${translated_title}",
                    "resolved_title_skeleton": "【歌切】[2026-09-27]<translated_title>",
                    "part_count": 1,
                    "part_titles": [],
                }],
                "naming_prompt": (
                    "待命名稿件：\nvideo_id: djQmHDF960c\n"
                    "来源直播链接（仅供核对）：https://www.youtube.com/watch?v=djQmHDF960c\n"
                    "稿件链接：（尚未投稿）\n原标题：歌枠 お披露目\n"
                    "APP 模板：${template_title}${index}[${date}]${translated_title}\n"
                    "变量已展开的完整标题骨架：【歌切】[2026-09-27]<translated_title>\n"
                    "当前分 P 数：1\n"
                ),
            }
            text = _build_merged_gpt_prompt([prompt], biliup_context=biliup_context)

        self.assertIn("始终生成一个完整标准歌单 Markdown 文件", text)
        self.assertIn("三个 ` ```text ` 歌单代码块", text)
        self.assertIn("不得输出不可复制的富文本", text)
        self.assertIn("英文文件名不等于英文翻译", text)
        self.assertIn("唯一的 `biliup-title-naming/v3` JSON 代码块必须放在同一个 Markdown 文件末尾", text)
        self.assertIn("不得另附 JSON 文件、不得只返回 JSON", text)
        self.assertIn("作为可下载 `.md` 附件返回", text)
        self.assertIn("附件文件名使用短 ASCII 英文名 `songlist_vtuber_group01_merged.md`", text)
        self.assertIn("只返回单行 `ATTACHMENT_UNAVAILABLE`", text)
        self.assertIn("不要输出文件正文、部分正文或长摘要", text)
        self.assertNotIn("四反引号外层 `markdown` 代码块承载整个文件", text)
        self.assertIn("逐项原样使用本机 Biliup 命名上下文提供的 `video_id`、`submission_url`", text)
        self.assertIn("APP 模板：${template_title}${index}[${date}]${translated_title}", text)
        self.assertIn("来源直播链接（仅供核对）", text)
        self.assertIn("`NN. 歌名 - 歌手`", text)
        self.assertIn("不得翻译歌曲名、使用时间索引格式", text)
        self.assertIn("或把直播原标题拆成句子/短语作为分 P", text)
        self.assertIn("必须逐行、一对一、按顺序复制本轮最终 Markdown 中该视频 `## 主歌单`", text)
        self.assertIn("如果是文件名或 V1 编号，只是源文件标识，绝不能写入 `part_titles`", text)
        self.assertIn("V1-00xx、V1-00yy", text)
        self.assertNotIn("V1-0032", text)
        self.assertIn("V3 JSON", text)
        self.assertIn("每个来源视频都必须在末尾 V3 JSON 中恰有一项", text)
        self.assertIn("## 主歌单", text)
        self.assertIn("## 开始时间版索引", text)
        self.assertIn("## 起止时间版索引", text)
        self.assertNotIn(str(prompt.parent), text)

    def test_merged_gpt_prompt_preserves_legacy_source_fields_and_removes_v3_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "网页搜歌提示词_第01组.txt"
            prompt.write_text(
                "ASR search instructions\n"
                "\n"
                "## 未匹配稿件清单\n"
                "1. video_id: djQmHDF960c\n"
                "原标题：历史标题资料\n"
                "APP 模板：群友推荐 ${translated_title}\n"
                "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
                "此项没有打开的稿件。\n"
                "### 旧版说明\n"
                "不要让这段内容影响其他搜歌输入。\n"
                "\n"
                "## 歌词核验\n"
                "保留歌词搜索。\n"
                "\n"
                "如果来源没有匹配，\n"
                "不得输出该视频的 V3 JSON。\n"
                "若未匹配到打开的稿件，不得生成该视频的 V3 JSON。\n"
                "若分P数量不匹配，不输出 V3 JSON。\n",
                encoding="utf-8",
            )
            video_id = "djQmHDF960c"
            text = _build_merged_gpt_prompt(
                [prompt],
                biliup_context={
                    "items": [{
                        "video_id": video_id,
                        "original_title": "原始标题",
                        "app_template": "群友推荐 ${translated_title}",
                        "resolved_title_skeleton": "群友推荐 <translated_title>",
                    }],
                    "naming_prompt": (
                        f"待命名稿件：\nvideo_id: {video_id}\n原标题：原始标题\n"
                        "APP 模板：群友推荐 ${translated_title}\n"
                        "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
                    ),
                },
            )

        self.assertIn("ASR search instructions", text)
        self.assertIn("V3 JSON 的 items 必须严格按全部输入 video_id 各生成一项", text)
        self.assertIn("## 歌词核验", text)
        self.assertIn("保留歌词搜索。", text)
        self.assertNotIn("## 未匹配稿件清单", text)
        self.assertIn("## 来源资料（本轮所有来源都需要完整 V3 命名项）", text)
        self.assertIn("video_id: djQmHDF960c", text)
        self.assertIn("原标题：历史标题资料", text)
        self.assertIn("APP 模板：群友推荐 ${translated_title}", text)
        self.assertIn("变量已展开的完整标题骨架：群友推荐 <translated_title>", text)
        self.assertNotIn("此项没有打开的稿件。", text)
        self.assertNotIn("如果来源没有匹配，", text)
        self.assertNotIn("不得输出该视频的 V3 JSON。", text)
        self.assertIn("所有输入来源都必须保留各自的 V3 命名项", text)
        self.assertNotIn("若未匹配到打开的稿件，不得生成该视频的 V3 JSON", text)
        self.assertNotIn("若分P数量不匹配，不输出 V3 JSON", text)

    def test_merged_gpt_prompt_removes_legacy_empty_url_title_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "网页搜歌提示词_第01组.txt"
            prompt.write_text(
                "ASR search instructions\n\n"
                "submission_url 为空时，不得输出该视频的 V3 标题，final_title 留空。\n\n"
                "继续联网核实歌词。\n",
                encoding="utf-8",
            )
            video_id = "djQmHDF960c"
            text = _build_merged_gpt_prompt(
                [prompt],
                biliup_context={
                    "items": [{
                        "video_id": video_id,
                        "submission_url": "",
                        "original_title": "原始标题",
                        "app_template": "群友推荐 ${translated_title}",
                        "resolved_title_skeleton": "群友推荐 <translated_title>",
                    }],
                    "naming_prompt": (
                        f"待命名稿件：\nvideo_id: {video_id}\n原标题：原始标题\n"
                        "APP 模板：群友推荐 ${translated_title}\n"
                        "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
                    ),
                },
            )

        self.assertNotIn("不得输出该视频的 V3 标题", text)
        self.assertNotIn("final_title 留空", text)
        self.assertIn("不得因稿件链接为空、当前标签页未打开", text)
        self.assertIn("继续联网核实歌词。", text)

    def test_build_biliup_v3_context_uses_clip_date_without_misusing_edl_event_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "[2026-10-03][djQmHDF960c] sample"
            folder.mkdir()
            client = mock.Mock()
            client.call_tool.return_value = {
                "items": [{"video_id": "djQmHDF960c"}],
                "naming_prompt": "v3 prompt",
            }
            with mock.patch("app.cli._folder_by_video_id", return_value={"djQmHDF960c": folder}), \
                    mock.patch("app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client):
                result = _build_biliup_v3_context(
                    Path(tmp), ["djQmHDF960c"], uid=12345
                )

        self.assertEqual(result["naming_prompt"], "v3 prompt")
        client.call_tool.assert_called_once_with(
            "get_batch_title_context",
            {"items": [{"videoId": "djQmHDF960c", "clipDate": "2026-10-03"}], "uid": 12345},
        )

    def test_build_biliup_v3_context_uses_timeline_source_manifest_not_render_output(self):
        video_id = "djQmHDF960c"
        with tempfile.TemporaryDirectory() as tmp:
            timeline_root = Path(tmp) / "timeline-work"
            render_root = Path(tmp) / "resolve-output"
            timeline_root.mkdir()
            render_root.mkdir()
            (timeline_root / "timeline_sources.json").write_text(
                json.dumps({"sources": [{"video_id": video_id, "clip_date": "2026-10-03"}]}),
                encoding="utf-8",
            )
            # A conflicting render folder must not influence the V3 context.
            (render_root / f"[2026-10-07][{video_id}] source").mkdir()
            client = mock.Mock()
            client.call_tool.return_value = {
                "items": [{"video_id": video_id}],
                "naming_prompt": "v3 prompt",
            }
            with mock.patch("app.cli._folder_by_video_id", side_effect=AssertionError("must not inspect render output")), \
                    mock.patch("app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client):
                result = _build_biliup_v3_context(
                    timeline_root,
                    [video_id],
                    uid=12345,
                )

        self.assertEqual(result["items"], [{"video_id": video_id}])
        client.call_tool.assert_called_once_with(
            "get_batch_title_context",
            {"items": [{"videoId": video_id, "clipDate": "2026-10-03"}], "uid": 12345},
        )

    def test_build_biliup_v3_context_uses_exact_video_id_fallback_only_when_date_is_missing(self):
        video_id = "shtv2FbPF-w"
        with tempfile.TemporaryDirectory() as tmp:
            timeline_root = Path(tmp) / "timeline-work"
            timeline_root.mkdir()
            (timeline_root / "timeline_sources.json").write_text(
                json.dumps({"sources": [{"video_id": video_id, "source_name": "source-without-date.mp4"}]}),
                encoding="utf-8",
            )
            client = mock.Mock()
            client.call_tool.return_value = {
                "items": [{
                    "video_id": video_id,
                    "source_date": "2026-10-12",
                    "source_resolution": "vtuber_folder",
                }],
                "naming_prompt": f"video_id: {video_id}\n来源标题：已恢复",
            }
            with mock.patch("app.cli._vtuber_source_dates", return_value={}), mock.patch(
                "app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client
            ):
                result = _build_biliup_v3_context(timeline_root, [video_id], uid=12345)

        client.call_tool.assert_called_once_with(
            "get_batch_title_context",
            {"items": [{"videoId": video_id}], "uid": 12345},
        )
        self.assertEqual(
            result["source_date_recovery"],
            [{
                "video_id": video_id,
                "clip_date": "2026-10-12",
                "recovered_from": "vtuber_folder",
                "source_name": "source-without-date.mp4",
            }],
        )

    def test_build_biliup_v3_context_retries_exact_id_lookup_before_failing(self):
        video_id = "shtv2FbPF-w"
        with tempfile.TemporaryDirectory() as tmp:
            timeline_root = Path(tmp) / "timeline-work"
            timeline_root.mkdir()
            (timeline_root / "timeline_sources.json").write_text(
                json.dumps({"sources": [{"video_id": video_id, "source_name": "source-without-date.mp4"}]}),
                encoding="utf-8",
            )
            client = mock.Mock()
            client.call_tool.side_effect = [
                RuntimeError("batch source lookup failed"),
                RuntimeError("first ID lookup failed"),
                RuntimeError("second ID lookup failed"),
                {
                    "items": [{"video_id": video_id, "source_date": "2026-10-12"}],
                    "naming_prompt": f"video_id: {video_id}\n来源标题：已恢复",
                },
                RuntimeError("combined context unavailable"),
            ]
            with mock.patch("app.cli._vtuber_source_dates", return_value={}), mock.patch(
                "app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client
            ), mock.patch("app.cli.time.sleep"):
                result = _build_biliup_v3_context(timeline_root, [video_id], uid=12345)

        self.assertEqual(client.call_tool.call_count, 5)
        self.assertEqual([item["video_id"] for item in result["items"]], [video_id])
        self.assertEqual(result["naming_prompt"], f"video_id: {video_id}\n来源标题：已恢复")
        self.assertEqual(result["context_errors"], [])

    def test_v3_prompt_has_non_ambiguous_protocol_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "asr.txt"
            prompt.write_text("ASR prompt\n", encoding="utf-8")
            text = _build_merged_gpt_prompt(
                [prompt],
                biliup_context={
                    "items": [{"video_id": "bbb22222222"}],
                    "naming_prompt": "video_id: bbb22222222\n原标题：标题\nAPP 模板：群友推荐\n变量已展开的完整标题骨架：群友推荐 <translated_title>",
                },
            )

        self.assertIn("biliup-songlist-prompt-protocol: biliup-title-naming/v3", text)
        self.assertIn("不得复用、降级到或合并 V2 命名提示词", text)

    def test_build_biliup_v3_context_recovers_every_source_after_batch_lookup_error(self):
        selected_id = "aaa11111111"
        unmatched_id = "bbb22222222"
        with tempfile.TemporaryDirectory() as tmp:
            selected_folder = Path(tmp) / f"[2026-10-03][{selected_id}] selected"
            unmatched_folder = Path(tmp) / f"[2026-10-03][{unmatched_id}] unmatched"
            client = mock.Mock()
            client.call_tool.side_effect = [
                RuntimeError("batch response omitted one source"),
                {"items": [{"video_id": selected_id}], "naming_prompt": "selected prompt"},
                {"items": [{"video_id": unmatched_id}], "naming_prompt": "second prompt"},
                {
                    "items": [{"video_id": selected_id}, {"video_id": unmatched_id}],
                    "naming_prompt": "selected prompt\nsecond prompt",
                },
            ]
            with mock.patch(
                "app.cli._folder_by_video_id",
                return_value={selected_id: selected_folder, unmatched_id: unmatched_folder},
            ), mock.patch(
                "app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client
            ):
                result = _build_biliup_v3_context(
                    Path(tmp), [selected_id, unmatched_id], uid=12345
                )

        self.assertEqual([item["video_id"] for item in result["items"]], [selected_id, unmatched_id])
        self.assertEqual(result["naming_prompt"], "selected prompt\nsecond prompt")
        self.assertEqual(result["context_errors"], [])
        self.assertEqual(client.call_tool.call_count, 4)

    def test_build_biliup_v3_context_never_returns_a_partial_source_set(self):
        first_id = "aaa11111111"
        second_id = "bbb22222222"
        with tempfile.TemporaryDirectory() as tmp:
            folders = {
                first_id: Path(tmp) / f"[2026-10-03][{first_id}] first",
                second_id: Path(tmp) / f"[2026-10-03][{second_id}] second",
            }
            client = mock.Mock()
            client.call_tool.side_effect = [
                RuntimeError("batch response omitted one source"),
                {"items": [{"video_id": first_id}], "naming_prompt": "first prompt"},
                RuntimeError("source context request failed"),
                {"items": [{"video_id": first_id}], "naming_prompt": "first prompt"},
            ]
            with mock.patch("app.cli._folder_by_video_id", return_value=folders), mock.patch(
                "app.biliup_mcp.BiliupMcpClient.from_default_config", return_value=client
            ):
                with self.assertRaisesRegex(RuntimeError, f"V3 命名上下文未覆盖全部来源.*{second_id}"):
                    _build_biliup_v3_context(Path(tmp), [first_id, second_id], uid=12345)

        self.assertEqual(client.call_tool.call_count, 6)

    def test_v3_prompt_refuses_to_emit_without_complete_source_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "asr.txt"
            prompt.write_text("ASR prompt\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "必须包含每个来源的完整 Biliup 命名上下文"):
                _build_merged_gpt_prompt(
                    [prompt],
                    biliup_context={"items": [], "naming_prompt": ""},
                )

    def test_open_tab_status_does_not_suppress_v3_title_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "asr.txt"
            prompt.write_text("ASR prompt\n", encoding="utf-8")
            text = _build_merged_gpt_prompt(
                [prompt],
                biliup_context={
                    "items": [{"video_id": "aCGpCUoInOk"}],
                    "naming_prompt": (
                        "video_id: aCGpCUoInOk\n"
                        "原标题：歌枠リレーで歌う\n"
                        "APP 模板：${template_title}${index}[${date}]${translated_title}\n"
                        "变量已展开的完整标题骨架：【歌切】[2026-10-11]<translated_title>"
                    ),
                },
            )

        self.assertIn("video_id: aCGpCUoInOk", text)
        self.assertIn("原标题：歌枠リレーで歌う", text)
        self.assertIn("完整标题骨架：【歌切】[2026-10-11]<translated_title>", text)
        self.assertIn("本轮输入中的每个来源视频都必须在末尾 V3 JSON 中恰有一项", text)
        self.assertIn("part_titles` 数量必须按本轮该视频已核实的主歌单行数生成", text)
        self.assertIn("稿件页状态不决定该来源的命名结果", text)

    def test_selected_file_transcription_accepts_external_wav_slice(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "V1-0001_example.wav"
            audio.write_bytes(b"wav")

            files = _validate_video_file_targets(
                [str(audio)],
                {"batch": {"exts": [".mp4"]}},
            )

        self.assertEqual(files, [str(audio.resolve())])

    def _write_prompt_with_song_count(self, path: Path, song_count: int) -> None:
        lines = []
        for idx in range(song_count):
            lines.extend([f"文件: sample{idx + 1}.mp4", "转写文本:", f"prompt text {idx + 1}"])
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_selects_needs_asr_targets_for_comment_covered_mode(self):
        target_ids = ["aaa11111111", "bbb22222222", "ccc33333333"]
        precheck = {
            "items": [
                {
                    "video_id": "aaa11111111",
                    "decision": "comment_ok",
                    "slice_decisions": [{"decision": "use_comment"}],
                },
                {
                    "video_id": "bbb22222222",
                    "decision": "needs_asr",
                    "slice_decisions": [{"decision": "needs_asr"}],
                },
                {
                    "video_id": "ccc33333333",
                    "decision": "comment_ok",
                    "slice_decisions": [{"decision": "use_comment"}],
                },
            ]
        }

        self.assertEqual(_select_full_folder_asr_target_ids(target_ids, precheck, "all"), target_ids)
        self.assertEqual(_select_full_folder_asr_target_ids(target_ids, precheck, "needs_asr"), ["bbb22222222"])
        self.assertEqual(_select_full_folder_srt_prefill_target_ids(target_ids, precheck, "needs_asr"), ["bbb22222222"])

    def test_comment_first_defaults_to_external_audio_workspace(self):
        args = _base_parser().parse_args(["full-folder-identify", r"E:\clip\a", "--video-id", "aaa11111111"])
        self.assertEqual(args.asr_mode, "needs_asr")
        self.assertEqual(args.asr_source, "audio_first")
        self.assertEqual(args.asr_audio_format, "wav")
        self.assertEqual(args.remote_asr, "auto")
        self.assertEqual(args.remote_asr_host, "daily-song-list-mac")
        self.assertEqual(args.remote_asr_share, 0.333)
        self.assertEqual(args.device, "auto")
        self.assertEqual(args.video_id, ["aaa11111111"])
        self.assertEqual(_default_asr_work_root(Path(r"E:\clip\a")), Path(r"E:\clip\_asr_work\a").resolve())

    def test_full_folder_accepts_separate_resolve_output_root(self):
        args = _base_parser().parse_args([
            "full-folder-identify",
            r"G:\mcpDavinci\timeline5_20261008",
            "--render-output-root",
            r"E:\clip\a",
        ])

        self.assertEqual(Path(args.render_output_root), Path(r"E:\clip\a"))

    def test_full_folder_does_not_delete_small_direct_videos_by_default(self):
        args = _base_parser().parse_args(["full-folder-identify", r"E:\clip\a"])

        self.assertEqual(args.delete_small_direct_videos_mb, 0.0)

    def test_cleanup_ignored_rendered_slices_parser_defaults_to_bounded_checks(self):
        args = _base_parser().parse_args([
            "cleanup-ignored-rendered-slices",
            r"G:\mcpDavinci\timeline5_20261008",
            r"E:\clip\a",
        ])

        self.assertEqual(args.command, "cleanup-ignored-rendered-slices")
        self.assertEqual(args.max_mb, 5.0)
        self.assertEqual(args.stable_seconds, 8.0)

    def test_audio_first_full_folder_disables_redundant_separation(self):
        args = _base_parser().parse_args(["full-folder-identify", r"E:\clip\a"])

        self.assertEqual(
            _full_folder_runner_config_overrides(args),
            {
                "asr": {"language": "ja"},
                "separation": {"enabled": False},
                "songfind": {
                    "parallel_transcribe_workers": 2,
                    "quality_retry_max_attempts": 0,
                    "quality_retry_time_budget_sec": 60,
                    "quality_retry_models": "",
                },
            },
        )

    def test_audio_first_full_folder_preserves_explicit_worker_count(self):
        args = _base_parser().parse_args(
            ["full-folder-identify", r"E:\clip\a", "--parallel-transcribe-workers", "2", "--language", "ja"]
        )

        self.assertEqual(
            _full_folder_runner_config_overrides(args),
            {
                "asr": {"language": "ja"},
                "songfind": {
                    "parallel_transcribe_workers": 2,
                    "quality_retry_max_attempts": 0,
                    "quality_retry_time_budget_sec": 60,
                    "quality_retry_models": "",
                },
                "separation": {"enabled": False},
            },
        )

    def test_comment_first_reports_title_review_without_blocking_unrelated_asr(self):
        precheck = {
            "title_review_prompt": r"E:\clip\a\GPT歌单归属核对_无歌手同名歧义.md",
            "items": [
                {
                    "video_id": "aaa11111111",
                    "slice_decisions": [
                        {
                            "event_number": 7,
                            "song": "Same Name",
                            "decision": "needs_title_review",
                        },
                        {
                            "event_number": 8,
                            "song": "Unknown from comment timing",
                            "decision": "needs_asr",
                        },
                    ],
                }
            ],
        }
        notice = _title_review_notice(precheck, "needs_asr")
        self.assertIn("1 段", notice)
        self.assertIn("title-review", notice)
        self.assertEqual(
            _select_full_folder_asr_target_ids(["aaa11111111"], precheck, "needs_asr"),
            ["aaa11111111"],
        )
        self.assertEqual(_title_review_notice(precheck, "all"), "")

    def test_asr_files_for_video_prefers_external_audio_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-18][aaa11111111] sample"
            folder.mkdir()
            audio = root / "_asr_work" / "V1-0001_aaa11111111.wav"
            audio.parent.mkdir()
            audio.write_bytes(b"wav")
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "slice_decisions": [{"event_number": 1, "decision": "needs_asr", "local_file_path": ""}],
                    }
                ]
            }
            files = _asr_files_for_video(
                folder,
                precheck,
                "aaa11111111",
                "needs_asr",
                {"batch": {"exts": [".mp4"]}},
                audio_files_by_video_id={"aaa11111111": [str(audio)]},
            )
        self.assertEqual(files, [str(audio.resolve())])

    def test_all_mode_prefers_external_audio_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-18][aaa11111111] sample"
            folder.mkdir()
            audio = root / "_asr_work" / "V1-0001_aaa11111111.wav"
            audio.parent.mkdir()
            audio.write_bytes(b"wav")
            files = _asr_files_for_video(
                folder,
                {"items": []},
                "aaa11111111",
                "all",
                {"batch": {"exts": [".mp4"]}},
                audio_files_by_video_id={"aaa11111111": [str(audio)]},
            )
        self.assertEqual(files, [str(audio.resolve())])

    def test_needs_asr_targets_ignore_missing_folder_when_comments_cover_all_slices(self):
        target_ids = ["aaa11111111", "bbb22222222"]
        precheck = {
            "items": [
                {
                    "video_id": "aaa11111111",
                    "decision": "needs_asr",
                    "expected_count": 2,
                    "local_file_count": 0,
                    "slice_decisions": [
                        {"index": 1, "decision": "use_comment", "local_file_path": ""},
                        {"index": 2, "decision": "use_comment", "local_file_path": ""},
                    ],
                },
                {
                    "video_id": "bbb22222222",
                    "decision": "needs_asr",
                    "expected_count": 2,
                    "local_file_count": 0,
                    "slice_decisions": [
                        {"index": 1, "decision": "use_comment", "local_file_path": ""},
                        {"index": 2, "decision": "needs_asr", "local_file_path": ""},
                    ],
                },
            ]
        }

        self.assertEqual(_select_full_folder_asr_target_ids(target_ids, precheck, "needs_asr"), ["bbb22222222"])
        self.assertEqual(_asr_slice_count_for_video(precheck, "aaa11111111", "needs_asr", 2), 0)
        self.assertEqual(_asr_slice_count_for_video(precheck, "bbb22222222", "needs_asr", 2), 1)

    def test_deleted_small_needs_asr_slice_is_filtered_from_full_folder_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-16][aaa11111111] sample"
            folder.mkdir()
            deleted_file = folder / "V1-0023_sample.mp4"
            deleted_file.write_bytes(b"small")
            deleted_paths = [str(deleted_file)]
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 10, "event_number": 23, "decision": "needs_asr", "local_file_path": str(deleted_file)}
                        ],
                    },
                    {
                        "video_id": "bbb22222222",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 1, "event_number": 1, "decision": "needs_asr", "local_file_path": ""}
                        ],
                    },
                ]
            }

            deleted = _deleted_event_indices_by_video_id(deleted_paths)
            targets = _filter_deleted_small_asr_targets(["aaa11111111", "bbb22222222"], precheck, deleted)

        self.assertEqual(deleted, {"aaa11111111": {23}})
        self.assertEqual(targets, ["bbb22222222"])

    def test_wait_ready_allows_stable_small_direct_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-18][aaa11111111] sample"
            folder.mkdir()
            first = folder / "V1-0001_sample.mp4"
            second = folder / "V1-0002_sample.mp4"
            first.write_bytes(b"large-enough")
            second.write_bytes(b"x")
            old_time = 1000
            os.utime(first, (old_time, old_time))
            os.utime(second, (old_time, old_time))

            ready, statuses = _full_folder_ready_targets(
                root,
                ["aaa11111111"],
                {"aaa11111111": 2},
                {"batch": {"exts": [".mp4"]}},
                {},
                stable_seconds=8,
                min_size_bytes=5,
                now=old_time + 10,
            )

        self.assertEqual([(video_id, path.name) for video_id, path in ready], [("aaa11111111", folder.name)])
        self.assertIn("稳定后将删除小片 1 个", statuses["aaa11111111"])

    def test_dopus_full_folder_commands_use_explicit_asr_modes(self):
        repo_root = Path(__file__).resolve().parents[1]
        default_command = (repo_root / "dopus_user_commands" / "全文件夹识别.ouc").read_text(encoding="utf-8")
        comment_first_command = (
            repo_root / "dopus_user_commands" / "全文件夹识别（评论优先）.ouc"
        ).read_text(encoding="utf-8")
        full_folder_wrapper = (repo_root / "run_comment_timestamp_precheck.bat").read_text(encoding="utf-8")
        timeline_sop_source = (repo_root / "scripts" / "timeline_number_sop.py").read_text(encoding="utf-8")

        self.assertIn("--asr-mode all", default_command)
        self.assertIn("--asr-source audio_first", default_command)
        self.assertIn("--asr-audio-format wav", default_command)
        self.assertIn("comment_audit", default_command)
        self.assertIn("--models whisper_transformers:ja_760m", full_folder_wrapper)
        self.assertIn("--primary-model whisper_transformers.ja_760m", full_folder_wrapper)
        self.assertIn("--remote-asr-model whisper_transformers:ja_760m", full_folder_wrapper)
        self.assertIn("--remote-asr-share 0.333", full_folder_wrapper)
        self.assertIn("--asr-work-root", (repo_root / "scripts" / "timeline_number_sop.py").read_text(encoding="utf-8"))
        self.assertIn('RUNS_ROOT = REPO_ROOT / "run_artifacts" / "timeline_sop_runs"', timeline_sop_source)
        self.assertIn("run_artifacts\\asr_logs", full_folder_wrapper)
        self.assertNotIn("faster_whisper:small", full_folder_wrapper)
        self.assertNotIn("mlx-community/whisper-small-mlx", full_folder_wrapper)
        self.assertNotIn("--remote-asr-model mlx-community/whisper-small-mlx", default_command)
        self.assertNotIn("clickData.func.qualifiers", default_command)
        self.assertIn("--asr-mode needs_asr", comment_first_command)
        self.assertIn("--asr-source audio_first", comment_first_command)
        self.assertIn(
            r"G:\codex-work\song_serch_lyrics\run_comment_timestamp_precheck.bat",
            comment_first_command,
        )
        self.assertNotIn(r"C:\Users\终焉\Documents\Codex\song_serch_lyrics", comment_first_command)
        self.assertNotIn("--asr-mode all", comment_first_command)
        self.assertNotIn("clickData.func.qualifiers", comment_first_command)

    def test_full_folder_cli_rejects_whisper_small(self):
        from app.cli import _base_parser

        parser = _base_parser()
        for option, value in (
            ("--models", "faster_whisper:small"),
            ("--primary-model", "faster_whisper.small"),
            ("--remote-asr-model", "mlx-community/whisper-small-mlx"),
        ):
            with self.subTest(option=option), self.assertRaises(SystemExit):
                parser.parse_args(["full-folder-identify", r"E:\clip\a", option, value])

    def test_full_folder_bat_does_not_override_button_asr_mode(self):
        repo_root = Path(__file__).resolve().parents[1]
        bat = (repo_root / "run_comment_timestamp_precheck.bat").read_text(encoding="utf-8")

        self.assertIn("chcp 65001 >nul", bat)
        self.assertIn('set "PYTHONUTF8=1"', bat)
        self.assertIn('set "PYTHONIOENCODING=utf-8"', bat)
        self.assertNotIn("--asr-mode needs_asr %EXTRA_ARGS%", bat)
        self.assertNotIn("%EXTRA_ARGS% --asr-mode needs_asr", bat)
        self.assertIn("full-folder-identify", bat)
        self.assertIn("%EXTRA_ARGS%", bat)

    def test_comment_timestamp_precheck_cli_uses_comment_json_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tTracks\nData\n[2026-06-29][cli123DEF45]source.mp4\tV1\n",
                encoding="utf-8",
            )
            folder = root / "[2026-06-29][cli123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            json_dir = root / "yt-dlp-json"
            json_dir.mkdir()
            info_json = json_dir / "cli123DEF45.info.json"
            info_json.write_text(
                json.dumps({"comments": [{"content": "0:08:53 CLI JSON Song / CLI JSON Artist"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with mock.patch.object(
                sys,
                "argv",
                [
                    "python -m app.cli",
                    "comment-timestamp-precheck",
                    str(root),
                    "--comment-json-dir",
                    str(json_dir),
                    "--asr-targets",
                    "none",
                ],
            ), mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources",
                side_effect=AssertionError("network fetch should not run"),
            ), contextlib.redirect_stdout(stdout):
                main()

        result = json.loads(stdout.getvalue())
        item = result["items"][0]
        self.assertEqual(item["comment_json_path"], str(info_json.resolve()))
        self.assertEqual(item["decision"], "comment_candidate_complete")
        self.assertEqual(item["slice_decisions"][0]["song"], "CLI JSON Song")
        self.assertEqual(item["slice_decisions"][0]["artist"], "CLI JSON Artist")

    def test_comment_timestamp_precheck_cli_defaults_comment_json_cache_under_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tTracks\nData\n[2026-06-29][cli123DEF45]source.mp4\tV1\n",
                encoding="utf-8",
            )
            folder = root / "[2026-06-29][cli123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            stdout = io.StringIO()
            raw_info = {"comments": [{"text": "0:08:53 Default Cache Song / Default Cache Artist"}], "description": ""}

            with mock.patch.object(
                sys,
                "argv",
                [
                    "python -m app.cli",
                    "comment-timestamp-precheck",
                    str(root),
                    "--asr-targets",
                    "none",
                ],
            ), mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                return_value=(
                    [[CommentSong("0:08:53", "Default Cache Song", "Default Cache Artist", "")]],
                    raw_info,
                ),
            ), contextlib.redirect_stdout(stdout):
                main()

            result = json.loads(stdout.getvalue())
            info_json = root / "youtube_comment_raw" / "cli123DEF45.info.json"
            self.assertTrue(info_json.is_file())
            self.assertEqual(result["items"][0]["comment_json_path"], str(info_json.resolve()))
            self.assertEqual(result["items"][0]["slice_decisions"][0]["song"], "Default Cache Song")
            self.assertEqual(
                result["comment_audit"]["audit_dir"],
                str((root / "comment_audit").resolve()),
            )
            self.assertTrue(Path(result["comment_audit"]["manifest"]).is_file())

    def test_comment_songlist_mini_cli_uses_comment_json_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tTracks\nData\n[2026-06-29][cli123DEF45]source.mp4\tV1\n",
                encoding="utf-8",
            )
            folder = root / "[2026-06-29][cli123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            json_dir = root / "yt-dlp-json"
            json_dir.mkdir()
            info_json = json_dir / "cli123DEF45.info.json"
            info_json.write_text(
                json.dumps({"comments": [{"content": "0:08:53 Mini JSON Song / Mini JSON Artist"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            output = root / "mini.md"
            stdout = io.StringIO()

            with mock.patch.object(
                sys,
                "argv",
                [
                    "python -m app.cli",
                    "comment-songlist-mini",
                    str(root),
                    "--comment-json-dir",
                    str(json_dir),
                    "--output",
                    str(output),
                ],
            ), mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources",
                side_effect=AssertionError("network fetch should not run"),
            ), contextlib.redirect_stdout(stdout):
                main()

            result = json.loads(stdout.getvalue())
            text = output.read_text(encoding="utf-8")
            json_output = root / "comment-mini-latest.json"
            self.assertTrue(json_output.is_file())
            self.assertEqual(result["json_output"], str(json_output.resolve()))
            self.assertEqual(
                json.loads(json_output.read_text(encoding="utf-8"))["items"][0]["decision"],
                "comment_candidate_complete",
            )
            self.assertEqual(
                result["items"][0]["decision"],
                "comment_candidate_complete",
            )
            self.assertIn("01. Mini JSON Song - Mini JSON Artist", text)
            self.assertEqual(
                result["comment_audit"]["audit_dir"],
                str((root / "comment_audit").resolve()),
            )
            self.assertTrue(Path(result["comment_audit"]["markdown"]).is_file())

    def test_full_folder_wait_targets_filter_ignored_edl_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "\n".join(
                    [
                        "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00",
                        "002  AX       V     C        00:10:00:00 00:11:00:00 00:01:00:00 00:02:00:00",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "\n".join(
                    [
                        "Column",
                        "Name\tTracks",
                        "Data",
                        "[2026-06-29][abc123DEF45]source.mp4\tV1",
                        "[2026-06-29][abc123DEF45]source.mp4\tV1",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "ignore_edl_events.txt").write_text("Timeline 1 #2\n", encoding="utf-8")

            target_ids, expected_counts = _resolve_full_folder_wait_targets(root)

        self.assertEqual(target_ids, ["abc123DEF45"])
        self.assertEqual(expected_counts, {"abc123DEF45": 1})

    def test_needs_asr_mode_rejects_comment_complete_queue(self):
        precheck = {"items": [{"video_id": "aaa11111111", "decision": "comment_ok"}]}

        with self.assertRaisesRegex(RuntimeError, "评论完整的视频被错误加入 ASR 队列"):
            _assert_comment_complete_not_queued(precheck, ["aaa11111111"], "needs_asr")

        _assert_comment_complete_not_queued(precheck, ["aaa11111111"], "all")

    def test_full_folder_queue_overview_shows_global_counts(self):
        target_ids = ["aaa11111111", "bbb22222222"]
        precheck = {
            "items": [
                {
                    "video_id": "aaa11111111",
                    "folder_name": "[2026-07-12][aaa11111111] covered",
                    "expected_count": 3,
                    "use_comment_count": 3,
                    "needs_asr_slice_count": 0,
                    "extra_comment_count": 1,
                },
                {
                    "video_id": "bbb22222222",
                    "folder_name": "[2026-07-12][bbb22222222] missing",
                    "expected_count": 4,
                    "use_comment_count": 2,
                    "needs_asr_slice_count": 2,
                    "extra_comment_count": 0,
                },
            ]
        }

        lines = _full_folder_queue_overview_lines(
            target_ids,
            ["bbb22222222"],
            precheck,
            {"bbb22222222": 2},
            {"aaa11111111": 3, "bbb22222222": 4},
        )

        self.assertIn("SKIP aaa11111111", lines[0])
        self.assertIn("EDL=3 use_comment=3 needs_asr=0 extra=1 ASR=0", lines[0])
        self.assertIn("ASR bbb22222222", lines[1])
        self.assertIn("global=1-2/2", lines[1])

    def test_asr_files_for_video_uses_slice_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            files = []
            for idx in range(1, 4):
                path = folder / f"V1-{idx:04d}.mp4"
                path.write_bytes(b"video")
                files.append(str(path.resolve()))
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 1, "decision": "use_comment", "local_file_path": files[0]},
                            {"index": 2, "decision": "needs_asr", "local_file_path": files[1]},
                            {"index": 3, "decision": "use_comment", "local_file_path": files[2]},
                        ],
                    }
                ]
            }
            config = {"batch": {"exts": [".mp4"]}}

            self.assertEqual(_asr_files_for_video(folder, precheck, "aaa11111111", "needs_asr", config), [files[1]])
            self.assertEqual(_asr_files_for_video(folder, precheck, "aaa11111111", "all", config), files)

    def test_asr_files_for_video_all_uses_active_edl_event_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            files = []
            for idx in range(1, 4):
                path = folder / f"V1-{idx:04d}.mp4"
                path.write_bytes(b"video")
                files.append(str(path.resolve()))
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 1, "event_number": 1, "decision": "use_comment", "local_file_path": files[0]},
                            {"index": 2, "event_number": 3, "decision": "needs_asr", "local_file_path": files[2]},
                        ],
                    }
                ]
            }
            config = {"batch": {"exts": [".mp4"]}}

            self.assertEqual(_asr_files_for_video(folder, precheck, "aaa11111111", "all", config), [files[0], files[2]])

    def test_asr_files_for_video_maps_missing_local_paths_by_slice_index_after_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            files = []
            for idx in range(1, 4):
                path = folder / f"V1-{idx:04d}.mp4"
                path.write_bytes(b"video")
                files.append(str(path.resolve()))
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 1, "event_number": 1, "decision": "use_comment", "local_file_path": ""},
                            {"index": 2, "event_number": 2, "decision": "needs_asr", "local_file_path": ""},
                            {"index": 3, "event_number": 3, "decision": "needs_asr", "local_file_path": ""},
                        ],
                    }
                ]
            }
            config = {"batch": {"exts": [".mp4"]}}

            self.assertEqual(_asr_files_for_video(folder, precheck, "aaa11111111", "needs_asr", config), files[1:])

    def test_asr_files_for_video_uses_event_number_and_does_not_shift_after_small_file_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for index in [22, 24]:
                (folder / f"V1-{index:04d}_sample.mp4").write_bytes(b"video")
            precheck = {
                "items": [
                    {
                        "video_id": "aaa11111111",
                        "decision": "needs_asr",
                        "slice_decisions": [
                            {"index": 10, "event_number": 23, "decision": "needs_asr", "local_file_path": ""},
                            {"index": 11, "event_number": 24, "decision": "use_comment", "local_file_path": ""},
                        ],
                    }
                ]
            }
            config = {"batch": {"exts": [".mp4"]}}

            self.assertEqual(_asr_files_for_video(folder, precheck, "aaa11111111", "needs_asr", config), [])

    def test_parallel_runner_accepts_files_override(self):
        self.assertIn("files_override", inspect.signature(batch_transcribe_compare_parallel_windows).parameters)

    def test_merged_markdown_skips_prompt_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = root / "网页搜歌提示词.txt"
            body.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")
            index = root / "网页搜歌提示词_索引.txt"
            index.write_text("Prompt parts\n\npart 01\n", encoding="utf-8")

            self.assertEqual(_select_embeddable_web_prompt_files([str(index), str(body)]), [str(body.resolve())])

    def test_writes_merged_markdown_balanced_by_song_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summaries = []
            for idx, song_count in enumerate([30, 5, 25, 10]):
                folder = root / f"folder{idx + 1}"
                folder.mkdir()
                prompt = folder / f"网页搜歌提示词_第01组.txt"
                self._write_prompt_with_song_count(prompt, song_count)
                summaries.append(
                    {
                        "root_dir": str(folder),
                        "web_search_prompt_files": [str(prompt)],
                    }
                )

            outputs = _write_merged_web_prompt_markdowns(root, summaries, folders_per_file=3)

            self.assertEqual(
                [Path(path).name for path in outputs],
                ["网页版GPT批量识别大提示词_第01组.md", "网页版GPT批量识别大提示词_第02组.md"],
            )
            first = Path(outputs[0]).read_text(encoding="utf-8")
            second = Path(outputs[1]).read_text(encoding="utf-8")
            self.assertIn("第 1/2 组", first)
            self.assertIn("只输出一个合并 Markdown 文件", first)
            self.assertIn("英文文件名不等于英文翻译", first)
            self.assertIn("歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md", first)
            self.assertIn("保存为可下载附件", first)
            self.assertIn("songlist_vtuber_group01_merged.md", first)
            self.assertIn("只返回单行 `ATTACHMENT_UNAVAILABLE`", first)
            self.assertNotIn("唯一一个四反引号外层", first)
            self.assertIn("# [YYYY-MM-DD][VIDEO_ID] VTuber", first)
            self.assertIn("开始时间索引", first)
            self.assertIn("起止时间索引", first)
            self.assertIn("全部禁止歌曲来源尾注", first)
            self.assertIn("三段必须使用完全相同的歌名与歌手", first)
            self.assertIn("秦基博", first)
            self.assertIn("ONE OK ROCK", first)
            self.assertIn("前前前世", first)
            self.assertIn("スパークル", first)
            self.assertIn("まだこの世界は僕を飼いならしてたいみたいだ", first)
            self.assertIn("易混曲必须二次判定", first)
            self.assertIn("ASR 中抽取 2 到 4 句较独特的连续歌词片段", first)
            self.assertIn("不要另生成人工核对节、未确定汇总", first)
            self.assertNotIn("unknown_song_search_group01.md", first)
            self.assertIn("folder1", first)
            self.assertIn("folder2", first)
            self.assertIn("folder3", second)
            self.assertIn("folder4", second)
            self.assertNotIn("```unsafe", first)
            self.assertIn("第 2/2 组", second)

    def test_full_folder_precheck_archive_keeps_live_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            precheck_md = root / "网页版GPT评论预检大提示词.md"
            targets = root / "ASR需要转写_文件夹targets.txt"
            file_targets = root / "ASR需要转写_切片targets.txt"
            command = root / "下一步_本地ASR命令.txt"
            precheck_md.write_text("live prompt\n", encoding="utf-8")
            targets.write_text("folder\n", encoding="utf-8")
            file_targets.write_text("file\n", encoding="utf-8")
            command.write_text("cmd\n", encoding="utf-8")

            archived = _archive_full_folder_precheck_outputs(
                root,
                {
                    "output": str(precheck_md),
                    "outputs": [str(precheck_md)],
                    "asr_targets": str(targets),
                    "asr_file_targets": str(file_targets),
                    "asr_command": str(command),
                },
            )

            self.assertTrue(precheck_md.is_file())
            self.assertFalse(targets.exists())
            self.assertFalse(file_targets.exists())
            self.assertFalse(command.exists())
            self.assertEqual(len(archived["files"]), 3)

    def test_full_folder_archives_legacy_merged_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "网页版GPT批量识别大提示词_第01组.md"
            live = root / "网页版GPT评论预检大提示词_第01组.md"
            legacy.write_text("old merged prompt\n", encoding="utf-8")
            live.write_text("live precheck prompt\n", encoding="utf-8")

            archived = _archive_full_folder_legacy_merged_prompts(root)

            self.assertFalse(legacy.exists())
            self.assertTrue(live.is_file())
            self.assertEqual(len(archived["files"]), 1)
            self.assertTrue(Path(archived["files"][0]).is_file())

    def test_balances_seven_folders_by_song_count_without_splitting_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summaries = []
            expected_counts = {}
            for idx, song_count in enumerate([7, 9, 25, 23, 28, 7, 8]):
                folder = root / f"folder{idx + 1}"
                folder.mkdir()
                prompt = folder / "网页搜歌提示词_第01组.txt"
                self._write_prompt_with_song_count(prompt, song_count)
                summary = {
                    "root_dir": str(folder),
                    "web_search_prompt_files": [str(prompt)],
                }
                summaries.append(summary)
                expected_counts[str(folder)] = song_count

            groups = _balanced_prompt_entry_groups(summaries, max_folders_per_group=3)
            group_song_counts = [
                sum(expected_counts[entry["root_dir"]] for entry in group)
                for group in groups
            ]

            self.assertEqual(len(groups), 3)
            self.assertTrue(all(len(group) <= 3 for group in groups))
            self.assertEqual(sum(group_song_counts), 107)
            self.assertLessEqual(max(group_song_counts) - min(group_song_counts), 6)
            self.assertEqual(
                sorted(entry["root_dir"] for group in groups for entry in group),
                sorted(expected_counts),
            )

    def test_merged_markdown_includes_standard_timestamp_blocks_and_edl_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            prompt = folder / "网页搜歌提示词_第01组.txt"
            self._write_prompt_with_song_count(prompt, 1)
            text = _build_merged_web_prompt_markdown(
                [
                    {
                        "root_dir": str(folder),
                        "web_search_prompt_files": [str(prompt)],
                        "timeline_events": [
                            TimelineEvent(
                                1,
                                "Timeline 1",
                                "abc123DEF45",
                                "source.mp4",
                                rec_in="0:00:00",
                                rec_out="0:01:00",
                                src_in="00:04:55:00",
                                src_out="00:07:52:00",
                            )
                        ],
                    }
                ],
                1,
                1,
            )

            self.assertIn("文件名：歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md", text)
            self.assertIn("# [YYYY-MM-DD][VIDEO_ID] VTuber", text)
            self.assertNotIn("YouTube：https://www.youtube.com/watch?v=VIDEO_ID", text)
            self.assertIn("0:30:06 01. 歌名 / 歌手", text)
            self.assertIn("0:30:06 ~ 0:32:30 01. 歌名 / 歌手", text)
            self.assertNotIn("「来源」", text)
            self.assertNotIn("## 需人工核对：未识别到的未确定歌曲", text)
            self.assertNotIn("# 本组未确定歌曲汇总", text)
            self.assertIn("#### EDL source in/out 对齐", text)
            self.assertIn("01. 0:04:55 ~ 0:07:52", text)
            self.assertIn("禁止使用罗马音标题、评论 `[en]` 翻译段或海外商店本地化标题", text)
            self.assertIn("可使用具有合理置信度的网站", text)
            self.assertIn("不要求官网或固定来源数量", text)
            self.assertIn("最终结果只输出规定格式的歌单", text)

    def test_full_folder_wait_requires_matching_count_and_stability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] sample"
            folder.mkdir()
            first = folder / "001.mp4"
            first.write_bytes(b"a" * 10)
            os.utime(first, (100, 100))
            config = {"batch": {"exts": [".mp4"]}}
            expected_counts = {"abc123DEF45": 2}
            states = {}

            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                expected_counts,
                config,
                states,
                stable_seconds=5,
                now=100,
            )
            self.assertEqual(ready, [])
            self.assertIn("1/2", statuses["abc123DEF45"])

            second = folder / "002.mp4"
            second.write_bytes(b"b" * 10)
            os.utime(second, (110, 110))
            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                expected_counts,
                config,
                states,
                stable_seconds=5,
                now=110,
            )
            self.assertEqual(ready, [])
            self.assertIn("0/5s", statuses["abc123DEF45"])

            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                expected_counts,
                config,
                states,
                stable_seconds=5,
                now=116,
            )
            self.assertEqual(ready, [("abc123DEF45", folder)])
            self.assertIn("已稳定", statuses["abc123DEF45"])

    def test_full_folder_wait_uses_file_mtime_not_first_observed_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] sample"
            folder.mkdir()
            first = folder / "001.mp4"
            second = folder / "002.mp4"
            first.write_bytes(b"a" * 10)
            second.write_bytes(b"b" * 10)
            os.utime(first, (100, 100))
            os.utime(second, (100, 100))

            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                {"abc123DEF45": 2},
                {"batch": {"exts": [".mp4"]}},
                {},
                stable_seconds=5,
                now=200,
            )

            self.assertEqual(ready, [("abc123DEF45", folder)])
            self.assertIn("已稳定", statuses["abc123DEF45"])

    def test_full_folder_wait_ignores_files_outside_active_edl_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] sample"
            folder.mkdir()
            active = folder / "V1-0001.mp4"
            ignored = folder / "V1-0002.mp4"
            active.write_bytes(b"a" * 10)
            ignored.write_bytes(b"b" * 10)
            os.utime(active, (100, 100))
            os.utime(ignored, (100, 100))

            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                {"abc123DEF45": 1},
                {"batch": {"exts": [".mp4"]}},
                {},
                stable_seconds=5,
                active_event_numbers_by_video_id={"abc123DEF45": {1}},
                now=200,
            )

            self.assertEqual(ready, [("abc123DEF45", folder)])
            self.assertIn("已忽略多余切片 1 个", statuses["abc123DEF45"])

    def test_full_folder_wait_reports_stable_small_files_for_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] sample"
            folder.mkdir()
            (folder / "001.mp4").write_bytes(b"a" * 4)
            config = {"batch": {"exts": [".mp4"]}}

            ready, statuses = _full_folder_ready_targets(
                root,
                ["abc123DEF45"],
                {"abc123DEF45": 1},
                config,
                {},
                stable_seconds=0,
                min_size_bytes=5,
                now=100,
            )

            self.assertEqual(ready, [("abc123DEF45", folder)])
            self.assertIn("稳定后将删除小片 1 个", statuses["abc123DEF45"])


if __name__ == "__main__":
    unittest.main()
