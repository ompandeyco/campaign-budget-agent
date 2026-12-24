"""Read-only SQLite access helpers with as_of leakage filtering."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DATASET_DIR = Path(__file__).resolve().parents[2] / "dataset"


def get_dataset_dir(dataset_dir: Path | str | None = None) -> Path:
    """Resolve the dataset directory path."""
    if dataset_dir is None:
        return DEFAULT_DATASET_DIR
    return Path(dataset_dir)


@contextmanager
def open_readonly_db(db_name: str, dataset_dir: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a SQLite database in strict read-only mode with dict-like Row factory."""
    db_path = get_dataset_dir(dataset_dir) / db_name
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def query_all(
    db_name: str,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Execute a read-only SELECT query and return rows as plain dicts."""
    with open_readonly_db(db_name, dataset_dir=dataset_dir) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def query_one(
    db_name: str,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
    dataset_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Execute a read-only SELECT query and return a single row as a dict or None."""
    with open_readonly_db(db_name, dataset_dir=dataset_dir) as conn:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


def is_reported_by(reported_on: str | None, as_of: str) -> bool:
    """Return True if a record has a non-null reported_on <= as_of."""
    return bool(reported_on) and reported_on <= as_of


def is_settled_by(settles_on: str | None, as_of: str) -> bool:
    """Return True if settles_on is empty/None or settles_on <= as_of."""
    return not settles_on or settles_on <= as_of
