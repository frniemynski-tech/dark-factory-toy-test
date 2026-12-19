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


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def _create_schema(conn: sqlite3.Connection) -> None:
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
            ecosystem TEXT NOT NULL,
            package TEXT NOT NULL,
            version TEXT NOT NULL,
            PRIMARY KEY (deployment_id, ecosystem, package)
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
            ecosystem TEXT NOT NULL,
            package TEXT NOT NULL,
            version TEXT NOT NULL,
            day INTEGER NOT NULL,
            requires_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (ecosystem, package, version)
        );
        CREATE TABLE IF NOT EXISTS advisories (
            advisory_id TEXT PRIMARY KEY,
            ecosystem TEXT NOT NULL,
            package TEXT NOT NULL,
            ranges_json TEXT NOT NULL,
            severity INTEGER NOT NULL,
            likelihood INTEGER NOT NULL,
            published_day INTEGER NOT NULL,
            exploited_day INTEGER,
            amended_day INTEGER,
            withdrawn_day INTEGER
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
            ecosystem TEXT NOT NULL,
            package TEXT NOT NULL,
            opened_day INTEGER NOT NULL,
            fix_by INTEGER NOT NULL,
            closed_day INTEGER,
            via_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS yanks (
            ecosystem TEXT NOT NULL,
            package TEXT NOT NULL,
            version TEXT NOT NULL,
            day INTEGER NOT NULL,
            PRIMARY KEY (ecosystem, package, version)
        );
        CREATE TABLE IF NOT EXISTS freezes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deployment_id TEXT NOT NULL,
            from_day INTEGER NOT NULL,
            until_day INTEGER NOT NULL,
            day_set INTEGER NOT NULL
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
        CREATE TABLE IF NOT EXISTS deployment_scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deployment_id TEXT NOT NULL,
            day INTEGER NOT NULL,
            packages_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deployment_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deployment_id TEXT NOT NULL,
            day INTEGER NOT NULL,
            criticality INTEGER NOT NULL,
            windows_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS acceptances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deployment_id TEXT NOT NULL,
            advisory_id TEXT NOT NULL,
            from_day INTEGER NOT NULL,
            until_day INTEGER NOT NULL,
            day_set INTEGER NOT NULL,
            acceptance_seq INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS request_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            day INTEGER NOT NULL,
            kind TEXT NOT NULL,
            path TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_releases_pkg ON releases(ecosystem, package);
        CREATE INDEX IF NOT EXISTS idx_advisories_pkg ON advisories(ecosystem, package);
        CREATE INDEX IF NOT EXISTS idx_exposures_dep_adv_closed ON exposures(deployment_id, advisory_id, closed_day);
        CREATE INDEX IF NOT EXISTS idx_exposures_adv_closed ON exposures(advisory_id, closed_day);
        CREATE INDEX IF NOT EXISTS idx_exposures_dep_eco_pkg ON exposures(deployment_id, ecosystem, package, closed_day);
        CREATE INDEX IF NOT EXISTS idx_deployments_team ON deployments(team_id);
        CREATE INDEX IF NOT EXISTS idx_freezes_dep ON freezes(deployment_id, from_day, until_day);
        CREATE INDEX IF NOT EXISTS idx_yanks_pkg ON yanks(ecosystem, package);
        CREATE INDEX IF NOT EXISTS idx_dep_scans_dep_day ON deployment_scans(deployment_id, day, id);
        CREATE INDEX IF NOT EXISTS idx_dep_changes_dep_day ON deployment_changes(deployment_id, day, id);
        CREATE INDEX IF NOT EXISTS idx_acceptances_dep_adv ON acceptances(deployment_id, advisory_id, from_day, until_day);
        CREATE INDEX IF NOT EXISTS idx_request_events_day_seq ON request_events(day, seq);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_exposures_open_unique
            ON exposures(deployment_id, advisory_id) WHERE closed_day IS NULL;
        """
    )


def _migrate_stage1(conn: sqlite3.Connection) -> None:
    # stage1 releases had (package,version,day) no ecosystem
    if _table_exists(conn, "releases") and not _has_column(conn, "releases", "ecosystem"):
        conn.execute("ALTER TABLE releases RENAME TO releases_v1")
        conn.execute("ALTER TABLE deployment_packages RENAME TO deployment_packages_v1")
        conn.execute("ALTER TABLE advisories RENAME TO advisories_v1")
        conn.execute("ALTER TABLE exposures RENAME TO exposures_v1")
        conn.execute("ALTER TABLE plans RENAME TO plans_v1")
        _create_schema(conn)
        conn.execute("INSERT INTO releases(ecosystem,package,version,day) SELECT 'plain',package,version,day FROM releases_v1")
        conn.execute("INSERT INTO deployment_packages(deployment_id,ecosystem,package,version) SELECT deployment_id,'plain',package,version FROM deployment_packages_v1")
        conn.execute("INSERT INTO advisories(advisory_id,ecosystem,package,ranges_json,severity,likelihood,published_day,exploited_day) SELECT advisory_id,'plain',package,ranges_json,severity,likelihood,published_day,exploited_day FROM advisories_v1")
        conn.execute("INSERT INTO exposures(id,deployment_id,advisory_id,ecosystem,package,opened_day,fix_by,closed_day) SELECT id,deployment_id,advisory_id,'plain',package,opened_day,fix_by,closed_day FROM exposures_v1")
        for row in conn.execute("SELECT day, slots, upgrades_json FROM plans_v1").fetchall():
            ups = json.loads(row["upgrades_json"])
            new_ups = []
            for u in ups:
                nu = {"deployment_id": u["deployment_id"], "ecosystem": u.get("ecosystem", "plain"), "package": u["package"], "version": u["version"]}
                new_ups.append(nu)
            conn.execute("INSERT OR REPLACE INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (row["day"], row["slots"], json.dumps(new_ups, separators=(",", ":"), ensure_ascii=False)))
        conn.execute("DROP TABLE releases_v1")
        conn.execute("DROP TABLE deployment_packages_v1")
        conn.execute("DROP TABLE advisories_v1")
        conn.execute("DROP TABLE exposures_v1")
        conn.execute("DROP TABLE plans_v1")


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if _table_exists(conn, table) and not _has_column(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db() -> None:
    conn = _connect()
    try:
        # executescript issues implicit commits; do schema setup outside explicit tx
        _create_schema(conn)
        _migrate_stage1(conn)
        # stage-2 -> stage-3 migrations
        _ensure_column(conn, "releases", "requires_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "exposures", "via_json", "TEXT NOT NULL DEFAULT '[]'")
        # stage-3 -> stage-4 migrations
        _ensure_column(conn, "advisories", "amended_day", "INTEGER")
        _ensure_column(conn, "advisories", "withdrawn_day", "INTEGER")
        _ensure_column(conn, "advisories", "created_seq", "INTEGER")
        _ensure_column(conn, "deployment_scans", "acceptance_seq", "INTEGER")
        _ensure_column(conn, "deployment_changes", "acceptance_seq", "INTEGER")
        _ensure_column(conn, "releases", "acceptance_seq", "INTEGER")
        _ensure_column(conn, "yanks", "acceptance_seq", "INTEGER")
        _ensure_column(conn, "freezes", "acceptance_seq", "INTEGER")
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='max_day'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('max_day', '0')")
            floor = conn.execute("SELECT value FROM meta WHERE key='as_of_floor'").fetchone()
            if floor is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('as_of_floor', '0')")
            import_floor = conn.execute("SELECT value FROM meta WHERE key='import_floor_day'").fetchone()
            if import_floor is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('import_floor_day', '0')")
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


def get_as_of_floor(conn: sqlite3.Connection | None = None) -> int:
    if conn is not None:
        row = conn.execute("SELECT value FROM meta WHERE key='as_of_floor'").fetchone()
        return int(row["value"]) if row else 0
    c = _connect()
    try:
        row = c.execute("SELECT value FROM meta WHERE key='as_of_floor'").fetchone()
        return int(row["value"]) if row else 0
    finally:
        c.close()


def set_as_of_floor(conn: sqlite3.Connection, day: int) -> None:
    cur = get_as_of_floor(conn)
    if day > cur:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('as_of_floor', ?)", (str(day),))


def get_import_floor_day(conn: sqlite3.Connection | None = None) -> int:
    if conn is not None:
        row = conn.execute("SELECT value FROM meta WHERE key='import_floor_day'").fetchone()
        return int(row["value"]) if row else 0
    c = _connect()
    try:
        row = c.execute("SELECT value FROM meta WHERE key='import_floor_day'").fetchone()
        return int(row["value"]) if row else 0
    finally:
        c.close()


def set_import_floor_day(conn: sqlite3.Connection, day: int) -> None:
    cur = get_import_floor_day(conn)
    if day > cur:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('import_floor_day', ?)", (str(day),))


def jdump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def jload(s: str) -> Any:
    return json.loads(s)
