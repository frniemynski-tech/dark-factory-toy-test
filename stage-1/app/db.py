import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

DB_PATH = os.environ.get("DB_PATH", "/data/exposure.db")


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def tx(immediate: bool = True) -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def init_db() -> None:
    conn = _connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teams (
                team_id TEXT PRIMARY KEY,
                token TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS deployments (
                deployment_id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                criticality INTEGER NOT NULL,
                windows_json TEXT NOT NULL,
                last_scan_day INTEGER
            );
            CREATE TABLE IF NOT EXISTS deployment_packages (
                deployment_id TEXT NOT NULL,
                package TEXT NOT NULL,
                version TEXT NOT NULL,
                PRIMARY KEY (deployment_id, package)
            );
            CREATE TABLE IF NOT EXISTS tokens (
                token TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                team_id TEXT,
                caller_scope TEXT NOT NULL,
                active INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS token_history (
                token TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS releases (
                package TEXT NOT NULL,
                version TEXT NOT NULL,
                day INTEGER NOT NULL,
                PRIMARY KEY (package, version)
            );
            CREATE TABLE IF NOT EXISTS advisories (
                advisory_id TEXT PRIMARY KEY,
                package TEXT NOT NULL,
                ranges_json TEXT NOT NULL,
                severity INTEGER NOT NULL,
                likelihood INTEGER NOT NULL,
                published_day INTEGER NOT NULL,
                exploited_day INTEGER
            );
            CREATE TABLE IF NOT EXISTS plans (
                day INTEGER PRIMARY KEY,
                slots INTEGER NOT NULL,
                upgrades_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS exposures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deployment_id TEXT NOT NULL,
                advisory_id TEXT NOT NULL,
                package TEXT NOT NULL,
                opened_day INTEGER NOT NULL,
                fix_by INTEGER NOT NULL,
                closed_day INTEGER
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                caller_scope TEXT NOT NULL,
                idem_key TEXT NOT NULL,
                path TEXT NOT NULL,
                body_hash TEXT NOT NULL,
                status INTEGER NOT NULL,
                response_json TEXT NOT NULL,
                PRIMARY KEY (caller_scope, idem_key)
            );
            CREATE INDEX IF NOT EXISTS idx_releases_pkg_ver ON releases(package, version);
            CREATE INDEX IF NOT EXISTS idx_advisories_pkg ON advisories(package);
            CREATE INDEX IF NOT EXISTS idx_exposures_dep_adv_closed ON exposures(deployment_id, advisory_id, closed_day);
            CREATE INDEX IF NOT EXISTS idx_exposures_adv_closed ON exposures(advisory_id, closed_day);
            CREATE INDEX IF NOT EXISTS idx_deployments_team ON deployments(team_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_exposures_open_unique
                ON exposures(deployment_id, advisory_id) WHERE closed_day IS NULL;
            """
        )
        row = conn.execute("SELECT value FROM meta WHERE key='max_day'").fetchone()
        if row is None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT INTO meta(key, value) VALUES('max_day', '0')")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()


def get_max_day(conn: sqlite3.Connection | None = None) -> int:
    if conn is not None:
        row = conn.execute("SELECT value FROM meta WHERE key='max_day'").fetchone()
        return int(row["value"]) if row else 0
    c = _connect()
    try:
        row = c.execute("SELECT value FROM meta WHERE key='max_day'").fetchone()
        return int(row["value"]) if row else 0
    finally:
        c.close()


def set_max_day(conn: sqlite3.Connection, day: int) -> None:
    cur = get_max_day(conn)
    if day > cur:
        conn.execute("UPDATE meta SET value=? WHERE key='max_day'", (str(day),))


def jdump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def jload(s: str) -> Any:
    return json.loads(s)
