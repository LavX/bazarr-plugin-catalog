"""SQLite WAL lookup cache inside plugin data_dir for Shoko Server metadata refinement."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DB_FILENAME = "shoko_cache.sqlite"
MAX_CACHE_ENTRIES = 10000


def _ensure_dir(path: Path) -> None:
    try:
        from bazarr_plugin_sdk import fs as sdk_fs  # type: ignore[import-not-found]

        if hasattr(sdk_fs, "ensure_dir"):
            sdk_fs.ensure_dir(path)
            return
    except Exception:
        pass
    os.makedirs(path, exist_ok=True)


class ShokoLookupCache:
    """Bounded, TTL-enforced SQLite cache storing resolved AniDB identifier mappings."""

    def __init__(self, data_dir: str | Path, *, max_entries: int = MAX_CACHE_ENTRIES) -> None:
        self.data_dir = Path(data_dir)
        _ensure_dir(self.data_dir)
        self.db_path = self.data_dir / DB_FILENAME
        self.max_entries = max(100, int(max_entries))
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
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
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shoko_lookup_cache (
                        lookup_key TEXT PRIMARY KEY,
                        matched INTEGER NOT NULL DEFAULT 0,
                        identifiers_json TEXT NOT NULL DEFAULT '{}',
                        expires_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_shoko_cache_expires ON shoko_lookup_cache(expires_at);"
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def get(self, lookup_key: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT matched, identifiers_json, expires_at
                FROM shoko_lookup_cache
                WHERE lookup_key = ?;
                """,
                (lookup_key,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= ts:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute("DELETE FROM shoko_lookup_cache WHERE lookup_key = ?;", (lookup_key,))
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                return None
            try:
                identifiers = json.loads(row["identifiers_json"] or "{}")
            except ValueError:
                identifiers = {}
            if not isinstance(identifiers, dict):
                identifiers = {}
            return {
                "matched": bool(row["matched"]),
                "identifiers": identifiers,
            }
        finally:
            conn.close()

    def put(
        self,
        lookup_key: str,
        *,
        matched: bool,
        identifiers: dict[str, Any],
        ttl_seconds: float,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        expires_at = ts + max(1.0, float(ttl_seconds))
        payload = json.dumps(identifiers or {}, sort_keys=True, ensure_ascii=True)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO shoko_lookup_cache(lookup_key, matched, identifiers_json, expires_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(lookup_key) DO UPDATE SET
                        matched = excluded.matched,
                        identifiers_json = excluded.identifiers_json,
                        expires_at = excluded.expires_at,
                        updated_at = excluded.updated_at;
                    """,
                    (lookup_key, 1 if matched else 0, payload, expires_at, ts),
                )
                # Opportunistically purge expired rows and enforce max_entries cap.
                conn.execute("DELETE FROM shoko_lookup_cache WHERE expires_at <= ?;", (ts,))
                total = conn.execute("SELECT count(*) FROM shoko_lookup_cache;").fetchone()[0]
                if total > self.max_entries:
                    overflow = total - self.max_entries
                    conn.execute(
                        """
                        DELETE FROM shoko_lookup_cache
                        WHERE lookup_key IN (
                            SELECT lookup_key FROM shoko_lookup_cache
                            ORDER BY updated_at ASC
                            LIMIT ?
                        );
                        """,
                        (overflow,),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def clear(self) -> int:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute("DELETE FROM shoko_lookup_cache;")
                removed = int(cur.rowcount or 0)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            conn.execute("PRAGMA incremental_vacuum(64);")
            return removed
        finally:
            conn.close()

    def stats(self, *, now: float | None = None) -> dict[str, int]:
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            total = int(conn.execute("SELECT count(*) FROM shoko_lookup_cache;").fetchone()[0])
            active = int(
                conn.execute(
                    "SELECT count(*) FROM shoko_lookup_cache WHERE expires_at > ?;",
                    (ts,),
                ).fetchone()[0]
            )
            return {"total_entries": total, "active_entries": active}
        finally:
            conn.close()
