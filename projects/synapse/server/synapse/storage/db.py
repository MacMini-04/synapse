"""SQLite connection helper with the sqlite-vec extension loaded."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlite_vec

from .schema import migrate


def connect(
    db_path: str | Path,
    dimension: int = 384,
    run_migrations: bool = True,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open a SQLite connection with sqlite-vec loaded; run migrations by default."""
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    if run_migrations:
        migrate(conn, dimension=dimension)
    return conn


def connect_memory(dimension: int = 384) -> sqlite3.Connection:
    return connect(":memory:", dimension=dimension)
