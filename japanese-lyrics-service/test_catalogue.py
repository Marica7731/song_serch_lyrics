import json
from io import BytesIO
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from wsgiref.simple_server import make_server

from audit_catalogue_annotations import TITLE_ANNOTATION, annotated_credit, reviewed_links, split_annotation
from audit_karent_releases import approved_names, credited_names, indexed_artist_keys
from audit_local_coverage import candidate_index
from audit_published_asr import prompt_ranges, reviewed_identities
from audit_public_lyric_match import public_lyric
from audit_release_metadata import merge_archive_credits, release_candidates, same_work_reference
from catalogue import SCHEMA, catalogue_status, identify, import_record
from compare_ordered_matches import approximate_decision
from discover_release_albums import approved_artist
from replay_snapshot_coverage import covered_identities, distinct_same_work_lyrics, reference_selection, verified_work_credits
from review_daily_setlist import reconcile as review_setlist
from search_snapshot_asr import lyric_body
from service import application, load_jsonl
from timed_lookup import identify_timed, validate_cues


LINES = [
    "青いポストに手紙を入れる",
    "月のボタンをそっと押した",
    "遠い灯台が三度まばたく",
    "折り紙の船が朝を運ぶ",
]
REFERENCE = "https://example.com/release"


def record(work_id="demo", source_id="record", *, verified=True, lines=LINES):
    return {
        "language": "ja",
        "provider": "test",
        "source_id": source_id,
        "source_url": "https://example.com/lyrics",
        "lyrics": "\n".join(lines),
        "work": {
            "id": work_id, "title": "自編曲", "artist": "自編歌手", "release": "自編單曲",
            "sources": dict.fromkeys(("title", "artist", "release"), REFERENCE) if verified else {},
        },
    }


class SnapshotReferenceTest(unittest.TestCase):
    def test_public_lyric_comparison_excludes_furigana_from_evidence(self):
        html = '<div class="hiragana"><span class="ruby"><span class="rb">夏</span><span class="rt">なつ</span></span>が来た</div>'
        with patch("audit_public_lyric_match.urlopen", return_value=BytesIO(html.encode())):
            self.assertEqual(public_lyric("https://utaten.com/lyric/example/"), "夏が来た")
    def test_timed_lookup_keeps_separate_confirmed_groups(self):
        raw = [{"start": start, "end": start + 1, "text": "first" if start < 90 else "second"}
               for start in range(0, 180, 15)]
        cues = validate_cues(list(reversed(raw)))

        def identify_window(db, segments):
            if len(set(segments)) != 1:
                return {"status": "needs_review"}
            return {"status": "confirmed", "work": {"id": segments[0]},
                    "lyric_evidence_segments": len(segments), "lyric_reference": {}}

        with patch("timed_lookup.identify", side_effect=identify_window):
            reply = identify_timed(None, cues)
        self.assertEqual(reply["status"], "matches_found")
        self.assertEqual([match["work"]["id"] for match in reply["matches"]], ["first", "second"])
        self.assertEqual(reply["matches"][0]["start"], 0)
        with self.assertRaisesRegex(ValueError, "invalid_segment_times"):
            validate_cues([{"start": 18, "end": 8, "text": "invalid"}])

    def test_reviewed_lyric_variant_requires_substantial_shared_text(self):
        primary = "".join(chr(0x4E00 + index) for index in range(160))
        different = "".join(chr(0x5000 + index) for index in range(170))
        self.assertFalse(distinct_same_work_lyrics(primary, primary + "…"))
        self.assertTrue(distinct_same_work_lyrics(primary[:80] + "\n" + primary[80:], primary))
        self.assertFalse(distinct_same_work_lyrics(primary[:30], primary[:29] + "の"))
        self.assertFalse(distinct_same_work_lyrics(primary, different))
        self.assertTrue(distinct_same_work_lyrics(primary, primary[:100] + "の" + primary[101:]))
        self.assertFalse(distinct_same_work_lyrics(primary, primary[:117]))
        self.assertTrue(distinct_same_work_lyrics(primary, primary[:117], verified_edition=True))

    def test_reviewed_producer_alias_retains_an_explicit_vocal_credit(self):
        aliases = approved_names({"artists": [
            {"name": "制作者", "aliases": ["Producer"], "source": REFERENCE},
        ]})
        names, source = credited_names("Producer", "初音ミク", aliases)
        self.assertEqual(names, {"制作者", "Producer", "制作者 feat. 初音ミク", "Producer feat. 初音ミク"})
        self.assertEqual(source, REFERENCE)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            approved_names({"artists": [
                {"name": "制作者", "aliases": ["Producer"], "source": REFERENCE},
                {"name": "別の作家", "aliases": ["producer"], "source": REFERENCE},
            ]})

    def test_one_verified_reference_can_cover_multiple_catalogue_credits(self):
        self.assertEqual(indexed_artist_keys("DECO*27"), {"deco*27", "deco 27"})
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE tracks(id, name, artist_name, last_lyrics_id)")
            db.execute("INSERT INTO tracks VALUES (12, '歌', '制作者', 23)")
            exact = "歌", "制作者"
            approved = {("歌", "制作者feat初音みく"), ("歌", "制作者と初音みく")}
            _, choices = candidate_index(db, approved | {exact}, {12: {exact: approved}})
        self.assertEqual(choices[exact], [(23, 12, False)])
        for credit in approved:
            self.assertEqual(choices[credit], [(23, 12, True)])

    def test_release_merge_keeps_existing_attribution_and_limits_new_credits_to_the_current_pass(self):
        shared = {"inventory": "inventory.json", "provider": "lrclib"}
        prior = {"workId": "a", "referenceId": 1, "releaseSource": "https://example.com/old"}
        candidate = {"workId": "b", "referenceId": 2, "itunesCollectionId": 101, "releaseSource": REFERENCE}
        archive = shared | {"items": [prior, {"workId": "b", "referenceId": 2, "archiveArtistAliases": ["旧名"]}]}
        reviewed = shared | {"release_metadata_pass": {"collection_ids": [101]}, "items": [
            prior | {"itunesCollectionId": 101, "releaseSource": REFERENCE}, candidate,
            candidate | {"workId": "c", "referenceId": 3, "itunesCollectionId": 102},
        ]}
        merged = merge_archive_credits(archive, reviewed)
        self.assertEqual(merged["items"], [prior, candidate | {"archiveArtistAliases": ["旧名"]}])
        self.assertEqual(merged["release_metadata_merge"], {"completed": 1})

    def test_approved_apple_artist_page_requires_the_exact_artist_id(self):
        approved = {"artistName": "Ado", "artistId": 1492604670,
                    "source": "https://music.apple.com/us/artist/ado/1492604670"}
        self.assertEqual(approved_artist(approved), 1492604670)
        with self.assertRaisesRegex(ValueError, "matching its ID"):
            approved_artist(approved | {"artistId": 10})
    def test_archived_alias_requires_a_single_reviewed_lyric_reference(self):
        response = {"title": "曲名", "artist": "歌手", "outcome": "japanese_lyric_found", "track_id": 1}
        small = {"library": "culua", "items": [response | {"id": "a"}]}
        alias = response | {"id": "b", "artist": "別名"}
        large = {"library": "daily-song-list", "items": [alias]}
        coverage = {"libraries": [small, large]}
        self.assertEqual(set(reviewed_identities(coverage, [])[("曲名", "別名")]), {"a"})
        large["items"].append(alias | {"id": "c", "track_id": 2})
        self.assertNotIn(("曲名", "別名"), reviewed_identities(coverage, []))

    def test_approximate_agreement_requires_a_positive_answer_from_both_matchers(self):
        cache = {1: ("a", "same"), 2: ("b", "rival")}
        with patch("compare_ordered_matches.approximate_anchors", side_effect=[(3.1, 4), (2.9, 4)]):
            self.assertEqual(approximate_decision([], [1, 2], cache, "", None), (None, None))
        ordered = [("a", (57, 50, 14, 5, 0.15))]
        with patch("compare_ordered_matches.approximate_anchors", side_effect=[(3.1, 4), (0.0, 0)]):
            self.assertEqual(approximate_decision(ordered, [1, 2], cache, "", None), ("a", "a"))

    def test_published_asr_uses_only_the_transcript_for_the_same_video_and_slice(self):
        prompt = """### [2026-12-06][aaaaaaaaaaa]
| V1-0001 | 0:00:10 | 0:01:15 | 0:01:05 | 先に分かっていた曲名 |
## 输入文件
文件: V1-0001_aaaaaaaaaaa.wav
转写文本:
[existing_srt.whisper_transformers.ja_760m] 実際の日本語の書き起こし
文件: V1-0001_bbbbbbbbbbb.wav
转写文本:
[existing_srt.whisper_transformers.ja_760m] 別の動画の書き起こし
"""
        with patch.object(Path, "read_text", return_value=prompt):
            [(occurrence, event, evidence)] = list(prompt_ranges(Path("unused.md")))
        self.assertEqual(occurrence, ("aaaaaaaaaaa", 10, 75))
        self.assertEqual(event, "V1-0001")
        self.assertEqual(list(evidence.values()),
                         [("existing_srt.whisper_transformers.ja_760m", "実際の日本語の書き起こし")])

    def test_uncredited_song_requires_all_occurrences_in_the_reviewed_setlist(self):
        video = "aaaaaaaaaaa"
        song_id = "1234567890abcdef"
        source_path = f"sources/aa/{video}.json"
        song = {"title": "歌", "artist": "", "seconds": 100}
        source = {"videoId": video, "title": "歌手の専用歌枠", "songs": [song]}
        detail = {"id": song_id, "name": "歌", "occurrenceCount": 1, "occurrences": [
            {"videoId": video, "sourcePath": source_path, "seconds": 100, "songTitle": "歌"},
        ]}
        coverage = {"libraries": [
            {"library": "daily-song-list", "items": [song | {"id": song_id, "outcome": "missing_title_or_artist"}]},
            {"library": "culua", "items": [
                {"id": "a", "title": "歌", "artist": "歌手", "outcome": "japanese_lyric_found", "track_id": 12},
            ]},
        ]}
        manifest = {"videoId": video, "sourceTitle": source["title"], "artist": "歌手", "creditSource": REFERENCE,
                    "tracks": [{"title": "歌", "releaseSource": REFERENCE}]}
        with patch("review_daily_setlist.read_json", side_effect=[source, detail, source, detail]):
            counts, [link] = review_setlist(coverage, manifest)
            self.assertEqual(counts, {"linked": 1})
            self.assertEqual(link["occurrenceSeconds"], 100)
            detail["occurrenceCount"] = 2
            counts, links = review_setlist(coverage, manifest)
        self.assertEqual(counts, {"occurrence_outside_verified_setlist": 1})
        self.assertEqual(links, [])

    def test_reviewed_recording_link_rejects_a_stale_reference(self):
        target = {"library": "culua", "id": "a", "title": "歌", "artist": "歌手"}
        reference = {"library": "daily-song-list", "id": "b", "title": "歌", "artist": "別署名", "track_id": 12}
        groups = [
            {"library": "culua", "items": [target | {"outcome": "artist_not_matched"}]},
            {"library": "daily-song-list", "items": [reference | {"outcome": "japanese_lyric_found"}]},
        ]
        review = {"target": target, "reference": reference, "creditSource": REFERENCE, "releaseSource": REFERENCE}
        [link] = reviewed_links(groups, [review])
        self.assertEqual(link[4]["track_id"], 12)
        self.assertEqual(link[5]["releaseSource"], REFERENCE)
        groups[1]["items"][0]["track_id"] = 13
        with self.assertRaisesRegex(ValueError, "lacks its verified source"):
            reviewed_links(groups, [review])

    def test_catalogue_note_inherits_lyrics_without_replacing_canonical_artist(self):
        self.assertEqual(annotated_credit("歌手ｻﾝ"), ("歌手", "サン"))
        self.assertEqual(annotated_credit("歌手 ※JOYSOUND"), ("歌手", "※JOYSOUND"))
        self.assertIsNone(annotated_credit("※JOYSOUND"))
        self.assertIsNone(annotated_credit("歌手 feat. 初音ミク"))
        self.assertIsNone(annotated_credit("歌手（TVサイズ）"))
        self.assertEqual(split_annotation("曲名（少し）", TITLE_ANNOTATION), ("曲名", "(少し)"))
        self.assertIsNone(split_annotation("曲名さん", TITLE_ANNOTATION))
        self.assertIsNone(split_annotation("曲名（TVサイズ）", TITLE_ANNOTATION))
        self.assertIsNone(split_annotation("曲名（Remix）", TITLE_ANNOTATION))
        original = {"id": "a", "title": "曲名", "artist": "歌手", "outcome": "japanese_lyric_found", "track_id": 12}
        annotated = original | {"id": "b", "title": "曲名（歌い直し）", "artist": "歌手 ※JOYSOUND",
                                "match": "catalogue_annotation",
                                "annotation_basis": {"library": "culua", "id": "a", "title": "曲名", "artist": "歌手"}}
        libraries = [{"library": "daily-song-list", "items": [annotated]}, {"library": "culua", "items": [original]}]
        works, linked = reference_selection({"libraries": libraries})
        self.assertEqual(works, {"a": original})
        self.assertEqual(linked[("daily-song-list/b", 12)][0], "a")
        annotated["annotation_basis"]["id"] = "missing"
        with self.assertRaisesRegex(ValueError, "lacks its verified source"):
            reference_selection({"libraries": libraries})


    def test_japanese_yaml_header_does_not_count_as_lyrics(self):
        document = "metadata:\n  title: なつのうた\nplain: summer is here\n"
        self.assertIsNone(lyric_body("summer is here", None, document))
        self.assertIn("夏がきた", lyric_body(None, None, "plain: 夏がきた\n"))

    def test_localized_release_rejects_different_editions_and_performers(self):
        jp = {"trackName": "同じ曲", "collectionName": "正式盤", "artistName": "原歌手", "trackTimeMillis": 185000}
        en = {"trackName": "A Song", "collectionName": "Official Album", "artistName": "Original Artist"}
        exact = (1, "A Song", "Original Artist", "Official Album", 185.2, 10)
        local = [
            exact,
            (2, "A Song", "Original Artist", "Official Album (Live)", 185.2, 20),
            (3, "A Song", "Original Artist", "Official Album", 193.0, 30),
            (4, "A Song", "Cover Artist", "Official Album", 185.2, 40),
            (5, "A Song", "Original Artist", "Official Album", 185.2, None),
        ]
        self.assertEqual(release_candidates(jp, en, local), [exact])

    def test_equivalent_lyrics_does_not_treat_a_cover_as_release_evidence(self):
        jp = {"trackName": "同じ曲", "artistName": "原歌手"}
        en = {"trackName": "A Song", "artistName": "Original Artist"}
        text = "".join(LINES)
        self.assertTrue(same_work_reference((1, "A Song", "Original Artist"), jp, en, text, text))
        self.assertFalse(same_work_reference((2, "A Song", "Cover Artist"), jp, en, text, text))
        self.assertFalse(same_work_reference((3, "別の曲", "原歌手"), jp, en, text, text))
        self.assertFalse(same_work_reference((4, "同じ曲", "原歌手"), jp, en, text, "違う曲の歌詞"))


    def test_shared_track_keeps_catalogue_identities_and_official_credit(self):
        entry = {"title": "同じ曲", "outcome": "japanese_lyric_found"}
        report = {"libraries": [
            {"library": "culua", "items": [entry | {"id": "a", "artist": "原署名", "track_id": 123}]},
            {"library": "daily-song-list", "items": [
                entry | {"id": "b", "artist": "別表記", "track_id": 123},
                entry | {"id": "c", "artist": "別の歌手", "track_id": 456},
            ]},
        ]}
        credit = {"title": "同じ曲", "artist": "別表記", "officialArtist": "正式歌手", "release": "正式盤",
                  "creditSource": REFERENCE, "releaseSource": REFERENCE}
        credits = {("daily-song-list/b", 123): credit}
        works, linked = reference_selection(report, credits)
        self.assertEqual(set(works), {"a", "daily-song-list/c"})
        self.assertEqual(covered_identities(linked), {
            ("同じ曲", "原署名"): {"a"}, ("同じ曲", "別表記"): {"a"},
            ("同じ曲", "別の歌手"): {"daily-song-list/c"},
        })
        self.assertEqual(verified_work_credits(works, linked, credits), {"a": credit})
        alternative = credit | {"archiveArtistAliases": [{"artist": "归档署名", "source": REFERENCE}]}
        identities = covered_identities(linked, {("daily-song-list/b", 123): alternative})
        self.assertEqual(identities["同じ曲", "归档署名"], {"a"})
        unrelated = covered_identities(linked, {("daily-song-list/b", 456): alternative})
        self.assertNotIn(("同じ曲", "归档署名"), unrelated)
        with self.assertRaisesRegex(ValueError, "disagree with catalogue work"):
            verified_work_credits(works, linked, {("daily-song-list/b", 123): credit | {"artist": "別人"}})


class CatalogueTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def test_handoff_keeps_weak_candidates_as_review_evidence(self):
        with self.db:
            import_record(self.db, record())
        automatic = identify(self.db, LINES[:3])
        self.assertEqual(automatic["status"], "needs_review")
        self.assertNotIn("candidates", automatic)
        payload = {"segments": LINES[:3], "include_web_handoff": True}
        body = json.dumps(payload).encode()
        environment = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/identify",
                       "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)),
                       "wsgi.input": BytesIO(body)}
        with patch("service.open_catalogue", return_value=self.db):
            result = json.loads(b"".join(application(Path("."))(environment, lambda *_: None)))
        self.assertEqual(result["status"], "needs_review")
        self.assertNotIn("work", result)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["work_id"], "demo")
        self.assertEqual(candidate["lyric_reference"]["url"], "https://example.com/lyrics")
        evidence = json.loads(result["handoff"]["prompt"].split("\n\n", 1)[1])
        self.assertEqual(evidence["local_candidates"], result["candidates"])

    def test_handoff_preserves_work_missing_official_metadata(self):
        with self.db:
            import_record(self.db, record(verified=False))
        payload = {"segments": LINES, "include_web_handoff": True}
        body = json.dumps(payload).encode()
        environment = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/identify",
                       "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)),
                       "wsgi.input": BytesIO(body)}
        with patch("service.open_catalogue", return_value=self.db):
            result = json.loads(b"".join(application(Path("."))(environment, lambda *_: None)))
        self.assertEqual(result["status"], "work_identified")
        self.assertIsNone(result["work"]["release"])
        evidence = json.loads(result["handoff"]["prompt"].split("\n\n", 1)[1])
        self.assertEqual(evidence["local_match"]["work"]["id"], "demo")
        self.assertIsNone(evidence["local_match"]["work"]["artist"])

    def test_versions_share_work_and_confirmed_credits(self):
        with self.db:
            import_record(self.db, record())
            import_record(self.db, record(source_id="cover", verified=False))
            import_record(self.db, record())
        self.assertEqual(
            catalogue_status(self.db), {"works": 1, "verified_works": 1, "lyric_records": 2}
        )
        query = ["雑談や拍手", LINES[0], LINES[1], "遠い灯台が三度またたく", LINES[3]]
        result = identify(self.db, query)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["lyric_evidence_segments"], 4)
        self.assertEqual(result["work"]["artist"], "自編歌手")
        self.assertEqual(result["work"]["sources"]["release"], REFERENCE)

    def test_unverified_credits_are_not_presented_as_authoritative(self):
        with self.db:
            import_record(self.db, record(verified=False))
        result = identify(self.db, LINES)
        self.assertEqual(result["status"], "work_identified")
        self.assertIsNone(result["work"]["artist"])
        self.assertIsNone(result["work"]["release"])

    def test_same_title_for_different_works_requires_review_on_a_tie(self):
        with self.db:
            import_record(self.db, record())
            import_record(self.db, record("another", "other-record"))
        result = identify(self.db, LINES)
        self.assertEqual(result["reason"], "ambiguous_works")
        self.assertCountEqual([row["work_id"] for row in result["candidates"]], ["demo", "another"])

    def test_repeated_phrase_is_not_four_independent_segments(self):
        with self.db:
            import_record(self.db, record())
        self.assertEqual(identify(self.db, [LINES[0]] * 6)["reason"], "insufficient_lyric_evidence")

    def test_explicit_refresh_replaces_postings_and_conflict_rolls_back_batch(self):
        with self.db:
            import_record(self.db, record())
        different = ["雲の絵を静かに破る", "秘密は針金に預けよう", "湖の窓に虹色の夢", "今日の葉書は雪の匂い"]
        with self.db:
            import_record(self.db, record(lines=different))
        self.assertEqual(identify(self.db, LINES)["status"], "needs_review")
        self.assertEqual(identify(self.db, different)["status"], "confirmed")
        conflict = record(source_id="bad")
        conflict["work"]["artist"] = "誤った歌手"
        with self.assertRaisesRegex(ValueError, "conflicting verified artist"):
            with self.db:
                import_record(self.db, record("uncommitted", "new-record"))
                import_record(self.db, conflict)
        self.assertEqual(catalogue_status(self.db)["works"], 1)


class HttpTest(unittest.TestCase):
    def test_evaluator_accepts_utf8_input_and_keeps_rejected_case_in_denominator(self):
        expected = {"id": "demo", "title": "自編曲", "artist": "自編歌手", "release": "自編單曲"}
        bundle = {
            "references": [record()],
            "cases": [
                {"id": "hit", "segments": LINES, "expected": expected},
                {"id": "reject", "segments": [LINES[0]], "expected": expected},
                {"id": "missing", "segments": ["画用紙に花畑を描いた"], "expected": None},
            ],
        }
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("evaluate.py"))],
            input=json.dumps(bundle, ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=5, check=True,
        )
        summary = json.loads(result.stdout)["summary"]
        self.assertEqual(summary["song_cases"], 2)
        self.assertEqual(summary["correct_complete"], 1)
        self.assertEqual(summary["rejected_song_cases"], 1)
        self.assertEqual(summary["false_accepts_when_absent"], 0)

    def test_import_and_identify_over_http(self):
        workspace = Path(__file__).resolve().parents[1]
        tmp = workspace / ".tmp"
        if tmp.resolve() != tmp:
            self.fail("Workspace temporary path must stay within the workspace")
        tmp.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="japanese-lyrics-service-", dir=tmp) as folder:
            db = Path(folder) / "catalogue.sqlite3"
            inputs = Path(folder) / "catalogue.jsonl"
            inputs.write_text(json.dumps(record(), ensure_ascii=False) + "\n", encoding="utf-8")
            self.assertEqual(load_jsonl(db, inputs)["imported"], 1)

            with make_server("127.0.0.1", 0, application(db)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{server.server_port}"
                    with urlopen(base + "/healthz", timeout=3) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(json.load(response)["verified_works"], 1)

                    def identify_http(segments, **options):
                        return urlopen(Request(
                            base + "/v1/identify",
                            data=json.dumps({"segments": segments, **options}).encode(),
                            headers={"Content-Type": "application/json"},
                        ), timeout=3)

                    with identify_http(LINES, include_web_handoff=True) as response:
                        self.assertEqual(response.status, 200)
                        result = json.load(response)
                        self.assertEqual(result["status"], "confirmed")
                        self.assertEqual(result["work"]["id"], "demo")
                        self.assertNotIn("handoff", result)
                    with identify_http(["この文章には歌詞がありません"]) as response:
                        result = json.load(response)
                        self.assertEqual(result["status"], "needs_review")
                        self.assertNotIn("handoff", result)
                    missing = ["知らない曲の聞き取り"]
                    with identify_http(missing, include_web_handoff=True) as response:
                        result = json.load(response)
                        self.assertEqual(result["status"], "needs_review")
                        self.assertEqual(result["handoff"]["action"], "search_web")
                        evidence = json.loads(result["handoff"]["prompt"].split("\n\n", 1)[1])
                        self.assertEqual(evidence, {"asr_segments": missing})
                    with self.assertRaises(HTTPError) as error:
                        identify_http([123])
                    self.assertEqual(error.exception.code, 400)
                    error.exception.close()
                finally:
                    server.shutdown()
                    thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
