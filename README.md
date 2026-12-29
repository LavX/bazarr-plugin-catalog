# Bazarr+ Plugin Catalog

Official catalog of translator and managed service plugins for the **[Bazarr+](https://github.com/LavX/bazarr) Plugin Hub**.

[![Bazarr+](https://img.shields.io/badge/Built%20for-Bazarr%2B-2ea44f?logo=github)](https://github.com/LavX/bazarr)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

## Plugins in this catalog

| Plugin | Kind | Version | Notes |
| --- | --- | --- | --- |
| [`ai_translator`](plugins/ai_translator/) | `translator` | 2.3.0 | AI subtitle translation using Claude (Anthropic), OpenRouter, Google Gemini, OpenAI-compatible endpoints, or managed AI CLI harnesses. |
| [`google_translate`](plugins/google_translate/) | `translator` | 0.1.1 | Free translation through Google's public translation page with baked wheels. |
| [`flaresolverr`](plugins/flaresolverr/) | `service` | 3.5.2.1 | Managed FlareSolverr container service pinned by multi-arch OCI index digest. |
| [`cloudflare_bypass`](plugins/cloudflare_bypass/) | `service` | 3.0.0.1 | Managed Cloudflare solver running the Brave browser pool of CloudflareBypassForScraping behind the FlareSolverr `/v1` API, pinned by multi-arch OCI index digest. Used first when FlareSolverr is installed too. |
| [`ai_harness`](plugins/ai_harness/) | `service` | 0.1.1 | Managed AI Harness container service running Claude Code, Codex CLI, and OpenCode translators, pinned by multi-arch OCI index digest. |
| [`ad_removal`](plugins/ad_removal/) | `post_processor` | 0.1.0 | Removes adverts for subtitle, download and betting sites from subtitles. Credits stay unless you choose otherwise. |
| [`subtitle_check`](plugins/subtitle_check/) | `extension` | 0.1.0 | Finds subtitles in the wrong language, with broken characters, that end early or that are out of time, and offers Resync, Replace or Ignore for each one. |

## Verification

Hosts consume the signed catalog feed (`signed/main/catalog.json` and `signed/beta/catalog.json`), verified against the offline root key (`92e723ae063b7414`) and published on GitHub Pages at `https://lavx.github.io/bazarr-plugin-catalog/`.

## Commands

```bash
python3 -B -m sdk build-catalog
python3 -B -m sdk validate
python3 scripts/expand_wheel_hashes.py --strict
python3 -B -m unittest discover -s tests
```
