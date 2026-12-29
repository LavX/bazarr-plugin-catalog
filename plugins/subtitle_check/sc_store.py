"""The last result for every checked subtitle, in SQLite in the plugin's data folder."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

GOOD = "good"
BAD = "bad"
UNSURE = "unsure"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    media_type TEXT NOT NULL,
    media_id INTEGER NOT NULL,
    arr_instance_id INTEGER NOT NULL,
    language TEXT NOT NULL,
    hi INTEGER NOT NULL,
    forced INTEGER NOT NULL,
    title TEXT NOT NULL,
    file_version TEXT NOT NULL,
    status TEXT NOT NULL,
    findings TEXT NOT NULL,
    timing TEXT NOT NULL,
    timing_done INTEGER NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    ignored_version TEXT NOT NULL DEFAULT '',
    attempted_version TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL,
    PRIMARY KEY (media_type, media_id, arr_instance_id, language, hi, forced)
);
CREATE INDEX IF NOT EXISTS checks_status ON checks (status, checked_at);
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Key(NamedTuple):
    media_type: str
    media_id: int
    # -1 when the video belongs to no particular Sonarr or Radarr instance.
    arr_instance_id: int
    language: str
    hi: bool
    forced: bool

    @classmethod
    def of(cls, target: Mapping[str, Any], ref: Mapping[str, Any]) -> Key:
        instance = target.get("arr_instance_id")
        return cls(
            str(target["media_type"]),
            int(target["id"]),
            -1 if instance is None else int(instance),
            str(ref["language"]),
            bool(ref.get("hi")),
            bool(ref.get("forced")),
        )

    @property
    def target(self) -> dict[str, Any]:
        instance = None if self.arr_instance_id < 0 else self.arr_instance_id
        return {"media_type": self.media_type, "id": self.media_id, "arr_instance_id": instance}

    @property
    def ref(self) -> dict[str, Any]:
        return {"language": self.language, "hi": self.hi, "forced": self.forced}


_WHERE = "media_type=? AND media_id=? AND arr_instance_id=? AND language=? AND hi=? AND forced=?"
_ACTIVE = "ignored_version<>file_version"


class Store:
    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self._path = folder / "subtitle_check.db"
        with self._open() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=15.0)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def save(
        self,
        key: Key,
        *,
        title: str,
        file_version: str,
        status: str,
        findings: Sequence[Mapping[str, str]],
        timing: str,
        timing_done: bool,
        provider: str = "",
        note: str = "",
    ) -> None:
        """Replace the result. What the user ignored and what was tried stay; an unknown provider keeps the old one."""
        values = (title, file_version, status, json.dumps(findings), timing, timing_done, provider, note, time.time())
        with self._open() as db:
            db.execute(
                "INSERT INTO checks (media_type, media_id, arr_instance_id, language, hi, forced, title, file_version,"
                " status, findings, timing, timing_done, provider, note, checked_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT DO UPDATE SET title=excluded.title, status=excluded.status, findings=excluded.findings,"
                " timing=excluded.timing, timing_done=excluded.timing_done, note=excluded.note,"
                " checked_at=excluded.checked_at, provider=CASE WHEN excluded.provider<>'' THEN excluded.provider"
                " WHEN excluded.file_version=file_version THEN provider ELSE '' END, file_version=excluded.file_version",
                (*key, *values),
            )

    def get(self, key: Key) -> dict[str, Any] | None:
        with self._open() as db:
            row = db.execute(f"SELECT * FROM checks WHERE {_WHERE}", key).fetchone()
        return self._row(row) if row else None

    def set(self, key: Key, **values: str) -> None:
        unknown = set(values) - {"note", "ignored_version", "attempted_version"}
        if unknown:
            raise ValueError(f"cannot set {', '.join(sorted(unknown))}")
        with self._open() as db:
            columns = ", ".join(f"{name}=?" for name in values)
            db.execute(f"UPDATE checks SET {columns} WHERE {_WHERE}", (*values.values(), *key))

    def forget(self, key: Key) -> None:
        with self._open() as db:
            db.execute(f"DELETE FROM checks WHERE {_WHERE}", key)

    def versions(self) -> dict[Key, str]:
        with self._open() as db:
            return {self._key(row): row["file_version"] for row in db.execute("SELECT * FROM checks").fetchall()}

    def waiting_for_timing(self) -> list[Key]:
        """Longest untouched first, so files that cannot be timed do not hold up the others."""
        return self._keys("timing_done=0 ORDER BY checked_at")

    def follow_limit(self, limit: float) -> None:
        """Timing results hold for the limit they were judged by. Another limit puts them back in the queue."""
        if self.recall("timing_limit") != limit:
            with self._open() as db:
                db.execute("UPDATE checks SET timing_done=0 WHERE timing<>''")
            self.remember("timing_limit", limit)

    def not_yet_fixed(self) -> list[Key]:
        """Bad files that were neither ignored nor tried."""
        return self._keys("status='bad' AND file_version NOT IN (attempted_version, ignored_version) ORDER BY checked_at")

    def _keys(self, where: str) -> list[Key]:
        with self._open() as db:
            return [self._key(row) for row in db.execute(f"SELECT * FROM checks WHERE {where}").fetchall()]

    def put_last(self, key: Key) -> None:
        """A check that failed counts as a turn."""
        with self._open() as db:
            db.execute(f"UPDATE checks SET checked_at=? WHERE {_WHERE}", (time.time(), *key))

    def forget_all_but(self, seen: set[Key]) -> None:
        with self._open() as db:
            gone = [key for row in db.execute("SELECT * FROM checks").fetchall() if (key := self._key(row)) not in seen]
            db.executemany(f"DELETE FROM checks WHERE {_WHERE}", gone)

    def page(self, show: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """``show`` is ``open`` (bad and unsure, not ignored) or ``ignored``."""
        where = "ignored_version=file_version" if show == "ignored" else _ACTIVE
        with self._open() as db:
            rows = db.execute(
                f"SELECT * FROM checks WHERE status<>? AND {where}"
                " ORDER BY status, checked_at DESC, title, language LIMIT ? OFFSET ?",
                (GOOD, limit, offset),
            ).fetchall()
        return [self._row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self._open() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS checked, COALESCE(SUM(status='bad' AND {_ACTIVE}),0) AS bad,"
                f" COALESCE(SUM(status='unsure' AND {_ACTIVE}),0) AS unsure,"
                " COALESCE(SUM(status<>'good' AND ignored_version=file_version),0) AS ignored,"
                " COALESCE(SUM(timing_done=0),0) AS timing_open FROM checks"
            ).fetchone()
        return dict(row)

    def remember(self, name: str, value: Any) -> None:
        with self._open() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (name, json.dumps(value)))

    def recall(self, name: str) -> Any:
        with self._open() as db:
            row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
        return json.loads(row["value"]) if row else None

    @staticmethod
    def _key(row: sqlite3.Row) -> Key:
        return Key(
            row["media_type"],
            row["media_id"],
            row["arr_instance_id"],
            row["language"],
            bool(row["hi"]),
            bool(row["forced"]),
        )

    @classmethod
    def _row(cls, row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "key": cls._key(row), "findings": json.loads(row["findings"])}
