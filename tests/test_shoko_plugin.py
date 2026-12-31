"""Tests for the optional Shoko Server v3 metadata refiner plugin (plugins/shoko)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "shoko"
MANIFEST_PATH = PLUGIN_DIR / "plugin.json"

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

try:
    import bazarr_plugin_sdk  # noqa: F401
    HAS_SDK = True
except Exception:
    HAS_SDK = False


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir


class ShokoManifestTests(unittest.TestCase):
    def test_manifest_is_valid_pure_python_extension(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        cli.validate_plugin_envelope(str(MANIFEST_PATH), manifest)
        self.assertEqual(manifest["id"], "shoko")
        self.assertEqual(manifest["kind"], "extension")
        self.assertEqual(manifest["kind_api"], "bazarr.extension.v1")
        self.assertEqual(manifest["dependencies"]["requirements"], [])
        self.assertEqual(sorted(manifest["permissions"]), ["data_dir", "network"])
        self.assertIn("metadata_refiner.v1", manifest["provides"])
        self.assertEqual(manifest["settings_page"]["origin_field"], "server_url")
        self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, PLUGIN_DIR))


@unittest.skipUnless(HAS_SDK, "requires bazarr-plugin-sdk >= 0.3.0")
class ShokoBehaviorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "shoko_data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.ctx = _FakeCtx(self.data_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_refine_multi_cour_episode_caches_in_data_dir_and_clears(self):
        from shoko import ShokoPlugin

        calls: list[tuple[str, str]] = []

        def fake_get(base_url: str, endpoint_path: str, *, api_key: str, timeout: float) -> Any:
            calls.append((base_url, endpoint_path))
            self.assertEqual(api_key, "shoko-secret-key")
            if endpoint_path.startswith("/api/v3/File/PathEndsWith/"):
                return [
                    {
                        "ID": 9001,
                        "SeriesIDs": [
                            {
                                "SeriesID": {"AniDB": 15449, "TvDB": [367147], "TMDB": {"Show": [95479]}},
                                "EpisodeIDs": [
                                    {
                                        "ID": 4201,
                                        "AniDB": {"ID": 229901, "EpisodeNumber": 17, "Type": "Normal"},
                                    }
                                ],
                            }
                        ],
                    }
                ]
            return []

        plugin = ShokoPlugin(http_get_json=fake_get)
        cfg = {
            "server_url": "http://shoko.local:8111/",
            "path_mappings": "/media/anime=/mnt/shoko/anime",
            "request_timeout_seconds": 5,
            "cache_ttl_hours": 24,
        }
        secrets = {"api_key": "shoko-secret-key"}
        req = {
            "op": "refine",
            "config": cfg,
            "secrets": secrets,
            "media": {
                "media_type": "episode",
                "path": "/media/anime/ShowA/ShowA - S02E05.mkv",
                "season": 2,
                "episode": 5,
            },
        }

        res1 = plugin.run(req, self.ctx)
        self.assertTrue(res1["ok"] and res1["matched"])
        self.assertFalse(res1["cached"])
        self.assertEqual(res1["identifiers"]["series_anidb_id"], 15449)
        self.assertEqual(res1["identifiers"]["series_anidb_episode_id"], 229901)
        self.assertEqual(res1["identifiers"]["series_anidb_episode_no"], 17)
        self.assertEqual(res1["identifiers"]["absolute_episode"], 17)
        self.assertEqual(res1["identifiers"]["tvdb_id"], 367147)
        self.assertEqual(res1["identifiers"]["tmdb_id"], 95479)
        self.assertEqual(len(calls), 1)

        # Second identical call hits SQLite cache inside data_dir with 0 HTTP calls.
        res2 = plugin.run(req, self.ctx)
        self.assertTrue(res2["ok"] and res2["matched"] and res2["cached"])
        self.assertEqual(res2["identifiers"], res1["identifiers"])
        self.assertEqual(len(calls), 1)

        # clear_cache action wipes cache and forces fresh lookup.
        clr = plugin.run_action("clear_cache", cfg, secrets, self.ctx)
        self.assertTrue(clr["ok"])
        self.assertEqual(clr["cleared"], 1)
        res3 = plugin.run(req, self.ctx)
        self.assertTrue(res3["ok"] and res3["matched"] and not res3["cached"])
        self.assertEqual(len(calls), 2)

    def test_refine_special_episode_and_followup_episode_anidb_fetch(self):
        from shoko import ShokoPlugin

        endpoints_seen: list[str] = []

        def fake_get(base_url: str, endpoint_path: str, *, api_key: str, timeout: float) -> Any:
            endpoints_seen.append(endpoint_path)
            if endpoint_path.startswith("/api/v3/File/PathEndsWith/"):
                return [
                    {
                        "ID": 77,
                        "SeriesIDs": [
                            {
                                "SeriesID": {"AniDB": 8800},
                                "EpisodeIDs": [{"ID": 555, "AniDB": 123456}],
                            }
                        ],
                    }
                ]
            if endpoint_path == "/api/v3/Episode/555/AniDB":
                return {"ID": 123456, "AnimeID": 8800, "EpisodeNumber": 2, "Type": "Special"}
            return []

        plugin = ShokoPlugin(http_get_json=fake_get)
        res = plugin.run(
            {
                "op": "refine",
                "config": {"server_url": "http://shoko.local:8111"},
                "secrets": {"api_key": "k"},
                "media": {
                    "media_type": "episode",
                    "path": "/anime/ShowB/Specials/ShowB - S00E02.mkv",
                    "season": 0,
                    "episode": 2,
                },
            },
            self.ctx,
        )
        self.assertTrue(res["ok"] and res["matched"])
        self.assertEqual(res["identifiers"]["series_anidb_id"], 8800)
        self.assertEqual(res["identifiers"]["series_anidb_episode_id"], 123456)
        self.assertEqual(res["identifiers"]["series_anidb_episode_no"], 2)
        self.assertNotIn("absolute_episode", res["identifiers"])
        self.assertNotIn("series_anidb_season_episode_offset", res["identifiers"])
        self.assertIn("/api/v3/Episode/555/AniDB", endpoints_seen)

    def test_unmapped_file_fails_open_and_auth_failure_is_not_cached_or_leaked(self):
        from shoko import ShokoHttpError, ShokoPlugin

        plugin_unmapped = ShokoPlugin(http_get_json=lambda *_a, **_kw: [])
        res = plugin_unmapped.run(
            {
                "op": "refine",
                "config": {"server_url": "http://shoko.local:8111"},
                "secrets": {"api_key": "secret-val"},
                "media": {"path": "/anime/Unknown/Ep01.mkv", "season": 1, "episode": 1},
            },
            self.ctx,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["matched"])
        self.assertEqual(res["identifiers"], {})

        auth_calls = 0

        def fake_401(*_a, **_kw):
            nonlocal auth_calls
            auth_calls += 1
            raise ShokoHttpError(401, "Shoko Server rejected the API key.")

        plugin_401 = ShokoPlugin(http_get_json=fake_401)
        req_401 = {
            "op": "refine",
            "config": {"server_url": "http://shoko.local:8111"},
            "secrets": {"api_key": "super-secret-token-999"},
            "media": {"path": "/anime/ShowC/Ep01.mkv", "season": 1, "episode": 1},
        }
        r1 = plugin_401.run(req_401, self.ctx)
        r2 = plugin_401.run(req_401, self.ctx)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["status"], 401)
        self.assertNotIn("super-secret-token-999", json.dumps(r1))
        # Auth failure must NEVER be cached (both calls hit Shoko).
        self.assertEqual(auth_calls, 2)
        self.assertFalse(r2["ok"])

    def test_url_validation_and_connection_test(self):
        from shoko import ShokoHttpError, ShokoPlugin, normalize_server_url

        self.assertEqual(normalize_server_url("http://shoko:8111/"), "http://shoko:8111")
        with self.assertRaises(ValueError):
            normalize_server_url("ftp://shoko:8111")
        with self.assertRaises(ValueError):
            normalize_server_url("http://user:pass@shoko:8111")

        def fake_ok(base_url: str, endpoint_path: str, *, api_key: str, timeout: float) -> Any:
            if endpoint_path == "/api/v3/Init/Version":
                return {"Server": {"Version": "5.1.0"}}
            if endpoint_path == "/api/v3/Dashboard/Stats":
                return {"FileCount": 42}
            raise ShokoHttpError(404, "not found")

        plugin = ShokoPlugin(http_get_json=fake_ok)
        ok_res = plugin.test({"server_url": "http://shoko:8111"}, {"api_key": "abc"}, self.ctx)
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["version"], "5.1.0")
        self.assertIn("5.1.0", ok_res["message"])

        bad_res = plugin.test({"server_url": "http://shoko:8111"}, {"api_key": ""}, self.ctx)
        self.assertFalse(bad_res["ok"])

    def test_same_origin_redirect_guard_and_path_mapping_suffixes(self):
        import urllib.request
        from shoko import (
            ShokoHttpError,
            _SameOriginRedirectHandler,
            build_lookup_suffixes,
            parse_path_mappings,
        )

        handler = _SameOriginRedirectHandler(("http", "shoko.local", 8111))
        req = urllib.request.Request("http://shoko.local:8111/api/v3/Init/Version", headers={"apikey": "secret"})
        with self.assertRaises(ShokoHttpError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        self.assertIn("cross-origin", ctx.exception.message.lower())

        mappings = parse_path_mappings("/media/anime=/mnt/shoko/anime; /tv=/data/tv")
        suffixes = build_lookup_suffixes(
            path="/media/anime/ShowX/../ShowX/Ep01.mkv",
            filename="Ep01.mkv",
            path_mappings=mappings,
        )
        self.assertIn("ShowX/Ep01.mkv", suffixes)
        self.assertIn("Ep01.mkv", suffixes)
        for s in suffixes:
            self.assertNotIn("..", s)

    def test_404_suffix_fallback_preserves_slash_and_multi_cour_offset_omits_bogus_absolute(self):
        from shoko import ShokoHttpError, ShokoPlugin

        requested_paths: list[str] = []

        def fake_get(base_url: str, endpoint_path: str, *, api_key: str, timeout: float) -> Any:
            requested_paths.append(endpoint_path)
            if "/DifferentFolder/" in endpoint_path:
                raise ShokoHttpError(404, "Shoko Server resource not found.")
            if endpoint_path.startswith("/api/v3/File/PathEndsWith/Part2Ep03.mkv"):
                return [
                    {
                        "ID": 8801,
                        "SeriesIDs": [
                            {
                                "SeriesID": {"AniDB": 19001},
                                "EpisodeIDs": [
                                    {
                                        "ID": 7701,
                                        "AniDB": {"ID": 300003, "EpisodeNumber": 3, "Type": "Normal"},
                                    }
                                ],
                            }
                        ],
                    }
                ]
            return []

        plugin = ShokoPlugin(http_get_json=fake_get)
        res = plugin.run(
            {
                "op": "refine",
                "config": {"server_url": "http://shoko.local:8111"},
                "secrets": {"api_key": "k"},
                "media": {
                    "media_type": "episode",
                    "path": "/anime/DifferentFolder/Part2Ep03.mkv",
                    "season": 1,
                    "episode": 15,
                },
            },
            self.ctx,
        )
        self.assertTrue(res["ok"] and res["matched"])
        # First request preserves "/" in 2-segment suffix (never %2F), returns 404, and falls back to bare filename.
        self.assertEqual(len(requested_paths), 2)
        self.assertIn("/DifferentFolder/Part2Ep03.mkv", requested_paths[0])
        self.assertNotIn("%2F", requested_paths[0])
        self.assertTrue(requested_paths[1].startswith("/api/v3/File/PathEndsWith/Part2Ep03.mkv"))
        # Multi-cour Part 2 (TVDB S01E15 -> AniDB Ep 3): offset=12, and relative Ep 3 must NOT be set as absolute_episode.
        self.assertEqual(res["identifiers"]["series_anidb_id"], 19001)
        self.assertEqual(res["identifiers"]["series_anidb_episode_id"], 300003)
        self.assertEqual(res["identifiers"]["series_anidb_episode_no"], 3)
        self.assertEqual(res["identifiers"]["series_anidb_season_episode_offset"], 12)
        self.assertNotIn("absolute_episode", res["identifiers"])


if __name__ == "__main__":
    unittest.main()
