"""Apply airlock/migrations/*.sql in name order, each once, each in its own transaction.

    uv run python -m airlock.migrate

Migrations are append-only: once a file is on main it never changes, and a schema change is a new file. Each
file's SHA-256 is recorded when it is applied, and every run first checks that no applied file has changed.
"""

import hashlib
from pathlib import Path

import psycopg

from airlock.db import database_url

MIGRATIONS = Path(__file__).parent / "migrations"

# The runner's own table. A database built by main's first runner has it without the checksum column.
BOOKKEEPING = """
    CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
    ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum text;
"""


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def recorded(conn: psycopg.Connection) -> dict[str, str | None]:
    """{name: checksum} for each file applied, the checksum None if it was recorded before checksums were kept.
    Changes nothing, whether schema_migrations is missing or has no checksum column yet."""
    if conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None:
        return {}
    rows = conn.execute("SELECT to_jsonb(m) FROM schema_migrations m").fetchall()  # with or without a checksum column
    return {row["name"]: row.get("checksum") for (row,) in rows}


def migrate(url: str | None = None) -> list[str]:
    """Apply every migration not yet recorded in schema_migrations. Returns the names applied.

    Raises RuntimeError, before applying anything, if a file applied earlier has changed since.
    """
    applied = []
    paths = sorted(MIGRATIONS.glob("*.sql"))
    with psycopg.connect(url or database_url(), autocommit=True) as conn:
        done = recorded(conn)
        for path in paths:
            if done.get(path.name) not in (None, checksum(path)):
                raise RuntimeError(
                    f"migration {path.name} has changed since it was applied (sha256 {done[path.name]} then,"
                    f" {checksum(path)} now). Migrations are append-only: restore the file, and put the change in a"
                    " new migration."
                )
        # Recorded before checksums were. The only such file is main's 0001, unchanged since, so the file as it is
        # now is taken as what was applied, and compared from here on.
        unchecked = {path.name: checksum(path) for path in paths if path.name in done and done[path.name] is None}
        for path in paths:
            if path.name in done:
                continue
            # The file, its bookkeeping row and any change to the bookkeeping itself (the table, its checksum
            # column, the checksums above) commit together, or none does: a run that fails leaves the database as
            # the last file that succeeded left it (U6).
            with conn.transaction():
                conn.execute(BOOKKEEPING)
                for name, value in unchecked.items():
                    conn.execute("UPDATE schema_migrations SET checksum = %s WHERE name = %s AND checksum IS NULL",
                                 (value, name))
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)",
                             (path.name, checksum(path)))
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    names = migrate()
    print("applied: " + ", ".join(names) if names else "up to date")
