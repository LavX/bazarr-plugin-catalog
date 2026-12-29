"""Tests for the CI unexpected-skip guard and plugin fallback exception logging."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_TESTS_SCRIPT = ROOT / "scripts" / "run_tests.py"


class CiSkipGuardTests(unittest.TestCase):
    def _run_with_temp_tests(self, source: str, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "test_sample.py").write_text(textwrap.dedent(source), encoding="utf-8")
            cmd = [sys.executable, "-B", str(RUN_TESTS_SCRIPT), "--start-dir", str(tdir), *(extra_args or [])]
            return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_unexpected_skip_fails_runner(self):
        proc = self._run_with_temp_tests(
            """
            import unittest

            class SampleTests(unittest.TestCase):
                def test_ok(self):
                    self.assertTrue(True)

                @unittest.skip("missing dep")
                def test_skipped(self):
                    pass
            """
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unexpected skipped test", proc.stderr)
        self.assertIn("test_sample.SampleTests.test_skipped", proc.stderr)

    def test_allowlisted_skip_succeeds(self):
        proc = self._run_with_temp_tests(
            """
            import unittest

            class SampleTests(unittest.TestCase):
                def test_ok(self):
                    self.assertTrue(True)

                @unittest.skip("intentional env gate")
                def test_skipped(self):
                    pass
            """,
            extra_args=["--allow-skip", "test_sample.SampleTests.test_skipped"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 allowlisted skip(s), 0 unexpected skips", proc.stdout)

    def test_zero_tests_fails_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [sys.executable, "-B", str(RUN_TESTS_SCRIPT), "--start-dir", tmp]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("executed 0 tests", proc.stderr)


class PluginFallbackLoggingTests(unittest.TestCase):
    def _load_module(self, plugin_dir: Path, filename: str, mod_name: str):
        if str(plugin_dir) not in sys.path:
            sys.path.insert(0, str(plugin_dir))
        spec = importlib.util.spec_from_file_location(mod_name, plugin_dir / filename)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_context_memory_logs_warning_on_job_enqueue_fallback(self):
        cm_dir = ROOT / "plugins" / "context_memory"
        mod = self._load_module(cm_dir, "context_memory.py", "cm_logging_test")
        plugin = mod.ContextMemoryStorePlugin()

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)

            class _FailingJobsCtx:
                def __init__(self) -> None:
                    self.data_dir = data_dir
                    self.temp_dir = data_dir / "tmp"
                    self.temp_dir.mkdir(parents=True, exist_ok=True)

                def host_call_sync(self, capability: str, payload=None, *, timeout=None, cancellable=True):
                    del timeout, cancellable
                    if capability == "host.jobs.v1":
                        raise RuntimeError("jobs capability unavailable")
                    if capability == "host.plugins.v1":
                        return {"plugins": []}
                    if capability == "host.media.v1":
                        return {"item": {"title": "Test Movie", "media_type": "movie", "tmdb_id": 42}}
                    return {}

            ctx = _FailingJobsCtx()
            with self.assertLogs("bazarr_plugin_sdk.plugin.context_memory", level="WARNING") as logs:
                res = plugin.enqueue_enrich({"target": {"media_type": "movie", "id": 1}}, ctx)
            self.assertIsInstance(res, dict)
            self.assertTrue(any("enrich_start" in line and "jobs capability unavailable" in line for line in logs.output))

    def test_context_sources_rosters_and_adapters_log_warning_on_fetch_error(self):
        cs_dir = ROOT / "plugins" / "context_sources"
        rosters = self._load_module(cs_dir, "cs_sports_rosters.py", "cs_rosters_logging_test")
        adapters = self._load_module(cs_dir, "cs_adapters.py", "cs_adapters_logging_test")

        class _BoomClient:
            def get_json(self, url: str, **_kwargs):
                raise RuntimeError(f"boom for {url}")

        class _PartialTsdbClient:
            class _Resp:
                def __init__(self, status: int, data: dict):
                    self.status = status
                    self.body = b"{}"
                    self._data = data

                def json(self):
                    return self._data

            def get_json(self, url: str, **_kwargs):
                if "search_all_teams.php" in url:
                    return self._Resp(
                        200,
                        {"teams": [{"idTeam": "10", "idLeague": "99", "strTeam": "Red Bull Racing", "strSport": "Motorsport"}]},
                    )
                raise RuntimeError(f"boom for {url}")

        with self.assertLogs("bazarr_plugin_sdk.plugin.context_sources.sports_rosters", level="WARNING") as logs:
            res = rosters.fetch_wikimedia_combat_card(_BoomClient(), "UFC 300")
        self.assertFalse(res["found"])
        self.assertTrue(any("combat card" in line and "boom" in line for line in logs.output))

        with self.assertLogs("bazarr_plugin_sdk.plugin.context_sources.adapters", level="WARNING") as logs:
            out = adapters.fetch_thesportsdb(
                _PartialTsdbClient(),
                {"title": "Formula 1", "sport": "Motorsport"},
            )
        self.assertTrue(out["found"])
        self.assertTrue(any("TheSportsDB" in line and "boom" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
