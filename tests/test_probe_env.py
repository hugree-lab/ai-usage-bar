"""Regression tests: the silent `agy` probe must never start agy's self-updater.

agy checks for updates every 15 minutes and spawns a detached `agy --bg-updater`, whose
console grandchild is handed off to Windows Terminal on the user's visible desktop.

Run: python -m unittest discover -s tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import background_refresher as br

VAR = "AGY_CLI_DISABLE_AUTO_UPDATE"


class ProbeEnvTests(unittest.TestCase):
    def test_agy_probe_disables_self_updater(self) -> None:
        with mock.patch.object(br, "find_agy_cli", return_value="agy"), mock.patch.object(
            br, "load_state", return_value={}
        ), mock.patch.object(br, "_cleanup_new_agy_logs"), mock.patch.object(
            br, "_spawn_conpty", return_value=br._VTScreen()
        ) as spawn:
            br.refresh_antigravity_silent()
        # agy only honours the literal "true"; "1" is silently ignored.
        self.assertEqual(spawn.call_args.kwargs.get("extra_env"), {VAR: "true"})

    def test_extra_env_reaches_child_without_touching_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script, out = Path(tmp) / "child.py", Path(tmp) / "out.txt"
            script.write_text(
                "import os, sys\n"
                f"open(sys.argv[1], 'w').write(os.environ.get('{VAR}', '') + '|' + os.environ.get('HUD_TEST_BASE', ''))\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"HUD_TEST_BASE": "값 kept"}):
                os.environ.pop(VAR, None)
                br._spawn_conpty(
                    f'"{sys.executable}" -X utf8 "{script}" "{out}"',
                    tmp, 80, 25, 10.0, lambda *_: False, extra_env={VAR: "true"},
                )
                self.assertNotIn(VAR, os.environ)
            self.assertEqual(out.read_text(encoding="utf-8"), "true|값 kept")


if __name__ == "__main__":
    unittest.main()
