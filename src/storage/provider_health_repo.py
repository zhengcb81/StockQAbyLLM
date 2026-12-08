"""Own the native provider health database, schema and locked updates."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from src.config.settings import SQLITE_READ_TIMEOUT_SECONDS

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ProbeLease:
    token: str
    until: float


@dataclass(frozen=True)
class GroupCooldown:
    next_probe_at: float
    reset_at_source: str
    probe: ProbeLease | None


@dataclass(frozen=True)
class RouteCooldown:
    cooldown_until: float
    reset_at_source: str


def _stored_time(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"invalid quick-scan health {label}")
    return float(value)


class ProviderHealthRepository:
    """Own bootstrap and guarantee that each running operation uses an existing ledger."""

    _GROUP_SCHEMA = """CREATE TABLE group_health (
        group_id TEXT PRIMARY KEY,
        state TEXT NOT NULL CHECK (state IN ('open', 'half_open')),
        observed_at REAL NOT NULL CHECK (observed_at > 0),
        next_probe_at REAL NOT NULL CHECK (next_probe_at > observed_at),
        reset_at REAL,
        reset_at_source TEXT NOT NULL CHECK (reset_at_source IN ('retry_after', 'unknown')),
        probe_token TEXT,
        probe_until REAL,
        CHECK ((reset_at_source = 'unknown' AND reset_at IS NULL)
            OR (reset_at_source = 'retry_after' AND reset_at IS NOT NULL)),
        CHECK ((state = 'open' AND probe_token IS NULL AND probe_until IS NULL)
            OR (state = 'half_open' AND probe_token IS NOT NULL AND probe_until > observed_at))
    )"""
    _ROUTE_SCHEMA = """CREATE TABLE route_health (
        route_id TEXT PRIMARY KEY,
        observed_at REAL NOT NULL CHECK (observed_at > 0),
        cooldown_until REAL NOT NULL CHECK (cooldown_until > observed_at),
        reset_at_source TEXT NOT NULL CHECK (reset_at_source IN ('retry_after', 'unknown'))
    )"""

    def __init__(self, path: Path) -> None:
        self.__path = path.absolute()
        self.__path.parent.mkdir(parents=True, exist_ok=True)
        with self.__writer(create=True) as connection:
            self.__initialize(connection)

    @contextmanager
    def __writer(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        target = str(self.__path) if create else self.__path.as_uri() + "?mode=rw"
        with closing(
            sqlite3.connect(target, uri=not create, timeout=SQLITE_READ_TIMEOUT_SECONDS)
        ) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                yield connection

    @contextmanager
    def change_health(self) -> Iterator[_ProviderHealthWrite]:
        with self.__writer() as connection:
            yield _ProviderHealthWrite(connection)

    @classmethod
    def __initialize(cls, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            existing = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if existing:
                raise ValueError("quick-scan health database has an unknown schema")
            connection.execute(cls._GROUP_SCHEMA)
            connection.execute(cls._ROUTE_SCHEMA)
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise ValueError("unsupported quick-scan health database version")
        actual_tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if actual_tables != {"group_health", "route_health"}:
            raise ValueError("quick-scan health database contains unknown tables")
        for name, expected in (
            ("group_health", cls._GROUP_SCHEMA),
            ("route_health", cls._ROUTE_SCHEMA),
        ):
            actual = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            if actual is None or " ".join(actual[0].split()) != " ".join(expected.split()):
                raise ValueError("quick-scan health database schema mismatch")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("quick-scan health database integrity check failed")


class _ProviderHealthWrite:
    """Expose only provider-health operations for one locked transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.__connection = connection

    def group(self, group_id: str) -> GroupCooldown | None:
        row = self.__connection.execute(
            "SELECT * FROM group_health WHERE group_id=?", (group_id,)
        ).fetchone()
        if row is None:
            return None
        observed = _stored_time(row["observed_at"], "observed_at")
        next_probe = _stored_time(row["next_probe_at"], "next_probe_at")
        if next_probe <= observed:
            raise ValueError("invalid quick-scan health next_probe_at")
        source = row["reset_at_source"]
        reset = row["reset_at"]
        if source not in {"retry_after", "unknown"} or (source == "retry_after") != (
            reset is not None
        ):
            raise ValueError("invalid quick-scan health reset source")
        if reset is not None and _stored_time(reset, "reset_at") <= observed:
            raise ValueError("invalid quick-scan health reset_at")

        state = row["state"]
        token = row["probe_token"]
        until = row["probe_until"]
        probe = None
        if state == "half_open":
            if not token or _stored_time(until, "probe_until") <= observed:
                raise ValueError("invalid quick-scan health probe lease")
            probe = ProbeLease(token=token, until=until)
        elif state != "open" or token is not None or until is not None:
            raise ValueError("invalid quick-scan health probe state")
        return GroupCooldown(next_probe, source, probe)

    def route(self, route_id: str) -> RouteCooldown | None:
        row = self.__connection.execute(
            "SELECT observed_at,cooldown_until,reset_at_source FROM route_health WHERE route_id=?",
            (route_id,),
        ).fetchone()
        if row is None:
            return None
        observed = _stored_time(row["observed_at"], "route observed_at")
        until = _stored_time(row["cooldown_until"], "route cooldown_until")
        source = row["reset_at_source"]
        if until <= observed or source not in {"retry_after", "unknown"}:
            raise ValueError("invalid quick-scan health route cooldown")
        return RouteCooldown(until, source)

    def open_group(self, group_id: str, *, observed: float, until: float, source: str) -> None:
        reset_at = until if source == "retry_after" else None
        self.__connection.execute(
            "INSERT INTO group_health (group_id,state,observed_at,next_probe_at,reset_at,"
            "reset_at_source,probe_token,probe_until) VALUES (?, 'open', ?, ?, ?, ?, NULL, NULL) "
            "ON CONFLICT(group_id) DO UPDATE SET state='open', observed_at=excluded.observed_at, "
            "next_probe_at=excluded.next_probe_at, reset_at=excluded.reset_at, "
            "reset_at_source=excluded.reset_at_source, probe_token=NULL, probe_until=NULL",
            (group_id, observed, until, reset_at, source),
        )

    def cool_route(self, route_id: str, *, observed: float, until: float, source: str) -> None:
        self.__connection.execute(
            "INSERT INTO route_health (route_id,observed_at,cooldown_until,reset_at_source) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(route_id) DO UPDATE SET observed_at=excluded.observed_at, "
            "cooldown_until=excluded.cooldown_until, reset_at_source=excluded.reset_at_source",
            (route_id, observed, until, source),
        )

    def start_probe(self, group_id: str, *, token: str, until: float) -> None:
        self.__connection.execute(
            "UPDATE group_health SET state='half_open', probe_token=?, probe_until=? WHERE group_id=?",
            (token, until, group_id),
        )

    def clear_probe(self, group_id: str, *, token: str) -> None:
        self.__connection.execute(
            "DELETE FROM group_health WHERE group_id=? AND state='half_open' AND probe_token=?",
            (group_id, token),
        )

    def defer_probe(self, group_id: str, *, token: str, observed: float, until: float) -> None:
        self.__connection.execute(
            "UPDATE group_health SET state='open', observed_at=?, next_probe_at=?, reset_at=NULL, "
            "reset_at_source='unknown', probe_token=NULL, probe_until=NULL "
            "WHERE group_id=? AND state='half_open' AND probe_token=?",
            (observed, until, group_id, token),
        )
