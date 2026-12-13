"""SQLite for local use and PostgreSQL for deployed bots."""
from contextlib import closing, contextmanager
from functools import lru_cache
import sqlite3

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


@lru_cache(maxsize=1)
def pool(url):
    # One application process, serial PTB updates. Release idle connections
    # and check for dropped sessions when a sleeping database resumes.
    return ConnectionPool(
        url, min_size=0, max_size=2, max_idle=60, timeout=20,
        kwargs={"row_factory": dict_row, "connect_timeout": 10,
                "prepare_threshold": None},
        check=ConnectionPool.check_connection,
        open=True,
    )


class Postgres:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        # Our fixed queries use ? only for bind parameters, never in literals.
        return self.connection.execute(sql.replace("?", "%s"), params)


@contextmanager
def database(url, path):
    if url:
        with pool(url).connection() as conn:
            yield Postgres(conn)
    else:
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn


def initialize(conn):
    pg = isinstance(conn, Postgres)
    uid = "BIGINT" if pg else "INTEGER"
    report_id = "BIGSERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            user_id {uid} PRIMARY KEY,
            username TEXT,
            display_name TEXT,
            language TEXT,
            approved INTEGER NOT NULL DEFAULT 1,
            joined_at TEXT NOT NULL,
            gender TEXT,
            desired_gender TEXT NOT NULL DEFAULT 'any'
        )
    """)
    if pg:
        conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS gender TEXT")
        conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS desired_gender TEXT NOT NULL DEFAULT 'any'")
    else:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "gender" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN gender TEXT")
        if "desired_gender" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN desired_gender TEXT NOT NULL DEFAULT 'any'")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS reports (
            id {report_id},
            reporter_id {uid} NOT NULL,
            reported_user_id {uid},
            details TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS blocks (
            owner {uid} NOT NULL, target {uid} NOT NULL, PRIMARY KEY(owner,target)
        )
    """)
