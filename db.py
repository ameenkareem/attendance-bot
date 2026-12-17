"""SQLite database shared by the bot and the dashboard."""
import sqlite3

from config import DB_PATH, PHOTO_DIR, UPLOAD_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS employees (          -- Telegram accounts
    user_id    INTEGER PRIMARY KEY,             -- Telegram user id
    full_name  TEXT NOT NULL,
    username   TEXT,
    status     TEXT NOT NULL DEFAULT 'pending', -- pending | approved | blocked
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shifts (             -- actual check-in / check-out
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES employees(user_id),
    in_time        TEXT NOT NULL,               -- UTC ISO-8601
    in_lat         REAL, in_lon REAL, in_accuracy REAL,
    in_distance_m  REAL, in_outside INTEGER DEFAULT 0,
    in_photo       TEXT, in_photo_id TEXT,
    out_time       TEXT,
    out_lat        REAL, out_lon REAL, out_accuracy REAL,
    out_distance_m REAL, out_outside INTEGER DEFAULT 0,
    out_photo      TEXT, out_photo_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_shifts_user ON shifts(user_id, in_time);
CREATE INDEX IF NOT EXISTS idx_shifts_time ON shifts(in_time);

CREATE TABLE IF NOT EXISTS staff (              -- people on the rota
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    name_key    TEXT NOT NULL UNIQUE,           -- lower-case name, for matching
    telegram_id INTEGER UNIQUE,                 -- linked Telegram account
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rota_rows (          -- who is on each month's sheet
    month       TEXT NOT NULL,                  -- YYYY-MM
    staff_id    INTEGER NOT NULL REFERENCES staff(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    code        TEXT,                           -- the "ID" column
    designation TEXT,
    location    TEXT,
    PRIMARY KEY (month, staff_id)
);
CREATE TABLE IF NOT EXISTS rota_cells (         -- one cell per person per day
    staff_id INTEGER NOT NULL REFERENCES staff(id) ON DELETE CASCADE,
    day      TEXT NOT NULL,                     -- YYYY-MM-DD
    value    TEXT NOT NULL,                     -- "09:00 - 17:00", "Off", "-", "Leave", ...
    PRIMARY KEY (staff_id, day)
);
"""

# Columns added after the first version: added to old databases on start.
MIGRATIONS = {
    "shifts": {
        "sched_day": "TEXT",       # rota day this check-in belongs to
        "sched_value": "TEXT",     # what the rota said, e.g. "09:00 - 17:00"
        "late_min": "INTEGER",
        "early_min": "INTEGER",
    },
}


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")  # bot and dashboard share the file
        conn.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
