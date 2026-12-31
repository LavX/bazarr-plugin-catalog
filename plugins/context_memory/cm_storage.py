"""SQLite WAL storage engine for Context Memory (auto_vacuum=INCREMENTAL, BEGIN IMMEDIATE, dual FTS5, 40/50 MiB guard)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cm_matching import detect_script
from cm_security import (
    ACTIVE_PROMPT_TIERS,
    MAX_FACT_SUMMARY_CHARS,
    MAX_NAME_CHARS,
    MAX_NOTE_CHARS,
    MAX_ROLE_CHARS,
    VALID_ENTITY_TYPES,
    VALID_FACT_CATEGORIES,
    VALID_TRUST_TIERS,
    can_overwrite,
    clean_text,
    fingerprint_text,
    normalize_gender,
    normalize_lang,
    sanitize_pack_export_entry,
    trust_rank,
    validate_no_injection,
)

DB_FILENAME = "context_memory.sqlite"
SCHEMA_VERSION = "4"
PACK_SCHEMA = "bazarr.context_memory.pack.v1"

MAX_ENTITIES_PER_TITLE = 500
MAX_FACT_CARDS_PER_TITLE = 300
MAX_PRESETS = 100
MAX_PRESET_ENTRIES = 300
MAX_PRESETS_PER_PACK = 20
MAX_PRESET_NAME_CHARS = 80
MAX_PRESET_DESC_CHARS = 240

WARN_BYTES = 40 * 1024 * 1024      # 40 MiB warning threshold
LIMIT_BYTES = 50 * 1024 * 1024     # 50 MiB auto-compaction trigger
TARGET_BYTES = 45 * 1024 * 1024    # 45 MiB post-compaction target
HARD_CAP_BYTES = 64 * 1024 * 1024  # 64 MiB host PROBE_COPY_MAX_BYTES ceiling


def _ensure_dir(path: Path) -> None:
    """Create data_dir using bazarr_plugin_sdk.fs when available (seccomp-safe)."""
    try:
        from bazarr_plugin_sdk import fs as sdk_fs  # type: ignore[import-not-found]
        if hasattr(sdk_fs, "ensure_dir"):
            sdk_fs.ensure_dir(path)
            return
    except Exception:
        pass
    os.makedirs(path, exist_ok=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_season_int(value: Any) -> int:
    """Parse a TV season (1..99) or sports season year (1900..2100); returns 0 for All/unspecified."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    raw = str(value).strip()
    if not raw:
        return 0
    if raw.isdigit():
        val = int(raw)
        return val if val > 0 else 0
    import re
    m_year = re.search(r"\b(19\d{2}|20\d{2}|2100)\b", raw)
    if m_year:
        return int(m_year.group(1))
    m_num = re.search(r"\b(?:s|season\s*)?(\d{1,2})\b", raw, re.IGNORECASE)
    if m_num:
        return int(m_num.group(1))
    return 0


def canonical_title_key(media: dict[str, Any]) -> str:
    """Compute canonical title_key across all 4 Bazarr+ owner kinds (Radarr, Sonarr, Local, Sportarr)."""
    if media.get("title_key"):
        return clean_text(str(media["title_key"]), max_chars=128)
    media_type = str(media.get("media_type") or media.get("type") or "movie").strip().lower()
    entity = str(media.get("entity") or "").strip().lower()
    source_kind = str(media.get("source_kind") or "").strip().lower()

    tvdb_id = str(media.get("tvdb_id") or media.get("tvdbId") or "").strip()
    tmdb_id = str(media.get("tmdb_id") or media.get("tmdbId") or "").strip()
    imdb_id = str(media.get("imdb_id") or media.get("imdbId") or "").strip()

    # Local Media Sources (both leaf items and group containers)
    if media_type in ("source", "source_group", "local"):
        if source_kind in ("show", "episode"):
            if tvdb_id and tvdb_id != "0":
                return f"series:tvdb:{tvdb_id}"
            if tmdb_id and tmdb_id != "0":
                return f"series:tmdb:{tmdb_id}"
            if imdb_id:
                return f"series:imdb:{imdb_id}"
            gid = str(
                media.get("source_group_id")
                or (media.get("owner_id") or media.get("media_id") or media.get("source_item_id") if entity == "group" else "")
                or media.get("owner_id")
                or media.get("media_id")
                or media.get("source_item_id")
                or "unknown"
            ).strip()
            return f"local:source_group:{gid}"
        if source_kind == "league":
            gid = str(
                media.get("source_group_id")
                or media.get("owner_id")
                or media.get("media_id")
                or media.get("source_item_id")
                or "unknown"
            ).strip()
            return f"sports:source_league:{gid}"
        if source_kind == "sports_event":
            oid = str(
                media.get("owner_id")
                or media.get("media_id")
                or media.get("source_item_id")
                or media.get("id")
                or "unknown"
            ).strip()
            return f"sports:source_event:{oid}"
        if tmdb_id and tmdb_id != "0":
            return f"movie:tmdb:{tmdb_id}"
        if imdb_id:
            return f"movie:imdb:{imdb_id}"
        oid = str(
            media.get("owner_id")
            or media.get("media_id")
            or media.get("source_item_id")
            or media.get("id")
            or "unknown"
        ).strip()
        if entity == "group":
            return f"local:source_group:{oid}"
        owner_kind = str(media.get("owner_kind") or "source").strip().lower()
        arr_inst = str(media.get("arr_instance_id") or "").strip()
        if arr_inst:
            return f"local:{owner_kind}:{arr_inst}:{oid}"
        return f"local:{owner_kind}:{oid}"

    if media_type in ("episode", "show", "tv"):
        media_type = "series"
    elif media_type in ("sports", "sports_event", "sports_operation", "sport"):
        if not entity:
            entity = "event"
        if entity not in ("league", "event"):
            entity = "event"
        owner_id = str(
            media.get("owner_id")
            or media.get("media_id")
            or media.get("sportarr_event_id")
            or media.get("sportarr_league_id")
            or media.get("id")
            or "unknown"
        ).strip()
        arr_inst = str(media.get("arr_instance_id") if media.get("arr_instance_id") is not None else "").strip()
        if arr_inst:
            return f"sports:{entity}:{arr_inst}:{owner_id}"
        return f"sports:{entity}:{owner_id}"

    if media_type == "series" and tvdb_id and tvdb_id != "0":
        return f"series:tvdb:{tvdb_id}"
    if tmdb_id and tmdb_id != "0":
        prefix = "series" if media_type == "series" else "movie"
        return f"{prefix}:tmdb:{tmdb_id}"
    if imdb_id:
        prefix = "series" if media_type == "series" else "movie"
        return f"{prefix}:imdb:{imdb_id}"

    owner_kind = str(media.get("owner_kind") or media_type or "local").strip().lower()
    if media_type == "series":
        owner_id = str(
            media.get("sonarr_series_id")
            or media.get("series_id")
            or media.get("owner_id")
            or media.get("media_id")
            or "unknown"
        ).strip()
    else:
        owner_id = str(
            media.get("owner_id")
            or media.get("media_id")
            or media.get("series_id")
            or media.get("movie_id")
            or media.get("radarr_id")
            or media.get("sonarr_series_id")
            or "unknown"
        ).strip()
    arr_inst = str(media.get("arr_instance_id") or "").strip()
    if arr_inst:
        return f"local:{owner_kind}:{arr_inst}:{owner_id}"
    return f"local:{owner_kind}:{owner_id}"


def owner_binding_key(media: dict[str, Any]) -> tuple[str, str, str] | None:
    """Extract (owner_kind, owner_id, arr_instance_id) when present."""
    owner_kind = str(media.get("owner_kind") or "").strip().lower()
    media_type = str(media.get("media_type") or media.get("type") or "").strip().lower()
    entity = str(media.get("entity") or "").strip().lower()
    if not owner_kind:
        if media.get("radarr_id") is not None or media_type == "movie":
            owner_kind = "radarr"
        elif media.get("sonarr_series_id") is not None or media_type in ("series", "episode"):
            owner_kind = "sonarr"
        elif media_type in ("source", "source_group", "local"):
            owner_kind = "local_group" if entity == "group" else "local"
        elif media_type in ("sports", "sports_event", "sports_operation", "sport"):
            owner_kind = "sportarr_league" if entity == "league" else "sportarr"
    if owner_kind == "sonarr" and (media.get("sonarr_series_id") is not None or media.get("series_id") is not None):
        owner_id = media.get("sonarr_series_id") if media.get("sonarr_series_id") is not None else media.get("series_id")
    else:
        owner_id = (
            media.get("owner_id")
            if media.get("owner_id") is not None
            else media.get("media_id")
            if media.get("media_id") is not None
            else media.get("radarr_id")
            if media.get("radarr_id") is not None
            else media.get("sonarr_series_id")
        )
    if not owner_kind or owner_id is None or str(owner_id).strip() == "":
        return None
    arr_inst = str(media.get("arr_instance_id") or "").strip()
    return owner_kind, str(owner_id).strip(), arr_inst


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS titles (
    title_key TEXT PRIMARY KEY,
    media_type TEXT NOT NULL DEFAULT 'movie',
    title TEXT NOT NULL DEFAULT '',
    original_title TEXT NOT NULL DEFAULT '',
    year INTEGER,
    original_lang TEXT NOT NULL DEFAULT '',
    overview TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    tmdb_id TEXT NOT NULL DEFAULT '',
    tvdb_id TEXT NOT NULL DEFAULT '',
    imdb_id TEXT NOT NULL DEFAULT '',
    parent_title_key TEXT NOT NULL DEFAULT '',
    parent_unlinked INTEGER NOT NULL DEFAULT 0,
    sport TEXT NOT NULL DEFAULT '',
    drift_flagged INTEGER NOT NULL DEFAULT 0,
    drift_detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS title_bindings (
    owner_kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    arr_instance_id TEXT NOT NULL DEFAULT '',
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    bound_tmdb_id TEXT NOT NULL DEFAULT '',
    bound_tvdb_id TEXT NOT NULL DEFAULT '',
    bound_imdb_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_kind, owner_id, arr_instance_id)
);

CREATE TABLE IF NOT EXISTS external_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    season_from INTEGER NOT NULL DEFAULT 0,
    season_to INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(title_key, provider, external_id, season_from, season_to)
);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    canonical_name TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'person',
    gender TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    short_desc TEXT NOT NULL DEFAULT '',
    prominence REAL NOT NULL DEFAULT 0.0,
    trust_tier TEXT NOT NULL DEFAULT 'candidate',
    season INTEGER NOT NULL DEFAULT 0,
    distinct_episodes_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT 'metadata',
    source_kind TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    source_sub_sha256 TEXT NOT NULL DEFAULT '',
    license_info TEXT NOT NULL DEFAULT '',
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(title_key, canonical_name COLLATE NOCASE, season)
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    lang TEXT NOT NULL DEFAULT '',
    surface_form TEXT NOT NULL,
    script TEXT NOT NULL DEFAULT 'latin',
    is_canonical INTEGER NOT NULL DEFAULT 0,
    trust_tier TEXT NOT NULL DEFAULT 'candidate',
    UNIQUE(entity_id, lang, surface_form COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS glossary_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    source_lang TEXT NOT NULL DEFAULT '',
    target_lang TEXT NOT NULL,
    source_term TEXT NOT NULL,
    target_term TEXT NOT NULL DEFAULT '',
    dnt INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    trust_tier TEXT NOT NULL DEFAULT 'candidate',
    season INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'user',
    source_kind TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    source_sub_sha256 TEXT NOT NULL DEFAULT '',
    license_info TEXT NOT NULL DEFAULT '',
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(title_key, source_lang, target_lang, source_term COLLATE NOCASE, season)
);

CREATE TABLE IF NOT EXISTS register_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    from_entity TEXT NOT NULL,
    to_entity TEXT NOT NULL,
    target_lang TEXT NOT NULL,
    register TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    trust_tier TEXT NOT NULL DEFAULT 'candidate',
    season INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'user',
    source_kind TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    source_sub_sha256 TEXT NOT NULL DEFAULT '',
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(title_key, from_entity COLLATE NOCASE, to_entity COLLATE NOCASE, target_lang, season)
);

CREATE TABLE IF NOT EXISTS fact_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    category TEXT NOT NULL DEFAULT 'lore',
    subject_entities_json TEXT NOT NULL DEFAULT '[]',
    season_from INTEGER NOT NULL DEFAULT 0,
    episode_from INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL,
    summary_fingerprint TEXT NOT NULL,
    trust_tier TEXT NOT NULL DEFAULT 'candidate',
    origin TEXT NOT NULL DEFAULT 'external_prose',
    source_kind TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    license_info TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    source_sub_sha256 TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(title_key, summary_fingerprint)
);

CREATE TABLE IF NOT EXISTS fact_vectors (
    card_id INTEGER PRIMARY KEY REFERENCES fact_cards(id) ON DELETE CASCADE,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    embed_model TEXT NOT NULL,
    embed_dim INTEGER NOT NULL,
    scale_f32 REAL NOT NULL,
    vec_int8_blob BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    record_type TEXT NOT NULL,
    record_id INTEGER NOT NULL,
    origin TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    source_sub_sha256 TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.0,
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_results (
    run_id TEXT PRIMARY KEY,
    job_id INTEGER,
    title_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    summary_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_presets (
    preset_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    source_lang TEXT NOT NULL DEFAULT '',
    target_lang TEXT NOT NULL DEFAULT '*',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_preset_entries (
    entry_id TEXT PRIMARY KEY,
    preset_id TEXT NOT NULL REFERENCES glossary_presets(preset_id) ON DELETE CASCADE,
    source_lang TEXT NOT NULL DEFAULT '',
    target_lang TEXT NOT NULL DEFAULT '*',
    source_term TEXT NOT NULL,
    target_term TEXT NOT NULL DEFAULT '',
    dnt INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(preset_id, source_lang, target_lang, source_term COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS title_preset_links (
    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
    preset_id TEXT NOT NULL REFERENCES glossary_presets(preset_id) ON DELETE CASCADE,
    priority INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (title_key, preset_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS fact_cards_fts_u61 USING fts5(
    title_key UNINDEXED,
    card_id UNINDEXED,
    summary,
    entities_text,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE IF NOT EXISTS fact_cards_fts_tri USING fts5(
    title_key UNINDEXED,
    card_id UNINDEXED,
    summary,
    entities_text,
    tokenize='trigram'
);

CREATE INDEX IF NOT EXISTS idx_entities_title ON entities(title_key, trust_tier);
CREATE INDEX IF NOT EXISTS idx_aliases_title ON entity_aliases(title_key, lang);
CREATE INDEX IF NOT EXISTS idx_glossary_title_lang ON glossary_rules(title_key, target_lang, trust_tier);
CREATE INDEX IF NOT EXISTS idx_register_title_lang ON register_rules(title_key, target_lang, trust_tier);
CREATE INDEX IF NOT EXISTS idx_facts_title_tier ON fact_cards(title_key, trust_tier, season_from);
CREATE INDEX IF NOT EXISTS idx_vectors_title_model ON fact_vectors(title_key, embed_model);
CREATE INDEX IF NOT EXISTS idx_prov_title_sha ON provenance(title_key, source_sub_sha256);
CREATE INDEX IF NOT EXISTS idx_preset_entries_preset ON glossary_preset_entries(preset_id, target_lang);
CREATE INDEX IF NOT EXISTS idx_title_preset_links_title ON title_preset_links(title_key, priority, preset_id);
"""


class ContextMemoryStore:
    """Thread-safe, WAL-enabled SQLite store inside plugin data_dir."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        warn_bytes: int = WARN_BYTES,
        limit_bytes: int = LIMIT_BYTES,
        target_bytes: int = TARGET_BYTES,
        hard_cap_bytes: int = HARD_CAP_BYTES,
    ) -> None:
        self.data_dir = Path(data_dir)
        _ensure_dir(self.data_dir)
        self.db_path = self.data_dir / DB_FILENAME
        self.warn_bytes = warn_bytes
        self.limit_bytes = limit_bytes
        self.target_bytes = target_bytes
        self.hard_cap_bytes = hard_cap_bytes
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE on every write
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            # auto_vacuum=INCREMENTAL must be configured before initial schema creation.
            mode = conn.execute("PRAGMA auto_vacuum;").fetchone()[0]
            if mode == 0:
                existing = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table';"
                ).fetchone()[0]
                if existing == 0:
                    conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in _SCHEMA_SQL.split(";"):
                    s = stmt.strip()
                    if s:
                        conn.execute(s + ";")
                # Idempotent schema migration for existing v2 DBs (sports league inheritance + sport label + 3-tier season scoping).
                existing_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(titles);").fetchall()
                }
                if "parent_title_key" not in existing_cols:
                    conn.execute("ALTER TABLE titles ADD COLUMN parent_title_key TEXT NOT NULL DEFAULT '';")
                if "parent_unlinked" not in existing_cols:
                    conn.execute("ALTER TABLE titles ADD COLUMN parent_unlinked INTEGER NOT NULL DEFAULT 0;")
                if "sport" not in existing_cols:
                    conn.execute("ALTER TABLE titles ADD COLUMN sport TEXT NOT NULL DEFAULT '';")
                for scoped_table in ("entities", "glossary_rules", "register_rules"):
                    t_cols = {
                        row["name"] for row in conn.execute(f"PRAGMA table_info({scoped_table});").fetchall()
                    }
                    if "season" not in t_cols:
                        conn.execute(f"ALTER TABLE {scoped_table} ADD COLUMN season INTEGER NOT NULL DEFAULT 0;")
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?);",
                    (SCHEMA_VERSION,),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

            # Rebuild legacy UNIQUE constraints on entities/glossary_rules/register_rules that lack `season`.
            self._rebuild_season_unique_tables(conn)
        finally:
            conn.close()

    def _rebuild_season_unique_tables(self, conn: sqlite3.Connection) -> None:
        """Rebuild entities, glossary_rules, and register_rules if legacy UNIQUE DDL omits season."""
        specs: list[tuple[str, str, str, str]] = [
            (
                "entities",
                """
                CREATE TABLE entities_v3 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT 'person',
                    gender TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT '',
                    short_desc TEXT NOT NULL DEFAULT '',
                    prominence REAL NOT NULL DEFAULT 0.0,
                    trust_tier TEXT NOT NULL DEFAULT 'candidate',
                    season INTEGER NOT NULL DEFAULT 0,
                    distinct_episodes_json TEXT NOT NULL DEFAULT '[]',
                    origin TEXT NOT NULL DEFAULT 'metadata',
                    source_kind TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    source_sub_sha256 TEXT NOT NULL DEFAULT '',
                    license_info TEXT NOT NULL DEFAULT '',
                    stale INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(title_key, canonical_name COLLATE NOCASE, season)
                );
                """,
                """
                INSERT INTO entities_v3(
                    id, title_key, canonical_name, entity_type, gender, role, short_desc,
                    prominence, trust_tier, season, distinct_episodes_json, origin, source_kind,
                    model_id, source_sub_sha256, license_info, stale, created_at, updated_at
                )
                SELECT
                    id, title_key, canonical_name, entity_type, gender, role, short_desc,
                    prominence, trust_tier, COALESCE(season, 0), distinct_episodes_json, origin, source_kind,
                    model_id, source_sub_sha256, license_info, stale, created_at, updated_at
                FROM entities;
                """,
                "CREATE INDEX IF NOT EXISTS idx_entities_title ON entities(title_key, trust_tier);",
            ),
            (
                "glossary_rules",
                """
                CREATE TABLE glossary_rules_v3 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
                    entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
                    source_lang TEXT NOT NULL DEFAULT '',
                    target_lang TEXT NOT NULL,
                    source_term TEXT NOT NULL,
                    target_term TEXT NOT NULL DEFAULT '',
                    dnt INTEGER NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',
                    trust_tier TEXT NOT NULL DEFAULT 'candidate',
                    season INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'user',
                    source_kind TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    source_sub_sha256 TEXT NOT NULL DEFAULT '',
                    license_info TEXT NOT NULL DEFAULT '',
                    stale INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(title_key, source_lang, target_lang, source_term COLLATE NOCASE, season)
                );
                """,
                """
                INSERT INTO glossary_rules_v3(
                    id, title_key, entity_id, source_lang, target_lang, source_term, target_term,
                    dnt, note, trust_tier, season, origin, source_kind, model_id, source_sub_sha256,
                    license_info, stale, created_at, updated_at
                )
                SELECT
                    id, title_key, entity_id, source_lang, target_lang, source_term, target_term,
                    dnt, note, trust_tier, COALESCE(season, 0), origin, source_kind, model_id, source_sub_sha256,
                    license_info, stale, created_at, updated_at
                FROM glossary_rules;
                """,
                "CREATE INDEX IF NOT EXISTS idx_glossary_title_lang ON glossary_rules(title_key, target_lang, trust_tier);",
            ),
            (
                "register_rules",
                """
                CREATE TABLE register_rules_v3 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title_key TEXT NOT NULL REFERENCES titles(title_key) ON DELETE CASCADE,
                    from_entity TEXT NOT NULL,
                    to_entity TEXT NOT NULL,
                    target_lang TEXT NOT NULL,
                    register TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    trust_tier TEXT NOT NULL DEFAULT 'candidate',
                    season INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'user',
                    source_kind TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    source_sub_sha256 TEXT NOT NULL DEFAULT '',
                    stale INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(title_key, from_entity COLLATE NOCASE, to_entity COLLATE NOCASE, target_lang, season)
                );
                """,
                """
                INSERT INTO register_rules_v3(
                    id, title_key, from_entity, to_entity, target_lang, register, note,
                    trust_tier, season, origin, source_kind, model_id, source_sub_sha256,
                    stale, created_at, updated_at
                )
                SELECT
                    id, title_key, from_entity, to_entity, target_lang, register, note,
                    trust_tier, COALESCE(season, 0), origin, source_kind, model_id, source_sub_sha256,
                    stale, created_at, updated_at
                FROM register_rules;
                """,
                "CREATE INDEX IF NOT EXISTS idx_register_title_lang ON register_rules(title_key, target_lang, trust_tier);",
            ),
        ]
        to_rebuild: list[tuple[str, str, str, str]] = []
        for tbl, create_sql, copy_sql, idx_sql in specs:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?;",
                (tbl,),
            ).fetchone()
            ddl = str(row["sql"] or "") if row else ""
            if ddl and ", season)" not in ddl.lower().replace(" ", ""):
                # Normalize whitespace to detect `, season)` cleanly.
                compact_ddl = "".join(ddl.lower().split())
                if ",season)" not in compact_ddl:
                    to_rebuild.append((tbl, create_sql, copy_sql, idx_sql))
        if not to_rebuild:
            return

        # PRAGMA foreign_keys must be toggled outside a transaction in SQLite.
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for tbl, create_sql, copy_sql, idx_sql in to_rebuild:
                conn.execute(f"DROP TABLE IF EXISTS {tbl}_v3;")
                conn.execute(create_sql)
                conn.execute(copy_sql)
                conn.execute(f"DROP TABLE {tbl};")
                conn.execute(f"ALTER TABLE {tbl}_v3 RENAME TO {tbl};")
                conn.execute(idx_sql)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?);", (SCHEMA_VERSION,))
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ storage & compaction

    def db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def storage_status(self) -> dict[str, Any]:
        db_bytes = self.db_size_bytes()
        if db_bytes >= self.limit_bytes:
            state = "compacting"
        elif db_bytes >= self.warn_bytes:
            state = "warning"
        else:
            state = "ok"
        return {
            "db_bytes": db_bytes,
            "warn_bytes": self.warn_bytes,
            "limit_bytes": self.limit_bytes,
            "hard_cap_bytes": self.hard_cap_bytes,
            "status": state,
        }

    def compact(self, *, force: bool = False, pages_per_step: int = 256) -> dict[str, Any]:
        """Reclaim space safely via incremental_vacuum + wal_checkpoint(TRUNCATE).

        Never invokes full VACUUM (which spikes disk usage 2x under the 64 MiB probe wall).
        Prunes oldest unpinned stale/candidate/external_prose entries when above limit_bytes.
        """
        before = self.db_size_bytes()
        pruned_cards = 0
        pruned_entities = 0
        pruned_glossary = 0
        pruned_provenance = 0

        if force or before >= self.limit_bytes:
            with self.write_tx() as conn:
                # 1. Remove stale candidates first (never pinned/metadata).
                cur = conn.execute(
                    "DELETE FROM fact_cards WHERE stale = 1 AND trust_tier = 'candidate';"
                )
                pruned_cards += cur.rowcount
                cur = conn.execute(
                    "DELETE FROM glossary_rules WHERE stale = 1 AND trust_tier = 'candidate';"
                )
                pruned_glossary += cur.rowcount
                cur = conn.execute(
                    "DELETE FROM entities WHERE stale = 1 AND trust_tier = 'candidate';"
                )
                pruned_entities += cur.rowcount
                cur = conn.execute("DELETE FROM provenance WHERE stale = 1;")
                pruned_provenance += cur.rowcount
                self._resync_deleted_fts(conn)

            self._incremental_reclaim(pages_per_step)

            # 2. If still above target_bytes, LRU-evict oldest unpinned candidate / external_prose cards.
            rounds = 0
            while self.db_size_bytes() > self.target_bytes and rounds < 20:
                rounds += 1
                with self.write_tx() as conn:
                    rows = conn.execute(
                        """
                        SELECT id FROM fact_cards
                        WHERE trust_tier NOT IN ('pinned', 'metadata', 'human_sub', 'banned')
                          AND (origin IN ('external_prose', 'ai_translated', 'external_pack') OR trust_tier = 'candidate')
                        ORDER BY updated_at ASC
                        LIMIT 100;
                        """
                    ).fetchall()
                    if not rows:
                        # Also prune oldest non-pinned candidate entities/glossary if cards exhausted.
                        g_rows = conn.execute(
                            "SELECT id FROM glossary_rules WHERE trust_tier = 'candidate' ORDER BY updated_at ASC LIMIT 100;"
                        ).fetchall()
                        e_rows = conn.execute(
                            "SELECT id FROM entities WHERE trust_tier = 'candidate' ORDER BY updated_at ASC LIMIT 100;"
                        ).fetchall()
                        if not g_rows and not e_rows:
                            break
                        if g_rows:
                            ids = [r["id"] for r in g_rows]
                            conn.execute(
                                f"DELETE FROM glossary_rules WHERE id IN ({','.join('?' * len(ids))});", ids
                            )
                            pruned_glossary += len(ids)
                        if e_rows:
                            ids = [r["id"] for r in e_rows]
                            conn.execute(
                                f"DELETE FROM entities WHERE id IN ({','.join('?' * len(ids))});", ids
                            )
                            pruned_entities += len(ids)
                    else:
                        ids = [r["id"] for r in rows]
                        conn.execute(
                            f"DELETE FROM fact_cards WHERE id IN ({','.join('?' * len(ids))});", ids
                        )
                        pruned_cards += len(ids)
                        self._resync_deleted_fts(conn)
                self._incremental_reclaim(pages_per_step)
        else:
            self._incremental_reclaim(pages_per_step)

        after = self.db_size_bytes()
        return {
            "ok": True,
            "before_bytes": before,
            "after_bytes": after,
            "reclaimed_bytes": max(0, before - after),
            "pruned": {
                "fact_cards": pruned_cards,
                "entities": pruned_entities,
                "glossary": pruned_glossary,
                "provenance": pruned_provenance,
            },
            "storage": self.storage_status(),
        }

    def _incremental_reclaim(self, pages: int) -> None:
        conn = self._connect()
        try:
            # PRAGMA incremental_vacuum and wal_checkpoint must be stepped via fetchall() in sqlite3.
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()
            conn.execute(f"PRAGMA incremental_vacuum({max(1, int(pages))});").fetchall()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()
        finally:
            conn.close()

    def _maybe_auto_compact(self) -> None:
        if self.db_size_bytes() >= self.limit_bytes:
            self.compact(force=False)

    # ------------------------------------------------------------------ FTS5 maintenance

    def _upsert_fts(self, conn: sqlite3.Connection, title_key: str, card_id: int, summary: str, entities_list: list[str]) -> None:
        entities_text = " ".join(entities_list)
        conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id = ?;", (card_id,))
        conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id = ?;", (card_id,))
        conn.execute(
            "INSERT INTO fact_cards_fts_u61(title_key, card_id, summary, entities_text) VALUES (?, ?, ?, ?);",
            (title_key, card_id, summary, entities_text),
        )
        conn.execute(
            "INSERT INTO fact_cards_fts_tri(title_key, card_id, summary, entities_text) VALUES (?, ?, ?, ?);",
            (title_key, card_id, summary, entities_text),
        )

    def _delete_fts_for_title(self, conn: sqlite3.Connection, title_key: str) -> None:
        conn.execute("DELETE FROM fact_cards_fts_u61 WHERE title_key = ?;", (title_key,))
        conn.execute("DELETE FROM fact_cards_fts_tri WHERE title_key = ?;", (title_key,))

    def _resync_deleted_fts(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id NOT IN (SELECT id FROM fact_cards);")
        conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id NOT IN (SELECT id FROM fact_cards);")
        conn.execute("INSERT INTO fact_cards_fts_u61(fact_cards_fts_u61) VALUES('optimize');")
        conn.execute("INSERT INTO fact_cards_fts_tri(fact_cards_fts_tri) VALUES('optimize');")

    # ------------------------------------------------------------------ titles, bindings & drift

    def ensure_title(self, media: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Upsert a title and detect external-ID drift on existing owner bindings.

        Returns (title_key, drift_info).
        """
        expected_key = canonical_title_key(media)
        binding = owner_binding_key(media)
        now = _now_iso()

        media_type = str(media.get("media_type") or media.get("type") or "movie").strip().lower()
        if media_type in ("episode", "show", "tv"):
            media_type = "series"
        is_episode_leaf = bool(media.get("_is_episode_leaf"))
        title_str = clean_text(media.get("title") or "", max_chars=200)
        original_title = clean_text(media.get("original_title") or "", max_chars=200)
        year = media.get("year")
        year_int = int(year) if isinstance(year, int) and not isinstance(year, bool) else None
        orig_lang = normalize_lang(media.get("original_lang") or media.get("original_language") or "")
        overview = clean_text(media.get("overview") or "", max_chars=1000)
        tags = [clean_text(t, max_chars=40) for t in (media.get("tags") or []) if clean_text(t, max_chars=40)]
        tmdb_id = str(media.get("tmdb_id") or media.get("tmdbId") or "").strip()
        tvdb_id = str(media.get("tvdb_id") or media.get("tvdbId") or "").strip()
        imdb_id = str(media.get("imdb_id") or media.get("imdbId") or "").strip()
        sport_str = clean_text(media.get("sport") or "", max_chars=80)
        auto_parent_key = clean_text(media.get("auto_parent_title_key") or "", max_chars=128)
        if auto_parent_key == expected_key:
            auto_parent_key = ""

        drift = {
            "detected": False,
            "stored_title_key": None,
            "expected_title_key": expected_key,
            "reason": None,
        }

        with self.write_tx() as conn:
            migrate_from_local_key = ""
            obsolete_legacy_binding: tuple[str, str, str] | None = None
            if binding is not None:
                owner_kind, owner_id, arr_inst = binding
                existing_b = conn.execute(
                    """
                    SELECT title_key, bound_tmdb_id, bound_tvdb_id, bound_imdb_id
                    FROM title_bindings
                    WHERE owner_kind = ? AND owner_id = ? AND arr_instance_id = ?;
                    """,
                    (owner_kind, owner_id, arr_inst),
                ).fetchone()
                if existing_b is None and owner_kind == "local_group":
                    legacy_b = conn.execute(
                        """
                        SELECT tb.title_key, tb.bound_tmdb_id, tb.bound_tvdb_id, tb.bound_imdb_id,
                               t.title AS legacy_title, t.tmdb_id AS legacy_tmdb_id,
                               t.tvdb_id AS legacy_tvdb_id, t.imdb_id AS legacy_imdb_id
                        FROM title_bindings tb
                        LEFT JOIN titles t ON t.title_key = tb.title_key
                        WHERE tb.owner_kind = 'local' AND tb.owner_id = ? AND tb.arr_instance_id = ?;
                        """,
                        (owner_id, arr_inst),
                    ).fetchone()
                    if legacy_b is not None:
                        leg_key = str(legacy_b["title_key"] or "")
                        leg_title_low = clean_text(legacy_b["legacy_title"] or "", max_chars=200).lower()
                        req_title_low = title_str.lower()
                        same_ext = (
                            (bool(tmdb_id) and tmdb_id == str(legacy_b["legacy_tmdb_id"] or ""))
                            or (bool(tvdb_id) and tvdb_id == str(legacy_b["legacy_tvdb_id"] or ""))
                            or (bool(imdb_id) and imdb_id == str(legacy_b["legacy_imdb_id"] or ""))
                        )
                        same_title = bool(req_title_low and leg_title_low and req_title_low == leg_title_low)
                        if leg_key == expected_key or (
                            leg_key.startswith("local:") and (same_title or same_ext)
                        ):
                            existing_b = legacy_b
                            obsolete_legacy_binding = ("local", owner_id, arr_inst)
                if existing_b is not None:
                    stored_key = existing_b["title_key"]
                    conflict_reasons: list[str] = []
                    if stored_key != expected_key:
                        if tmdb_id and existing_b["bound_tmdb_id"] and tmdb_id != existing_b["bound_tmdb_id"]:
                            conflict_reasons.append(f"tmdb_id changed {existing_b['bound_tmdb_id']} -> {tmdb_id}")
                        if tvdb_id and existing_b["bound_tvdb_id"] and tvdb_id != existing_b["bound_tvdb_id"]:
                            conflict_reasons.append(f"tvdb_id changed {existing_b['bound_tvdb_id']} -> {tvdb_id}")
                        if imdb_id and existing_b["bound_imdb_id"] and imdb_id != existing_b["bound_imdb_id"]:
                            conflict_reasons.append(f"imdb_id changed {existing_b['bound_imdb_id']} -> {imdb_id}")
                        if not conflict_reasons and not stored_key.startswith("local:"):
                            conflict_reasons.append(f"title_key changed {stored_key} -> {expected_key}")
                    if conflict_reasons:
                        reason_text = "; ".join(conflict_reasons)
                        drift = {
                            "detected": True,
                            "stored_title_key": stored_key,
                            "expected_title_key": expected_key,
                            "reason": reason_text,
                        }
                        conn.execute(
                            "UPDATE titles SET drift_flagged = 1, drift_detail = ?, updated_at = ? WHERE title_key = ?;",
                            (reason_text, now, stored_key),
                        )
                        return stored_key, drift
                    if stored_key != expected_key and stored_key.startswith("local:"):
                        migrate_from_local_key = stored_key

            existing_t = conn.execute(
                "SELECT title_key, parent_title_key, parent_unlinked, drift_flagged, drift_detail FROM titles WHERE title_key = ?;",
                (expected_key,),
            ).fetchone()
            if existing_t is None:
                conn.execute(
                    """
                    INSERT INTO titles(
                        title_key, media_type, title, original_title, year, original_lang,
                        overview, tags_json, tmdb_id, tvdb_id, imdb_id, parent_title_key, sport,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        expected_key, media_type, title_str, original_title, year_int, orig_lang,
                        overview, json.dumps(tags), tmdb_id, tvdb_id, imdb_id, auto_parent_key, sport_str,
                        now, now,
                    ),
                )
            else:
                explicitly_unlinked = bool(existing_t["parent_unlinked"])
                effective_parent = (
                    auto_parent_key
                    if auto_parent_key
                    and not str(existing_t["parent_title_key"] or "").strip()
                    and not explicitly_unlinked
                    else ""
                )
                # Episode targets must never overwrite an existing non-empty parent Series title.
                update_title_str = "" if is_episode_leaf else title_str
                conn.execute(
                    """
                    UPDATE titles SET
                        title = CASE WHEN ? != '' THEN ? WHEN title = '' AND ? != '' THEN ? ELSE title END,
                        original_title = CASE WHEN ? != '' THEN ? ELSE original_title END,
                        year = COALESCE(?, year),
                        original_lang = CASE WHEN ? != '' THEN ? ELSE original_lang END,
                        overview = CASE WHEN ? != '' THEN ? ELSE overview END,
                        tmdb_id = CASE WHEN ? != '' THEN ? ELSE tmdb_id END,
                        tvdb_id = CASE WHEN ? != '' THEN ? ELSE tvdb_id END,
                        imdb_id = CASE WHEN ? != '' THEN ? ELSE imdb_id END,
                        parent_title_key = CASE WHEN ? != '' AND parent_title_key = '' AND parent_unlinked = 0 THEN ? ELSE parent_title_key END,
                        sport = CASE WHEN ? != '' THEN ? ELSE sport END,
                        updated_at = ?
                    WHERE title_key = ?;
                    """,
                    (
                        update_title_str, update_title_str, title_str, title_str,
                        original_title, original_title, year_int,
                        orig_lang, orig_lang, overview, overview,
                        tmdb_id, tmdb_id, tvdb_id, tvdb_id, imdb_id, imdb_id,
                        effective_parent, effective_parent, sport_str, sport_str,
                        now, expected_key,
                    ),
                )
                if existing_t["drift_flagged"]:
                    drift = {
                        "detected": True,
                        "stored_title_key": expected_key,
                        "expected_title_key": expected_key,
                        "reason": existing_t["drift_detail"] or "External ID drift flagged",
                    }

            # Ensure auto-linked parent sports league row exists (preserving any existing title/sport).
            if auto_parent_key:
                parent_exists = conn.execute(
                    "SELECT title_key FROM titles WHERE title_key = ?;",
                    (auto_parent_key,),
                ).fetchone()
                league_title = clean_text(media.get("league_title") or "", max_chars=200)
                if parent_exists is None:
                    conn.execute(
                        """
                        INSERT INTO titles(
                            title_key, media_type, title, sport, created_at, updated_at
                        ) VALUES (?, 'sports', ?, ?, ?, ?);
                        """,
                        (auto_parent_key, league_title, sport_str, now, now),
                    )
                elif league_title or sport_str:
                    conn.execute(
                        """
                        UPDATE titles SET
                            title = CASE WHEN ? != '' AND title = '' THEN ? ELSE title END,
                            sport = CASE WHEN ? != '' AND sport = '' THEN ? ELSE sport END,
                            updated_at = ?
                        WHERE title_key = ?;
                        """,
                        (league_title, league_title, sport_str, sport_str, now, auto_parent_key),
                    )

            if migrate_from_local_key:
                self._merge_legacy_local_title(conn, migrate_from_local_key, expected_key, now)
            if obsolete_legacy_binding is not None:
                conn.execute(
                    "DELETE FROM title_bindings WHERE owner_kind = ? AND owner_id = ? AND arr_instance_id = ?;",
                    obsolete_legacy_binding,
                )

            if binding is not None:
                owner_kind, owner_id, arr_inst = binding
                conn.execute(
                    """
                    INSERT INTO title_bindings(
                        owner_kind, owner_id, arr_instance_id, title_key,
                        bound_tmdb_id, bound_tvdb_id, bound_imdb_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(owner_kind, owner_id, arr_instance_id) DO UPDATE SET
                        title_key = excluded.title_key,
                        bound_tmdb_id = CASE WHEN excluded.bound_tmdb_id != '' THEN excluded.bound_tmdb_id ELSE title_bindings.bound_tmdb_id END,
                        bound_tvdb_id = CASE WHEN excluded.bound_tvdb_id != '' THEN excluded.bound_tvdb_id ELSE title_bindings.bound_tvdb_id END,
                        bound_imdb_id = CASE WHEN excluded.bound_imdb_id != '' THEN excluded.bound_imdb_id ELSE title_bindings.bound_imdb_id END,
                        updated_at = excluded.updated_at;
                    """,
                    (owner_kind, owner_id, arr_inst, expected_key, tmdb_id, tvdb_id, imdb_id, now),
                )

        return expected_key, drift

    def _merge_legacy_local_title(
        self,
        conn: sqlite3.Connection,
        old_key: str,
        new_key: str,
        now: str,
    ) -> None:
        """Migrate stored memory rows from a legacy local:* title_key into new_key without losing data."""
        if not old_key or old_key == new_key:
            return
        old_t = conn.execute("SELECT * FROM titles WHERE title_key = ?;", (old_key,)).fetchone()
        if old_t is None:
            return

        # Carry over any non-empty title metadata when new_key has blank fields.
        conn.execute(
            """
            UPDATE titles SET
                title = CASE WHEN title = '' AND ? != '' THEN ? ELSE title END,
                original_title = CASE WHEN original_title = '' AND ? != '' THEN ? ELSE original_title END,
                year = COALESCE(year, ?),
                original_lang = CASE WHEN original_lang = '' AND ? != '' THEN ? ELSE original_lang END,
                overview = CASE WHEN overview = '' AND ? != '' THEN ? ELSE overview END,
                parent_title_key = CASE WHEN parent_title_key = '' AND parent_unlinked = 0 AND ? != '' AND ? != ? THEN ? ELSE parent_title_key END,
                sport = CASE WHEN sport = '' AND ? != '' THEN ? ELSE sport END,
                updated_at = ?
            WHERE title_key = ?;
            """,
            (
                old_t["title"], old_t["title"],
                old_t["original_title"], old_t["original_title"],
                old_t["year"],
                old_t["original_lang"], old_t["original_lang"],
                old_t["overview"], old_t["overview"],
                old_t["parent_title_key"], old_t["parent_title_key"], new_key, old_t["parent_title_key"],
                old_t["sport"], old_t["sport"],
                now, new_key,
            ),
        )

        # Entities + aliases (re-pointing glossary_rules.entity_id when merging duplicates).
        for oe in conn.execute("SELECT * FROM entities WHERE title_key = ?;", (old_key,)).fetchall():
            existing_e = conn.execute(
                """
                SELECT id, trust_tier, gender, role, short_desc, prominence
                FROM entities
                WHERE title_key = ? AND canonical_name = ? COLLATE NOCASE AND season = ?;
                """,
                (new_key, oe["canonical_name"], oe["season"]),
            ).fetchone()
            if existing_e is None:
                conn.execute("UPDATE entities SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, oe["id"]))
                conn.execute("UPDATE entity_aliases SET title_key = ? WHERE entity_id = ?;", (new_key, oe["id"]))
            else:
                target_eid = int(existing_e["id"])
                if trust_rank(oe["trust_tier"]) > trust_rank(existing_e["trust_tier"]):
                    conn.execute(
                        "UPDATE entities SET trust_tier = ?, updated_at = ? WHERE id = ?;",
                        (oe["trust_tier"], now, target_eid),
                    )
                conn.execute(
                    """
                    UPDATE entities SET
                        gender = CASE WHEN gender = '' AND ? != '' THEN ? ELSE gender END,
                        role = CASE WHEN role = '' AND ? != '' THEN ? ELSE role END,
                        short_desc = CASE WHEN short_desc = '' AND ? != '' THEN ? ELSE short_desc END,
                        prominence = MAX(prominence, ?),
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        oe["gender"], oe["gender"],
                        oe["role"], oe["role"],
                        oe["short_desc"], oe["short_desc"],
                        float(oe["prominence"] or 0.0),
                        now, target_eid,
                    ),
                )
                for oa in conn.execute(
                    "SELECT lang, surface_form, is_canonical, trust_tier FROM entity_aliases WHERE entity_id = ?;",
                    (oe["id"],),
                ).fetchall():
                    self._insert_alias_conn(
                        conn,
                        target_eid,
                        new_key,
                        str(oa["lang"] or ""),
                        str(oa["surface_form"] or ""),
                        is_canonical=bool(oa["is_canonical"]),
                        trust_tier=str(oa["trust_tier"] or "candidate"),
                    )
                conn.execute("DELETE FROM entity_aliases WHERE entity_id = ?;", (oe["id"],))
                conn.execute("UPDATE glossary_rules SET entity_id = ? WHERE entity_id = ?;", (target_eid, oe["id"]))
                conn.execute("DELETE FROM entities WHERE id = ?;", (oe["id"],))

        # Glossary rules.
        for og in conn.execute("SELECT * FROM glossary_rules WHERE title_key = ?;", (old_key,)).fetchall():
            existing_g = conn.execute(
                """
                SELECT id, trust_tier FROM glossary_rules
                WHERE title_key = ? AND source_lang = ? AND target_lang = ?
                  AND source_term = ? COLLATE NOCASE AND season = ?;
                """,
                (new_key, og["source_lang"], og["target_lang"], og["source_term"], og["season"]),
            ).fetchone()
            if existing_g is None:
                conn.execute("UPDATE glossary_rules SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, og["id"]))
            elif trust_rank(og["trust_tier"]) > trust_rank(existing_g["trust_tier"]):
                conn.execute("DELETE FROM glossary_rules WHERE id = ?;", (existing_g["id"],))
                conn.execute("UPDATE glossary_rules SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, og["id"]))
            else:
                conn.execute("DELETE FROM glossary_rules WHERE id = ?;", (og["id"],))

        # Register rules.
        for oreg in conn.execute("SELECT * FROM register_rules WHERE title_key = ?;", (old_key,)).fetchall():
            existing_r = conn.execute(
                """
                SELECT id, trust_tier FROM register_rules
                WHERE title_key = ? AND from_entity = ? COLLATE NOCASE
                  AND to_entity = ? COLLATE NOCASE AND target_lang = ? AND season = ?;
                """,
                (new_key, oreg["from_entity"], oreg["to_entity"], oreg["target_lang"], oreg["season"]),
            ).fetchone()
            if existing_r is None:
                conn.execute("UPDATE register_rules SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, oreg["id"]))
            elif trust_rank(oreg["trust_tier"]) > trust_rank(existing_r["trust_tier"]):
                conn.execute("DELETE FROM register_rules WHERE id = ?;", (existing_r["id"],))
                conn.execute("UPDATE register_rules SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, oreg["id"]))
            else:
                conn.execute("DELETE FROM register_rules WHERE id = ?;", (oreg["id"],))

        # Fact cards, vectors, and FTS indexes.
        for of in conn.execute("SELECT * FROM fact_cards WHERE title_key = ?;", (old_key,)).fetchall():
            existing_f = conn.execute(
                "SELECT id, trust_tier FROM fact_cards WHERE title_key = ? AND summary_fingerprint = ?;",
                (new_key, of["summary_fingerprint"]),
            ).fetchone()
            if existing_f is None:
                conn.execute("UPDATE fact_cards SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, of["id"]))
                conn.execute("UPDATE fact_vectors SET title_key = ?, updated_at = ? WHERE card_id = ?;", (new_key, now, of["id"]))
                self._upsert_fts(conn, new_key, int(of["id"]), of["summary"], json.loads(of["subject_entities_json"] or "[]"))
            elif trust_rank(of["trust_tier"]) > trust_rank(existing_f["trust_tier"]):
                conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id = ?;", (existing_f["id"],))
                conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id = ?;", (existing_f["id"],))
                conn.execute("DELETE FROM fact_cards WHERE id = ?;", (existing_f["id"],))
                conn.execute("UPDATE fact_cards SET title_key = ?, updated_at = ? WHERE id = ?;", (new_key, now, of["id"]))
                conn.execute("UPDATE fact_vectors SET title_key = ?, updated_at = ? WHERE card_id = ?;", (new_key, now, of["id"]))
                self._upsert_fts(conn, new_key, int(of["id"]), of["summary"], json.loads(of["subject_entities_json"] or "[]"))
            else:
                conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id = ?;", (of["id"],))
                conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id = ?;", (of["id"],))
                conn.execute("DELETE FROM fact_cards WHERE id = ?;", (of["id"],))

        # External bindings, provenance, job results, child parent links, and title bindings.
        conn.execute(
            "UPDATE OR IGNORE external_bindings SET title_key = ?, updated_at = ? WHERE title_key = ?;",
            (new_key, now, old_key),
        )
        conn.execute("DELETE FROM external_bindings WHERE title_key = ?;", (old_key,))
        conn.execute("UPDATE provenance SET title_key = ? WHERE title_key = ?;", (new_key, old_key))
        conn.execute("UPDATE job_results SET title_key = ? WHERE title_key = ?;", (new_key, old_key))
        conn.execute("UPDATE titles SET parent_title_key = ?, updated_at = ? WHERE parent_title_key = ?;", (new_key, now, old_key))
        conn.execute("UPDATE title_bindings SET title_key = ?, updated_at = ? WHERE title_key = ?;", (new_key, now, old_key))
        self._delete_fts_for_title(conn, old_key)
        conn.execute("DELETE FROM titles WHERE title_key = ?;", (old_key,))

    def resolve_drift(self, media: dict[str, Any], resolution: str) -> dict[str, Any]:
        """Resolve a detected external-ID drift by either 'rebind' or 'reset'."""
        expected_key = canonical_title_key(media)
        binding = owner_binding_key(media)
        now = _now_iso()
        tmdb_id = str(media.get("tmdb_id") or media.get("tmdbId") or "").strip()
        tvdb_id = str(media.get("tvdb_id") or media.get("tvdbId") or "").strip()
        imdb_id = str(media.get("imdb_id") or media.get("imdbId") or "").strip()

        with self.write_tx() as conn:
            stored_key = expected_key
            if binding is not None:
                row = conn.execute(
                    "SELECT title_key FROM title_bindings WHERE owner_kind=? AND owner_id=? AND arr_instance_id=?;",
                    binding,
                ).fetchone()
                if row is not None:
                    stored_key = row["title_key"]

            if resolution == "reset":
                self._delete_fts_for_title(conn, stored_key)
                conn.execute("DELETE FROM titles WHERE title_key = ?;", (stored_key,))
                if binding is not None:
                    conn.execute(
                        "DELETE FROM title_bindings WHERE owner_kind=? AND owner_id=? AND arr_instance_id=?;",
                        binding,
                    )
            else:
                # Rebind: keep existing memory under expected_key (or clear drift flag).
                if stored_key != expected_key:
                    exists_new = conn.execute(
                        "SELECT 1 FROM titles WHERE title_key = ?;", (expected_key,)
                    ).fetchone()
                    if exists_new is None:
                        old_title = conn.execute(
                            "SELECT * FROM titles WHERE title_key = ?;", (stored_key,)
                        ).fetchone()
                        if old_title is not None:
                            # Migrate parent and child rows in strict FK-safe order
                            # (PRAGMA foreign_keys = OFF has no effect inside BEGIN IMMEDIATE).
                            other_cols = [c for c in old_title.keys() if c != "title_key"]
                            col_list = ", ".join(["title_key", *other_cols])
                            placeholders = ", ".join("?" * (1 + len(other_cols)))
                            conn.execute(
                                f"INSERT INTO titles ({col_list}) VALUES ({placeholders});",
                                (expected_key, *[old_title[c] for c in other_cols]),
                            )
                            for tbl in (
                                "title_bindings",
                                "external_bindings",
                                "entities",
                                "entity_aliases",
                                "glossary_rules",
                                "register_rules",
                                "fact_cards",
                                "fact_vectors",
                                "provenance",
                                "job_results",
                            ):
                                conn.execute(
                                    f"UPDATE {tbl} SET title_key = ? WHERE title_key = ?;",
                                    (expected_key, stored_key),
                                )
                            conn.execute(
                                "UPDATE titles SET parent_title_key = ?, updated_at = ? WHERE parent_title_key = ?;",
                                (expected_key, now, stored_key),
                            )
                            for fc in conn.execute(
                                "SELECT id, summary, subject_entities_json FROM fact_cards WHERE title_key = ?;",
                                (expected_key,),
                            ).fetchall():
                                self._upsert_fts(
                                    conn,
                                    expected_key,
                                    int(fc["id"]),
                                    fc["summary"],
                                    json.loads(fc["subject_entities_json"] or "[]"),
                                )
                            self._delete_fts_for_title(conn, stored_key)
                            conn.execute("DELETE FROM titles WHERE title_key = ?;", (stored_key,))
                    else:
                        conn.execute(
                            "UPDATE titles SET drift_flagged = 0, drift_detail = '', updated_at = ? WHERE title_key = ?;",
                            (now, stored_key),
                        )
                conn.execute(
                    """
                    UPDATE titles SET drift_flagged = 0, drift_detail = '',
                        tmdb_id = CASE WHEN ? != '' THEN ? ELSE tmdb_id END,
                        tvdb_id = CASE WHEN ? != '' THEN ? ELSE tvdb_id END,
                        imdb_id = CASE WHEN ? != '' THEN ? ELSE imdb_id END,
                        updated_at = ?
                    WHERE title_key = ?;
                    """,
                    (tmdb_id, tmdb_id, tvdb_id, tvdb_id, imdb_id, imdb_id, now, expected_key),
                )
                if binding is not None:
                    conn.execute(
                        """
                        UPDATE title_bindings SET title_key = ?, bound_tmdb_id = ?, bound_tvdb_id = ?,
                            bound_imdb_id = ?, updated_at = ?
                        WHERE owner_kind=? AND owner_id=? AND arr_instance_id=?;
                        """,
                        (expected_key, tmdb_id, tvdb_id, imdb_id, now, *binding),
                    )
        if resolution == "reset":
            self.ensure_title(media)
        return {"ok": True, "resolution": resolution, "title_key": expected_key}

    def add_external_binding(
        self,
        title_key: str,
        provider: str,
        external_id: str,
        *,
        season_from: int = 0,
        season_to: int = 0,
        verified: bool = True,
    ) -> None:
        now = _now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO external_bindings(
                    title_key, provider, external_id, season_from, season_to, verified, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(title_key, provider, external_id, season_from, season_to) DO UPDATE SET
                    verified = MAX(external_bindings.verified, excluded.verified),
                    updated_at = excluded.updated_at;
                """,
                (title_key, provider, str(external_id), int(season_from), int(season_to), 1 if verified else 0, now),
            )

    def delete_title(self, title_key: str) -> bool:
        with self.write_tx() as conn:
            self._delete_fts_for_title(conn, title_key)
            cur = conn.execute("DELETE FROM titles WHERE title_key = ?;", (title_key,))
            deleted = cur.rowcount > 0
        self._incremental_reclaim(64)
        return deleted

    # ------------------------------------------------------------------ staleness on subtitle replacement

    def mark_episode_candidates_stale(
        self,
        title_key: str,
        season: int,
        episode: int,
        new_source_sub_sha256: str,
    ) -> int:
        """Mark prior candidate rows for (season, episode) stale when source subtitle hash changes."""
        if not new_source_sub_sha256:
            return 0
        marked = 0
        with self.write_tx() as conn:
            old_shas = [
                r["source_sub_sha256"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT source_sub_sha256 FROM provenance
                    WHERE title_key = ? AND season = ? AND episode = ?
                      AND source_sub_sha256 != '' AND source_sub_sha256 != ?;
                    """,
                    (title_key, int(season), int(episode), new_source_sub_sha256),
                ).fetchall()
            ]
            if not old_shas:
                return 0
            ep_tag = f"S{int(season):02d}E{int(episode):02d}"
            placeholders = ",".join("?" * len(old_shas))
            prov_rows = conn.execute(
                f"""
                SELECT DISTINCT record_type, record_id FROM provenance
                WHERE title_key = ? AND season = ? AND episode = ?
                  AND source_sub_sha256 IN ({placeholders});
                """,
                [title_key, int(season), int(episode), *old_shas],
            ).fetchall()
            prov_ids_by_type: dict[str, list[int]] = {}
            for pr in prov_rows:
                prov_ids_by_type.setdefault(str(pr["record_type"]), []).append(int(pr["record_id"]))

            for tbl, rtype in (
                ("entities", "entity"),
                ("glossary_rules", "glossary"),
                ("register_rules", "register"),
                ("fact_cards", "fact_card"),
            ):
                rids = prov_ids_by_type.get(rtype) or []
                if rids:
                    id_ph = ",".join("?" * len(rids))
                    cur = conn.execute(
                        f"""
                        UPDATE {tbl} SET stale = 1
                        WHERE title_key = ? AND trust_tier = 'candidate'
                          AND (source_sub_sha256 IN ({placeholders}) OR id IN ({id_ph}));
                        """,
                        [title_key, *old_shas, *rids],
                    )
                else:
                    cur = conn.execute(
                        f"""
                        UPDATE {tbl} SET stale = 1
                        WHERE title_key = ? AND trust_tier = 'candidate'
                          AND source_sub_sha256 IN ({placeholders});
                        """,
                        [title_key, *old_shas],
                    )
                marked += cur.rowcount

            # Strip invalidated episode evidence from cross-episode candidate entities & glossary notes
            # so a replaced episode that drops a term does not retain stale multi-episode corroboration.
            if int(episode) > 0:
                ent_ids = prov_ids_by_type.get("entity") or []
                if ent_ids:
                    e_ph = ",".join("?" * len(ent_ids))
                    for er in conn.execute(
                        f"SELECT id, distinct_episodes_json FROM entities WHERE title_key = ? AND trust_tier = 'candidate' AND id IN ({e_ph});",
                        [title_key, *ent_ids],
                    ).fetchall():
                        eps = [x for x in json.loads(er["distinct_episodes_json"] or "[]") if x != ep_tag]
                        conn.execute(
                            "UPDATE entities SET distinct_episodes_json = ? WHERE id = ?;",
                            (json.dumps(sorted(set(eps))), er["id"]),
                        )
                gl_ids = prov_ids_by_type.get("glossary") or []
                if gl_ids:
                    g_ph = ",".join("?" * len(gl_ids))
                    for gr in conn.execute(
                        f"SELECT id, note, source_kind FROM glossary_rules WHERE title_key = ? AND trust_tier = 'candidate' AND source_kind = 'cross_episode' AND id IN ({g_ph});",
                        [title_key, *gl_ids],
                    ).fetchall():
                        rem_tags = sorted(t for t in set(re.findall(r"S\d{2}E\d{2}", str(gr["note"] or ""))) if t != ep_tag)
                        if len(rem_tags) >= 2:
                            new_note = f"Seen in {len(rem_tags)} episodes ({', '.join(rem_tags[:6])})"
                        elif len(rem_tags) == 1:
                            new_note = f"Cross-episode candidate ({rem_tags[0]})"
                        else:
                            new_note = ""
                        conn.execute(
                            "UPDATE glossary_rules SET note = ? WHERE id = ?;",
                            (new_note, gr["id"]),
                        )

            conn.execute(
                f"""
                UPDATE provenance SET stale = 1
                WHERE title_key = ? AND season = ? AND episode = ?
                  AND source_sub_sha256 IN ({placeholders});
                """,
                [title_key, int(season), int(episode), *old_shas],
            )
        return marked

    # ------------------------------------------------------------------ entities & aliases

    def upsert_entity(
        self,
        title_key: str,
        canonical_name: str,
        *,
        entity_type: str = "person",
        gender: str = "",
        role: str = "",
        short_desc: str = "",
        prominence: float = 0.0,
        trust_tier: str = "candidate",
        origin: str = "metadata",
        source_kind: str = "",
        model_id: str = "",
        source_sub_sha256: str = "",
        license_info: str = "",
        distinct_episodes: list[str] | None = None,
        aliases: list[dict[str, Any] | str] | None = None,
        season: int = 0,
        episode: int = 0,
        scope_season: int | None = None,
    ) -> int | None:
        """Upsert an entity respecting trust precedence, injection checks, and 500-entity cap."""
        strict_ext = trust_tier == "external_structured"
        name_cap = 50 if strict_ext else MAX_NAME_CHARS
        name = clean_text(canonical_name, max_chars=name_cap)
        ok, _ = validate_no_injection(name, strict_name=True)
        if not ok:
            return None
        tier = trust_tier if trust_tier in VALID_TRUST_TIERS else "candidate"
        etype = entity_type if entity_type in VALID_ENTITY_TYPES else "other"
        g = normalize_gender(gender)
        clean_role = clean_text(role, max_chars=MAX_ROLE_CHARS)
        if clean_role and not validate_no_injection(clean_role)[0]:
            clean_role = ""
        # Free-text descriptions from publicly editable external_structured are quarantined unless pinned/metadata.
        clean_desc = ""
        if not strict_ext:
            raw_desc = clean_text(short_desc, max_chars=MAX_NOTE_CHARS)
            if raw_desc and validate_no_injection(raw_desc)[0]:
                clean_desc = raw_desc

        ep_set = set(distinct_episodes or [])
        if season or episode:
            ep_set.add(f"S{int(season):02d}E{int(episode):02d}")
        if scope_season is not None:
            row_season = parse_season_int(scope_season)
        elif season and not episode:
            row_season = parse_season_int(season)
        else:
            row_season = 0
        now = _now_iso()

        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM entities WHERE title_key = ? AND canonical_name = ? COLLATE NOCASE AND season = ?;",
                (title_key, name, row_season),
            ).fetchone()
            if existing is None and row_season == 0:
                # Backward-compatible match on legacy migrated DBs if needed.
                existing = None

            effective_tier = tier
            if existing is not None:
                ex_tier = existing["trust_tier"]
                if ex_tier == "banned" and tier != "pinned":
                    return None
                merged_eps = sorted(set(json.loads(existing["distinct_episodes_json"] or "[]")) | ep_set)
                # Source-side entity auto-promotion across >= 2 DISTINCT episodes (NEVER target_term).
                if (
                    ex_tier == "candidate"
                    and tier == "candidate"
                    and origin in ("prescan", "ai_translated")
                    and len(merged_eps) >= 2
                ):
                    effective_tier = "promoted"
                if can_overwrite(ex_tier, effective_tier):
                    new_tier = (
                        "pinned"
                        if (ex_tier == "banned" and effective_tier == "pinned")
                        else (effective_tier if trust_rank(effective_tier) >= trust_rank(ex_tier) else ex_tier)
                    )
                    conn.execute(
                        """
                        UPDATE entities SET
                            entity_type = CASE WHEN ? != 'other' THEN ? ELSE entity_type END,
                            gender = CASE WHEN ? != '' THEN ? ELSE gender END,
                            role = CASE WHEN ? != '' THEN ? ELSE role END,
                            short_desc = CASE WHEN ? != '' THEN ? ELSE short_desc END,
                            prominence = MAX(prominence, ?),
                            trust_tier = ?,
                            distinct_episodes_json = ?,
                            stale = 0,
                            updated_at = ?
                        WHERE id = ?;
                        """,
                        (
                            etype, etype, g, g, clean_role, clean_role,
                            clean_desc, clean_desc, float(prominence),
                            new_tier, json.dumps(merged_eps), now, existing["id"],
                        ),
                    )
                    if ex_tier == "candidate" and effective_tier == "promoted":
                        conn.execute(
                            """
                            UPDATE entity_aliases SET trust_tier = 'promoted'
                            WHERE entity_id = ? AND title_key = ? AND lang = '' AND trust_tier = 'candidate';
                            """,
                            (existing["id"], title_key),
                        )
                else:
                    # Preserve higher-tier fields; only merge episode evidence & prominence.
                    conn.execute(
                        """
                        UPDATE entities SET
                            distinct_episodes_json = ?,
                            prominence = MAX(prominence, ?),
                            updated_at = ?
                        WHERE id = ?;
                        """,
                        (json.dumps(merged_eps), float(prominence), now, existing["id"]),
                    )
                entity_id = int(existing["id"])
            else:
                self._enforce_entity_cap(conn, title_key)
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO entities(
                            title_key, canonical_name, entity_type, gender, role, short_desc,
                            prominence, trust_tier, season, distinct_episodes_json, origin, source_kind,
                            model_id, source_sub_sha256, license_info, stale, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                        """,
                        (
                            title_key, name, etype, g, clean_role, clean_desc,
                            float(prominence), tier, row_season, json.dumps(sorted(ep_set)), origin, source_kind,
                            model_id, source_sub_sha256, license_info, now, now,
                        ),
                    )
                    entity_id = int(cur.lastrowid)
                except sqlite3.IntegrityError:
                    # Legacy migrated DB with UNIQUE(title_key, canonical_name) without season: update in place.
                    fallback_row = conn.execute(
                        "SELECT * FROM entities WHERE title_key = ? AND canonical_name = ? COLLATE NOCASE;",
                        (title_key, name),
                    ).fetchone()
                    if fallback_row is None:
                        raise
                    if fallback_row["trust_tier"] == "banned" and tier != "pinned":
                        return None
                    entity_id = int(fallback_row["id"])
                    if can_overwrite(fallback_row["trust_tier"], tier):
                        conn.execute(
                            """
                            UPDATE entities SET
                                entity_type = CASE WHEN ? != 'other' THEN ? ELSE entity_type END,
                                gender = CASE WHEN ? != '' THEN ? ELSE gender END,
                                role = CASE WHEN ? != '' THEN ? ELSE role END,
                                prominence = MAX(prominence, ?),
                                season = ?,
                                updated_at = ?
                            WHERE id = ?;
                            """,
                            (etype, etype, g, g, clean_role, clean_role, float(prominence), row_season, now, entity_id),
                        )

            # Always ensure canonical_name is indexed as an alias too.
            self._insert_alias_conn(conn, entity_id, title_key, "", name, is_canonical=True, trust_tier=effective_tier)
            for item in aliases or []:
                if isinstance(item, str):
                    a_form = item
                    a_lang = ""
                    a_canon = False
                elif isinstance(item, dict):
                    a_form = str(item.get("surface_form") or item.get("name") or "")
                    a_lang = normalize_lang(item.get("lang") or "")
                    a_canon = bool(item.get("is_canonical", False))
                else:
                    continue
                alias_tier = effective_tier if (a_lang == "" and effective_tier == "promoted") else tier
                self._insert_alias_conn(
                    conn, entity_id, title_key, a_lang, a_form, is_canonical=a_canon, trust_tier=alias_tier
                )

            conn.execute(
                """
                INSERT INTO provenance(
                    title_key, record_type, record_id, origin, source_kind, model_id,
                    source_sub_sha256, season, episode, created_at
                ) VALUES (?, 'entity', ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (title_key, entity_id, origin, source_kind, model_id, source_sub_sha256, int(season), int(episode), now),
            )
        self._maybe_auto_compact()
        return entity_id

    def _insert_alias_conn(
        self,
        conn: sqlite3.Connection,
        entity_id: int,
        title_key: str,
        lang: str,
        surface_form: str,
        *,
        is_canonical: bool = False,
        trust_tier: str = "candidate",
    ) -> None:
        cleaned = clean_text(surface_form, max_chars=MAX_NAME_CHARS)
        ok, _ = validate_no_injection(cleaned, strict_name=True)
        if not ok:
            return
        norm_lang = normalize_lang(lang)
        script = detect_script(cleaned)
        alias_tier = trust_tier if trust_tier in VALID_TRUST_TIERS else "candidate"
        existing = conn.execute(
            """
            SELECT id, trust_tier, is_canonical FROM entity_aliases
            WHERE entity_id = ? AND lang = ? AND surface_form = ? COLLATE NOCASE;
            """,
            (entity_id, norm_lang, cleaned),
        ).fetchone()
        if existing is not None:
            ex_tier = str(existing["trust_tier"] or "candidate")
            if ex_tier == "banned" and alias_tier != "pinned":
                return
            if can_overwrite(ex_tier, alias_tier):
                new_tier = (
                    "pinned"
                    if (ex_tier == "banned" and alias_tier == "pinned")
                    else (alias_tier if trust_rank(alias_tier) >= trust_rank(ex_tier) else ex_tier)
                )
                new_canon = max(int(existing["is_canonical"] or 0), 1 if is_canonical else 0)
                conn.execute(
                    """
                    UPDATE entity_aliases
                    SET surface_form = ?, script = ?, is_canonical = ?, trust_tier = ?
                    WHERE id = ?;
                    """,
                    (cleaned, script, new_canon, new_tier, existing["id"]),
                )
            return
        conn.execute(
            """
            INSERT INTO entity_aliases(entity_id, title_key, lang, surface_form, script, is_canonical, trust_tier)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (entity_id, title_key, norm_lang, cleaned, script, 1 if is_canonical else 0, alias_tier),
        )

    def _enforce_entity_cap(self, conn: sqlite3.Connection, title_key: str) -> None:
        count = conn.execute(
            "SELECT count(*) FROM entities WHERE title_key = ?;", (title_key,)
        ).fetchone()[0]
        if count < MAX_ENTITIES_PER_TITLE:
            return
        drop = conn.execute(
            """
            SELECT id FROM entities
            WHERE title_key = ? AND trust_tier NOT IN ('pinned', 'banned')
            ORDER BY
                CASE trust_tier
                    WHEN 'candidate' THEN 1
                    WHEN 'promoted' THEN 2
                    WHEN 'external_structured' THEN 3
                    ELSE 4
                END ASC,
                prominence ASC,
                updated_at ASC
            LIMIT 1;
            """,
            (title_key,),
        ).fetchone()
        if drop is not None:
            conn.execute("DELETE FROM entities WHERE id = ?;", (drop["id"],))

    # ------------------------------------------------------------------ glossary & register rules

    def upsert_glossary_rule(
        self,
        title_key: str,
        source_term: str,
        target_lang: str,
        *,
        target_term: str = "",
        source_lang: str = "",
        dnt: bool = False,
        note: str = "",
        trust_tier: str = "candidate",
        origin: str = "user",
        source_kind: str = "",
        model_id: str = "",
        source_sub_sha256: str = "",
        license_info: str = "",
        entity_id: int | None = None,
        season: int = 0,
        episode: int = 0,
        scope_season: int | None = None,
    ) -> int | None:
        """Upsert a language-scoped glossary rule.

        Anti-poisoning invariant:
        - AI-translated outputs (origin='ai_translated') are ALWAYS quarantined to trust_tier='candidate'
          (NEVER auto-promoted!).
        - Unverified target-language label overrides from publicly editable external_structured
          are quarantined to 'candidate' unless explicitly corroborated or user-pinned.
        """
        src = clean_text(source_term, max_chars=MAX_NAME_CHARS)
        tgt = clean_text(target_term, max_chars=MAX_NAME_CHARS)
        t_lang = normalize_lang(target_lang)
        s_lang = normalize_lang(source_lang)
        if not src or not t_lang:
            return None
        if not validate_no_injection(src, strict_name=True)[0]:
            return None
        if tgt and not validate_no_injection(tgt, strict_name=True)[0]:
            return None
        clean_note = clean_text(note, max_chars=MAX_NOTE_CHARS)
        if clean_note and not validate_no_injection(clean_note)[0]:
            clean_note = ""

        tier = trust_tier if trust_tier in VALID_TRUST_TIERS else "candidate"
        # Hard anti-poisoning gate: AI-translated, LLM-suggested, cross-episode, and external glossary candidates
        # can NEVER bypass candidate quarantine at the storage layer.
        if origin in ("ai_translated", "llm_suggest", "external_glossary", "cross_episode") and tier not in ("candidate", "banned"):
            tier = "candidate"
        # Unverified external_structured target overrides stay quarantined unless pinned/metadata/human_sub.
        if origin == "external_structured" and tgt and not dnt and tier not in ("candidate", "pinned", "banned"):
            tier = "candidate"

        row_season = (
            parse_season_int(scope_season)
            if scope_season is not None
            else (parse_season_int(season) if (season and not episode) else 0)
        )
        store_tgt = "" if dnt else tgt
        now = _now_iso()
        with self.write_tx() as conn:
            existing = conn.execute(
                """
                SELECT * FROM glossary_rules
                WHERE title_key = ? AND source_lang = ? AND target_lang = ?
                  AND source_term = ? COLLATE NOCASE AND season = ?;
                """,
                (title_key, s_lang, t_lang, src, row_season),
            ).fetchone()
            if existing is not None:
                if not can_overwrite(existing["trust_tier"], tier):
                    return int(existing["id"])
                note_to_store = clean_note
                if source_kind == "cross_episode":
                    same_mapping = (bool(existing["dnt"]) == bool(dnt)) and (
                        bool(dnt)
                        or str(existing["target_term"] or "").strip().lower() == store_tgt.strip().lower()
                    )
                    if same_mapping:
                        ep_tags = set(re.findall(r"S\d{2}E\d{2}", str(existing["note"] or "")))
                        ep_tags.update(re.findall(r"S\d{2}E\d{2}", clean_note))
                        if int(episode) > 0:
                            ep_tags.add(f"S{int(season):02d}E{int(episode):02d}")
                        sorted_tags = sorted(ep_tags)
                        if len(sorted_tags) >= 2:
                            note_to_store = clean_text(
                                f"Seen in {len(sorted_tags)} episodes ({', '.join(sorted_tags[:6])})",
                                max_chars=MAX_NOTE_CHARS,
                            )
                    else:
                        # Mapping changed (e.g. Ep1 -> Alpha Base, Ep2 -> Beta Base): reset prior episode
                        # provenance so the new translation is never falsely credited with prior episodes.
                        conn.execute(
                            "DELETE FROM provenance WHERE title_key = ? AND record_type = 'glossary' AND record_id = ?;",
                            (title_key, int(existing["id"])),
                        )
                        note_to_store = clean_note
                conn.execute(
                    """
                    UPDATE glossary_rules SET
                        target_term = CASE WHEN ? = 1 THEN '' WHEN ? != '' THEN ? ELSE target_term END,
                        dnt = ?,
                        note = CASE WHEN ? != '' THEN ? ELSE note END,
                        trust_tier = ?,
                        origin = ?,
                        source_kind = CASE WHEN ? != '' THEN ? ELSE source_kind END,
                        model_id = CASE WHEN ? != '' THEN ? ELSE model_id END,
                        source_sub_sha256 = CASE WHEN ? != '' THEN ? ELSE source_sub_sha256 END,
                        license_info = CASE WHEN ? != '' THEN ? ELSE license_info END,
                        stale = 0,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        1 if dnt else 0, store_tgt, store_tgt, 1 if dnt else 0, note_to_store, note_to_store,
                        tier, origin, source_kind, source_kind, model_id, model_id,
                        source_sub_sha256, source_sub_sha256, license_info, license_info,
                        now, existing["id"],
                    ),
                )
                rule_id = int(existing["id"])
            else:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO glossary_rules(
                            title_key, entity_id, source_lang, target_lang, source_term, target_term,
                            dnt, note, trust_tier, season, origin, source_kind, model_id, source_sub_sha256,
                            license_info, stale, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                        """,
                        (
                            title_key, entity_id, s_lang, t_lang, src, store_tgt, 1 if dnt else 0,
                            clean_note, tier, row_season, origin, source_kind, model_id, source_sub_sha256,
                            license_info, now, now,
                        ),
                    )
                    rule_id = int(cur.lastrowid)
                except sqlite3.IntegrityError:
                    fallback_row = conn.execute(
                        """
                        SELECT * FROM glossary_rules
                        WHERE title_key = ? AND source_lang = ? AND target_lang = ?
                          AND source_term = ? COLLATE NOCASE;
                        """,
                        (title_key, s_lang, t_lang, src),
                    ).fetchone()
                    if fallback_row is None:
                        raise
                    rule_id = int(fallback_row["id"])
                    if can_overwrite(fallback_row["trust_tier"], tier):
                        conn.execute(
                            "UPDATE glossary_rules SET target_term = CASE WHEN ? != '' THEN ? ELSE target_term END, dnt = ?, season = ?, updated_at = ? WHERE id = ?;",
                            (tgt, tgt, 1 if dnt else 0, row_season, now, rule_id),
                        )

            conn.execute(
                """
                INSERT INTO provenance(
                    title_key, record_type, record_id, origin, source_kind, model_id,
                    source_sub_sha256, season, episode, created_at
                ) VALUES (?, 'glossary', ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (title_key, rule_id, origin, source_kind, model_id, source_sub_sha256, int(season), int(episode), now),
            )
        self._maybe_auto_compact()
        return rule_id

    def upsert_register_rule(
        self,
        title_key: str,
        from_entity: str,
        to_entity: str,
        target_lang: str,
        register: str,
        *,
        note: str = "",
        trust_tier: str = "candidate",
        origin: str = "user",
        source_kind: str = "",
        model_id: str = "",
        source_sub_sha256: str = "",
        season: int = 0,
        episode: int = 0,
        scope_season: int | None = None,
    ) -> int | None:
        """Upsert a directed pairwise T/V register rule (from_entity -> to_entity in target_lang)."""
        f_ent = clean_text(from_entity, max_chars=MAX_NAME_CHARS)
        t_ent = clean_text(to_entity, max_chars=MAX_NAME_CHARS)
        t_lang = normalize_lang(target_lang)
        reg = clean_text(register, max_chars=40)
        if not f_ent or not t_ent or not t_lang or not reg:
            return None
        for val in (f_ent, t_ent, reg):
            if not validate_no_injection(val, strict_name=True)[0]:
                return None
        clean_note = clean_text(note, max_chars=MAX_NOTE_CHARS)
        if clean_note and not validate_no_injection(clean_note)[0]:
            clean_note = ""

        tier = trust_tier if trust_tier in VALID_TRUST_TIERS else "candidate"
        # Hard anti-poisoning gate: AI-translated register rules NEVER auto-promote.
        if origin == "ai_translated" and tier not in ("candidate", "banned"):
            tier = "candidate"

        row_season = (
            parse_season_int(scope_season)
            if scope_season is not None
            else (parse_season_int(season) if (season and not episode) else 0)
        )
        now = _now_iso()
        with self.write_tx() as conn:
            existing = conn.execute(
                """
                SELECT * FROM register_rules
                WHERE title_key = ? AND from_entity = ? COLLATE NOCASE
                  AND to_entity = ? COLLATE NOCASE AND target_lang = ? AND season = ?;
                """,
                (title_key, f_ent, t_ent, t_lang, row_season),
            ).fetchone()
            if existing is not None:
                if not can_overwrite(existing["trust_tier"], tier):
                    return int(existing["id"])
                conn.execute(
                    """
                    UPDATE register_rules SET
                        register = ?, note = ?, trust_tier = ?, origin = ?,
                        model_id = ?, source_sub_sha256 = ?, stale = 0, updated_at = ?
                    WHERE id = ?;
                    """,
                    (reg, clean_note, tier, origin, model_id, source_sub_sha256, now, existing["id"]),
                )
                rule_id = int(existing["id"])
            else:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO register_rules(
                            title_key, from_entity, to_entity, target_lang, register, note,
                            trust_tier, season, origin, source_kind, model_id, source_sub_sha256,
                            stale, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                        """,
                        (
                            title_key, f_ent, t_ent, t_lang, reg, clean_note,
                            tier, row_season, origin, source_kind, model_id, source_sub_sha256, now, now,
                        ),
                    )
                    rule_id = int(cur.lastrowid)
                except sqlite3.IntegrityError:
                    fallback_row = conn.execute(
                        """
                        SELECT * FROM register_rules
                        WHERE title_key = ? AND from_entity = ? COLLATE NOCASE
                          AND to_entity = ? COLLATE NOCASE AND target_lang = ?;
                        """,
                        (title_key, f_ent, t_ent, t_lang),
                    ).fetchone()
                    if fallback_row is None:
                        raise
                    rule_id = int(fallback_row["id"])
                    if can_overwrite(fallback_row["trust_tier"], tier):
                        conn.execute(
                            "UPDATE register_rules SET register = ?, note = ?, season = ?, updated_at = ? WHERE id = ?;",
                            (reg, clean_note, row_season, now, rule_id),
                        )
        self._maybe_auto_compact()
        return rule_id

    # ------------------------------------------------------------------ fact cards & vectors

    def upsert_fact_card(
        self,
        title_key: str,
        summary: str,
        *,
        category: str = "lore",
        subject_entities: list[str] | None = None,
        season_from: int = 0,
        episode_from: int = 0,
        trust_tier: str = "candidate",
        origin: str = "external_prose",
        source_kind: str = "",
        external_url: str = "",
        license_info: str = "",
        model_id: str = "",
        source_sub_sha256: str = "",
        content_sha256: str = "",
    ) -> int | None:
        """Upsert an atomic Fact Card (<= 180 chars) with deterministic injection validation & FTS5 sync."""
        clean_sum = clean_text(summary, max_chars=MAX_FACT_SUMMARY_CHARS)
        ok, _ = validate_no_injection(clean_sum, check_diegetic=(origin == "external_prose"))
        if not ok:
            return None
        cat = category if category in VALID_FACT_CATEGORIES else "lore"
        subjects = [
            clean_text(s, max_chars=MAX_NAME_CHARS)
            for s in (subject_entities or [])
            if clean_text(s, max_chars=MAX_NAME_CHARS) and validate_no_injection(s, strict_name=True)[0]
        ][:12]
        tier = trust_tier if trust_tier in VALID_TRUST_TIERS else "candidate"
        # Hard anti-poisoning gate: prose-derived cards and AI-extracted cards quarantine in Review Inbox.
        if origin in ("external_prose", "ai_translated", "external_pack") and tier not in ("candidate", "pinned", "banned"):
            tier = "candidate"

        fp = fingerprint_text(clean_sum)
        now = _now_iso()
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM fact_cards WHERE title_key = ? AND summary_fingerprint = ?;",
                (title_key, fp),
            ).fetchone()
            if existing is not None:
                if not can_overwrite(existing["trust_tier"], tier):
                    return int(existing["id"])
                conn.execute(
                    """
                    UPDATE fact_cards SET
                        category = ?, subject_entities_json = ?, season_from = ?, episode_from = ?,
                        summary = ?, trust_tier = ?, stale = 0, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        cat, json.dumps(subjects), int(season_from), int(episode_from),
                        clean_sum, tier, now, existing["id"],
                    ),
                )
                card_id = int(existing["id"])
            else:
                self._enforce_fact_card_cap(conn, title_key)
                cur = conn.execute(
                    """
                    INSERT INTO fact_cards(
                        title_key, category, subject_entities_json, season_from, episode_from,
                        summary, summary_fingerprint, trust_tier, origin, source_kind, external_url,
                        license_info, model_id, source_sub_sha256, content_sha256, stale, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
                    """,
                    (
                        title_key, cat, json.dumps(subjects), int(season_from), int(episode_from),
                        clean_sum, fp, tier, origin, source_kind, clean_text(external_url, max_chars=300),
                        clean_text(license_info, max_chars=120), model_id, source_sub_sha256,
                        content_sha256, now, now,
                    ),
                )
                card_id = int(cur.lastrowid)
            self._upsert_fts(conn, title_key, card_id, clean_sum, subjects)
        self._maybe_auto_compact()
        return card_id

    def _enforce_fact_card_cap(self, conn: sqlite3.Connection, title_key: str) -> None:
        count = conn.execute(
            "SELECT count(*) FROM fact_cards WHERE title_key = ?;", (title_key,)
        ).fetchone()[0]
        if count < MAX_FACT_CARDS_PER_TITLE:
            return
        drop = conn.execute(
            """
            SELECT id FROM fact_cards
            WHERE title_key = ? AND trust_tier NOT IN ('pinned', 'banned')
            ORDER BY
                CASE trust_tier
                    WHEN 'candidate' THEN 1
                    WHEN 'promoted' THEN 2
                    ELSE 3
                END ASC,
                updated_at ASC
            LIMIT 1;
            """,
            (title_key,),
        ).fetchone()
        if drop is not None:
            conn.execute("DELETE FROM fact_cards WHERE id = ?;", (drop["id"],))
            conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id = ?;", (drop["id"],))
            conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id = ?;", (drop["id"],))

    def upsert_fact_vectors_batch(
        self,
        title_key: str,
        embed_model: str,
        items: list[tuple[int, int, float, bytes]],
    ) -> int:
        """Persist a batch of (card_id, embed_dim, scale_f32, vec_int8_blob) in one BEGIN IMMEDIATE tx."""
        if not items:
            return 0
        now = _now_iso()
        with self.write_tx() as conn:
            conn.executemany(
                """
                INSERT INTO fact_vectors(card_id, title_key, embed_model, embed_dim, scale_f32, vec_int8_blob, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(card_id) DO UPDATE SET
                    embed_model = excluded.embed_model,
                    embed_dim = excluded.embed_dim,
                    scale_f32 = excluded.scale_f32,
                    vec_int8_blob = excluded.vec_int8_blob,
                    updated_at = excluded.updated_at;
                """,
                [(cid, title_key, embed_model, int(dim), float(scale), blob, now) for cid, dim, scale, blob in items],
            )
        self._maybe_auto_compact()
        return len(items)

    def upsert_fact_vector(
        self,
        card_id: int,
        title_key: str,
        embed_model: str,
        embed_dim: int,
        scale_f32: float,
        vec_int8_blob: bytes,
    ) -> None:
        now = _now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO fact_vectors(card_id, title_key, embed_model, embed_dim, scale_f32, vec_int8_blob, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(card_id) DO UPDATE SET
                    embed_model = excluded.embed_model,
                    embed_dim = excluded.embed_dim,
                    scale_f32 = excluded.scale_f32,
                    vec_int8_blob = excluded.vec_int8_blob,
                    updated_at = excluded.updated_at;
                """,
                (card_id, title_key, embed_model, int(embed_dim), float(scale_f32), vec_int8_blob, now),
            )
        self._maybe_auto_compact()

    # ------------------------------------------------------------------ inspection & review

    def get_title_entries(
        self,
        title_key: str,
        *,
        target_lang: str | None = None,
        season: int | None = None,
    ) -> dict[str, Any]:
        t_lang = normalize_lang(target_lang) if target_lang else ""
        filter_season = parse_season_int(season)
        is_sports_key = title_key.startswith("sports:")
        with self.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM titles WHERE title_key = ?;", (title_key,)).fetchone()
            e_rows = conn.execute(
                "SELECT * FROM entities WHERE title_key = ? ORDER BY prominence DESC, canonical_name ASC;",
                (title_key,),
            ).fetchall()
            a_rows = conn.execute(
                "SELECT * FROM entity_aliases WHERE title_key = ?;", (title_key,)
            ).fetchall()
            if t_lang:
                g_rows = conn.execute(
                    "SELECT * FROM glossary_rules WHERE title_key = ? AND target_lang = ? ORDER BY source_term ASC;",
                    (title_key, t_lang),
                ).fetchall()
                r_rows = conn.execute(
                    "SELECT * FROM register_rules WHERE title_key = ? AND target_lang = ? ORDER BY from_entity ASC;",
                    (title_key, t_lang),
                ).fetchall()
            else:
                g_rows = conn.execute(
                    "SELECT * FROM glossary_rules WHERE title_key = ? ORDER BY target_lang ASC, source_term ASC;",
                    (title_key,),
                ).fetchall()
                r_rows = conn.execute(
                    "SELECT * FROM register_rules WHERE title_key = ? ORDER BY target_lang ASC, from_entity ASC;",
                    (title_key,),
                ).fetchall()
            f_rows = conn.execute(
                "SELECT * FROM fact_cards WHERE title_key = ? ORDER BY season_from ASC, episode_from ASC, id ASC;",
                (title_key,),
            ).fetchall()
            ext_rows = conn.execute(
                "SELECT * FROM external_bindings WHERE title_key = ? ORDER BY provider, season_from;",
                (title_key,),
            ).fetchall()
            g_prov_rows = conn.execute(
                """
                SELECT DISTINCT record_id, season, episode
                FROM provenance
                WHERE title_key = ? AND record_type = 'glossary' AND episode > 0 AND stale = 0
                ORDER BY season ASC, episode ASC;
                """,
                (title_key,),
            ).fetchall()

        glossary_eps_by_id: dict[int, set[str]] = {}
        for pr in g_prov_rows:
            glossary_eps_by_id.setdefault(int(pr["record_id"]), set()).add(
                f"S{int(pr['season']):02d}E{int(pr['episode']):02d}"
            )

        aliases_by_ent: dict[int, list[dict[str, Any]]] = {}
        for a in a_rows:
            aliases_by_ent.setdefault(int(a["entity_id"]), []).append({
                "id": int(a["id"]),
                "lang": a["lang"],
                "surface_form": a["surface_form"],
                "script": a["script"],
                "is_canonical": bool(a["is_canonical"]),
                "trust_tier": a["trust_tier"],
            })

        entities = []
        review_inbox = []
        for e in e_rows:
            eid = int(e["id"])
            prov = {
                "origin": e["origin"],
                "source_kind": e["source_kind"],
                "model_id": e["model_id"] or None,
                "stale": bool(e["stale"]),
                "source_sub_sha256": e["source_sub_sha256"] or None,
            }
            distinct_eps = json.loads(e["distinct_episodes_json"] or "[]")
            ent_aliases = aliases_by_ent.get(eid, [])
            ent_season = int(e["season"] or 0) if "season" in e.keys() else 0
            item = {
                "id": eid,
                "name": e["canonical_name"],
                "canonical_name": e["canonical_name"],
                "entity_type": e["entity_type"],
                "gender": e["gender"] or None,
                "role": e["role"] or None,
                "short_desc": e["short_desc"] or None,
                "prominence": e["prominence"],
                "trust_tier": e["trust_tier"],
                "season": ent_season,
                "distinct_episodes": distinct_eps,
                "episode_count": len(distinct_eps),
                "aliases": ent_aliases,
                "provenance": prov,
            }
            entities.append(item)
            if e["trust_tier"] == "candidate" and not (
                e["source_kind"] == "cross_episode" and len(distinct_eps) < 2
            ):
                review_inbox.append({
                    "item_type": "entity",
                    "id": eid,
                    "summary": e["canonical_name"],
                    "payload": item,
                    "trust_tier": e["trust_tier"],
                    "episode_count": len(distinct_eps),
                    "provenance": prov,
                })
            elif e["trust_tier"] in ACTIVE_PROMPT_TIERS:
                canon_low = str(e["canonical_name"]).strip().lower()
                for al in ent_aliases:
                    if al["trust_tier"] != "candidate":
                        continue
                    if str(al["surface_form"]).strip().lower() == canon_low and not al["lang"]:
                        continue
                    lang_suffix = f" ({al['lang']})" if al["lang"] else ""
                    review_inbox.append({
                        "item_type": "entity_alias",
                        "id": al["id"],
                        "summary": f"{e['canonical_name']} -> {al['surface_form']}{lang_suffix}",
                        "payload": {
                            "id": al["id"],
                            "entity_id": eid,
                            "entity_name": e["canonical_name"],
                            "lang": al["lang"],
                            "surface_form": al["surface_form"],
                            "script": al["script"],
                            "is_canonical": al["is_canonical"],
                            "trust_tier": al["trust_tier"],
                            "season": ent_season,
                        },
                        "trust_tier": al["trust_tier"],
                        "provenance": {
                            "origin": "",
                            "source_kind": "alias_candidate",
                            "model_id": None,
                            "stale": False,
                            "source_sub_sha256": None,
                        },
                    })

        glossary = []
        for g in g_rows:
            gid = int(g["id"])
            prov = {
                "origin": g["origin"],
                "source_kind": g["source_kind"],
                "model_id": g["model_id"] or None,
                "stale": bool(g["stale"]),
                "source_sub_sha256": g["source_sub_sha256"] or None,
            }
            ep_tags = set(glossary_eps_by_id.get(gid, set()))
            ep_tags.update(re.findall(r"S\d{2}E\d{2}", str(g["note"] or "")))
            distinct_eps = sorted(ep_tags)
            item = {
                "id": gid,
                "source_lang": g["source_lang"],
                "target_lang": g["target_lang"],
                "source_term": g["source_term"],
                "target_term": g["target_term"],
                "dnt": bool(g["dnt"]),
                "note": g["note"] or None,
                "trust_tier": g["trust_tier"],
                "season": int(g["season"] or 0) if "season" in g.keys() else 0,
                "distinct_episodes": distinct_eps,
                "episode_count": len(distinct_eps),
                "license_info": g["license_info"] or None,
                "provenance": prov,
            }
            glossary.append(item)
            if g["trust_tier"] == "candidate" and not (
                g["source_kind"] == "cross_episode" and len(distinct_eps) < 2
            ):
                tgt_disp = g["target_term"] or ("(DNT)" if g["dnt"] else "(untranslated)")
                review_inbox.append({
                    "item_type": "glossary",
                    "id": gid,
                    "summary": f"{g['source_term']} -> {tgt_disp}",
                    "payload": item,
                    "trust_tier": g["trust_tier"],
                    "episode_count": len(distinct_eps),
                    "provenance": prov,
                })

        registers = []
        for r in r_rows:
            rid = int(r["id"])
            prov = {
                "origin": r["origin"],
                "source_kind": r["source_kind"],
                "model_id": r["model_id"] or None,
                "stale": bool(r["stale"]),
                "source_sub_sha256": r["source_sub_sha256"] or None,
            }
            item = {
                "id": rid,
                "from_entity": r["from_entity"],
                "to_entity": r["to_entity"],
                "target_lang": r["target_lang"],
                "register": r["register"],
                "note": r["note"] or None,
                "trust_tier": r["trust_tier"],
                "season": int(r["season"] or 0) if "season" in r.keys() else 0,
                "provenance": prov,
            }
            registers.append(item)
            if r["trust_tier"] == "candidate":
                review_inbox.append({
                    "item_type": "register",
                    "id": rid,
                    "summary": f"{r['from_entity']} -> {r['to_entity']}: {r['register']}",
                    "payload": item,
                    "trust_tier": r["trust_tier"],
                    "provenance": prov,
                })

        fact_cards = []
        for f in f_rows:
            fid = int(f["id"])
            prov = {
                "origin": f["origin"],
                "source_kind": f["source_kind"],
                "external_url": f["external_url"] or None,
                "license_info": f["license_info"] or None,
                "model_id": f["model_id"] or None,
                "stale": bool(f["stale"]),
                "source_sub_sha256": f["source_sub_sha256"] or None,
            }
            item = {
                "id": fid,
                "category": f["category"],
                "subject_entities": json.loads(f["subject_entities_json"] or "[]"),
                "season": int(f["season_from"] or 0),
                "season_from": f["season_from"] or None,
                "episode_from": f["episode_from"] or None,
                "summary": f["summary"],
                "trust_tier": f["trust_tier"],
                "provenance": prov,
            }
            fact_cards.append(item)
            if f["trust_tier"] == "candidate":
                review_inbox.append({
                    "item_type": "fact_card",
                    "id": fid,
                    "summary": f["summary"],
                    "payload": item,
                    "trust_tier": f["trust_tier"],
                    "provenance": prov,
                })

        storage = self.storage_status()
        parent_key = str(t_row["parent_title_key"] or "").strip() if t_row and "parent_title_key" in t_row.keys() else ""
        sport_label = str(t_row["sport"] or "").strip() if t_row and "sport" in t_row.keys() else ""
        linked_league: dict[str, Any] | None = None
        available_leagues: list[dict[str, Any]] = []

        if parent_key and parent_key != title_key:
            parent_data = self.get_title_entries(parent_key, target_lang=target_lang)
            parent_meta = self.get_title_meta(parent_key)
            linked_league = {
                "title_key": parent_key,
                "title": (parent_meta or {}).get("title") or parent_key,
                "sport": (parent_meta or {}).get("sport") or "",
            }
            local_ent_keys = {(e["name"].lower(), int(e.get("season") or 0)) for e in entities}
            for pe in parent_data.get("entities") or []:
                if pe["trust_tier"] in ("banned", "candidate"):
                    continue
                if (pe["name"].lower(), int(pe.get("season") or 0)) not in local_ent_keys:
                    inherited_e = dict(pe)
                    inherited_e["aliases"] = [
                        al for al in (pe.get("aliases") or [])
                        if al.get("trust_tier") not in ("banned", "candidate")
                    ]
                    inherited_e["inherited"] = True
                    inherited_e["inherited_from"] = parent_key
                    entities.append(inherited_e)

            local_gl_keys = {(g["source_term"].lower(), g["target_lang"], int(g.get("season") or 0)) for g in glossary}
            for pg in parent_data.get("glossary") or []:
                if pg["trust_tier"] in ("banned", "candidate"):
                    continue
                if pg.get("inherited_kind") == "preset":
                    continue
                if (pg["source_term"].lower(), pg["target_lang"], int(pg.get("season") or 0)) not in local_gl_keys:
                    inherited_g = dict(pg)
                    inherited_g["inherited"] = True
                    inherited_g["inherited_kind"] = "league"
                    inherited_g["inherited_from"] = parent_key
                    glossary.append(inherited_g)

            local_reg_keys = {(r["from_entity"].lower(), r["to_entity"].lower(), r["target_lang"], int(r.get("season") or 0)) for r in registers}
            for pr in parent_data.get("registers") or []:
                if pr["trust_tier"] in ("banned", "candidate"):
                    continue
                if (pr["from_entity"].lower(), pr["to_entity"].lower(), pr["target_lang"], int(pr.get("season") or 0)) not in local_reg_keys:
                    inherited_r = dict(pr)
                    inherited_r["inherited"] = True
                    inherited_r["inherited_from"] = parent_key
                    registers.append(inherited_r)

            local_fc_keys = {f["summary"].lower() for f in fact_cards}
            for pf in parent_data.get("fact_cards") or []:
                if pf["trust_tier"] in ("banned", "candidate"):
                    continue
                if pf["summary"].lower() not in local_fc_keys:
                    inherited_f = dict(pf)
                    inherited_f["inherited"] = True
                    inherited_f["inherited_from"] = parent_key
                    fact_cards.append(inherited_f)

        # Merge attached Glossary Presets after Title and League entries (Title > League > Preset priority).
        attached_presets = self.list_title_presets(title_key, include_entries=True)
        available_presets = self.list_presets(include_entries=False)
        preset_chain = list(attached_presets)
        if parent_key and parent_key != title_key:
            attached_ids = {p["preset_id"] for p in preset_chain}
            for lp in self.list_title_presets(parent_key, include_entries=True):
                if lp["preset_id"] not in attached_ids:
                    preset_chain.append(lp)

        banned_gl_terms_all = {
            g["source_term"].lower() for g in glossary if g.get("trust_tier") == "banned"
        }
        seen_preset_gl_keys = {
            (g["source_term"].lower(), str(g.get("target_lang") or "*"))
            for g in glossary
            if g.get("trust_tier") != "candidate"
        }
        seen_preset_gl_terms_filtered = {
            g["source_term"].lower()
            for g in glossary
            if g.get("trust_tier") != "candidate"
        }
        t_filter_norm = normalize_lang(target_lang) if target_lang else ""
        t_filter_base = t_filter_norm.split("-", 1)[0].lower() if t_filter_norm else ""
        for preset in preset_chain:
            p_id = preset["preset_id"]
            p_name = preset["name"]
            p_prio = int(preset.get("priority") or 0)
            for pe in preset.get("entries") or []:
                src_low = str(pe["source_term"]).lower()
                if src_low in banned_gl_terms_all:
                    continue
                eff_tlang = str(pe.get("target_lang") or "*")
                if t_filter_norm and eff_tlang not in ("*", t_filter_norm, t_filter_base):
                    continue
                if t_filter_norm:
                    if src_low in seen_preset_gl_terms_filtered:
                        continue
                    seen_preset_gl_terms_filtered.add(src_low)
                else:
                    dedup_key = (src_low, eff_tlang)
                    if dedup_key in seen_preset_gl_keys:
                        continue
                    seen_preset_gl_keys.add(dedup_key)
                glossary.append({
                    "id": pe["entry_id"],
                    "entry_id": pe["entry_id"],
                    "source_lang": pe["source_lang"],
                    "target_lang": eff_tlang,
                    "source_term": pe["source_term"],
                    "target_term": pe["target_term"],
                    "dnt": bool(pe["dnt"]),
                    "note": pe["note"] or None,
                    "season": 0,
                    "trust_tier": "pinned",
                    "inherited": True,
                    "inherited_kind": "preset",
                    "inherited_from": p_id,
                    "preset_id": p_id,
                    "preset_name": p_name,
                    "preset_priority": p_prio,
                    "provenance": {
                        "origin": "preset",
                        "source_kind": "glossary_preset",
                        "model_id": None,
                        "stale": False,
                        "source_sub_sha256": None,
                    },
                })

        # Collect distinct non-zero seasons/years across own + inherited entries before optional season filtering.
        seasons_set: set[int] = set()
        for coll in (entities, glossary, registers, fact_cards):
            for entry in coll:
                s_val = int(entry.get("season") or 0)
                if s_val > 0:
                    seasons_set.add(s_val)
        available_seasons = sorted(seasons_set)

        if filter_season > 0:
            def _keep_season(entry_season: int) -> bool:
                if entry_season <= 0:
                    return True
                return (entry_season == filter_season) if is_sports_key else (entry_season <= filter_season)

            entities = [e for e in entities if _keep_season(int(e.get("season") or 0))]
            glossary = [g for g in glossary if _keep_season(int(g.get("season") or 0))]
            registers = [r for r in registers if _keep_season(int(r.get("season") or 0))]
            fact_cards = [f for f in fact_cards if _keep_season(int(f.get("season") or 0))]
            review_inbox = [
                ri for ri in review_inbox
                if _keep_season(int((ri.get("payload") or {}).get("season") or 0))
            ]

        if title_key.startswith("sports:"):
            available_leagues = self.list_leagues()

        drift = {
            "detected": bool(t_row["drift_flagged"]) if t_row else False,
            "stored_title_key": title_key if t_row else None,
            "expected_title_key": title_key,
            "reason": (t_row["drift_detail"] or None) if t_row else None,
        }
        return {
            "title_key": title_key,
            "title": str(t_row["title"] or "") if t_row else "",
            "sport": sport_label,
            "parent_title_key": parent_key or None,
            "linked_league": linked_league,
            "available_leagues": available_leagues,
            "attached_presets": [
                {k: v for k, v in p.items() if k != "entries"} for p in attached_presets
            ],
            "available_presets": available_presets,
            "available_seasons": available_seasons,
            "drift": drift,
            "external_bindings": [dict(x) for x in ext_rows],
            "stats": {
                "entities_count": len(entities),
                "glossary_count": len(glossary),
                "registers_count": len(registers),
                "fact_cards_count": len(fact_cards),
                "pending_review_count": len(review_inbox),
                "db_bytes": storage["db_bytes"],
                "hard_cap_bytes": storage["hard_cap_bytes"],
            },
            "entities": entities,
            "glossary": glossary,
            "registers": registers,
            "fact_cards": fact_cards,
            "review_inbox": review_inbox,
        }

    def review_item(
        self,
        title_key: str,
        action: str,
        item_type: str | None,
        item_id: int | None,
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Handle pin, approve, edit, ban, add, or delete on an item."""
        fields = dict(fields or {})
        now = _now_iso()

        if action == "add":
            item_season = parse_season_int(fields.get("season") if fields.get("season") is not None else fields.get("season_from"))
            if item_type == "entity":
                eid = self.upsert_entity(
                    title_key,
                    str(fields.get("name") or fields.get("canonical_name") or ""),
                    entity_type=str(fields.get("entity_type") or "person"),
                    gender=str(fields.get("gender") or ""),
                    role=str(fields.get("role") or ""),
                    short_desc=str(fields.get("short_desc") or ""),
                    prominence=float(fields.get("prominence") or 10.0),
                    trust_tier="pinned",
                    origin="user",
                    aliases=fields.get("aliases"),
                    scope_season=item_season,
                )
                return {"ok": eid is not None, "item_type": "entity", "id": eid, "trust_tier": "pinned", "season": item_season}
            if item_type == "glossary":
                gid = self.upsert_glossary_rule(
                    title_key,
                    str(fields.get("source_term") or ""),
                    str(fields.get("target_lang") or ""),
                    target_term=str(fields.get("target_term") or ""),
                    source_lang=str(fields.get("source_lang") or ""),
                    dnt=bool(fields.get("dnt", False)),
                    note=str(fields.get("note") or ""),
                    trust_tier="pinned",
                    origin="user",
                    scope_season=item_season,
                )
                return {"ok": gid is not None, "item_type": "glossary", "id": gid, "trust_tier": "pinned", "season": item_season}
            if item_type == "register":
                rid = self.upsert_register_rule(
                    title_key,
                    str(fields.get("from_entity") or ""),
                    str(fields.get("to_entity") or ""),
                    str(fields.get("target_lang") or ""),
                    str(fields.get("register") or ""),
                    note=str(fields.get("note") or ""),
                    trust_tier="pinned",
                    origin="user",
                    scope_season=item_season,
                )
                return {"ok": rid is not None, "item_type": "register", "id": rid, "trust_tier": "pinned", "season": item_season}
            if item_type == "fact_card":
                fid = self.upsert_fact_card(
                    title_key,
                    str(fields.get("summary") or ""),
                    category=str(fields.get("category") or "lore"),
                    subject_entities=fields.get("subject_entities") or [],
                    season_from=item_season,
                    episode_from=int(fields.get("episode_from") or 0),
                    trust_tier="pinned",
                    origin="user",
                )
                return {"ok": fid is not None, "item_type": "fact_card", "id": fid, "trust_tier": "pinned", "season": item_season}
            if item_type in ("entity_alias", "alias"):
                raw_eid = fields.get("entity_id")
                a_form = clean_text(fields.get("surface_form") or fields.get("name") or "", max_chars=MAX_NAME_CHARS)
                a_lang = normalize_lang(fields.get("lang") or "")
                if raw_eid is None or not a_form or not validate_no_injection(a_form, strict_name=True)[0]:
                    return {"ok": False, "error": "invalid_alias"}
                with self.write_tx() as conn:
                    ent_row = conn.execute(
                        "SELECT id FROM entities WHERE id = ? AND title_key = ?;",
                        (int(raw_eid), title_key),
                    ).fetchone()
                    if ent_row is None:
                        return {"ok": False, "error": "entity_not_found"}
                    self._insert_alias_conn(
                        conn,
                        int(raw_eid),
                        title_key,
                        a_lang,
                        a_form,
                        is_canonical=bool(fields.get("is_canonical", False)),
                        trust_tier="pinned",
                    )
                    al_row = conn.execute(
                        "SELECT id FROM entity_aliases WHERE entity_id = ? AND lang = ? AND surface_form = ? COLLATE NOCASE;",
                        (int(raw_eid), a_lang, a_form),
                    ).fetchone()
                return {
                    "ok": al_row is not None,
                    "item_type": "entity_alias",
                    "id": int(al_row["id"]) if al_row is not None else None,
                    "trust_tier": "pinned",
                }
            return {"ok": False, "error": "unsupported_item_type"}

        table_map = {
            "entity": "entities",
            "entity_alias": "entity_aliases",
            "alias": "entity_aliases",
            "glossary": "glossary_rules",
            "register": "register_rules",
            "fact_card": "fact_cards",
        }
        table = table_map.get(item_type or "")
        if not table or item_id is None:
            return {"ok": False, "error": "invalid_target"}

        with self.write_tx() as conn:
            if action == "delete":
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE id = ? AND title_key = ?;",
                    (int(item_id), title_key),
                )
                if table == "fact_cards":
                    conn.execute("DELETE FROM fact_cards_fts_u61 WHERE card_id = ?;", (int(item_id),))
                    conn.execute("DELETE FROM fact_cards_fts_tri WHERE card_id = ?;", (int(item_id),))
                return {"ok": cur.rowcount > 0, "deleted": cur.rowcount > 0, "id": int(item_id)}

            if action in ("pin", "approve", "ban", "unban"):
                if action == "ban":
                    new_tier = "banned"
                elif action == "unban":
                    new_tier = "candidate"
                else:
                    new_tier = "pinned"
                if table == "entity_aliases":
                    cur = conn.execute(
                        "UPDATE entity_aliases SET trust_tier = ? WHERE id = ? AND title_key = ?;",
                        (new_tier, int(item_id), title_key),
                    )
                    return {"ok": cur.rowcount > 0, "id": int(item_id), "trust_tier": new_tier}
                cur = conn.execute(
                    f"UPDATE {table} SET trust_tier = ?, stale = 0, updated_at = ? WHERE id = ? AND title_key = ?;",
                    (new_tier, now, int(item_id), title_key),
                )
                if table == "entities" and cur.rowcount > 0 and new_tier == "pinned":
                    conn.execute(
                        """
                        UPDATE entity_aliases SET trust_tier = 'pinned'
                        WHERE entity_id = ? AND title_key = ? AND trust_tier != 'banned';
                        """,
                        (int(item_id), title_key),
                    )
                return {"ok": cur.rowcount > 0, "id": int(item_id), "trust_tier": new_tier}

            if action == "edit":
                has_season = "season" in fields or "season_from" in fields
                edit_season = parse_season_int(
                    fields.get("season") if "season" in fields else fields.get("season_from")
                ) if has_season else None
                try:
                    if table == "entity_aliases":
                        cur_al = conn.execute(
                            "SELECT id, surface_form, lang FROM entity_aliases WHERE id = ? AND title_key = ?;",
                            (int(item_id), title_key),
                        ).fetchone()
                        if cur_al is None:
                            return {"ok": False, "error": "not_found"}
                        new_form = (
                            clean_text(fields.get("surface_form") or fields.get("name") or "", max_chars=MAX_NAME_CHARS)
                            if ("surface_form" in fields or "name" in fields)
                            else str(cur_al["surface_form"] or "")
                        )
                        if not new_form or not validate_no_injection(new_form, strict_name=True)[0]:
                            return {"ok": False, "error": "invalid_alias"}
                        new_lang = normalize_lang(fields.get("lang") or "") if "lang" in fields else str(cur_al["lang"] or "")
                        conn.execute(
                            """
                            UPDATE entity_aliases SET
                                surface_form = ?, lang = ?, script = ?, trust_tier = 'pinned'
                            WHERE id = ? AND title_key = ?;
                            """,
                            (new_form, new_lang, detect_script(new_form), int(item_id), title_key),
                        )
                    elif table == "entities":
                        prev_ent = conn.execute(
                            "SELECT trust_tier FROM entities WHERE id = ? AND title_key = ?;",
                            (int(item_id), title_key),
                        ).fetchone()
                        if prev_ent is None:
                            return {"ok": False, "error": "not_found"}
                        name = clean_text(fields.get("name") or fields.get("canonical_name") or "", max_chars=MAX_NAME_CHARS)
                        has_gender = "gender" in fields
                        g = normalize_gender(fields.get("gender") or "") if has_gender else None
                        has_role = "role" in fields
                        role = clean_text(fields.get("role") or "", max_chars=MAX_ROLE_CHARS) if has_role else None
                        has_short_desc = "short_desc" in fields
                        desc = clean_text(fields.get("short_desc") or "", max_chars=MAX_NOTE_CHARS) if has_short_desc else None
                        raw_etype = str(fields.get("entity_type") or "").strip().lower()
                        etype = raw_etype if raw_etype in VALID_ENTITY_TYPES else ""
                        if name and not validate_no_injection(name, strict_name=True)[0]:
                            return {"ok": False, "error": "invalid_name"}
                        conn.execute(
                            """
                            UPDATE entities SET
                                canonical_name = CASE WHEN ? != '' THEN ? ELSE canonical_name END,
                                entity_type = CASE WHEN ? != '' THEN ? ELSE entity_type END,
                                gender = CASE WHEN ? THEN ? ELSE gender END,
                                role = CASE WHEN ? THEN ? ELSE role END,
                                short_desc = CASE WHEN ? THEN ? ELSE short_desc END,
                                season = COALESCE(?, season),
                                trust_tier = 'pinned', stale = 0, updated_at = ?
                            WHERE id = ? AND title_key = ?;
                            """,
                            (
                                name,
                                name,
                                etype,
                                etype,
                                1 if has_gender else 0,
                                g or "",
                                1 if has_role else 0,
                                role or "",
                                1 if has_short_desc else 0,
                                desc or "",
                                edit_season,
                                now,
                                int(item_id),
                                title_key,
                            ),
                        )
                        if prev_ent["trust_tier"] == "candidate":
                            conn.execute(
                                """
                                UPDATE entity_aliases SET trust_tier = 'pinned'
                                WHERE entity_id = ? AND title_key = ? AND trust_tier != 'banned';
                                """,
                                (int(item_id), title_key),
                            )
                        if name:
                            self._insert_alias_conn(
                                conn, int(item_id), title_key, "", name, is_canonical=True, trust_tier="pinned"
                            )
                        for raw_al in fields.get("aliases") or []:
                            if isinstance(raw_al, str):
                                self._insert_alias_conn(
                                    conn, int(item_id), title_key, "", raw_al, is_canonical=False, trust_tier="pinned"
                                )
                            elif isinstance(raw_al, dict):
                                self._insert_alias_conn(
                                    conn,
                                    int(item_id),
                                    title_key,
                                    normalize_lang(raw_al.get("lang") or ""),
                                    str(raw_al.get("surface_form") or raw_al.get("name") or ""),
                                    is_canonical=bool(raw_al.get("is_canonical", False)),
                                    trust_tier="pinned",
                                )
                    elif table == "glossary_rules":
                        tgt = clean_text(fields.get("target_term") or "", max_chars=MAX_NAME_CHARS)
                        note = clean_text(fields.get("note") or "", max_chars=MAX_NOTE_CHARS)
                        if tgt and not validate_no_injection(tgt, strict_name=True)[0]:
                            return {"ok": False, "error": "invalid_target_term"}
                        dnt = 1 if fields.get("dnt") else 0
                        conn.execute(
                            """
                            UPDATE glossary_rules SET
                                target_term = ?, dnt = ?, note = ?,
                                season = COALESCE(?, season),
                                trust_tier = 'pinned', stale = 0, updated_at = ?
                            WHERE id = ? AND title_key = ?;
                            """,
                            (tgt, dnt, note, edit_season, now, int(item_id), title_key),
                        )
                    elif table == "register_rules":
                        reg = clean_text(fields.get("register") or "", max_chars=40)
                        note = clean_text(fields.get("note") or "", max_chars=MAX_NOTE_CHARS)
                        if not reg or not validate_no_injection(reg, strict_name=True)[0]:
                            return {"ok": False, "error": "invalid_register"}
                        conn.execute(
                            """
                            UPDATE register_rules SET
                                register = ?, note = ?,
                                season = COALESCE(?, season),
                                trust_tier = 'pinned', stale = 0, updated_at = ?
                            WHERE id = ? AND title_key = ?;
                            """,
                            (reg, note, edit_season, now, int(item_id), title_key),
                        )
                    elif table == "fact_cards":
                        summary = clean_text(fields.get("summary") or "", max_chars=MAX_FACT_SUMMARY_CHARS)
                        if not summary or not validate_no_injection(summary)[0]:
                            return {"ok": False, "error": "invalid_summary"}
                        raw_cat = str(fields.get("category") or "").strip().lower()
                        cat = raw_cat if raw_cat in VALID_FACT_CATEGORIES else ""
                        subjects = [clean_text(s, max_chars=MAX_NAME_CHARS) for s in (fields.get("subject_entities") or []) if clean_text(s)]
                        conn.execute(
                            """
                            UPDATE fact_cards SET
                                summary = ?, summary_fingerprint = ?, subject_entities_json = ?,
                                category = CASE WHEN ? != '' THEN ? ELSE category END,
                                season_from = COALESCE(?, season_from),
                                trust_tier = 'pinned', stale = 0, updated_at = ?
                            WHERE id = ? AND title_key = ?;
                            """,
                            (summary, fingerprint_text(summary), json.dumps(subjects), cat, cat, edit_season, now, int(item_id), title_key),
                        )
                        self._upsert_fts(conn, title_key, int(item_id), summary, subjects)
                except sqlite3.IntegrityError:
                    return {"ok": False, "error": "duplicate_entry"}
                return {"ok": True, "id": int(item_id), "trust_tier": "pinned"}

        return {"ok": False, "error": "unknown_action"}

    # ------------------------------------------------------------------ portable JSON pack export/import

    def export_pack(self, title_key: str, *, include_external: bool = False) -> dict[str, Any]:
        """Export portable bazarr.context_memory.pack.v1 JSON pack (default: pinned entries only)."""
        data = self.get_title_entries(title_key)
        entities_out = []
        allowed_alias_tiers = ACTIVE_PROMPT_TIERS if include_external else frozenset({"pinned"})
        for e in data["entities"]:
            exported_aliases = [
                {
                    "lang": a["lang"],
                    "surface_form": a["surface_form"],
                    "script": a["script"],
                    "is_canonical": bool(a["is_canonical"]),
                }
                for a in (e.get("aliases") or [])
                if a.get("trust_tier", "candidate") in allowed_alias_tiers
            ]
            entry = {
                "name": e["name"],
                "entity_type": e["entity_type"],
                "gender": e["gender"] or "",
                "role": e["role"] or "",
                "short_desc": e["short_desc"] or "",
                "season": int(e.get("season") or 0),
                "aliases": exported_aliases,
                "trust_tier": e["trust_tier"],
                "origin": e["provenance"]["origin"],
                "source_kind": e["provenance"]["source_kind"],
            }
            kept = sanitize_pack_export_entry(entry, include_external=include_external)
            if kept is not None:
                entities_out.append(kept)

        glossary_out = []
        for g in data["glossary"]:
            if g.get("inherited_kind") == "preset":
                continue
            entry = {
                "source_lang": g["source_lang"],
                "target_lang": g["target_lang"],
                "source_term": g["source_term"],
                "target_term": g["target_term"],
                "dnt": g["dnt"],
                "note": g["note"] or "",
                "season": int(g.get("season") or 0),
                "trust_tier": g["trust_tier"],
                "origin": g["provenance"]["origin"],
                "source_kind": g["provenance"]["source_kind"],
                "license_info": g.get("license_info") or "",
            }
            kept = sanitize_pack_export_entry(entry, include_external=include_external)
            if kept is not None:
                glossary_out.append(kept)

        registers_out = []
        for r in data["registers"]:
            entry = {
                "from_entity": r["from_entity"],
                "to_entity": r["to_entity"],
                "target_lang": r["target_lang"],
                "register": r["register"],
                "note": r["note"] or "",
                "season": int(r.get("season") or 0),
                "trust_tier": r["trust_tier"],
                "origin": r["provenance"]["origin"],
                "source_kind": r["provenance"]["source_kind"],
            }
            kept = sanitize_pack_export_entry(entry, include_external=include_external)
            if kept is not None:
                registers_out.append(kept)

        cards_out = []
        for f in data["fact_cards"]:
            entry = {
                "category": f["category"],
                "subject_entities": f["subject_entities"],
                "season_from": f["season_from"] or 0,
                "episode_from": f["episode_from"] or 0,
                "summary": f["summary"],
                "trust_tier": f["trust_tier"],
                "origin": f["provenance"]["origin"],
                "source_kind": f["provenance"]["source_kind"],
                "external_url": f["provenance"].get("external_url") or "",
                "license_info": f["provenance"].get("license_info") or "",
            }
            kept = sanitize_pack_export_entry(entry, include_external=include_external)
            if kept is not None:
                cards_out.append(kept)

        with self.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM titles WHERE title_key = ?;", (title_key,)).fetchone()
        media_meta = (
            {
                "media_type": t_row["media_type"],
                "title": t_row["title"],
                "year": t_row["year"],
                "imdb_id": t_row["imdb_id"] or None,
                "tmdb_id": t_row["tmdb_id"] or None,
                "tvdb_id": t_row["tvdb_id"] or None,
            }
            if t_row
            else {}
        )

        presets_out = []
        for p in self.list_title_presets(title_key, include_entries=True):
            p_entries = []
            for pe in p.get("entries") or []:
                ok_src, _ = validate_no_injection(pe["source_term"])
                ok_tgt = True if pe["dnt"] else validate_no_injection(pe["target_term"])[0]
                ok_note = True if not pe["note"] else validate_no_injection(pe["note"])[0]
                if not (ok_src and ok_tgt and ok_note):
                    continue
                p_entries.append({
                    "source_lang": pe["source_lang"],
                    "target_lang": pe["target_lang"],
                    "source_term": pe["source_term"],
                    "target_term": pe["target_term"],
                    "dnt": bool(pe["dnt"]),
                    "note": pe["note"] or "",
                })
            presets_out.append({
                "name": p["name"],
                "description": p["description"],
                "source_lang": p["source_lang"],
                "target_lang": p["target_lang"],
                "priority": int(p.get("priority") or 0),
                "entries": p_entries,
            })

        return {
            "schema": PACK_SCHEMA,
            "version": "1",
            "title_key": title_key,
            "media": media_meta,
            "include_external": bool(include_external),
            "exported_at": _now_iso(),
            "entities": entities_out,
            "glossary": glossary_out,
            "relationships": registers_out,
            "registers": registers_out,
            "fact_cards": cards_out,
            "presets": presets_out,
            "provenance": [],
        }

    def import_pack(self, title_key: str, pack: dict[str, Any]) -> dict[str, Any]:
        """Import a bazarr.context_memory.pack.v1 JSON pack into Review Inbox quarantine."""
        if not isinstance(pack, dict):
            return {"ok": False, "error": "pack_must_be_object", "imported": {}, "warnings": []}
        schema = pack.get("schema")
        if schema and schema != PACK_SCHEMA:
            return {"ok": False, "error": f"unsupported_pack_schema:{schema}", "imported": {}, "warnings": []}

        warnings: list[str] = []
        counts = {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0, "presets": 0, "preset_entries": 0}
        # All imported pack entries land in candidate quarantine with origin="external_pack"
        # so untrusted community packs never bypass user review or overwrite pinned items.
        for e in pack.get("entities") or []:
            if not isinstance(e, dict):
                continue
            ent_season = parse_season_int(e.get("season") if e.get("season") is not None else e.get("season_from"))
            eid = self.upsert_entity(
                title_key,
                str(e.get("name") or e.get("canonical_name") or ""),
                entity_type=str(e.get("entity_type") or "person"),
                gender=str(e.get("gender") or ""),
                role=str(e.get("role") or ""),
                short_desc=str(e.get("short_desc") or ""),
                trust_tier="candidate",
                origin="external_pack",
                source_kind="pack_import",
                aliases=e.get("aliases"),
                scope_season=ent_season,
            )
            if eid is not None:
                counts["entities"] += 1
            else:
                warnings.append("rejected_invalid_entity")

        for g in pack.get("glossary") or []:
            if not isinstance(g, dict):
                continue
            gl_season = parse_season_int(g.get("season") if g.get("season") is not None else g.get("season_from"))
            gid = self.upsert_glossary_rule(
                title_key,
                str(g.get("source_term") or ""),
                str(g.get("target_lang") or ""),
                target_term=str(g.get("target_term") or ""),
                source_lang=str(g.get("source_lang") or ""),
                dnt=bool(g.get("dnt", False)),
                note=str(g.get("note") or ""),
                trust_tier="candidate",
                origin="external_pack",
                source_kind="pack_import",
                license_info=str(g.get("license_info") or ""),
                scope_season=gl_season,
            )
            if gid is not None:
                counts["glossary"] += 1
            else:
                warnings.append("rejected_invalid_glossary")

        rel_items = pack.get("relationships") if pack.get("relationships") is not None else (pack.get("registers") or [])
        for r in rel_items:
            if not isinstance(r, dict):
                continue
            reg_season = parse_season_int(r.get("season") if r.get("season") is not None else r.get("season_from"))
            rid = self.upsert_register_rule(
                title_key,
                str(r.get("from_entity") or r.get("from") or ""),
                str(r.get("to_entity") or r.get("to") or ""),
                str(r.get("target_lang") or ""),
                str(r.get("register") or ""),
                note=str(r.get("note") or ""),
                trust_tier="candidate",
                origin="external_pack",
                source_kind="pack_import",
                scope_season=reg_season,
            )
            if rid is not None:
                counts["registers"] += 1
            else:
                warnings.append("rejected_invalid_register")

        for f in pack.get("fact_cards") or []:
            if not isinstance(f, dict):
                continue
            fid = self.upsert_fact_card(
                title_key,
                str(f.get("summary") or ""),
                category=str(f.get("category") or "lore"),
                subject_entities=f.get("subject_entities") or [],
                season_from=int(f.get("season_from") or 0),
                episode_from=int(f.get("episode_from") or 0),
                trust_tier="candidate",
                origin="external_pack",
                source_kind="pack_import",
                external_url=str(f.get("external_url") or ""),
                license_info=str(f.get("license_info") or ""),
            )
            if fid is not None:
                counts["fact_cards"] += 1
            else:
                warnings.append("rejected_invalid_fact_card")

        raw_presets = pack.get("presets")
        if isinstance(raw_presets, list) and raw_presets:
            for raw_p in raw_presets[:MAX_PRESETS_PER_PACK]:
                if not isinstance(raw_p, dict):
                    warnings.append("rejected_invalid_preset")
                    continue
                p_name = clean_text(str(raw_p.get("name") or ""), max_chars=MAX_PRESET_NAME_CHARS)
                if p_name and not validate_no_injection(p_name)[0]:
                    warnings.append("rejected_invalid_preset")
                    continue
                p_tlang = self._normalize_preset_target_lang(
                    raw_p.get("target_lang") or raw_p.get("target_language") or "*"
                )
                p_slang = self._normalize_preset_source_lang(
                    raw_p.get("source_lang") or raw_p.get("source_language") or ""
                )
                raw_entries = raw_p.get("entries")
                if not isinstance(raw_entries, list):
                    continue
                for raw_e in raw_entries[:MAX_PRESET_ENTRIES]:
                    if not isinstance(raw_e, dict):
                        warnings.append("rejected_invalid_preset_entry")
                        continue
                    eff_tlang = self._normalize_preset_target_lang(
                        raw_e.get("target_lang")
                        if raw_e.get("target_lang") is not None
                        else (raw_e.get("target_language") if raw_e.get("target_language") is not None else p_tlang)
                    )
                    eff_slang = self._normalize_preset_source_lang(
                        raw_e.get("source_lang")
                        if raw_e.get("source_lang") is not None
                        else (raw_e.get("source_language") if raw_e.get("source_language") is not None else p_slang)
                    )
                    raw_note = clean_text(str(raw_e.get("note") or raw_e.get("notes") or ""), max_chars=MAX_NOTE_CHARS)
                    if p_name:
                        prefix = f"Preset {p_name}"
                        combined_note = f"{prefix}: {raw_note}" if raw_note else prefix
                    else:
                        combined_note = raw_note
                    gid = self.upsert_glossary_rule(
                        title_key,
                        str(raw_e.get("source_term") or ""),
                        eff_tlang,
                        target_term=str(raw_e.get("target_term") or ""),
                        source_lang=eff_slang,
                        dnt=bool(raw_e.get("dnt", raw_e.get("do_not_translate", False))),
                        note=clean_text(combined_note, max_chars=MAX_NOTE_CHARS),
                        trust_tier="candidate",
                        origin="external_pack",
                        source_kind="pack_import",
                        scope_season=0,
                    )
                    if gid is not None:
                        counts["glossary"] += 1
                        counts["preset_entries"] += 1
                    else:
                        warnings.append("rejected_invalid_preset_entry")
            if len(raw_presets) > MAX_PRESETS_PER_PACK:
                warnings.append("truncated_presets_limit")

        return {"ok": True, "imported": counts, "warnings": sorted(set(warnings))}

    # ------------------------------------------------------------------ reusable glossary presets

    @staticmethod
    def _normalize_preset_target_lang(code: str | None) -> str:
        raw = str(code or "").strip()
        if not raw or raw in ("*", "any", "all"):
            return "*"
        return normalize_lang(raw) or "*"

    @staticmethod
    def _normalize_preset_source_lang(code: str | None) -> str:
        raw = str(code or "").strip()
        if not raw or raw in ("*", "any", "all"):
            return ""
        return normalize_lang(raw)

    def _serialize_preset_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        include_entries: bool = True,
        priority: int | None = None,
    ) -> dict[str, Any]:
        pid = str(row["preset_id"])
        entry_rows = conn.execute(
            """
            SELECT entry_id, preset_id, source_lang, target_lang, source_term, target_term, dnt, note, created_at, updated_at
            FROM glossary_preset_entries
            WHERE preset_id = ?
            ORDER BY target_lang ASC, source_term COLLATE NOCASE ASC;
            """,
            (pid,),
        ).fetchall()
        attached_count = conn.execute(
            "SELECT count(*) FROM title_preset_links WHERE preset_id = ?;",
            (pid,),
        ).fetchone()[0]
        obj: dict[str, Any] = {
            "preset_id": pid,
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "source_lang": str(row["source_lang"] or ""),
            "target_lang": str(row["target_lang"] or "*"),
            "entries_count": len(entry_rows),
            "attached_titles_count": int(attached_count),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }
        if priority is not None:
            obj["priority"] = int(priority)
        if include_entries:
            obj["entries"] = [
                {
                    "entry_id": str(er["entry_id"]),
                    "preset_id": str(er["preset_id"]),
                    "source_lang": str(er["source_lang"] or ""),
                    "target_lang": str(er["target_lang"] or "*"),
                    "source_term": str(er["source_term"]),
                    "target_term": str(er["target_term"] or ""),
                    "dnt": bool(er["dnt"]),
                    "note": str(er["note"] or ""),
                    "created_at": str(er["created_at"] or ""),
                    "updated_at": str(er["updated_at"] or ""),
                }
                for er in entry_rows
            ]
        return obj

    def create_preset(
        self,
        name: str,
        *,
        description: str = "",
        target_lang: str = "*",
        source_lang: str = "",
        preset_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = clean_text(name, max_chars=MAX_PRESET_NAME_CHARS)
        ok_n, reason_n = validate_no_injection(clean_name)
        if not ok_n:
            raise ValueError(f"Invalid preset name: {reason_n}")
        clean_desc = clean_text(description, max_chars=MAX_PRESET_DESC_CHARS)
        if clean_desc:
            ok_d, reason_d = validate_no_injection(clean_desc)
            if not ok_d:
                raise ValueError(f"Invalid preset description: {reason_d}")
        norm_t = self._normalize_preset_target_lang(target_lang)
        norm_s = self._normalize_preset_source_lang(source_lang)
        pid = clean_text(preset_id or "", max_chars=64) or f"preset_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self.write_tx() as conn:
            total = conn.execute("SELECT count(*) FROM glossary_presets;").fetchone()[0]
            if total >= MAX_PRESETS:
                raise ValueError(f"Preset limit reached ({MAX_PRESETS}).")
            existing = conn.execute(
                "SELECT preset_id FROM glossary_presets WHERE name = ? COLLATE NOCASE;",
                (clean_name,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"A preset named '{clean_name}' already exists.")
            conn.execute(
                """
                INSERT INTO glossary_presets(preset_id, name, description, source_lang, target_lang, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (pid, clean_name, clean_desc, norm_s, norm_t, now, now),
            )
            row = conn.execute("SELECT * FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            return self._serialize_preset_row(conn, row, include_entries=True)

    def get_preset(self, preset_id: str, *, include_entries: bool = True) -> dict[str, Any] | None:
        pid = clean_text(preset_id, max_chars=64)
        if not pid:
            return None
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            if row is None:
                return None
            return self._serialize_preset_row(conn, row, include_entries=include_entries)

    def list_presets(self, *, include_entries: bool = True) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM glossary_presets ORDER BY name COLLATE NOCASE ASC, preset_id ASC;"
            ).fetchall()
            return [self._serialize_preset_row(conn, r, include_entries=include_entries) for r in rows]

    def update_preset(
        self,
        preset_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        target_lang: str | None = None,
        source_lang: str | None = None,
    ) -> dict[str, Any] | None:
        pid = clean_text(preset_id, max_chars=64)
        if not pid:
            return None
        now = _now_iso()
        with self.write_tx() as conn:
            existing = conn.execute("SELECT * FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            if existing is None:
                return None
            new_name = str(existing["name"])
            if name is not None:
                clean_name = clean_text(name, max_chars=MAX_PRESET_NAME_CHARS)
                ok_n, reason_n = validate_no_injection(clean_name)
                if not ok_n:
                    raise ValueError(f"Invalid preset name: {reason_n}")
                dup = conn.execute(
                    "SELECT preset_id FROM glossary_presets WHERE name = ? COLLATE NOCASE AND preset_id != ?;",
                    (clean_name, pid),
                ).fetchone()
                if dup is not None:
                    raise ValueError(f"A preset named '{clean_name}' already exists.")
                new_name = clean_name
            new_desc = str(existing["description"] or "")
            if description is not None:
                clean_desc = clean_text(description, max_chars=MAX_PRESET_DESC_CHARS)
                if clean_desc:
                    ok_d, reason_d = validate_no_injection(clean_desc)
                    if not ok_d:
                        raise ValueError(f"Invalid preset description: {reason_d}")
                new_desc = clean_desc
            new_t = (
                self._normalize_preset_target_lang(target_lang)
                if target_lang is not None
                else str(existing["target_lang"] or "*")
            )
            new_s = (
                self._normalize_preset_source_lang(source_lang)
                if source_lang is not None
                else str(existing["source_lang"] or "")
            )
            conn.execute(
                """
                UPDATE glossary_presets
                SET name = ?, description = ?, source_lang = ?, target_lang = ?, updated_at = ?
                WHERE preset_id = ?;
                """,
                (new_name, new_desc, new_s, new_t, now, pid),
            )
            row = conn.execute("SELECT * FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            return self._serialize_preset_row(conn, row, include_entries=True)

    def delete_preset(self, preset_id: str) -> bool:
        pid = clean_text(preset_id, max_chars=64)
        if not pid:
            return False
        with self.write_tx() as conn:
            cur = conn.execute("DELETE FROM glossary_presets WHERE preset_id = ?;", (pid,))
            return cur.rowcount > 0

    def upsert_preset_entry(
        self,
        preset_id: str,
        source_term: str,
        *,
        target_term: str = "",
        target_lang: str | None = None,
        source_lang: str | None = None,
        dnt: bool = False,
        note: str = "",
        entry_id: str | None = None,
    ) -> dict[str, Any] | None:
        pid = clean_text(preset_id, max_chars=64)
        if not pid:
            return None
        clean_src = clean_text(source_term, max_chars=MAX_NAME_CHARS)
        ok_src, _ = validate_no_injection(clean_src)
        if not ok_src:
            return None
        clean_tgt = clean_text(target_term, max_chars=MAX_NAME_CHARS)
        if dnt:
            clean_tgt = clean_tgt or clean_src
        else:
            ok_tgt, _ = validate_no_injection(clean_tgt)
            if not ok_tgt:
                return None
        clean_note = clean_text(note, max_chars=MAX_NOTE_CHARS)
        if clean_note:
            ok_note, _ = validate_no_injection(clean_note)
            if not ok_note:
                return None
        now = _now_iso()
        with self.write_tx() as conn:
            p_row = conn.execute("SELECT * FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            if p_row is None:
                return None
            eff_t = (
                self._normalize_preset_target_lang(target_lang)
                if target_lang is not None and str(target_lang).strip() != ""
                else str(p_row["target_lang"] or "*")
            )
            eff_s = (
                self._normalize_preset_source_lang(source_lang)
                if source_lang is not None
                else str(p_row["source_lang"] or "")
            )
            existing = None
            if entry_id:
                existing = conn.execute(
                    "SELECT * FROM glossary_preset_entries WHERE entry_id = ? AND preset_id = ?;",
                    (clean_text(entry_id, max_chars=64), pid),
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    """
                    SELECT * FROM glossary_preset_entries
                    WHERE preset_id = ? AND source_lang = ? AND target_lang = ? AND source_term = ? COLLATE NOCASE;
                    """,
                    (pid, eff_s, eff_t, clean_src),
                ).fetchone()
            if existing is not None:
                eid = str(existing["entry_id"])
                conn.execute(
                    """
                    UPDATE glossary_preset_entries
                    SET source_lang = ?, target_lang = ?, source_term = ?, target_term = ?, dnt = ?, note = ?, updated_at = ?
                    WHERE entry_id = ? AND preset_id = ?;
                    """,
                    (eff_s, eff_t, clean_src, clean_tgt, 1 if dnt else 0, clean_note, now, eid, pid),
                )
            else:
                cnt = conn.execute(
                    "SELECT count(*) FROM glossary_preset_entries WHERE preset_id = ?;",
                    (pid,),
                ).fetchone()[0]
                if cnt >= MAX_PRESET_ENTRIES:
                    raise ValueError(f"Preset entry limit reached ({MAX_PRESET_ENTRIES}).")
                eid = f"pentry_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO glossary_preset_entries(
                        entry_id, preset_id, source_lang, target_lang, source_term, target_term, dnt, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (eid, pid, eff_s, eff_t, clean_src, clean_tgt, 1 if dnt else 0, clean_note, now, now),
                )
            conn.execute("UPDATE glossary_presets SET updated_at = ? WHERE preset_id = ?;", (now, pid))
            out_row = conn.execute(
                "SELECT * FROM glossary_preset_entries WHERE entry_id = ?;",
                (eid,),
            ).fetchone()
            return {
                "entry_id": str(out_row["entry_id"]),
                "preset_id": str(out_row["preset_id"]),
                "source_lang": str(out_row["source_lang"] or ""),
                "target_lang": str(out_row["target_lang"] or "*"),
                "source_term": str(out_row["source_term"]),
                "target_term": str(out_row["target_term"] or ""),
                "dnt": bool(out_row["dnt"]),
                "note": str(out_row["note"] or ""),
                "created_at": str(out_row["created_at"] or ""),
                "updated_at": str(out_row["updated_at"] or ""),
            }

    def delete_preset_entry(self, preset_id: str, entry_id: str) -> bool:
        pid = clean_text(preset_id, max_chars=64)
        eid = clean_text(entry_id, max_chars=64)
        if not pid or not eid:
            return False
        now = _now_iso()
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM glossary_preset_entries WHERE preset_id = ? AND entry_id = ?;",
                (pid, eid),
            )
            if cur.rowcount > 0:
                conn.execute("UPDATE glossary_presets SET updated_at = ? WHERE preset_id = ?;", (now, pid))
                return True
            return False

    def attach_preset(self, title_key: str, preset_id: str, *, priority: int = 0) -> dict[str, Any]:
        pid = clean_text(preset_id, max_chars=64)
        prio = max(0, min(1000, int(priority)))
        now = _now_iso()
        with self.write_tx() as conn:
            t_exists = conn.execute("SELECT 1 FROM titles WHERE title_key = ?;", (title_key,)).fetchone()
            if t_exists is None:
                return {"ok": False, "error": "title_not_found"}
            p_exists = conn.execute("SELECT name FROM glossary_presets WHERE preset_id = ?;", (pid,)).fetchone()
            if p_exists is None:
                return {"ok": False, "error": "preset_not_found"}
            conn.execute(
                """
                INSERT INTO title_preset_links(title_key, preset_id, priority, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(title_key, preset_id) DO UPDATE SET priority = excluded.priority;
                """,
                (title_key, pid, prio, now),
            )
            return {
                "ok": True,
                "title_key": title_key,
                "preset_id": pid,
                "preset_name": str(p_exists["name"]),
                "priority": prio,
            }

    def detach_preset(self, title_key: str, preset_id: str) -> bool:
        pid = clean_text(preset_id, max_chars=64)
        if not pid:
            return False
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM title_preset_links WHERE title_key = ? AND preset_id = ?;",
                (title_key, pid),
            )
            return cur.rowcount > 0

    def list_title_presets(self, title_key: str, *, include_entries: bool = True) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT gp.*, tpl.priority AS link_priority
                FROM title_preset_links tpl
                JOIN glossary_presets gp ON gp.preset_id = tpl.preset_id
                WHERE tpl.title_key = ?
                ORDER BY tpl.priority ASC, gp.preset_id ASC;
                """,
                (title_key,),
            ).fetchall()
            return [
                self._serialize_preset_row(
                    conn,
                    r,
                    include_entries=include_entries,
                    priority=int(r["link_priority"] or 0),
                )
                for r in rows
            ]

    def export_preset_pack(self, preset_id: str | None = None) -> dict[str, Any]:
        """Export one or all Glossary Presets inside a bazarr.context_memory.pack.v1 JSON pack."""
        if preset_id:
            p = self.get_preset(preset_id, include_entries=True)
            presets = [p] if p is not None else []
        else:
            presets = self.list_presets(include_entries=True)
        presets_out = []
        for p in presets:
            entries_out = []
            for pe in p.get("entries") or []:
                ok_src, _ = validate_no_injection(pe["source_term"])
                ok_tgt = True if pe["dnt"] else validate_no_injection(pe["target_term"])[0]
                ok_note = True if not pe["note"] else validate_no_injection(pe["note"])[0]
                if not (ok_src and ok_tgt and ok_note):
                    continue
                entries_out.append({
                    "source_lang": pe["source_lang"],
                    "target_lang": pe["target_lang"],
                    "source_term": pe["source_term"],
                    "target_term": pe["target_term"],
                    "dnt": bool(pe["dnt"]),
                    "note": pe["note"] or "",
                })
            presets_out.append({
                "name": p["name"],
                "description": p["description"],
                "source_lang": p["source_lang"],
                "target_lang": p["target_lang"],
                "entries": entries_out,
            })
        return {
            "schema": PACK_SCHEMA,
            "version": "1",
            "kind": "glossary_presets",
            "exported_at": _now_iso(),
            "presets": presets_out,
        }

    def _disambiguate_preset_name(self, base_name: str) -> str:
        """Return a unique preset name without overwriting an existing curated preset."""
        with self.read_conn() as conn:
            for idx in range(1, MAX_PRESETS + 2):
                suffix = " (imported)" if idx == 1 else f" (imported {idx})"
                max_base = max(1, MAX_PRESET_NAME_CHARS - len(suffix))
                candidate = f"{base_name[:max_base].rstrip()}{suffix}"
                hit = conn.execute(
                    "SELECT 1 FROM glossary_presets WHERE name = ? COLLATE NOCASE;",
                    (candidate,),
                ).fetchone()
                if hit is None:
                    return candidate
        raise ValueError("Unable to allocate unique preset name.")

    def import_preset_pack(
        self,
        pack: dict[str, Any],
        *,
        attach_title_key: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Validate and import Glossary Presets from a bazarr.context_memory.pack.v1 pack.

        Never overwrites an existing preset on name collision unless ``overwrite=True`` is explicitly passed;
        by default creates a disambiguated copy (e.g. ``<name> (imported)``).
        """
        if not isinstance(pack, dict):
            return {"ok": False, "error": "pack_must_be_object", "imported": {}, "warnings": []}
        schema = pack.get("schema")
        if schema and schema != PACK_SCHEMA:
            return {"ok": False, "error": f"unsupported_pack_schema:{schema}", "imported": {}, "warnings": []}
        raw_presets = pack.get("presets")
        if not isinstance(raw_presets, list):
            return {"ok": False, "error": "presets_must_be_list", "imported": {}, "warnings": []}

        warnings: list[str] = []
        imported_presets = 0
        imported_entries = 0
        preset_ids: list[str] = []

        for idx, raw_p in enumerate(raw_presets[:MAX_PRESETS_PER_PACK]):
            if not isinstance(raw_p, dict):
                warnings.append("rejected_invalid_preset")
                continue
            raw_name = clean_text(str(raw_p.get("name") or ""), max_chars=MAX_PRESET_NAME_CHARS)
            ok_n, _ = validate_no_injection(raw_name)
            if not ok_n:
                warnings.append("rejected_invalid_preset")
                continue
            raw_desc = clean_text(str(raw_p.get("description") or ""), max_chars=MAX_PRESET_DESC_CHARS)
            if raw_desc and not validate_no_injection(raw_desc)[0]:
                warnings.append("rejected_invalid_preset")
                continue
            p_tlang = self._normalize_preset_target_lang(raw_p.get("target_lang") or raw_p.get("target_language") or "*")
            p_slang = self._normalize_preset_source_lang(raw_p.get("source_lang") or raw_p.get("source_language") or "")

            with self.read_conn() as conn:
                existing = conn.execute(
                    "SELECT preset_id FROM glossary_presets WHERE name = ? COLLATE NOCASE;",
                    (raw_name,),
                ).fetchone()
            if existing is not None and overwrite:
                pid = str(existing["preset_id"])
            else:
                target_name = self._disambiguate_preset_name(raw_name) if existing is not None else raw_name
                if existing is not None:
                    warnings.append("renamed_colliding_preset")
                try:
                    created = self.create_preset(
                        target_name,
                        description=raw_desc,
                        target_lang=p_tlang,
                        source_lang=p_slang,
                    )
                    pid = created["preset_id"]
                except ValueError:
                    warnings.append("rejected_invalid_preset")
                    continue
            imported_presets += 1
            preset_ids.append(pid)

            raw_entries = raw_p.get("entries")
            if isinstance(raw_entries, list):
                for raw_e in raw_entries[:MAX_PRESET_ENTRIES]:
                    if not isinstance(raw_e, dict):
                        warnings.append("rejected_invalid_preset_entry")
                        continue
                    try:
                        saved = self.upsert_preset_entry(
                            pid,
                            str(raw_e.get("source_term") or ""),
                            target_term=str(raw_e.get("target_term") or ""),
                            target_lang=raw_e.get("target_lang") if raw_e.get("target_lang") is not None else p_tlang,
                            source_lang=raw_e.get("source_lang") if raw_e.get("source_lang") is not None else p_slang,
                            dnt=bool(raw_e.get("dnt", raw_e.get("do_not_translate", False))),
                            note=str(raw_e.get("note") or raw_e.get("notes") or ""),
                        )
                    except ValueError:
                        saved = None
                    if saved is not None:
                        imported_entries += 1
                    else:
                        warnings.append("rejected_invalid_preset_entry")

            if attach_title_key:
                raw_prio = raw_p.get("priority", idx)
                try:
                    prio_val = int(raw_prio)
                except (TypeError, ValueError):
                    prio_val = idx
                self.attach_preset(attach_title_key, pid, priority=prio_val)

        if len(raw_presets) > MAX_PRESETS_PER_PACK:
            warnings.append("truncated_presets_limit")

        return {
            "ok": True,
            "imported": {"presets": imported_presets, "preset_entries": imported_entries},
            "preset_ids": preset_ids,
            "warnings": sorted(set(warnings)),
        }

    # ------------------------------------------------------------------ sports league metadata & linking

    def get_title_meta(self, title_key: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT title_key, media_type, title, year, sport, parent_title_key, tmdb_id, tvdb_id, imdb_id
                FROM titles WHERE title_key = ?;
                """,
                (title_key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "title_key": str(row["title_key"]),
            "media_type": str(row["media_type"] or ""),
            "title": str(row["title"] or ""),
            "year": row["year"],
            "sport": str(row["sport"] or ""),
            "parent_title_key": str(row["parent_title_key"] or ""),
            "tmdb_id": str(row["tmdb_id"] or ""),
            "tvdb_id": str(row["tvdb_id"] or ""),
            "imdb_id": str(row["imdb_id"] or ""),
        }

    def count_title_items(self, title_key: str) -> dict[str, int]:
        """Return exact stored row counts for entities, glossary, registers, and fact_cards."""
        with self.read_conn() as conn:
            e = int(conn.execute("SELECT COUNT(*) FROM entities WHERE title_key = ?;", (title_key,)).fetchone()[0])
            g = int(conn.execute("SELECT COUNT(*) FROM glossary_rules WHERE title_key = ?;", (title_key,)).fetchone()[0])
            r = int(conn.execute("SELECT COUNT(*) FROM register_rules WHERE title_key = ?;", (title_key,)).fetchone()[0])
            f = int(conn.execute("SELECT COUNT(*) FROM fact_cards WHERE title_key = ?;", (title_key,)).fetchone()[0])
        return {"entities": e, "glossary": g, "registers": r, "fact_cards": f}

    def save_job_result(
        self,
        run_id: str,
        *,
        job_id: int | None = None,
        title_key: str = "",
        status: str = "running",
        summary: dict[str, Any] | None = None,
    ) -> None:
        """Persist a background job summary and auto-prune to the latest 50 rows."""
        rid = str(run_id or "").strip()
        if not rid:
            return
        now = _now_iso()
        clean_status = str(status or "running").strip().lower() or "running"
        payload_json = json.dumps(summary if isinstance(summary, dict) else {}, ensure_ascii=False)
        with self.write_tx() as conn:
            if clean_status == "queued":
                conn.execute(
                    """
                    INSERT INTO job_results (run_id, job_id, title_key, status, summary_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        job_id = COALESCE(excluded.job_id, job_results.job_id),
                        title_key = CASE WHEN excluded.title_key != '' THEN excluded.title_key ELSE job_results.title_key END;
                    """,
                    (rid, int(job_id) if job_id is not None else None, str(title_key or ""), clean_status, payload_json, now),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO job_results (run_id, job_id, title_key, status, summary_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        job_id = COALESCE(excluded.job_id, job_results.job_id),
                        title_key = CASE WHEN excluded.title_key != '' THEN excluded.title_key ELSE job_results.title_key END,
                        status = excluded.status,
                        summary_json = excluded.summary_json,
                        updated_at = excluded.updated_at;
                    """,
                    (rid, int(job_id) if job_id is not None else None, str(title_key or ""), clean_status, payload_json, now),
                )
            conn.execute(
                """
                DELETE FROM job_results
                WHERE run_id NOT IN (
                    SELECT run_id FROM job_results ORDER BY updated_at DESC, rowid DESC LIMIT 50
                );
                """
            )

    def get_job_result(self, run_id: str) -> dict[str, Any] | None:
        rid = str(run_id or "").strip()
        if not rid:
            return None
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT run_id, job_id, title_key, status, summary_json, updated_at FROM job_results WHERE run_id = ?;",
                (rid,),
            ).fetchone()
        if row is None:
            return None
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except Exception:
            summary = {}
        return {
            "run_id": str(row["run_id"]),
            "job_id": row["job_id"],
            "title_key": str(row["title_key"] or ""),
            "status": str(row["status"] or ""),
            "summary": summary if isinstance(summary, dict) else {},
            "updated_at": str(row["updated_at"] or ""),
        }

    def set_title_meta(
        self,
        title_key: str,
        *,
        title: str | None = None,
        sport: str | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        clean_title = clean_text(title, max_chars=120) if title is not None else None
        clean_sport = clean_text(sport, max_chars=60) if sport is not None else None
        with self.write_tx() as conn:
            existing = conn.execute("SELECT title, sport FROM titles WHERE title_key = ?;", (title_key,)).fetchone()
            if existing is None:
                return {"ok": False, "error": "title_not_found"}
            new_title = clean_title if clean_title is not None else str(existing["title"] or "")
            new_sport = clean_sport if clean_sport is not None else str(existing["sport"] or "")
            conn.execute(
                "UPDATE titles SET title = ?, sport = ?, updated_at = ? WHERE title_key = ?;",
                (new_title, new_sport, now, title_key),
            )
        return {"ok": True, "title_key": title_key, "title": new_title, "sport": new_sport}

    def link_league(self, event_title_key: str, league_title_key: str | None) -> dict[str, Any]:
        """Link or unlink a sports event memory to a parent sports:league:* or sports:source_league:* memory."""
        now = _now_iso()
        target_league = clean_text(league_title_key or "", max_chars=128)
        if target_league and not (
            target_league.startswith("sports:league:") or target_league.startswith("sports:source_league:")
        ):
            return {"ok": False, "error": "parent_must_be_sports_league"}
        if target_league == event_title_key:
            return {"ok": False, "error": "cannot_link_self"}
        with self.write_tx() as conn:
            ev = conn.execute("SELECT 1 FROM titles WHERE title_key = ?;", (event_title_key,)).fetchone()
            if ev is None:
                return {"ok": False, "error": "event_title_not_found"}
            if target_league:
                lg = conn.execute("SELECT title, sport FROM titles WHERE title_key = ?;", (target_league,)).fetchone()
                if lg is None:
                    return {"ok": False, "error": "league_title_not_found"}
            conn.execute(
                "UPDATE titles SET parent_title_key = ?, parent_unlinked = ?, updated_at = ? WHERE title_key = ?;",
                (target_league, 0 if target_league else 1, now, event_title_key),
            )
        return {"ok": True, "title_key": event_title_key, "parent_title_key": target_league or None}

    def list_leagues(self) -> list[dict[str, Any]]:
        """List all stored sports:league:* and sports:source_league:* memories with item counts."""
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT t.title_key, t.title, t.sport,
                       (SELECT count(*) FROM entities e WHERE e.title_key = t.title_key AND e.stale = 0 AND e.trust_tier != 'banned') AS entities_count,
                       (SELECT count(*) FROM glossary_rules g WHERE g.title_key = t.title_key AND g.stale = 0 AND g.trust_tier != 'banned') AS glossary_count
                FROM titles t
                WHERE t.title_key LIKE 'sports:league:%' OR t.title_key LIKE 'sports:source_league:%'
                ORDER BY t.title COLLATE NOCASE ASC, t.title_key ASC;
                """
            ).fetchall()
        return [
            {
                "title_key": str(r["title_key"]),
                "title": str(r["title"] or r["title_key"]),
                "sport": str(r["sport"] or ""),
                "entities_count": int(r["entities_count"] or 0),
                "glossary_count": int(r["glossary_count"] or 0),
            }
            for r in rows
        ]

    def global_stats(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            titles_count = conn.execute("SELECT count(*) FROM titles;").fetchone()[0]
            entities_count = conn.execute("SELECT count(*) FROM entities;").fetchone()[0]
            glossary_count = conn.execute("SELECT count(*) FROM glossary_rules;").fetchone()[0]
            cards_count = conn.execute("SELECT count(*) FROM fact_cards;").fetchone()[0]
            vectors_count = conn.execute("SELECT count(*) FROM fact_vectors;").fetchone()[0]
            presets_count = conn.execute("SELECT count(*) FROM glossary_presets;").fetchone()[0]
        return {
            "titles": titles_count,
            "entities": entities_count,
            "glossary": glossary_count,
            "fact_cards": cards_count,
            "fact_vectors": vectors_count,
            "presets": presets_count,
            "storage": self.storage_status(),
        }
