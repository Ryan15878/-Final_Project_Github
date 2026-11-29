import secrets
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY,
    spreadsheet TEXT NOT NULL,
    worksheet INTEGER NOT NULL,
    title TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('waiting', 'live', 'ended'))
);
CREATE TABLE IF NOT EXISTS question (
    activity INTEGER NOT NULL REFERENCES activity,
    number INTEGER NOT NULL,
    row_index INTEGER NOT NULL,
    column_index INTEGER NOT NULL,
    marker TEXT NOT NULL,
    PRIMARY KEY (activity, number)
);
CREATE TABLE IF NOT EXISTS team (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS submission (
    id INTEGER PRIMARY KEY,
    activity INTEGER NOT NULL,
    number INTEGER NOT NULL,
    team INTEGER NOT NULL REFERENCES team,
    answer TEXT NOT NULL,
    UNIQUE (activity, number, team),
    FOREIGN KEY (activity, number) REFERENCES question(activity, number)
);
"""


def activity_code(connection):
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if not connection.execute("SELECT 1 FROM activity WHERE code = ?", (code,)).fetchone():
            return code


def migrate(path, *, uri=False):
    with database(path, write=True, uri=uri) as connection:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(activity)")}
        if "code" not in columns:
            connection.execute("ALTER TABLE activity ADD COLUMN code TEXT")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS activity_code ON activity(code)")
        for row in connection.execute("SELECT id FROM activity WHERE code IS NULL").fetchall():
            connection.execute("UPDATE activity SET code = ? WHERE id = ?", (activity_code(connection), row["id"]))
        connection.execute("""
            CREATE TABLE IF NOT EXISTS activity_team (
                activity INTEGER NOT NULL REFERENCES activity,
                team INTEGER NOT NULL REFERENCES team,
                PRIMARY KEY(activity, team)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS member (
                id TEXT PRIMARY KEY, activity INTEGER NOT NULL, team INTEGER NOT NULL,
                nickname TEXT NOT NULL, seen REAL,
                FOREIGN KEY(activity, team) REFERENCES activity_team(activity, team)
            )
        """)
        for table, column in (("question", "fills"), ("submission", "answers"),
                              ("submission", "nickname"), ("activity", "started")):
            names = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if column not in names:
                definition = "INTEGER NOT NULL DEFAULT 0" if column == "started" else "TEXT"
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS first_submission
            ON submission(activity, number) WHERE answers IS NOT NULL
        """)
        connection.execute("""
            INSERT OR IGNORE INTO activity_team
            SELECT activity, team FROM submission
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS submission_receipt (
                activity INTEGER NOT NULL,
                team INTEGER NOT NULL,
                number INTEGER NOT NULL,
                PRIMARY KEY(activity, team, number),
                FOREIGN KEY(activity, team) REFERENCES activity_team(activity, team),
                FOREIGN KEY(activity, number) REFERENCES question(activity, number)
            )
        """)
        connection.execute("""
            INSERT OR IGNORE INTO submission_receipt(activity, team, number)
            SELECT activity, team, number FROM submission
        """)


@contextmanager
def database(path, *, write=False, uri=False):
    connection = sqlite3.connect(path, timeout=10, uri=uri)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield connection
        connection.commit()
    finally:
        connection.close()
