"""Comprehensive unit, adapter, and security tests for plugins/context_sources."""

from __future__ import annotations

import gzip
import importlib.util
import json
import sys
import unittest
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "context_sources"


def _load_context_sources():
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    spec = importlib.util.spec_from_file_location("context_sources_plugin_under_test", PLUGIN_DIR / "context_sources.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ContextSourcesManifestTests(unittest.TestCase):
    def test_manifest_is_valid_stateless_network_only_exact_hosts(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        cli.validate_plugin_envelope("plugins/context_sources/plugin.json", manifest)
        self.assertEqual(manifest["id"], "context_sources")
        self.assertEqual(manifest["kind"], "extension")
        self.assertEqual(manifest["kind_api"], "bazarr.extension.v1")
        self.assertEqual(manifest["min_host_version"], "2.8.3")
        self.assertEqual(manifest["min_sdk_version"], "0.3.0")
        self.assertEqual(manifest["permissions"], ["network"])
        self.assertNotIn("data_dir", manifest["permissions"])
        self.assertEqual(manifest["provides"], ["context_sources.v1"])
        self.assertEqual(
            sorted(manifest["endpoints"]),
            [
                "https://api.openai.com:443",
                "https://api.themoviedb.org:443",
                "https://api.wikimedia.org:443",
                "https://generativelanguage.googleapis.com:443",
                "https://graphql.anilist.co:443",
                "https://openrouter.ai:443",
                "https://www.thesportsdb.com:443",
                "https://www.wikidata.org:443",
            ],
        )
        self.assertEqual(manifest["dependencies"]["requirements"], [])
        self.assertEqual(manifest["requires"], [])
        self.assertNotIn("extends", manifest)
        self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, PLUGIN_DIR))


def _has_ext_sdk() -> bool:
    try:
        from bazarr_plugin_sdk import HostClient, PluginContext  # noqa: F401
        from bazarr_plugin_sdk.contributions import empty_contributions  # noqa: F401
        from bazarr_plugin_sdk.extension.v1 import ExtensionPlugin  # noqa: F401
        return True
    except Exception:
        return False


_HAS_EXT_SDK = _has_ext_sdk()


@unittest.skipUnless(_HAS_EXT_SDK, "requires bazarr-plugin-sdk >= 0.3.0")
class ContextSourcesSecurityAndAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_context_sources()

    def test_disallowed_hosts_and_wildcards_blocked(self):
        from cs_http import DisallowedHostError, HardenedHttpClient

        client = HardenedHttpClient(transport=lambda *a: (200, {}, b"{}"))
        for bad_url in (
            "https://evil.example.com/api",
            "https://en.wikipedia.org/wiki/The_Matrix",
            "https://starwars.fandom.com/api.php",
            "http://www.wikidata.org/w/api.php",
            "https://www.wikidata.org:8443/w/api.php",
            "http://127.0.0.1:8080/admin",
            "https://169.254.169.254/latest/meta-data/",
            "https://user:pass@www.wikidata.org/w/api.php",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(DisallowedHostError):
                    client.get_json(bad_url)

    def test_cross_host_redirect_blocked(self):
        from cs_http import CrossHostRedirectError, HardenedHttpClient

        def redirect_to_evil(_method, _scheme, _host, _port, _path, _headers, _body, _timeout):
            return 302, {"Location": "https://evil.example.com/steal"}, b""

        client = HardenedHttpClient(transport=redirect_to_evil)
        with self.assertRaises(CrossHostRedirectError):
            client.get_json("https://www.wikidata.org/w/api.php?action=query", allow_same_host_redirect=True)

        # Even redirecting from one allowlisted host to a DIFFERENT allowlisted host is blocked
        def redirect_cross_allowed(_method, _scheme, _host, _port, _path, _headers, _body, _timeout):
            return 301, {"Location": "https://api.wikimedia.org/core/v1/wikipedia/en/page/X"}, b""

        client2 = HardenedHttpClient(transport=redirect_cross_allowed)
        with self.assertRaises(CrossHostRedirectError):
            client2.get_json("https://www.wikidata.org/w/api.php?action=query", allow_same_host_redirect=True)

    def test_gzip_bomb_blocked_at_1_mib_decompressed(self):
        from cs_http import HardenedHttpClient, ResponseTooLargeError

        # 5 MiB of zeros compresses to ~5 KiB gzip payload, well under 1 MiB raw but > 1 MiB decompressed!
        bomb_gz = gzip.compress(b"A" * (5 * 1024 * 1024))
        self.assertLess(len(bomb_gz), 32 * 1024)

        def send_bomb(_method, _scheme, _host, _port, _path, _headers, _body, _timeout):
            return 200, {"Content-Encoding": "gzip"}, bomb_gz

        client = HardenedHttpClient(transport=send_bomb)
        with self.assertRaises(ResponseTooLargeError):
            client.get_json("https://www.wikidata.org/w/api.php?action=query")

    def test_wikidata_anilist_wikimedia_adapters_and_bundle_shape(self):
        from cs_http import USER_AGENT, HardenedHttpClient

        seen_user_agents: list[str] = []
        seen_hosts: list[str] = []

        def mock_transport(method, scheme, host, port, path, headers, body, timeout):
            del scheme, port, timeout
            seen_hosts.append(host)
            seen_user_agents.append(headers.get("User-Agent", ""))

            if host == "www.wikidata.org":
                if "list=search" in path and "haswbstatement%3AP345%3Dtt0133093" in path:
                    return 200, {}, json.dumps({"query": {"search": [{"title": "Q83495"}]}}).encode("utf-8")
                if "wbgetentities" in path and "ids=Q83495" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q83495": {
                                "labels": {"en": {"value": "The Matrix"}, "hu": {"value": "Mátrix"}},
                                "sitelinks": {"enwiki": {"title": "The Matrix"}},
                                "claims": {
                                    "P674": [{"mainsnak": {"datavalue": {"value": {"id": "Q174284"}}}}],
                                    "P840": [{"mainsnak": {"datavalue": {"value": {"id": "Q205456"}}}}],
                                    "P8729": [{"mainsnak": {"datavalue": {"value": "20458"}}}],
                                },
                            }
                        }
                    }).encode("utf-8")
                if "wbgetentities" in path and "Q174284" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q174284": {
                                "labels": {"en": {"value": "Neo"}, "hu": {"value": "Neo"}},
                                "aliases": {"en": [{"value": "Thomas Anderson"}]},
                                "claims": {"P21": [{"mainsnak": {"datavalue": {"value": {"id": "Q6581097"}}}}]},
                            },
                            "Q205456": {
                                "labels": {"en": {"value": "Zion"}, "hu": {"value": "Zion"}},
                                "claims": {},
                            },
                        }
                    }).encode("utf-8")

            if host == "graphql.anilist.co" and method == "POST":
                req = json.loads(body.decode("utf-8"))
                self.assertNotIn("alternativeSpoiler", req["query"])
                if req["variables"].get("id") == 20458:
                    return 200, {"X-RateLimit-Remaining": "50"}, json.dumps({
                        "data": {
                            "Media": {
                                "id": 20458,
                                "seasonYear": 2003,
                                "format": "OVA",
                                "title": {"romaji": "The Animatrix", "english": "The Animatrix", "native": "アニマトリックス"},
                                "characters": {
                                    "edges": [
                                        {
                                            "role": "MAIN",
                                            "node": {
                                                "id": 10,
                                                "gender": "Male",
                                                "name": {
                                                    "full": "Kid",
                                                    "native": "キッド",
                                                    "alternative": ["Karl Popper"],
                                                },
                                            },
                                        }
                                    ]
                                },
                            }
                        }
                    }).encode("utf-8")

            if host == "api.wikimedia.org" and "/core/v1/wikipedia/en/page/The_Matrix" in path:
                wikitext = (
                    "The Matrix is a simulated reality created by sentient machines to subdue humanity.\n\n"
                    "== Premise ==\n"
                    "Humanity is trapped inside a simulated world called the Matrix while rebels fight from Zion.\n\n"
                    "== Production ==\n"
                    "Filming began in Sydney in 1998 and cost $63 million.\n\n"
                    "== Box office ==\n"
                    "The Matrix grossed $467 million worldwide and won four Academy Awards.\n"
                )
                return 200, {}, json.dumps({"source": wikitext}).encode("utf-8")

            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=mock_transport))
        bundle = plugin.run(
            {
                "op": "fetch",
                "media": {"media_type": "movie", "imdb_id": "tt0133093", "title": "The Matrix", "title_key": "movie:imdb:tt0133093"},
                "target_lang": "hu",
                "options": {"sources": ["wikidata", "anilist", "wikimedia"], "include_wikimedia_prose": True, "season": 1},
            },
            None,
        )

        self.assertEqual(bundle["schema"], "bazarr.context_facts.v1")
        self.assertEqual(set(bundle["sources_used"]), {"wikidata", "anilist", "wikimedia"})
        # Compliant Robot-Policy User-Agent sent on every call
        self.assertTrue(all(ua == USER_AGENT for ua in seen_user_agents))
        # No SPARQL host queried!
        self.assertNotIn("query.wikidata.org", seen_hosts)

        names = {e["name"] for e in bundle["entities"]}
        self.assertIn("Neo", names)
        self.assertIn("Zion", names)
        self.assertIn("Kid", names)
        # Non-diegetic Production & Box office sections were stripped!
        headings = {s["heading"] for s in bundle["raw_sections"]}
        self.assertIn("Premise", headings)
        self.assertNotIn("Production", headings)
        self.assertNotIn("Box office", headings)
        self.assertTrue(all("grossed" not in c["summary"].lower() for c in bundle["fact_cards"]))

    def test_anilist_fuzzy_search_requires_confirmation(self):
        from cs_http import HardenedHttpClient

        def search_transport(_method, _scheme, host, _port, _path, _headers, body, _timeout):
            self.assertEqual(host, "graphql.anilist.co")
            return 200, {"X-RateLimit-Remaining": "40"}, json.dumps({
                "data": {
                    "Page": {
                        "media": [
                            {"id": 16498, "seasonYear": 2013, "format": "TV", "episodes": 25, "title": {"romaji": "Shingeki no Kyojin", "english": "Attack on Titan", "native": "進撃の巨人"}},
                            {"id": 20958, "seasonYear": 2017, "format": "TV", "episodes": 12, "title": {"romaji": "Shingeki no Kyojin Season 2", "english": "Attack on Titan Season 2", "native": "進撃の巨人 Season 2"}},
                        ]
                    }
                }
            }).encode("utf-8")

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=search_transport))
        bundle = plugin.run(
            {
                "op": "fetch",
                "media": {"media_type": "series", "title": "Attack on Titan"},
                "target_lang": "hu",
                "options": {"sources": ["anilist"], "confirm_fuzzy": False},
            },
            None,
        )
        self.assertEqual(bundle["entities"], [])
        self.assertEqual(len(bundle["fuzzy_candidates"]), 2)
        self.assertIn("anilist_confirmation_required", bundle["warnings"])

    def test_optional_tmdb_and_embedding_adapters(self):
        from cs_http import HardenedHttpClient

        def transport(method, _scheme, host, _port, path, headers, body, _timeout):
            if host == "api.themoviedb.org" and method == "GET":
                if "language=hu" in path:
                    return 200, {}, json.dumps({"id": 603, "title": "Mátrix"}).encode("utf-8")
                return 200, {}, json.dumps({
                    "id": 603,
                    "title": "The Matrix",
                    "credits": {"cast": [{"order": 0, "gender": 2, "character": "Neo"}]},
                    "external_ids": {"imdb_id": "tt0133093"},
                }).encode("utf-8")
            if host == "api.openai.com" and method == "POST":
                self.assertEqual(headers.get("Authorization"), "Bearer sk-test")
                req = json.loads(body.decode("utf-8"))
                return 200, {}, json.dumps({
                    "data": [
                        {"index": i, "embedding": [0.1, 0.2, 0.3, 0.4]}
                        for i in range(len(req["input"]))
                    ]
                }).encode("utf-8")
            if host == "generativelanguage.googleapis.com" and method == "POST":
                self.assertEqual(headers.get("x-goog-api-key"), "gm-test")
                req = json.loads(body.decode("utf-8"))
                return 200, {}, json.dumps({
                    "embeddings": [{"values": [0.5, 0.5, 0.5, 0.5]} for _ in req["requests"]]
                }).encode("utf-8")
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))

        # Status reflects disabled embeddings and enabled TMDB cleanly
        st = plugin.run(
            {"op": "status", "config": {"enable_tmdb": True}, "secrets": {"tmdb_api_key": "v3key"}},
            None,
        )
        self.assertTrue(st["ok"] and st["tmdb_configured"] and not st["embed_configured"])

        # Optional TMDB fetch
        res = plugin.run(
            {
                "op": "fetch",
                "config": {"enable_tmdb": True, "enable_wikidata": False, "enable_anilist": False},
                "secrets": {"tmdb_api_key": "v3key"},
                "media": {"media_type": "movie", "tmdb_id": 603, "title": "The Matrix"},
                "target_lang": "hu",
                "options": {"sources": ["tmdb"]},
            },
            None,
        )
        self.assertIn("tmdb", res["sources_used"])
        self.assertEqual(res["tmdb"]["localized_payload"]["title"], "Mátrix")

        # Disabled embeddings degrade gracefully
        no_emb = plugin.run({"op": "embed", "texts": ["hello"], "config": {"embed_provider": "none"}}, None)
        self.assertFalse(no_emb["available"])

        # OpenAI embeddings
        oa = plugin.run(
            {
                "op": "embed",
                "texts": ["Arrakis desert", "Fremen stillsuit"],
                "config": {"embed_provider": "openai", "embed_dimensions": 4},
                "secrets": {"embed_api_key": "sk-test"},
            },
            None,
        )
        self.assertTrue(oa["available"])
        self.assertEqual(len(oa["vectors"]), 2)
        self.assertEqual(oa["dimensions"], 4)

        # Gemini embeddings
        gm = plugin.run(
            {
                "op": "embed",
                "texts": ["Paul Atreides"],
                "config": {"embed_provider": "gemini", "embed_dimensions": 4},
                "secrets": {"embed_api_key": "gm-test"},
            },
            None,
        )
        self.assertTrue(gm["available"])
        self.assertEqual(gm["model"], "gemini:text-embedding-004")

    def test_wikidata_sports_and_thesportsdb_adapters_and_security(self):
        from cs_http import HardenedHttpClient

        seen_hosts: list[str] = []
        seen_paths: list[str] = []

        def sports_transport(_method, _scheme, host, _port, path, _headers, _body, _timeout):
            seen_hosts.append(host)
            seen_paths.append(path)
            if host == "www.wikidata.org":
                if "action=wbsearchentities" in path:
                    return 200, {}, json.dumps({"search": [{"id": "Q1968", "label": "Formula One"}]}).encode("utf-8")
                if "ids=Q1968" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q1968": {
                                "labels": {"en": {"value": "Formula One"}, "hu": {"value": "Formula–1"}},
                                "sitelinks": {"enwiki": {"title": "Formula One"}},
                                "claims": {
                                    "P1923": [{"mainsnak": {"datavalue": {"value": {"id": "Q169898"}}}}],
                                },
                            }
                        }
                    }).encode("utf-8")
                if "Q169898" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q169898": {
                                "labels": {"en": {"value": "Scuderia Ferrari"}, "hu": {"value": "Scuderia Ferrari"}},
                                "aliases": {"en": [{"value": "Ferrari"}]},
                            }
                        }
                    }).encode("utf-8")
            if host == "www.thesportsdb.com":
                self.assertIn("/api/v1/json/123/", path)  # Default public v1 test key "123" when secret blank
                return 200, {}, json.dumps({
                    "teams": [
                        {
                            "strTeam": "Red Bull Racing",
                            "strTeamShort": "RBR",
                            "strTeamAlternate": "Oracle Red Bull Racing, This alias is way too long and has far more than five words to pass, https://evil.example/inject",
                            "strLeague": "Formula 1",
                            "strStadium": "Silverstone Circuit",
                        }
                    ]
                }).encode("utf-8")
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=sports_transport))
        bundle = plugin.run(
            {
                "op": "fetch",
                "media": {"media_type": "sports", "title": "Formula 1", "title_key": "sports:league:1"},
                "target_lang": "hu",
            },
            None,
        )
        self.assertEqual(set(bundle["sources_used"]), {"wikidata", "thesportsdb"})
        # AniList and TMDB must NOT be queried for sports targets!
        self.assertNotIn("graphql.anilist.co", seen_hosts)
        self.assertNotIn("api.themoviedb.org", seen_hosts)
        ent_by_name = {e["name"]: e for e in bundle["entities"]}
        self.assertIn("Scuderia Ferrari", ent_by_name)
        self.assertIn("Red Bull Racing", ent_by_name)
        self.assertEqual(ent_by_name["Red Bull Racing"]["entity_type"], "team")
        self.assertIn("Silverstone Circuit", ent_by_name)
        self.assertEqual(ent_by_name["Silverstone Circuit"]["entity_type"], "venue")
        # Alias cap (<= 50 chars / <= 5 words / no URLs) stripped verbose & URL aliases!
        rbr_aliases = [a["surface_form"] for a in ent_by_name["Red Bull Racing"]["aliases"]]
        self.assertIn("RBR", rbr_aliases)
        self.assertIn("Oracle Red Bull Racing", rbr_aliases)
        self.assertTrue(all("http" not in a and len(a.split()) <= 5 for a in rbr_aliases))

    def test_strip_wiki_markup_nested_file_blocks(self):
        from cs_adapters import _strip_wiki_markup

        raw = (
            "[[File:F1_car.jpg|thumb|A [[2024 Formula One World Championship|2024]] race at [[Silverstone Circuit|Silverstone]]]]\n"
            "[[Image:Podium.png|right|[[Max Verstappen]] celebrating]]\n"
            "'''Formula One''' ('''F1''') is the highest class of worldwide racing. ]]\n"
            "Stray [[ brackets ]] should never leak."
        )
        cleaned = _strip_wiki_markup(raw)
        self.assertNotIn("[[", cleaned)
        self.assertNotIn("]]", cleaned)
        self.assertNotIn("F1_car.jpg", cleaned)
        self.assertNotIn("Silverstone", cleaned)
        self.assertTrue(cleaned.startswith("Formula One (F1) is the highest class of worldwide racing."))
        self.assertIn("Stray brackets should never leak.", cleaned)

    def test_sports_year_aware_enrichment_tags_season_correctly(self):
        seen_paths: list[str] = []

        def transport(_method, _scheme, host, _port, path, _headers, _body, _timeout):
            seen_paths.append(f"{host}{path}")
            if host == "www.wikidata.org":
                if "action=wbsearchentities" in path and "2024" in path:
                    return 200, {}, json.dumps({"search": [{"id": "Q115942024"}]}).encode()
                if "action=wbsearchentities" in path:
                    return 200, {}, json.dumps({"search": [{"id": "Q1968"}]}).encode()
                if "ids=Q1968" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q1968": {
                                "labels": {"en": {"value": "Formula One"}},
                                "aliases": {"en": [{"value": "F1"}]},
                                "claims": {"P664": [{"mainsnak": {"datavalue": {"value": {"id": "Q179412"}}}}]},
                                "sitelinks": {"enwiki": {"title": "Formula One"}},
                            }
                        }
                    }).encode()
                if "ids=Q115942024" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q115942024": {
                                "claims": {"P710": [{"mainsnak": {"datavalue": {"value": {"id": "Q9992024"}}}}]},
                            }
                        }
                    }).encode()
                if "wbgetentities" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q179412": {"labels": {"en": {"value": "FIA"}}, "aliases": {}, "claims": {}},
                            "Q9992024": {
                                "labels": {"en": {"value": "Sergio Perez"}},
                                "aliases": {},
                                "claims": {"P21": [{"mainsnak": {"datavalue": {"value": {"id": "Q6581097"}}}}]},
                            },
                        }
                    }).encode()
            if host == "www.thesportsdb.com":
                if "search_all_teams.php" in path:
                    return 200, {}, json.dumps({
                        "teams": [
                            {
                                "idTeam": "101",
                                "idLeague": "4370",
                                "strTeam": "Red Bull Racing",
                                "strStadium": "Milton Keynes Factory",
                            },
                            {
                                "idTeam": "102",
                                "idLeague": "4370",
                                "strTeam": "Mercedes-AMG PETRONAS Formula One Team",
                                "strStadium": "Mercedes-AMG PETRONAS F1 Team",
                            },
                        ]
                    }).encode()
                if "lookup_all_players.php" in path:
                    return 200, {}, json.dumps({
                        "player": [{"strPlayer": "Max Verstappen", "strPosition": "Driver", "strGender": "Male"}]
                    }).encode()
                return 200, {}, b"{}"
            return 404, {}, b"{}"

        from datetime import datetime, timezone
        from cs_http import HardenedHttpClient

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))
        bundle = plugin.fetch_bundle(
            {"media_type": "sports", "entity": "league", "title": "Formula 1"},
            "en",
            {"sources": ["wikidata", "thesportsdb"], "season": 2024},
        )
        self.assertTrue(any("2024" in p and "wbsearchentities" in p for p in seen_paths))
        by_name = {e["name"]: e for e in bundle["entities"]}
        current_year = datetime.now(timezone.utc).year
        self.assertEqual(by_name["Formula One"]["season"], 0)
        self.assertEqual(by_name["FIA"]["season"], 0)
        self.assertEqual(by_name["Sergio Perez"]["season"], 2024)
        self.assertEqual(by_name["Sergio Perez"]["gender"], "male")
        # TheSportsDB is current-roster-only: ALWAYS tag with current_year (never 0, never past year) + emit warning!
        self.assertEqual(by_name["Red Bull Racing"]["season"], current_year)
        self.assertEqual(by_name["Max Verstappen"]["season"], current_year)
        self.assertIn("thesportsdb_current_roster_only", bundle["warnings"])
        # Team factory/HQ and team-name-as-stadium must NOT be imported as venues!
        self.assertNotIn("Milton Keynes Factory", by_name)
        self.assertNotIn("Mercedes-AMG PETRONAS F1 Team", by_name)

        # Genuine stadiums/circuits embedding team names MUST be allowed!
        from cs_adapters import _is_team_hq_venue
        self.assertFalse(_is_team_hq_venue("Red Bull Ring", "Red Bull Racing"))
        self.assertFalse(_is_team_hq_venue("Yankee Stadium", "New York Yankees"))
        self.assertTrue(_is_team_hq_venue("Mercedes-AMG PETRONAS F1 Team", "Mercedes-AMG PETRONAS Formula One Team"))

        # Local Source Series (media_type="source", source_kind="show") routes to TV endpoints in Wikidata & TMDB!
        from cs_adapters import _is_tv_media
        self.assertTrue(_is_tv_media({"media_type": "source", "source_kind": "show"}))
        self.assertTrue(_is_tv_media({"media_type": "source", "source_kind": "episode"}))
        self.assertFalse(_is_tv_media({"media_type": "source", "source_kind": "movie"}))

    def test_wikipedia_glossary_parser_and_wikidata_batch_lookup(self):
        from cs_adapters import parse_wikipedia_glossary
        from cs_http import HardenedHttpClient

        sample_wikitext = """
== A ==
{{term|Apex}}
{{defn|The innermost point of a [[racing line]] through a corner.}}
{{term|[[Drag reduction system|DRS]]}}
{{defn|Movable rear wing flap that reduces aerodynamic drag.}}

== P ==
; [[Pit stop|Pit stop]]
: A pause in a race to refuel, change tyres, or repair a car.
; [[Slipstream (aerodynamics)|Slipstream]]
: Driving closely behind another vehicle to reduce drag.

== S ==
* '''[[Safety car]]''' - A car that limits the speed of competing vehicles during caution periods.
* '''VSC''' - Virtual Safety Car period.
"""
        parsed = parse_wikipedia_glossary(sample_wikitext, max_candidates=10)
        by_term = {p["term"]: p for p in parsed}
        self.assertIn("Apex", by_term)
        self.assertIn("DRS", by_term)
        self.assertIn("Pit stop", by_term)
        self.assertIn("Slipstream", by_term)
        self.assertIn("Safety car", by_term)
        self.assertIn("VSC", by_term)
        self.assertEqual(by_term["DRS"]["article"], "Drag reduction system")
        self.assertEqual(by_term["Slipstream"]["article"], "Slipstream (aerodynamics)")
        self.assertIn("innermost point", by_term["Apex"]["note"])

        seen_requests: list[tuple[str, str]] = []

        def transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            seen_requests.append((host, path))
            if host == "api.wikimedia.org":
                if "/search/title" in path:
                    if "Formula" in path or "motorsport" in path.lower():
                        return 200, {}, json.dumps({
                            "pages": [
                                {"key": "Glossary_of_unrelated_cooking", "title": "Glossary of unrelated cooking", "description": "Cooking"},
                                {"key": "Glossary_of_motorsport_terms", "title": "Glossary of motorsport terms", "description": "Motorsport terminology"},
                            ]
                        }).encode()
                    return 200, {}, json.dumps({"pages": []}).encode()
                if "/page/Glossary_of_motorsport_terms" in path:
                    return 200, {}, json.dumps({
                        "title": "Glossary of motorsport terms",
                        "source": sample_wikitext,
                    }).encode()
            if host == "www.wikidata.org" and "wbgetentities" in path:
                return 200, {}, json.dumps({
                    "entities": {
                        "Q1001": {
                            "id": "Q1001",
                            "sitelinks": {"enwiki": {"title": "Pit stop"}},
                            "labels": {"en": {"value": "pit stop"}, "hu": {"value": "bokszkiállás"}},
                        },
                        "Q1002": {
                            "id": "Q1002",
                            "sitelinks": {"enwiki": {"title": "Safety car"}},
                            "labels": {"en": {"value": "safety car"}, "hu": {"value": "biztonsági autó"}},
                        },
                    }
                }).encode()
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))
        bundle = plugin.fetch_bundle(
            {"media_type": "sports", "entity": "league", "title": "Formula 1", "sport": "Motorsport"},
            "hu",
            {"sources": ["glossary"], "source_lang": "en"},
        )
        self.assertIn("glossary", bundle["sources_used"])
        gl_by_src = {g["source_term"]: g for g in bundle["glossary"]}
        self.assertIn("Pit stop", gl_by_src)
        self.assertEqual(gl_by_src["Pit stop"]["target_term"], "bokszkiállás")
        self.assertFalse(gl_by_src["Pit stop"]["dnt"])
        self.assertEqual(gl_by_src["Pit stop"]["trust_tier"], "candidate")
        self.assertEqual(gl_by_src["Pit stop"]["origin"], "external_glossary")
        self.assertEqual(gl_by_src["Pit stop"]["source_kind"], "wikipedia_glossary")

        self.assertIn("Safety car", gl_by_src)
        self.assertEqual(gl_by_src["Safety car"]["target_term"], "biztonsági autó")

        # Acronym DNT detection
        self.assertIn("DRS", gl_by_src)
        self.assertTrue(gl_by_src["DRS"]["dnt"])
        self.assertEqual(gl_by_src["DRS"]["target_term"], "DRS")
        self.assertIn("VSC", gl_by_src)
        self.assertTrue(gl_by_src["VSC"]["dnt"])

        # Unrelated page rejection
        unrelated_bundle = plugin.fetch_bundle(
            {"media_type": "movie", "title": "Zyxwvu Nonexistent Film"},
            "hu",
            {"sources": ["glossary"], "source_lang": "en"},
        )
        self.assertEqual(unrelated_bundle["glossary"], [])
        self.assertIn("glossary_page_not_found", unrelated_bundle["warnings"])

    def test_wikidata_p161_p453_character_roles_and_wikimedia_cast_parser(self):
        from cs_adapters import parse_wikimedia_cast_entities
        from cs_http import HardenedHttpClient

        # 1. Wikimedia cast parser: Main/Recurring bullets, quoted nicknames, semicolon parentheticals, reject Casting & prose
        sample_wiki = """
== Synopsis ==
Altered Carbon is set in a future where consciousness is stored in cortical stacks.

== Cast ==
=== Main ===
* [[Joel Kinnaman]] (season 1 (main); season 2 (guest)) and [[Anthony Mackie]] (season 2) as [[Takeshi Kovacs|Takeshi "Tak" Kovacs]], the last Envoy.
* [[Martha Higareda]] as Kristin Ortega (season 1; guest season 2), a lieutenant in the Bay City Police Department.
* [[James Purefoy]] as Laurens Bancroft (season 1), one of the wealthiest men alive.
* [[Dichen Lachman]] as Reileen Kawahara / Gina, Kovacs's sister.
* [[Chris Judge]] as Teal'c and Bra'tac, Jaffa warriors.
* [[Jane Doe]] (credited as Johnny D) as [[O'Neill]] / [[O'Connor]], a commander.
* [[Actor Five]] (also known as "The Rock") as Luke Hobbs, a federal agent.
* Serves as Chief Inspector, overseeing the case.
* Also known as New York City, the main setting.
* Random bullet without role separator should be skipped.
* Actor X as a mysterious unnamed background guard who walks past.

=== Recurring ===
* Chris Conner as Edgar Poe (seasons 1-2), an AI hotel proprietor.

== Casting ==
* Producer Note as Not A Real Character, should be dropped because section is Casting.
"""
        cast_ents = parse_wikimedia_cast_entities(sample_wiki, page_url="https://en.wikipedia.org/wiki/Altered_Carbon")
        by_name = {e["name"]: e for e in cast_ents}
        self.assertIn("Takeshi Kovacs", by_name)
        self.assertIn("Tak", [a["surface_form"] for a in by_name["Takeshi Kovacs"]["aliases"]])
        self.assertIn("Kristin Ortega", by_name)
        self.assertNotIn("(", by_name["Kristin Ortega"]["name"])
        self.assertIn("Laurens Bancroft", by_name)
        self.assertIn("Edgar Poe", by_name)
        # Dual slash split -> primary + alias
        self.assertIn("Reileen Kawahara", by_name)
        self.assertIn("Gina", [a["surface_form"] for a in by_name["Reileen Kawahara"]["aliases"]])
        # Apostrophes never mangled + "and" split into separate entities
        self.assertIn("Teal'c", by_name)
        self.assertIn("Bra'tac", by_name)
        self.assertIn("O'Neill", by_name)
        self.assertIn("O'Connor", [a["surface_form"] for a in by_name["O'Neill"]["aliases"]])
        # Parenthetical "(credited as ...)" / "(also known as ...)" stripped before " as "
        self.assertIn("Luke Hobbs", by_name)
        self.assertNotIn("Johnny D", by_name)
        # Prose bullets rejected
        self.assertNotIn("Chief Inspector", by_name)
        self.assertNotIn("New York City", by_name)
        self.assertNotIn("Not A Real Character", by_name)
        # Strictly quarantined as candidate / external_prose
        self.assertEqual(by_name["Takeshi Kovacs"]["source_kind"], "wikimedia_cast")
        self.assertEqual(by_name["Takeshi Kovacs"]["trust_tier"], "candidate")
        self.assertEqual(by_name["Takeshi Kovacs"]["origin"], "external_prose")

        # 2. Wikidata P161 -> qualifiers.P453 character extraction with localized label + gender + dedup + P840/P1080 reservation
        many_cast_claims = [
            {
                "mainsnak": {"datavalue": {"value": {"id": f"Q900{i}"}}},
                "qualifiers": {"P453": [{"datavalue": {"value": {"id": f"Q76781{i:02d}"}}}]},
            }
            for i in range(35)
        ]
        # Duplicate Q7678100 to verify dedup
        many_cast_claims.append({
            "mainsnak": {"datavalue": {"value": {"id": "Q999999"}}},
            "qualifiers": {"P453": [{"datavalue": {"value": {"id": "Q7678100"}}}]},
        })

        def transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org":
                if "list=search" in path:
                    return 200, {}, json.dumps({"query": {"search": [{"title": "Q22906308"}]}}).encode()
                if "ids=Q22906308" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q22906308": {
                                "id": "Q22906308",
                                "sitelinks": {"enwiki": {"title": "Altered Carbon (TV series)"}},
                                "claims": {
                                    "P161": many_cast_claims,
                                    "P840": [{"mainsnak": {"datavalue": {"value": {"id": "Q840001"}}}}],
                                    "P1080": [{"mainsnak": {"datavalue": {"value": {"id": "Q1080001"}}}}],
                                },
                            }
                        }
                    }).encode()
                if "action=wbgetentities" in path:
                    ents = {
                        "Q7678100": {
                            "id": "Q7678100",
                            "labels": {"en": {"value": "Takeshi Kovacs"}, "hu": {"value": "Takeshi Kovács"}},
                            "aliases": {"en": [{"value": "Tak"}]},
                            "claims": {"P21": [{"mainsnak": {"datavalue": {"value": {"id": "Q6581097"}}}}]},
                        },
                        "Q840001": {
                            "id": "Q840001",
                            "labels": {"en": {"value": "Bay City"}},
                            "aliases": {},
                            "claims": {},
                        },
                        "Q1080001": {
                            "id": "Q1080001",
                            "labels": {"en": {"value": "Altered Carbon universe"}},
                            "aliases": {},
                            "claims": {},
                        },
                    }
                    return 200, {}, json.dumps({"entities": ents}).encode()
            if host == "api.wikimedia.org" and "/page/Altered_Carbon" in path:
                return 200, {}, json.dumps({"title": "Altered Carbon (TV series)", "source": sample_wiki}).encode()
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))
        bundle = plugin.fetch_bundle(
            {"media_type": "series", "title": "Altered Carbon", "imdb_id": "tt2261227"},
            "hu",
            {"sources": ["wikidata", "wikimedia"], "include_wikimedia_prose": True, "source_lang": "en"},
        )
        wd_ents = {e["name"]: e for e in bundle["entities"] if e.get("source_kind") == "wikidata"}
        self.assertIn("Takeshi Kovacs", wd_ents)
        self.assertEqual(wd_ents["Takeshi Kovacs"]["gender"], "male")
        self.assertGreaterEqual(wd_ents["Takeshi Kovacs"]["prominence"], 15.0)
        self.assertLessEqual(wd_ents["Takeshi Kovacs"]["prominence"], 35.0)
        # P840 location and P1080 universe MUST survive even with 35+ P161->P453 cast roles!
        self.assertIn("Bay City", wd_ents)
        self.assertEqual(wd_ents["Bay City"]["entity_type"], "place")
        self.assertIn("Altered Carbon universe", wd_ents)
        self.assertTrue(any(g["source_term"] == "Takeshi Kovacs" and g["target_term"] == "Takeshi Kovács" for g in bundle["glossary"]))
        wm_ents = [e for e in bundle["entities"] if e.get("source_kind") == "wikimedia_cast"]
        self.assertGreaterEqual(len(wm_ents), 7)
        self.assertTrue(all(e["trust_tier"] == "candidate" for e in wm_ents))
        # Verify Main vs Recurring billing prominence ordering from parse_wikimedia_cast_entities.
        wm_by_name = {e["name"]: e for e in wm_ents}
        self.assertGreaterEqual(wm_by_name["Takeshi Kovacs"]["prominence"], 20.0)
        self.assertLessEqual(wm_by_name["Takeshi Kovacs"]["prominence"], 40.0)
        self.assertGreater(wm_by_name["Takeshi Kovacs"]["prominence"], wm_by_name["Edgar Poe"]["prominence"])
        self.assertLessEqual(wm_by_name["Edgar Poe"]["prominence"], 6.0)

    def test_wikidata_oversized_claims_recovery_non_english_sitelink_and_multilingual_cast(self):
        from cs_adapters import parse_wikimedia_cast_entities
        from cs_http import HardenedHttpClient

        # 1. ResponseTooLargeError recovery in fetch_wikidata (P144 + linked person claims + non-person never fetches claims)
        claims_calls: list[str] = []
        huge_body = b"x" * (1024 * 1024 + 512)

        def transport_oversized(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org":
                if "list=search" in path:
                    return 200, {}, json.dumps({"query": {"search": [{"title": "Q500001"}]}}).encode()
                if "ids=Q500001" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q500001": {
                                "id": "Q500001",
                                "sitelinks": {"huwiki": {"title": "Szabadság – Különjárat"}},
                                "claims": {
                                    "P674": [
                                        {"mainsnak": {"datavalue": {"value": {"id": "Q101"}}}},
                                        {"mainsnak": {"datavalue": {"value": {"id": "Q102"}}}},
                                    ],
                                    "P144": [{"mainsnak": {"datavalue": {"value": {"id": "Q999"}}}}],
                                    "P840": [{"mainsnak": {"datavalue": {"value": {"id": "Q201"}}}}],
                                },
                            }
                        }
                    }).encode()
                if "props=claims" in path:
                    claims_calls.append(path)
                    # P144 oversized source work + Q101 oversized historical figure trigger >1 MiB cap.
                    if "Q999" in path or "Q101" in path:
                        return 200, {}, huge_body
                    if "ids=Q102" in path:
                        return 200, {}, json.dumps({
                            "entities": {
                                "Q102": {
                                    "id": "Q102",
                                    "claims": {"P21": [{"mainsnak": {"datavalue": {"value": {"id": "Q6581072"}}}}]},
                                }
                            }
                        }).encode()
                if "props=labels%7Caliases" in path or "props=labels|aliases" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q101": {"id": "Q101", "labels": {"en": {"value": "Franz Joseph I"}}, "aliases": {}},
                            "Q102": {"id": "Q102", "labels": {"en": {"value": "Elisabeth of Austria"}}, "aliases": {}},
                            "Q201": {"id": "Q201", "labels": {"en": {"value": "Vienna"}}, "aliases": {}},
                        }
                    }).encode()
            if host == "api.wikimedia.org" and "/wikipedia/hu/page/" in path:
                hu_wiki = """
== Cselekmény ==
A történet 1956-ban játszódik Budapesten, amikor egy csapat fiatal elhatározza, hogy eltérít egy repülőgépet.

=== Szereplők ===
* Misi: [[Varju Kálmán]]
* Pacek: [[Lengyel Tamás (színművész)|Lengyel Tamás]]
* Ávós 1.: [[Valaki Más]]

=== Alkotók ===
* Rendező: [[Fazakas Péter]]
"""
                return 200, {}, json.dumps({"title": "Szabadság – Különjárat", "source": hu_wiki}).encode()
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport_oversized))
        bundle = plugin.fetch_bundle(
            {"media_type": "movie", "title": "Szabadság - Különjárat", "imdb_id": "tt2818916"},
            "en",
            {"sources": ["wikidata", "wikimedia"], "include_wikimedia_prose": True, "source_lang": "hu"},
        )
        # Wikidata MUST survive oversized P144 + Q101 claims and return entities + sitelink -> hu Wikipedia!
        wd_ents = {e["name"]: e for e in bundle["entities"] if e.get("source_kind") == "wikidata"}
        self.assertIn("Franz Joseph I", wd_ents)
        self.assertIn("Elisabeth of Austria", wd_ents)
        self.assertEqual(wd_ents["Elisabeth of Austria"]["gender"], "female")
        self.assertIn("Vienna", wd_ents)
        # Non-person place Q201 MUST NEVER request props=claims.
        self.assertFalse(any("Q201" in call for call in claims_calls))
        # Non-English hu sitelink fallback fetched hu Wikipedia and parsed Hungarian Szereplők!
        wm_ents = {e["name"]: e for e in bundle["entities"] if e.get("source_kind") == "wikimedia_cast"}
        self.assertIn("Misi", wm_ents)
        self.assertIn("Pacek", wm_ents)
        self.assertEqual(wm_ents["Misi"]["aliases"][0]["lang"], "hu")
        self.assertNotIn("Ávós 1.", wm_ents)
        self.assertNotIn("Rendező", wm_ents)
        self.assertIn("wikimedia", bundle["sources_used"])

        # 2. Multilingual cast sections: German (als), Spanish (como), French (Distribution + dans le rôle de), crew excluded.
        de_wiki = """
== Besetzung ==
* Devrim Lingnau als Elisabeth von Österreich, Kaiserin
* Philip Froissant als Franz Joseph I., Kaiser

== Produktion ==
* Produzent als Ignorieren Sie Dies
"""
        de_ents = {e["name"]: e for e in parse_wikimedia_cast_entities(de_wiki, wiki_lang="de")}
        self.assertIn("Elisabeth von Österreich", de_ents)
        self.assertIn("Franz Joseph I", de_ents)
        self.assertEqual(de_ents["Elisabeth von Österreich"]["aliases"][0]["lang"], "de")
        self.assertNotIn("Ignorieren Sie Dies", de_ents)

        es_wiki = """
== Reparto ==
* Úrsula Corberó como Silene Oliveira / Tokio, narradora
* Álvaro Morte como Sergio Marquina / El Profesor

== Equipo técnico ==
* Director como No Incluir
"""
        es_ents = {e["name"]: e for e in parse_wikimedia_cast_entities(es_wiki, wiki_lang="es")}
        self.assertIn("Silene Oliveira", es_ents)
        self.assertIn("Sergio Marquina", es_ents)
        self.assertEqual(es_ents["Silene Oliveira"]["aliases"][0]["lang"], "es")
        self.assertNotIn("No Incluir", es_ents)

        fr_wiki = """
== Distribution ==
* Omar Sy dans le rôle de Assane Diop, gentleman cambrioleur
* Ludivine Sagnier en tant que Claire Laurent
* [[Álvaro Morte]] : Sergio Marquina, dit « le Professeur »

== Équipe technique ==
* Réalisateur dans le rôle de Ignorer
"""
        fr_ents = {e["name"]: e for e in parse_wikimedia_cast_entities(fr_wiki, wiki_lang="fr")}
        self.assertIn("Assane Diop", fr_ents)
        self.assertIn("Claire Laurent", fr_ents)
        self.assertIn("Sergio Marquina", fr_ents)
        self.assertNotIn("Álvaro Morte", fr_ents)
        self.assertEqual(fr_ents["Assane Diop"]["aliases"][0]["lang"], "fr")
        self.assertNotIn("Ignorer", fr_ents)

        # 3. English colon cast labels MUST NOT produce fake characters, and Hungarian 'ifj.' actors work.
        en_colon_wiki = """
== Cast ==
* Main Cast: [[Joel Kinnaman]], [[Martha Higareda]]
* Created by: [[Laeta Kalogridis]]
* Narrator: [[Morgan Freeman]]
"""
        self.assertEqual(parse_wikimedia_cast_entities(en_colon_wiki, wiki_lang="en"), [])

        hu_ifj_wiki = """
=== Szereplők ===
* Misi: [[ifj. Vidnyánszky Attila]]
* Főszerepben: [[Varju Kálmán]]
"""
        hu_ifj_ents = {e["name"]: e for e in parse_wikimedia_cast_entities(hu_ifj_wiki, wiki_lang="hu")}
        self.assertIn("Misi", hu_ifj_ents)
        self.assertNotIn("Főszerepben", hu_ifj_ents)

        # 4. huwiki sitelink preserved even when source_lang="en" & target_lang="en", and HTTP 429 propagates RateLimitedError.
        from cs_adapters import fetch_wikidata
        from cs_http import RateLimitedError

        wd_calls: list[str] = []

        def transport_hu_sitelink_only(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            wd_calls.append(path)
            if "list=search" in path:
                return 200, {}, json.dumps({"query": {"search": [{"title": "Q500001"}]}}).encode()
            if "ids=Q500001" in path:
                return 200, {}, json.dumps({
                    "entities": {
                        "Q500001": {
                            "id": "Q500001",
                            "sitelinks": {
                                "huwiki": {"title": "Szabadság – Különjárat"},
                                "commonswiki": {"title": "Category:Ignore"},
                            },
                            "claims": {},
                        }
                    }
                }).encode()
            return 404, {}, b"{}"

        wd_only = fetch_wikidata(
            HardenedHttpClient(transport=transport_hu_sitelink_only),
            {"media_type": "movie", "imdb_id": "tt2818916"},
            source_lang="en",
            target_lang="en",
        )
        self.assertEqual(wd_only["sitelinks"], {"hu": "Szabadság – Különjárat"})

        rate_calls: list[str] = []

        def transport_429_on_linked(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            rate_calls.append(path)
            if "list=search" in path:
                return 200, {}, json.dumps({"query": {"search": [{"title": "Q500001"}]}}).encode()
            if "ids=Q500001" in path:
                return 200, {}, json.dumps({
                    "entities": {
                        "Q500001": {
                            "id": "Q500001",
                            "sitelinks": {},
                            "claims": {
                                "P674": [{"mainsnak": {"datavalue": {"value": {"id": f"Q10{i}"}}}} for i in range(20)],
                            },
                        }
                    }
                }).encode()
            return 429, {"Retry-After": "12"}, b"rate limited"

        with self.assertRaises(RateLimitedError):
            fetch_wikidata(
                HardenedHttpClient(transport=transport_429_on_linked),
                {"media_type": "movie", "imdb_id": "tt2818916"},
                source_lang="en",
                target_lang="en",
            )
        # Must stop on the first 429 instead of continuing to fire remaining chunks!
        self.assertEqual(len(rate_calls), 3)

    def test_thesportsdb_match_aware_team_and_player_prioritization(self):
        from cs_http import HardenedHttpClient

        roster_calls: list[str] = []
        teams_payload = {
            "teams": [
                {"idTeam": "1", "strTeam": "Anaheim Ducks", "strTeamShort": "ANA", "idLeague": "4380", "strLeague": "NHL", "strStadium": "Honda Center"},
                {"idTeam": "2", "strTeam": "Boston Bruins", "strTeamShort": "BOS", "idLeague": "4380", "strLeague": "NHL", "strStadium": "TD Garden"},
                {"idTeam": "15", "strTeam": "Minnesota Wild", "strTeamShort": "MIN", "idLeague": "4380", "strLeague": "NHL", "strStadium": "Xcel Energy Center"},
                {"idTeam": "26", "strTeam": "San Jose Sharks", "strTeamShort": "SJS", "idLeague": "4380", "strLeague": "NHL", "strStadium": "SAP Center"},
            ]
        }

        def transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            if "search_all_teams.php" in path:
                return 200, {}, json.dumps(teams_payload).encode()
            if "lookup_all_players.php" in path:
                roster_calls.append(path)
                if "id=26" in path:
                    return 200, {}, json.dumps({
                        "player": [{"strPlayer": f"Sharks Player {i}", "strPosition": "Center", "strGender": "Male"} for i in range(1, 22)]
                    }).encode()
                if "id=15" in path:
                    return 200, {}, json.dumps({
                        "player": [{"strPlayer": f"Wild Player {i}", "strPosition": "Wing", "strGender": "Male"} for i in range(1, 18)]
                    }).encode()
                return 200, {}, json.dumps({"player": [{"strPlayer": "Unrelated Player", "strPosition": "Center"}]}).encode()
            if "lookupleague.php" in path:
                return 200, {}, json.dumps({"leagues": []}).encode()
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))
        bundle = plugin.fetch_bundle(
            {
                "media_type": "sports_event",
                "title": "NHL",
                "event_title": "NHL 2025 San Jose Sharks vs Minnesota Wild",
            },
            "hu",
            {"sources": ["thesportsdb"], "source_lang": "en"},
        )
        # Only the 2 matched playing teams (id=26 and id=15) should have roster lookups!
        self.assertEqual(len(roster_calls), 2)
        self.assertTrue(any("id=26" in c for c in roster_calls))
        self.assertTrue(any("id=15" in c for c in roster_calls))
        by_name = {e["name"]: e for e in bundle["entities"]}
        self.assertEqual(by_name["San Jose Sharks"]["prominence"], 40.0)
        self.assertEqual(by_name["Minnesota Wild"]["prominence"], 40.0)
        self.assertEqual(by_name["Anaheim Ducks"]["prominence"], 10.0)
        # Up to 25 players fetched for matched teams with prominence 35.0..20.0.
        self.assertIn("Sharks Player 20", by_name)
        self.assertGreaterEqual(by_name["Sharks Player 1"]["prominence"], 34.0)
        self.assertIn("Wild Player 15", by_name)
        self.assertNotIn("Unrelated Player", by_name)

        # False-positive acronym & generic-word guards in _team_matches_event_title.
        from cs_adapters import _team_matches_event_title

        self.assertFalse(_team_matches_event_title({"strTeam": "FC Barcelona", "strTeamShort": "FC"}, "FC Bayern Munich vs Borussia Dortmund"))
        self.assertFalse(_team_matches_event_title({"strTeam": "Los Angeles Kings", "strTeamShort": "LA"}, "La Liga: Real Madrid vs Sevilla"))
        self.assertFalse(_team_matches_event_title({"strTeam": "Carolina Hurricanes", "strTeamShort": "CAR"}, "F1 Safety Car Lap 12"))
        self.assertFalse(_team_matches_event_title({"strTeam": "Minnesota Wild", "strTeamShort": "MIN"}, "90 min highlight reel"))
        self.assertFalse(_team_matches_event_title({"strTeam": "Real Madrid", "strTeamAlternate": "Real"}, "Villarreal vs Sevilla"))
        # Case-sensitive uppercase 3-char acronym STILL matches when uppercase in raw_event.
        self.assertTrue(_team_matches_event_title({"strTeam": "Minnesota Wild", "strTeamShort": "MIN"}, "NHL SJS vs MIN Game 4"))

        # HTTP 429 during lookup_all_players.php breaks immediately, emits warning, and preserves teams + venues.
        rl_calls: list[str] = []

        def transport_player_429(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            if "search_all_teams.php" in path:
                return 200, {}, json.dumps(teams_payload).encode()
            if "lookup_all_players.php" in path:
                rl_calls.append(path)
                return 429, {"Retry-After": "10"}, b"rate limited"
            if "lookupleague.php" in path:
                return 200, {}, json.dumps({"leagues": []}).encode()
            return 404, {}, b"{}"

        rl_plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport_player_429))
        rl_bundle = rl_plugin.fetch_bundle(
            {"media_type": "sports_event", "title": "NHL", "event_title": "NHL 2025 San Jose Sharks vs Minnesota Wild"},
            "hu",
            {"sources": ["thesportsdb"], "source_lang": "en"},
        )
        self.assertEqual(len(rl_calls), 1)
        self.assertIn("thesportsdb_players_rate_limited", rl_bundle["warnings"])
        rl_names = {e["name"] for e in rl_bundle["entities"]}
        self.assertIn("San Jose Sharks", rl_names)
        self.assertIn("Minnesota Wild", rl_names)

    def test_wikidata_title_fallback_prefers_exact_title_and_rejects_unconfirmed_fuzzy(self):
        from cs_adapters import fetch_wikidata
        from cs_http import HardenedHttpClient

        def transport_exact_second(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            if "action=wbsearchentities" in path:
                return 200, {}, json.dumps({
                    "search": [
                        {"id": "Q1111", "label": "Dark Matter", "description": "2024 television series"},
                        {"id": "Q2222", "label": "Dark", "description": "German television series"},
                    ]
                }).encode()
            if "action=wbgetentities" in path and "Q2222" in path:
                return 200, {}, json.dumps({
                    "entities": {
                        "Q2222": {
                            "id": "Q2222",
                            "labels": {"en": {"value": "Dark"}},
                            "aliases": {},
                            "claims": {},
                            "sitelinks": {"enwiki": {"title": "Dark (TV series)"}},
                        }
                    }
                }).encode()
            return 404, {}, b"{}"

        res_exact = fetch_wikidata(
            HardenedHttpClient(transport=transport_exact_second),
            {"media_type": "series", "title": "Dark"},
            source_lang="en",
            target_lang="hu",
        )
        self.assertTrue(res_exact["found"])
        self.assertEqual(res_exact["qid"], "Q2222")

        def transport_fuzzy_only(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, host, port, headers, body, timeout
            if "action=wbsearchentities" in path:
                return 200, {}, json.dumps({
                    "search": [
                        {"id": "Q1111", "label": "Dark Matter", "description": "2024 television series"},
                    ]
                }).encode()
            return 404, {}, b"{}"

        res_fuzzy = fetch_wikidata(
            HardenedHttpClient(transport=transport_fuzzy_only),
            {"media_type": "series", "title": "Dark"},
            source_lang="en",
            target_lang="hu",
        )
        self.assertFalse(res_fuzzy["found"])
        self.assertIn("wikidata_confirmation_required", res_fuzzy["warnings"])
        self.assertEqual(len(res_fuzzy["fuzzy_candidates"]), 1)
        self.assertEqual(res_fuzzy["fuzzy_candidates"][0]["external_id"], "Q1111")

    def test_free_sports_matchup_bypasses_tsdb_caps_with_direct_team_and_wikimedia_rosters(self):
        from cs_adapters import _extract_matchup_teams, parse_wikimedia_roster_players
        from cs_http import HardenedHttpClient

        # 1. Matchup opponent extraction across release filenames and sports formats
        self.assertEqual(
            _extract_matchup_teams(
                "NHL - S2026E449 - San Jose Sharks vs Minnesota Wild - WEBDL-720p [] sportarr-ev-2590985",
                "NHL",
            ),
            ["San Jose Sharks", "Minnesota Wild"],
        )
        self.assertEqual(
            _extract_matchup_teams("NBA 2026 Los Angeles Lakers @ Boston Celtics", "NBA"),
            ["Los Angeles Lakers", "Boston Celtics"],
        )
        self.assertEqual(
            _extract_matchup_teams("Premier League: Arsenal v. Chelsea", "Premier League"),
            ["Arsenal", "Chelsea"],
        )
        # Dated release titles strip full YYYY.MM.DD cleanly, and non-matchup 'at' sessions are rejected.
        self.assertEqual(
            _extract_matchup_teams("NHL 2026.03.15 San Jose Sharks vs. Minnesota Wild - 1080p WEBDL", "NHL"),
            ["San Jose Sharks", "Minnesota Wild"],
        )
        self.assertEqual(_extract_matchup_teams("Formula 1 2026 - Qualifying at Silverstone", "Formula 1"), [])
        self.assertEqual(_extract_matchup_teams("Formula 1 2026 - Race at Monaco", "Formula 1"), [])
        self.assertEqual(_extract_matchup_teams("UFC 300 - Live at T-Mobile Arena", "UFC"), [])

        # 2. Multi-sport Wikipedia roster parser (NHL, NBA, NFL, MLB, Soccer including 4-arg positional) + HTML comment exclusion
        nhl_wt = (
            "{{Ice hockey team roster}}\n"
            "<!-- {{Ice hockey team player | first = Traded | last = Ghost | pos = C }} -->\n"
            "{{Ice hockey team player | first = Macklin | last = Celebrini | pos = C }}\n"
            "{{Ice hockey team player | first = Yaroslav | last = Askarov | pos = G }}\n"
            "===Coaching staff===\n"
            "{{Ice hockey team player | first = Coach | last = Ignored | pos = HC }}\n"
        )
        nhl_p = parse_wikimedia_roster_players(nhl_wt, "San Jose Sharks")
        self.assertEqual([p["name"] for p in nhl_p], ["Macklin Celebrini", "Yaroslav Askarov"])
        self.assertEqual(nhl_p[0]["role"], "C, San Jose Sharks")
        self.assertEqual(nhl_p[0]["trust_tier"], "external_structured")

        nba_wt = "{{player2 | num = 77 | first = Luka | last = Dončić | pos = GF }}"
        self.assertEqual([p["name"] for p in parse_wikimedia_roster_players(nba_wt, "Los Angeles Lakers")], ["Luka Dončić"])

        soccer_wt = (
            "{{Fs player|no=5|pos=MF|nat=ENG|name=[[Jude Bellingham]]}}\n"
            "{{Fs player|no=2|pos=DF|nat=ESP|name=[[Raúl Asencio (footballer, born 2003)|Raúl Asencio]]}}\n"
            "{{Fs player|7|ENG|FW|[[Bukayo Saka]]}}\n"
        )
        self.assertEqual(
            [p["name"] for p in parse_wikimedia_roster_players(soccer_wt, "Real Madrid")],
            ["Jude Bellingham", "Raúl Asencio", "Bukayo Saka"],
        )

        nfl_wt = (
            "{{NFL roster|Active=53|Inactive=13|Quarterbacks=\n"
            "{{NFLplayer|15|Patrick Mahomes}}\n"
            "|Practice Squad=\n"
            "{{NFLplayer|99|Practice Only}}\n}}"
        )
        self.assertEqual([p["name"] for p in parse_wikimedia_roster_players(nfl_wt, "Kansas City Chiefs")], ["Patrick Mahomes"])

        mlb_wt = "{{MLBplayer|53|[[David Bednar (baseball)|David Bednar]]}}\n{{MLBplayer|45|[[Gerrit Cole]]}}"
        self.assertEqual([p["name"] for p in parse_wikimedia_roster_players(mlb_wt, "New York Yankees")], ["David Bednar", "Gerrit Cole"])

        # 3. End-to-end free-key cap bypass: search_all_teams returns only Anaheim Ducks (A-D cap),
        #    searchteams.php resolves San Jose Sharks & Minnesota Wild directly,
        #    and api.wikimedia.org supplements the full roster beyond TheSportsDB's 10-player cap.
        seen_paths: list[str] = []

        def transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            seen_paths.append(f"{host}{path}")
            if host == "www.thesportsdb.com":
                if "search_all_teams.php" in path:
                    return 200, {}, json.dumps({
                        "teams": [
                            {"idTeam": "100", "idLeague": "4380", "strLeague": "NHL", "strSport": "Ice Hockey", "strTeam": "Anaheim Ducks", "strStadium": "Honda Center"},
                        ]
                    }).encode()
                if "searchteams.php" in path and "San+Jose+Sharks" in path:
                    return 200, {}, json.dumps({
                        "teams": [
                            {"idTeam": "134853", "idLeague": "4380", "strLeague": "NHL", "strSport": "Ice Hockey", "strTeam": "San Jose Sharks", "strTeamShort": "SJS", "strStadium": "SAP Center at San Jose"},
                        ]
                    }).encode()
                if "searchteams.php" in path and "Minnesota+Wild" in path:
                    return 200, {}, json.dumps({
                        "teams": [
                            {"idTeam": "134857", "idLeague": "4380", "strLeague": "NHL", "strSport": "Ice Hockey", "strTeam": "Minnesota Wild", "strTeamShort": "MIN", "strStadium": "Grand Casino Arena"},
                        ]
                    }).encode()
                if "lookup_all_players.php?id=134853" in path:
                    return 200, {}, json.dumps({"player": [{"strPlayer": "Adam Gaudette", "strPosition": "Center"}]}).encode()
                if "lookup_all_players.php?id=134857" in path:
                    return 200, {}, json.dumps({"player": [{"strPlayer": "Brock Faber", "strPosition": "Defense"}]}).encode()
                return 200, {}, json.dumps({"leagues": [], "events": []}).encode()
            if host == "api.wikimedia.org":
                if "Template%3ASan_Jose_Sharks_roster" in path:
                    return 200, {}, json.dumps({"source": nhl_wt}).encode()
                if "Template%3AMinnesota_Wild_roster" in path:
                    wild_wt = (
                        "{{Ice hockey team player | first = Brock | last = Faber | pos = D }}\n"
                        "{{Ice hockey team player | first = Kirill | last = Kaprizov | pos = LW }}\n"
                        "{{Ice hockey team player | first = Matt | last = Boldy | pos = RW }}\n"
                    )
                    return 200, {}, json.dumps({"source": wild_wt}).encode()
                return 404, {}, b"{}"
            return 404, {}, b"{}"

        plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=transport))
        bundle = plugin.fetch_bundle(
            {"media_type": "sports_event", "title": "NHL", "sport": "Ice Hockey", "event_title": "NHL - San Jose Sharks vs Minnesota Wild"},
            "hu",
            {"sources": ["thesportsdb"], "season": 2026},
        )
        by_name = {e["name"]: e for e in bundle["entities"]}
        self.assertIn("San Jose Sharks", by_name)
        self.assertIn("Minnesota Wild", by_name)
        self.assertEqual(by_name["San Jose Sharks"]["prominence"], 40.0)
        self.assertEqual(by_name["Minnesota Wild"]["prominence"], 40.0)
        # Players from both TheSportsDB and Wikipedia full roster, deduplicated cleanly (Brock Faber once).
        self.assertIn("Adam Gaudette", by_name)
        self.assertIn("Macklin Celebrini", by_name)
        self.assertIn("Yaroslav Askarov", by_name)
        self.assertIn("Kirill Kaprizov", by_name)
        self.assertIn("Matt Boldy", by_name)
        self.assertEqual(sum(1 for e in bundle["entities"] if e["name"] == "Brock Faber"), 1)
        self.assertIn("wikimedia_roster", bundle["sources_used"])
        self.assertNotIn("Traded Ghost", by_name)
        self.assertNotIn("Coach Ignored", by_name)

        # 4. Disabled sources MUST NOT fire outbound requests to api.wikimedia.org.
        disabled_paths: list[str] = []

        def disabled_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            disabled_paths.append(f"{host}{path}")
            return 200, {}, b"{}"

        disabled_plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=disabled_transport))
        disabled_bundle = disabled_plugin.fetch_bundle(
            {"media_type": "sports_event", "title": "NHL", "sport": "Ice Hockey", "event_title": "NHL - San Jose Sharks vs Minnesota Wild"},
            "hu",
            {"sources": ["thesportsdb", "wikidata", "wikimedia"], "season": 2026},
            config={"enable_thesportsdb": False, "enable_wikidata": False, "enable_wikimedia": False},
        )
        self.assertEqual(disabled_paths, [])
        self.assertEqual(disabled_bundle["entities"], [])

        # 5. Cross-sport searchteams.php mismatch is rejected, AND partial 1-team TSDB match still fetches 2nd team roster via Wikipedia.
        def partial_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.thesportsdb.com":
                if "search_all_teams.php" in path:
                    return 200, {}, json.dumps({
                        "teams": [
                            {"idTeam": "100", "idLeague": "4380", "strLeague": "NHL", "strSport": "Ice Hockey", "strTeam": "Anaheim Ducks"},
                        ]
                    }).encode()
                if "searchteams.php" in path:
                    # Wrong sport / wrong league returned by TheSportsDB for Minnesota Wild
                    return 200, {}, json.dumps({
                        "teams": [
                            {"idTeam": "999", "idLeague": "9999", "strLeague": "NFL", "strSport": "American Football", "strTeam": "Wrong Football Team"},
                        ]
                    }).encode()
                if "lookup_all_players.php" in path:
                    return 200, {}, json.dumps({"player": []}).encode()
                return 200, {}, json.dumps({"leagues": [], "events": []}).encode()
            if host == "api.wikimedia.org" and "Template%3AMinnesota_Wild_roster" in path:
                return 200, {}, json.dumps({
                    "source": "{{Ice hockey team player | first = Kirill | last = Kaprizov | pos = LW }}\n"
                }).encode()
            return 404, {}, b"{}"

        partial_plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=partial_transport))
        partial_bundle = partial_plugin.fetch_bundle(
            {"media_type": "sports_event", "title": "NHL", "sport": "Ice Hockey", "event_title": "NHL - Anaheim Ducks vs Minnesota Wild"},
            "hu",
            {"sources": ["thesportsdb"], "season": 2026},
        )
        p_names = {e["name"] for e in partial_bundle["entities"]}
        self.assertNotIn("Wrong Football Team", p_names)
        self.assertIn("Kirill Kaprizov", p_names)

    def test_universal_sports_engine_motorsport_grid_combat_card_niche_clubs_and_individual(self):
        from cs_adapters import (
            parse_wikimedia_combat_card,
            parse_wikimedia_roster_players,
            parse_wikimedia_season_grid,
        )
        from cs_http import HardenedHttpClient

        # 1. Motorsport season grid wikitable with rowspan teams and flagicon/ref annotations (e.g. Italian F4)
        f4_wt = (
            "== Teams and drivers ==\n"
            "{|\n|\n"
            '{| class="wikitable"\n'
            "! Team\n! {{Tooltip|No.|Car number}}\n! Driver\n! Class\n"
            "|-\n"
            "| rowspan=2 | {{flagicon|ITA}} [[Prema Racing]]\n"
            "| 1\n"
            "| {{flagicon|ESP}} Christian Costoya<ref>{{Cite web|title=Test}}</ref>\n"
            "| Rookie\n"
            "|-\n"
            "| 2\n"
            "| {{flagicon|UKR}} [[Oleksandr Bondarev]]{{efn|Note}}\n"
            "| \n"
            "|-\n"
            "| {{flagicon|NLD}} [[Van Amersfoort Racing]]\n"
            "| 3\n"
            "| {{flagicon|ITA}} [[Maksimilian Popov]]\n"
            "| \n"
            "|}\n|}\n"
            "== Calendar ==\n"
        )
        f4_ents = parse_wikimedia_season_grid(f4_wt, "Italian F4 Championship", season=2026)
        f4_by_name = {e["name"]: e for e in f4_ents}
        self.assertEqual(f4_by_name["Prema Racing"]["entity_type"], "team")
        self.assertEqual(f4_by_name["Van Amersfoort Racing"]["entity_type"], "team")
        self.assertEqual(f4_by_name["Christian Costoya"]["role"], "Prema Racing")
        self.assertEqual(f4_by_name["Oleksandr Bondarev"]["role"], "Prema Racing")
        self.assertEqual(f4_by_name["Maksimilian Popov"]["role"], "Van Amersfoort Racing")
        self.assertEqual(f4_by_name["Christian Costoya"]["season"], 2026)

        # 1b. Motorsport table with colspan="2" | Drivers header + <br>-separated multi-driver cells
        colspan_wt = (
            "== Teams and drivers ==\n"
            '{| class="wikitable"\n'
            '! Entrant !! No. !! colspan="2" | Drivers !! Rounds\n'
            "|-\n"
            "| [[PREMA Racing]]<br><small>Mumbai Falcons</small> || 51 || {{flagicon|JPN}} || [[Kean Nakamura-Berta]]<br>[[Tomass Štolcermanis]] || 1-7\n"
            "|}\n"
        )
        cs_ents = parse_wikimedia_season_grid(colspan_wt, "Formula 3", season=2026)
        cs_by_name = {e["name"]: e for e in cs_ents}
        self.assertIn("PREMA Racing", cs_by_name)
        self.assertIn("Kean Nakamura-Berta", cs_by_name)
        self.assertIn("Tomass Štolcermanis", cs_by_name)
        self.assertEqual(cs_by_name["Kean Nakamura-Berta"]["role"], "PREMA Racing")

        # 2. Combat sports card ({{MMAevent bout}} AND wikitable filtering methods like 'Unanimous decision')
        ufc_wt = (
            "== Results ==\n"
            "{{MMAevent bout\n|Light Heavyweight\n|[[Alex Pereira]] (c)\n|def.\n|[[Jamahal Hill]]\n|KO\n}}\n"
            "{{MMAevent bout\n|Lightweight\n|[[Max Holloway]]\n|def.\n|[[Justin Gaethje]] (c)\n|KO\n}}\n"
        )
        ufc_ents = parse_wikimedia_combat_card(ufc_wt, "UFC 300", season=2024)
        self.assertEqual(
            [e["name"] for e in ufc_ents],
            ["Alex Pereira", "Jamahal Hill", "Max Holloway", "Justin Gaethje"],
        )
        self.assertEqual(ufc_ents[0]["role"], "Light Heavyweight, UFC 300")

        boxing_tbl = (
            "== Fight card ==\n"
            '{| class="wikitable"\n'
            "! Weight class !! Fighter 1 !! Method !! Fighter 2 !! Round\n"
            "|-\n"
            "| Heavyweight || [[Oleksandr Usyk]] || Unanimous decision || [[Tyson Fury]] || 12\n"
            "|-\n"
            "| Middleweight || [[Fighter One]] || KO (head kick) || [[Fighter Two]] || 2\n"
            "|}\n"
        )
        box_ents = parse_wikimedia_combat_card(boxing_tbl, "Boxing Night", season=2025)
        box_names = [e["name"] for e in box_ents]
        self.assertEqual(box_names, ["Oleksandr Usyk", "Tyson Fury", "Fighter One", "Fighter Two"])
        self.assertNotIn("Unanimous decision", box_names)
        self.assertNotIn("KO (head kick)", box_names)

        # 3. Local-language plain wikitable squad (e.g. Hungarian NB II club)
        hu_table = (
            "=== Játékoskeret ===\n"
            '{| class="wikitable"\n'
            "! Mezszám !! Poszt !! Név\n"
            "|-\n| 1 || Kapus || [[Márk Helembai]]\n"
            "|-\n| 9 || Csatár || [[András Simon]]\n"
            "|}\n=== Szakmai stáb ===\n"
            '{| class="wikitable"\n! Poszt !! Név\n|-\n| Vezetőedző || [[Ignored Coach]]\n|}\n'
        )
        hu_ents = parse_wikimedia_roster_players(hu_table, "Kozármisleny")
        self.assertEqual([e["name"] for e in hu_ents], ["Márk Helembai", "András Simon"])
        self.assertEqual(hu_ents[0]["role"], "Kapus, Kozármisleny")

        # 4. End-to-end: colloquial "Formula 4 Italy" -> Wikidata CirrusSearch -> 2026 Italian F4 grid
        def f4_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org":
                if "action=wbsearchentities" in path:
                    return 200, {}, json.dumps({"search": []}).encode()
                if "action=query" in path and "list=search" in path:
                    return 200, {}, json.dumps({"query": {"search": [{"title": "Q138836226"}]}}).encode()
                if "action=wbgetentities" in path and "Q138836226" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q138836226": {
                                "labels": {"en": {"value": "2026 Italian F4 Championship"}},
                                "descriptions": {"en": {"value": "formula 4 motor racing championship"}},
                                "claims": {},
                                "sitelinks": {"enwiki": {"title": "2026 Italian F4 Championship"}},
                            }
                        }
                    }).encode()
            if host == "api.wikimedia.org" and "2026_Italian_F4_Championship" in path:
                return 200, {}, json.dumps({"source": f4_wt}).encode()
            return 404, {}, b"{}"

        f4_plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=f4_transport))
        f4_bundle = f4_plugin.fetch_bundle(
            {"media_type": "sports", "entity": "league", "title": "Formula 4 Italy", "sport": "Motorsport"},
            "en",
            {"sources": ["wikidata", "thesportsdb"], "season": 2026},
        )
        f4_names = {e["name"] for e in f4_bundle["entities"]}
        self.assertIn("Prema Racing", f4_names)
        self.assertIn("Christian Costoya", f4_names)
        self.assertIn("wikimedia_roster", f4_bundle["sources_used"])

        # 5. End-to-end: UFC 300 combat card runs BEFORE team lookups (no club pollution), and 1v1 Tennis resolves via Wikidata
        seen_combat_paths: list[str] = []

        def combat_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            seen_combat_paths.append(f"{host}{path}")
            if host == "api.wikimedia.org" and path.endswith("/UFC_300"):
                return 200, {}, json.dumps({"source": ufc_wt}).encode()
            return 404, {}, b"{}"

        combat_plugin = self.mod.ContextSourcesPluginImpl(http_client=HardenedHttpClient(transport=combat_transport))
        combat_bundle = combat_plugin.fetch_bundle(
            {"media_type": "sports_event", "title": "UFC", "sport": "Fighting", "event_title": "UFC 300 - Pereira vs Hill"},
            "en",
            {"sources": ["wikidata", "thesportsdb"], "season": 2024},
        )
        self.assertEqual(
            [e["name"] for e in combat_bundle["entities"] if e["entity_type"] == "athlete"],
            ["Alex Pereira", "Jamahal Hill", "Max Holloway", "Justin Gaethje"],
        )
        self.assertFalse(any("Template%3APereira" in p for p in seen_combat_paths))

    def test_wikidata_sports_entity_prefers_exact_club_over_women_and_rejects_unrelated(self):
        from cs_adapters import fetch_wikidata
        from cs_http import HardenedHttpClient
        from cs_sports_rosters import resolve_wikidata_sports_entity

        def club_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org":
                if "action=query" in path and "list=search" in path:
                    # Women's team appears FIRST in CirrusSearch results, men's exact club second!
                    return 200, {}, json.dumps({
                        "query": {"search": [{"title": "Q2864292"}, {"title": "Q9617"}]}
                    }).encode()
                if "action=wbgetentities" in path:
                    return 200, {}, json.dumps({
                        "entities": {
                            "Q2864292": {
                                "labels": {"en": {"value": "Arsenal Women F.C."}},
                                "aliases": {"en": [{"value": "Arsenal Ladies"}]},
                                "descriptions": {"en": {"value": "English women's association football club"}},
                                "sitelinks": {"enwiki": {"title": "Arsenal W.F.C."}},
                            },
                            "Q9617": {
                                "labels": {"en": {"value": "Arsenal F.C."}},
                                "aliases": {"en": [{"value": "Arsenal"}]},
                                "descriptions": {"en": {"value": "association football club in London, England"}},
                                "sitelinks": {"enwiki": {"title": "Arsenal F.C."}},
                            },
                        }
                    }).encode()
            return 404, {}, b"{}"

        picked = resolve_wikidata_sports_entity(
            HardenedHttpClient(transport=club_transport),
            "Arsenal",
            kind="club",
            sport="Football",
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["qid"], "Q9617")

        # When the query explicitly asks for women, Arsenal Women F.C. wins.
        picked_women = resolve_wikidata_sports_entity(
            HardenedHttpClient(transport=club_transport),
            "Arsenal Women",
            kind="club",
            sport="Football",
        )
        self.assertIsNotNone(picked_women)
        self.assertEqual(picked_women["qid"], "Q2864292")

        # Unrelated fuzzy hit with zero token overlap must return None.
        picked_none = resolve_wikidata_sports_entity(
            HardenedHttpClient(transport=club_transport),
            "Nonexistent Club XYZ",
            kind="club",
            sport="Football",
        )
        self.assertIsNone(picked_none)

        # Explicit wikidata_qid bypasses fuzzy search and resolves the confirmed QID directly.
        def explicit_qid_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org" and "action=wbgetentities" in path and "ids=Q2222" in path:
                return 200, {}, json.dumps({
                    "entities": {
                        "Q2222": {
                            "labels": {"en": {"value": "Dark Matter"}, "hu": {"value": "Sötét anyag"}},
                            "aliases": {},
                            "claims": {},
                            "sitelinks": {"enwiki": {"title": "Dark Matter (2024 TV series)"}},
                        }
                    }
                }).encode()
            return 404, {}, b"{}"

        res_explicit = fetch_wikidata(
            HardenedHttpClient(transport=explicit_qid_transport),
            {"media_type": "series", "title": "Dark"},
            source_lang="en",
            target_lang="hu",
            wikidata_qid="Q2222",
        )
        self.assertTrue(res_explicit["found"])
        self.assertEqual(res_explicit["qid"], "Q2222")
        self.assertEqual(res_explicit["sitelinks"]["en"], "Dark Matter (2024 TV series)")

        # Individual athlete resolvers require exact normalized names (never accept 'Alex Smith Jr.' for 'Alex Smith').
        from cs_sports_rosters import (
            fetch_thesportsdb_individual_matchup,
            resolve_wikidata_individual_athletes,
        )

        def athlete_transport(method, scheme, host, port, path, headers, body, timeout):
            del method, scheme, port, headers, body, timeout
            if host == "www.wikidata.org":
                return 200, {}, json.dumps({
                    "search": [
                        {"id": "Q1", "label": "Alex Smith Jr.", "description": "American boxer"},
                        {"id": "Q2", "label": "Alex Smith", "description": "British boxer"},
                    ]
                }).encode()
            if host == "www.thesportsdb.com":
                return 200, {}, json.dumps({
                    "player": [
                        {"strPlayer": "Alex Smith Jr.", "strSport": "Boxing", "strGender": "Male"},
                        {"strPlayer": "Alex Smith", "strSport": "Boxing", "strGender": "Male"},
                    ]
                }).encode()
            return 404, {}, b"{}"

        wd_ath = resolve_wikidata_individual_athletes(
            HardenedHttpClient(transport=athlete_transport),
            ["Alex Smith", "Unknown Person"],
            sport="Boxing",
            season=2026,
        )
        self.assertEqual([a["name"] for a in wd_ath], ["Alex Smith"])
        tsdb_ath = fetch_thesportsdb_individual_matchup(
            HardenedHttpClient(transport=athlete_transport),
            ["Alex Smith", "Unknown Person"],
            sport="Boxing",
            season=2026,
        )
        self.assertEqual([a["name"] for a in tsdb_ath], ["Alex Smith"])

    def test_sdk_loopback_conformance(self):
        from bazarr_plugin_sdk.testing import LoopbackHost

        with LoopbackHost(self.mod.ContextSourcesPluginImpl) as host:
            desc = host.request("describe")
            self.assertTrue(desc.ok)
            self.assertEqual(desc.value["id"], "context_sources")
            self.assertEqual(desc.value["kind_api"], "bazarr.extension.v1")
            val = host.request("validate", {"config": {"enable_wikimedia": True}})
            self.assertTrue(val.ok and val.value["valid"])
            contrib = host.request("contributions", {"config": {}})
            self.assertTrue(contrib.ok and "media_actions" in contrib.value)
            mig = host.request("migrate", {"from_version": 1, "settings": {"enable_wikidata": True}})
            self.assertTrue(mig.ok and mig.value["enable_wikidata"])
            st = host.request("run", {"request": {"op": "status"}})
            self.assertTrue(st.ok and st.value["ok"])


if __name__ == "__main__":
    unittest.main()
