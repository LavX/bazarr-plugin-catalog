"""Plugin-owned stdlib SQLite persistence for runs, cooldowns, bursts, and webhooks."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping

STALE_CLAIM_SECONDS = 300.0
DEFAULT_PRUNE_DAYS = 90
BURST_WINDOW_SECONDS = 60.0

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    workflow_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    source_version TEXT NOT NULL,
    status TEXT NOT NULL,
    job_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (workflow_id, scope_key)
);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_updated_at ON workflow_runs(updated_at);
CREATE TABLE IF NOT EXISTS webhook_responses (
    workflow_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    body_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (workflow_id, scope_key)
);
CREATE TABLE IF NOT EXISTS webhook_jobs (
    workflow_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    target_key TEXT NOT NULL,
    job_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (workflow_id, scope_key, target_key)
);
CREATE TABLE IF NOT EXISTS event_bursts (
    workflow_id TEXT NOT NULL,
    occurred_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_bursts_wf_time ON event_bursts(workflow_id, occurred_at);
CREATE TABLE IF NOT EXISTS state_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "workflow_id": row[0],
        "scope_key": row[1],
        "source_version": row[2],
        "status": row[3],
        "job_id": row[4],
        "updated_at": row[5],
    }


class StateStore:
    """Transactional SQLite store residing at ``<data_dir>/state.db``."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / "state.db"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=TRUNCATE")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def claim_webhook_idempotency(
        self,
        wf_id: str,
        key: str,
        digest: str,
        *,
        now: float | None = None,
        stale_seconds: float = STALE_CLAIM_SECONDS,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim an idempotency key for ``wf_id``.

        Returns one of:
        - ``("claimed", None)`` when newly inserted, or atomically reclaimed from a stale claim or from an
          attempt that queued only some of its targets (``get_webhook_jobs`` lists those).
        - ``("conflict", row)`` when an existing row has a different ``source_version`` digest
          (checked first, even when the existing row is a stale ``claiming`` row).
        - ``("duplicate", row)`` when the same digest already has a fresh or finished claim.
        """
        ts = time.time() if now is None else float(now)
        scope_key = f"webhook:{key}"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT workflow_id, scope_key, source_version, status, job_id, updated_at "
                "FROM workflow_runs WHERE workflow_id = ? AND scope_key = ?",
                (wf_id, scope_key),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO workflow_runs (workflow_id, scope_key, source_version, status, job_id, updated_at) "
                    "VALUES (?, ?, ?, 'claiming', NULL, ?)",
                    (wf_id, scope_key, digest, ts),
                )
                conn.execute("COMMIT")
                return "claimed", None

            existing = _row_to_dict(row)
            if existing["source_version"] != digest:
                conn.execute("ROLLBACK")
                return "conflict", existing

            is_stale = existing["status"] == "claiming" and (ts - float(existing["updated_at"])) > stale_seconds
            if is_stale or existing["status"] == "partial":
                cur = conn.execute(
                    "UPDATE workflow_runs SET status = 'claiming', job_id = NULL, updated_at = ? "
                    "WHERE workflow_id = ? AND scope_key = ? AND status = ? AND updated_at = ?",
                    (ts, wf_id, scope_key, existing["status"], existing["updated_at"]),
                )
                if cur.rowcount == 1:
                    conn.execute("COMMIT")
                    return "claimed", None
                refreshed = conn.execute(
                    "SELECT workflow_id, scope_key, source_version, status, job_id, updated_at "
                    "FROM workflow_runs WHERE workflow_id = ? AND scope_key = ?",
                    (wf_id, scope_key),
                ).fetchone()
                conn.execute("ROLLBACK")
                return "duplicate", (_row_to_dict(refreshed) if refreshed is not None else existing)

            conn.execute("ROLLBACK")
            return "duplicate", existing
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release_webhook_claim(self, wf_id: str, key: str) -> None:
        scope_key = f"webhook:{key}"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM workflow_runs WHERE workflow_id = ? AND scope_key = ? AND status = 'claiming'",
                (wf_id, scope_key),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def record_webhook_job(
        self,
        wf_id: str,
        key: str,
        target_key: str,
        job: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        """Remember that one target of a claimed webhook is queued, and keep the claim fresh."""
        ts = time.time() if now is None else float(now)
        scope_key = f"webhook:{key}"
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO webhook_jobs (workflow_id, scope_key, target_key, job_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (wf_id, scope_key, target_key, json.dumps(dict(job), separators=(",", ":")), ts),
            )
            conn.execute(
                "UPDATE workflow_runs SET updated_at = ? "
                "WHERE workflow_id = ? AND scope_key = ? AND status = 'claiming'",
                (ts, wf_id, scope_key),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_webhook_jobs(self, wf_id: str, key: str) -> dict[str, dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT target_key, job_json FROM webhook_jobs WHERE workflow_id = ? AND scope_key = ?",
                (wf_id, f"webhook:{key}"),
            ).fetchall()
            return {row[0]: json.loads(row[1]) for row in rows}
        finally:
            conn.close()

    def record_webhook_response(
        self,
        wf_id: str,
        key: str,
        body: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        scope_key = f"webhook:{key}"
        payload = json.dumps(dict(body), separators=(",", ":"))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO webhook_responses (workflow_id, scope_key, body_json, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(workflow_id, scope_key) DO UPDATE SET body_json = excluded.body_json, updated_at = excluded.updated_at",
                (wf_id, scope_key, payload, ts),
            )
            conn.execute("DELETE FROM webhook_jobs WHERE workflow_id = ? AND scope_key = ?", (wf_id, scope_key))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_webhook_response(self, wf_id: str, key: str) -> dict[str, Any] | None:
        scope_key = f"webhook:{key}"
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT body_json FROM webhook_responses WHERE workflow_id = ? AND scope_key = ?",
                (wf_id, scope_key),
            ).fetchone()
            if row is None:
                return None
            try:
                parsed = json.loads(row[0])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
        finally:
            conn.close()

    def should_skip_run(
        self,
        wf_id: str,
        scope_key: str,
        source_version: str,
        *,
        cooldown_seconds: float = 0.0,
        now: float | None = None,
    ) -> bool:
        """True when ``(wf_id, scope_key)`` already succeeded for ``source_version`` or is in cooldown."""
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT source_version, status, updated_at FROM workflow_runs "
                "WHERE workflow_id = ? AND scope_key = ?",
                (wf_id, scope_key),
            ).fetchone()
            if row is None:
                return False
            stored_ver, status, updated_at = row[0], row[1], float(row[2])
            if cooldown_seconds > 0 and status in ("ok", "queued", "claiming") and (ts - updated_at) < cooldown_seconds:
                return True
            if status == "ok" and stored_ver == (source_version or ""):
                return True
            return False
        finally:
            conn.close()

    def is_in_cooldown(
        self,
        wf_id: str,
        scope_key: str,
        cooldown_seconds: float,
        *,
        now: float | None = None,
    ) -> bool:
        if cooldown_seconds <= 0:
            return False
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT status, updated_at FROM workflow_runs WHERE workflow_id = ? AND scope_key = ?",
                (wf_id, scope_key),
            ).fetchone()
            if row is None:
                return False
            return row[0] in ("ok", "queued", "claiming") and (ts - float(row[1])) < cooldown_seconds
        finally:
            conn.close()

    def record_run(
        self,
        wf_id: str,
        scope_key: str,
        source_version: str,
        status: str,
        job_id: int | None = None,
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO workflow_runs (workflow_id, scope_key, source_version, status, job_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(workflow_id, scope_key) DO UPDATE SET "
                "source_version = excluded.source_version, "
                "status = excluded.status, "
                "job_id = excluded.job_id, "
                "updated_at = excluded.updated_at",
                (wf_id, scope_key, source_version or "", status, job_id, ts),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def try_consume_burst(
        self,
        wf_id: str,
        max_items: int,
        *,
        window_seconds: float = BURST_WINDOW_SECONDS,
        now: float | None = None,
    ) -> bool:
        """Atomically record an event dispatch if under ``max_items`` within ``window_seconds``."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - float(window_seconds)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM event_bursts WHERE workflow_id = ? AND occurred_at < ?",
                (wf_id, cutoff),
            )
            count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM event_bursts WHERE workflow_id = ?",
                    (wf_id,),
                ).fetchone()[0]
            )
            if count >= max_items:
                conn.execute("COMMIT")
                return False
            conn.execute(
                "INSERT INTO event_bursts (workflow_id, occurred_at) VALUES (?, ?)",
                (wf_id, ts),
            )
            conn.execute("COMMIT")
            return True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def prune_old(self, days: int = DEFAULT_PRUNE_DAYS, *, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        cutoff = ts - float(days) * 86400.0
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("DELETE FROM workflow_runs WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM webhook_responses WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM webhook_jobs WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM event_bursts WHERE occurred_at < ?", (ts - BURST_WINDOW_SECONDS * 2,))
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES ('last_prune_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(ts),),
            )
            deleted = int(cur.rowcount or 0)
            conn.execute("COMMIT")
            return deleted
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def prune_if_due(
        self,
        *,
        interval_seconds: float = 3600.0,
        days: int = DEFAULT_PRUNE_DAYS,
        now: float | None = None,
    ) -> int:
        """Run :meth:`prune_old` at most once per ``interval_seconds`` across worker calls."""
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM state_meta WHERE key = 'last_prune_at'").fetchone()
            if row is not None:
                try:
                    last_ts = float(row[0])
                except (TypeError, ValueError):
                    last_ts = 0.0
                if (ts - last_ts) < interval_seconds:
                    return 0
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM state_meta WHERE key = 'last_prune_at'").fetchone()
            if row is not None:
                try:
                    last_ts = float(row[0])
                except (TypeError, ValueError):
                    last_ts = 0.0
                if (ts - last_ts) < interval_seconds:
                    conn.execute("COMMIT")
                    return 0
            cutoff = ts - float(days) * 86400.0
            cur = conn.execute("DELETE FROM workflow_runs WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM webhook_responses WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM webhook_jobs WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM event_bursts WHERE occurred_at < ?", (ts - BURST_WINDOW_SECONDS * 2,))
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES ('last_prune_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(ts),),
            )
            deleted = int(cur.rowcount or 0)
            conn.execute("COMMIT")
            return deleted
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
