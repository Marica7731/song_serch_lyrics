from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import publish_prompts_github


def _complete_v3_context(video_id: str) -> str:
    return (
        "## 本机 Biliup V3 命名上下文\n"
        "待命名稿件：\n"
        f"1. video_id: {video_id}\n"
        "原标题：Original title\n"
        "APP 模板：${template_title} ${translated_title}\n"
        "变量已展开的完整标题骨架：歌切 <translated_title>\n"
        "v3 输出结构如下：\n"
    )


class PublishPromptsGithubTests(unittest.TestCase):
    def test_publish_normalizes_string_paths_before_file_checks(self):
        result = publish_prompts_github.publish("missing-merged.md", ["missing-source.md"], "batch")

        self.assertEqual(result, {"published": 0, "pushed": False, "reason": "no prompt files"})

    def test_repo_root_is_the_active_checkout_not_a_hardcoded_clone(self):
        self.assertEqual(
            publish_prompts_github.REPO_DIR,
            Path(publish_prompts_github.__file__).resolve().parents[1],
        )

    def test_git_uses_windows_git_in_the_active_checkout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as run:
                publish_prompts_github._git("status", "--short")

        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["git", "-C", str(repo)])
        self.assertNotIn("wsl.exe", command)
        self.assertTrue(run.call_args.kwargs["text"])

    def test_publish_copies_v3_prompt_and_complete_comments_and_pushes_expected_branch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            video_id = "video123456"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                "## 本机 Biliup V3 命名上下文\n"
                "待命名稿件：\n"
                f"1. video_id: {video_id}\n"
                "原标题：Original title\n"
                "APP 模板：群友推荐 ${translated_title}\n"
                "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
                "v3 输出结构如下：\n"
                "```json\n"
                f'{{"schema":"biliup-title-naming/v3","items":[{{"video_id":"{video_id}"}}]}}\n'
                "```\n"
                "## 输入文件\n"
                "per-video prompt\n",
                encoding="utf-8",
            )
            prompt_dir = root / "[2026-10-08][video123456] source" / "_lyrics_compare"
            prompt_dir.mkdir(parents=True)
            prompt = prompt_dir / "prompt.txt"
            prompt.write_text("per-video prompt", encoding="utf-8")
            comment_json = root / f"{video_id}.info.json"
            comment_json.write_text(
                '{"id":"video123456","webpage_url":"https://youtube.test/watch",'
                '"description":"must not be published", "raw":{"visitorData":"secret"},'
                '"comment_fetch_status":"complete","comment_fetch_count":1,'
                '"comments":[{"text":"00:01.000 Song / Artist"}]}',
                encoding="utf-8",
            )
            calls: list[tuple[str, ...]] = []

            def fake_git(*args: str, timeout: int = 120):
                calls.append(args)
                if args[0] == "push":
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
            unrelated = repo / "user-staged.txt"
            unrelated.write_text("keep staged", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "--", str(unrelated)], check=True)
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git", side_effect=fake_git
            ):
                result = publish_prompts_github.publish(merged, [prompt], "batch", [comment_json])

            self.assertTrue(result["pushed"])
            self.assertEqual(result["published"], 2)
            self.assertEqual(len(result["raw_links"]), 2)
            self.assertFalse(any("/prompts/" in link for link in result["raw_links"]))
            self.assertTrue(any("comments/youtube_comments_merged.json" in link for link in result["raw_links"]))
            commit_call = next(call for call in calls if call[0] == "commit")
            self.assertEqual(commit_call[:2], ("commit", "--only"))
            self.assertIn("--", commit_call)
            self.assertEqual(calls[-1], ("push", "origin", "song_serch_lyrics"))
            committed_paths = subprocess.run(
                ["git", "-C", str(repo), "show", "--format=", "--name-only", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.splitlines()
            self.assertTrue(all(path.startswith("published_prompts/") for path in committed_paths))
            status = subprocess.run(
                ["git", "-C", str(repo), "status", "--short"],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout
            self.assertIn("A  user-staged.txt", status)
            copied = list((repo / "published_prompts").rglob("*"))
            self.assertTrue(any(path.is_file() and "biliup-title-naming/v3" in path.read_text(encoding="utf-8") for path in copied))
            self.assertTrue(any(path.is_file() and "per-video prompt" in path.read_text(encoding="utf-8") for path in copied))
            self.assertFalse((repo / "published_prompts" / publish_prompts_github.time.strftime("%Y-%m-%d") / "batch" / "prompts").exists())
            sanitized_path = repo / "published_prompts" / publish_prompts_github.time.strftime("%Y-%m-%d") / "batch" / "comments" / "youtube_comments_merged.json"
            sanitized = sanitized_path.read_text(encoding="utf-8")
            self.assertIn("00:01.000 Song / Artist", sanitized)
            self.assertIn('"video_id": "video123456"', sanitized)
            self.assertNotIn("visitorData", sanitized)
            self.assertNotIn("must not be published", sanitized)

    def test_non_v3_publish_keeps_individual_prompt_links(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text("legacy merged prompt", encoding="utf-8")
            prompt_dir = root / "[2026-10-08][video123456] source" / "_lyrics_compare"
            prompt_dir.mkdir(parents=True)
            prompt = prompt_dir / "prompt.txt"
            prompt.write_text("legacy per-video prompt", encoding="utf-8")
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ):
                result = publish_prompts_github.publish(merged, [prompt], "legacy")

            self.assertTrue(result["pushed"])
            self.assertEqual(result["published"], 2)
            self.assertEqual(len(result["raw_links"]), 2)
            self.assertTrue(any("/prompts/" in link for link in result["raw_links"]))

    def test_v3_publish_keeps_prompt_when_candidate_comment_json_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```\n'
                + _complete_v3_context("video123456"),
                encoding="utf-8",
            )
            missing_comment = root / "video123456.info.json"
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as git:
                result = publish_prompts_github.publish(merged, [], "batch", [missing_comment])

            self.assertTrue(result["pushed"])
            self.assertEqual(result["published"], 1)
            self.assertTrue(any("cannot read comment JSON" in warning for warning in result["warnings"]))
            self.assertTrue(any("Comment candidates unavailable" in warning for warning in result["warnings"]))
            self.assertTrue((repo / "published_prompts").exists())
            comments_dir = (
                repo
                / "published_prompts"
                / publish_prompts_github.time.strftime("%Y-%m-%d")
                / "batch"
                / "comments"
            )
            self.assertFalse(comments_dir.exists())
            git.assert_called()

    def test_v3_publish_keeps_prompt_when_candidate_comment_cache_is_incomplete(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```\n'
                + _complete_v3_context("video123456"),
                encoding="utf-8",
            )
            comment_json = root / "video123456.info.json"
            comment_json.write_text(
                '{"id":"video123456","comments":[],"comment_fetch_count":0}',
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as git:
                result = publish_prompts_github.publish(merged, [], "batch", [comment_json])

            self.assertTrue(result["pushed"])
            self.assertEqual(result["published"], 1)
            self.assertTrue(any("not marked empty" in warning for warning in result["warnings"]))
            self.assertTrue((repo / "published_prompts").exists())
            comments_dir = (
                repo
                / "published_prompts"
                / publish_prompts_github.time.strftime("%Y-%m-%d")
                / "batch"
                / "comments"
            )
            self.assertFalse(comments_dir.exists())
            git.assert_called()

    def test_v3_publish_can_include_comments_with_unverified_fetch_completeness(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            video_id = "video123456"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n'
                f'{{"schema":"biliup-title-naming/v3","items":[{{"video_id":"{video_id}"}}]}}\n'
                '```\n'
                + _complete_v3_context(video_id),
                encoding="utf-8",
            )
            comment_json = root / f"{video_id}.info.json"
            comment_json.write_text(
                '{"id":"video123456","comments":[{"text":"Observed song / artist"}],'
                '"raw":{"private":"must not be published"}}',
                encoding="utf-8",
            )

            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ):
                result = publish_prompts_github.publish(
                    merged,
                    [],
                    "batch",
                    [comment_json],
                    allow_unverified_comments=True,
                )

            self.assertTrue(result["pushed"])
            comments_path = (
                repo
                / "published_prompts"
                / publish_prompts_github.time.strftime("%Y-%m-%d")
                / "batch"
                / "comments"
                / "youtube_comments_merged.json"
            )
            payload = json.loads(comments_path.read_text(encoding="utf-8"))
            source = payload["sources"][0]
            self.assertEqual(source["comment_fetch_status"], "unverified")
            self.assertEqual(source["comment_count"], 1)
            self.assertEqual(source["comments"], [{"text": "Observed song / artist"}])
            self.assertNotIn("raw", comments_path.read_text(encoding="utf-8"))
            self.assertNotIn("must not be published", comments_path.read_text(encoding="utf-8"))

    def test_v3_publish_keeps_extra_comment_sources_as_search_candidates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```\n'
                + _complete_v3_context("video123456"),
                encoding="utf-8",
            )
            matched = root / "video123456.info.json"
            unmatched = root / "other123456.info.json"
            matched.write_text(
                '{"id":"video123456","comments":[{"text":"matched candidate"}],"raw":{}}',
                encoding="utf-8",
            )
            unmatched.write_text(
                '{"id":"other123456","comments":[{"text":"unmatched candidate"}],"raw":{}}',
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ):
                result = publish_prompts_github.publish(
                    merged,
                    [],
                    "batch",
                    [matched, unmatched],
                    allow_unverified_comments=True,
                )

            self.assertTrue(result["pushed"])
            comments_path = (
                repo
                / "published_prompts"
                / publish_prompts_github.time.strftime("%Y-%m-%d")
                / "batch"
                / "comments"
                / "youtube_comments_merged.json"
            )
            payload = json.loads(comments_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {item["video_id"] for item in payload["sources"]},
                {"video123456", "other123456"},
            )

    def test_v3_prompt_without_open_draft_publishes_with_complete_source_context(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            video_id = "video123456"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                "## 本机 Biliup V3 命名上下文\n"
                "待命名稿件：\n"
                f"1. video_id: {video_id}\n"
                "稿件链接：（尚未投稿）\n"
                "原标题：Original title\n"
                "APP 模板：${template_title} ${translated_title}\n"
                "变量已展开的完整标题骨架：歌切 <translated_title>\n"
                "## 输入文件\n",
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ):
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertTrue(result["pushed"])

    def test_v3_prompt_with_source_json_cannot_publish_without_naming_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```\n',
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo):
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertFalse(result["pushed"])
            self.assertEqual(result["failed_stage"], "validate_v3_prompt")
            self.assertIn("missing complete source naming context", result["reason"])

    def test_v3_context_parser_uses_the_named_items_not_other_source_lists(self):
        first_id = "video123456"
        second_id = "other123456"
        prompt = (
            "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
            "## 本机 Biliup V3 命名上下文\n"
            "未匹配稿件清单：\n"
            f"1. video_id: {first_id}\n"
            "待命名稿件：\n"
            f"1. video_id: {first_id}\n"
            "原标题：First original title\n"
            "APP 模板：群友推荐 ${translated_title}\n"
            "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
            f"1. video_id: {second_id}\n"
            "原标题：Second original title\n"
            "APP 模板：群友推荐 ${translated_title}\n"
            "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
            "v3 输出结构如下：\n"
            '{"schema":"biliup-title-naming/v3"}\n'
            "## 输入文件\n"
        )

        context_ids, incomplete_ids = publish_prompts_github._v3_context_source_ids(prompt)

        self.assertEqual(context_ids, [first_id, second_id])
        self.assertEqual(incomplete_ids, [])

    def test_v3_context_parser_does_not_count_ids_outside_named_items(self):
        video_id = "video123456"
        prompt = (
            "## 本机 Biliup V3 命名上下文\n"
            "来源分类：\n"
            f"1. video_id: {video_id}\n"
            "v3 输出结构如下：\n"
            '{"schema":"biliup-title-naming/v3"}\n'
            "## 输入文件\n"
        )

        context_ids, incomplete_ids = publish_prompts_github._v3_context_source_ids(prompt)

        self.assertEqual(context_ids, [])
        self.assertEqual(incomplete_ids, [])

    def test_v3_publish_rejects_input_id_missing_from_named_items_even_if_example_json_parses(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            first_id = "video123456"
            second_id = "other123456"
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                "## 本机 Biliup V3 命名上下文\n"
                "来源分类：\n"
                f"1. video_id: {second_id}\n"
                "待命名稿件：\n"
                f"1. video_id: {first_id}\n"
                "原标题：First title\n"
                "APP 模板：群友推荐 ${translated_title}\n"
                "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
                "v3 输出结构如下：\n"
                "```json\n"
                f'{{"schema":"biliup-title-naming/v3","items":[{{"video_id":"{first_id}"}}]}}\n'
                "```\n",
                encoding="utf-8",
            )
            prompts = []
            for video_id in (first_id, second_id):
                prompt_dir = root / f"[2026-10-12][{video_id}] source" / "prompts"
                prompt_dir.mkdir(parents=True)
                prompt = prompt_dir / "search.txt"
                prompt.write_text("source prompt", encoding="utf-8")
                prompts.append(prompt)
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git"
            ) as git:
                result = publish_prompts_github.publish(merged, prompts, "batch")

        self.assertFalse(result["pushed"])
        self.assertEqual(result["failed_stage"], "validate_v3_prompt")
        self.assertIn(second_id, result["reason"])
        git.assert_not_called()

    def test_v3_publish_preserves_prompt_order_when_source_prompt_paths_are_reordered(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            first_id = "video123456"
            second_id = "other123456"
            merged = root / "merged.md"
            items = [
                {"video_id": first_id, "submission_url": "https://example.test/one", "translated_title": "First translated", "final_title": "First final", "part_titles": ["Part one"]},
                {"video_id": second_id, "submission_url": "https://example.test/two", "translated_title": "Second translated", "final_title": "Second final", "part_titles": ["Part two"]},
            ]
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                "## 本机 Biliup V3 命名上下文\n"
                "待命名稿件：\n"
                f"1. video_id: {first_id}\n原标题：First\nAPP 模板：T1\n变量已展开的完整标题骨架：S1\n"
                f"2. video_id: {second_id}\n原标题：Second\nAPP 模板：T2\n变量已展开的完整标题骨架：S2\n"
                "v3 输出结构如下：\n```json\n"
                + json.dumps({"schema": "biliup-title-naming/v3", "items": items})
                + "\n```\n## 输入文件\n",
                encoding="utf-8",
            )
            prompts = []
            for video_id in (second_id, first_id):
                prompt_dir = root / f"[2026-10-12][{video_id}] source" / "prompts"
                prompt_dir.mkdir(parents=True)
                prompt = prompt_dir / "search.txt"
                prompt.write_text("source prompt", encoding="utf-8")
                prompts.append(prompt)

            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github,
                "_git",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ):
                result = publish_prompts_github.publish(merged, prompts, "batch")

            self.assertTrue(result["pushed"])
            published_prompt = Path(str(result["target"])) / merged.name
            published_text = published_prompt.read_text(encoding="utf-8")
            self.assertLess(published_text.index(first_id), published_text.index(second_id))

    def test_no_change_commit_still_pushes_existing_local_commit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                "## 本机 Biliup V3 命名上下文\n"
                "待命名稿件：\n"
                "1. video_id: video123456\n"
                "原标题：Original title\n"
                "APP 模板：${template_title} ${translated_title}\n"
                "变量已展开的完整标题骨架：歌切 <translated_title>\n"
                "## 输入文件\n",
                encoding="utf-8",
            )
            calls: list[tuple[str, ...]] = []

            def fake_git(*args: str, timeout: int = 120):
                calls.append(args)
                if args[0] == "commit":
                    return subprocess.CompletedProcess(args, 1, "nothing to commit, working tree clean", "")
                return subprocess.CompletedProcess(args, 0, "", "")

            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git", side_effect=fake_git
            ):
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertTrue(result["pushed"])
            self.assertFalse(result["commit_created"])
            self.assertEqual(calls[-1], ("push", "origin", "song_serch_lyrics"))

    def test_remote_advance_fetches_rebases_and_retries_push_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text("V3 prompt", encoding="utf-8")
            calls: list[tuple[str, ...]] = []

            def fake_git(*args: str, timeout: int = 120):
                calls.append(args)
                if args[0] == "push" and len([call for call in calls if call[0] == "push"]) == 1:
                    return subprocess.CompletedProcess(
                        args,
                        1,
                        "remote transaction rejected",
                        " ! [remote rejected] song_serch_lyrics -> song_serch_lyrics "
                        "(cannot lock ref 'refs/heads/song_serch_lyrics': is at abc123 but expected def456)",
                    )
                return subprocess.CompletedProcess(args, 0, "", "")

            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git", side_effect=fake_git
            ):
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertTrue(result["pushed"])
            self.assertEqual(
                [call[0] for call in calls],
                ["add", "diff", "push", "fetch", "rebase", "push"],
            )
            self.assertEqual(
                result["push_attempts"],
                [
                    {
                        "attempt": 1,
                        "returncode": 1,
                        "stdout": "remote transaction rejected",
                        "stderr": " ! [remote rejected] song_serch_lyrics -> song_serch_lyrics "
                        "(cannot lock ref 'refs/heads/song_serch_lyrics': is at abc123 but expected def456)",
                    },
                    {"attempt": 2, "returncode": 0, "stdout": "", "stderr": ""},
                ],
            )

    def test_failure_receipt_keeps_stdout_and_stderr_in_the_reason(self):
        result = publish_prompts_github._git_failure(
            2,
            "push_prompt_files",
            ("push", "origin", "song_serch_lyrics"),
            subprocess.CompletedProcess(
                ["git", "push"],
                1,
                "fatal: remote ref advanced",
                "warning: CRLF will be replaced by LF\nerror: failed to push",
            ),
        )

        self.assertIn("fatal: remote ref advanced", result["reason"])
        self.assertIn("error: failed to push", result["reason"])
        self.assertIn("warning: CRLF", result["stderr"])

    def test_rebase_failure_receipt_keeps_actual_command_and_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text("V3 prompt", encoding="utf-8")

            def fake_git(*args: str, timeout: int = 120):
                if args[0] == "push":
                    return subprocess.CompletedProcess(
                        args, 1, "", "rejected: remote contains work; fetch first"
                    )
                if args[0] == "rebase":
                    if len(args) > 1 and args[1] == "--abort":
                        return subprocess.CompletedProcess(args, 0, "", "")
                    return subprocess.CompletedProcess(
                        args, 1, "Auto-merging prompt.md", "CONFLICT (content): conflict in prompt.md"
                    )
                return subprocess.CompletedProcess(args, 0, "", "")

            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git", side_effect=fake_git
            ):
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertFalse(result["pushed"])
            self.assertEqual(result["failed_stage"], "rebase_remote_branch")
            self.assertEqual(result["command"][:4], ["git", "-C", str(repo), "rebase"])
            self.assertEqual(result["returncode"], 1)
            self.assertEqual(result["stdout"], "Auto-merging prompt.md")
            self.assertIn("CONFLICT (content)", result["stderr"])
            self.assertIn("CONFLICT (content)", result["reason"])
            self.assertEqual(result["rebase_abort_returncode"], 0)

if __name__ == "__main__":
    unittest.main()
