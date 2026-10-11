from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import publish_prompts_github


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
                "```json\n"
                f'{{"schema":"biliup-title-naming/v3","items":[{{"video_id":"{video_id}"}}]}}\n'
                "```\n",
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
            self.assertEqual(result["published"], 3)
            self.assertEqual(len(result["raw_links"]), 3)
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
            self.assertTrue(any(path.is_file() and path.read_text(encoding="utf-8") == "per-video prompt" for path in copied))
            sanitized_path = repo / "published_prompts" / publish_prompts_github.time.strftime("%Y-%m-%d") / "batch" / "comments" / "youtube_comments_merged.json"
            sanitized = sanitized_path.read_text(encoding="utf-8")
            self.assertIn("00:01.000 Song / Artist", sanitized)
            self.assertIn('"video_id": "video123456"', sanitized)
            self.assertNotIn("visitorData", sanitized)
            self.assertNotIn("must not be published", sanitized)

    def test_v3_publish_rejects_missing_comment_json_before_creating_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```',
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git"
            ) as git:
                result = publish_prompts_github.publish(merged, [], "batch")

            self.assertFalse(result["pushed"])
            self.assertIn("requires one complete comment JSON", result["reason"])
            self.assertFalse((repo / "published_prompts").exists())
            git.assert_not_called()

    def test_v3_publish_rejects_unfinished_or_mismatched_comment_cache(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text(
                "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
                '```json\n{"schema":"biliup-title-naming/v3","items":[{"video_id":"video123456"}]}\n```',
                encoding="utf-8",
            )
            comment_json = root / "video123456.info.json"
            comment_json.write_text(
                '{"id":"video123456","comments":[],"comment_fetch_count":0}',
                encoding="utf-8",
            )
            with mock.patch.object(publish_prompts_github, "REPO_DIR", repo), mock.patch.object(
                publish_prompts_github, "_git"
            ) as git:
                result = publish_prompts_github.publish(merged, [], "batch", [comment_json])

            self.assertFalse(result["pushed"])
            self.assertIn("not marked empty", result["reason"])
            self.assertFalse((repo / "published_prompts").exists())
            git.assert_not_called()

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
                '```\n',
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


if __name__ == "__main__":
    unittest.main()
