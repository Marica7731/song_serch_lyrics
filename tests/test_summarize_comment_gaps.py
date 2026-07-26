from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "summarize_comment_gaps.py"
)
SPEC = importlib.util.spec_from_file_location("summarize_comment_gaps", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class SummarizeCommentGapsTests(unittest.TestCase):
    def test_configures_stdout_and_stderr_as_utf8(self):
        stdout = mock.Mock()
        stderr = mock.Mock()

        with (
            mock.patch.object(MODULE.sys, "stdout", stdout),
            mock.patch.object(MODULE.sys, "stderr", stderr),
        ):
            MODULE._configure_stdio()

        stdout.reconfigure.assert_called_once_with(encoding="utf-8", errors="replace")
        stderr.reconfigure.assert_called_once_with(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    unittest.main()
