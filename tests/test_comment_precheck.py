import unittest
import json
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import (
    CommentEventOverride,
    CommentSong,
    CommentTitleReview,
    SliceDecision,
    TimelineEvent,
    VideoPrecheck,
    ASR_PROMPT_STATUS_PREFIX,
    INCOMPLETE_PRECHECK_PREFIX,
    build_comment_songlist_mini,
    build_precheck_prompt,
    _comment_source_drift_seconds,
    _is_obviously_non_song_activity_title,
    _is_alignment_noise_comment_song,
    _is_obviously_non_song_title_candidate,
    _parse_timestamp_songs,
    _extract_comment_reply_continuation_tokens,
    _extract_description_candidates,
    _extract_info_json_chapter_texts,
    _extract_video_date,
    _extract_video_id,
    _extract_asr_prompt_evidence,
    final_song_identity_error,
    _format_video_section,
    _format_asr_prompt_section,
    _asr_group_title_status,
    _asr_prompt_title_status,
    _balanced_precheck_groups,
    _build_slice_decisions,
    _build_video_precheck,
    _event_duration_seconds,
    _slice_decision_to_dict,
    _apply_comment_artist_overrides,
    _apply_comment_event_overrides,
    _apply_comment_title_reviews,
    _complete_known_synth_artists,
    group_events_by_video,
    _merge_ordered_comment_song_sources,
    _parse_timestamp_songs,
    _http_get,
    _load_comment_event_overrides,
    _load_comment_title_reviews,
    _load_or_fetch_comment_song_sources,
    _has_info_json_source_text,
    _write_precheck_prompts,
    _write_asr_followup_files,
    _write_comment_identity_review_prompt,
    prepare_comment_timestamp_prompt,
    _select_best_comment_songs,
)


class InfoJsonChapterTests(unittest.TestCase):
    def test_url_comment_candidate_is_not_selected_as_song(self):
        self.assertTrue(
            _is_alignment_noise_comment_song(
                CommentSong("1:42:51", "https://discord.gg", "ysVQxnwGEk", "")
            )
        )
        self.assertFalse(
            _is_alignment_noise_comment_song(
                CommentSong("1:42:51", "One Journey", "NEPHLA", "")
            )
        )

    def test_extracts_and_deduplicates_macro_marker_song_chapters(self):
        marker = {
            "macroMarkersListItemRenderer": {
                "title": {"simpleText": "안녕/박혜경"},
                "timeDescription": {"simpleText": "1:38:38"},
            }
        }
        data = {"raw": {"initial_data": {"one": marker, "duplicate": marker}}}

        self.assertEqual(
            _extract_info_json_chapter_texts(data),
            ["1:38:38 안녕/박혜경"],
        )
        songs = _parse_timestamp_songs(_extract_info_json_chapter_texts(data))
        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [("1:38:38", "안녕", "박혜경")],
        )

    def test_empty_raw_cache_is_incomplete_and_is_refetched(self):
        video_id = "3WqAc_eNwpA"
        empty_info = {
            "id": video_id,
            "description": "",
            "comments": [],
            "raw": {"initial_data": {}, "comments_response": None, "reply_responses": []},
        }
        fetched_info = {
            "id": video_id,
            "description": "00:03:40 花になって / 緑黄色社会",
            "comments": [{"text": "00:24:04 traveling / 宇多田ヒカル"}],
            "raw": {"initial_data": {}, "comments_response": {}, "reply_responses": []},
        }
        self.assertFalse(_has_info_json_source_text(empty_info))
        self.assertTrue(_has_info_json_source_text(fetched_info))

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / f"{video_id}.info.json"
            cache_path.write_text(json.dumps(empty_info), encoding="utf-8")
            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                return_value=(
                    [[CommentSong("00:24:04", "traveling", "Utada Hikaru", raw="00:24:04 traveling / Utada Hikaru")]],
                    fetched_info,
                ),
            ) as fetch:
                sources, result_path = _load_or_fetch_comment_song_sources(video_id, Path(tmp))

            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(result_path, cache_path.resolve())
            self.assertTrue(sources)
            self.assertTrue(_has_info_json_source_text(json.loads(cache_path.read_text(encoding="utf-8"))))

    def test_empty_refresh_does_not_overwrite_incomplete_cache(self):
        video_id = "3WqAc_eNwpA"
        original = '{"id":"3WqAc_eNwpA","description":"","comments":[],"raw":{"initial_data":{}}}\n'
        empty_info = json.loads(original)
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / f"{video_id}.info.json"
            cache_path.write_text(original, encoding="utf-8")
            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                return_value=([], empty_info),
            ):
                with self.assertRaisesRegex(RuntimeError, "未将空响应覆盖到缓存"):
                    _load_or_fetch_comment_song_sources(video_id, Path(tmp))
            self.assertEqual(cache_path.read_text(encoding="utf-8"), original)

    def test_precheck_refetches_existing_empty_comment_cache(self):
        video_id = "abc123DEF45"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tSource File Path\tTracks\nData\n"
                "[2026-06-29][abc123DEF45]source.mp4\tG:\\source.mp4\tV1\n",
                encoding="utf-8",
            )
            folder = root / f"[2026-06-29][{video_id}] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            json_dir = root / "youtube_comment_raw"
            json_dir.mkdir()
            empty_path = json_dir / f"{video_id}.info.json"
            empty_path.write_text(
                json.dumps({"id": video_id, "description": "", "comments": [], "raw": {"initial_data": {}}}),
                encoding="utf-8",
            )
            refreshed_info = {
                "id": video_id,
                "description": "",
                "comments": [{"text": "00:08:53 Cached Song / Cached Artist"}],
                "raw": {"initial_data": {"comment": "present"}},
            }
            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                return_value=(
                    [[CommentSong("0:08:53", "Cached Song", "Cached Artist", "00:08:53 Cached Song / Cached Artist")]],
                    refreshed_info,
                ),
            ) as fetch:
                result = prepare_comment_timestamp_prompt(
                    root,
                    comment_json_dir=json_dir,
                    asr_targets="none",
                )

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["items"][0]["comment_song_count"], 1)
        self.assertEqual(result["items"][0]["slice_decisions"][0]["song"], "Cached Song")
        self.assertFalse(result["items"][0]["fetch_error"])


class CommentSourceDriftTests(unittest.TestCase):
    def test_full_mode_required_targets_keep_group_denominator_stable(self):
        def make_check(video_id: str) -> VideoPrecheck:
            return VideoPrecheck(
                video_id=video_id,
                date="2026-08-12",
                folder_name=video_id,
                folder_path=None,
                events=[],
                comment_songs=[],
                expected_count=1,
                local_file_count=0,
                comment_song_count=1,
                missing_artist_count=0,
                decision="comment_candidate_complete",
                reasons=[],
                fetch_error="",
                slice_decisions=[],
                extra_comments=[],
            )

        video_ids = ["aaa11111111", "bbb22222222", "ccc33333333"]
        checks = [make_check(video_id) for video_id in video_ids]
        with tempfile.TemporaryDirectory() as tmp:
            prompt_paths = []
            for index in range(3):
                path = Path(tmp) / f"prompt_{index + 1}.txt"
                path.write_text(
                    f"文件: V1-{index + 1:04d}_{video_ids[index]}.wav\n转写文本:\n歌词\n",
                    encoding="utf-8",
                )
                prompt_paths.append(str(path))
            first_two = {
                video_ids[0]: [prompt_paths[0]],
                video_ids[1]: [prompt_paths[1]],
            }
            all_three = {**first_two, video_ids[2]: [prompt_paths[2]]}

            self.assertEqual(
                _asr_group_title_status(
                    checks,
                    first_two,
                    required_asr_video_ids=video_ids,
                ),
                "ASR未完成 2/3",
            )
            self.assertEqual(
                _asr_group_title_status(
                    checks,
                    all_three,
                    required_asr_video_ids=video_ids,
                ),
                "ASR完成 3/3",
            )

    def test_writes_identity_review_prompt_for_every_comment_candidate(self):
        decision = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Candidate / Artist",
            "Candidate",
            "Artist",
            "use_comment",
            "评论候选待独立核验",
            event_number=7,
        )
        check = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-07-29",
            folder_name="sample",
            folder_path=None,
            events=[],
            comment_songs=[],
            expected_count=1,
            local_file_count=0,
            comment_song_count=1,
            missing_artist_count=0,
            decision="comment_candidate_complete",
            reasons=[],
            fetch_error="",
            slice_decisions=[decision],
            extra_comments=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = _write_comment_identity_review_prompt(root, [check])
            self.assertIsNotNone(prompt)
            text = prompt.read_text(encoding="utf-8")
            template = json.loads(
                (root / "comment_audit" / "comment_identity_review_template.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertIn("https://www.youtube.com/watch?v=abc123DEF45", text)
        self.assertIn("每条都要联网核对歌名、正式艺人和时间对应", text)
        self.assertNotIn("evidence", template["abc123DEF45"]["7"])
        self.assertIn("不要返回来源、URL、查询记录或证据说明", text)

    def test_final_identity_allows_quoted_title_but_rejects_appended_source(self):
        self.assertEqual(
            final_song_identity_error("「ずっと大好きだよ」「ほんと？…」", "RADWIMPS"),
            "",
        )
        self.assertIn(
            "禁止追加歌曲来源尾注",
            final_song_identity_error("歌曲名 「动画作品名」", "歌手"),
        )

    def test_final_identity_rejects_known_romaji_or_localized_alias(self):
        self.assertIn(
            "应写成「青のすみか - キタニタツヤ」",
            final_song_identity_error("Where Our Blue Is", "Tatsuya Kitani"),
        )
        self.assertIn(
            "应写成「名前のない怪物 - EGOIST」",
            final_song_identity_error("Namae No Nai Kaibutsu", "EGOIST"),
        )

    def test_final_identity_allows_official_latin_title(self):
        self.assertEqual(final_song_identity_error("IRIS OUT", "米津玄師"), "")

    def test_final_identity_moves_feature_credit_out_of_song_title(self):
        self.assertIn("客演者必须放在歌手字段", final_song_identity_error("春を待つ (feat. 倚水)", "Islet"))
        self.assertIn("客演者必须放在歌手字段", final_song_identity_error("紋白蝶 feat.石原慎也(Saucy Dog)", "東京スカパラダイスオーケストラ"))
        self.assertEqual(final_song_identity_error("春を待つ", "Islet feat. 倚水"), "")

    def test_asr_prompt_section_includes_incomplete_status(self):
        lines = _format_asr_prompt_section([f"{ASR_PROMPT_STATUS_PREFIX}ASR 未完成：已回填已有 SRT 1~34/35；将从 35 开始重跑。"])
        text = "\n".join(lines)

        self.assertIn("ASR 未完成：已回填已有 SRT", text)
        self.assertNotIn("尚未完成 ASR；该视频文件夹转写完成后会自动写入这里。", text)

    def test_asr_prompt_status_is_visible_in_section_title(self):
        self.assertEqual(
            _asr_prompt_title_status([
                f"{ASR_PROMPT_STATUS_PREFIX}ASR 未完成：已回填已有 SRT 1~42/45；将从 43 开始重跑。"
            ]),
            "ASR未完成 从43重跑",
        )
        self.assertEqual(
            _asr_prompt_title_status([
                f"{ASR_PROMPT_STATUS_PREFIX}ASR 未完成：未发现可回填的连续已有 SRT；将从 01/36 开始转写。"
            ]),
            "ASR未完成 从01/36转写",
        )

    def test_terminal_low_quality_evidence_does_not_keep_group_unfinished(self):
        status = (
            f"{ASR_PROMPT_STATUS_PREFIX}ASR 完成（含低质量失败证据）："
            "已回填 SRT 20/20；质量通过 18/20，低质量失败证据 02/20。"
        )

        self.assertEqual(_asr_prompt_title_status([status], expected_count=20), "")
        section = "\n".join(_format_asr_prompt_section([status], expected_count=20))
        self.assertIn("低质量失败证据 02/20", section)
        self.assertNotIn("尚未完成 ASR", section)

    def test_extract_asr_prompt_evidence_strips_repeated_instructions(self):
        source = "\n".join(
            [
                "你现在要帮我根据下面这些歌曲转写结果识别歌名。",
                "2.13 角色歌/声优歌要先区分基础歌名、官方歌手名义和来源说明。",
                "",
                "文件: V1-0001_sample.mp4",
                "转写文本:",
                "[existing_srt.openai_whisper.medium] 歌詞",
            ]
        )

        evidence = _extract_asr_prompt_evidence(source)

        self.assertTrue(evidence.startswith("文件: V1-0001_sample.mp4"))
        self.assertIn("转写文本:", evidence)
        self.assertNotIn("2.13 角色歌", evidence)

    def test_ignores_zero_source_time_for_compound_clips(self):
        self.assertIsNone(_comment_source_drift_seconds("0:12:29", "00:00:00:00"))

    def test_completes_known_synth_artist_source(self):
        songs = _complete_known_synth_artists([
            CommentSong("1:23:44", "Henceforth", "Orangestar", "1:23:44 Henceforth / Orangestar"),
            CommentSong("1:35:33", "あの夏のいつかは", "*Luna", "1:35:33 あの夏のいつかは / *Luna"),
            CommentSong("0:20:28", "ハロ／ハワユ", "ナノウ", "0:20:28 ハロ／ハワユ / ナノウ"),
            CommentSong("0:51:00", "サマータイムレコード", "じん", "0:51:00 サマータイムレコード / じん"),
            CommentSong("1:05:54", "Surges", "Orangestar", "1:05:54 Surges / Orangestar"),
            CommentSong("1:59:12", "神っぽいな", "ピノキオピー", "1:59:12 神っぽいな / ピノキオピー"),
            CommentSong("0:13:49", "8.32", "*Luna", "0:13:49 8.32 / *Luna"),
            CommentSong("0:18:43", "夜明けと蛍", "n-buna", "0:18:43 夜明けと蛍 / n-buna"),
            CommentSong("0:29:44", "ウミユリ海底譚", "n-buna", "0:29:44 ウミユリ海底譚 / n-buna"),
            CommentSong("0:38:06", "あの夏が飽和する。", "カンザキイオリ", "0:38:06 あの夏が飽和する。 / カンザキイオリ"),
            CommentSong("0:54:33", "雨き声残響", "Orangestar", "0:54:33 雨き声残響 / Orangestar"),
            CommentSong("0:59:53", "メリュー", "n-buna", "0:59:53 メリュー / n-buna"),
            CommentSong("1:33:52", "アストロノーツ", "ぽわぽわP", "1:33:52 アストロノーツ / ぽわぽわP"),
            CommentSong("2:14:29", "とても素敵な六月でした", "eight", "2:14:29 とても素敵な六月でした / eight"),
            CommentSong("1:13:43", "サリシノハラ - Piano Ver.", "みきとP", "1:13:43 サリシノハラ - Piano Ver. / みきとP"),
            CommentSong("1:23:12", "Calc.", "ジミーサムP", "1:23:12 Calc. / ジミーサムP"),
            CommentSong("2:16:51", "Mrs. Pumpkinの滑稽な夢", "ハチ", "2:16:51 Mrs. Pumpkinの滑稽な夢 / ハチ"),
            CommentSong("0:03:46", "ロミオとシンデレラ", "doriko ／ 初音ミク(2009年)", "0:03:46 ロミオとシンデレラ / doriko ／ 初音ミク(2009年)"),
            CommentSong("0:16:31", "ワールドイズマイン", "ryo ／ 初音ミク(2008年)", "0:16:31 ワールドイズマイン / ryo ／ 初音ミク(2008年)"),
            CommentSong("0:26:39", "モザイクロール", "DECO*27 ／ GUMI、初音ミク(2010年)", "0:26:39 モザイクロール / DECO*27 ／ GUMI、初音ミク(2010年)"),
            CommentSong("0:30:00", "すずめ", "RADWIMPS feat. 十明", "0:30:00 すずめ / RADWIMPS feat. 十明"),
        ])

        self.assertEqual(songs[0].artist, "Orangestar feat.IA")
        self.assertEqual(songs[1].artist, "*Luna feat.音街ウナ・鏡音レン")
        self.assertEqual(songs[2].artist, "ナノウ feat.初音ミク")
        self.assertEqual(songs[3].artist, "じん feat.IA")
        self.assertEqual(songs[4].artist, "Orangestar feat.IA")
        self.assertEqual(songs[5].artist, "ピノキオピー feat.初音ミク")
        self.assertEqual(songs[6].artist, "*Luna feat.flower")
        self.assertEqual(songs[7].artist, "n-buna feat.初音ミク")
        self.assertEqual(songs[8].artist, "n-buna feat.初音ミク")
        self.assertEqual(songs[9].artist, "カンザキイオリ feat.鏡音レン")
        self.assertEqual(songs[10].artist, "Orangestar feat.IA")
        self.assertEqual(songs[11].artist, "n-buna feat.初音ミク")
        self.assertEqual(songs[12].artist, "ぽわぽわP feat.初音ミク")
        self.assertEqual(songs[13].artist, "Eight feat.初音ミク")
        self.assertEqual(songs[14].artist, "みきとP feat.初音ミク")
        self.assertEqual(songs[15].artist, "ジミーサムP feat.初音ミク")
        self.assertEqual(songs[16].artist, "ハチ feat.初音ミク")
        self.assertEqual(songs[17].artist, "doriko feat.初音ミク")
        self.assertEqual(songs[18].artist, "ryo(supercell) feat.初音ミク")
        self.assertEqual(songs[19].artist, "DECO*27 feat.GUMI・初音ミク")
        self.assertEqual(songs[20].artist, "RADWIMPS feat.十明")

    def test_synth_artist_without_source_is_not_comment_complete(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "1:23:44", "1:27:36")
        check = _build_video_precheck(
            "abc123DEF45",
            None,
            [event],
            [CommentSong("1:23:44", "Unknown Vocaloid Song", "Orangestar", "")],
            "",
            max_time_drift_seconds=120,
        )

        self.assertEqual(check.slice_decisions[0].decision, "needs_title_review")
        self.assertEqual(
            check.slice_decisions[0].reason,
            "评论已有歌名但缺歌手/音源；须先联网核对是否存在同名歌曲，未核对前不切 WAV",
        )
        self.assertIn(
            "评论有歌名但缺歌手/音源：1 段须先联网核对同名歧义，未核对前不进入 ASR",
            check.reasons,
        )

    def test_current_clip_a_synth_artist_completions(self):
        songs = _complete_known_synth_artists([
            CommentSong("0:14:05", "夜もすがら君想ふ", "西沢さんP", "0:14:05 夜もすがら君想ふ / 西沢さんP"),
            CommentSong("0:41:22", "夕景イエスタデイ", "じん", "0:41:22 夕景イエスタデイ / じん"),
            CommentSong("0:41:25", "ワンダーランドと羊の歌", "ハチ", "0:41:25 ワンダーランドと羊の歌 / ハチ"),
            CommentSong("0:54:29", "自由に捕らわれる。", "カンザキイオリ", "0:54:29 自由に捕らわれる。 / カンザキイオリ"),
            CommentSong("1:17:53", "glow", "keeno", "1:17:53 glow / keeno"),
            CommentSong("0:51:23", "翡翠のまち", "メル", "0:51:23 翡翠のまち / メル"),
            CommentSong("3:49:55", "深海のリトルクライ", "sasakureUK", "3:49:55 深海のリトルクライ / sasakureUK"),
            CommentSong("3:09:56", "いかないで", "想太", "3:09:56 いかないで / 想太"),
        ])

        self.assertEqual(songs[0].artist, "TOKOTOKO(西沢さんP) feat.GUMI")
        self.assertEqual(songs[1].artist, "じん feat.IA")
        self.assertEqual(songs[2].artist, "ハチ feat.初音ミク")
        self.assertEqual(songs[3].artist, "カンザキイオリ feat.初音ミク")
        self.assertEqual(songs[4].artist, "keeno feat.初音ミク")
        self.assertEqual(songs[5].artist, "メル feat.初音ミク")
        self.assertEqual(songs[6].artist, "sasakure.UK feat.土岐麻子")
        self.assertEqual(songs[7].title, "いかないで")
        self.assertEqual(songs[7].artist, "想太 feat.歌愛ユキ")

    def test_completes_remaining_clip_a_synth_sources(self):
        songs = _complete_known_synth_artists([
            CommentSong("0:32:33", "蜜月アン・ドゥ・トロワ", "DATEKEN", ""),
            CommentSong("1:10:24", "rain stops,good-bye", "におP", ""),
            CommentSong("4:28:49", "ハチスは夏に背を向けて", "メル", ""),
            CommentSong("4:41:48", "さよなら花泥棒さん", "メル", ""),
            CommentSong("0:36:37", "flos", "R Sound Design", ""),
            CommentSong("1:09:03", "ロミオとシンデレラ", "doriko", ""),
            CommentSong("1:23:21", "ワールド・ランプシェード", "BuzzG", ""),
            CommentSong("1:28:27", "しわ", "BuzzG", ""),
            CommentSong("0:12:15", "Heal Me", "*Luna", ""),
            CommentSong("1:50:14", "君の神様になりたい。", "カンザキイオリ", ""),
            CommentSong("1:05:39", "深海少女", "ゆうゆ", ""),
            CommentSong("1:20:13", "ドレミファロンド", "40mP", ""),
            CommentSong("0:11:00", "シャルル", "バルーン", ""),
            CommentSong("0:15:02", "パメラ", "須田景凪", ""),
            CommentSong("0:41:28", "ダブルラリアット", "アゴアニキP", ""),
            CommentSong("1:50:27", "サンドリヨン 10th Anniversary", "シグナルP", ""),
            CommentSong("1:55:36", "カガリビト", "millstones", ""),
            CommentSong("2:18:45", "臨界ダイバー", "うみろ(こじろー)", ""),
            CommentSong("2:22:03", "抜錨", "ナナホシ管弦楽団", ""),
            CommentSong("2:35:47", "テオ", "Omoi", ""),
            CommentSong("1:13:29", "1925", "冨田悠斗(とみー/T-POCKET)", ""),
        ])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [
                ("蜜月アン・ドゥ・トロワ", "DATEKEN feat.鏡音リン"),
                ("rain stops, good-bye", "におP feat.初音ミク"),
                ("ハチスは夏に背を向けて", "メル feat.IA"),
                ("さようなら、花泥棒さん", "メル feat.初音ミク"),
                ("flos", "R Sound Design feat.初音ミク"),
                ("ロミオとシンデレラ", "doriko feat.初音ミク"),
                ("ワールド・ランプシェード", "buzzG feat.GUMI"),
                ("しわ", "buzzG feat.GUMI"),
                ("Heal Me", "*Luna feat.マクネナナ"),
                ("君の神様になりたい。", "カンザキイオリ feat.初音ミク"),
                ("深海少女", "ゆうゆ feat.初音ミク"),
                ("ドレミファロンド", "40mP feat.初音ミク"),
                ("シャルル", "バルーン feat.flower"),
                ("パメラ", "バルーン feat.flower"),
                ("ダブルラリアット", "アゴアニキ feat.巡音ルカ"),
                ("サンドリヨン 10th Anniversary", "Dios/シグナルP feat.初音ミク・KAITO"),
                ("カガリビト", "millstones feat.初音ミク"),
                ("臨界ダイバー", "うみろ(こじろー) feat.flower"),
                ("抜錨", "ナナホシ管弦楽団 feat.巡音ルカ"),
                ("テオ", "Omoi feat.初音ミク"),
                ("1925", "T-POCKET feat.初音ミク"),
            ],
        )

    def test_normalizes_existing_comment_artist_to_original_release_credit(self):
        songs = _complete_known_synth_artists([
            CommentSong("1:27:30", "Pon De Beach", "我那覇響", ""),
            CommentSong("1:52:17", "夏祭り", "Whiteberry", ""),
            CommentSong("2:06:21", "ハッピー・ジャムジャム", "しまじろう", ""),
            CommentSong("2:01:49", "イケナイ太陽", "ORANGERANGE", ""),
            CommentSong("2:08:48", "Together", "あきよしふみえの", ""),
            CommentSong("2:26:56", 'Don\'t say "lazy"', "放課後ティータイム", ""),
            CommentSong("2:27:56", "Don't say “lazy”", "放課後ティータイム", ""),
            CommentSong("2:19:30", "フォニイ", "ツミキ", ""),
        ])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [
                ("Pon De Beach", "我那覇響(CV:沼倉愛美)"),
                ("夏祭り", "JITTERIN'JINN"),
                ("ハッピー・ジャムジャム", "M・S・J"),
                ("イケナイ太陽", "ORANGE RANGE"),
                ("Together", "あきよしふみえ"),
                ('Don\'t say "lazy"', "桜高軽音部"),
                ('Don\'t say "lazy"', "桜高軽音部"),
                ("フォニイ", "ツミキ feat.可不"),
            ],
        )

    def test_preserves_encore_when_it_is_the_song_title(self):
        songs = _parse_timestamp_songs(["15:50 21. アンコール / YOASOBI"])

        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [("0:15:50", "アンコール", "YOASOBI")],
        )

    def test_prefers_original_timestamp_list_over_trailing_english_translation(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "0:10:00 01. 祝福 / YOASOBI",
                        "0:20:00 02. ピースサイン / 米津玄師",
                        "[en]",
                        "0:10:00 01. The Blessing / YOASOBI",
                        "0:20:00 02. Peace Sign / Kenshi Yonezu",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("祝福", "YOASOBI"), ("ピースサイン", "米津玄師")],
        )

    def test_keeps_english_only_timestamp_list_when_language_marker_is_first(self):
        songs = _parse_timestamp_songs(
            ["[en]\n0:10:00 01. The Everlasting Guilty Crown / EGOIST"]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("The Everlasting Guilty Crown", "EGOIST")],
        )

    def test_strips_visual_track_number_separator_from_title(self):
        songs = _parse_timestamp_songs(
            ["0:52:10 09≫ノンブレス・オブリージュ / ピノキオピー"]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("ノンブレス・オブリージュ", "ピノキオピー")],
        )

    def test_ignores_multi_timestamp_impression_comment(self):
        songs = _parse_timestamp_songs([
            "目玉級の曲多くてノリやすかった 2:46~ 10:06~ 24:43~ 42:37~ 51:01~ 1:22:12~ 1:33:14~ 良い 歌枠おつかれさまです",
            "0:51:01 良い",
            "0:21:00 ~生配信!】水曜日のD4DJ #83 / 出演:岡田夢以・根岸愛",
            "2:19:43 宣伝）CROSS REALITY LIVE Vol.2 現地限定フライヤー紹介",
            "2:37:37 :_おつらてぃあ::_らてぃあ:",
            "0:00:27 開始🦋",
        ])

        self.assertEqual(songs, [])

    def test_ignores_multiline_bare_timestamp_impression_comment(self):
        songs = _parse_timestamp_songs([
            "てんさんの歌枠でヨルシカ詳しくなれそう\n"
            "2:25~ 20:14~ 26:59~ 39:46~ 47:16~ "
            "1:10:18~ 1:16:56~ 1:22:07~ 2:04:47~ 良い\n"
            "おつかれさまです"
        ])

        self.assertEqual(songs, [])

    def test_parses_known_trailing_artist_without_delimiter(self):
        songs = _parse_timestamp_songs([
            "2:02:26 カントリー・ロード 本名陽子",
            "3:35:36 天城越え 石川さゆり",
        ])

        self.assertEqual([(song.title, song.artist) for song in songs], [
            ("カントリー・ロード", "本名陽子"),
            ("天城越え", "石川さゆり"),
        ])

    def test_strips_invisible_format_chars_from_artist(self):
        songs = _parse_timestamp_songs(["2:24:46 テルーの唄 / \u200e手嶌葵"])

        self.assertEqual([(song.title, song.artist) for song in songs], [("テルーの唄", "手嶌葵")])

    def test_strips_artist_year_metadata_and_duplicate_parenthetical(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "00:01:10 01.青と夏 / Mrs. GREEN APPLE [2018年]",
                        "00:13:49 01.8.32 (8.32) / *Luna (*Luna)",
                    ]
                )
            ]
        )

        self.assertEqual([(song.title, song.artist) for song in songs], [
            ("青と夏", "Mrs. GREEN APPLE"),
            ("8.32", "*Luna"),
        ])

    def test_rejects_forward_hour_offset_false_match(self):
        self.assertGreater(_comment_source_drift_seconds("1:12:29", "00:12:29:00"), 120)

    def test_rejects_reverse_hour_offset_false_match(self):
        self.assertGreater(_comment_source_drift_seconds("0:41:19", "01:41:43:00"), 120)

    def test_uses_edl_frames_when_enforcing_time_drift_limit(self):
        event = TimelineEvent(
            1,
            "Timeline 1",
            "abc123DEF45",
            "source.mp4",
            "0:10:00",
            "0:13:00",
            "0:10:00",
            "0:13:00",
            src_in_timecode="00:10:00:59",
            src_out_timecode="00:13:00:00",
            frame_rate=60.0,
        )

        check = _build_video_precheck(
            "abc123DEF45",
            None,
            [event],
            [CommentSong("0:08:00", "Song", "Artist", "")],
            "",
            max_time_drift_seconds=120,
        )

        self.assertEqual(check.slice_decisions[0].decision, "needs_asr")

    def test_rejects_mismatched_edl_and_ale_row_counts(self):
        edl_events = [
            {
                "index": "1",
                "src_in": "0:10:00",
                "src_out": "0:13:00",
                "rec_in": "0:10:00",
                "rec_out": "0:13:00",
            }
        ]

        with self.assertRaisesRegex(ValueError, "EDL event count 1 does not match ALE row count 0"):
            group_events_by_video(edl_events, [], "Timeline 1")

    def test_uses_source_out_when_whole_comment_list_aligns_to_out_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "[2026-07-13][1kakQd5HOgc]sample"
            folder.mkdir()
            for idx in range(1, 4):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"fake")
            events = [
                TimelineEvent(1, "Timeline 104", "1kakQd5HOgc", "source.mp4", "17:53:39", "17:58:07", "0:27:12", "0:31:41"),
                TimelineEvent(2, "Timeline 104", "1kakQd5HOgc", "source.mp4", "18:03:50", "18:07:45", "0:37:23", "0:41:18"),
                TimelineEvent(3, "Timeline 104", "1kakQd5HOgc", "source.mp4", "18:29:26", "18:33:57", "1:02:59", "1:07:31"),
            ]
            comments = [
                CommentSong("0:31:42", "Familia", "sumika", ""),
                CommentSong("0:41:19", "DISCOTHEQUE", "水樹奈々", ""),
                CommentSong("1:07:31", "U&I", "放課後ティータイム", ""),
            ]

            check = _build_video_precheck("1kakQd5HOgc", folder, events, comments, "", 120)

        self.assertEqual(check.decision, "comment_candidate_complete")
        self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "use_comment", "use_comment"])
        self.assertEqual([item.song for item in check.slice_decisions], ["Familia", "DISCOTHEQUE", "U&I"])

    def test_complete_comment_coverage_does_not_need_asr_when_render_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-13][abc123DEF45]sample"
            folder.mkdir()
            for idx in range(1, 3):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"video")
            events = [
                TimelineEvent(1, "Timeline 1", "abc123DEF45", "source.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53"),
                TimelineEvent(2, "Timeline 1", "abc123DEF45", "source.mp4", "0:01:00", "0:02:00", "0:10:00", "0:11:00"),
                TimelineEvent(3, "Timeline 1", "abc123DEF45", "source.mp4", "0:02:00", "0:03:00", "0:12:00", "0:13:00"),
            ]
            comments = [
                CommentSong("0:08:53", "Song 1", "Artist 1", ""),
                CommentSong("0:10:00", "Song 2", "Artist 2", ""),
                CommentSong("0:12:00", "Song 3", "Artist 3", ""),
            ]

            check = _build_video_precheck(
                "abc123DEF45",
                folder,
                events,
                comments,
                "",
                max_time_drift_seconds=120,
            )
            targets, file_targets, command = _write_asr_followup_files(root, [check], mode="needs_asr")

        self.assertEqual(check.local_file_count, 2)
        self.assertEqual(check.expected_count, 3)
        self.assertEqual(check.decision, "comment_candidate_complete")
        self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "use_comment", "use_comment"])
        self.assertIn("本地有效切片数量少 1 个；仅影响本地 ASR 执行，不影响 ALE/EDL 评论覆盖判定", check.reasons)
        self.assertIsNone(targets)
        self.assertIsNone(file_targets)
        self.assertIsNone(command)

    def test_short_previous_event_is_ignored_and_does_not_steal_next_comment(self):
        events = [
            TimelineEvent(1, "Timeline 1", "abc123DEF45", "source.mp4", "0:00:00", "0:01:00", "0:52:02", "0:55:02"),
            TimelineEvent(2, "Timeline 1", "abc123DEF45", "source.mp4", "0:01:00", "0:01:03", "0:55:02", "0:55:05"),
            TimelineEvent(3, "Timeline 1", "abc123DEF45", "source.mp4", "0:01:20", "0:05:43", "0:55:22", "0:59:45"),
        ]
        comments = [
            CommentSong("0:52:02", "モザイクロール", "DECO*27 feat. GUMI", ""),
            CommentSong("0:55:22", "右肩の蝶", "のりぴー feat. 鏡音レン", ""),
            CommentSong("1:06:45", "unravel", "TK from 凛として時雨", ""),
        ]

        check = _build_video_precheck(
            "abc123DEF45",
            None,
            events,
            comments,
            "",
            max_time_drift_seconds=120,
        )

        self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "ignored_small_slice", "use_comment"])
        self.assertEqual(
            check.slice_decisions[1].reason,
            "片段不超过 15 秒，不进入 ASR/GPT",
        )
        self.assertEqual(check.slice_decisions[2].song, "右肩の蝶")

    def test_local_file_mapping_uses_edl_event_number_instead_of_list_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "V1-0022_sample.mp4").write_bytes(b"video")
            (folder / "V1-0024_sample.mp4").write_bytes(b"video")
            events = [
                TimelineEvent(22, "Timeline 1", "abc123DEF45", "source.mp4", "0:00:00", "0:03:00", "0:52:02", "0:55:02"),
                TimelineEvent(23, "Timeline 1", "abc123DEF45", "source.mp4", "0:03:00", "0:03:03", "0:55:02", "0:55:05"),
                TimelineEvent(24, "Timeline 1", "abc123DEF45", "source.mp4", "0:03:20", "0:07:43", "0:55:22", "0:59:45"),
            ]
            comments = [
                CommentSong("0:52:02", "モザイクロール", "DECO*27 feat. GUMI", ""),
                CommentSong("0:55:22", "右肩の蝶", "のりぴー feat. 鏡音レン", ""),
            ]

            check = _build_video_precheck(
                "abc123DEF45",
                folder,
                events,
                comments,
                "",
                max_time_drift_seconds=120,
            )

        self.assertTrue(check.slice_decisions[0].local_file_path.endswith("V1-0022_sample.mp4"))
        self.assertEqual(check.slice_decisions[1].local_file_path, "")
        self.assertTrue(check.slice_decisions[2].local_file_path.endswith("V1-0024_sample.mp4"))

    def test_short_slice_is_ignored_even_when_rendered_file_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-16][abc123DEF45]sample"
            folder.mkdir()
            (folder / "V1-0001_sample.mp4").write_bytes(b"video")
            (folder / "V1-0002_sample.mp4").write_bytes(b"tiny")
            (folder / "V1-0003_sample.mp4").write_bytes(b"video")
            events = [
                TimelineEvent(1, "Timeline 1", "abc123DEF45", "source.mp4", "0:00:00", "0:01:00", "0:08:00", "0:09:00"),
                TimelineEvent(
                    2,
                    "Timeline 1",
                    "abc123DEF45",
                    "source.mp4",
                    "0:01:00",
                    "0:01:00",
                    "0:09:00",
                    "0:09:00",
                    "00:00:09:41",
                    "00:00:09:50",
                    60.0,
                ),
                TimelineEvent(3, "Timeline 1", "abc123DEF45", "source.mp4", "0:01:03", "0:02:03", "0:20:00", "0:21:00"),
            ]
            comments = [
                CommentSong("0:08:00", "Song 1", "Artist 1", ""),
                CommentSong("0:20:00", "Song 3", "Artist 3", ""),
            ]

            check = _build_video_precheck(
                "abc123DEF45",
                folder,
                events,
                comments,
                "",
                max_time_drift_seconds=120,
            )
            text = build_comment_songlist_mini(root, [check])
            targets, file_targets, command = _write_asr_followup_files(root, [check], mode="needs_asr")

        self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "ignored_small_slice", "use_comment"])
        self.assertTrue(check.slice_decisions[1].local_file_path.endswith("V1-0002_sample.mp4"))
        self.assertEqual(check.decision, "comment_candidate_complete")
        self.assertEqual(_slice_decision_to_dict(check.slice_decisions[1])["event_number"], 2)
        self.assertIn("已排除 1 段不超过 15 秒的短片段", check.reasons)
        self.assertIn("01. Song 1 - Artist 1", text)
        self.assertIn("02. Song 3 - Artist 3", text)
        self.assertNotIn("未确定", text)
        self.assertIsNone(targets)
        self.assertIsNone(file_targets)
        self.assertIsNone(command)

    def test_frame_precise_short_slice_threshold_does_not_round_down(self):
        event = TimelineEvent(
            1,
            "Timeline 1",
            "abc123DEF45",
            "source.mp4",
            "0:00:00",
            "0:00:08",
            "0:00:00",
            "0:00:08",
            "00:00:00:00",
            "00:00:08:54",
            60.0,
        )

        with tempfile.TemporaryDirectory() as tmp:
            decisions, _ = _build_slice_decisions(
                [event],
                [],
                Path(tmp),
                max_time_drift_seconds=120,
            )

        self.assertAlmostEqual(_event_duration_seconds(event), 8.9)
        self.assertEqual(decisions[0].decision, "ignored_small_slice")

    def test_ignored_edl_events_file_filters_manual_bad_slice(self):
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
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            (folder / "V1-0002.mp4").write_bytes(b"video")
            json_dir = root / "yt-dlp-json"
            json_dir.mkdir()
            (json_dir / "abc123DEF45.info.json").write_text(
                json.dumps({"comments": [{"content": "0:08:53 Song 1 / Artist 1"}]}, ensure_ascii=False),
                encoding="utf-8",
            )

            result = prepare_comment_timestamp_prompt(root, comment_json_dir=json_dir, asr_targets="needs_asr")
            text = Path(result["output"]).read_text(encoding="utf-8")

        item = result["items"][0]
        self.assertEqual(result["ignored_edl_events"], [{"timeline": "Timeline 1", "event": 2}])
        self.assertEqual(item["expected_count"], 1)
        self.assertEqual([decision["event_number"] for decision in item["slice_decisions"]], [1])
        self.assertEqual(item["decision"], "comment_candidate_complete")
        self.assertNotIn("#002", text)

    def test_filters_superchat_and_endcard_comment_chapters(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "0:31:42 Familia / Sumika",
                        "3:42:45 スパチャ読み",
                        "3:52:07 エンドカード",
                    ]
                )
            ]
        )

        self.assertEqual([(item.time, item.title, item.artist) for item in songs], [("0:31:42", "Familia", "Sumika")])
        self.assertTrue(_is_obviously_non_song_title_candidate("スパチャ読み"))
        self.assertTrue(_is_obviously_non_song_title_candidate("エンドカード"))

    def test_filters_schedule_and_stream_activity_labels(self):
        samples = [
            "Santo Rosário | Sexta-feira | 04:00 | 17/07/2026 | Live Ao vivo",
            "21:00販売開始)",
            "9月下旬ごろ販売開始",
            "3:24:28 イラストお披露目",
            "1:01:48 あくび1",
            "1:09:12 おわり",
            "0:00 待機",
            "4:13 わこチョま",
            "2:26:35 おっチョまでした!",
            "2:04 はじまり",
            "2:37 CFラストゴール達成",
        ]

        self.assertEqual(_parse_timestamp_songs(samples), [])

    def test_merges_ordinal_timestamp_with_following_song_line(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "1曲目         5:28",
                        "└ Blue Jeans / HANA",
                        "2曲目         10:04",
                        "└ 花火 / ちゃんみな",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [
                ("0:05:28", "Blue Jeans", "HANA"),
                ("0:10:04", "花火", "ちゃんみな"),
            ],
        )

    def test_filters_activity_and_ordinal_placeholder_candidates(self):
        songs = _parse_timestamp_songs(
            [
                "0:38:13 感想パート",
                "0:48:37 じゃんけん",
                "1:32:44 7600人🎉",
                "1:44:22 ヨルシカ縛りノンストップやりたい",
                "2:17:21 来週の予定について",
                "2:17:00 歌ってみた動画「あいしていたのに」の話",
                "2:20 _akariぺんら:START",
                "2:25 _こんスタンプ::_なるスタンプ",
                "2:30 1曲目",
            ]
        )

        self.assertEqual(songs, [])

    def test_filters_mc_op_ed_activity_labels(self):
        songs = _parse_timestamp_songs(
            [
                "0:10 Blue Jeans / HANA",
                "0:20 MC1(Blue Jeans終曲)",
                "0:30 MC 2",
                "0:40 OP",
                "0:50 ED",
                "1:00 本編開始",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("Blue Jeans", "HANA")],
        )

    def test_does_not_filter_song_title_containing_matane(self):
        songs = _parse_timestamp_songs(["0:30:17 03. またねがあれば // Sori Sawada feat. 初音ミク/Sori Sawada"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].time, "0:30:17")
        self.assertEqual(songs[0].title, "またねがあれば")
        self.assertEqual(songs[0].artist, "Sori Sawada feat. 初音ミク/Sori Sawada")
        self.assertFalse(_is_obviously_non_song_title_candidate("またねがあれば"))
        self.assertFalse(_is_obviously_non_song_activity_title("またねがあれば"))
        self.assertTrue(_is_obviously_non_song_title_candidate("またね"))
        self.assertTrue(_is_obviously_non_song_activity_title("またね"))

    def test_merges_decorated_timestamp_lines_with_following_song(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "2:31",
                        "こんばんは🐈‍⬛",
                        "5:02 🦌",
                        "ヒッチコック/ヨルシカさん",
                        "10:58",
                        "怪獣の花唄/Vaundyさん",
                        "🎤46:40  47:02",
                        "真赤/My Hair is Badさん",
                        "🎤50:53",
                        "世界がひとつになるまで/Ya-Ya-yahさん",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(item.time, item.title, item.artist) for item in songs],
            [
                ("0:05:02", "ヒッチコック", "ヨルシカ"),
                ("0:10:58", "怪獣の花唄", "Vaundy"),
                ("0:46:40", "真赤", "My Hair is Bad"),
                ("0:50:53", "世界がひとつになるまで", "Ya-Ya-yah"),
            ],
        )

    def test_keeps_newline_slash_artist_and_drops_version_metadata(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "2:06:40 死にたい夜には",
                        "/はる こたつぶとん倶楽部♧さん",
                        "3:06:19 ちっぽけな愛のうた(ショートver.)",
                        "/大原 櫻子さん",
                        "3:11:14 酒と泪と男と女🎵(はなうたワンフレーズver.)",
                        "3:12:02 上を向いて歩こう/坂本 九さん",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [
                ("2:06:40", "死にたい夜には", "はる こたつぶとん倶楽部♧"),
                ("3:06:19", "ちっぽけな愛のうた", "大原櫻子"),
                ("3:11:14", "酒と泪と男と女🎵", "未記載"),
                ("3:12:02", "上を向いて歩こう", "坂本九"),
            ],
        )

    def test_keeps_timestamp_only_then_title_then_slash_artist(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "🎤2:06:40 ☘️",
                        "死にたい夜には",
                        "/はる こたつぶとん倶楽部♧さん",
                        "🎤3:06:19",
                        "ちっぽけな愛のうた(ショートver.)",
                        "/大原 櫻子さん",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title, song.artist) for song in songs],
            [
                ("2:06:40", "死にたい夜には", "はる こたつぶとん倶楽部♧"),
                ("3:06:19", "ちっぽけな愛のうた", "大原櫻子"),
            ],
        )

    def test_decorated_timestamp_before_song_does_not_shift_adjacent_entries(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "3:09:18 🥱",
                        "🐈‍⬛3:09:29",
                        "小さな恋のうた🎵(はなうたワンフレーズver.)",
                        "3:11:14 酒と泪と男と女🎵(はなうたワンフレーズver.)",
                        "3:12:02 上を向いて歩こう/坂本 九さん",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title) for song in songs],
            [
                ("3:09:29", "小さな恋のうた🎵"),
                ("3:11:14", "酒と泪と男と女🎵"),
                ("3:12:02", "上を向いて歩こう"),
            ],
        )

    def test_title_artist_completion_applies_before_slice_decision(self):
        events = [
            TimelineEvent(1, "Timeline 118", "WeWoipamuu8", "source.mp4", "0:35:25", "0:37:49", "0:35:25", "0:37:49")
        ]
        check = _build_video_precheck(
            "WeWoipamuu8",
            None,
            events,
            [CommentSong("0:35:21", "かえるの唄", "未記載", "")],
            "",
            max_time_drift_seconds=120,
        )

        self.assertEqual(check.slice_decisions[0].decision, "use_comment")
        self.assertEqual(check.slice_decisions[0].artist, "合唱曲")

    def test_extracts_id_from_trailing_bracket_video_folder(self):
        name = "[20260628]【歌枠】お久しぶりに歌います〜！【清楚系_酢酸かのん】#vtuber[1ywlL3nRhl0]"
        self.assertEqual(_extract_video_id(name), "1ywlL3nRhl0")
        self.assertEqual(_extract_video_date(name), "2026-06-28")

    def test_selects_one_comment_source_instead_of_merging_multiple_comments(self):
        events = [
            TimelineEvent(idx, "Timeline 1", "videoid", "source.mp4", time, time, time, time)
            for idx, time in enumerate(["0:03:07", "0:10:55", "0:14:27", "0:22:03", "0:28:24"], 1)
        ]
        complete_source = [
            CommentSong("0:03:06", "SUN", "星野源", ""),
            CommentSong("0:10:54", "Mornin’ Bell", "稀羽すう", ""),
            CommentSong("0:14:26", "銀河鉄道999", "ゴダイゴ", ""),
            CommentSong("0:22:03", "雨傘", "TOKIO", ""),
            CommentSong("0:28:24", "Midtown Glow", "稀羽すう", ""),
        ]
        alternate_comment = [CommentSong("0:21:59", "雨傘", "TOKIO", "")]

        self.assertEqual(_select_best_comment_songs([alternate_comment, complete_source], events), complete_source)

    def test_selects_source_that_covers_events_over_shorter_unrelated_source(self):
        events = [
            TimelineEvent(1, "Timeline 107", "4GwtBdk_T_o", "source.mp4", "0:38:37", "0:42:11", "0:38:37", "0:42:11"),
            TimelineEvent(2, "Timeline 107", "4GwtBdk_T_o", "source.mp4", "1:09:37", "1:14:08", "1:09:37", "1:14:08"),
            TimelineEvent(3, "Timeline 107", "4GwtBdk_T_o", "source.mp4", "1:15:32", "1:20:30", "1:15:32", "1:20:30"),
        ]
        unrelated_short_source = [CommentSong("0:22:30", "もちもちけんさ[#283] Yaca x gaburyu ローカット", "未記載", "")]
        covering_source = [
            CommentSong("0:38:37", "青い珊瑚礁", "松田聖子", ""),
            CommentSong("1:09:37", "青と夏", "Mrs. GREEN APPLE", ""),
            CommentSong("1:15:31", "点描の唄", "Mrs. GREEN APPLE", ""),
            CommentSong("1:22:41", "とても素敵な六月でした", "Eight feat.初音ミク", ""),
        ]

        self.assertEqual(_select_best_comment_songs([unrelated_short_source, covering_source], events), covering_source)

    def test_prefers_complete_artist_source_over_slightly_closer_incomplete_source(self):
        events = [
            TimelineEvent(1, "Timeline 1", "videoid", "source.mp4", time, time, time, time)
            for time in ("0:10:00", "0:20:00")
        ]
        complete_source = [
            CommentSong("0:10:02", "Song A", "Artist A", ""),
            CommentSong("0:20:02", "Song B", "Artist B", ""),
        ]
        closer_incomplete_source = [
            CommentSong("0:10:00", "Song A", "Artist A", ""),
            CommentSong("0:20:00", "Song B", "未記載", ""),
        ]

        self.assertEqual(
            _select_best_comment_songs([closer_incomplete_source, complete_source], events),
            complete_source,
        )

    def test_applies_comment_artist_override_only_to_missing_artist(self):
        songs = [
            CommentSong("1:35:07", "ただ君に晴れ", "未記載", ""),
            CommentSong("1:39:31", "花に亡霊", "ヨルシカ", ""),
        ]

        updated = _apply_comment_artist_overrides(
            "eo-vf1zK3oQ",
            songs,
            {"eo-vf1zK3oQ": {"ただ君に晴れ": "ヨルシカ", "花に亡霊": "wrong"}},
        )

        self.assertEqual(updated[0].artist, "ヨルシカ")
        self.assertEqual(updated[1].artist, "ヨルシカ")

    def test_extracts_reply_continuation_tokens_only_from_reply_renderers(self):
        data = {
            "commentThreadRenderer": {
                "replies": {
                    "commentRepliesRenderer": {
                        "contents": [
                            {
                                "continuationItemRenderer": {
                                    "continuationEndpoint": {
                                        "continuationCommand": {"token": "reply-token"}
                                    }
                                }
                            }
                        ]
                    }
                }
            },
            "continuationItemRenderer": {
                "continuationEndpoint": {
                    "continuationCommand": {"token": "next-comments-token"}
                }
            },
        }

        self.assertEqual(_extract_comment_reply_continuation_tokens(data), ["reply-token"])

    def test_merges_ordered_multipart_comment_song_sources(self):
        part1 = [CommentSong(f"0:{idx:02d}:00", f"Song {idx:03d}", "未記載", "") for idx in range(1, 11)]
        overlapping = [CommentSong(f"0:{idx:02d}:30", f"Chapter {idx:03d}", "未記載", "") for idx in range(5, 15)]
        part2 = [CommentSong(f"1:{idx:02d}:00", f"Song {idx + 10:03d}", "未記載", "") for idx in range(1, 11)]

        merged = _merge_ordered_comment_song_sources([part1, overlapping, part2])

        self.assertEqual(len(merged), 20)
        self.assertEqual(merged[0].title, "Song 001")
        self.assertEqual(merged[-1].title, "Song 020")

    def test_parses_timestamp_before_song_index_without_truncating_minutes(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "08:53      01.  曖昧劣情Lover (Aimai Retsujou Lover) // 電ポルP (koyori)",
                        "17:48      02.  エイリアンズ (Aliens) // キリンジ (Kirinji)",
                        "26:16      03.  This Love // Angela Aki",
                        "1:03:30    08. 蝶々結び (Choucho Musubi) // Aimer",
                    ]
                )
            ]
        )

        self.assertEqual([song.time for song in songs], ["0:08:53", "0:17:48", "0:26:16", "1:03:30"])
        self.assertEqual([song.title for song in songs], ["曖昧劣情Lover", "エイリアンズ", "This Love", "蝶々結び"])
        self.assertEqual([song.artist for song in songs], ["電ポルP", "キリンジ", "Angela Aki", "Aimer"])

    def test_rejects_timestamped_regular_comment_sentences(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "1:45:24 むあんちゃん with JOY子の寄り酔いも",
                        "2:49:33 COOLな酔いどれ知らずも良すぎてするする晩酌が進みました🍶",
                    ]
                )
            ]
        )

        self.assertEqual(songs, [])

    def test_strips_tree_glyph_before_song_title(self):
        songs = _parse_timestamp_songs(["0:19:07 └ ロキ / Loki (みきとP)"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "ロキ")
        self.assertEqual(songs[0].artist, "みきとP")

    def test_parses_bracketed_timestamp_without_leaking_closing_bracket(self):
        songs = _parse_timestamp_songs(["[0:04:49] 1. 最後の恋 // 奥華子"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "最後の恋")
        self.assertEqual(songs[0].artist, "奥華子")

    def test_preserves_parenthetical_artist_before_trailing_timestamp(self):
        songs = _parse_timestamp_songs(["15. プロポーズ (なとり)　1:24:55"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "プロポーズ")
        self.assertEqual(songs[0].artist, "なとり")

    def test_strips_plain_numeric_song_index_after_timestamp(self):
        songs = _parse_timestamp_songs(["00:02:46    001 銀河鉄道999"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "銀河鉄道999")

    def test_preserves_numeric_title_before_song_artist_separator(self):
        songs = _parse_timestamp_songs(["0:41:41 441 ／miwa"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "441")
        self.assertEqual(songs[0].artist, "miwa")

    def test_strips_emoji_and_decorated_indices(self):
        songs = _parse_timestamp_songs(
            [
                "0:05:05💎01.💙⚡This game / 鈴木このみ",
                "0:11:11 ⟦01⟧ No Logic//ジミーサムP",
            ]
        )

        self.assertEqual([song.title for song in songs], ["This game", "No Logic"])
        self.assertEqual([song.artist for song in songs], ["鈴木このみ", "ジミーサムP"])

    def test_parses_circled_index_with_trailing_bracket_timestamp(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "①音楽のすゝめ/日食なつこ  [1:28]",
                        "② 初恋サイダー/Buono!  [6:42]",
                        "③フラグメント/VIER [10:56]",
                    ]
                )
            ]
        )

        self.assertEqual([song.time for song in songs], ["0:01:28", "0:06:42", "0:10:56"])
        self.assertEqual([song.title for song in songs], ["音楽のすゝめ", "初恋サイダー", "フラグメント"])
        self.assertEqual([song.artist for song in songs], ["日食なつこ", "Buono!", "VIER"])

    def test_parses_by_artist_and_strips_square_romanization(self):
        songs = _parse_timestamp_songs(
            [
                "0:06:20 01. フレア by sumika",
                "00:09:38 01. シニカルナイトプラン[Cynical Night Plan] / Ayase",
                "0:13:23 02. にじいろ by 絢香",
            ]
        )

        self.assertEqual([song.title for song in songs], ["フレア", "シニカルナイトプラン", "にじいろ"])
        self.assertEqual([song.artist for song in songs], ["sumika", "Ayase", "絢香"])

    def test_parses_bilingual_hyphen_schedule_without_latin_pollution(self):
        songs = _parse_timestamp_songs(
            [
                '1. 16:08 「火々」 - ヒグチアイ ("Hibi" - Higuchi Ai)',
                '2. 1:00:55 「恋人失格 」 - コレサワ ("Koibito Shikkaku" - Koresawa)',
                '3. 1:32:43 「ミカヅキ」 - さユり("Mikazuki" - sayuri)',
                '4. 2:16:25 「らしさ」 - Official髭男dism ("RASHISA" - Official HIGE DANdism)',
                '5. 2:41:47 「よるのあと」 - adieu ("Yoru no Ato")',
                '6. 2:54:50 여기 커버 엄청 좋네요',
                '7. 3:00:00 「ODDS&ENDS」 - ryo(supercell)',
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [
                ("火々", "ヒグチアイ"),
                ("恋人失格", "コレサワ"),
                ("ミカヅキ", "さユり"),
                ("らしさ", "Official髭男dism"),
                ("よるのあと", "adieu"),
                ("ODDS&ENDS", "ryo(supercell)"),
            ],
        )

    def test_filters_common_non_song_timestamp_sections(self):
        songs = _parse_timestamp_songs(
            [
                "0:00:43　声入り",
                "┗━━ 0:14:32　Talk_01",
                "01:23 ご挨拶",
                "0:03:04 💬アナウンス",
                "0:10:02 自己紹介",
                "0:12:39 リアクションタンク / もちめあ入り",
                "0:20:26 ハモリが、すげぇです！",
                "1:18:02 スクショタイム / 大きい姿",
                "0:48:10 MaiR→七海うらら",
                "0:02:44 ・ スタート",
                "0:03:45 はのはー",
                "0:09:56　魔法／tayori",
            ]
        )

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "魔法")
        self.assertEqual(songs[0].artist, "tayori")

    def test_parses_number_start_end_song_blocks_using_start_time(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "《 セットリスト 》",
                        "1",
                        "4:55~",
                        "7:52",
                        "├ \"超\" インフルエンサー→☆ (松永依織)",
                        "└ (Chou Influencer)",
                        "2",
                        "14:52~",
                        "19:07",
                        "└ ロキ / Loki (みきとP)",
                        "3",
                        "19:08~",
                        "23:37",
                        "└ 右肩の蝶 / Migikata no Chou (のりP)",
                    ]
                )
            ]
        )

        self.assertEqual([song.time for song in songs], ["0:04:55", "0:14:52", "0:19:08"])
        self.assertEqual([song.title for song in songs], ['"超" インフルエンサー→☆', "ロキ", "右肩の蝶"])
        self.assertEqual([song.artist for song in songs], ["松永依織", "みきとP", "のりP"])

    def test_same_line_start_end_timestamps_do_not_shift_following_song_titles(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "1:06:06；1:10:13 花に亡霊 / ヨルシカ",
                        "1:11:16；1:15:50 風になる / つじあやの",
                        "1:22:44 犬のおまわりさん / 童謡",
                        "1:26:25；1:30:40 Lovers / Sumika",
                        "1:38:24；1:43:28 ray / BUMP OF CHICKEN(チャレンジ)",
                        "1:47:19；1:52:15 ray / BUMP OF CHICKEN",
                        "2:36:14；2:41:01 青春の輪郭 / DOLLCHESTRA",
                    ]
                )
            ]
        )

        self.assertEqual(
            [(song.time, song.title) for song in songs],
            [
                ("1:06:06", "花に亡霊"),
                ("1:11:16", "風になる"),
                ("1:22:44", "犬のおまわりさん"),
                ("1:26:25", "Lovers"),
                ("1:38:24", "ray"),
                ("1:47:19", "ray"),
                ("2:36:14", "青春の輪郭"),
            ],
        )
        self.assertEqual(
            [song.artist for song in songs],
            [
                "ヨルシカ",
                "つじあやの",
                "童謡",
                "Sumika",
                "BUMP OF CHICKEN",
                "BUMP OF CHICKEN",
                "DOLLCHESTRA",
            ],
        )

    def test_description_candidates_ignore_related_video_durations(self):
        data = {
            "lockupViewModel": {
                "contentImage": {
                    "thumbnailViewModel": {
                        "overlays": [
                            {"thumbnailBadgeViewModel": {"text": "28:01"}},
                            {"thumbnailBadgeViewModel": {"text": "1:48:19"}},
                        ]
                    }
                }
            },
            "videoSecondaryInfoRenderer": {
                "description": {
                    "runs": [
                        {"text": "0:04:17 Prayer X / King Gnu\n"},
                        {"text": "0:08:34 奈落 / みきとP"},
                    ]
                }
            },
        }

        candidates = _extract_description_candidates(data)

        self.assertEqual(candidates, ["0:04:17 Prayer X / King Gnu\n0:08:34 奈落 / みきとP"])
        self.assertEqual([song.title for song in _parse_timestamp_songs(candidates)], ["Prayer X", "奈落"])

    def test_prompt_lists_source_time_before_record_reference(self):
        event = TimelineEvent(
            2,
            "Timeline 61",
            "videoid",
            "source.mp4",
            rec_in="0:34:03",
            rec_out="0:37:00",
            src_in="0:02:49",
            src_out="0:05:46",
        )
        section = "\n".join(
            _format_video_section(
                VideoPrecheck(
                    video_id="videoid",
                    date="2026-06-28",
                    folder_name="video",
                    expected_count=1,
                    local_file_count=1,
                    comment_song_count=1,
                    missing_artist_count=0,
                    decision="comment_ok",
                    reasons=[],
                    events=[event],
                    comment_songs=[CommentSong("0:02:49", "Song", "Artist", "")],
                )
            )
        )

        self.assertLess(section.index("EDL source in/out"), section.index("EDL record in/out"))
        self.assertIn("0:02:49 ~ 0:05:46", section)
        self.assertIn("0:34:03 ~ 0:37:00", section)

    def test_precheck_prompt_marks_comments_as_lowest_confidence(self):
        text = build_precheck_prompt(
            Path("E:/clip/test"),
            [],
            [],
            part_number=2,
            total_parts=3,
            full_video_count=8,
        )

        self.assertIn("第 2/3 组", text)
        self.assertIn("最终也只生成一个完整的合并 Markdown 文件", text)
        self.assertIn("可下载附件", text)
        self.assertIn("songlist_vtuber_group01_merged.md", text)
        self.assertIn("只返回单行 `ATTACHMENT_UNAVAILABLE`", text)
        self.assertNotIn("四反引号外层", text)
        self.assertIn("合并文件第一行写 `文件名：歌单_[YYYY-MM-DD]_VTuber_第XX组合并.md`", text)
        self.assertIn("每个视频 section 仍必须从行首重复写 `文件名：歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md`", text)
        self.assertIn("前面禁止加 `#`、`##`、列表符号、引用符或代码块标记", text)
        self.assertIn("`use_comment` 只表示评论时间与 EDL 对齐", text)
        self.assertIn("可跳过 ASR", text)
        self.assertIn("可使用具有合理置信度的网站", text)
        self.assertIn("不要求官网或附带来源", text)
        self.assertIn("不要因为没有官方链接而扩大未确定范围", text)
        self.assertNotIn("需人工核对：未识别到的未确定歌曲", text)
        self.assertNotIn("本组未确定歌曲汇总", text)
        self.assertIn("不要另生成人工核对节、未确定汇总", text)
        self.assertIn("前前前世", text)
        self.assertIn("スパークル", text)
        self.assertIn("まだこの世界は僕を飼いならしてたいみたいだ", text)
        self.assertIn("易混曲必须二次判定", text)
        self.assertIn("有合理且无冲突的候选即可定稿", text)
        self.assertIn("春を待つ - Islet feat. 倚水", text)
        self.assertIn("紋白蝶 - 東京スカパラダイスオーケストラ feat.石原慎也(Saucy Dog)", text)

        self.assertIn("日文原曲必须使用日文原标题", text)
        self.assertIn("禁止把罗马音", text)
        self.assertNotIn("独立核验证据", text)
        self.assertNotIn("unknown_song_search_group01.md", text)

    def test_slice_decisions_all_comments_cover_edl(self):
        events = [
            TimelineEvent(idx, "Timeline 1", "videoid", f"src{idx}.mp4", f"0:{idx:02d}:00", f"0:{idx:02d}:30", f"0:{idx:02d}:00", f"0:{idx:02d}:30")
            for idx in range(1, 27)
        ]
        comments = [CommentSong(f"0:{idx:02d}:00", f"Song {idx}", f"Artist {idx}", "") for idx in range(1, 27)]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for idx in range(1, 27):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"video")

            check = _build_video_precheck("videoid", folder, events, comments, "", 120)

        self.assertEqual(check.decision, "comment_candidate_complete")
        self.assertEqual(sum(1 for item in check.slice_decisions if item.decision == "needs_asr"), 0)
        self.assertEqual(len(check.extra_comments), 0)

    def test_slice_decisions_extra_comment_between_edl_does_not_trigger_asr(self):
        events = [
            TimelineEvent(idx, "Timeline 1", "videoid", f"src{idx}.mp4", "0:00:00", "0:01:00", src, end)
            for idx, (src, end) in enumerate(
                [("0:10:00", "0:11:00"), ("0:20:00", "0:21:00"), ("0:30:00", "0:31:00")],
                1,
            )
        ]
        comments = [
            CommentSong("0:10:00", "Song 1", "Artist 1", ""),
            CommentSong("0:15:00", "Extra", "Artist X", ""),
            CommentSong("0:20:00", "Song 2", "Artist 2", ""),
            CommentSong("0:30:00", "Song 3", "Artist 3", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for idx in range(1, 4):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"video")

            check = _build_video_precheck("videoid", folder, events, comments, "", 120)

        self.assertEqual(check.decision, "comment_candidate_complete")
        self.assertEqual(sum(1 for item in check.slice_decisions if item.decision == "needs_asr"), 0)
        self.assertEqual(len(check.extra_comments), 1)
        self.assertEqual(check.extra_comments[0].title, "Extra")

    def test_slice_decisions_missing_or_missing_artist_only_flags_that_slice(self):
        events = [
            TimelineEvent(idx, "Timeline 1", "videoid", f"src{idx}.mp4", "0:00:00", "0:01:00", src, end)
            for idx, (src, end) in enumerate(
                [("0:10:00", "0:11:00"), ("0:20:00", "0:21:00"), ("0:30:00", "0:31:00")],
                1,
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for idx in range(1, 4):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"video")

            missing = _build_video_precheck(
                "videoid",
                folder,
                events,
                [
                    CommentSong("0:10:00", "Song 1", "Artist 1", ""),
                    CommentSong("0:30:00", "Song 3", "Artist 3", ""),
                ],
                "",
                120,
            )
            missing_artist = _build_video_precheck(
                "videoid",
                folder,
                events,
                [
                    CommentSong("0:10:00", "Song 1", "Artist 1", ""),
                    CommentSong("0:20:00", "Song 2", "未記載", ""),
                    CommentSong("0:30:00", "Song 3", "Artist 3", ""),
                ],
                "",
                120,
            )

        self.assertEqual(sum(1 for item in missing.slice_decisions if item.decision == "needs_asr"), 1)
        self.assertEqual(missing.slice_decisions[1].reason, "评论歌单未覆盖该 EDL 事件")
        self.assertEqual(
            sum(
                1
                for item in missing_artist.slice_decisions
                if item.decision == "needs_title_review"
            ),
            1,
        )
        self.assertEqual(missing_artist.decision, "needs_title_review")
        self.assertIn("须先联网核对是否存在同名歌曲", missing_artist.slice_decisions[1].reason)

    def test_missing_artist_candidate_is_not_dropped_when_it_matches_edl_time(self):
        events = [
            TimelineEvent(
                idx,
                "Timeline 1",
                "videoid",
                f"src{idx}.mp4",
                "0:00:00",
                "0:01:00",
                src_in,
                src_out,
            )
            for idx, (src_in, src_out) in enumerate(
                [("0:10:00", "0:11:00"), ("0:20:00", "0:21:00"), ("0:30:00", "0:31:00")],
                1,
            )
        ]
        comments = [
            CommentSong("0:10:00", "Song 1", "Artist 1", ""),
            CommentSong("0:15:00", "Extra", "Artist X", ""),
            CommentSong("0:20:00", "Song 2", "未記載", ""),
            CommentSong("0:30:00", "Song 3", "Artist 3", ""),
            CommentSong("0:40:00", "Song 4", "Artist 4", ""),
        ]

        check = _build_video_precheck("videoid", None, events, comments, "", 120)

        self.assertEqual(check.slice_decisions[1].matched_comment, "0:20:00 Song 2 / 未記載")
        self.assertEqual(check.slice_decisions[1].decision, "needs_title_review")
        self.assertEqual(check.slice_decisions[1].reason_code, "missing_artist_review")

    def test_current_synth_artist_completions(self):
        completed = _complete_known_synth_artists(
            [
                CommentSong("0:01:00", "No Logic", "ジミーサムP", ""),
                CommentSong("0:02:00", "プロポーズ", "内緒のピアス", ""),
                CommentSong("0:03:00", "ラヴィ", "すりぃ", ""),
                CommentSong("0:04:00", "心象カスケード", "電ポルP", ""),
                CommentSong("0:05:00", "ふるさと", "未記載", ""),
                CommentSong("0:06:00", "ハッピーシンセサイザ", "Easy Pop", ""),
                CommentSong("0:07:00", "からくりピエロ", "40mP", ""),
                CommentSong("0:08:00", "独りんぼエンヴィー - Piano Ver.", "電ポルP", ""),
                CommentSong("0:09:00", "恋愛裁判", "40mP", ""),
                CommentSong("0:10:00", "かえるの合唱", "未記載", ""),
                CommentSong("0:11:00", "かえるの唄", "未記載", ""),
                CommentSong("0:12:00", "ロケットサイダー", "ナユタン星人", ""),
                CommentSong("0:13:00", "君の脈で踊りたかった", "ピコン", ""),
                CommentSong("0:14:00", "幽霊東京", "Ayase", ""),
                CommentSong("0:15:00", "シニカルナイトプラン", "Ayase", ""),
                CommentSong("0:16:00", "いかないで", "想太", ""),
                CommentSong("0:17:00", "トゥインクル", "Junky", ""),
                CommentSong("0:18:00", "メランコリック", "Junky", ""),
                CommentSong("0:19:00", "ベノム", "かいりきベア", ""),
                CommentSong("0:20:00", "Flyer!", "Chinozo", ""),
                CommentSong("0:21:00", "タイムマシン", "1640mP", ""),
                CommentSong("0:22:00", "天ノ弱", "164", ""),
                CommentSong("0:23:00", "サマータイムレコード", "自然の敵P(じん)", ""),
                CommentSong("0:24:00", "心拍数♯0822", "蝶々P", ""),
                CommentSong("0:25:00", "ローリンガール", "wowaka", ""),
                CommentSong("0:26:00", "心壊サミット", "DECO*27", ""),
                CommentSong("0:27:00", "命に嫌われている", "カンザキイオリ", ""),
            ]
        )

        self.assertEqual([song.artist for song in completed], [
            "ジミーサムP feat.巡音ルカ",
            "内緒のピアス feat.可不",
            "すりぃ feat.鏡音レン",
            "電ポルP feat.flower",
            "童謡・唱歌",
            "EasyPop feat.巡音ルカ・GUMI",
            "40mP feat.初音ミク",
            "電ポルP feat.初音ミク",
            "40mP feat.初音ミク",
            "合唱曲",
            "合唱曲",
            "ナユタン星人 feat.初音ミク",
            "ピコン feat.初音ミク",
            "Ayase feat.初音ミク",
            "Ayase feat.初音ミク",
            "想太 feat.歌愛ユキ",
            "Junky feat.鏡音リン",
            "Junky feat.鏡音リン",
            "かいりきベア feat.flower",
            "Chinozo feat.FloweR",
            "1640mP feat.初音ミク",
            "164 feat.GUMI",
            "じん feat.IA",
            "蝶々P feat.初音ミク",
            "wowaka feat.初音ミク",
            "DECO*27 feat.初音ミク",
            "カンザキイオリ feat.初音ミク",
        ])

    def test_preserves_artist_name_with_internal_square_brackets(self):
        songs = _parse_timestamp_songs(["0:38:47 下北沢のギターロック / 3markets[ ]"])

        self.assertEqual([(song.title, song.artist) for song in songs], [("下北沢のギターロック", "3markets[ ]")])

    def test_normalizes_common_comment_artist_spacing_and_typos(self):
        songs = _complete_known_synth_artists(
            _parse_timestamp_songs(
                [
                    "\n".join(
                        [
                            "0:44:21 生きてることがつらいなら / 森山 直太朗",
                            "0:50:11 エンドレス•サマー / NEWS",
                            "0:55:55 ひまわりの約束 / 秦 基博さん🌻",
                            "1:01:42 覚醒 / superfry",
                        ]
                    )
                ]
            )
        )

        self.assertEqual([song.title for song in songs], ["生きてることが辛いなら", "エンドレス・サマー", "ひまわりの約束", "覚醒"])
        self.assertEqual([song.artist for song in songs], ["森山直太朗", "NEWS", "秦基博", "Superfly"])

    def test_normalizes_current_clip_a_comment_export_noise(self):
        songs = _complete_known_synth_artists(
            _parse_timestamp_songs(
                [
                    "\n".join(
                        [
                            "0:01:00 # あくあ色ぱれっと / 湊あくあ",
                            "0:02:00 No01. 踊れオーケストラ / YASUHIRO(康寛) feat.IA",
                            "0:03:00 みむかゥわナイストライ / " + ("ぬ" * 70),
                            "0:04:00 アイワナムチュー feat. asmi, すりぃ / MAISONdes",
                            "0:05:00 千本桜 / 黒うさP",
                            "0:06:00 コネクト / Claris",
                            "0:07:00 病名恋ワズライ / Honey Work",
                            "0:08:00 いーあるふぁんくらぶ / みきとP feat.GUMI,鏡音リン",
                            "0:09:00 シャルル / バルーン feat.v flower",
                        ]
                    )
                ]
            )
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [
                ("あくあ色ぱれっと", "湊あくあ"),
                ("踊れオーケストラ", "YASUHIRO(康寛) feat.IA"),
                ("みむかゥわナイストライ", "ぬ" * 16 + " feat.初音ミク"),
                ("アイワナムチュー", "MAISONdes feat.asmi・すりぃ"),
                ("千本桜", "黒うさP feat.初音ミク"),
                ("コネクト", "ClariS"),
                ("病名恋ワズライ", "HoneyWorks feat.GUMI"),
                ("いーあるふぁんくらぶ", "みきとP feat.GUMI・鏡音リン"),
                ("シャルル", "バルーン feat.flower"),
            ],
        )

    def test_vocaloid_setlist_comment_typos_and_producer_only_artists_are_normalized(self):
        completed = _complete_known_synth_artists(
            [
                CommentSong("0:24:13", "キャットフード", "doriko", ""),
                CommentSong("0:36:11", "ビエロ", "KEI", ""),
                CommentSong("0:57:39", "脱法ロック", "Neru", ""),
                CommentSong("1:02:49", "或る化け猫の恋物語", "Nem", ""),
                CommentSong("0:46:51", "ODDS&ENDS", "ryo(supercell)", ""),
                CommentSong("1:11:15", "カダロウデイズ", "じん", ""),
                CommentSong("1:18:19", "夜話ディセイブ", "じん", ""),
                CommentSong("2:14:49", "トエト", "トラボルタ", ""),
                CommentSong("2:18:41", "Fire◎Flower", "absorb", ""),
                CommentSong("0:10:32", "Just Be Friends", "Dixie Flatline", ""),
                CommentSong("0:19:25", "フラジール", "ぬゆり", ""),
                CommentSong("0:26:38", "クイーンオブハート", "奏音69", ""),
                CommentSong("0:49:05", "ウミユリ海底譚", "ナブナ", ""),
                CommentSong("0:59:19", "ド屑", "なきそ", ""),
                CommentSong("1:01:29", "レッド・パージ！！！", "P.I.N.A.", ""),
                CommentSong("1:07:42", "かなしばりに遭ったら", "あばらや", ""),
                CommentSong("1:11:38", "愛して愛して愛して", "きくお", ""),
                CommentSong("1:33:56", "おくすり飲んで寝よう", "もちうつね", ""),
                CommentSong("1:41:45", "きゅうくらりん", "いよわ", ""),
                CommentSong("2:22:46", "劣等上等", "Giga", ""),
                CommentSong("2:26:55", "君はいなせなガール", "石風呂", ""),
            ]
        )

        self.assertEqual([song.title for song in completed[:9]], [
            "キャットフード",
            "ピエロ",
            "脱法ロック",
            "或る化け猫の恋物語",
            "ODDS&ENDS",
            "カゲロウデイズ",
            "夜咄ディセイブ",
            "トエト",
            "Fire◎Flower",
        ])
        self.assertEqual([song.artist for song in completed], [
            "doriko feat.初音ミク",
            "KEI feat.初音ミク",
            "Neru feat.鏡音レン",
            "Nem feat.鏡音レン",
            "ryo(supercell) feat.初音ミク",
            "じん feat.初音ミク",
            "じん feat.IA",
            "トラボルタ feat.巡音ルカ",
            "halyosy feat.鏡音レン",
            "Dixie Flatline feat.巡音ルカ",
            "ぬゆり feat.GUMI",
            "奏音69 feat.巡音ルカ",
            "n-buna feat.初音ミク",
            "なきそ feat.歌愛ユキ",
            "P.I.N.A. feat.鏡音リン・鏡音レン",
            "あばらや feat.歌愛ユキ・ナースロボ＿タイプT",
            "きくお feat.初音ミク",
            "もちうつね feat.初音ミク",
            "いよわ feat.可不",
            "Giga feat.鏡音リン・鏡音レン",
            "石風呂 feat.IA・miki",
        ])

    def test_artist_metadata_only_does_not_count_as_comment_complete(self):
        events = [
            TimelineEvent(1, "Timeline 1", "videoid", "source.mp4", "0:25:13", "0:29:00", "0:25:13", "0:29:00")
        ]
        check = _build_video_precheck(
            "videoid",
            None,
            events,
            [CommentSong("0:25:13", "napori", "原キー", "")],
            "",
            max_time_drift_seconds=120,
        )

        self.assertEqual(check.decision, "needs_title_review")
        self.assertEqual(check.slice_decisions[0].decision, "needs_title_review")
        self.assertEqual(
            check.slice_decisions[0].reason,
            "评论已有歌名但缺歌手/音源；须先联网核对是否存在同名歌曲，未核对前不切 WAV",
        )

    def test_comment_artist_cleanup_removes_notes_and_work_prefix(self):
        songs = _parse_timestamp_songs(
            [
                "\n".join(
                    [
                        "0:10:00 【うろ覚え】革命道中 / アイナ・ジ・エンドさん",
                        "0:20:00 チョット / 『いちご白書』大黒摩季",
                        "0:30:00 me me she / RADWIMPS ft. 初音ミク",
                    ]
                )
            ]
        )
        completed = _complete_known_synth_artists(songs)

        self.assertEqual(
            [(item.title, item.artist) for item in completed],
            [
                ("革命道中", "アイナ・ジ・エンド"),
                ("チョット", "大黒摩季"),
                ("me me she", "RADWIMPS feat.初音ミク"),
            ],
        )

    def test_unspaced_vertical_bar_artist_with_one_chorus_note_is_parsed(self):
        songs = _parse_timestamp_songs(["2:04:16 Hanceforth￤Orangestar(ワンコーラス)"])

        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0].title, "Hanceforth")
        self.assertEqual(songs[0].artist, "Orangestar")

    def test_strips_wrapping_single_quotes_from_title(self):
        songs = _parse_timestamp_songs(["0:01:00 01. 'PPPP' / TAK"])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("PPPP", "TAK")],
        )

    def test_keeps_title_with_only_leading_apostrophe(self):
        songs = _parse_timestamp_songs(["0:01:30 'Til Tuesday / Voices Carry"])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("'Til Tuesday", "Voices Carry")],
        )

    def test_strips_unpaired_leading_double_quote(self):
        songs = _parse_timestamp_songs(['0:02:00 " アルストロメリア / 凛々咲'])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("アルストロメリア", "凛々咲")],
        )

    def test_keeps_paired_double_quoted_title(self):
        songs = _parse_timestamp_songs(['0:02:30 "Alstroemeria" / 凛々咲'])

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [('"Alstroemeria"', "凛々咲")],
        )

    def test_strips_fullwidth_bracket_index_prefix(self):
        songs = _parse_timestamp_songs(["0:03:00 〔10〕 JANE DOE"])

        self.assertEqual(songs[0].title, "JANE DOE")

    def test_strips_trailing_performance_note_paren(self):
        songs = _parse_timestamp_songs(
            [
                "0:04:00 ロビンソン（少し）/スピッツ",
                "0:05:00 瞬き（1番のみ）/back number",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("ロビンソン", "スピッツ"), ("瞬き", "back number")],
        )

    def test_strips_trailing_release_year_paren(self):
        songs = _parse_timestamp_songs(
            [
                "0:06:00 ハルカ (2019) / やなぎなぎ",
                "0:06:30 ハルカ（2019年） / やなぎなぎ",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("ハルカ", "やなぎなぎ"), ("ハルカ", "やなぎなぎ")],
        )

    def test_drops_shime_and_request_noise_lines(self):
        songs = _parse_timestamp_songs(["0:07:00 締め", "0:07:30 1,2曲リクエスト"])

        self.assertEqual(songs, [])

    def test_strips_encore_context_marker_but_keeps_encore_title(self):
        songs = _parse_timestamp_songs(
            [
                "0:08:00 encore カラス / スピッツ",
                "0:08:30 21. アンコール / YOASOBI",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("カラス", "スピッツ"), ("アンコール", "YOASOBI")],
        )

    def test_reply_marker_stripped_but_rei_am_title_kept(self):
        songs = _parse_timestamp_songs(
            [
                "0:09:00 Re: 夜に駆ける / YOASOBI",
                "3:00:00 RE:I AM / Aimer",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [("夜に駆ける", "YOASOBI"), ("RE:I AM", "Aimer")],
        )

    def test_protected_titles_keep_official_symbols(self):
        songs = _parse_timestamp_songs(
            [
                "0:10:00 ハロ/ハワユ",
                "0:10:30 DISH//",
                "0:11:00 ツインテールは20歳まで♡ / ナナヲアカリ",
            ]
        )

        self.assertEqual(
            [(song.title, song.artist) for song in songs],
            [
                ("ハロ/ハワユ", "未記載"),
                ("DISH//", "未記載"),
                ("ツインテールは20歳まで♡", "ナナヲアカリ"),
            ],
        )

    def test_source_out_comment_log_does_not_shift_to_needs_asr(self):
        events = [
            TimelineEvent(1, "Timeline 1", "videoid", "src1.mp4", "0:10:00", "0:13:00", "0:10:00", "0:13:00"),
            TimelineEvent(2, "Timeline 1", "videoid", "src2.mp4", "0:20:00", "0:23:00", "0:20:00", "0:23:00"),
            TimelineEvent(3, "Timeline 1", "videoid", "src3.mp4", "0:30:00", "0:33:00", "0:30:00", "0:33:00"),
        ]
        end_time_comment_source = [
            CommentSong("0:02:00", "こんばんは～", "未記載", "00:02:00 こんばんは～"),
            CommentSong("0:13:00", "Song 1", "Artist 1", "00:10:00～00:13:00 Song 1 / Artist 1"),
            CommentSong("0:23:00", "Song 2", "Artist 2", "00:20:00～00:23:00 Song 2 / Artist 2"),
            CommentSong("0:33:00", "Song 3", "Artist 3", "00:30:00～00:33:00 Song 3 / Artist 3"),
            CommentSong("0:35:00", "音量注意", "未記載", "00:35:00 音量注意"),
        ]
        selected = _select_best_comment_songs([end_time_comment_source], events)

        self.assertEqual([song.title for song in selected], ["Song 1", "Song 2", "Song 3"])

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for idx in range(1, 4):
                (folder / f"V1-{idx:04d}.mp4").write_bytes(b"video")

            check = _build_video_precheck("videoid", folder, events, selected, "", 5)

        self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "use_comment", "use_comment"])
        self.assertEqual(sum(1 for item in check.slice_decisions if item.decision == "needs_asr"), 0)

    def test_time_mismatch_writes_only_affected_slice_to_asr_file_targets(self):
        events = [
            TimelineEvent(1, "Timeline 1", "videoid", "src1.mp4", "0:10:00", "0:13:00", "0:10:00", "0:13:00"),
            TimelineEvent(2, "Timeline 1", "videoid", "src2.mp4", "0:20:00", "0:23:00", "0:20:00", "0:23:00"),
            TimelineEvent(3, "Timeline 1", "videoid", "src3.mp4", "0:30:00", "0:33:00", "0:30:00", "0:33:00"),
        ]
        comments = [
            CommentSong("0:10:00", "Song 1", "Artist 1", ""),
            CommentSong("0:25:00", "Song 2", "Artist 2", ""),
            CommentSong("0:30:00", "Song 3", "Artist 3", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-16][videoid]test"
            folder.mkdir()
            mp4_paths = []
            for idx in range(1, 4):
                path = folder / f"V1-{idx:04d}.mp4"
                path.write_bytes(b"video")
                mp4_paths.append(str(path.resolve()))

            check = _build_video_precheck("videoid", folder, events, comments, "", 5)
            _targets, file_targets, _command = _write_asr_followup_files(root, [check], mode="needs_asr")

            self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "needs_asr", "use_comment"])
            self.assertIsNotNone(file_targets)
            self.assertEqual(file_targets.read_text(encoding="utf-8").splitlines(), [mp4_paths[1]])

    def test_source_out_comments_with_middle_gap_write_only_gap_to_asr_targets(self):
        events = [
            TimelineEvent(1, "Timeline 1", "videoid", "src1.mp4", "0:10:00", "0:13:00", "0:10:00", "0:13:00"),
            TimelineEvent(2, "Timeline 1", "videoid", "src2.mp4", "0:20:00", "0:23:00", "0:20:00", "0:23:00"),
            TimelineEvent(3, "Timeline 1", "videoid", "src3.mp4", "0:30:00", "0:33:00", "0:30:00", "0:33:00"),
        ]
        comments = [
            CommentSong("0:13:00", "Song 1", "Artist 1", ""),
            CommentSong("0:33:00", "Song 3", "Artist 3", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-07-16][videoid]test"
            folder.mkdir()
            mp4_paths = []
            for idx in range(1, 4):
                path = folder / f"V1-{idx:04d}.mp4"
                path.write_bytes(b"video")
                mp4_paths.append(str(path.resolve()))

            check = _build_video_precheck("videoid", folder, events, comments, "", 5)
            _targets, file_targets, _command = _write_asr_followup_files(root, [check], mode="needs_asr")

            self.assertEqual([item.decision for item in check.slice_decisions], ["use_comment", "needs_asr", "use_comment"])
            self.assertIsNotNone(file_targets)
            self.assertEqual(file_targets.read_text(encoding="utf-8").splitlines(), [mp4_paths[1]])

    def test_precheck_prompt_title_shows_group_asr_status(self):
        event = TimelineEvent(1, "Timeline 1", "video000001", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        checks = [
            VideoPrecheck(
                video_id="video000001",
                date="2026-07-06",
                folder_name="folder1",
                expected_count=1,
                local_file_count=1,
                comment_song_count=1,
                missing_artist_count=0,
                decision="comment_ok",
                reasons=[],
                events=[event],
                comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
            ),
            VideoPrecheck(
                video_id="video000002",
                date="2026-07-06",
                folder_name="folder2",
                expected_count=1,
                local_file_count=1,
                comment_song_count=1,
                missing_artist_count=0,
                decision="comment_ok",
                reasons=[],
                events=[event],
                comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = root / "网页搜歌提示词.txt"
            prompt.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")

            text = build_precheck_prompt(
                root,
                [],
                checks,
                part_number=1,
                total_parts=2,
                asr_prompt_files_by_video_id={
                    "video000001": [str(prompt)],
                    "video000002": [
                        f"{ASR_PROMPT_STATUS_PREFIX}ASR 未完成：已回填/完成 1~25/29；将从 26 开始继续。"
                    ],
                },
            )

            self.assertTrue(text.startswith("# 网页版 GPT 评论区预检大搜歌提示词 第 1/2 组【ASR未完成 1/2】"))

            complete_text = build_precheck_prompt(
                root,
                [],
                checks,
                part_number=2,
                total_parts=2,
                asr_prompt_files_by_video_id={
                    "video000001": [str(prompt)],
                    "video000002": [str(prompt)],
                },
            )

            self.assertTrue(complete_text.startswith("# 网页版 GPT 评论区预检大搜歌提示词 第 2/2 组【ASR完成 2/2】"))

    def test_precheck_prompt_embeds_completed_asr_prompts_when_provided(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = root / "网页搜歌提示词_第01组.txt"
            prompt.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")
            text = build_precheck_prompt(
                root,
                [],
                [
                    VideoPrecheck(
                        video_id="abc123DEF45",
                        date="2026-06-29",
                        folder_name="folder",
                        expected_count=1,
                        local_file_count=1,
                        comment_song_count=1,
                        missing_artist_count=0,
                        decision="comment_ok",
                        reasons=[],
                        events=[event],
                        comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
                    )
                ],
                asr_prompt_files_by_video_id={"abc123DEF45": [str(prompt)]},
            )

            self.assertIn("### 本地 ASR 提示（随运行增量写入）", text)
            self.assertIn("#### ASR prompt 01: 网页搜歌提示词_第01组.txt", text)
            self.assertIn("[openai_whisper.medium] 歌詞", text)

    def test_precheck_prompt_omits_asr_section_when_not_requested(self):
        text = build_precheck_prompt(Path("E:/clip/test"), [], [])

        self.assertNotIn("### 本地 ASR 提示（随运行增量写入）", text)

    def test_writes_precheck_prompt_in_video_chunks(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        checks = [
            VideoPrecheck(
                video_id=f"video{i:02d}ABCDE",
                date="2026-06-29",
                folder_name=f"folder{i}",
                expected_count=1,
                local_file_count=1,
                comment_song_count=1,
                missing_artist_count=0,
                decision="comment_ok",
                reasons=[],
                events=[event],
                comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
            )
            for i in range(4)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs = _write_precheck_prompts(root, [], checks, root / "网页版GPT评论预检大提示词.md", videos_per_prompt=3)

            self.assertEqual([path.name for path in outputs], ["网页版GPT评论预检大提示词_第01组.md", "网页版GPT评论预检大提示词_第02组.md"])
            self.assertIn("第 1/2 组", outputs[0].read_text(encoding="utf-8"))
            self.assertIn("第 2/2 组", outputs[1].read_text(encoding="utf-8"))

    def test_incomplete_precheck_prompt_uses_filename_prefix(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        check = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-06-29",
            folder_name="folder",
            expected_count=1,
            local_file_count=1,
            comment_song_count=1,
            missing_artist_count=0,
            decision="comment_ok",
            reasons=[],
            events=[event],
            comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal = root / "网页版GPT评论预检大提示词.md"
            normal.write_text("stale normal\n", encoding="utf-8")

            outputs = _write_precheck_prompts(
                root,
                [],
                [check],
                normal,
                asr_prompt_files_by_video_id={
                    "abc123DEF45": [
                        f"{ASR_PROMPT_STATUS_PREFIX}ASR 未完成：已回填已有 SRT 1~25/29；将从 26 开始继续。"
                    ]
                },
            )

            self.assertEqual([path.name for path in outputs], ["未完成-网页版GPT评论预检大提示词.md"])
            self.assertTrue(outputs[0].exists())
            self.assertFalse(normal.exists())

    def test_needs_asr_precheck_without_prompt_state_uses_incomplete_prefix(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        check = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-06-29",
            folder_name="folder",
            expected_count=1,
            local_file_count=1,
            comment_song_count=0,
            missing_artist_count=0,
            decision="needs_asr",
            reasons=[],
            events=[event],
            comment_songs=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal = root / "precheck.md"

            outputs = _write_precheck_prompts(root, [], [check], normal)

            self.assertEqual(outputs[0].name, f"{INCOMPLETE_PRECHECK_PREFIX}{normal.name}")
            self.assertIn("ASR", outputs[0].read_text(encoding="utf-8").splitlines()[0])

    def test_failed_asr_prompt_keeps_incomplete_filename_prefix(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        check = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-06-29",
            folder_name="folder",
            expected_count=1,
            local_file_count=1,
            comment_song_count=1,
            missing_artist_count=0,
            decision="comment_ok",
            reasons=[],
            events=[event],
            comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = root / "网页搜歌提示词.txt"
            prompt.write_text(
                "文件: sample.mp4\n转写文本:\n[fallback.失败] 转写失败：请结合截图/OCR证据或单独重跑该文件。\n",
                encoding="utf-8",
            )
            outputs = _write_precheck_prompts(
                root,
                [],
                [check],
                root / "网页版GPT评论预检大提示词.md",
                asr_prompt_files_by_video_id={"abc123DEF45": [str(prompt)]},
            )

            self.assertEqual([path.name for path in outputs], ["未完成-网页版GPT评论预检大提示词.md"])
            self.assertIn("ASR未完成", outputs[0].read_text(encoding="utf-8").splitlines()[0])

    def test_completed_precheck_prompt_removes_incomplete_filename_prefix(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        check = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-06-29",
            folder_name="folder",
            expected_count=1,
            local_file_count=1,
            comment_song_count=1,
            missing_artist_count=0,
            decision="comment_ok",
            reasons=[],
            events=[event],
            comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal = root / "网页版GPT评论预检大提示词.md"
            incomplete = root / "未完成-网页版GPT评论预检大提示词.md"
            incomplete.write_text("stale incomplete\n", encoding="utf-8")
            prompt = root / "网页搜歌提示词.txt"
            prompt.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")

            outputs = _write_precheck_prompts(
                root,
                [],
                [check],
                incomplete,
                asr_prompt_files_by_video_id={"abc123DEF45": [str(prompt)]},
            )

            self.assertEqual([path.name for path in outputs], ["网页版GPT评论预检大提示词.md"])
            self.assertTrue(normal.exists())
            self.assertFalse(incomplete.exists())

    def test_balanced_precheck_groups_by_song_count_without_splitting_video(self):
        checks = [
            VideoPrecheck(
                video_id=f"video{i:02d}ABCDE",
                date="2026-06-29",
                folder_name=f"folder{i}",
                expected_count=count,
                local_file_count=count,
                comment_song_count=count,
                missing_artist_count=0,
                decision="comment_ok",
                reasons=[],
                events=[TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")],
                comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
            )
            for i, count in enumerate([35, 27, 45, 36, 4, 14, 8], 1)
        ]

        groups = _balanced_precheck_groups(checks, 3)
        group_counts = [sum(item.expected_count for item in group) for group in groups]

        self.assertEqual(len(groups), 3)
        self.assertTrue(all(len(group) <= 3 for group in groups))
        self.assertEqual(
            sorted(item.video_id for group in groups for item in group),
            sorted(item.video_id for item in checks),
        )
        self.assertLess(max(group_counts) - min(group_counts), 15)

    def test_writes_precheck_prompt_filters_empty_shell_videos(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        valid = VideoPrecheck(
            video_id="abc123DEF45",
            date="2026-06-29",
            folder_name="valid",
            expected_count=1,
            local_file_count=1,
            comment_song_count=1,
            missing_artist_count=0,
            decision="comment_ok",
            reasons=[],
            events=[event],
            comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
        )
        empty_shell = VideoPrecheck(
            video_id="emptyABCDE1",
            date="2026-06-29",
            folder_name="empty",
            expected_count=0,
            local_file_count=20,
            comment_song_count=0,
            missing_artist_count=0,
            decision="needs_asr",
            reasons=["未抓到可用评论区时间戳歌单", "ALE/EDL 未匹配到该视频切片"],
            events=[],
            comment_songs=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs = _write_precheck_prompts(root, [], [valid, empty_shell], root / "网页版GPT评论预检大提示词.md", videos_per_prompt=1)

            self.assertEqual([path.name for path in outputs], ["网页版GPT评论预检大提示词.md"])
            text = outputs[0].read_text(encoding="utf-8")
            self.assertIn("abc123DEF45", text)
            self.assertNotIn("emptyABCDE1", text)

    def test_writes_precheck_prompt_rejects_all_empty_shell_videos(self):
        empty_shell = VideoPrecheck(
            video_id="emptyABCDE1",
            date="2026-06-29",
            folder_name="empty",
            expected_count=0,
            local_file_count=20,
            comment_song_count=0,
            missing_artist_count=0,
            decision="needs_asr",
            reasons=["未抓到可用评论区时间戳歌单", "ALE/EDL 未匹配到该视频切片"],
            events=[],
            comment_songs=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "缺少 EDL/ALE 对齐、评论候选和已完成 ASR"):
                _write_precheck_prompts(root, [], [empty_shell], root / "网页版GPT评论预检大提示词.md")

    def test_builds_comment_songlist_mini_without_end_time_index(self):
        event = TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53")
        text = build_comment_songlist_mini(
            Path("E:/clip/test"),
            [
                VideoPrecheck(
                    video_id="abc123DEF45",
                    date="2026-06-29",
                    folder_name="[2026-06-29][abc123DEF45] folder",
                    expected_count=1,
                    local_file_count=1,
                    comment_song_count=1,
                    missing_artist_count=0,
                    decision="comment_ok",
                    reasons=[],
                    events=[event],
                    comment_songs=[CommentSong("0:08:53", "Song", "Artist", "")],
                )
            ],
        )

        self.assertTrue(text.startswith("文件名：歌单_[2026-06-29][abc123DEF45]_VTuber.md"))
        self.assertIn("文件名：歌单_[2026-06-29][abc123DEF45]_VTuber.md", text)
        self.assertIn("01. Song - Artist", text)
        self.assertIn("0:08:53 01. Song / Artist", text)
        self.assertNotIn("0:08:53 ~", text)
        self.assertIn("评论候选数量完整；无需 ASR", text)
        self.assertNotIn("仍需 ASR", text)

    def test_comment_songlist_mini_uses_edl_aligned_slice_decisions(self):
        events = [
            TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53"),
            TimelineEvent(2, "Timeline 1", "abc123DEF45", "src.mp4", "0:01:00", "0:02:00", "0:10:00", "0:11:00"),
            TimelineEvent(3, "Timeline 1", "abc123DEF45", "src.mp4", "0:02:00", "0:03:00", "0:12:00", "0:13:00"),
        ]
        text = build_comment_songlist_mini(
            Path("E:/clip/test"),
            [
                VideoPrecheck(
                    video_id="abc123DEF45",
                    date="2026-06-29",
                    folder_name="[2026-06-29][abc123DEF45] folder",
                    expected_count=3,
                    local_file_count=2,
                    comment_song_count=2,
                    missing_artist_count=0,
                    decision="needs_asr",
                    reasons=["评论候选缺口 1 首"],
                    events=events,
                    comment_songs=[
                        CommentSong("0:08:53", "Raw Song 1", "Raw Artist 1", ""),
                        CommentSong("0:10:00", "Raw Song 2", "Raw Artist 2", ""),
                    ],
                    slice_decisions=[
                        SliceDecision(1, "0:08:53", "0:09:53", "V1-0001.mp4", "0:08:53 Raw Song 1 / Raw Artist 1", "Song 1", "Artist 1", "use_comment", "评论候选匹配"),
                        SliceDecision(2, "0:10:00", "0:11:00", "V1-0002.mp4", "0:10:00 Raw Song 2 / Raw Artist 2", "Song 2", "Artist 2", "use_comment", "评论候选匹配"),
                        SliceDecision(3, "0:12:00", "0:13:00", "", "", "", "", "needs_asr", "未匹配到时间接近的评论候选"),
                    ],
                )
            ],
        )

        self.assertIn("01. Song 1 - Artist 1", text)
        self.assertIn("02. Song 2 - Artist 2", text)
        self.assertIn("03. 未确定 - 未記載", text)
        self.assertIn("0:12:00 03. 未确定 / 未記載", text)

    def test_missing_artist_keeps_full_edl_rows_and_targets_only_that_slice(self):
        events = [
            TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53"),
            TimelineEvent(2, "Timeline 1", "abc123DEF45", "src.mp4", "0:01:00", "0:02:00", "0:10:00", "0:11:00"),
            TimelineEvent(3, "Timeline 1", "abc123DEF45", "src.mp4", "0:02:00", "0:03:00", "0:12:00", "0:13:00"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            mp4_paths = []
            for idx in range(1, 4):
                mp4 = folder / f"V1-{idx:04d}.mp4"
                mp4.write_bytes(b"video")
                mp4_paths.append(str(mp4))
            check = VideoPrecheck(
                video_id="abc123DEF45",
                date="2026-06-29",
                folder_name=folder.name,
                folder_path=folder,
                expected_count=3,
                local_file_count=3,
                comment_song_count=3,
                missing_artist_count=1,
                decision="needs_asr",
                reasons=["评论候选缺歌手 1 首"],
                events=events,
                comment_songs=[
                    CommentSong("0:08:53", "Song 1", "Artist 1", ""),
                    CommentSong("0:10:00", "Song 2", "未記載", ""),
                    CommentSong("0:12:00", "Song 3", "Artist 3", ""),
                ],
                slice_decisions=[
                    SliceDecision(1, "0:08:53", "0:09:53", mp4_paths[0], "0:08:53 Song 1 / Artist 1", "Song 1", "Artist 1", "use_comment", "评论候选匹配"),
                    SliceDecision(2, "0:10:00", "0:11:00", mp4_paths[1], "0:10:00 Song 2 / 未記載", "Song 2", "未記載", "needs_asr", "评论候选缺歌手"),
                    SliceDecision(3, "0:12:00", "0:13:00", mp4_paths[2], "0:12:00 Song 3 / Artist 3", "Song 3", "Artist 3", "use_comment", "评论候选匹配"),
                ],
            )

            text = build_comment_songlist_mini(root, [check])
            _, file_targets, command = _write_asr_followup_files(root, [check], mode="needs_asr")

            self.assertIn("01. Song 1 - Artist 1", text)
            self.assertIn("02. Song 2 - 未記載", text)
            self.assertIn("03. Song 3 - Artist 3", text)
            self.assertIn("0:10:00 02. Song 2 / 未記載", text)
            target_text = file_targets.read_text(encoding="utf-8") if file_targets else ""
            self.assertNotIn("V1-0001.mp4", target_text)
            self.assertIn("V1-0002.mp4", target_text)
            self.assertNotIn("V1-0003.mp4", target_text)
            command_text = command.read_text(encoding="utf-8") if command else ""
            self.assertIn("transcribe-files-compare", command_text)
            self.assertIn("ASR需要转写_切片targets.txt", command_text)
            self.assertIn("--models whisper_transformers:ja_760m", command_text)
            self.assertIn("--primary-model whisper_transformers.ja_760m", command_text)
            self.assertNotIn("batch-transcribe-compare", command_text)
            self.assertNotIn("ASR需要转写_文件夹targets.txt", command_text)

    def test_asr_followup_files_are_removed_when_no_current_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ["ASR需要转写_文件夹targets.txt", "ASR需要转写_切片targets.txt", "下一步_本地ASR命令.txt"]:
                (root / name).write_text("stale\n", encoding="utf-8")
            check = VideoPrecheck(
                video_id="abc123DEF45",
                date="2026-06-29",
                folder_name="[2026-06-29][abc123DEF45] folder",
                expected_count=1,
                local_file_count=0,
                comment_song_count=0,
                missing_artist_count=0,
                decision="needs_asr",
                reasons=[],
                events=[],
                comment_songs=[],
                slice_decisions=[
                    SliceDecision(1, "0:08:53", "0:09:53", "", "", "", "", "needs_asr", "未匹配到时间接近的评论候选", event_number=1)
                ],
            )

            targets, file_targets, command = _write_asr_followup_files(root, [check], mode="needs_asr")

            self.assertIsNone(targets)
            self.assertIsNone(file_targets)
            self.assertIsNone(command)
            self.assertFalse((root / "ASR需要转写_文件夹targets.txt").exists())
            self.assertFalse((root / "ASR需要转写_切片targets.txt").exists())
            self.assertFalse((root / "下一步_本地ASR命令.txt").exists())

    def test_comment_songlist_mini_ignores_extra_raw_comments_when_edl_aligned(self):
        events = [
            TimelineEvent(1, "Timeline 1", "abc123DEF45", "src.mp4", "0:00:00", "0:01:00", "0:08:53", "0:09:53"),
            TimelineEvent(2, "Timeline 1", "abc123DEF45", "src.mp4", "0:01:00", "0:02:00", "0:10:00", "0:11:00"),
        ]
        text = build_comment_songlist_mini(
            Path("E:/clip/test"),
            [
                VideoPrecheck(
                    video_id="abc123DEF45",
                    date="2026-06-29",
                    folder_name="[2026-06-29][abc123DEF45] folder",
                    expected_count=2,
                    local_file_count=2,
                    comment_song_count=3,
                    missing_artist_count=0,
                    decision="comment_ok",
                    reasons=[],
                    events=events,
                    comment_songs=[
                        CommentSong("0:08:53", "Raw Song 1", "Raw Artist 1", ""),
                        CommentSong("0:10:00", "Raw Song 2", "Raw Artist 2", ""),
                        CommentSong("0:12:00", "Extra Raw Song", "Extra Raw Artist", ""),
                    ],
                    slice_decisions=[
                        SliceDecision(1, "0:08:53", "0:09:53", "V1-0001.mp4", "0:08:53 Raw Song 1 / Raw Artist 1", "Song 1", "Artist 1", "use_comment", "评论候选匹配"),
                        SliceDecision(2, "0:10:00", "0:11:00", "V1-0002.mp4", "0:10:00 Raw Song 2 / Raw Artist 2", "Song 2", "Artist 2", "use_comment", "评论候选匹配"),
                    ],
                )
            ],
        )

        self.assertIn("01. Song 1 - Artist 1", text)
        self.assertIn("02. Song 2 - Artist 2", text)
        self.assertNotIn("Extra Raw Song", text)

    def test_prepare_uses_yt_dlp_info_json_comments_before_network_fetch(self):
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
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            json_dir = root / "yt-dlp-json"
            json_dir.mkdir()
            info_json = json_dir / "abc123DEF45.info.json"
            info_json.write_text(
                json.dumps(
                    {
                        "comments": [
                            {
                                "text": "\n".join(
                                    [
                                        "0:08:53 JSON Song One / JSON Artist One",
                                        "0:10:00 JSON Song Two / JSON Artist Two",
                                    ]
                                )
                            },
                            {"content": "0:30:00 Extra JSON Song / Extra JSON Artist"},
                        ],
                        "description": "0:40:00 Description Song / Description Artist",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources",
                side_effect=AssertionError("network fetch should not run"),
            ):
                result = prepare_comment_timestamp_prompt(
                    root,
                    comment_json_dir=json_dir,
                    fetch_comments=False,
                )

        item = result["items"][0]
        self.assertEqual(item["comment_json_path"], str(info_json.resolve()))
        self.assertEqual(item["decision"], "comment_candidate_complete")
        self.assertEqual(result["comment_candidate_complete_count"], 1)
        self.assertEqual(result["needs_asr_count"], 0)
        self.assertEqual(item["local_file_count"], 1)
        self.assertEqual(item["comment_song_count"], 2)
        self.assertEqual([decision["decision"] for decision in item["slice_decisions"]], ["use_comment", "use_comment"])
        self.assertEqual([decision["song"] for decision in item["slice_decisions"]], ["JSON Song One", "JSON Song Two"])

    def test_writes_missing_comment_json_cache_and_reuses_it(self):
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
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            (folder / "V1-0002.mp4").write_bytes(b"video")
            json_dir = root / "youtube_comment_raw"
            raw_info = {
                "comments": [
                    {"text": "0:08:53 Cached Song One / Cached Artist One\n0:10:00 Cached Song Two / Cached Artist Two"},
                ],
                "description": "",
            }

            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                return_value=(
                    [
                        [
                            CommentSong("0:08:53", "Cached Song One", "Cached Artist One", ""),
                            CommentSong("0:10:00", "Cached Song Two", "Cached Artist Two", ""),
                        ]
                    ],
                    raw_info,
                ),
            ) as fetch_mock:
                first = prepare_comment_timestamp_prompt(root, comment_json_dir=json_dir)

            info_json = json_dir / "abc123DEF45.info.json"
            self.assertTrue(info_json.is_file())
            self.assertEqual(fetch_mock.call_count, 1)
            self.assertEqual(first["items"][0]["comment_json_path"], str(info_json.resolve()))
            self.assertEqual(
                [decision["song"] for decision in first["items"][0]["slice_decisions"]],
                ["Cached Song One", "Cached Song Two"],
            )

            with mock.patch(
                "app.songfind.comment_precheck.fetch_youtube_timestamp_song_sources_with_raw",
                side_effect=AssertionError("network fetch should not run when cache exists"),
            ):
                second = prepare_comment_timestamp_prompt(root, comment_json_dir=json_dir)

            self.assertEqual(second["items"][0]["comment_json_path"], str(info_json.resolve()))
            self.assertEqual(
                [decision["song"] for decision in second["items"][0]["slice_decisions"]],
                ["Cached Song One", "Cached Song Two"],
            )

    def test_writes_raw_vs_parser_audit_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tSource File Path\tTracks\nData\n[2026-06-29][abc123DEF45]source.mp4\tG:\\VTUBER\\source.mp4\tV1\n",
                encoding="utf-8",
            )
            folder = root / "[2026-06-29][abc123DEF45] folder"
            folder.mkdir()
            (folder / "V1-0001.mp4").write_bytes(b"video")
            json_dir = root / "youtube_comment_raw"
            json_dir.mkdir()
            info_json = json_dir / "abc123DEF45.info.json"
            raw_comment = "0:08:53 Audit Song / Audit Artist"
            info_json.write_text(
                json.dumps(
                    {
                        "comments": [{"text": raw_comment}],
                        "description": "0:30:00 Description Candidate / Description Artist",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            audit_dir = root / "comment_audit"

            result = prepare_comment_timestamp_prompt(
                root,
                comment_json_dir=json_dir,
                comment_audit_dir=audit_dir,
                asr_targets="none",
            )

            audit = result["comment_audit"]
            manifest_path = Path(audit["manifest"])
            markdown_path = Path(audit["markdown"])
            self.assertTrue(manifest_path.is_file())
            self.assertTrue(markdown_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["item_count"], 1)
            item_path = Path(manifest["items"][0]["audit_json"])
            item = json.loads(item_path.read_text(encoding="utf-8"))
            self.assertEqual(item["schema_version"], 1)
            self.assertEqual(item["comment_raw_json"], str(info_json.resolve()))
            self.assertEqual(len(item["comment_raw_sha256"]), 64)
            self.assertEqual(item["raw_texts"][0]["raw_text"], raw_comment)
            self.assertEqual(
                item["raw_texts"][0]["code_parser_output"][0]["title"],
                "Audit Song",
            )
            self.assertEqual(item["edl_ale_events"][0]["event_number"], 1)
            self.assertEqual(item["edl_ale_events"][0]["source_file_path"], r"G:\VTUBER\source.mp4")
            self.assertEqual(item["code_slice_decisions"][0]["decision"], "use_comment")
            markdown = markdown_path.read_text(encoding="utf-8")
            self.assertIn(raw_comment, markdown)
            self.assertIn("Audit Song / Audit Artist", markdown)

    def test_http_get_retries_after_429(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b"OK"

        req = urllib.request.Request("https://example.test")
        error = urllib.error.HTTPError(
            req.full_url,
            429,
            "Too Many Requests",
            {"Retry-After": "0"},
            None,
        )
        with (
            mock.patch("app.songfind.comment_precheck.urllib.request.urlopen", side_effect=[error, Response()]) as urlopen,
            mock.patch("app.songfind.comment_precheck.time.sleep") as sleep,
        ):
            text = _http_get(req.full_url)

        self.assertEqual(text, "OK")
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(0.0)

    def test_event_override_completes_only_targeted_needs_asr_row(self):
        decisions = [
            SliceDecision(
                index=1,
                source_in="0:10:00",
                source_out="0:13:00",
                local_file_path="one.mp4",
                matched_comment="",
                song="",
                artist="",
                decision="needs_asr",
                reason="missing",
                event_number=17,
            ),
            SliceDecision(
                index=2,
                source_in="0:20:00",
                source_out="0:23:00",
                local_file_path="two.mp4",
                matched_comment="",
                song="",
                artist="",
                decision="needs_asr",
                reason="missing",
                event_number=18,
            ),
        ]

        updated = _apply_comment_event_overrides(
            "videoid",
            decisions,
            {
                18: CommentEventOverride(
                    "rain stops, good-bye",
                    "におP feat.初音ミク",
                    "ASR 歌词与作者页面交叉核验：https://example.com/song",
                )
            },
        )

        self.assertEqual(updated[0], decisions[0])
        self.assertEqual(updated[1].decision, "verified_source")
        self.assertEqual(updated[1].song, "rain stops, good-bye")
        self.assertEqual(updated[1].artist, "におP feat.初音ミク")
        self.assertIn("ASR 歌词", updated[1].reason)

    def test_event_override_rejects_missing_event_and_corrects_comment(self):
        complete = SliceDecision(
            index=1,
            source_in="0:10:00",
            source_out="0:13:00",
            local_file_path="one.mp4",
            matched_comment="0:10:00 Existing / Artist",
            song="Existing",
            artist="Artist",
            decision="use_comment",
            reason="complete",
            event_number=1,
        )
        override = CommentEventOverride(
            "Replacement",
            "Other Artist",
            "https://example.com/replacement",
        )

        with self.assertRaisesRegex(ValueError, "matched 0 EDL rows"):
            _apply_comment_event_overrides("videoid", [complete], {2: override})
        corrected = _apply_comment_event_overrides("videoid", [complete], {1: override})
        self.assertEqual(corrected[0].decision, "verified_source")
        self.assertEqual(corrected[0].song, "Replacement")

    def test_event_override_loader_rejects_incomplete_artist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "comment_event_overrides.json").write_text(
                json.dumps(
                    {
                        "videoid": {
                            "18": {
                                "title": "rain stops, good-bye",
                                "artist": "",
                                "evidence": "https://example.com/song",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "complete title and artist"):
                _load_comment_event_overrides(root)

    def test_event_override_loader_allows_identity_without_source_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "comment_event_overrides.json").write_text(
                json.dumps(
                    {
                        "videoid": {
                            "18": {
                                "title": "rain stops, good-bye",
                                "artist": "におP feat.初音ミク",
                                "evidence": "",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            loaded = _load_comment_event_overrides(root)

        self.assertEqual(loaded["videoid"][18].title, "rain stops, good-bye")
        self.assertEqual(loaded["videoid"][18].artist, "におP feat.初音ミク")
        self.assertEqual(loaded["videoid"][18].evidence, "")

    def test_title_review_unique_result_skips_asr_and_adds_verified_artist(self):
        pending = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Song / 未記載",
            "Song",
            "未記載",
            "needs_asr",
            "评论候选缺歌手",
            event_number=7,
            reason_code="missing_artist_review",
        )
        review = CommentTitleReview(
            ambiguous=False,
            title="Corrected Song",
            artist="Official Artist",
            evidence="https://example.com/official-song",
        )

        updated = _apply_comment_title_reviews("abc123DEF45", [pending], {7: review})

        self.assertEqual(updated[0].decision, "verified_source")
        self.assertEqual(updated[0].song, "Corrected Song")
        self.assertEqual(updated[0].artist, "Official Artist")
        self.assertEqual(updated[0].reason_code, "unique_title_artist_verified")

    def test_title_review_ambiguous_result_requires_asr(self):
        pending = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Song / 未記載",
            "Song",
            "未記載",
            "needs_asr",
            "评论候选缺歌手",
            event_number=7,
            reason_code="missing_artist_review",
        )
        review = CommentTitleReview(
            ambiguous=True,
            same_title_matches=(
                ("Artist A", "https://example.com/a"),
                ("Artist B", "https://example.com/b"),
            ),
        )

        updated = _apply_comment_title_reviews("abc123DEF45", [pending], {7: review})

        self.assertEqual(updated[0].decision, "needs_asr")
        self.assertEqual(
            updated[0].reason_code,
            "missing_artist_same_title_ambiguous",
        )

    def test_title_review_without_independent_source_can_queue_targeted_asr(self):
        pending = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Unknown Song / 未記載",
            "Unknown Song",
            "未記載",
            "needs_title_review",
            "评论缺歌手",
            event_number=7,
            reason_code="missing_artist_review",
        )
        review = CommentTitleReview(
            ambiguous=False,
            needs_asr=True,
            title="Unknown Song",
            evidence="未找到足够的独立来源",
        )

        updated = _apply_comment_title_reviews("abc123DEF45", [pending], {7: review})

        self.assertEqual(updated[0].decision, "needs_asr")
        self.assertEqual(updated[0].reason_code, "missing_artist_review_needs_asr")
        self.assertIn("独立来源仍不足", updated[0].reason)

    def test_title_review_loader_accepts_unresolved_targeted_asr_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "comment_title_reviews.json").write_text(
                json.dumps(
                    {
                        "abc123DEF45": {
                            "7": {
                                "ambiguous": False,
                                "needs_asr": True,
                                "title": "Unknown Song",
                                "artist": "",
                                "evidence": "未找到足够的独立来源",
                                "same_title_matches": [],
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            loaded = _load_comment_title_reviews(root)

        self.assertTrue(loaded["abc123DEF45"][7].needs_asr)

    def test_stale_title_review_is_ignored_after_parser_fills_artist(self):
        complete = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Song / Artist",
            "Song",
            "Artist",
            "use_comment",
            "评论候选",
            event_number=7,
        )
        old_review = CommentTitleReview(
            ambiguous=False,
            title="Song",
            artist="Artist",
            evidence="https://example.com/song",
        )

        self.assertEqual(
            _apply_comment_title_reviews(
                "abc123DEF45",
                [complete],
                {7: old_review},
            ),
            [complete],
        )

    def test_title_review_for_unknown_event_still_fails(self):
        complete = SliceDecision(
            1,
            "0:10:00",
            "0:14:00",
            "",
            "0:10:00 Song / Artist",
            "Song",
            "Artist",
            "use_comment",
            "评论候选",
            event_number=7,
        )
        old_review = CommentTitleReview(
            ambiguous=False,
            title="Song",
            artist="Artist",
            evidence="https://example.com/song",
        )

        with self.assertRaisesRegex(ValueError, "unknown EDL events"):
            _apply_comment_title_reviews(
                "abc123DEF45",
                [complete],
                {8: old_review},
            )

    def test_title_review_loader_rejects_unsupported_ambiguity_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "comment_title_reviews.json").write_text(
                json.dumps(
                    {
                        "abc123DEF45": {
                            "7": {
                                "ambiguous": True,
                                "same_title_matches": [
                                    {
                                        "artist": "Only Artist",
                                        "url": "https://example.com/only",
                                    }
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "at least two distinct"):
                _load_comment_title_reviews(root)

    def test_title_review_loader_requires_verified_title_for_unique_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "comment_title_reviews.json").write_text(
                json.dumps(
                    {
                        "abc123DEF45": {
                            "7": {
                                "ambiguous": False,
                                "artist": "Official Artist",
                                "evidence": "https://example.com/official",
                                "same_title_matches": [],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "requires the verified title"):
                _load_comment_title_reviews(root)

    def test_strict_precheck_fails_on_missing_local_slice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tTracks\nData\n[2026-06-29][abc123DEF45]source.mp4\tV1\n",
                encoding="utf-8",
            )
            (root / "[2026-06-29][abc123DEF45] folder").mkdir()

            with self.assertRaisesRegex(ValueError, "本地视频切片为 0"):
                prepare_comment_timestamp_prompt(root, fetch_comments=False, strict=True)

    def test_audio_folder_override_counts_external_wav_for_strict_precheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Timeline 1.edl").write_text(
                "001  AX       V     C        00:08:53:00 00:09:53:00 00:00:00:00 00:01:00:00\n",
                encoding="utf-8",
            )
            (root / "Timeline 1.ale").write_text(
                "Column\nName\tTracks\nData\n[2026-06-29][abc123DEF45]source.mp4\tV1\n",
                encoding="utf-8",
            )
            # The rendered folder is empty/partial, while audio-first has a
            # complete external WAV folder that must be used for the gate.
            (root / "[2026-06-29][abc123DEF45] folder").mkdir()
            audio_folder = root / "_asr_work" / "[2026-06-29][abc123DEF45] audio"
            audio_folder.mkdir(parents=True)
            (audio_folder / "V1-0001_abc123DEF45.wav").write_bytes(b"wav")

            result = prepare_comment_timestamp_prompt(
                root,
                fetch_comments=False,
                strict=True,
                local_folders_by_video_id={"abc123DEF45": audio_folder},
            )

        item = result["items"][0]
        self.assertEqual(item["local_file_count"], 1)
        self.assertEqual(item["folder_name"], audio_folder.name)
        self.assertTrue(item["slice_decisions"][0]["local_file_path"].endswith(".wav"))





class TimestampOnlyShortRangeTests(unittest.TestCase):
    """短区间(无小时 M:SS～M:SS)单独成行时，应与下一行 └歌名/歌手 合并。"""

    def test_short_range_merges_with_next_song_line(self):
        rows = _parse_timestamp_songs([
            "Set List\r\n"
            "3:14オープニング！？\r\n"
            "3:53～8:37 \r\n"
            "└ 未来への咆哮／JAM Project\r\n"
            "15:40～19:39 \r\n"
            "└ 劣等上等／Giga\r\n"
            "1:01:33～1:05:43 \r\n"
            "└Walking with you／Novelbright\r\n"
        ])
        items = [(str(r.time), r.title, r.artist) for r in rows]
        self.assertIn(("0:03:53", "未来への咆哮", "JAM Project"), items)
        self.assertIn(("0:15:40", "劣等上等", "Giga"), items)
        self.assertIn(("1:01:33", "Walking with you", "Novelbright"), items)


if __name__ == "__main__":
    unittest.main()


class MedleySetlistInheritanceTests(unittest.TestCase):
    """セトリ表格中「毎区間の先頭だけにタイムスタンプ」の行を落とさない。

    BV1?? 100曲耐久: 01.-05. のうち 01. だけ 0:09:11 を持ち、02.-05. は
    タイムスタンプ列が空の medley 連唱。従来パーサはこれらを捨てて
    100曲→22曲に欠落していた（2026-09-27 実障害）。
    """

    def test_medley_rows_inherit_previous_segment_timestamp(self):
        rows = _parse_timestamp_songs([
            "セトリ(1/2)\r\n"
            "\t0:02:41\tこんつきー\r\n"
            "01.\t0:09:11\tヒバナ/DECO*27\r\n"
            "02.\t\t天ノ弱/164\r\n"
            "03.\t\tDec./Kanaria\r\n"
            "04.\t\tセツナトリップ/Last Note.\r\n"
            "05.\t\tエイリアンエイリアン/ナユタン星人\r\n"
            "06.\t0:37:24\t脳漿炸裂ガール/れるりり\r\n"
            "07.\t\tゆるふわ樹海ガール/石風呂\r\n"
        ])
        items = [(str(r.time), r.title, r.artist) for r in rows]
        self.assertIn(("0:09:11", "ヒバナ", "DECO*27"), items)
        # medley 行は直前の確定条目の時刻を継承
        self.assertIn(("0:09:11", "天ノ弱", "164"), items)
        self.assertIn(("0:09:11", "Dec.", "Kanaria"), items)
        self.assertIn(("0:09:11", "エイリアンエイリアン", "ナユタン星人"), items)
        self.assertIn(("0:37:24", "脳漿炸裂ガール", "れるりり"), items)
        self.assertIn(("0:37:24", "ゆるふわ樹海ガール", "石風呂"), items)

    def test_first_segment_after_single_anchor_is_inherited(self):
        # 各コメントの先頭区間（確定条目が 1 つだけの時点）も継承対象
        rows = _parse_timestamp_songs([
            "セトリ(2/2)\r\n"
            "51.\t4:59:55\tストリーミングハート/DECO*27\r\n"
            "52.\t\t妄想スケッチ/40mP\r\n"
            "53.\t\t今好きになる。/HoneyWorks\r\n"
        ])
        items = [(str(r.time), r.title, r.artist) for r in rows]
        self.assertEqual(len(items), 3)
        self.assertIn(("4:59:55", "妄想スケッチ", "40mP"), items)
        self.assertIn(("4:59:55", "今好きになる。", "HoneyWorks"), items)

    def test_chat_before_first_anchor_is_not_absorbed(self):
        # タイムスタンプ確定条目が無いコメントは継承しない（雑談吸収防止）
        rows = _parse_timestamp_songs([
            "100曲完走おめでとう！/最高だった\r\n"
            "02.\t\t天ノ弱/164\r\n"
        ])
        self.assertEqual(rows, [])

    def test_wrapped_bare_title_in_setlist_is_unquoted(self):
        # 7a4407b 対応: 「歌名」形式の裸歌名は包装括号を剥して候補にする
        rows = _parse_timestamp_songs([
            "セトリ\r\n"
            "01.\t0:09:11\tヒバナ/DECO*27\r\n"
            "02.\t\t「あいみょんメドレー」\r\n"
        ])
        titles = [r.title for r in rows]
        self.assertIn("あいみょんメドレー", titles)
        self.assertNotIn("「あいみょんメドレー」", titles)


if __name__ == "__main__":
    unittest.main()
