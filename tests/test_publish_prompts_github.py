from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import publish_prompts_github


class PublishPromptsGithubTests(unittest.TestCase):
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

    def test_publish_copies_only_prompt_inputs_into_active_repo_and_pushes_expected_branch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            repo = root / "repo"
            repo.mkdir()
            merged = root / "merged.md"
            merged.write_text("V3 prompt", encoding="utf-8")
            prompt_dir = root / "[2026-10-08][video123456] source" / "_lyrics_compare"
            prompt_dir.mkdir(parents=True)
            prompt = prompt_dir / "prompt.txt"
            prompt.write_text("per-video prompt", encoding="utf-8")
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
                result = publish_prompts_github.publish(merged, [prompt], "batch")

            self.assertTrue(result["pushed"])
            self.assertEqual(result["published"], 2)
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
            self.assertTrue(any(path.is_file() and path.read_text(encoding="utf-8") == "V3 prompt" for path in copied))
            self.assertTrue(any(path.is_file() and path.read_text(encoding="utf-8") == "per-video prompt" for path in copied))


if __name__ == "__main__":
    unittest.main()
