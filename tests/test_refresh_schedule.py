"""Auto refresh skips providers whose CLI hook just pushed live quota. Run: python -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import background_refresher as br

try:
    import hud_app
except ImportError:  # headless machine without Tk / Pillow
    hud_app = None

NOW = 1_800_000_000.0


def due(age_sec, last_probe_age=200.0, interval=180):
    state = {"claude": {"quota_updated_at": NOW - age_sec}}
    return br.providers_due_for_probe(["claude"], state, {"claude": NOW - last_probe_age}, interval, NOW)


class ProvidersDueForProbeTests(unittest.TestCase):
    def test_provider_with_fresh_hook_data_is_skipped(self) -> None:
        self.assertEqual(due(age_sec=30), [])

    def test_provider_with_old_data_is_probed(self) -> None:
        self.assertEqual(due(age_sec=170), ["claude"])

    def test_previous_probe_does_not_count_as_fresh_at_shortest_interval(self) -> None:
        # The last probe's own result is ~45s old when a 60s cycle comes round again.
        self.assertEqual(due(age_sec=45, last_probe_age=60, interval=60), ["claude"])

    def test_fresh_provider_is_still_probed_after_fifteen_minutes(self) -> None:
        self.assertEqual(due(age_sec=5, last_probe_age=901), ["claude"])

    def test_provider_without_quota_timestamp_is_probed(self) -> None:
        self.assertEqual(br.providers_due_for_probe(["codex"], {"codex": {}}, {"codex": NOW - 200}, 180, NOW), ["codex"])

    def test_timestamp_from_the_future_is_probed(self) -> None:
        self.assertEqual(due(age_sec=-3600), ["claude"])


@unittest.skipIf(hud_app is None, "Tk / Pillow unavailable")
class TriggerRefreshTests(unittest.TestCase):
    def _run(self, auto):
        hud = SimpleNamespace(
            _refreshing=False, _paused_for_idle=True, _last_auto_refresh=0.0, _btn_refresh=None,
            _last_probe_at={"antigravity": NOW - 200, "claude": NOW - 200},
            state={"antigravity": {"quota_updated_at": NOW - 10}, "claude": {"quota_updated_at": NOW - 170}},
            _enabled_providers=lambda: ["antigravity", "claude"], _refresh_interval_sec=lambda: 180,
            _lang=lambda: "ko", _render_icon_btn=lambda _b: None, _action_queue=mock.Mock(),
        )
        with mock.patch.object(hud_app, "refresh_all_silent", return_value={}) as refresh, mock.patch.object(
            hud_app, "log_refresh"
        ), mock.patch.object(hud_app.time, "time", return_value=NOW), mock.patch.object(
            hud_app.threading, "Thread", side_effect=lambda target, **_k: SimpleNamespace(start=target)
        ):
            hud_app.QuotaHUDApp._trigger_refresh(hud, auto=auto)
        return refresh.call_args.args[0]

    def test_auto_refresh_probes_only_stale_providers(self) -> None:
        self.assertEqual(self._run(auto=True), ["claude"])

    def test_manual_refresh_probes_everything(self) -> None:
        self.assertEqual(self._run(auto=False), ["antigravity", "claude"])


if __name__ == "__main__":
    unittest.main()
