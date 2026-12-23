"""refresh.log records what each probe did. Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import background_refresher as br


class RefreshLogTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "refresh.log"
        patcher = mock.patch.object(br, "REFRESH_LOG_PATH", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _text(self) -> str:
        return self.log.read_text(encoding="utf-8")

    def test_each_provider_result_is_logged(self) -> None:
        with mock.patch.object(br, "refresh_antigravity_silent", return_value=(True, "done")), mock.patch.object(
            br, "refresh_claude_silent", return_value=(False, "로그인 필요")
        ):
            br._refresh_all_in_process(["antigravity", "claude"])
        first, second = self._text().splitlines()
        self.assertRegex(first, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d antigravity ok \d+\.\ds done$")
        self.assertRegex(second, r" claude FAIL \d+\.\ds 로그인 필요$")

    def test_probe_crash_is_logged_and_still_raised(self) -> None:
        with mock.patch.object(br, "refresh_claude_silent", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                br._refresh_all_in_process(["claude"])
        self.assertRegex(self._text(), r" claude CRASH \d+\.\ds RuntimeError: boom\n$")

    @unittest.skipUnless(sys.platform == "win32", "hidden worker is Windows-only")
    def test_worker_without_result_is_logged(self) -> None:
        with mock.patch.object(br, "DATA_DIR", self.log.parent), mock.patch.object(
            br, "_ensure_hidden_desktop", return_value="desk"
        ), mock.patch.object(br, "_run_hidden_capture", return_value=(3, "")):
            self.assertIsNone(br._refresh_all_via_hidden_worker(["claude"]))
        self.assertIn(" worker FAIL no result (exit code 3)", self._text())

    def test_log_is_trimmed_to_newest_lines(self) -> None:
        self.log.write_text("old line\n" * 40_000, encoding="utf-8")
        br.log_refresh("newest")
        self.assertLess(self.log.stat().st_size, br.REFRESH_LOG_MAX_BYTES)
        self.assertTrue(self._text().startswith("old line\n"))
        self.assertTrue(self._text().endswith(" newest\n"))

    def test_unwritable_log_never_breaks_a_refresh(self) -> None:
        with mock.patch.object(br, "REFRESH_LOG_PATH", self.log.parent):  # a directory
            br.log_refresh("ignored")


if __name__ == "__main__":
    unittest.main()
