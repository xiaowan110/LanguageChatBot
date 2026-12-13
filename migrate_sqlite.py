"""Import a trusted, offline SQLite snapshot into an unused PostgreSQL database."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from dotenv import load_dotenv
from storage import database, initialize

TABLES = {
    "users": "user_id username display_name language approved joined_at gender desired_gender",
    "reports": "id reporter_id reported_user_id details created_at status",
    "blocks": "owner target",
}


def migrate(path, url):
    if not url:
        raise ValueError("DATABASE_URL is required")
    source = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True)) as src, database(url, None) as dst:
        src.row_factory = sqlite3.Row
        src.execute("BEGIN")
        tables = {r["name"] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables:
            raise ValueError("Missing users table")
        initialize(dst)
        dst.execute("LOCK TABLE users, reports, blocks IN ACCESS EXCLUSIVE MODE NOWAIT")
        for table in TABLES:
            if dst.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError("Destination already has records")
        counts = {}
        for table, columns in TABLES.items():
            if table not in tables:
                continue
            names = columns.split()
            sql = f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})"
            counts[table] = 0
            for row in src.execute(f"SELECT * FROM {table}"):
                data = {"gender": None, "desired_gender": "any", **dict(row)}
                dst.execute(sql, tuple(data[k] for k in names))
                counts[table] += 1
            if counts[table] != dst.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]:
                raise RuntimeError("Row count mismatch")
        if counts.get("reports"):
            dst.execute("SELECT setval(pg_get_serial_sequence('reports','id'), MAX(id)) FROM reports")
    return counts


if __name__ == "__main__":
    load_dotenv()
    try:
        print(migrate(os.environ["DB_PATH"], os.environ["DATABASE_URL"]))
    except Exception as exc:
        raise SystemExit(f"导入失败 ({type(exc).__name__})。检查 DB_PATH、DATABASE_URL 和目标库是否为空。") from None
