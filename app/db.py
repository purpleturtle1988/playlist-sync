"""SQLite-Speicher. Eine Datei unter DATA_DIR, eine Verbindung pro Aufruf."""

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

DATA_DIR = os.getenv("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "playlist-sync.db")

_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    spotify_url TEXT NOT NULL,
    yt_playlist_id TEXT,
    mode TEXT NOT NULL DEFAULT 'mirror',      -- mirror = 1:1, append = nur hinzufuegen
    enabled INTEGER NOT NULL DEFAULT 1,
    local_folder TEXT,                         -- Ordnername unter /music fuer die Datei-Anzeige
    last_count INTEGER,
    last_sync REAL,
    last_status TEXT
);

-- Ein Spotify-Titel pro Playlist. Die gespeicherte Zuordnung (video_id, yt_item_id)
-- ist die Wahrheit. Namen werden danach nie mehr verglichen.
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    spotify_id TEXT NOT NULL,
    name TEXT NOT NULL,
    artists TEXT NOT NULL,                     -- JSON-Liste
    duration INTEGER,
    position INTEGER,
    on_spotify INTEGER NOT NULL DEFAULT 1,
    missing_runs INTEGER NOT NULL DEFAULT 0,   -- wie viele Laeufe in Folge nicht mehr auf Spotify
    video_id TEXT,
    yt_item_id TEXT,
    yt_title TEXT,
    source TEXT,                               -- suche | uebernommen | hand
    state TEXT NOT NULL DEFAULT 'neu',         -- neu | ok | nicht_gefunden | wartet | entfernt | fehler
    note TEXT,
    local_file TEXT,
    first_seen REAL,
    updated REAL,
    UNIQUE (playlist_id, spotify_id)
);

-- Eintraege der YouTube-Playlist, die keinem Spotify-Titel gehoeren.
CREATE TABLE IF NOT EXISTS extras (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    yt_item_id TEXT NOT NULL,
    video_id TEXT,
    title TEXT,
    channel TEXT,
    PRIMARY KEY (playlist_id, yt_item_id)
);

CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    playlist_id INTEGER,
    level TEXT NOT NULL,
    msg TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    return con


@contextmanager
def tx():
    """Schreibende Transaktion, serialisiert ueber einen Prozess-Lock."""
    with _write_lock:
        con = connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def query(sql, args=()):
    con = connect()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def init():
    with tx() as con:
        con.executescript(SCHEMA)


def get_setting(key, default=None):
    row = one("SELECT value FROM settings WHERE key = ?", (key,))
    if not row or row["value"] is None:
        return default
    return json.loads(row["value"])


def set_setting(key, value):
    with tx() as con:
        con.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )


def add_log(level, msg, playlist_id=None):
    with tx() as con:
        con.execute(
            "INSERT INTO log(ts, playlist_id, level, msg) VALUES(?, ?, ?, ?)",
            (time.time(), playlist_id, level, msg),
        )
        con.execute("DELETE FROM log WHERE id < (SELECT MAX(id) - 5000 FROM log)")
