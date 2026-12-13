"""
File: server.py
Description: Flask + Socket.IO app serving tennis match data with background XML scraping and overlays.
Author: Nathan Silveston
Contact: nathan@nkpa.co.uk | +44 7515 018048
Copyright (c) 2025 Nathan Silveston. All rights reserved.
"""
# Must run before any other stdlib/network imports so sockets, threading, etc.
# cooperate with the gevent hub used by async_mode='gevent' below.
from gevent import monkey
monkey.patch_all()

import xml.etree.ElementTree as ET
import sqlite3
import os
import hashlib
import hmac
import secrets
from functools import wraps
from urllib.parse import urlparse
import requests
import time
import json
import re
import difflib
import functools
import itertools
from datetime import datetime, timedelta
from threading import Thread, Lock, Event
from flask import (
    Flask, jsonify, request, render_template, make_response,
    session, redirect, url_for
)
import schedule


from flask_socketio import SocketIO, emit, join_room

import manual_scoring
import officials

# --- Configuration ---
XML_BASE_URL = "https://scores.tennisticker.de/scoreboard/livescores.aspx?"
DB_NAME = os.getenv("SQLITE_DB_PATH", "casparcg_match_cache.db")

SCRAPE_INTERVAL_DEFAULT = int(os.getenv("SCRAPE_INTERVAL", "5"))   # until the feed suggests one
SCRAPE_INTERVAL = SCRAPE_INTERVAL_DEFAULT   # seconds between feed fetches (in effect now)
# Interval set on /admin (saved in the DB); None = follow the feed's own <refresh> suggestion.
SCRAPE_INTERVAL_OVERRIDE = None
SCRAPE_INTERVAL_MIN, SCRAPE_INTERVAL_MAX = 1, 3600
FEED_SUGGESTED_INTERVAL = None   # last <refresh> value the feed sent, shown on /admin
FEED_SUGGESTED_AT = None         # when the feed last sent it (unix time)
CURRENT_TOURNAMENT_ID = os.getenv("TOURNAMENT_ID", '13')
# A feed can carry matches from several tournaments; each match has its own <tournid>.
# When non-empty, only matches with these tournids are shown anywhere (set on /config).
MATCH_TOURNID_FILTER = [t.strip() for t in os.getenv("MATCH_TOURNID_FILTER", "").split(",") if t.strip()]
# Minutes a finished match's result stays as its court's vMix / overlay match (0 = move on at once).
# The next match going live, or "next match" for the court, ends the hold early.
RESULT_HOLD_MINUTES = int(os.getenv("RESULT_HOLD_MINUTES", "5"))
released_results = set()   # match ids whose result hold was ended early
ENABLE_SCRAPER = os.getenv("ENABLE_SCRAPER", "true").strip().lower() in ("1", "true", "yes", "on")
# Admin switch (/admin, saved in the DB): when False the app stops calling TennisTicker
# (the scoreboard feed and the per-match stats) and serves the last data it has.
FEED_POLLING_ENABLED = True
FEED_POLLING_CHANGED_AT = None   # unix time of the last pause/resume, for the admin page
SERVER_PORT = int(os.getenv("PORT", "5000"))

# TennisTicker feed credentials (runtime-changeable via /admin, persisted in DB)
TT_USERID = os.getenv("TT_USERID") or "33925432PS2018"
TT_CONTRACT = os.getenv("TT_CONTRACT") or "SBPSID"

# Admin login. If ADMIN_PASSWORD is unset the admin page is disabled.
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

MAX_SETS = 11
MAX_STREAM_SLOTS = 4
DEFAULT_STREAM_COUNT = 2
DEFAULT_STREAM_LAYOUT = "side-by-side"
ALLOWED_STREAM_LAYOUTS = {"single", "side-by-side", "grid-2x2"}
DEFAULT_STREAM_COURTS = ["5", "6", "7", "8"]
DEFAULT_STREAM_URLS = ["", "", "", ""]
BUG_LOGO_UPLOAD_DIR = os.path.join("static", "uploads", "caspar_bug")
BUG_LOGO_SETTING_KEY = "caspar_bug_logo"
# --- End Configuration ---

app = Flask(__name__)
# Session config for the admin login. Provide SECRET_KEY in the environment so
# logins survive restarts; otherwise a random key is generated per boot.
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on"),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
# Allow all origins for SocketIO for easy testing
# Verbose Socket.IO packet logging (very noisy with many overlay boxes; off by default)
SOCKETIO_DEBUG = os.getenv("SOCKETIO_DEBUG", "false").strip().lower() in ("1", "true", "yes", "on")

socketio = SocketIO(
    app,
    cors_allowed_origins="*",

    async_mode='gevent',
    logger=SOCKETIO_DEBUG,
    engineio_logger=SOCKETIO_DEBUG,
    manage_session=False
)
manager = None
state_lock = Lock()
scraper_wake = Event()   # set to cut the scraper's sleep short (e.g. polling resumed on /admin)


# ====================================================================
# Database lock
# ====================================================================
class DbLock:
    """
    The lock around every use of the shared DB connection, which also keeps a Postgres
    connection healthy:
      - on entry, reconnects if the connection was lost (e.g. the Postgres container
        restarted), instead of failing every request until the app is restarted;
      - on exit, ends any transaction left open: rolls back a failed one (otherwise every
        later query fails with "current transaction is aborted") and commits one left
        open by a read (otherwise the connection sits "idle in transaction").
    Write paths still commit/roll back themselves; this only cleans up what they leave.
    SQLite connections are left alone.
    """
    _INTRANS, _INERROR = 2, 3   # psycopg2 / psycopg transaction_status values

    def __init__(self, manager):
        self._lock = Lock()
        self._manager = manager

    def __enter__(self):
        self._lock.acquire()
        try:
            self._manager._ensure_connected()
        except Exception as e:
            print(f"Database reconnect failed: {e}")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._manager._end_open_transaction()
        finally:
            self._lock.release()
        return False

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()


# ====================================================================
# XMLCacheManager Class
# ====================================================================
class XMLCacheManager:
    """Manages fetching XML data and caching it in a database (SQLite or Postgres)."""
    def __init__(self, db_name):
        self.conn = self._connect(db_name)
        self.param_style = 'sqlite' if isinstance(self.conn, sqlite3.Connection) else 'postgres'
        # Serializes all cursor/commit calls: self.conn is shared between the
        # background scraper thread and Flask request handlers. DbLock also keeps a
        # Postgres connection healthy (reconnect, no stuck transactions).
        self.db_lock = DbLock(self)
        self._latest_cache = None  # cached result of _load_all_matches(), cleared on any write
        self.create_tables()
        # Commentator manual scoring: {matchid: state}; active entries override the feed score
        self.manual_scores = self.load_manual_scores()
        self.player_aliases = self.load_player_aliases()
        # When the feed last changed each match's score (in memory; drives feed-vs-manual freshness)
        self.feed_score_ts = {}

    def _connect(self, db_name):
        db_url = os.getenv("DATABASE_URL", "")
        if db_url:
            try:
                return self._connect_postgres(db_url)
            except Exception as e:
                print(f"Failed to connect to Postgres via DATABASE_URL: {e}. Falling back to SQLite.")
        return self._connect_sqlite(db_name)

    @staticmethod
    def _connect_postgres(db_url):
        import importlib

        # Prefer psycopg v3 when available; fall back to psycopg2.
        last_error = None
        for module_name in ("psycopg", "psycopg2"):
            try:
                pg_module = importlib.import_module(module_name)
            except ImportError:
                continue
            try:
                return pg_module.connect(db_url)
            except Exception as e:
                last_error = e
        raise last_error or RuntimeError("No compatible PostgreSQL driver found (psycopg or psycopg2).")

    def _ensure_connected(self):
        """Reconnect a lost Postgres connection (called by DbLock with the lock held)."""
        if self.param_style != 'postgres' or not getattr(self.conn, "closed", False):
            return
        print("Postgres connection lost - reconnecting...")
        # Postgres only: falling back to SQLite here would silently switch to an empty database
        self.conn = self._connect_postgres(os.getenv("DATABASE_URL", ""))
        self._latest_cache = None
        print("Postgres reconnected.")

    def _end_open_transaction(self):
        """Roll back a failed transaction / commit one left open by reads (Postgres only)."""
        if self.param_style != 'postgres' or getattr(self.conn, "closed", False):
            return
        try:
            status = int(self.conn.info.transaction_status)
            if status == DbLock._INERROR:
                self.conn.rollback()
            elif status == DbLock._INTRANS:
                self.conn.commit()
        except Exception as e:
            print(f"Could not end open database transaction: {e}")
            try:
                self.conn.rollback()
            except Exception:
                pass

    def _connect_sqlite(self, db_name):
        # SQLite fallback. timeout= gives writers/readers a grace period instead of
        # raising "database is locked" immediately; WAL lets reads proceed while the
        # scraper thread writes, since both share this single connection.
        conn = sqlite3.connect(db_name, check_same_thread=False, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception as e:
            print(f"Could not set SQLite PRAGMAs: {e}")
        return conn

    def create_tables(self):
        """
        Creates/updates the 'matches' table with all required columns,
        including winner_name, schedtime, and is_plan.
        """
        global MAX_SETS
        print(f"Creating/Checking database tables with support for up to {MAX_SETS} sets and all XML metadata...")

        cursor = self.conn.cursor()

        # Base table definition (for fresh DBs)
        set_columns = []
        for i in range(1, MAX_SETS + 1):
            set_columns.extend([
                f"set{i}_p1 INTEGER",
                f"set{i}_p2 INTEGER",
                f"set{i}_tb TEXT"
            ])

        set_columns_sql = ", ".join(set_columns)

        metadata_columns = [
            "tournid TEXT", "eventid TEXT", "extmid TEXT", "court TEXT",
            "lshort TEXT", "tname TEXT", "ltouch TEXT", "cam TEXT",
            "cameraurl TEXT", "camerarooturl TEXT", "matchstatusno INTEGER",
            "stats_general INTEGER", "stats_match INTEGER",
            "game1 TEXT", "game2 TEXT", "player2serve INTEGER", "lastservetype INTEGER",
            "schedtime TEXT",              # NEW: scheduled start time for plan
            "is_plan INTEGER"              # NEW: flag for planned matches
        ]

        player_extraction_columns = [
            "player1_country TEXT", "player1_surname TEXT", "player1_full TEXT",
            "player2_country TEXT", "player2_surname TEXT", "player2_full TEXT",
            "winner_name TEXT"
        ]

        all_metadata_sql = ", ".join(metadata_columns + player_extraction_columns)

        # Create table if it does not exist at all
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS matches (
                matchid TEXT PRIMARY KEY,
                player1 TEXT,
                player2 TEXT,
                matchname TEXT,
                matchstatus TEXT,
                winner TEXT,
                timestamp INTEGER,
                sets_played_count INTEGER,
                {all_metadata_sql},
                {set_columns_sql}
            );
        """)
        
        # Create archive table with identical schema plus an archived_at timestamp
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS matches_archive (
                matchid TEXT PRIMARY KEY,
                player1 TEXT,
                player2 TEXT,
                matchname TEXT,
                matchstatus TEXT,
                winner TEXT,
                timestamp INTEGER,
                sets_played_count INTEGER,
                {all_metadata_sql},
                {set_columns_sql},
                archived_at INTEGER
            );
        """)
        self.conn.commit()

        # --- Simple migration: ensure new columns exist on older DBs ---
        # Introspect with the backend's own query. (Trying SQLite's PRAGMA first and
        # falling back on error does not work on Postgres: the failed PRAGMA aborts the
        # transaction, so the fallback query fails too and every ALTER below is refused.)
        def existing_columns(table):
            if self.param_style == 'sqlite':
                cursor.execute(f"PRAGMA table_info({table})")
                return {row[1] for row in cursor.fetchall()}
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s",
                (table,),
            )
            return {row[0] for row in cursor.fetchall()}

        # matches_archive receives full copies of matches rows, so it needs the same columns.
        migrated_tables = ("matches", "matches_archive")
        existing_cols = {table: existing_columns(table) for table in migrated_tables}

        def ensure_column(name, col_type, default_clause=""):
            for table in migrated_tables:
                if name in existing_cols[table]:
                    continue
                print(f"Altering table '{table}' to add missing column: {name}")
                try:
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type} {default_clause};")
                    self.conn.commit()
                    existing_cols[table].add(name)
                except Exception as e:
                    print(f"Could not add column {name} to {table}: {e}. Rolling back and continuing...")
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass

        # Ensure schedtime and is_plan exist even if DB was created earlier
        ensure_column("schedtime", "TEXT", "")
        ensure_column("is_plan", "INTEGER", "DEFAULT 0")

        # Key/value store for runtime settings changed via the admin page
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)

        # Player bios entered by production staff (commentator spotter data).
        # player_key is the normalised upper-case name without country codes.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS player_bios (
                player_key TEXT PRIMARY KEY,
                display_name TEXT,
                country TEXT,
                born TEXT,
                plays TEXT,
                hometown TEXT,
                career TEXT,
                notes TEXT,
                lta_url TEXT,
                lta_stats TEXT,
                padel_id TEXT,
                padel_stats TEXT,
                fip_url TEXT,
                fip_stats TEXT,
                updated_at INTEGER
            );
        """)
        # Migrations for DBs created before the lta_* / padel_* / fip_* columns existed. Commit first:
        # on Postgres a failed ALTER's rollback would otherwise undo the CREATEs above.
        self.conn.commit()
        for column in ("lta_url", "lta_stats", "padel_id", "padel_stats", "fip_url", "fip_stats"):
            try:
                cursor.execute(f"ALTER TABLE player_bios ADD COLUMN {column} TEXT")
                self.conn.commit()
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    pass

        # Score progression history, one row per score change (for commentary graphs)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS match_history (
                matchid TEXT,
                ts INTEGER,
                score TEXT,
                game1 TEXT,
                game2 TEXT,
                player2serve INTEGER,
                matchstatus TEXT
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_match_history_mid ON match_history (matchid, ts);")

        # Uploaded images (e.g. the bug logo) kept in the database so they survive redeploys
        # and work when the app folder is mounted read-only. data is base64 text.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS media_files (
                name TEXT PRIMARY KEY,
                content_type TEXT,
                data TEXT,
                updated_at INTEGER
            );
        """)

        # Linked duplicate player entries: alias_key -> the player_key that holds the bio
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS player_aliases (
                alias_key TEXT PRIMARY KEY,
                player_key TEXT
            );
        """)

        # Commentator manual scoring state (JSON from manual_scoring.py), one row per match
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS manual_scores (
                matchid TEXT PRIMARY KEY,
                active INTEGER,
                state TEXT,
                updated_at INTEGER
            );
        """)

        self.conn.commit()

    # ----------------------------------------------------------------
    # Manual scoring (commentator scores a match point by point)
    # ----------------------------------------------------------------

    def load_manual_scores(self):
        """Active manual scoring states keyed by matchid."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute("SELECT matchid, state FROM manual_scores WHERE active=1")
                return {str(mid): json.loads(state) for mid, state in cursor.fetchall() if state}
            except Exception as e:
                print(f"Error loading manual scores: {e}")
                return {}

    def save_manual_score(self, matchid, state, active=True):
        """Persist (or deactivate) a match's manual scoring state."""
        matchid = str(matchid)
        if active:
            self.manual_scores[matchid] = state
        else:
            self.manual_scores.pop(matchid, None)
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                ph = "?" if self.param_style == 'sqlite' else "%s"
                cursor.execute(f"""
                    INSERT INTO manual_scores (matchid, active, state, updated_at) VALUES ({ph}, {ph}, {ph}, {ph})
                    ON CONFLICT (matchid) DO UPDATE SET active=excluded.active, state=excluded.state,
                        updated_at=excluded.updated_at
                """, (matchid, 1 if active else 0, json.dumps(state), int(time.time())))
                self.conn.commit()
            except Exception as e:
                print(f"Error saving manual score for {matchid}: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass

    def get_feed_match(self, matchid):
        """The feed's own row for a match (no manual overlay, no tournament filter), or None."""
        with self.db_lock:
            if self._latest_cache is None:
                self._latest_cache = self._load_all_matches()
            cache = self._latest_cache
        found = next((m for m in cache if str(m.get('matchid')) == str(matchid)), None)
        if found is None and str(matchid).startswith(STAGED_PREFIX):
            found = next((m for m in staged_match_rows(cache)[0] if m['matchid'] == str(matchid)), None)
        return found

    def feed_is_newer(self, matchid):
        """True when the feed changed this match's score after the last manual scoring action."""
        state = self.manual_scores.get(str(matchid))
        if not state or state.get("feed_lock") or str(matchid).startswith(STAGED_PREFIX):
            return False   # (a staged match has no TennisTicker data of its own)
        if manual_scoring.awaiting_confirmation(state):
            return False   # finished result stays on air until the scorer marks it complete
        return self.feed_score_ts.get(str(matchid), 0) > state.get("updated_at", 0)

    def record_history(self, match):
        """Append one score-progression row (commentary graphs) for a match dict."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                self._insert_history(cursor, match.get('matchid'), int(time.time()), match)
                self.conn.commit()
            except Exception as e:
                print(f"Error recording match history for {match.get('matchid')}: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass

    def _insert_history(self, cursor, match_id, ts, match):
        ph = "?" if self.param_style == 'sqlite' else "%s"
        cursor.execute(f"""
            INSERT INTO match_history
                (matchid, ts, score, game1, game2, player2serve, matchstatus)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
        """, (
            match_id,
            ts,
            match_score_line(match),
            str(match.get('game1') or ''),
            str(match.get('game2') or ''),
            int(match.get('player2serve') or 0),
            str(match.get('matchstatus') or '')
        ))

    def broadcast_matches(self, changed_match_ids):
        """Push the full list to dashboards and each changed match to its overlay rooms."""
        all_latest_data = self.get_latest_data()
        now_str = datetime.now().strftime('%H:%M:%S')

        # Dashboards (room 'dashboard') get the full list...
        socketio.emit('live_updates', {
            "timestamp": now_str,
            "live_matches": all_latest_data
        }, to='dashboard')

        # ...while each overlay box only receives its own match/court delta.
        by_id = {str(m.get('matchid')): m for m in all_latest_data}
        numbers = set()
        for mid in changed_match_ids:
            m = by_id.get(str(mid))
            if not m:
                continue
            payload = {"timestamp": now_str, "match": m}
            socketio.emit('match_update', payload, to=f"match_{mid}")
            # Overlays opened for the staged version of this match keep following it
            for staged_id in staged_ids_for(mid):
                socketio.emit('match_update', payload, to=f"match_{staged_id}")
            court = str(m.get('court') or '').strip()
            if court:
                socketio.emit('match_update', payload, to=court_room(court))
                numbers.add(normalize_court_number(court))
        # Overlays opened with only a court number (?court=6) get the match that number shows,
        # picked by the same rule as the vMix feed, so they agree with vMix
        changed = {str(mid) for mid in changed_match_ids}
        for number in numbers - {""}:
            pick = pick_court_match([x for x in all_latest_data
                                     if normalize_court_number(x.get('court')) == number])
            if pick and str(pick.get('matchid')) in changed:
                socketio.emit('match_update', {"timestamp": now_str, "match": pick},
                              to=f"courtnum_{number}")

    def get_setting(self, key):
        """Return a persisted setting value, or None if not set."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                if self.param_style == 'sqlite':
                    cursor.execute("SELECT value FROM app_settings WHERE key=?", (key,))
                else:
                    cursor.execute("SELECT value FROM app_settings WHERE key=%s", (key,))
                row = cursor.fetchone()
                return row[0] if row else None
            except Exception as e:
                print(f"Error reading setting '{key}': {e}")
                return None

    def get_all_settings(self):
        """Return every persisted setting as a dict in a single round trip."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute("SELECT key, value FROM app_settings")
                return {key: value for key, value in cursor.fetchall()}
            except Exception as e:
                print(f"Error reading settings: {e}")
                return {}

    def save_setting(self, key, value):
        """Persist a setting so it survives restarts."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                if self.param_style == 'sqlite':
                    cursor.execute("""
                        INSERT INTO app_settings (key, value) VALUES (?, ?)
                        ON CONFLICT (key) DO UPDATE SET value=excluded.value
                    """, (key, value))
                else:
                    cursor.execute("""
                        INSERT INTO app_settings (key, value) VALUES (%s, %s)
                        ON CONFLICT (key) DO UPDATE SET value=excluded.value
                    """, (key, value))
                self.conn.commit()
            except Exception as e:
                print(f"Error saving setting '{key}': {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass

    # ----------------------------------------------------------------
    # Player bios (commentator spotter data entered via /players)
    # ----------------------------------------------------------------

    # lta_stats is JSON scraped from the LTA profile (records, form, titles);
    # padel_stats is JSON from Padel API (pro ranking, Elo, career stats, partner);
    # fip_stats is scraped from padelfip.com to fill gaps (record, titles, coaches)
    PLAYER_BIO_FIELDS = ("display_name", "country", "born", "plays", "hometown", "career", "notes", "lta_url",
                         "lta_stats", "padel_id", "padel_stats", "fip_url", "fip_stats")

    # ---- uploaded media (stored in the database) ----

    def save_media(self, name, content_type, payload):
        import base64
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"""
                    INSERT INTO media_files (name, content_type, data, updated_at) VALUES ({ph}, {ph}, {ph}, {ph})
                    ON CONFLICT (name) DO UPDATE SET content_type=excluded.content_type, data=excluded.data,
                        updated_at=excluded.updated_at
                """, (name, content_type, base64.b64encode(payload).decode('ascii'), int(time.time())))
                self.conn.commit()
                return True
            except Exception as e:
                print(f"Error saving media '{name}': {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False

    def get_media(self, name):
        """(content_type, bytes, updated_at) or None."""
        import base64
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"SELECT content_type, data, updated_at FROM media_files WHERE name={ph}", (name,))
                row = cursor.fetchone()
                return (row[0], base64.b64decode(row[1]), row[2]) if row else None
            except Exception as e:
                print(f"Error reading media '{name}': {e}")
                return None

    def delete_media(self, name):
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"DELETE FROM media_files WHERE name={ph}", (name,))
                self.conn.commit()
                return True
            except Exception as e:
                print(f"Error deleting media '{name}': {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False

    def get_media_version(self, name):
        """updated_at for a stored file (cheap: no image data), or None."""
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"SELECT updated_at FROM media_files WHERE name={ph}", (name,))
                row = cursor.fetchone()
                return row[0] if row else None
            except Exception as e:
                print(f"Error reading media version '{name}': {e}")
                return None

    # ---- linked duplicates (aliases) ----

    def load_player_aliases(self):
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute("SELECT alias_key, player_key FROM player_aliases")
                return {a: k for a, k in cursor.fetchall()}
            except Exception as e:
                print(f"Error loading player aliases: {e}")
                return {}

    def resolve_player_key(self, key):
        """The key that holds this player's bio (follows links from duplicate entries)."""
        seen = set()
        while key in self.player_aliases and key not in seen:
            seen.add(key)
            key = self.player_aliases[key]
        return key

    def aliases_of(self, key):
        return sorted(a for a in self.player_aliases if self.resolve_player_key(a) == key)

    def link_players(self, duplicate_key, keep_key):
        """
        Merge `duplicate_key` into `keep_key`: empty bio fields are filled from the
        duplicate, the duplicate's bio row is removed, and the duplicate key becomes an
        alias so every lookup lands on the kept player. Returns (ok, message).
        """
        keep_key = self.resolve_player_key(keep_key)
        duplicate_key = self.resolve_player_key(duplicate_key)
        if not keep_key or not duplicate_key or keep_key == duplicate_key:
            return False, "Choose two different players to link."
        keep = self.get_player_bio(keep_key) or {}
        dup = self.get_player_bio(duplicate_key) or {}
        merged = {c: (keep.get(c) or dup.get(c) or '') for c in self.PLAYER_BIO_FIELDS}
        if not merged.get('display_name'):
            merged['display_name'] = keep_key.title()
        self.save_player_bio(keep_key, merged)
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"DELETE FROM player_bios WHERE player_key={ph}", (duplicate_key,))
                # The duplicate and anything already linked to it now point at the kept player
                cursor.execute(f"UPDATE player_aliases SET player_key={ph} WHERE player_key={ph}", (keep_key, duplicate_key))
                cursor.execute(f"""
                    INSERT INTO player_aliases (alias_key, player_key) VALUES ({ph}, {ph})
                    ON CONFLICT (alias_key) DO UPDATE SET player_key=excluded.player_key
                """, (duplicate_key, keep_key))
                self.conn.commit()
            except Exception as e:
                print(f"Error linking players {duplicate_key} -> {keep_key}: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False, "Could not link the players - check the server logs."
        for alias, target in list(self.player_aliases.items()):
            if target == duplicate_key:
                self.player_aliases[alias] = keep_key
        self.player_aliases[duplicate_key] = keep_key
        self._bios_cache = None
        return True, f"Linked {duplicate_key} to {merged['display_name']}."

    def unlink_player(self, alias_key):
        """Undo a link: the alias becomes its own (bio-less) player again."""
        if alias_key not in self.player_aliases:
            return False, "That entry isn't linked."
        ph = "?" if self.param_style == 'sqlite' else "%s"
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute(f"DELETE FROM player_aliases WHERE alias_key={ph}", (alias_key,))
                self.conn.commit()
            except Exception as e:
                print(f"Error unlinking {alias_key}: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False, "Could not unlink - check the server logs."
        self.player_aliases.pop(alias_key, None)
        self._bios_cache = None
        return True, f"Unlinked {alias_key}."

    def get_player_bio(self, player_key):
        """Return the saved bio dict for a player key (following links), or None."""
        player_key = self.resolve_player_key(player_key)
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                if self.param_style == 'sqlite':
                    cursor.execute("SELECT * FROM player_bios WHERE player_key=?", (player_key,))
                else:
                    cursor.execute("SELECT * FROM player_bios WHERE player_key=%s", (player_key,))
                row = cursor.fetchone()
                if not row:
                    return None
                cols = [d[0] for d in cursor.description]
                return dict(zip(cols, row))
            except Exception as e:
                print(f"Error reading player bio '{player_key}': {e}")
                return None

    def get_all_player_bios(self, include_aliases=True):
        """
        Every saved bio keyed by player_key (cached until a bio is saved). Linked
        duplicate keys map to the kept player's bio so lookups by any key work;
        pass include_aliases=False when listing or exporting players.
        """
        bios = self._load_player_bios()
        if not include_aliases or not self.player_aliases:
            return bios
        with_aliases = dict(bios)
        for alias in self.player_aliases:
            target = bios.get(self.resolve_player_key(alias))
            if target:
                with_aliases.setdefault(alias, target)
        return with_aliases

    def _load_player_bios(self):
        cached = getattr(self, "_bios_cache", None)
        if cached is not None:
            return cached
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute("SELECT * FROM player_bios")
                cols = [d[0] for d in cursor.description]
                self._bios_cache = {row[cols.index('player_key')]: dict(zip(cols, row)) for row in cursor.fetchall()}
                return self._bios_cache
            except Exception as e:
                print(f"Error reading player bios: {e}")
                return {}

    def save_player_bio(self, player_key, fields):
        self._bios_cache = None
        player_key = self.resolve_player_key(player_key)
        """Insert or update a player bio. `fields` maps bio column -> value."""
        values = {col: str(fields.get(col) or '').strip() for col in self.PLAYER_BIO_FIELDS}
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cols = ", ".join(("player_key",) + self.PLAYER_BIO_FIELDS + ("updated_at",))
                ph = "?" if self.param_style == 'sqlite' else "%s"
                placeholders = ", ".join([ph] * (len(self.PLAYER_BIO_FIELDS) + 2))
                update_sql = ", ".join(
                    f"{c}=excluded.{c}" for c in self.PLAYER_BIO_FIELDS + ("updated_at",)
                )
                cursor.execute(f"""
                    INSERT INTO player_bios ({cols}) VALUES ({placeholders})
                    ON CONFLICT (player_key) DO UPDATE SET {update_sql}
                """, (player_key, *[values[c] for c in self.PLAYER_BIO_FIELDS], int(time.time())))
                self.conn.commit()
                # Clear again now the row is committed: a request between the clear above and
                # this commit may have re-cached the old bios, which would then stick.
                self._bios_cache = None
                return True
            except Exception as e:
                print(f"Error saving player bio '{player_key}': {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False

    def get_match_history(self, matchid):
        """Score progression rows for one match, oldest first (for commentary graphs)."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                if self.param_style == 'sqlite':
                    cursor.execute(
                        "SELECT ts, score, game1, game2, player2serve, matchstatus "
                        "FROM match_history WHERE matchid=? ORDER BY ts ASC", (matchid,))
                else:
                    cursor.execute(
                        "SELECT ts, score, game1, game2, player2serve, matchstatus "
                        "FROM match_history WHERE matchid=%s ORDER BY ts ASC", (matchid,))
                return [
                    {"ts": r[0], "score": r[1], "game1": r[2], "game2": r[3],
                     "serve": r[4], "matchstatus": r[5]}
                    for r in cursor.fetchall()
                ]
            except Exception as e:
                print(f"Error reading match history for '{matchid}': {e}")
                return []

    def get_archived_matches(self):
        """Return all archived matches as dicts (for player tournament records)."""
        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                cursor.execute("SELECT * FROM matches_archive")
                cols = [d[0] for d in cursor.description]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
            except Exception as e:
                print(f"Error reading archived matches: {e}")
                return []

    def archive_completed_previous_day_matches(self):
        """
        Archive completed matches from previous days (before today).
        A match is archived if:
        - winner_name is not empty (match is completed)
        - timestamp indicates it's from a previous day (before today at 00:00:00)
        """
        now = datetime.now()
        today_midnight = int(datetime(now.year, now.month, now.day).timestamp())
        archived_at = int(time.time())

        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                # Find completed matches from previous days
                if self.param_style == 'sqlite':
                    cursor.execute("""
                        SELECT * FROM matches
                        WHERE winner_name != '' AND winner_name IS NOT NULL
                          AND timestamp < ?
                    """, (today_midnight,))
                else:
                    cursor.execute("""
                        SELECT * FROM matches
                        WHERE winner_name != '' AND winner_name IS NOT NULL
                          AND timestamp < %s
                    """, (today_midnight,))

                rows_to_archive = cursor.fetchall()
                if rows_to_archive:
                    cols = [d[0] for d in cursor.description]
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Archiving {len(rows_to_archive)} completed previous-day matches...")

                    # Insert into archive table
                    for row in rows_to_archive:
                        row_dict = dict(zip(cols, row))
                        row_dict['archived_at'] = archived_at

                        columns = list(row_dict.keys())
                        values = list(row_dict.values())

                        cols_sql = ", ".join(columns)
                        if self.param_style == 'sqlite':
                            placeholders = ", ".join(['?'] * len(columns))
                            insert_sql = f"""
                                INSERT OR IGNORE INTO matches_archive ({cols_sql})
                                VALUES ({placeholders})
                            """
                        else:
                            placeholders = ", ".join(['%s'] * len(columns))
                            # Postgres doesn't have INSERT OR IGNORE; use ON CONFLICT
                            insert_sql = f"""
                                INSERT INTO matches_archive ({cols_sql}) VALUES ({placeholders})
                                ON CONFLICT (matchid) DO NOTHING
                            """
                        cursor.execute(insert_sql, tuple(values))

                    # Delete from live table
                    match_ids_to_delete = [row[0] for row in rows_to_archive]  # matchid is first column
                    if self.param_style == 'sqlite':
                        placeholders = ",".join(["?"] * len(match_ids_to_delete))
                    else:
                        placeholders = ",".join(["%s"] * len(match_ids_to_delete))
                    cursor.execute(f"DELETE FROM matches WHERE matchid IN ({placeholders})", match_ids_to_delete)

                    self.conn.commit()
                    self._latest_cache = None
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Archived and removed {len(rows_to_archive)} matches from live table.")

            except Exception as e:
                print(f"Error archiving matches: {e}")

    def cleanup_old_archived_matches(self):
        """
        Remove archived matches older than 7 days.
        You can adjust the retention period as needed.
        """
        cutoff_time = int(time.time()) - (7 * 24 * 3600)  # 7 days ago

        with self.db_lock:
            cursor = self.conn.cursor()
            try:
                if self.param_style == 'sqlite':
                    cursor.execute("DELETE FROM matches_archive WHERE archived_at < ?", (cutoff_time,))
                    cursor.execute("DELETE FROM match_history WHERE ts < ?", (cutoff_time,))
                else:
                    cursor.execute("DELETE FROM matches_archive WHERE archived_at < %s", (cutoff_time,))
                    cursor.execute("DELETE FROM match_history WHERE ts < %s", (cutoff_time,))
                deleted_count = cursor.rowcount
                if deleted_count > 0:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Deleted {deleted_count} archived matches older than 7 days.")
                self.conn.commit()
            except Exception as e:
                print(f"Error cleaning up archived matches: {e}")


    def get_full_xml_url(self):
        with state_lock:
            return (
                f"{XML_BASE_URL}userid={TT_USERID}"
                f"&tournid={CURRENT_TOURNAMENT_ID}"
                f"&contract={TT_CONTRACT}"
            )

    def fetch_xml_data(self):
        xml_url = self.get_full_xml_url()
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Fetching data for TOUR ID {CURRENT_TOURNAMENT_ID}...")
        try:
            response = requests.get(xml_url, timeout=5)
            response.raise_for_status()
            return response.content.decode('utf-8').replace('\xa0', ' ').strip()
        except requests.exceptions.RequestException as e:
            print(f"Error fetching data: {e}. Using cached data if available.")
            return None

    def get_refresh_interval_from_xml(self, root):
        """The feed's suggested interval in seconds (<config><refresh>), or None if absent/invalid."""
        try:
            refresh_elem = root.find('config/refresh')
            if refresh_elem is None or not refresh_elem.text:
                return None
            new_interval = int(refresh_elem.text.strip())
            return new_interval if new_interval > 0 else None
        except Exception as e:
            print(f"Error parsing refresh interval: {e}. Using default interval.")
            return None

    def parse_player_name(self, full_name):
        """
        Parses a name like 'GUSIC WAN, Ben (GBR)' into Proper Case full name, surname (ALL CAPS), and country.
        Returns (full_extracted_name, surname, country_tag).
        """
        country = ''
        surname = ''
        first_name = ''
        full_extracted_name = ''

        # 1. Extract Country Tag
        country_match = re.search(r'\(([A-Z]{3})\)$', full_name)
        if country_match:
            country = country_match.group(1)
            name_part = full_name[:country_match.start()].strip()
        else:
            name_part = full_name.strip()

        # 2. Extract Surname (part before comma) and First Name (part after comma)
        if ',' in name_part:
            parts = name_part.split(',', 1)

            # Apply ALL CAPS for surname
            surname = parts[0].strip().upper()
            first_name = parts[1].strip().title()

            # 3. Reassemble into "First Name Surname"
            if first_name:
                full_extracted_name = f"{first_name} {surname}"
            else:
                full_extracted_name = surname
        else:
            # Fallback (Apply all caps just in case)
            surname = name_part.upper()
            full_extracted_name = name_part.upper()

        return full_extracted_name, surname, country

    def parse_and_cache_data(self, xml_string):
        """Parses the XML string, checks for changes against DB, and updates ONLY if changed."""
        global SCRAPE_INTERVAL
        global MAX_SETS

        if not xml_string:
            return

        try:
            root = ET.fromstring(xml_string)
        except ET.ParseError as e:
            print(f"Error parsing XML: {e}")
            return

        # --- UPDATE REFRESH INTERVAL (Thread-safe) ---
        # The feed suggests an interval (<config><refresh>); an interval set on /admin wins.
        global FEED_SUGGESTED_INTERVAL, FEED_SUGGESTED_AT
        feed_interval = self.get_refresh_interval_from_xml(root)
        if feed_interval and feed_interval != FEED_SUGGESTED_INTERVAL:
            # Remembered so /admin can show it while paused or straight after a restart
            self.save_setting("feed_suggested_interval", f"{feed_interval}:{int(time.time())}")
        with state_lock:
            if feed_interval:
                FEED_SUGGESTED_INTERVAL = feed_interval
                FEED_SUGGESTED_AT = int(time.time())
            new_scrape_interval = SCRAPE_INTERVAL_OVERRIDE or feed_interval or SCRAPE_INTERVAL
            if new_scrape_interval != SCRAPE_INTERVAL:
                source = "admin setting" if SCRAPE_INTERVAL_OVERRIDE else "feed"
                print(f"Scrape interval updated from {SCRAPE_INTERVAL}s to {new_scrape_interval}s ({source}).")
                SCRAPE_INTERVAL = new_scrape_interval
        # -----------------------------------------------

        # Include LIVE (<match>), COMPLETED (<completed>), and PLANNED (<plan>)
        all_xml_elems = root.findall('match') + root.findall('completed') + root.findall('plan')

        updates_made, changed_match_ids = self._write_matches_to_db(all_xml_elems)

        # --- 7. EMIT SOCKETIO UPDATE IF DATA CHANGED ---
        if updates_made > 0:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Parsed {len(all_xml_elems)} matches (live/completed/plan). "
                  f"Updated {updates_made} changed records. Emitting SocketIO updates.")

            self.broadcast_matches(changed_match_ids)

        else:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Parsed {len(all_xml_elems)} matches. No changes detected.")

    def _write_matches_to_db(self, all_xml_elems):
        """Upserts parsed matches and prunes stale planned matches. Returns (updates_made, changed_match_ids)."""
        updates_made = 0
        changed_match_ids = []
        removed_stale = False

        with self.db_lock:
            cursor = self.conn.cursor()

            # One query for every stored row instead of one SELECT per feed match per cycle
            # (the lock is held for the whole write, so this shortens the time requests wait).
            cursor.execute("SELECT * FROM matches")
            existing_cols = [d[0] for d in cursor.description]
            existing_rows = {str(r[existing_cols.index('matchid')]): dict(zip(existing_cols, r))
                             for r in cursor.fetchall()}

            for match_elem in all_xml_elems:
                match_id_elem = match_elem.find('matchid')
                if match_id_elem is None or not match_id_elem.text:
                    continue

                match_id = match_id_elem.text.strip()

                # --- HELPER: ROBUST TYPE CONVERSION ---
                def get_text_or_default(elem_name, default=''):
                    elem = match_elem.find(elem_name)
                    text = elem.text.strip().replace('\xa0', '').strip() if elem is not None and elem.text else ''

                    if isinstance(default, int):
                        try:
                            return int(text)
                        except (ValueError, TypeError):
                            return default

                    if not text and default != '':
                        return default

                    return text

                # --- Detect match type ---
                is_completed = (match_elem.tag == "completed")
                is_live = (match_elem.tag == "match")
                is_plan = (match_elem.tag == "plan")

                # --- Status handling ---
                status_raw = get_text_or_default('matchstatus', default='').strip()

                if is_completed and not status_raw:
                    status_raw = "Completed"

                if is_plan:
                    # planned matches are always treated as UPCOMING
                    status_raw = "UPCOMING"

                # TennisTicker sends warm-up as "(Warm Up)" (with wintype "Completed"); everything
                # downstream looks for "WARMUP" to treat the match as live
                if re.sub(r'[^A-Z]', '', status_raw.upper()) == "WARMUP":
                    status_raw = "(warmup)"

                # --- sets played ---
                if is_plan:
                    sets_played = 0
                else:
                    sets_played = 0
                    for i in range(MAX_SETS, 0, -1):
                        p1_score = get_text_or_default(f'set{i}1', default=0)
                        p2_score = get_text_or_default(f'set{i}2', default=0)
                        if p1_score > 0 or p2_score > 0:
                            sets_played = i
                            break

                # --- player names ---
                player1_raw_name = get_text_or_default('player1')
                player2_raw_name = get_text_or_default('player2')

                player1_full_extracted, player1_surname, player1_country = self.parse_player_name(player1_raw_name)
                player2_full_extracted, player2_surname, player2_country = self.parse_player_name(player2_raw_name)

                # scheduled time (plan only, but safe to read always)
                scheduled_time = get_text_or_default('schedtime', default='')

                # winner code / name
                winner_code = get_text_or_default('winner', default='')
                winner_name = ""
                if is_plan:
                    winner_code = ''
                    winner_name = ''
                else:
                    if winner_code == '1':
                        winner_name = player1_full_extracted
                    elif winner_code == '2':
                        winner_name = player2_full_extracted

                # --- Construct full candidate data dict ---
                candidate_data = {
                    'matchid': match_id,

                    # player1/player2 stores the Proper Cased full extracted name
                    'player1': player1_full_extracted,
                    'player2': player2_full_extracted,

                    # Full Raw Name
                    'player1_full': player1_raw_name,
                    'player2_full': player2_raw_name,

                    # Extracted fields
                    'player1_country': player1_country,
                    'player1_surname': player1_surname,  # ALL CAPS
                    'player2_country': player2_country,
                    'player2_surname': player2_surname,  # ALL CAPS

                    'matchname': get_text_or_default('matchname'),
                    'matchstatus': status_raw if status_raw else 'UPCOMING',
                    'winner': winner_code,
                    'winner_name': winner_name,
                    'sets_played_count': sets_played,

                    # Metadata
                    'tournid': get_text_or_default('tournid'),
                    'eventid': get_text_or_default('eventid'),
                    'extmid': get_text_or_default('extmid'),
                    'court': get_text_or_default('court'),
                    'lshort': get_text_or_default('lshort'),
                    'tname': get_text_or_default('tname'),
                    'ltouch': get_text_or_default('ltouch'),
                    'cam': get_text_or_default('cam'),
                    'cameraurl': get_text_or_default('cameraurl'),
                    'camerarooturl': get_text_or_default('camerarooturl'),
                    'matchstatusno': get_text_or_default('matchstatusno', default=0),
                    'stats_general': get_text_or_default('stats', default=0),
                    'stats_match': get_text_or_default('stats', default=0),
                    'game1': get_text_or_default('game1', default='0'),
                    'game2': get_text_or_default('game2', default='0'),
                    'player2serve': get_text_or_default('player2serve', default=0),
                    'lastservetype': get_text_or_default('lastservetype', default=0),

                    'schedtime': scheduled_time,
                    'is_plan': 1 if is_plan else 0
                }

                # Add Set Scores to candidate_data
                for i in range(1, MAX_SETS + 1):
                    candidate_data[f"set{i}_p1"] = get_text_or_default(f'set{i}1', default=0)
                    candidate_data[f"set{i}_p2"] = get_text_or_default(f'set{i}2', default=0)

                    # --- NORMALISE TIE-BREAK VALUES ---
                    tb = get_text_or_default(f"set{i}tb", default="")
                    # Treat "0", "00", None as "no tiebreak"
                    if tb in ("0", "00", None):
                        tb = ""
                    candidate_data[f"set{i}_tb"] = tb

                # --- 4. CHECK FOR CHANGES ---
                existing_data = existing_rows.get(match_id)

                should_update = False
                score_changed = False
                score_keys = ['matchstatus', 'game1', 'game2', 'player2serve'] + \
                    [f"set{i}_p{p}" for i in range(1, MAX_SETS + 1) for p in (1, 2)]

                if existing_data is None:
                    should_update = True
                    score_changed = True
                else:
                    for key, new_val in candidate_data.items():
                        existing_val = existing_data.get(key)
                        if existing_val != new_val:
                            should_update = True
                            break

                    if should_update:
                        score_changed = any(
                            existing_data.get(k) != candidate_data.get(k) for k in score_keys
                        )

                # --- 5. EXECUTE DB WRITE ONLY IF CHANGED ---
                if should_update:
                    candidate_data['timestamp'] = int(time.time())

                    columns = list(candidate_data.keys())
                    values = list(candidate_data.values())

                    cols_sql = ", ".join(columns)
                    if self.param_style == 'sqlite':
                        placeholders = ", ".join(['?'] * len(columns))
                    else:
                        placeholders = ", ".join(['%s'] * len(columns))
                    update_sql = ", ".join([f"{col}=excluded.{col}" for col in columns if col != 'matchid'])

                    # Upsert syntax differs; for Postgres use ON CONFLICT, for SQLite it's also supported
                    sql = f"""
                        INSERT INTO matches ({cols_sql}) VALUES ({placeholders})
                        ON CONFLICT (matchid) DO UPDATE SET {update_sql};
                    """

                    cursor.execute(sql, tuple(values))
                    # Keep the snapshot current in case the feed lists this match again
                    existing_rows[match_id] = {**(existing_data or {}), **candidate_data}
                    updates_made += 1
                    changed_match_ids.append(match_id)

                    # Record score progression for live matches (commentary graphs)
                    if score_changed:
                        self.feed_score_ts[str(match_id)] = candidate_data['timestamp']
                    # (skipped while a commentator is manually scoring - their points are recorded instead)
                    if score_changed and not is_plan and str(match_id) not in self.manual_scores:
                        try:
                            self._insert_history(cursor, match_id, candidate_data['timestamp'], candidate_data)
                        except Exception as e:
                            print(f"Error recording match history for {match_id}: {e}")

            self.conn.commit()

            # --- 6b. REMOVE stale planned matches not present in this XML any more ---
            try:
                match_ids_in_xml = set()
                for elem in all_xml_elems:
                    mid_elem = elem.find("matchid")
                    if mid_elem is not None and mid_elem.text:
                        match_ids_in_xml.add(mid_elem.text.strip())

                cursor.execute("SELECT matchid FROM matches WHERE is_plan=1")
                existing_plan_rows = cursor.fetchall()

                for (mid,) in existing_plan_rows:
                    if mid not in match_ids_in_xml:
                        print(f"Removing stale planned match {mid} from DB (no longer present in XML).")
                        if self.param_style == 'sqlite':
                            cursor.execute("DELETE FROM matches WHERE matchid=?", (mid,))
                        else:
                            cursor.execute("DELETE FROM matches WHERE matchid=%s", (mid,))
                        removed_stale = True

                if removed_stale:
                    self.conn.commit()
            except Exception as e:
                print(f"Error cleaning stale planned matches: {e}")

            if updates_made > 0 or removed_stale:
                self._latest_cache = None

        return updates_made, changed_match_ids

    def get_latest_data(self, court_number=None, all_tournaments=False):
        """
        Retrieves all match data from the cache (cached in-process between writes)
        and filters set columns for output. Optionally filters by court number.
        Matches outside the /config tournament filter are dropped unless
        all_tournaments is set.
        """
        with self.db_lock:
            if self._latest_cache is None:
                self._latest_cache = self._load_all_matches()
            matches_list = self._latest_cache

        # Matches staged from the LTA order of play sit alongside the feed until TennisTicker has them
        staged, covered = staged_match_rows(matches_list)
        if staged:
            # TennisTicker's planned copy of a staged match is hidden until it goes live
            matches_list = [m for m in matches_list if str(m.get('matchid')) not in covered] + staged

        # Matches linked to the LTA order of play take LTA's names, event and final result
        matches_list = apply_lta_preference(matches_list)

        if self.manual_scores:
            # A commentator's manual score replaces the feed's score for that match everywhere,
            # unless TennisTicker has changed the score since the commentator's last action.
            manual = dict(self.manual_scores)
            matches_list = [
                manual_scoring.apply_to_match(m, manual[str(m.get('matchid'))], MAX_SETS)
                if str(m.get('matchid')) in manual and not self.feed_is_newer(m.get('matchid')) else m
                for m in matches_list
            ]

        # What's riding on the next point ("2ND SET POINT") for live matches, for the bug and vMix
        matches_list = [
            {**m, "point_situation": point_situation_label(m)} if classify_match_status(m) == "LIVE" else m
            for m in matches_list
        ]

        if not all_tournaments:
            matches_list = filter_match_tournaments(matches_list)

        if court_number:
            # Case-insensitive substring match, mirroring the old SQL LIKE %court_number% behaviour
            token = str(court_number).strip().lower()
            matches_list = [
                m for m in matches_list
                if token in str(m.get('court') or '').lower()
            ]

        return matches_list

    def _load_all_matches(self):
        """Full rebuild of the matches list from the DB. Caller must hold db_lock."""
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM matches ORDER BY timestamp DESC")
        rows = cursor.fetchall()
        cols = [description[0] for description in cursor.description]

        matches_list = []
        for row in rows:
            match_dict = dict(zip(cols, row))

            # Ensure we have an integer for sets_to_keep (DB NULLs may give None)
            sets_to_keep = int(match_dict.get('sets_played_count') or 0)

            filtered_match_dict = {}

            for key, value in match_dict.items():
                # --- Handle scoring display formats for 'game1' and 'game2' ---
                if key in ['game1', 'game2']:
                    # 1. Format '0' to '00'
                    if value == '0':
                        value = '00'
                    # 2. Standardize 'A' or 'AD' to 'AD'
                    elif value in ['A', 'AD']:
                        value = 'AD'

                filtered_match_dict[key] = value

            # Process set scores (already normalised when written)
            for i in range(1, MAX_SETS + 1):
                p1_key = f"set{i}_p1"
                p2_key = f"set{i}_p2"
                tb_key = f"set{i}_tb"

                if p1_key in match_dict:
                    if i <= sets_to_keep:
                        filtered_match_dict[p1_key] = match_dict[p1_key]
                        filtered_match_dict[p2_key] = match_dict[p2_key]
                        filtered_match_dict[tb_key] = match_dict[tb_key]

            matches_list.append(filtered_match_dict)

        # Ensure deterministic ordering by matchid so JSON rows stay in the same positions
        try:
            sorted_matches = sorted(matches_list, key=lambda x: str(x.get('matchid', '')))
        except Exception:
            # Fallback to original order if something unexpected occurs
            sorted_matches = matches_list

        return sorted_matches

    def close(self):
        self.conn.close()


# ====================================================================
# Background Scraper Thread
# ====================================================================
def load_persisted_settings(mgr):
    """Apply admin settings saved in the DB (they override env defaults)."""
    global CURRENT_TOURNAMENT_ID, TT_USERID, TT_CONTRACT, MATCH_TOURNID_FILTER, RESULT_HOLD_MINUTES
    global FEED_POLLING_ENABLED, FEED_POLLING_CHANGED_AT, SCRAPE_INTERVAL_OVERRIDE, SCRAPE_INTERVAL
    global FEED_SUGGESTED_INTERVAL, FEED_SUGGESTED_AT

    with state_lock:
        saved_feed = (mgr.get_setting("feed_suggested_interval") or "").split(":")
        if len(saved_feed) == 2 and all(p.isdigit() for p in saved_feed) and int(saved_feed[0]) > 0:
            FEED_SUGGESTED_INTERVAL, FEED_SUGGESTED_AT = int(saved_feed[0]), int(saved_feed[1])
            if not SCRAPE_INTERVAL_OVERRIDE:
                SCRAPE_INTERVAL = FEED_SUGGESTED_INTERVAL
        saved_interval = mgr.get_setting("scrape_interval_override")
        if saved_interval and str(saved_interval).isdigit() and \
                SCRAPE_INTERVAL_MIN <= int(saved_interval) <= SCRAPE_INTERVAL_MAX:
            SCRAPE_INTERVAL_OVERRIDE = int(saved_interval)
            SCRAPE_INTERVAL = SCRAPE_INTERVAL_OVERRIDE
        saved_polling = mgr.get_setting("feed_polling_enabled")
        if saved_polling is not None:
            FEED_POLLING_ENABLED = saved_polling != "0"
        saved_polling_at = mgr.get_setting("feed_polling_changed_at")
        if saved_polling_at and str(saved_polling_at).isdigit():
            FEED_POLLING_CHANGED_AT = int(saved_polling_at)
        saved_hold = mgr.get_setting("result_hold_minutes")
        if saved_hold is not None and str(saved_hold).isdigit():
            RESULT_HOLD_MINUTES = int(saved_hold)
        saved_filter = mgr.get_setting("match_tournid_filter")
        if saved_filter is not None:
            MATCH_TOURNID_FILTER = [t for t in saved_filter.split(",") if t]
        saved_tournid = mgr.get_setting("tournament_id")
        if saved_tournid and saved_tournid.isdigit():
            CURRENT_TOURNAMENT_ID = saved_tournid
        saved_userid = mgr.get_setting("tt_userid")
        if saved_userid:
            TT_USERID = saved_userid
        saved_contract = mgr.get_setting("tt_contract")
        if saved_contract:
            TT_CONTRACT = saved_contract

    load_lta_schedule(mgr)
    load_lta_draws(mgr)
    print(f"Settings loaded: tournament={CURRENT_TOURNAMENT_ID}, userid={TT_USERID}, contract={TT_CONTRACT}, "
          f"match filter={MATCH_TOURNID_FILTER or 'all'}, "
          f"TennisTicker polling={'on' if FEED_POLLING_ENABLED else 'PAUSED'}, "
          f"interval={str(SCRAPE_INTERVAL_OVERRIDE) + 's (admin)' if SCRAPE_INTERVAL_OVERRIDE else 'from feed'}")


def continuous_scraper_loop():
    """The main loop that runs in a separate thread to continuously scrape the XML."""
    global manager
    manager = XMLCacheManager(DB_NAME)
    load_persisted_settings(manager)
    get_officials()   # create the officials tables at startup
    print("\n--- Scraper Loop Starting ---")

    # Schedule archiving and cleanup at midnight
    schedule.every().day.at("00:00").do(manager.archive_completed_previous_day_matches)
    schedule.every().day.at("00:05").do(manager.cleanup_old_archived_matches)
    schedule.every(LTA_SCHEDULE_REFRESH_MIN).minutes.do(lta_schedule_tick)
    schedule.every(30).minutes.do(lta_players_tick)   # imports when due (new tournament / every few hours)
    lta_schedule_tick()
    lta_players_tick()

    while True:
        # Run scheduled tasks
        schedule.run_pending()

        with state_lock:
            polling = FEED_POLLING_ENABLED
        if polling:
            xml_data = manager.fetch_xml_data()
            if xml_data:
                manager.parse_and_cache_data(xml_data)
                try:
                    link_lta_schedule()
                except Exception as e:
                    print(f"Error linking LTA schedule: {e}")

        # Emit a simple UTC time heartbeat for the dashboard clock (dashboards only)
        try:
            socketio.emit(
                'server_time_utc',
                {"time": datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')},
                to='dashboard'
            )
        except Exception as e:
            print(f"Error emitting server_time_utc: {e}")

        with state_lock:
            sleep_time = SCRAPE_INTERVAL
        # Like time.sleep, but set_feed_polling() can wake it so a resume fetches at once
        scraper_wake.wait(sleep_time)
        scraper_wake.clear()


# ====================================================================
# Helper: Player identity + tournament records (for /players and player API)
# ====================================================================
# Country/county suffix: "(GBR)", "(S.W)", "(H&W)", or empty "()" as the feed sometimes sends
PLAYER_COUNTRY_RE = re.compile(r'\(((?:[A-Za-z.&]{2,4})?)\)')


def normalize_player_key(name):
    """Upper-case player name with country codes and extra whitespace removed."""
    cleaned = PLAYER_COUNTRY_RE.sub('', str(name or ''))
    return re.sub(r'\s+', ' ', cleaned).strip().upper()


def side_player_entries(raw):
    """
    Split a match side ("SKIDELSKY W (GBR) / SMITH A (GBR)") into individual
    players: [{"name": ..., "key": ..., "country": ...}, ...].
    """
    entries = []
    for part in str(raw or '').split('/'):
        country_match = PLAYER_COUNTRY_RE.search(part)
        display = re.sub(r'\s+', ' ', PLAYER_COUNTRY_RE.sub('', part)).strip()
        if display:
            entries.append({
                "name": display,
                "key": display.upper(),
                "country": country_match.group(1).upper() if country_match else ""
            })
    return entries


def match_score_line(match):
    """Compact set-score line for a match, e.g. '6-3 6-4'."""
    parts = []
    sets_played = int(match.get('sets_played_count') or 0)
    for i in range(1, min(sets_played, MAX_SETS) + 1):
        try:
            p1 = int(match.get(f'set{i}_p1') or 0)
            p2 = int(match.get(f'set{i}_p2') or 0)
        except (TypeError, ValueError):
            continue
        if p1 == 0 and p2 == 0:
            continue
        tb = str(match.get(f'set{i}_tb') or '').strip()
        parts.append(f"{p1}-{p2}" + (f"({tb})" if tb else ""))
    return " ".join(parts)


def filter_match_tournaments(matches):
    """Keep only matches whose own tournid is in the /config filter (all when unset)."""
    wanted = set(MATCH_TOURNID_FILTER)
    if not wanted:
        return matches
    return [m for m in matches
            if m.get('staged') or m.get('lta_only') or str(m.get('tournid') or '').strip() in wanted]


def feed_tournaments():
    """Tournaments present in the cached feed: [{"tournid", "tname", "count"}], plus filtered ids not seen."""
    found = {}
    if manager:
        for m in manager.get_latest_data(all_tournaments=True):
            tid = str(m.get('tournid') or '').strip()
            if not tid:
                continue
            entry = found.setdefault(tid, {"tournid": tid, "tname": str(m.get('tname') or '').strip(), "count": 0})
            entry["count"] += 1
    for tid in MATCH_TOURNID_FILTER:
        found.setdefault(tid, {"tournid": tid, "tname": "(no matches in feed yet)", "count": 0})
    return sorted(found.values(), key=lambda t: (-t["count"], t["tournid"]))


def update_match_tournid_filter(tournids):
    """Save the match tournid filter and push the re-filtered list to open dashboards."""
    global MATCH_TOURNID_FILTER
    clean = sorted({t.strip() for t in tournids if t and t.strip()})
    if any(not t.isdigit() for t in clean):
        return False, "Tournament IDs must be numbers."
    with state_lock:
        MATCH_TOURNID_FILTER = clean
    if manager:
        manager.save_setting("match_tournid_filter", ",".join(clean))
        socketio.emit('live_updates', {
            "timestamp": datetime.now().strftime('%H:%M:%S'),
            "live_matches": manager.get_latest_data()
        }, to='dashboard')
    return True, ("Showing matches from tournament ID " + ", ".join(clean)) if clean else "Showing matches from all tournaments."


def all_known_matches():
    """Current cached matches plus archived ones, de-duplicated by matchid (staged pre-loads excluded)."""
    if manager is None:
        return []
    # Staged rows are pre-loads from the LTA order of play, not results; their LTA-style
    # names would otherwise show up as extra players alongside the feed's names
    matches = [m for m in manager.get_latest_data() if not m.get('staged')]
    seen = {str(m.get('matchid')) for m in matches}
    for m in filter_match_tournaments(manager.get_archived_matches()):
        if str(m.get('matchid')) not in seen:
            matches.append(m)
    return matches


def _fmt_duration(sec):
    sec = int(sec or 0)
    h, m = sec // 3600, sec % 3600 // 60
    return f"{h}h {m:02d}m" if h else f"{m}m"


def player_event_stats(player_key):
    """
    This-event statistics for one player from our own feed data (cache + archive):
    sets/games, tiebreaks, deciding sets, comebacks, bagels, time on court, plus
    serve stats from any matches scored courtside on /score.
    """
    player_key = manager.resolve_player_key(player_key) if manager else player_key
    keys = {player_key} | set(manager.aliases_of(player_key) if manager else [])
    s = {"matches": 0, "wins": 0, "losses": 0, "sets_won": 0, "sets_lost": 0, "games_won": 0, "games_lost": 0,
         "tiebreaks_won": 0, "tiebreaks_lost": 0, "match_tiebreaks_won": 0, "match_tiebreaks_lost": 0,
         "deciding_won": 0, "deciding_lost": 0, "straight_sets_wins": 0, "comebacks": 0,
         "bagels_given": 0, "bagels_received": 0, "time_on_court_sec": 0, "longest_match_sec": 0, "timed_matches": 0}
    serve = {"aces": 0, "double_faults": 0, "serve_points": 0, "first_serve_in": 0,
             "break_points_won": 0, "break_points": 0, "matches": 0}
    wins_detail = []   # {"score": "6-1 6-0", "conceded": 1, "opponent": ..., "sets": 2}
    partners = {}      # partner name -> [wins, losses]

    for m in all_known_matches():
        side1 = side_player_entries(m.get('player1_full') or m.get('player1'))
        side2 = side_player_entries(m.get('player2_full') or m.get('player2'))
        on1 = any(p['key'] in keys for p in side1)
        on2 = any(p['key'] in keys for p in side2)
        if not (on1 or on2):
            continue
        mine_idx = 1 if on1 else 2

        # Serve stats from courtside scoring, if this match was scored on /score
        state = manager.manual_scores.get(str(m.get('matchid'))) if manager else None
        if state and state.get("log"):
            st = manual_scoring.stats(state).get(mine_idx) or {}
            for k in ("aces", "double_faults", "serve_points", "first_serve_in", "break_points_won", "break_points"):
                serve[k] += st.get(k, 0)
            serve["matches"] += 1

        winner_code = str(m.get('winner') or '').strip()
        if classify_match_status(m) != "COMPLETED" or winner_code not in ("1", "2"):
            continue
        won = winner_code == str(mine_idx)
        s["matches"] += 1
        s["wins" if won else "losses"] += 1
        own_side, opp_side = (side1, side2) if mine_idx == 1 else (side2, side1)
        bios_now = manager.get_all_player_bios() if manager else {}
        name_of = lambda p: (bios_now.get(p['key']) or {}).get('display_name') or _feed_full_name(p['name'])
        opponent = " / ".join(name_of(p) for p in opp_side) or "TBC"
        for partner in (p for p in own_side if p['key'] not in keys):
            rec = partners.setdefault(name_of(partner), [0, 0])
            rec[0 if won else 1] += 1
        line, conceded = [], 0

        set_results = []
        for i in range(1, min(int(m.get('sets_played_count') or 0), MAX_SETS) + 1):
            try:
                a, b = int(m.get(f'set{i}_p1') or 0), int(m.get(f'set{i}_p2') or 0)
            except (TypeError, ValueError):
                continue
            if a == 0 and b == 0:
                continue
            mine, theirs = (a, b) if mine_idx == 1 else (b, a)
            line.append(f"{mine}-{theirs}")
            if max(mine, theirs) < 10:
                conceded += theirs
            set_won = mine > theirs
            set_results.append(set_won)
            s["sets_won" if set_won else "sets_lost"] += 1
            if max(mine, theirs) >= 10:            # match tiebreak played as the deciding "set"
                s["match_tiebreaks_won" if set_won else "match_tiebreaks_lost"] += 1
                continue
            s["games_won"] += mine
            s["games_lost"] += theirs
            if str(m.get(f'set{i}_tb') or '').strip() or {mine, theirs} == {7, 6}:
                s["tiebreaks_won" if set_won else "tiebreaks_lost"] += 1
            if (mine, theirs) == (6, 0):
                s["bagels_given"] += 1
            elif (mine, theirs) == (0, 6):
                s["bagels_received"] += 1

        if won and line:
            wins_detail.append({"score": " ".join(line), "conceded": conceded, "opponent": opponent,
                                "sets": len(line)})
        if set_results:
            lost_sets = set_results.count(False)
            if won and lost_sets == 0:
                s["straight_sets_wins"] += 1
            if won and not set_results[0]:
                s["comebacks"] += 1
            if lost_sets and set_results.count(True) and abs(set_results.count(True) - lost_sets) == 1 \
                    and len(set_results) >= 3:
                s["deciding_won" if won else "deciding_lost"] += 1

        history = manager.get_match_history(str(m.get('matchid'))) if manager else []
        if len(history) >= 2:
            dur = history[-1]["ts"] - history[0]["ts"]
            if 0 < dur < 6 * 3600:
                s["time_on_court_sec"] += dur
                s["longest_match_sec"] = max(s["longest_match_sec"], dur)
                s["timed_matches"] += 1

    games = s["games_won"] + s["games_lost"]
    s["games_pct"] = round(100 * s["games_won"] / games) if games else None
    s["avg_match_sec"] = s["time_on_court_sec"] // s["timed_matches"] if s["timed_matches"] else 0
    s["wins_detail"] = wins_detail
    s["partners"] = {name: {"wins": w, "losses": l} for name, (w, l) in partners.items()}
    if serve["matches"]:
        serve["first_serve_pct"] = round(100 * serve["first_serve_in"] / serve["serve_points"]) if serve["serve_points"] else None
        s["serve"] = serve
    return s


def _times(n):
    return {1: "once", 2: "twice", 3: "three times", 4: "four times"}.get(n, f"{n} times")


def standout_talking_points(s):
    """Eye-catching results this event: repeated scorelines, dominant wins, double bagels, partnerships."""
    points = []
    wins = s.get("wins_detail") or []
    straight = [w for w in wins if w["sets"] >= 2]
    counts = {}
    for w in straight:
        counts[w["score"]] = counts.get(w["score"], 0) + 1
    repeated = sorted((c, sc) for sc, c in counts.items() if c >= 2)
    for c, sc in reversed(repeated):
        points.append(f"Won {sc} {_times(c)} this event.")
    for w in straight:
        if w["score"] == "6-0 6-0":
            points.append(f"Double-bagel win this event: 6-0 6-0 v {w['opponent']}.")
            break
    dominant = [w for w in straight if w["conceded"] <= 2]
    if len(dominant) >= 2 and not (repeated and len(repeated) == 1 and repeated[0][0] == len(dominant)):
        example = min(dominant, key=lambda w: w["conceded"])["score"]
        points.append(f"Has won {len(dominant)} matches dropping two games or fewer this event (e.g. {example}).")
    if straight and len(wins) >= 2:
        best = min(straight, key=lambda w: (w["conceded"], -w["sets"]))
        if best["conceded"] <= 4 and best["score"] != "6-0 6-0":
            points.append(f"Biggest win this event: {best['score']} v {best['opponent']}.")
    for partner, rec in (s.get("partners") or {}).items():
        if rec["wins"] + rec["losses"] >= 2:
            if rec["losses"] == 0:
                points.append(f"Unbeaten with {partner} this event ({rec['wins']}-0).")
            else:
                points.append(f"{rec['wins']}-{rec['losses']} with {partner} this event.")
    return points


def event_talking_points(s, name=""):
    """Commentator sentences from this-event stats (most newsworthy first)."""
    first = (name or "").split(" ")[0] or "They"
    points = standout_talking_points(s)
    if s["matches"] >= 1 and s["losses"] == 0 and s["sets_lost"] == 0 and s["wins"]:
        points.append(f"Yet to drop a set this event ({s['wins']} win{'s' if s['wins'] != 1 else ''}).")
    if s["wins"] and s["games_lost"] <= 4 * s["matches"] and s["games_won"] + s["games_lost"] >= 12:
        points.append(f"Has dropped only {s['games_lost']} games in {s['matches']} match{'es' if s['matches'] != 1 else ''} this event.")
    elif s["games_pct"] is not None and s["matches"]:
        points.append(f"Won {s['games_pct']}% of games this event ({s['games_won']}-{s['games_lost']}).")
    if s["comebacks"]:
        points.append(f"Has come from a set down to win {s['comebacks']} time{'s' if s['comebacks'] != 1 else ''} this event.")
    deciders = s["deciding_won"] + s["deciding_lost"]
    mtb = s["match_tiebreaks_won"] + s["match_tiebreaks_lost"]
    if deciders and deciders != mtb:   # padel deciders are match tiebreaks: reported below
        points.append(f"{s['deciding_won']}-{s['deciding_lost']} in deciding sets this event.")
    if mtb:
        points.append(f"{s['match_tiebreaks_won']}-{s['match_tiebreaks_lost']} in match tiebreaks this event.")
    tbs = s["tiebreaks_won"] + s["tiebreaks_lost"]
    if tbs:
        points.append(f"{s['tiebreaks_won']}-{s['tiebreaks_lost']} in tiebreaks this event.")
    if s["bagels_given"]:
        points.append(f"Handed out {s['bagels_given']} bagel{'s' if s['bagels_given'] != 1 else ''} (6-0 set) this event.")
    if s["timed_matches"]:
        points.append(f"{first} has spent {_fmt_duration(s['time_on_court_sec'])} on court this event"
                      + (f"; longest match {_fmt_duration(s['longest_match_sec'])}." if s["timed_matches"] > 1 else "."))
    sv = s.get("serve")
    if sv and sv["serve_points"] >= 10:
        bits = [f"{sv['aces']} ace{'s' if sv['aces'] != 1 else ''}", f"{sv['double_faults']} double fault{'s' if sv['double_faults'] != 1 else ''}"]
        if sv.get("first_serve_pct") is not None:
            bits.append(f"{sv['first_serve_pct']}% first serves in")
        if sv["break_points"]:
            bits.append(f"{sv['break_points_won']}/{sv['break_points']} break points converted")
        points.append("Courtside stats: " + ", ".join(bits) + ".")
    return points


def compute_player_record(player_key):
    """
    Tournament W/L and per-match results for one player, computed from our
    own cached + archived feed data (no external sources).
    """
    wins = 0
    losses = 0
    results = []

    bios = manager.get_all_player_bios() if manager else {}
    player_key = manager.resolve_player_key(player_key) if manager else player_key
    keys = {player_key} | set(manager.aliases_of(player_key) if manager else [])

    def display(p):
        bio = bios.get(p['key'])
        return bio['display_name'] if bio and bio.get('display_name') else p['name']

    for m in all_known_matches():
        side1 = side_player_entries(m.get('player1_full') or m.get('player1'))
        side2 = side_player_entries(m.get('player2_full') or m.get('player2'))
        on1 = any(p['key'] in keys for p in side1)
        on2 = any(p['key'] in keys for p in side2)
        if not (on1 or on2):
            continue

        status = classify_match_status(m)
        winner_code = str(m.get('winner') or '').strip()
        result = ""
        if status == "COMPLETED" and winner_code in ("1", "2"):
            won = (winner_code == "1" and on1) or (winner_code == "2" and on2)
            result = "W" if won else "L"
            if won:
                wins += 1
            else:
                losses += 1

        own_side, opp_side = (side1, side2) if on1 else (side2, side1)
        results.append({
            "matchid": str(m.get('matchid') or ''),
            "event": str(m.get('tname') or ''),
            "round": str(m.get('matchname') or ''),
            "court": str(m.get('court') or ''),
            "status": status,
            "result": result,
            "partner": " / ".join(display(p) for p in own_side if p['key'] not in keys),
            "opponent": " / ".join(display(p) for p in opp_side) or "TBC",
            "score": match_score_line(m),
            "schedtime": str(m.get('schedtime') or ''),
            "timestamp": m.get('timestamp') or 0
        })

    results.sort(key=lambda r: r['timestamp'], reverse=True)
    return wins, losses, results


def collect_known_players():
    """
    Every individual player seen in the feed (cache + archive), merged with
    saved bios. Returns {player_key: {"name", "country", "has_bio"}}.
    """
    players = {}
    for m in all_known_matches():
        for raw in (m.get('player1_full') or m.get('player1'),
                    m.get('player2_full') or m.get('player2')):
            for p in side_player_entries(raw):
                if p['key'] in ('TBC', 'BYE', ''):
                    continue
                key = manager.resolve_player_key(p['key']) if manager else p['key']
                existing = players.get(key)
                if not existing:
                    players[key] = {"name": p['name'], "country": p['country'], "has_bio": False}
                elif not existing['country'] and p['country']:
                    existing['country'] = p['country']

    if manager:
        for key, bio in manager.get_all_player_bios(include_aliases=False).items():
            entry = players.setdefault(key, {"name": bio.get('display_name') or key, "country": bio.get('country') or '', "has_bio": True})
            entry['has_bio'] = True
            if bio.get('display_name'):
                entry['name'] = bio['display_name']
    return players


# ====================================================================
# Helper: Resolve match for overlays
# ====================================================================
def normalize_court_number(court_value):
    """Extract the numeric court token from a raw court label."""
    court_match = re.search(r"(\d+)", str(court_value or ""))
    return court_match.group(1) if court_match else ""


def court_room(court):
    """Socket.IO room for overlays following one court by its full name (case-insensitive)."""
    return f"court_{str(court or '').strip().lower()}"


def resolve_match(matchid=None, court=None, auto_single_live=False, fallback_any=False):
    """
    Resolve a match object from the cache:

    - If matchid is provided and found → return that.
    - If court is provided, return the best match on that court.
    - Else if auto_single_live=True and exactly ONE live match → return that.
    - Else if fallback_any=True → return first live; if none, first overall.
    - Else → return None.
    """
    if manager is None:
        return None

    all_matches = manager.get_latest_data()

    # Prefer an exact court-name match ("LTA-OC-2"); fall back to the numeric
    # token ("2") for callers that only pass a court number.
    court_token = str(court or '').strip().lower()
    court_number = normalize_court_number(court)

    court_matches = []
    if court_token:
        court_matches = [
            x for x in all_matches
            if str(x.get("court") or '').strip().lower() == court_token
        ]
    if not court_matches and court_number:
        court_matches = [
            x for x in all_matches
            if normalize_court_number(x.get("court")) == court_number
        ]

    if court_token or court_number:
        if court_matches:
            # Same rule as the vMix feed, so overlays and vMix always agree
            return pick_court_match(court_matches)

    # 1) Explicit matchid (a staged match's id follows it once TennisTicker carries it)
    if matchid:
        m = next((x for x in all_matches if str(x.get("matchid")) == str(matchid)), None)
        if m is None:
            alias = staged_match_alias(matchid)
            m = next((x for x in all_matches if str(x.get("matchid")) == alias), None) if alias else None
        if m:
            return m

    # 2) Consider live matches
    live = [
        x for x in all_matches
        if any(k in str(x.get("matchstatus", "")).upper() for k in VMIX_LIVE_KEYWORDS)
    ]

    if auto_single_live:
        if len(live) == 1:
            return live[0]
        # If multiple live, we return None (so you deliberately pick a matchid)
        if len(live) > 1 and not fallback_any:
            return None

    if fallback_any:
        if live:
            return live[0]
        if all_matches:
            return all_matches[0]

    return None


# ====================================================================
# Flask API Endpoints
# ====================================================================

def update_tournament_id(new_tour_id):
    """Validate and update the tracked tournament id in a thread-safe way."""
    global CURRENT_TOURNAMENT_ID

    candidate = (new_tour_id or "").strip()
    if not candidate.isdigit():
        return False, "Tournament ID must be a numeric value.", 400

    with state_lock:
        if candidate != CURRENT_TOURNAMENT_ID:
            print(f"\n*** TOURNAMENT ID CHANGED: {CURRENT_TOURNAMENT_ID} -> {candidate} ***\n")
            CURRENT_TOURNAMENT_ID = candidate

    if manager:
        manager.save_setting("tournament_id", candidate)

    return True, f"Scraper is now tracking Tournament ID: {candidate}", 200


def get_live_stream_config():
    """Read stream layout settings from persisted config (with safe defaults)."""
    stream_count = DEFAULT_STREAM_COUNT
    stream_layout = DEFAULT_STREAM_LAYOUT
    stream_courts = DEFAULT_STREAM_COURTS.copy()
    stream_urls = DEFAULT_STREAM_URLS.copy()

    if manager:
        settings = manager.get_all_settings()

        count_raw = settings.get("stream_count")
        try:
            if count_raw is not None:
                stream_count = int(count_raw)
        except (TypeError, ValueError):
            pass

        layout_raw = (settings.get("stream_layout") or "").strip().lower()
        if layout_raw in ALLOWED_STREAM_LAYOUTS:
            stream_layout = layout_raw

        for idx in range(MAX_STREAM_SLOTS):
            # A saved blank means "No court assigned" - it must not fall back to the default court
            if f"stream_court_{idx + 1}" in settings:
                stream_courts[idx] = (settings.get(f"stream_court_{idx + 1}") or "").strip()
            saved_url = (settings.get(f"stream_url_{idx + 1}") or "").strip()
            if saved_url:
                stream_urls[idx] = saved_url

    stream_count = max(1, min(MAX_STREAM_SLOTS, int(stream_count)))
    if stream_layout not in ALLOWED_STREAM_LAYOUTS:
        stream_layout = DEFAULT_STREAM_LAYOUT

    return {
        "stream_count": stream_count,
        "stream_layout": stream_layout,
        "stream_courts": stream_courts,
        "stream_urls": stream_urls,
    }


def pinned_courts_for_display():
    """
    Courts listed first on Commentary / Schedule / API Links: the courts of the live
    stream panels in use, resolved to real court names ("1" -> "LTA-OC-1", "LTA-IC-1").
    Pins with no matching court are ignored; Config can switch pinning off.
    """
    if manager is None or (manager.get_setting("pin_stream_courts") or "1") == "0":
        return []
    config = get_live_stream_config()
    numbers = [c for c in config["stream_courts"][:config["stream_count"]] if c]
    courts = sorted({str(m.get("court") or "").strip() for m in manager.get_latest_data() if m.get("court")},
                    key=court_sort_key)
    pinned = []
    for n in numbers:
        for c in courts:
            if (c == n or normalize_court_number(c) == n) and c not in pinned:
                pinned.append(c)
    return pinned


def get_available_court_numbers():
    """Return sorted court numbers inferred from cached matches for config dropdowns."""
    default_numbers = sorted({int(c) for c in DEFAULT_STREAM_COURTS if c.isdigit()})
    numbers = set(default_numbers)

    if not manager:
        return [str(n) for n in sorted(numbers)]

    try:
        all_matches = manager.get_latest_data()
        for match in all_matches:
            court_raw = str(match.get("court") or "")
            court_match = re.search(r"(\d+)", court_raw)
            if court_match:
                numbers.add(int(court_match.group(1)))
    except Exception as e:
        print(f"Error collecting court numbers for config: {e}")

    return [str(n) for n in sorted(numbers)]


def save_live_stream_config_from_form(form):
    """Validate and persist stream layout settings from the config page."""
    if not manager:
        return False, "Stream settings can only be saved while the scraper manager is running."

    count_raw = (form.get("stream_count") or "").strip()
    layout_raw = (form.get("stream_layout") or "").strip().lower()

    if not count_raw.isdigit():
        return False, "Stream count must be a numeric value between 1 and 4."

    stream_count = int(count_raw)
    if stream_count < 1 or stream_count > MAX_STREAM_SLOTS:
        return False, "Stream count must be between 1 and 4."

    if layout_raw not in ALLOWED_STREAM_LAYOUTS:
        return False, "Invalid layout selected."

    stream_courts = []
    stream_urls = []
    for idx in range(MAX_STREAM_SLOTS):
        raw_court = (form.get(f"stream_court_{idx + 1}") or "").strip()
        if raw_court and not raw_court.isdigit():
            return False, f"Court selection for stream {idx + 1} must be numeric."
        stream_courts.append(raw_court)

        raw_url = (form.get(f"stream_url_{idx + 1}") or "").strip()
        if raw_url:
            parsed = urlparse(raw_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return False, f"Stream {idx + 1} URL must be a valid http(s) URL."
        stream_urls.append(raw_url)

    manager.save_setting("stream_count", str(stream_count))
    manager.save_setting("stream_layout", layout_raw)
    for idx, court_value in enumerate(stream_courts, start=1):
        manager.save_setting(f"stream_court_{idx}", court_value)
    for idx, url_value in enumerate(stream_urls, start=1):
        manager.save_setting(f"stream_url_{idx}", url_value)

    return True, "Saved stream layout, court assignments and stream URLs."


# ====================================================================
# Bug overlay appearance (edited via /caspar/bug/editor)
# ====================================================================

BUG_STYLE_SETTING_KEY = "bug_style"
BUG_CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")
HEX_COLOR_PATTERN = re.compile(r'^#[0-9A-Fa-f]{6}$')

DEFAULT_BUG_STYLE = {
    "corner": "bottom-left",
    "offset_x": 28,
    "offset_y": 32,
    "row_bg": "#f2f2f2",        # score row background (sampled from broadcast reference)
    "row_opacity": 100,         # percent
    "text_color": "#051b4a",    # player names / set scores (LTA navy)
    "accent_color": "#051b4a",  # logo panel + current-game box background
    "game_text_color": "#ffffff",
    "set_win_color": "#3ddc84",
    "serve_ball_color": "#9db300",  # serve ball (a deeper optic yellow, outlined in the text colour)
    "show_game_box": True,      # untick for matches without live point scoring
    "show_match_time": False,   # time played beside the score ("MATCH TIME 06:37")
    "match_time_label": "Match time",
    "show_situation": True,     # strip under the score: "2ND SET POINT", "7 POINT TIE-BREAK"
}


def _hex_to_rgb(hex_color, fallback=(0, 0, 0)):
    h = str(hex_color or '').lstrip('#')
    if len(h) != 6:
        return fallback
    try:
        return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
    except ValueError:
        return fallback


def get_bug_style(overrides=None):
    """
    Bug appearance settings merged over defaults, plus derived CSS values.
    overrides: unsaved values from the editor's live preview (validated like saved ones).
    """
    style = dict(DEFAULT_BUG_STYLE)
    if manager:
        raw = manager.get_setting(BUG_STYLE_SETTING_KEY)
        if raw:
            try:
                saved = json.loads(raw)
                style.update({k: v for k, v in saved.items() if k in DEFAULT_BUG_STYLE})
            except (ValueError, TypeError) as e:
                print(f"Ignoring invalid saved bug style: {e}")
    if isinstance(overrides, dict):
        style.update({k: v for k, v in overrides.items() if k in DEFAULT_BUG_STYLE})

    # Coercion / clamping
    try:
        style['offset_x'] = max(0, min(1800, int(style['offset_x'])))
        style['offset_y'] = max(0, min(1000, int(style['offset_y'])))
        style['row_opacity'] = max(0, min(100, int(style['row_opacity'])))
    except (TypeError, ValueError):
        style['offset_x'], style['offset_y'], style['row_opacity'] = 60, 60, 90
    if style['corner'] not in BUG_CORNERS:
        style['corner'] = "top-left"
    for key in ("row_bg", "text_color", "accent_color", "game_text_color", "set_win_color", "serve_ball_color"):
        if not HEX_COLOR_PATTERN.match(str(style[key])):
            style[key] = DEFAULT_BUG_STYLE[key]
    style['show_game_box'] = bool(style['show_game_box'])
    style['show_match_time'] = style['show_match_time'] in (True, 1, "1", "on", "true")
    style['show_situation'] = style['show_situation'] in (True, 1, "1", "on", "true")
    style['match_time_label'] = str(style['match_time_label'] or '').strip()[:24]

    # Derived CSS
    r, g, b = _hex_to_rgb(style['row_bg'], (238, 241, 246))
    style['row_bg_rgba'] = f"rgba({r},{g},{b},{style['row_opacity'] / 100:.2f})"
    sr, sg, sb = _hex_to_rgb(style['set_win_color'], (61, 220, 132))
    style['set_win_bg_rgba'] = f"rgba({sr},{sg},{sb},0.25)"
    style['set_win_border_rgba'] = f"rgba({sr},{sg},{sb},0.9)"

    x, y = style['offset_x'], style['offset_y']
    style['position_css'] = {
        "top-left": f"top:{y}px;left:{x}px;right:auto;bottom:auto;",
        "top-right": f"top:{y}px;right:{x}px;left:auto;bottom:auto;",
        "bottom-left": f"bottom:{y}px;left:{x}px;right:auto;top:auto;",
        "bottom-right": f"bottom:{y}px;right:{x}px;left:auto;top:auto;",
    }[style['corner']]
    return style


def save_bug_style_from_form(form):
    """Validate and persist bug appearance settings from the editor page."""
    if not manager:
        return False, "Bug style can only be saved while the scraper manager is running."

    style = {}
    corner = (form.get('corner') or '').strip()
    if corner not in BUG_CORNERS:
        return False, "Invalid corner selection."
    style['corner'] = corner

    for key, limit in (("offset_x", 1800), ("offset_y", 1000), ("row_opacity", 100)):
        raw = (form.get(key) or '').strip()
        if not raw.lstrip('-').isdigit():
            return False, f"{key.replace('_', ' ').title()} must be a number."
        style[key] = max(0, min(limit, int(raw)))

    for key in ("row_bg", "text_color", "accent_color", "game_text_color", "set_win_color", "serve_ball_color"):
        raw = (form.get(key) or '').strip()
        if not HEX_COLOR_PATTERN.match(raw):
            return False, f"{key.replace('_', ' ').title()} must be a hex colour like #0e1f4d."
        style[key] = raw

    style['show_game_box'] = bool(form.get('show_game_box'))
    style['show_match_time'] = bool(form.get('show_match_time'))
    style['show_situation'] = bool(form.get('show_situation'))
    style['match_time_label'] = (form.get('match_time_label') or '').strip()[:24]

    manager.save_setting(BUG_STYLE_SETTING_KEY, json.dumps(style))
    return True, "Bug style saved - overlays pick it up on their next (re)load."


BUG_LOGO_MEDIA_NAME = "bug_logo"
BUG_LOGO_MAX_BYTES = 5 * 1024 * 1024
IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _image_type(payload):
    """MIME type from the file's first bytes (not its name), or None if it isn't a supported image."""
    for signature, mime in IMAGE_SIGNATURES:
        if payload.startswith(signature):
            return mime
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def get_bug_logo_url():
    """Return the uploaded bug logo URL if one has been configured."""
    if not manager:
        return None

    version = manager.get_media_version(BUG_LOGO_MEDIA_NAME)
    if version:
        return url_for("media_file", name=BUG_LOGO_MEDIA_NAME, v=version)

    # Logos uploaded before they were stored in the database
    logo_filename = (manager.get_setting(BUG_LOGO_SETTING_KEY) or "").strip()
    if not logo_filename:
        return None

    logo_path = os.path.join(app.root_path, BUG_LOGO_UPLOAD_DIR, logo_filename)
    if not os.path.exists(logo_path):
        return None

    return url_for("static", filename=f"uploads/caspar_bug/{logo_filename}")


def vmix_logo_url():
    """
    Absolute URL of the logo saved on /config, for vMix (title image fields bound to a
    Data Source column load the image from this URL), or "" when none is set. The ?v=
    version changes on every upload, so vMix fetches the new image when it is replaced.
    Uses the address vMix itself called, so it works on both the public site and the LAN.
    """
    path = get_bug_logo_url()
    if not path:
        return ""
    # Behind nginx the app sees plain HTTP; nginx passes the original scheme on
    scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme).split(",")[0].strip()
    return f"{scheme}://{request.host}{path}"


def save_bug_logo_upload(uploaded_file):
    """
    Persist an uploaded logo for the Caspar bug overlay. Stored in the database
    (not the app folder), so it works with read-only mounts and survives redeploys.
    """
    if not manager:
        return False, "Logo uploads require the scraper manager to be running."

    if uploaded_file is None or not uploaded_file.filename:
        return False, "Choose a logo image to upload."

    try:
        payload = uploaded_file.read(BUG_LOGO_MAX_BYTES + 1)
    except Exception as e:
        print(f"Error reading uploaded logo: {e}")
        return False, "Could not read the uploaded file - try again."

    if not payload:
        return False, "That file is empty."
    if len(payload) > BUG_LOGO_MAX_BYTES:
        return False, "Logo must be 5 MB or smaller."

    content_type = _image_type(payload)
    if not content_type:
        return False, "Logo must be a PNG, JPG, GIF or WEBP image."

    if not manager.save_media(BUG_LOGO_MEDIA_NAME, content_type, payload):
        return False, "Could not save the logo - check the server logs."
    return True, "Saved bug logo image."


# ====================================================================
# Match graphics: bumper, score card, winner (edited via /caspar/gfx/editor)
# ====================================================================

GFX_STYLE_SETTING_KEY = "gfx_style"
GFX_BUMPER_MEDIA_NAME = "gfx_bumper"
# player1 / player2: name lower third for one side; commentator: a name typed in on /control
GFX_KINDS = ("bumper", "scorecard", "winner", "player1", "player2", "commentator")
COMMENTATOR_SETTING_KEY = "gfx_commentators"   # {court: {"name": ..., "role": ...}}
COMMENTATOR_DEFAULT_ROLE = "Commentator"
GFX_FONTS = {
    # key: (CSS family, Google Fonts family or None)
    "oswald": ("'Oswald', 'Arial Narrow', sans-serif", "Oswald:wght@300;400;500;600;700"),
    "bebas": ("'Bebas Neue', 'Arial Narrow', sans-serif", "Bebas+Neue"),
    "barlow": ("'Barlow Condensed', 'Arial Narrow', sans-serif", "Barlow+Condensed:wght@400;500;600;700"),
    "anton": ("'Anton', 'Arial Narrow', sans-serif", "Anton"),
    "system": ("system-ui, -apple-system, 'Segoe UI', sans-serif", None),
}

DEFAULT_GFX_STYLE = {
    "panel_color": "#0b1a3c",     # the two sliding sides
    "panel_opacity": 100,         # percent
    "accent_color": "#2f63e0",    # the bars along the outer edges
    "text_color": "#ffffff",      # names, scores
    "sub_text_color": "#ffffff",  # match name, set headers, "WINNER"
    "font": "oswald",
    "uppercase": True,
    "width": 1500,                # px on the 1920x1080 canvas
    "height": 120,                # px, bumper and winner panels
    "bottom": 90,                 # px from the bottom of the screen
    "split": 50,                  # percent: where the two sides meet
    "step": 14,                   # px the right side sits higher than the left
    "bar": 8,                     # px accent bar thickness (0 = none)
    "logo_height": 64,            # px
    "name_size": 40,              # px
    "speed": 100,                 # percent of the normal animation time
    "show_flags": False,
    "winner_score": False,        # final score beside the winner's name
    "scorecard_logo": True,       # logo at the left of the score card
    # Score card table
    "sc_row_color": "#173a8c",    # band behind each player's name
    "sc_set_color": "#10285e",    # set score cells
    "sc_current_color": "#2f63e0",  # the set being played
    "sc_line_color": "#ffffff",   # lines between rows and cells
    "sc_line": 2,                 # px line thickness (0 = none)
    "sc_country": True,           # country code after the name
    "sc_seeds": True,             # seed after the country (from the LTA order of play)
    "sc_server": True,            # marker beside the player serving
    "sc_match_time": True,        # "Match time 47 mins" along the bottom
    "sc_court": True,             # court name under the image
    "sc_set_times": "elapsed",    # minutes above each finished set: "elapsed" (match time when it ended),
                                  # "duration" (how long that set took) or "off"
    # End of match (automatic, court overlay page): the bug holds the final score, goes off,
    # the winner graphic comes on, then the score card (0 = no score card)
    "end_bug_hold": 5,            # seconds the bug stays on after the winning point
    "end_scorecard_after": 10,    # seconds after the winner graphic before the score card replaces it
}
GFX_SET_TIME_MODES = ("elapsed", "duration", "off")
GFX_INT_LIMITS = {
    "panel_opacity": (0, 100), "width": (600, 1880), "height": (60, 300), "bottom": (0, 900),
    "split": (25, 75), "step": (0, 80), "bar": (0, 40), "logo_height": (20, 200),
    "name_size": (16, 90), "speed": (25, 400), "sc_line": (0, 6),
    "end_bug_hold": (0, 60), "end_scorecard_after": (0, 300),
}
GFX_COLOUR_KEYS = ("panel_color", "accent_color", "text_color", "sub_text_color",
                   "sc_row_color", "sc_set_color", "sc_current_color", "sc_line_color")
GFX_BOOL_KEYS = ("uppercase", "show_flags", "winner_score", "scorecard_logo",
                 "sc_country", "sc_seeds", "sc_server", "sc_match_time", "sc_court")


def _clean_gfx_style(values):
    """Merge values over the defaults, clamping numbers and dropping invalid colours/fonts."""
    style = dict(DEFAULT_GFX_STYLE)
    for key, value in (values or {}).items():
        if key not in DEFAULT_GFX_STYLE:
            continue
        if key in GFX_INT_LIMITS:
            try:
                lo, hi = GFX_INT_LIMITS[key]
                style[key] = max(lo, min(hi, int(value)))
            except (TypeError, ValueError):
                pass
        elif key in GFX_COLOUR_KEYS:
            if HEX_COLOR_PATTERN.match(str(value)):
                style[key] = str(value)
        elif key in GFX_BOOL_KEYS:
            style[key] = value in (True, 1, "1", "on", "true")
        elif key == "font" and value in GFX_FONTS:
            style[key] = value
        elif key == "sc_set_times" and value in GFX_SET_TIME_MODES:
            style[key] = value
    return style


def get_gfx_style(overrides=None):
    """Saved graphics style (plus unsaved preview overrides), with the font's CSS family."""
    saved = {}
    if manager:
        raw = manager.get_setting(GFX_STYLE_SETTING_KEY)
        if raw:
            try:
                saved = json.loads(raw) or {}
            except (ValueError, TypeError) as e:
                print(f"Ignoring invalid saved graphics style: {e}")
    if isinstance(overrides, dict):
        saved = {**saved, **overrides}
    return _clean_gfx_style(saved)


def gfx_fonts_url():
    """One Google Fonts stylesheet for every font choice, so the live preview can switch instantly."""
    families = "&".join(f"family={g}" for _, g in GFX_FONTS.values() if g)
    return f"https://fonts.googleapis.com/css2?{families}&display=block"


def save_gfx_style_from_form(form):
    if not manager:
        return False, "Graphics style can only be saved while the scraper manager is running."
    values = {k: form.get(k) for k in DEFAULT_GFX_STYLE if k not in GFX_BOOL_KEYS}
    values.update({k: bool(form.get(k)) for k in GFX_BOOL_KEYS})
    for key in GFX_COLOUR_KEYS:
        if not HEX_COLOR_PATTERN.match(str(values.get(key) or '')):
            return False, f"{key.replace('_', ' ').capitalize()} must be a hex colour like #0b1a3c."
    manager.save_setting(GFX_STYLE_SETTING_KEY, json.dumps(_clean_gfx_style(values)))
    return True, "Graphics style saved - open graphics pick it up on their next show."


def get_gfx_bumper_url():
    """The uploaded bumper image (logo for bumper, score card and winner); falls back to the bug logo."""
    if manager:
        version = manager.get_media_version(GFX_BUMPER_MEDIA_NAME)
        if version:
            return url_for("media_file", name=GFX_BUMPER_MEDIA_NAME, v=version)
    return get_bug_logo_url()


def save_gfx_bumper_upload(uploaded_file):
    if not manager:
        return False, "Image uploads need the scraper manager to be running."
    if uploaded_file is None or not uploaded_file.filename:
        return False, "Choose an image to upload."
    payload = uploaded_file.read(BUG_LOGO_MAX_BYTES + 1)
    if not payload:
        return False, "That file is empty."
    if len(payload) > BUG_LOGO_MAX_BYTES:
        return False, "The image must be 5 MB or smaller."
    content_type = _image_type(payload)
    if not content_type:
        return False, "The image must be a PNG, JPG, GIF or WEBP."
    if not manager.save_media(GFX_BUMPER_MEDIA_NAME, content_type, payload):
        return False, "Could not save the image - check the server logs."
    return True, "Saved the bumper image."


# A made-up match for previews when no court is chosen (or the court has no match)
SAMPLE_MATCH = {
    "matchid": "sample", "court": "Court 1", "matchname": "Mens Singles - Group A - Round 2",
    "tname": "Sample Tournament", "matchstatus": "IN PROGRESS", "sample": True,
    "player1": "TAYLOR, Alex", "player2": "MORGAN, Sam",
    "player1_full": "TAYLOR, Alex (GBR)", "player2_full": "MORGAN, Sam (GBR)",
    "set1_p1": "6", "set1_p2": "4", "set1_tb": "", "set2_p1": "4", "set2_p2": "3", "set2_tb": "",
    "sets_played_count": 2, "game1": "30", "game2": "15", "player2serve": "1",
    "winner": "", "winner_name": "", "seed1": "1", "seed2": "",
    "clock_start": 0, "clock_end": 0,   # the page runs a made-up 47 minutes for the sample
    "set_ends": [],                     # ...with the first set ending at 38 minutes
}

@app.route('/media/<name>', methods=['GET'])
def media_file(name):
    """Serve an image stored in the database. Links carry ?v=<version>, so it can be cached hard."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503
    found = manager.get_media(name)
    if not found:
        return jsonify({"error": "Not found."}), 404
    content_type, payload, version = found
    response = make_response(payload)
    response.headers['Content-Type'] = content_type
    response.headers['Cache-Control'] = 'public, max-age=31536000, immutable' if request.args.get('v') \
        else 'no-cache'
    response.headers['ETag'] = f'"{name}-{version}"'
    return response

@app.route('/', methods=['GET'])
def index():
    """API Index: Renders the static HTML page with SocketIO connection for live updates."""
    with state_lock:
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL

    base_url = request.url_root.rstrip('/')

    response = make_response(render_template(
        'index.html', tournament_id=tour_id, scrape_interval=interval, base_url=base_url
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/live_matches')
def live_matches():
    """Live matches page: displays current playing matches, falls back to upcoming when no live matches."""
    with state_lock:
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL

    stream_config = get_live_stream_config()

    response = make_response(render_template(
        'live_matches.html',
        tournament_id=tour_id,
        scrape_interval=interval,
        stream_config=stream_config
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/results')
def results():
    """Results page: displays all completed matches."""
    with state_lock:
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL

    response = make_response(render_template('results.html', tournament_id=tour_id, scrape_interval=interval))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/api_links')
def api_links_page():
    """Copy/paste API and overlay links, grouped per court (pinned courts shown first)."""
    response = make_response(render_template('api_links.html', pinned_courts=pinned_courts_for_display()))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/stats')
def stats_page():
    """Commentary screen: live match stats for commentators, optionally focused on one court."""
    court = (request.args.get('court') or '').strip()

    pinned_courts = pinned_courts_for_display()

    with state_lock:
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL

    response = make_response(render_template(
        'stats.html',
        court=court,
        pinned_courts=pinned_courts,
        tournament_id=tour_id,
        scrape_interval=interval
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/help')
def help_page():
    # The vMix serve script is shown from vmix/scripting itself, so the copy here never goes stale
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vmix", "scripting"), encoding="utf-8") as f:
            vmix_script = f.read()
    except OSError:
        vmix_script = "' The vMix script file (vmix/scripting) is missing from this server."
    return render_template("help.html", vmix_script=vmix_script)


@app.route('/health')
def health_check():
    """Lightweight health endpoint for load balancers and App Runner health checks."""
    return jsonify({"status": "ok"}), 200


def admin_required(f):
    """Redirect to the admin login page unless this session is authenticated."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("admin_authenticated"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return wrapper


@app.route('/config', methods=['GET', 'POST'])
@admin_required
def config_page():
    """Configuration page for runtime settings such as tournament id."""
    global RESULT_HOLD_MINUTES
    message = None
    error = None

    if request.method == 'POST':
        form_name = (request.form.get('form_name') or '').strip().lower()

        if form_name == 'stream_settings':
            ok, msg = save_live_stream_config_from_form(request.form)
            if ok:
                message = msg
            else:
                error = msg
        elif form_name == 'bug_logo':
            ok, msg = save_bug_logo_upload(request.files.get('bug_logo'))
            if ok:
                message = msg
            else:
                error = msg
        elif form_name == 'pin_courts':
            on = request.form.get('pin') == '1'
            if manager:
                manager.save_setting("pin_stream_courts", "1" if on else "0")
            message = ("Stream courts are listed first on Commentary, Schedule and API Links."
                       if on else "Courts are listed in normal order everywhere (no pinned courts).")
        elif form_name == 'result_hold':
            try:
                minutes = max(0, min(120, int(request.form.get('minutes', '5'))))
                RESULT_HOLD_MINUTES = minutes
                if manager:
                    manager.save_setting("result_hold_minutes", str(minutes))
                message = (f"Finished matches stay on air for {minutes} minute(s), or until the next match on the court goes live."
                           if minutes else "Courts move to their next match as soon as a match finishes.")
            except ValueError:
                error = "Enter a number of minutes."
        elif form_name == 'lta_schedule':
            ok, msg = refresh_lta_schedule(request.form.get('lta_url', '').strip() or None)
            if ok:
                # The same address drives the player import: new tournament = full import, else top up
                last = lta_players_last_import()
                tid = lta_schedule.get("tournament_id")
                if start_lta_player_import(tid, incremental=last.get("tournament_id") == tid):
                    msg += " Importing the players from LTA in the background (progress below)."
                message = msg
            else:
                error = msg
        elif form_name == 'lta_auto_stage':
            lta_stage_prefs["auto"] = request.form.get('auto') == '1'
            if request.form.get('reset_skipped') == '1':
                lta_stage_prefs["skipped"] = []
            save_lta_schedule()
            notify_schedule_changed()
            message = ("Auto-staging on: today's matches with a court are ready to score."
                       if lta_stage_prefs["auto"] else "Auto-staging off: only matches you stage are pre-loaded.")
        elif form_name == 'lta_court_map':
            manual = {}
            for lta_court, tt_court in zip(request.form.getlist('lta_court'), request.form.getlist('tt_court')):
                if lta_court.strip() and tt_court.strip():
                    manual[lta_court.strip()] = tt_court.strip()
            lta_court_map["manual"] = manual
            save_lta_schedule()
            message = f"Saved {len(manual)} court mapping override(s)."
        elif form_name == 'court_names':
            names = {}
            for tt_court, name in zip(request.form.getlist('court'), request.form.getlist('court_name')):
                tt_court, name = tt_court.strip(), re.sub(r"\s+", " ", name).strip()[:40]
                if tt_court and name:
                    names[tt_court] = name
            court_names.clear()
            court_names.update(names)
            if manager:
                manager.save_setting("court_names", json.dumps(court_names))
            message = (f"Saved {len(names)} court name(s); screens show them within a few seconds."
                       if names else "Court names cleared: screens use the automatic names.")
        elif form_name == 'umpire_balls':
            # One plan per tournament listed; '-' = not set. Tournaments not on the form keep theirs.
            plans = umpire_ball_plans()
            for key, plan in zip(request.form.getlist('ball_key'), request.form.getlist('ball_plan')):
                key = str(key).strip()[:120]
                if not key:
                    continue
                if plan in UMPIRE_BALL_PLANS:
                    plans[key] = plan
                else:
                    plans.pop(key, None)
            if manager:
                manager.save_setting(UMPIRE_BALLS_SETTING, json.dumps(plans))
            message = "Ball changes saved. The umpire app shows them at the coin toss of each new match."
        elif form_name == 'match_tournid_filter':
            # The feed tournament ID itself is only changeable on /admin
            picked = request.form.getlist('match_tournid')
            picked += re.split(r'[\s,]+', request.form.get('match_tournid_extra', ''))
            ok, msg = update_match_tournid_filter(picked)
            if ok:
                message = msg
            else:
                error = msg

    with state_lock:
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL
        match_filter = list(MATCH_TOURNID_FILTER)

    stream_config = get_live_stream_config()
    available_courts = get_available_court_numbers()
    bug_logo_url = get_bug_logo_url()
    # Tournaments with matches now (feed and staged), each with its ball change plan
    ball_plans = umpire_ball_plans()
    ball_tournaments = {}
    for m in (manager.get_latest_data(all_tournaments=True) if manager else []):
        key = tournament_key(m)
        if not key:
            continue
        row = ball_tournaments.setdefault(key, {"key": key, "tournid": str(m.get('tournid') or '').strip(),
                                                "tname": str(m.get('tname') or '').strip(), "count": 0,
                                                "plan": ball_plans.get(key, '-')})
        row["count"] += 1

    response = make_response(render_template(
        'config.html',
        ball_tournaments=sorted(ball_tournaments.values(), key=lambda r: (r["tname"].lower(), r["key"])),
        ball_default=ball_plans.get(UMPIRE_BALLS_DEFAULT_KEY, '-'),
        ball_default_key=UMPIRE_BALLS_DEFAULT_KEY,
        tournament_id=tour_id,
        match_tournid_filter=match_filter,
        result_hold_minutes=RESULT_HOLD_MINUTES,
        pin_stream_courts=(manager.get_setting("pin_stream_courts") or "1") != "0" if manager else True,
        pinned_now=pinned_courts_for_display(),
        feed_tournaments=feed_tournaments(),
        lta_schedule_info={
            "url": lta_schedule.get("url") or "",
            "count": len(lta_schedule.get("matches") or []),
            "linked": sum(1 for m in lta_schedule.get("matches") or [] if m.get("tt_matchid")),
            "fetched": datetime.fromtimestamp(lta_schedule["fetched_at"]).strftime('%Y-%m-%d %H:%M')
            if lta_schedule.get("fetched_at") else "",
            "error": lta_schedule.get("error") or "",
            "refresh_min": LTA_SCHEDULE_REFRESH_MIN,
            "auto_stage": lta_stage_prefs.get("auto", True),
            "auto_count": sum(1 for s in effective_staged().values() if s.get("auto")),
            "skipped_count": len(lta_stage_prefs.get("skipped") or []),
            "tournament_name": lta_schedule.get("tournament_name") or "",
            "players": lta_players_info(),
        },
        lta_courts=[
            {"lta": c, "learned": lta_court_map["learned"].get(c, ""), "manual": lta_court_map["manual"].get(c, "")}
            for c in sorted({m["lta_court"] for m in lta_schedule.get("matches") or [] if m.get("lta_court")})
        ],
        tt_courts=sorted({str(m.get("court")) for m in (manager.get_latest_data(all_tournaments=True) if manager else [])
                          if m.get("court")}, key=court_sort_key),
        # Every court screens can show (feed and staged), with the name they show now
        screen_courts=[
            {"court": c, "custom": court_names.get(c, ""), "auto": auto_court_name(c)}
            for c in sorted({str(m.get("court")).strip() for m in (manager.get_latest_data() if manager else []) if m.get("court")}
                            | set(court_names), key=court_sort_key)
        ],
        scrape_interval=interval,
        stream_config=stream_config,
        available_courts=available_courts,
        bug_logo_url=bug_logo_url,
        message=message,
        error=error
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


# ====================================================================
# Admin (login-protected feed credential settings)
# ====================================================================

USERID_PATTERN = re.compile(r'^[A-Za-z0-9]{1,64}$')
CONTRACT_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    """Admin login. Requires the ADMIN_PASSWORD environment variable to be set."""
    error = None

    if not ADMIN_PASSWORD:
        return render_template('admin_login.html', error=None, admin_disabled=True)

    if session.get("admin_authenticated"):
        return redirect(url_for("admin_page"))

    if request.method == 'POST':
        password = request.form.get('password', '')
        if hmac.compare_digest(password, ADMIN_PASSWORD):
            session.permanent = True
            session['admin_authenticated'] = True
            return redirect(url_for("admin_page"))
        # Small fixed delay to slow down brute-force attempts
        time.sleep(0.5)
        error = "Incorrect password."

    return render_template('admin_login.html', error=error, admin_disabled=False)


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    session.pop('admin_authenticated', None)
    return redirect(url_for("admin_login"))


@app.route('/admin', methods=['GET', 'POST'])
@admin_required
def admin_page():
    """Admin page: change the TennisTicker userid/contract and tournament id at runtime."""
    global TT_USERID, TT_CONTRACT

    message = None
    error = None

    if request.method == 'POST':
        new_userid = request.form.get('tt_userid', '').strip()
        new_contract = request.form.get('tt_contract', '').strip()
        new_tournid = request.form.get('tournament_id', '').strip()

        if not USERID_PATTERN.match(new_userid):
            error = "User ID must be 1-64 letters or digits."
        elif not CONTRACT_PATTERN.match(new_contract):
            error = "Contract must be 1-64 letters, digits, hyphens or underscores."
        else:
            changed = []
            with state_lock:
                if new_userid != TT_USERID:
                    print(f"\n*** TT USERID CHANGED: {TT_USERID} -> {new_userid} ***\n")
                    TT_USERID = new_userid
                    changed.append("User ID")
                if new_contract != TT_CONTRACT:
                    print(f"\n*** TT CONTRACT CHANGED: {TT_CONTRACT} -> {new_contract} ***\n")
                    TT_CONTRACT = new_contract
                    changed.append("Contract")

            if manager:
                manager.save_setting("tt_userid", new_userid)
                manager.save_setting("tt_contract", new_contract)

            if new_tournid:
                ok, msg, _status = update_tournament_id(new_tournid)
                if ok:
                    changed.append("Tournament ID")
                else:
                    error = msg

            if error is None:
                if changed:
                    message = f"Saved: {', '.join(changed)}. The scraper uses the new values on its next fetch."
                    if manager is None:
                        message += " (Warning: scraper disabled, values not persisted to DB.)"
                else:
                    message = "No changes made."

    flash = session.pop('admin_flash', None)   # set by the polling controls (post/redirect/get)
    flash_error = session.pop('admin_flash_error', None)
    if flash and not message and not error:
        message = flash
    if flash_error and not error:
        error = flash_error

    with state_lock:
        current_userid = TT_USERID
        current_contract = TT_CONTRACT
        tour_id = CURRENT_TOURNAMENT_ID
        interval = SCRAPE_INTERVAL
        polling = FEED_POLLING_ENABLED
        polling_changed_at = FEED_POLLING_CHANGED_AT
        interval_override = SCRAPE_INTERVAL_OVERRIDE
        feed_interval = FEED_SUGGESTED_INTERVAL
        feed_interval_at = FEED_SUGGESTED_AT

    response = make_response(render_template(
        'admin.html',
        tt_userid=current_userid,
        tt_contract=current_contract,
        tournament_id=tour_id,
        scrape_interval=interval,
        feed_polling=polling,
        interval_override=interval_override,
        feed_interval=feed_interval,
        feed_interval_at=(datetime.fromtimestamp(feed_interval_at).strftime('%Y-%m-%d %H:%M')
                          if feed_interval_at else None),
        interval_min=SCRAPE_INTERVAL_MIN,
        interval_max=SCRAPE_INTERVAL_MAX,
        feed_polling_changed=(datetime.fromtimestamp(polling_changed_at).strftime('%Y-%m-%d %H:%M')
                              if polling_changed_at else None),
        message=message,
        error=error
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


def set_feed_polling(enabled):
    """Pause or resume all TennisTicker requests; saved so it survives restarts."""
    global FEED_POLLING_ENABLED, FEED_POLLING_CHANGED_AT
    now = int(time.time())
    with state_lock:
        changed = FEED_POLLING_ENABLED != enabled
        FEED_POLLING_ENABLED = enabled
        if changed:
            FEED_POLLING_CHANGED_AT = now
    if changed:
        print(f"\n*** TENNISTICKER POLLING {'RESUMED' if enabled else 'PAUSED'} (admin) ***\n")
        if manager:
            manager.save_setting("feed_polling_enabled", "1" if enabled else "0")
            manager.save_setting("feed_polling_changed_at", str(now))
        if enabled:
            scraper_wake.set()   # fetch straight away instead of after the current sleep
    return changed


@app.route('/admin/feed-polling', methods=['POST'])
@admin_required
def admin_feed_polling():
    """Admin switch: pause/resume polling of the TennisTicker API."""
    enabled = request.form.get('enabled') == '1'
    changed = set_feed_polling(enabled)
    if not changed:
        session['admin_flash'] = f"TennisTicker polling was already {'on' if enabled else 'paused'}."
    elif enabled:
        session['admin_flash'] = "TennisTicker polling resumed - fetching the feed now."
    else:
        session['admin_flash'] = ("TennisTicker polling paused. Scores, vMix and overlays keep serving "
                                  "the last data received until you resume.")
    return redirect(url_for("admin_page"))


def set_scrape_interval(seconds):
    """Fix the feed polling interval (seconds), or None to follow the feed's suggestion. Saved."""
    global SCRAPE_INTERVAL_OVERRIDE, SCRAPE_INTERVAL
    with state_lock:
        SCRAPE_INTERVAL_OVERRIDE = seconds
        SCRAPE_INTERVAL = seconds or FEED_SUGGESTED_INTERVAL or SCRAPE_INTERVAL_DEFAULT
        effective = SCRAPE_INTERVAL
    print(f"\n*** SCRAPE INTERVAL {'SET TO ' + str(seconds) + 's' if seconds else 'FOLLOWS FEED'} (admin); "
          f"now {effective}s ***\n")
    if manager:
        manager.save_setting("scrape_interval_override", str(seconds) if seconds else "")
    scraper_wake.set()   # apply now rather than after the current (possibly long) sleep
    return effective


@app.route('/admin/scrape-interval', methods=['POST'])
@admin_required
def admin_scrape_interval():
    """Admin: set the TennisTicker polling interval, or clear it to follow the feed."""
    if request.form.get('follow_feed') == '1':
        effective = set_scrape_interval(None)
        session['admin_flash'] = f"Polling interval now follows the feed ({effective}s at the moment)."
        return redirect(url_for("admin_page"))
    raw = (request.form.get('interval') or '').strip()
    if not raw.isdigit() or not SCRAPE_INTERVAL_MIN <= int(raw) <= SCRAPE_INTERVAL_MAX:
        session['admin_flash_error'] = (f"Polling interval must be a whole number of seconds from "
                                        f"{SCRAPE_INTERVAL_MIN} to {SCRAPE_INTERVAL_MAX}.")
        return redirect(url_for("admin_page"))
    effective = set_scrape_interval(int(raw))
    session['admin_flash'] = f"Polling interval set to {effective}s (overrides the feed's suggestion)."
    return redirect(url_for("admin_page"))


# ====================================================================
# Admin: officials (umpires / scorers), assignments, devices, live scorers
# ====================================================================
def _ago(ts):
    if not ts:
        return "never"
    secs = int(time.time() - ts)
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} h ago"
    return datetime.fromtimestamp(ts).strftime('%d %b %H:%M')


def _enrol_url(code):
    scheme = request.headers.get('X-Forwarded-Proto') or request.scheme
    return f"{scheme}://{request.host}{url_for('scorer_login', code=code, mode='enrol')}"


def officials_live_view():
    """Leases (who is scoring what) and recent devices, for the admin page and its auto-refresh."""
    store = get_officials()
    matches = {str(m.get('matchid')): m for m in manager.get_latest_data(all_tournaments=True)} if manager else {}
    now = int(time.time())
    leases = []
    for l in store.list_leases():
        m = matches.get(str(l['matchid'])) or {}
        leases.append({
            "matchid": l['matchid'], "court": m.get('court') or '',
            "match": f"{m.get('player1') or '?'} v {m.get('player2') or '?'}" if m else l['matchid'],
            "score": match_score_line(m) if m else '', "holder_name": l.get('holder_name') or '',
            "since": _ago(l.get('acquired_at')), "renewed": _ago(l.get('renewed_at')),
            "quiet": now - (l.get('renewed_at') or 0) > 60,
            "takeover": l.get('takeover_name') or '',
        })
    devices = []
    for d in store.list_devices():
        st = d.get('status') or {}
        devices.append({
            "id": d['id'], "official": d.get('official_name') or d.get('username') or '?', "kind": d.get('kind'),
            "platform": d.get('platform') or '', "name": d.get('name') or '', "app_version": d.get('app_version') or '',
            "last_seen": _ago(d.get('last_seen')), "online": now - (d.get('last_seen') or 0) < 90,
            "battery": st.get('battery'), "charging": st.get('charging'), "signal": st.get('signal') or st.get('network') or '',
            "queue": st.get('queue'), "ip": d.get('last_ip') or '',
        })
    return {"leases": leases, "devices": devices, "time": datetime.now().strftime('%H:%M:%S')}


@app.route('/admin/officials', methods=['GET'])
@admin_required
def admin_officials():
    if manager is None:
        return "Server is starting - reload in a moment.", 503
    store = get_officials()
    assignments = {}
    for a in store.list_assignments():
        assignments.setdefault(a['official_id'], []).append(a)
    rows = []
    for o in store.list_officials():
        locked = (o.get('locked_until') or 0) > time.time()
        state = ("Disabled" if not o.get('active') else "Locked (wrong PINs)" if locked
                 else "Waiting for enrolment" if not o.get('pin_hash') else "Active")
        rows.append({**o, "state": state, "locked": locked, "last_seen_ago": _ago(o.get('last_seen')),
                     "assignments": assignments.get(o['id'], []),
                     "enrol_pending": bool(o.get('enrol_hash')) and (o.get('enrol_expires') or 0) > time.time()})
    courts = sorted({str(m.get('court') or '').strip() for m in manager.get_latest_data() if m.get('court')},
                    key=lambda c: (len(c), c))
    new_code = session.pop('officials_new_code', None)
    response = make_response(render_template(
        'admin_officials.html', officials=rows, roles=officials.ROLES, role_labels=officials.ROLE_LABELS,
        courts=courts, today=officials.today(), live=officials_live_view(), new_code=new_code,
        message=session.pop('admin_flash', None), error=session.pop('admin_flash_error', None)))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/admin/officials/live.json', methods=['GET'])
@admin_required
def admin_officials_live():
    return jsonify(officials_live_view())


def _officials_redirect(message=None, error=None):
    if message:
        session['admin_flash'] = message
    if error:
        session['admin_flash_error'] = error
    return redirect(url_for('admin_officials'))


def _flash_code(off, code):
    session['officials_new_code'] = {"name": off['name'], "username": off['username'], "code": code,
                                     "url": _enrol_url(code), "hours": officials.ENROL_TTL // 3600}


@app.route('/admin/officials/create', methods=['POST'])
@admin_required
def admin_officials_create():
    store = get_officials()
    try:
        official_id, code = store.create_official(request.form.get('name'), request.form.get('username'),
                                                  request.form.get('role'))
    except ValueError as e:
        return _officials_redirect(error=str(e))
    off = store.get_official(official_id)
    _flash_code(off, code)
    return _officials_redirect(f"Added {off['name']}. Give them the enrolment code below to set their PIN.")


@app.route('/admin/officials/<official_id>/<op>', methods=['POST'])
@admin_required
def admin_officials_op(official_id, op):
    store = get_officials()
    off = store.get_official(official_id)
    if off is None:
        return _officials_redirect(error="That official no longer exists.")
    try:
        if op == 'code':
            _flash_code(off, store.new_enrolment_code(official_id))
            return _officials_redirect(f"New enrolment code for {off['name']}. Their current PIN keeps working "
                                       "until they use it.")
        if op == 'update':
            store.update_official(official_id, name=request.form.get('name') or off['name'],
                                  role=request.form.get('role') or off['role'])
            return _officials_redirect(f"Saved {request.form.get('name') or off['name']}.")
        if op == 'disable':
            store.update_official(official_id, active=0)
            return _officials_redirect(f"Disabled {off['name']} and signed out their devices.")
        if op == 'enable':
            store.update_official(official_id, active=1)
            return _officials_redirect(f"Enabled {off['name']}.")
        if op == 'unlock':
            store.unlock_official(official_id)
            return _officials_redirect(f"Unlocked {off['name']}.")
        if op == 'signout':
            store.revoke_official_devices(official_id)
            return _officials_redirect(f"Signed out every device of {off['name']}.")
        if op == 'delete':
            store.delete_official(official_id)
            return _officials_redirect(f"Deleted {off['name']}. Their scoring history stays in the audit log.")
        if op == 'assign':
            store.add_assignment(official_id, day=request.form.get('day'), court=request.form.get('court'),
                                 matchid=request.form.get('matchid'))
            return _officials_redirect(f"Assigned {off['name']}.")
    except ValueError as e:
        return _officials_redirect(error=str(e))
    return _officials_redirect(error="Unknown action.")


@app.route('/admin/assignments/<assignment_id>/delete', methods=['POST'])
@admin_required
def admin_assignment_delete(assignment_id):
    get_officials().remove_assignment(assignment_id)
    return _officials_redirect("Assignment removed.")


@app.route('/admin/devices/<device_id>/revoke', methods=['POST'])
@admin_required
def admin_device_revoke(device_id):
    get_officials().revoke_device(device_id)
    return _officials_redirect("Device signed out. It needs the official's PIN to sign in again.")


@app.route('/admin/leases/<path:match_id>/release', methods=['POST'])
@admin_required
def admin_lease_release(match_id):
    get_officials().release_lease(match_id)
    return _officials_redirect(f"Freed match {match_id} - any signed-in scorer can pick it up now.")


# --------------------------------------------------------------------
# Referee / organiser overview: every court at a glance, start and finish alerts,
# and which results still need entering on the LTA website
# --------------------------------------------------------------------
_overview_live_since = {}          # matchid -> first time the overview saw it live
_overview_lock = Lock()


def overview_actor():
    """The signed-in admin or referee (or None)."""
    try:
        actor = current_actor()
    except officials.AuthError:
        return None
    return actor if actor and actor.get('role') in ('admin', 'referee') else None


def _overview_entered():
    try:
        return json.loads((manager.get_setting('lta_entered') if manager else None) or '{}')
    except ValueError:
        return {}


def _overview_row(m, entered):
    mid = str(m.get('matchid') or '')
    status = classify_match_status(m)
    sets = []
    for i in range(1, MAX_SETS + 1):
        a, b = str(m.get(f'set{i}_p1') or '').strip(), str(m.get(f'set{i}_p2') or '').strip()
        if a == '' and b == '':
            continue
        sets.append({"p1": a, "p2": b, "tb": str(m.get(f'set{i}_tb') or '').strip()})
    winner = str(m.get('winner') or '').strip()
    row = {
        "id": mid, "status": status, "court": m.get('court') or '', "event": m.get('matchname') or '',
        "p1": m.get('player1_full') or m.get('player1') or '', "p2": m.get('player2_full') or m.get('player2') or '',
        "sets": sets, "points": [m.get('game1') or '', m.get('game2') or ''],
        "serving": 2 if str(m.get('player2serve') or '0') in ('1', 'True', 'true') else 1,
        "winner": int(winner) if winner in ('1', '2') else 0, "time": m.get('schedtime') or '',
        "date": m.get('schedule_date') or '',
        "source": "LTA" if m.get('lta_only') else "Scored here" if m.get('manual') else
                  "Pre-loaded" if m.get('staged') else "TennisTicker",
        "on_lta": bool(m.get('lta_result')),
        "entered": entered.get(mid) or entered.get(str(m.get('lta_key') or '')),
        "awaiting_confirmation": bool(m.get('awaiting_confirmation')),
    }
    if status == "LIVE":
        with _overview_lock:
            row["live_since"] = _overview_live_since.setdefault(mid, int(time.time()))
    if status == "COMPLETED":
        # LTA gives no finish time: its results are ordered by scheduled time but show none
        row["finished_at"] = int(result_finished_at(m)) if not m.get('lta_only') else 0
        row["order"] = row["finished_at"] or int(m.get('timestamp') or 0)
    return row


@app.route('/overview')
def overview_page():
    if overview_actor() is None:
        return redirect(url_for('scorer_login', next='/overview'))
    return render_template('overview.html', tournament=lta_schedule.get('tournament_name') or '')


@app.route('/draws')
def draws_page():
    """Tournament draws: knockout brackets and group standings, live (?tv=1 for a full-screen display)."""
    return render_template('draws.html', tournament=lta_schedule.get('tournament_name') or '',
                           tv=request.args.get('tv') == '1')


@app.route('/api/v1/draws', methods=['GET'])
def api_draws():
    if request.args.get('refresh') == '1' and session.get('admin_authenticated'):
        Thread(target=refresh_lta_draws, daemon=True).start()
    return jsonify({"tournament": lta_schedule.get('tournament_name') or '', "fetched_at": lta_draws.get("fetched_at"),
                    "error": lta_draws.get("error") or "", "events": lta_draws_view(),
                    "lta_url": f"{LTA_BASE}/sport/draws.aspx?id={lta_draws['tournament_id']}"
                    if lta_draws.get("tournament_id") else ""})


@app.route('/display')
def display_index():
    """Links to a full-screen score display for every court (for venue screens)."""
    from urllib.parse import quote
    courts = set()
    if manager is not None:
        courts = {c for c in select_match_per_court(manager.get_latest_data()).keys() if c}
    base = request.host_url.rstrip('/')
    links = [{"court": c, "url": f"{base}/display/{quote(c, safe='')}"} for c in sorted(courts, key=court_sort_key)]
    return render_template('display_index.html', links=links, all_url=f"{base}/display/all")


@app.route('/display/all')
def display_all_courts():
    """Full-screen status and live scores for every court, for a venue waiting area (see the page for options)."""
    return render_template('display_all.html', tournament=lta_schedule.get('tournament_name') or '')


@app.route('/display/<path:court>')
def display_court(court):
    """Full-screen score display for one court: live score, else the result or the next match."""
    return render_template('display.html', court=court,
                           tournament=lta_schedule.get('tournament_name') or '')


@app.route('/api/v1/overview', methods=['GET'])
def api_overview():
    if overview_actor() is None:
        return jsonify({"error": "Sign in as a referee or admin.", "code": "sign_in"}), 401
    if manager is None:
        return jsonify({"error": "Starting up."}), 503
    entered = _overview_entered()
    today = datetime.now().strftime("%Y-%m-%d")
    rows = [_overview_row(m, entered) for m in manager.get_latest_data()]
    live = sorted([r for r in rows if r["status"] == "LIVE"], key=lambda r: r["court"])
    finished = [r for r in rows if r["status"] == "COMPLETED" and (not r["date"] or r["date"] == today
                                                                    or r["source"] != "LTA")]
    finished.sort(key=lambda r: -(r.get("order") or 0))
    upcoming = {}
    for r in sorted([r for r in rows if r["status"] == "UPCOMING"], key=lambda r: (r["date"] or today, r["time"] or "99:99")):
        if r["court"] and r["court"] not in upcoming and (not r["date"] or r["date"] == today):
            upcoming[r["court"]] = r
    tid = lta_schedule.get("tournament_id")
    return jsonify({
        "live": live, "finished": finished, "next": sorted(upcoming.values(), key=lambda r: r["court"]),
        "to_enter": sum(1 for r in finished if not r["on_lta"] and not r["entered"]),
        "lta_matches_url": f"{LTA_BASE}/tournament/{tid}/Matches?date={today.replace('-', '')}" if tid else "",
        "lta_refreshed": lta_schedule.get("fetched_at") or 0, "server_time": int(time.time()),
    })


@app.route('/api/v1/overview/entered', methods=['POST'])
def api_overview_entered():
    """Mark (or unmark) a finished match's result as entered on the LTA website."""
    actor = overview_actor()
    if actor is None:
        return jsonify({"error": "Sign in as a referee or admin.", "code": "sign_in"}), 401
    body = request.get_json(silent=True) or {}
    mid = str(body.get('id') or '').strip()[:120]
    if not mid:
        return jsonify({"error": "No match given."}), 400
    with _overview_lock:
        entered = _overview_entered()
        if body.get('entered', True):
            entered[mid] = {"by": actor.get('name') or 'admin', "at": int(time.time())}
        else:
            entered.pop(mid, None)
        manager.save_setting('lta_entered', json.dumps(entered))
    return jsonify({"status": "success", "entered": entered.get(mid)})


def _audit_match_label(match_id, matches):
    m = matches.get(str(match_id)) or (manager.get_feed_match(match_id) if manager else None) or {}
    return {"court": m.get('court') or '', "players": f"{m.get('player1') or '?'} v {m.get('player2') or '?'}" if m else '',
            "event": m.get('matchname') or ''}


def _fmt_ms(ms):
    if not ms:
        return ''
    return datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M:%S.') + f"{int(ms) % 1000:03d}"


@app.route('/admin/audit', methods=['GET'])
@admin_required
def admin_audit_index():
    """Scoring audit: every match with logged scoring actions, with its chain check."""
    store = get_officials()
    matches = {str(m.get('matchid')): m for m in manager.get_latest_data(all_tournaments=True)} if manager else {}
    rows = []
    for r in store.audited_matches():
        check = store.verify_chain(r['matchid'])
        rows.append({**r, **_audit_match_label(r['matchid'], matches), "check": check,
                     "first": _ago(r.get('first_at')), "last": _ago(r.get('last_at'))})
    return render_template('admin_audit.html', rows=rows, match=None)


@app.route('/admin/audit/<path:match_id>', methods=['GET'])
@admin_required
def admin_audit_match(match_id):
    store = get_officials()
    as_csv = match_id.endswith('.csv')
    match_id = match_id[:-4] if as_csv else match_id
    events = store.audit_rows(match_id)
    for e in events:
        e["received"] = _fmt_ms(e.get('received_ms') or (e.get('received_at') or 0) * 1000)
        try:
            e["details"] = ", ".join(f"{k}={v}" for k, v in json.loads(e.get('data') or '{}').items())
        except ValueError:
            e["details"] = e.get('data') or ''
    check = store.verify_chain(match_id)
    if as_csv:
        import csv
        import io
        buf = io.StringIO()
        cols = ["srv_seq", "received", "client_at", "official_name", "source", "device_id", "client_seq", "action",
                "details", "result", "signed", "ip", "event_key", "hash"]
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(events)
        buf.write(f"\n# chain check: {'OK' if check['ok'] else 'BROKEN at ' + str(check['broken_at']) + ': ' + check['reason']}"
                  f" ({check['events']} events), exported {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        response = make_response(buf.getvalue())
        response.headers['Content-Type'] = 'text/csv; charset=utf-8'
        response.headers['Content-Disposition'] = f'attachment; filename=scoring-audit-{match_id}.csv'
        return response
    matches = {str(m.get('matchid')): m for m in manager.get_latest_data(all_tournaments=True)} if manager else {}
    return render_template('admin_audit.html', rows=None, events=events, check=check,
                           match={"id": match_id, **_audit_match_label(match_id, matches)})


@app.route('/admin/officials/<official_id>/events.json', methods=['GET'])
@admin_required
def admin_official_events(official_id):
    """Audit: a match's scoring log (?match=) - who did what, from which device."""
    match_id = request.args.get('match') or ''
    return jsonify({"events": get_officials().list_events(match_id, 0, 2000) if match_id else []})


@app.route('/api/v1/scores', methods=['GET'])
@app.route('/api/v1/scores/court/<court_number>', methods=['GET'])
def get_all_scores(court_number=None):
    """API endpoint to return all cached match data, optionally filtered by court number."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503

    try:
        match_data = manager.get_latest_data(court_number=court_number)

        with state_lock:
            current_tour_id = CURRENT_TOURNAMENT_ID
            refresh_sec = SCRAPE_INTERVAL
            polling = FEED_POLLING_ENABLED
            feed_requested = FEED_SUGGESTED_INTERVAL

        # Compute last_updated from the latest timestamp across all returned matches
        last_updated_str = None
        if match_data:
            try:
                max_ts = max((m.get('timestamp') or 0) for m in match_data)
            except Exception:
                max_ts = 0

            if max_ts:
                last_updated_str = datetime.fromtimestamp(max_ts).strftime('%Y-%m-%d %H:%M:%S')

        return jsonify({
            "status": "success",
            "filter": f"Court: {court_number}" if court_number else "None",
            "tournament_id": current_tour_id,
            "last_updated": last_updated_str,
            "refresh_interval_seconds": refresh_sec,
            # What TennisTicker asks for (<config><refresh>); refresh_interval_seconds is what is used
            "feed_requested_interval_seconds": feed_requested,
            # "paused" = an admin has stopped TennisTicker polling; data is the last received
            "feed_polling": "on" if polling else "paused",
            "match_count": len(match_data),
            "matches": match_data
        })
    except Exception as e:
        print(f"Error retrieving data from cache: {e}")
        return jsonify({"error": "Failed to retrieve data from cache."}), 500


@app.route('/api/v1/tourid/<new_tour_id>', methods=['POST', 'GET'])
def set_tournament_id(new_tour_id):
    """API endpoint to change the CURRENT_TOURNAMENT_ID that the scraper tracks (admin session only)."""
    if not session.get("admin_authenticated"):
        return jsonify({"error": "Admin login required - change the feed tournament ID on /admin."}), 403
    ok, msg, status_code = update_tournament_id(new_tour_id)
    if not ok:
        return jsonify({"error": msg}), status_code

    return jsonify({
        "status": "success",
        "message": msg,
        "new_tournament_id": str(new_tour_id).strip()
    })


@app.route('/api/v1/match/<match_id>', methods=['GET'])
def get_single_match(match_id):
    """API endpoint to return a single match by its ID."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503

    all_matches = manager.get_latest_data()

    for match in all_matches:
        if str(match.get('matchid')) == str(match_id):
            return jsonify({
                "status": "success",
                "match": match
            })

    return jsonify({"error": f"Match with ID '{match_id}' not found."}), 404


@app.route('/api/v1/match/<match_id>/history', methods=['GET'])
def get_match_history_api(match_id):
    """Score progression for one match (one point per score change), for graphs."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503

    points = manager.get_match_history(str(match_id))
    return jsonify({
        "status": "success",
        "matchid": str(match_id),
        "point_count": len(points),
        "points": points
    })


# TennisTicker's per-match statistics (the feed's <stats>1</stats> flag says they exist).
# Same source as the stats pop-up on scores.tennisticker.de; "tournid" here is the match id.
TT_STATS_URL = os.getenv("TT_STATS_URL") or \
    "https://scores.tennisticker.de/scoreboard/livescores.aspx?userid=33925432USPL&contract=STATS&tournid="
TT_STATS_CACHE_SEC = 10
TT_STAT_ROWS = (   # (xml tag, label) in TennisTicker's own order
    ("ace", "Aces"), ("dft", "Double faults"), ("s1p", "1st serve in"), ("s2p", "2nd serve in"),
    ("s1w", "1st serve points won"), ("s2w", "2nd serve points won"), ("gpw", "Game points won"),
    ("bps", "Break points saved"), ("r1w", "1st return points won"), ("r2w", "2nd return points won"),
    ("bpw", "Break points won"), ("tpw", "Total points won"),
)
_tt_stats_cache = {}   # matchid -> (fetched_at, payload)


def parse_tt_stats(xml_text):
    """TennisTicker stats XML -> {"p1", "p2", "live", "periods": [{"label", "rows": [...]}]}, or None."""
    try:
        match = ET.fromstring(xml_text).find("match")
    except ET.ParseError:
        return None
    if match is None:
        return None
    periods = []
    for node in match:
        if node.tag not in ("total", "set"):
            continue
        rows = []
        for tag, label in TT_STAT_ROWS:
            el = node.find(tag)
            if el is None:
                continue
            a = el.attrib
            count = a.get("t") == "s"   # plain counts (aces, double faults); the rest are made/attempted
            pct = lambda side: _int_or_none(a.get(f"p{side}p"))
            rows.append({
                "key": tag, "label": label, "kind": "count" if count else "ratio",
                "p1": a.get("p1v", ""), "p2": a.get("p2v", ""),
                "p1_pct": None if count else pct(1), "p2_pct": None if count else pct(2),
            })
        sn = node.get("sn", "0")
        periods.append({"label": "Match" if node.tag == "total" else f"Set {sn}", "rows": rows})
    if not periods:
        return None
    return {"p1": match.get("p1", ""), "p2": match.get("p2", ""), "live": match.get("mstat") == "3",
            "periods": periods}


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@app.route('/api/v1/match/<match_id>/tt_stats', methods=['GET'])
def get_match_tt_stats(match_id):
    """TennisTicker's serve/return statistics for one match (whole match + each set), when it has them."""
    match_id = str(match_id).strip()
    if not match_id.isdigit():   # staged LTA matches ("lta-...") are not TennisTicker matches
        return jsonify({"status": "success", "matchid": match_id, "available": False})
    cached = _tt_stats_cache.get(match_id)
    if cached and time.time() - cached[0] < TT_STATS_CACHE_SEC:
        return jsonify(cached[1])
    with state_lock:
        polling = FEED_POLLING_ENABLED
    if not polling:   # admin paused TennisTicker polling: serve what we have, call nothing
        if cached:
            return jsonify(cached[1])
        return jsonify({"status": "success", "matchid": match_id, "available": False, "feed_polling": "paused"})
    try:
        response = requests.get(TT_STATS_URL + match_id, timeout=5)
        response.raise_for_status()
        stats = parse_tt_stats(response.content.decode('utf-8'))
    except requests.exceptions.RequestException as e:
        print(f"Error fetching TennisTicker stats for {match_id}: {e}")
        if cached:
            return jsonify(cached[1])   # keep showing the last stats we had
        return jsonify({"status": "error", "matchid": match_id, "available": False}), 502
    payload = {"status": "success", "matchid": match_id, "available": bool(stats), **(stats or {})}
    _tt_stats_cache[match_id] = (time.time(), payload)
    return jsonify(payload)


# ====================================================================
# Manual scoring: a commentator scores the match they are watching
# ====================================================================
manual_score_lock = Lock()  # serialises read-modify-write of a match's scoring state


# ====================================================================
# Officials: umpire / scorer sign-in, permissions and scoring leases
# ====================================================================
_officials_store = None
_officials_init_lock = Lock()
auth_limiter = officials.RateLimiter(limit=10, window=300)   # sign-in attempts per IP per 5 min
LEASE_FREE_ACTIONS = ('lease',)                              # renew the lease without scoring
REFEREE_ROLES = ('admin', 'referee')


def get_officials():
    """The officials store (created once the DB manager exists), or None before that."""
    global _officials_store
    if _officials_store is None and manager is not None:
        with _officials_init_lock:
            if _officials_store is None:
                store = officials.OfficialsStore(manager)
                store.set_audit_key(audit_key())
                _officials_store = store
    return _officials_store


def audit_key():
    """
    Key for the scoring audit chain. AUDIT_KEY from the environment, else derived from SECRET_KEY.
    It must stay the same across restarts, or older audit chains can no longer be verified.
    """
    if os.getenv("AUDIT_KEY"):
        return os.getenv("AUDIT_KEY")
    if not os.getenv("SECRET_KEY"):
        print("WARNING: neither AUDIT_KEY nor SECRET_KEY is set - audit chains will not verify after a restart.")
    return hmac.new(app.secret_key.encode("utf-8"), b"scoring-audit-chain", hashlib.sha256).hexdigest()


def client_ip():
    """Caller's IP. Behind nginx the last X-Forwarded-For entry is the one nginx added."""
    remote = request.remote_addr or ''
    forwarded = [p.strip() for p in request.headers.get('X-Forwarded-For', '').split(',') if p.strip()]
    if forwarded and (remote.startswith(('127.', '10.', '172.', '192.168.')) or remote in ('::1', '')):
        return forwarded[-1]
    return remote


def _official_actor(off, dev, source, ip):
    return {"source": source, "role": off.get("role") or "umpire", "official_id": off["id"],
            "name": off.get("name") or off.get("username") or "Official", "username": off.get("username"),
            "holder": dev["id"], "device": dev, "ip": ip}


def current_actor():
    """
    Who is making this request: an app (Bearer access token), a signed-in official's browser,
    or the admin session. None when nobody is signed in. A bad/expired Bearer token raises
    officials.AuthError so the app knows to refresh.
    """
    store = get_officials()
    ip = client_ip()
    auth = request.headers.get('Authorization', '')
    if auth[:7].lower() == 'bearer ':
        if store is None:
            raise officials.AuthError("Server is starting - try again.", 503, "starting")
        off, dev = store.authenticate_access(auth[7:].strip(), ip)
        return _official_actor(off, dev, 'app', ip)
    if session.get('official_device') and store is not None:
        try:
            off, dev = store.authenticate_web(session['official_device'], ip)
            return _official_actor(off, dev, 'web', ip)
        except officials.AuthError:
            session.pop('official_device', None)
    if session.get('admin_authenticated'):
        holder = session.get('admin_holder')
        if not holder:
            holder = session['admin_holder'] = 'admin-' + secrets.token_hex(6)
        return {"source": "admin", "role": "admin", "official_id": "", "name": "Admin", "username": "",
                "holder": holder, "device": None, "ip": ip}
    return None


def _court_key(court):
    c = str(court or '').strip().lower()
    return c[6:].strip() if c.startswith('court ') else c


def actor_can_score(actor, match_id, feed_match):
    """(allowed, reason). Umpires only score matches/courts assigned to them for today."""
    if actor['role'] in ('admin', 'referee', 'scorer'):
        return True, ''
    store = get_officials()
    court = str((feed_match or {}).get('court') or '').strip()
    ids = {str(match_id), str((feed_match or {}).get('matchid') or '')}
    for a in store.assignments_today(actor['official_id']):
        if a.get('matchid') and a['matchid'] in ids:
            return True, ''
        if a.get('court') and court and _court_key(a['court']) == _court_key(court):
            return True, ''
    where = f"court {court}" if court and not court.lower().startswith('court') else (court or "this match")
    return False, f"You are not assigned to {where} today - ask the referee or admin."


def lease_view(lease, actor=None):
    """Public view of a match's scoring lease for the scoring UIs."""
    if not lease:
        return {"held": False}
    now = int(time.time())
    mine = bool(actor and lease.get('holder') == actor.get('holder'))
    view = {"held": True, "mine": mine, "holder_name": lease.get('holder_name') or '',
            "since": lease.get('acquired_at'), "expires_in": max(0, (lease.get('expires_at') or 0) - now)}
    if lease.get('takeover_holder'):
        view["takeover_requested_by"] = lease.get('takeover_name') or 'another device'
        view["takeover_is_me"] = bool(actor and lease.get('takeover_holder') == actor.get('holder'))
    return view


def actor_view(actor):
    if not actor:
        return None
    return {"name": actor['name'], "role": actor['role'], "source": actor['source'],
            "username": actor.get('username') or ''}


def manual_score_response(match_id, actor=None):
    state = manager.manual_scores.get(str(match_id))
    match = next((m for m in manager.get_latest_data(all_tournaments=True)
                  if str(m.get('matchid')) == str(match_id)), None)
    if match is None:
        match = manager.get_feed_match(match_id)
    bios = manager.get_all_player_bios()
    store = get_officials()
    lease = store.get_lease(match_id) if store else None
    return {
        "status": "success",
        "matchid": str(match_id),
        "names": [full_side_name((match or {}).get("player1_full") or (match or {}).get("player1"), bios),
                  full_side_name((match or {}).get("player2_full") or (match or {}).get("player2"), bios)],
        "active": state is not None,
        "state": manual_scoring.summary(state) if state else None,
        # The feed changed the score after the last manual action, so the feed's score is on air
        "feed_newer": manager.feed_is_newer(match_id),
        "feed_lock": bool(state and state.get("feed_lock")),
        "match": match,
        # Scoring sign-in and the one-device-per-match lease (holder names only for signed-in users)
        "signed_in": actor_view(actor),
        "lease": lease_view(lease, actor) if actor else {"held": bool(lease)},
        # Number of referee resets: a device whose copy has a lower number wipes it
        "epoch": store.reset_info(match_id)["epoch"] if store else 0,
    }


def state_hash(state):
    """Short fingerprint of the score, so an app can confirm it agrees with the server."""
    if not state:
        return ""
    core = {k: state.get(k) for k in ("sets", "games", "points", "server", "serve", "winner", "status", "deuces")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


def resolve_scoring_match_id(match_id):
    """A staged match that TennisTicker now carries is scored under the TennisTicker id."""
    match_id = str(match_id)
    if match_id.startswith(STAGED_PREFIX) and manager.get_feed_match(match_id) is None:
        match_id = staged_match_alias(match_id) or match_id
    return match_id


AUDIT_HIDDEN_KEYS = ('action', 'event_id', 'seq', 'at')   # carried in their own audit columns


def apply_manual_action(match_id, body, actor, event_key=None, client_seq=None, client_at='', signed=False):
    """
    Apply one scoring action for a signed-in actor (shared by the web pages and the umpire app).
    Checks permission, the one-device lease and a confirmed result, applies the action, and
    appends it to the match's audit chain. Returns (payload, http_status); a logged action's
    payload carries a "receipt" {srv_seq, received_ms, hash}.
    """
    store = get_officials()
    action = str(body.get('action') or '').lower()
    event_key = event_key or f"{actor['holder']}:web-{secrets.token_hex(8)}"
    audit_data = {k: v for k, v in body.items() if k not in AUDIT_HIDDEN_KEYS}
    try:
        side = int(body.get('side') or 0)
    except (TypeError, ValueError):
        side = 0
    scoring_actions = ('point', 'ace', 'fault', 'penalty', 'games', 'game')

    with manual_score_lock:
        state = manager.manual_scores.get(match_id)
        if action not in LEASE_FREE_ACTIONS + ('release',):
            seen = store.event_seen(event_key)   # checked under the lock: two retries can't both apply
            if seen:
                return {**manual_score_response(match_id, actor), "duplicate": True, "hash": state_hash(state),
                        "receipt": {"srv_seq": seen.get('srv_seq')}}, 200
        feed_match = manager.get_feed_match(match_id)   # the feed's own row, no manual overlay
        if feed_match is None:
            return {"error": f"Match {match_id} is not in the feed.", "code": "no_match"}, 404

        allowed, reason = actor_can_score(actor, match_id, feed_match)
        if not allowed:
            return {"error": reason, "code": "not_assigned"}, 403

        if action == 'reset':
            # Referee: throw the match's scoring away and start again. The server's record is the
            # authority: every device holding a copy of this match wipes it when it next syncs.
            if actor['role'] not in REFEREE_ROLES:
                return {"error": "Only the referee can reset a match.", "code": "not_referee"}, 403
            if state is not None:
                manager.save_manual_score(match_id, state, active=False)
            store.release_lease(match_id)
            receipt = store.record_event(match_id, event_key, actor, action, audit_data, "ok", client_seq,
                                         client_at, signed)
            manager.broadcast_matches([match_id])
            return {**manual_score_response(match_id, actor), "receipt": receipt, "hash": ""}, 200

        if action == 'release':
            # Hand the match to whoever asked to take over (the score itself is unchanged)
            store.release_lease(match_id, actor['holder'])
            return {**manual_score_response(match_id, actor), "hash": state_hash(state)}, 200

        force = bool(body.get('force')) and actor['role'] in REFEREE_ROLES
        ok, lease = store.claim_lease(match_id, actor['holder'], actor['name'], actor['official_id'], force=force)
        if not ok:
            if body.get('takeover'):
                lease = store.request_takeover(match_id, actor['holder'], actor['name'])
            return {"error": f"{lease.get('holder_name') or 'Another device'} is scoring this match. "
                             + ("Takeover requested - they can hand it over, or it frees up if their device "
                                "goes quiet for 2 minutes." if body.get('takeover') else
                                "Ask them to hand it over" + (", or force a takeover." if actor['role'] in REFEREE_ROLES
                                                              else ", or ask the referee.")),
                    "code": "leased", "lease": lease_view(lease, actor)}, 423
        if action in LEASE_FREE_ACTIONS:
            return {**manual_score_response(match_id, actor), "hash": state_hash(state)}, 200

        if (state is not None and state.get("confirmed") and action not in ('stop',)
                and actor['role'] not in REFEREE_ROLES):
            return {"error": "This result has been signed off. Only the referee can change it now.",
                    "code": "confirmed"}, 409

        if action == 'stop':
            if state is not None:
                manager.save_manual_score(match_id, state, active=False)
            store.release_lease(match_id, actor['holder'])
            receipt = store.record_event(match_id, event_key, actor, action, audit_data, "ok", client_seq,
                                         client_at, signed)
            manager.broadcast_matches([match_id])
            return {**manual_score_response(match_id, actor), "receipt": receipt}, 200

        if action == 'start':
            if state is None:
                padel = 'padel' in f"{feed_match.get('tname') or ''} {feed_match.get('matchname') or ''}".lower()
                rules = (manual_scoring.rules_for_preset(body['preset']) if body.get('preset') in manual_scoring.PRESETS
                         else manual_scoring.default_rules(padel))
                rules = manual_scoring.set_rules(manual_scoring.new_state(rules), body.get('rules') or {})["rules"]
                from_feed = body.get('from_feed', True) and feed_match.get('sets_played_count')
                state = (manual_scoring.state_from_match(feed_match, rules, MAX_SETS) if from_feed
                         else manual_scoring.new_state(rules, server=side if side in (1, 2) else 1))
                if body.get('status') in ('warmup', 'live'):
                    state["status"] = body['status']
                state["feed_lock"] = bool(body.get('lock'))
                state["preset"] = body.get('preset') if body.get('preset') in manual_scoring.PRESETS else ''
                if isinstance(body.get('doubles'), dict):
                    manual_scoring.init_doubles(state, body['doubles'])
        elif state is None:
            return {"error": "Manual scoring is not active for this match - start it first.",
                    "code": "not_started"}, 409
        else:
            if action == 'resync' or (action in scoring_actions and manager.feed_is_newer(match_id)):
                # TennisTicker has moved on since the last manual action: carry on from its score
                fresh = manual_scoring.state_from_match(feed_match, state["rules"], MAX_SETS)
                for key in ("log", "started_at", "feed_lock", "dbl"):
                    if key in state:
                        fresh[key] = state[key]
                state = fresh
            if action == 'point':
                manual_scoring.point(state, side, str(body.get('kind') or 'normal'))
            elif action == 'game':
                manual_scoring.award_game(state, side)
            elif action == 'ace':
                manual_scoring.ace(state)
            elif action == 'fault':
                manual_scoring.fault(state)
            elif action == 'penalty':
                manual_scoring.penalty(state, side)
            elif action == 'undo':
                manual_scoring.undo(state)
            elif action == 'server':
                manual_scoring.set_server(state, side, body.get('player'))
            elif action == 'doubles':
                manual_scoring.set_doubles(state, body.get('order'), body.get('recv'))
            elif action == 'games':
                manual_scoring.adjust_games(state, side, 1 if int(body.get('delta') or 1) > 0 else -1)
            elif action == 'rules':
                rules = (manual_scoring.rules_for_preset(body['preset']) if body.get('preset') in manual_scoring.PRESETS
                         else body.get('rules') or {})
                manual_scoring.set_rules(state, rules)
                state["preset"] = body.get('preset') if body.get('preset') in manual_scoring.PRESETS else ''
            elif action == 'status':
                manual_scoring.set_status(state, str(body.get('status') or ''))
            elif action == 'end':
                manual_scoring.end_match(state, side, str(body.get('reason') or ''))
            elif action == 'lock':
                state["feed_lock"] = bool(body.get('locked'))
            elif action == 'complete':
                manual_scoring.confirm_result(state)
            elif action != 'resync':
                return {"error": f"Unknown action '{action}'.", "code": "bad_action"}, 400

        state["updated_at"] = time.time()
        state["scored_by"] = actor['name']
        manager.save_manual_score(match_id, state, active=True)
        if action in ('start', 'undo', 'resync', 'end') + scoring_actions:
            manager.record_history(manual_scoring.apply_to_match(feed_match, state, MAX_SETS))
        receipt = store.record_event(match_id, event_key, actor, action, audit_data, "ok", client_seq, client_at,
                                     signed)

    manager.broadcast_matches([match_id])
    return {**manual_score_response(match_id, actor), "hash": state_hash(state), "receipt": receipt}, 200


def _auth_error_response(err):
    return jsonify({"error": err.message, "code": err.code}), err.status


@app.route('/api/v1/manual/<match_id>', methods=['GET', 'POST'])
def api_manual_score(match_id):
    """
    GET: current manual scoring state (public). POST JSON {"action": ...} (signed-in officials or admin):
      start   {from_feed, preset, rules, server: 1|2, status: warmup|live}  begin scoring this match
      point   {side: 1|2, kind}       award a point; kind: normal, winner, forced_error, unforced_error
      game    {side: 1|2}             award the game (game-by-game scoring, no point detail)
      ace                             point to the server
      fault                           1st serve fault -> 2nd serve; on 2nd serve = double fault
      penalty {side: 1|2}             point penalty awarded to side
      undo                            step back one action
      server  {side: 1|2, player?}    set who is serving (doubles: player 0|1 of that side)
      doubles {order?, recv?}         doubles serving order / deuce-court receivers, [i1, i2]
                                      (start also takes doubles: {order, recv})
      games   {side: 1|2, delta: ±1}  correct the current set's games
      rules   {preset | rules}        change format
      status  {status: warmup|live|suspended}
      end     {side: 1|2, reason: retired|walkover|default}  finish early; side = winner
      lock    {locked: true|false}    keep this score on air even when the feed changes
      complete                        mark a finished match complete (until then its result stays on air)
      resync                          carry on from the feed's current score
      stop                            hand the match back to the feed
      lease                           keep this device as the match's scorer (no score change)
      release                         hand the match to another device (no score change)
    Any action may add {"takeover": true} to ask the current scorer for the match, or
    {"force": true} (referee/admin) to take it over at once.
    Whichever source changed the score most recently is shown (unless locked); scoring
    while the feed is ahead first catches up from the feed's score, keeping the stats log.
    """
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503
    match_id = resolve_scoring_match_id(match_id)
    try:
        actor = current_actor()
    except officials.AuthError as err:
        return _auth_error_response(err)
    if request.method == 'GET':
        return jsonify(manual_score_response(match_id, actor))
    if actor is None:
        return jsonify({"error": "Sign in to score this match.", "code": "sign_in",
                        "login_url": url_for('scorer_login', next=_referer_path())}), 401
    body = request.get_json(silent=True) or {}
    # Pages send an event_id with every action and resend it until it is acknowledged; an id
    # already applied is acknowledged again without applying it twice.
    event_id = re.sub(r'[^A-Za-z0-9_-]', '', str(body.get('event_id') or ''))[:64]
    event_key = f"{actor['holder']}:{event_id}" if event_id else None
    if event_key:
        seen = get_officials().event_seen(event_key)
        if seen:
            return jsonify({**manual_score_response(match_id, actor), "duplicate": True,
                            "hash": state_hash(manager.manual_scores.get(match_id)),
                            "receipt": {"srv_seq": seen.get('srv_seq')}})
    try:
        client_seq = int(body['seq']) if body.get('seq') is not None else None
    except (TypeError, ValueError):
        client_seq = None
    payload, status = apply_manual_action(match_id, body, actor, event_key=event_key, client_seq=client_seq,
                                          client_at=str(body.get('at') or ''))
    return jsonify(payload), status


# ====================================================================
# Browser sign-in for scorers (/score and the commentary Score tab)
# ====================================================================
def _referer_path():
    """Path + query of the page that made this request (to come back to after signing in)."""
    ref = urlparse(request.headers.get('Referer') or '')
    if ref.netloc and ref.netloc != request.host:
        return '/score'
    return (ref.path or '/score') + (f"?{ref.query}" if ref.query else '')


def _safe_next(target):
    target = str(target or '')
    return target if target.startswith('/') and not target.startswith('//') and '\\' not in target else '/score'


@app.route('/scorer/login', methods=['GET', 'POST'])
def scorer_login():
    """PIN sign-in for umpires/scorers in a browser; first time with the admin's enrolment code."""
    store = get_officials()
    next_url = _safe_next(request.values.get('next'))
    error = None
    mode = request.values.get('mode') or ('enrol' if request.values.get('code') else 'login')
    if request.method == 'POST':
        if store is None:
            error = "The server is still starting - try again in a moment."
        elif not auth_limiter.allow(f"web:{client_ip()}"):
            error = "Too many sign-in attempts from this connection - wait a few minutes."
        else:
            try:
                if mode == 'enrol':
                    if request.form.get('pin') != request.form.get('pin2'):
                        raise officials.AuthError("The two PINs don't match.", 400)
                    off = store.enrol(request.form.get('code'), request.form.get('pin'))
                else:
                    off = store.verify_pin(request.form.get('username'), request.form.get('pin'))
                ua = request.headers.get('User-Agent', '')
                device_id, _ = store.create_device(off['id'], 'web', {"name": ua[:80], "platform": "web"},
                                                   client_ip())
                session.permanent = True
                session['official_device'] = device_id
                return redirect(next_url)
            except officials.AuthError as err:
                error = err.message
    actor = None
    try:
        actor = current_actor()
    except officials.AuthError:
        pass
    return render_template('scorer_login.html', error=error, mode=mode, next_url=next_url,
                           code=request.values.get('code', ''), username=request.values.get('username', ''),
                           signed_in=actor_view(actor) if actor and actor['source'] == 'web' else None,
                           pin_length=officials.PIN_LENGTH)


@app.route('/scorer/me', methods=['GET'])
def scorer_me():
    """Who this browser is signed in as (for the scoring pages' header)."""
    try:
        actor = current_actor()
    except officials.AuthError:
        actor = None
    return jsonify({"signed_in": actor_view(actor), "login_url": url_for('scorer_login', next=_referer_path())})


@app.route('/scorer/logout', methods=['POST'])
def scorer_logout():
    store = get_officials()
    device_id = session.pop('official_device', None)
    if store and device_id:
        store.revoke_device(device_id)
    return redirect(url_for('scorer_login', next=_safe_next(request.form.get('next'))))


# ====================================================================
# Umpire app API (v2): token sign-in, assigned matches, leases, event sync
# ====================================================================
def _app_device_info(body):
    info = body.get('device') if isinstance(body.get('device'), dict) else {}
    return {"name": str(info.get('name') or '')[:80], "platform": str(info.get('platform') or '')[:40],
            "app_version": str(info.get('app_version') or '')[:40]}


def _sign_in_payload(off, device_id, tokens):
    store = get_officials()
    return {"status": "success", "device_id": device_id, **tokens,
            "official": {"id": off['id'], "name": off['name'], "username": off['username'], "role": off['role']},
            "assignments": store.assignments_today(off['id']), "server_time": time.time()}


def umpire_auth(f):
    """Require a valid app access token; passes the actor as the first argument."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if manager is None:
            return jsonify({"error": "Server is starting - try again.", "code": "starting"}), 503
        auth = request.headers.get('Authorization', '')
        if auth[:7].lower() != 'bearer ':
            return jsonify({"error": "Sign in required.", "code": "no_token"}), 401
        try:
            actor = current_actor()
        except officials.AuthError as err:
            return _auth_error_response(err)
        return f(actor, *args, **kwargs)
    return wrapper


def _rate_limited():
    if auth_limiter.allow(f"app:{client_ip()}"):
        return None
    return jsonify({"error": "Too many sign-in attempts - wait a few minutes.", "code": "rate_limited"}), 429


@app.route('/api/v2/umpire/auth/enrol', methods=['POST'])
def umpire_enrol():
    """{code, pin, device: {name, platform, app_version}} -> tokens. Sets the official's PIN."""
    if manager is None:
        return jsonify({"error": "Server is starting - try again.", "code": "starting"}), 503
    limited = _rate_limited()
    if limited:
        return limited
    body = request.get_json(silent=True) or {}
    try:
        off = get_officials().enrol(body.get('code'), body.get('pin'))
    except officials.AuthError as err:
        return _auth_error_response(err)
    device_id, tokens = get_officials().create_device(off['id'], 'app', _app_device_info(body), client_ip())
    return jsonify(_sign_in_payload(off, device_id, tokens))


@app.route('/api/v2/umpire/auth/login', methods=['POST'])
def umpire_login():
    """{username, pin, device} -> tokens (a new device for an official who already has a PIN)."""
    if manager is None:
        return jsonify({"error": "Server is starting - try again.", "code": "starting"}), 503
    limited = _rate_limited()
    if limited:
        return limited
    body = request.get_json(silent=True) or {}
    try:
        off = get_officials().verify_pin(body.get('username'), body.get('pin'))
    except officials.AuthError as err:
        return _auth_error_response(err)
    device_id, tokens = get_officials().create_device(off['id'], 'app', _app_device_info(body), client_ip())
    return jsonify(_sign_in_payload(off, device_id, tokens))


@app.route('/api/v2/umpire/auth/token', methods=['POST'])
def umpire_refresh():
    """{refresh_token} -> new access + refresh tokens (the old refresh token stops working)."""
    if manager is None:
        return jsonify({"error": "Server is starting - try again.", "code": "starting"}), 503
    body = request.get_json(silent=True) or {}
    try:
        device_id, off, tokens = get_officials().refresh(body.get('refresh_token'), client_ip())
    except officials.AuthError as err:
        return _auth_error_response(err)
    return jsonify(_sign_in_payload(off, device_id, tokens))


@app.route('/api/v2/umpire/auth/logout', methods=['POST'])
@umpire_auth
def umpire_logout(actor):
    get_officials().revoke_device(actor['holder'])
    return jsonify({"status": "success"})


@app.route('/api/v2/umpire/me', methods=['GET'])
@umpire_auth
def umpire_me(actor):
    store = get_officials()
    return jsonify({"status": "success", "official": actor_view(actor), "device_id": actor['holder'],
                    "assignments": store.assignments_today(actor['official_id']), "server_time": time.time()})


def _sport_of(match):
    return 'padel' if 'padel' in f"{match.get('tname') or ''} {match.get('matchname') or ''}".lower() else 'tennis'


UMPIRE_BALL_PLANS = ('', '7/9', '9/11', '11/13')   # '' = no ball changes; "first/every" games
UMPIRE_BALLS_SETTING = "umpire_ball_plans"
UMPIRE_BALLS_DEFAULT_KEY = "*"                     # tournaments without a setting of their own


def tournament_key(m):
    """A match's tournament: its TennisTicker tournament id, else its tournament name."""
    tid = str(m.get('tournid') or '').strip()
    if tid:
        return tid
    name = str(m.get('tname') or '').strip()
    return f"name:{name}" if name else ''


def umpire_ball_plans():
    """{tournament key: plan} set on the Configuration page (UMPIRE_BALLS_DEFAULT_KEY for the rest)."""
    raw = manager.get_setting(UMPIRE_BALLS_SETTING) if manager else None
    try:
        plans = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        plans = {}
    if not isinstance(plans, dict):
        return {}
    return {str(k): v for k, v in plans.items() if v in UMPIRE_BALL_PLANS}


def ball_plan_for(m, plans=None):
    """The ball change plan for a match's tournament, or None when none is set (the umpire picks)."""
    plans = umpire_ball_plans() if plans is None else plans
    key = tournament_key(m)
    if key and key in plans:
        return plans[key]
    return plans.get(UMPIRE_BALLS_DEFAULT_KEY)


def _umpire_match_card(m, actor, leases, epochs=None, ball_plans=None):
    mid = str(m.get('matchid'))
    allowed, reason = actor_can_score(actor, mid, m)
    lease = leases.get(mid)
    state = manager.manual_scores.get(mid)
    return {
        "matchid": mid, "court": m.get('court') or '', "matchname": m.get('matchname') or '',
        "tname": m.get('tname') or '', "sport": _sport_of(m),
        "player1": m.get('player1_full') or m.get('player1') or '', "player2": m.get('player2_full') or m.get('player2') or '',
        "status": m.get('matchstatus') or '', "schedtime": m.get('schedtime') or '', "is_plan": bool(m.get('is_plan')),
        "score": match_score_line(m), "game1": m.get('game1') or '', "game2": m.get('game2') or '',
        "winner": m.get('winner') or '', "scoring_active": state is not None,
        "confirmed": bool(state and state.get('confirmed')),
        "can_score": allowed, "reason": reason, "lease": lease_view(lease, actor),
        "epoch": (epochs or {}).get(mid, 0),
        # The tournament's ball changes (None: not set, the umpire chooses at the coin toss)
        "balls": ball_plan_for(m, ball_plans),
    }


@app.route('/api/v2/umpire/matches', methods=['GET'])
@umpire_auth
def umpire_matches(actor):
    """Matches for the match picker; ?court= filters, ?mine=1 only matches this official may score."""
    store = get_officials()
    leases = {str(l['matchid']): l for l in store.list_leases()}
    court = _court_key(request.args.get('court'))
    mine = request.args.get('mine') in ('1', 'true', 'yes')
    epochs = store.reset_epochs()
    ball_plans = umpire_ball_plans()
    cards = []
    for m in manager.get_latest_data():
        if court and _court_key(m.get('court')) != court:
            continue
        card = _umpire_match_card(m, actor, leases, epochs, ball_plans)
        if mine and not card['can_score']:
            continue
        cards.append(card)
    return jsonify({"status": "success", "matches": cards, "server_time": time.time()})


@app.route('/api/v2/umpire/matches/<match_id>', methods=['GET'])
@umpire_auth
def umpire_match(actor, match_id):
    match_id = resolve_scoring_match_id(match_id)
    if manager.get_feed_match(match_id) is None:
        return jsonify({"error": f"Match {match_id} is not in the feed.", "code": "no_match"}), 404
    payload = manual_score_response(match_id, actor)
    allowed, reason = actor_can_score(actor, match_id, manager.get_feed_match(match_id))
    payload.update({"can_score": allowed, "reason": reason, "sport": _sport_of(payload.get('match') or {}),
                    "balls": ball_plan_for(payload.get('match') or {}),
                    "hash": state_hash(manager.manual_scores.get(match_id)), "server_time": time.time(),
                    "last_seq": get_officials().last_seq(match_id)})
    return jsonify(payload)


@app.route('/api/v2/umpire/matches/<match_id>/lease', methods=['POST', 'DELETE'])
@umpire_auth
def umpire_lease(actor, match_id):
    """POST {takeover?, force?}: take/renew the scoring lease. DELETE: hand the match back."""
    match_id = resolve_scoring_match_id(match_id)
    store = get_officials()
    if request.method == 'DELETE':
        if actor['role'] in REFEREE_ROLES and request.args.get('force') in ('1', 'true'):
            store.release_lease(match_id)
        else:
            store.release_lease(match_id, actor['holder'])
        return jsonify({"status": "success", "lease": lease_view(store.get_lease(match_id), actor)})
    body = request.get_json(silent=True) or {}
    payload, status = apply_manual_action(match_id, {**body, "action": "lease"}, actor)
    return jsonify(payload), status


@app.route('/api/v2/umpire/matches/<match_id>/reset', methods=['POST'])
@umpire_auth
def umpire_reset(actor, match_id):
    """Referee: start the match's scoring again. Every device's copy is wiped when it next syncs."""
    match_id = resolve_scoring_match_id(match_id)
    payload, status = apply_manual_action(match_id, {"action": "reset"}, actor)
    return jsonify(payload), status


UMPIRE_EVENT_ACTIONS = ('start', 'point', 'game', 'ace', 'fault', 'penalty', 'undo', 'server', 'games', 'rules',
                        'status', 'end', 'lock', 'complete', 'resync', 'stop', 'doubles')
MAX_EVENTS_PER_BATCH = 200


@app.route('/api/v2/umpire/matches/<match_id>/events', methods=['GET', 'POST'])
@umpire_auth
def umpire_events(actor, match_id):
    """
    POST {events: [{id, seq, type, data, at}], status: {battery, signal, queue, app_version}}
      Applies events in order. Each id is applied once (retries are safe). Stops at the first
      rejected event; later ones come back as "not_applied" so the app can show why and resend.
      Returns {accepted, duplicates, rejected, not_applied, state, hash, lease}.
    GET ?after=<srv_seq>: the match's event log after that point (catch-up / takeover).
    """
    match_id = resolve_scoring_match_id(match_id)
    store = get_officials()
    if request.method == 'GET':
        try:
            after = int(request.args.get('after') or 0)
        except ValueError:
            after = 0
        events = store.list_events(match_id, after)
        return jsonify({"status": "success", "events": events,
                        "last_seq": events[-1]['srv_seq'] if events else after})

    # Every sync from an app is signed with its device key (HMAC-SHA256 over "<X-Timestamp>." + body)
    signing_key = store.device_signing_key(actor['holder'])
    signed = False
    if signing_key:
        ok, reason = officials.check_signature(signing_key, request.headers.get('X-Timestamp'),
                                               request.headers.get('X-Signature'), request.get_data())
        if not ok:
            return jsonify({"error": f"Request rejected: {reason}.", "code": "bad_signature",
                            "server_time_ms": int(time.time() * 1000)}), 401
        signed = True

    body = request.get_json(silent=True) or {}
    events = body.get('events') if isinstance(body.get('events'), list) else []
    if len(events) > MAX_EVENTS_PER_BATCH:
        return jsonify({"error": f"At most {MAX_EVENTS_PER_BATCH} events per request.", "code": "too_many"}), 413
    if isinstance(body.get('status'), dict):
        store.update_device_status(actor['holder'], body['status'])

    # The device's copy is from before a referee reset: refuse it all; the app wipes its copy
    epoch = store.reset_info(match_id)["epoch"]
    if isinstance(body.get('epoch'), int) and body['epoch'] < epoch:
        ids = [str((ev if isinstance(ev, dict) else {}).get('id') or '')[:64] for ev in events]
        return jsonify({**manual_score_response(match_id, actor), "hash": state_hash(manager.manual_scores.get(match_id)),
                        "accepted": [], "duplicates": [], "receipts": [],
                        "rejected": [{"id": ids[0], "code": "reset",
                                      "error": "The referee has reset this match."}] if ids else [],
                        "not_applied": ids[1:], "server_time": time.time(),
                        "server_time_ms": int(time.time() * 1000)}), 409 if ids else 200

    accepted, duplicates, rejected, not_applied, receipts = [], [], [], [], []
    last_payload, last_status = None, 200
    for ev in events:
        ev = ev if isinstance(ev, dict) else {}
        client_id = str(ev.get('id') or '').strip()[:64]
        if rejected:
            not_applied.append(client_id)
            continue
        action = str(ev.get('type') or '').lower()
        if not client_id or action not in UMPIRE_EVENT_ACTIONS:
            rejected.append({"id": client_id, "error": "Each event needs an id and a known type.",
                             "code": "bad_event"})
            continue
        event_key = f"{actor['holder']}:{client_id}"
        if store.event_seen(event_key):
            duplicates.append(client_id)
            continue
        data = ev.get('data') if isinstance(ev.get('data'), dict) else {}
        try:
            client_seq = int(ev.get('seq')) if ev.get('seq') is not None else None
        except (TypeError, ValueError):
            client_seq = None
        payload, status = apply_manual_action(match_id, {**data, "action": action}, actor, event_key=event_key,
                                              client_seq=client_seq, client_at=ev.get('at') or '', signed=signed)
        if status == 200 and payload.get('duplicate'):
            duplicates.append(client_id)
            last_payload = payload
        elif status == 200:
            accepted.append(client_id)
            if payload.get('receipt'):
                receipts.append({"id": client_id, **payload['receipt']})
            last_payload = payload
        else:
            rejected.append({"id": client_id, "error": payload.get('error'), "code": payload.get('code'),
                             "lease": payload.get('lease')})
            last_status = status

    if not events:
        # An empty batch is a heartbeat: keep the lease while the umpire is between points
        last_payload, last_status = apply_manual_action(match_id, {"action": "lease"}, actor)
        if last_status != 200:
            return jsonify(last_payload), last_status
    # The match clock the app shows, so graphics show the same time (lease holder only)
    if isinstance(body.get('status'), dict) and body['status'].get('clock'):
        lease = store.get_lease(match_id)
        if lease and lease.get('holder') == actor['holder']:
            note_umpire_clock(match_id, body['status']['clock'])
    if last_payload is None:
        last_payload = {**manual_score_response(match_id, actor),
                        "hash": state_hash(manager.manual_scores.get(match_id))}
    last_payload.pop('receipt', None)
    # Delivery check: which of this device's numbered events the server holds. "missing" lists
    # sequence numbers the device sent later ones after but which never arrived - resend them.
    return jsonify({**last_payload, "accepted": accepted, "duplicates": duplicates, "rejected": rejected,
                    "not_applied": not_applied, "receipts": receipts,
                    "sync": store.device_sync(actor['holder'], match_id),
                    "server_time": time.time(), "server_time_ms": int(time.time() * 1000)}), \
        (200 if not rejected or accepted or duplicates else last_status)


@app.route('/api/v2/umpire/matches/<match_id>/sync', methods=['GET'])
@umpire_auth
def umpire_sync(actor, match_id):
    """Reconcile after reconnecting: what the server holds from this device, and the match's latest state."""
    match_id = resolve_scoring_match_id(match_id)
    store = get_officials()
    return jsonify({"status": "success", "sync": store.device_sync(actor['holder'], match_id),
                    "last_seq": store.last_seq(match_id), "hash": state_hash(manager.manual_scores.get(match_id)),
                    "lease": lease_view(store.get_lease(match_id), actor), "server_time_ms": int(time.time() * 1000)})


@app.route('/api/v2/umpire/presets', methods=['GET'])
@umpire_auth
def umpire_presets(actor):
    return jsonify({k: {"label": v["label"], "rules": manual_scoring.rules_for_preset(k),
                        "sport": "padel" if k.startswith("padel") else "tennis"}
                    for k, v in manual_scoring.PRESETS.items()})


@app.route('/api/v1/manual/presets', methods=['GET'])
def api_manual_presets():
    """Scoring formats offered on the scoring page."""
    return jsonify({k: {"label": v["label"], "rules": manual_scoring.rules_for_preset(k)}
                    for k, v in manual_scoring.PRESETS.items()})


@app.route('/score.webmanifest')
def score_manifest():
    """Web app manifest: 'Add to Home Screen' installs the scoring page as a full-screen app."""
    manifest = {
        "name": "Courtside Scoring",
        "short_name": "Scoring",
        "description": "Courtside tennis and padel scoring",
        "start_url": "/score",
        "scope": "/",
        "display": "fullscreen",
        "display_override": ["fullscreen", "standalone"],
        "orientation": "any",
        "background_color": "#0b0b11",
        "theme_color": "#0b0b11",
        "icons": [
            {"src": url_for('static', filename='icons/score-192.png'), "sizes": "192x192", "type": "image/png"},
            {"src": url_for('static', filename='icons/score-512.png'), "sizes": "512x512", "type": "image/png"},
            {"src": url_for('static', filename='icons/score-512.png'), "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
        ],
    }
    response = make_response(json.dumps(manifest))
    response.headers['Content-Type'] = 'application/manifest+json'
    return response


@app.route('/score')
def score_page():
    """Courtside scoring (phone / iPad): pick a match, set it live, score every point."""
    response = make_response(render_template(
        'score.html',
        match_id=(request.args.get('match') or '').strip(),
        presets={k: v["label"] for k, v in manual_scoring.PRESETS.items()},
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


# ====================================================================
# LTA import: pull profile links + spotter facts for a tournament's entrants
# ====================================================================
LTA_BASE = "https://competitions.lta.org.uk"
LTA_TOURNAMENT_RE = re.compile(r'tournament(?:\.aspx\?id=|/)([0-9A-Fa-f-]{36})')
LTA_HEADERS = {"User-Agent": "Mozilla/5.0 (TennisTickerGFX player import)"}
LTA_IMPORT_WORKERS = 4

# Shared progress for the background import (one run at a time)
lta_import_status = {"running": False, "done": 0, "total": 0, "message": "", "error": ""}


def _lta_text(fragment):
    """Strip tags/entities and collapse whitespace."""
    from html import unescape
    return re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]+>', ' ', fragment or ''))).strip()


def lta_session():
    """requests session that has accepted the LTA cookie wall."""
    session = requests.Session()
    session.headers.update(LTA_HEADERS)
    session.post(f"{LTA_BASE}/cookiewall/Save", data={
        "ReturnUrl": "/", "SettingsOpen": "false",
        "CookiePurposes": ["1", "2", "4", "8", "16"]
    }, allow_redirects=False, timeout=20)
    return session


def lta_tournament_players(session, tournament_id):
    """[{"player_no", "surname", "first", "country"}] for every entrant."""
    resp = session.post(
        f"{LTA_BASE}/tournament/{tournament_id}/Players/GetPlayersContent",
        headers={"X-Requested-With": "XMLHttpRequest"}, timeout=30)
    resp.raise_for_status()
    players = {}
    for no, name, country in re.findall(
            r'player\.aspx\?id=[^&]+&amp;player=(\d+)"[^>]*><span class="nav-link__value">([^<]+)</span></a>'
            r'\s*</h5>\s*(?:<div[^>]*>\s*<small[^>]*>\s*<span class="nav-link"><span class="nav-link__value">([^<]*)</span>)?',
            resp.text):
        surname, _, first = _lta_text(name).partition(',')
        players.setdefault(no, {"player_no": no, "surname": surname.strip(),
                                "first": first.strip(), "country": _lta_text(country)})
    return list(players.values())


def _lta_titles(fragment):
    """Titles/Finals markup -> [{"year", "result", "tournament", "event"}], newest year first."""
    titles, current_year = [], ""
    for year, medal, tname, ename in re.findall(
            r'list__label--loud">(\d{4})</dt>|title="(Winner|Finalist)".*?nav-link__value">([^<]+)</span>'
            r'.*?text--muted">.*?nav-link__value">([^<]+)</span>', fragment, re.S):
        if year:
            current_year = year
            continue
        titles.append({"year": current_year, "result": medal,
                       "tournament": _lta_text(tname), "event": _lta_text(ename)})
    return titles


def _lta_record(text):
    """'396 / 175 (571)' -> [396, 175], or None."""
    m = re.match(r'\s*(\d+)\s*/\s*(\d+)', text or '')
    return [int(m.group(1)), int(m.group(2))] if m else None


LTA_PROFILE_RE = re.compile(r'/player-profile/([0-9A-Fa-f-]{36})')


def lta_player_details(session, tournament_id, player_no):
    """
    Scrape the tournament player page + global profile into bio-ready facts.
    "stats" is the structured part stored as JSON in player_bios.lta_stats.
    """
    page = session.get(f"{LTA_BASE}/sport/player.aspx",
                       params={"id": tournament_id, "player": player_no}, timeout=30).text
    events = [_lta_text(e) for e in re.findall(
        r'event\.aspx\?id=[^"]*" class="nav-link text--link-white"><span class="nav-link__value">([^<]+)', page)]
    guid = LTA_PROFILE_RE.search(page)
    return lta_profile_details(session, f"{LTA_BASE}/player-profile/{guid.group(1)}" if guid else "", events)


def lta_profile_details(session, profile_url, events=None):
    """
    Scrape an LTA player profile (competitions.lta.org.uk/player-profile/<id>) into
    bio-ready facts: {"lta_url", "full_name", "stats"}. Works without a tournament,
    so a single player can be loaded from their profile link or a name search.
    """
    guid = LTA_PROFILE_RE.search(profile_url or "")
    stats = {"member_no": "", "year_of_birth": "", "county": "", "wtn": {}, "records": {},
             "form": [], "titles": [], "events": list(events or []),
             "scraped": datetime.now().strftime("%Y-%m-%d")}
    details = {"lta_url": "", "full_name": "", "stats": stats}
    if not guid:
        return details

    details["lta_url"] = f"{LTA_BASE}/player-profile/{guid.group(1).lower()}"
    prof = session.get(details["lta_url"], timeout=30).text

    head = re.search(r'media__title--large">(.*?)</h2>', prof, re.S)
    if head:
        name = re.search(r'nav-link__value">([^<]+)', head.group(1))
        member = re.search(r'media__title-aside">\((\d+)\)', head.group(1))
        details["full_name"] = _lta_text(name.group(1)) if name else ""
        stats["member_no"] = member.group(1) if member else ""
    yob = re.search(r'Year of Birth:\s*(\d{4})', prof)
    stats["year_of_birth"] = yob.group(1) if yob else ""
    county = re.search(r'title="Play County".*?nav-link__value">([^<]+)', prof, re.S)
    stats["county"] = _lta_text(county.group(1)) if county else ""
    for kind, value in re.findall(
            r'tag-duo__title">(Singles|Doubles)</span>\s*<span class="tag-duo__value">(.*?)</span>', prof, re.S):
        stats["wtn"][kind.lower()] = _lta_text(value)

    # Win-loss per discipline: {"total": {"career": [w, l], "year": [w, l]}, "singles": …}
    for tab in ("Total", "Singles", "Doubles", "Mixed"):
        parts = prof.split(f'id="tabStats{tab}"', 1)
        if len(parts) < 2:
            continue
        block = parts[1].split('id="tabStats', 1)[0]
        record = {}
        for label, value in re.findall(
                r'list__label">(Career|This year)</dt>.*?list__value-start">(.*?)</span>', block, re.S):
            parsed = _lta_record(_lta_text(value))
            if parsed:
                record["career" if label == "Career" else "year"] = parsed
        if record:
            stats["records"][tab.lower()] = record
        if tab == "Total":
            # Recent results, oldest first
            stats["form"] = re.findall(r'match__status"[^>]*>([WL])<', block)

    # Full titles list (the profile itself only shows recent years)
    try:
        full = session.get(f"{details['lta_url']}/PersonHome/TitlesFinals",
                           headers={"X-Requested-With": "XMLHttpRequest"}, timeout=30).text
        stats["titles"] = _lta_titles(full)
    except Exception:
        stats["titles"] = []
    if not stats["titles"] and 'Titles/Finals' in prof:
        stats["titles"] = _lta_titles(prof.split('Titles/Finals', 1)[1])
    return details


def _pct(record):
    won, lost = record
    return round(100 * won / (won + lost)) if won + lost else 0


def _wl(record):
    return f"{record[0]}-{record[1]} ({_pct(record)}%)"


def lta_bio_fields(player, details):
    """Map scraped LTA facts onto player_bios columns."""
    stats = details["stats"]
    total = stats["records"].get("total", {})
    career_parts = []
    if stats["wtn"]:
        career_parts.append("WTN " + " / ".join(f"{k.title()} {v}" for k, v in stats["wtn"].items()))
    if total.get("career"):
        career_parts.append(f"Career W-L {_wl(total['career'])}")
    if total.get("year"):
        career_parts.append(f"{stats['scraped'][:4]} W-L {_wl(total['year'])}")
    wins = sum(1 for t in stats["titles"] if t["result"] == "Winner")
    if wins:
        career_parts.append(f"{wins} title(s)")

    notes_parts = []
    if stats["events"]:
        notes_parts.append("This event: " + "; ".join(stats["events"]))
    if stats["member_no"]:
        notes_parts.append(f"LTA no. {stats['member_no']}")

    # Profile names keep casing like "McGill" but are sometimes typed as
    # "aled smith" / "PAUL THOMAS"; the tournament list is consistently cased.
    full_name = details["full_name"]
    well_cased = full_name and not full_name.isupper() and all(w[:1].isupper() for w in full_name.split())
    first_last = f"{player['first']} {player['surname']}".strip()
    return {
        "display_name": full_name if well_cased else first_last,
        "country": player["country"],
        "born": stats["year_of_birth"],
        "hometown": f"{stats['county']} (county)" if stats["county"] else "",
        "career": " · ".join(career_parts),
        "notes": " · ".join(notes_parts),
        "lta_url": details["lta_url"],
        "lta_stats": json.dumps(stats, ensure_ascii=False),
    }


def parse_lta_stats(bio):
    """Structured LTA stats saved on a bio, or {}."""
    try:
        stats = json.loads((bio or {}).get('lta_stats') or '{}')
        return stats if isinstance(stats, dict) else {}
    except (TypeError, ValueError):
        return {}


def lta_talking_points(stats, name=""):
    """Commentator-ready sentences from structured LTA stats."""
    points = []      # performance lines, most newsworthy first
    background = []  # who/where lines, shown after
    first = (name or "").split(" ")[0] or "They"
    season = (stats.get("scraped") or str(datetime.now().year))[:4]
    records = stats.get("records") or {}
    total = records.get("total") or {}

    # Partner / events at this tournament
    for event in stats.get("events") or []:
        if " with " in event:
            ev, partner = event.split(" with ", 1)
            background.append(f"Partnering {partner} in {ev}.")

    yob = stats.get("year_of_birth")
    if yob and yob.isdigit():
        age = int(season) - int(yob)
        background.append(f"Born in {yob}, so {age} this year" +
                      (f" and playing out of {stats['county']}." if stats.get("county") else "."))
    elif stats.get("county"):
        background.append(f"Plays out of {stats['county']}.")

    career, year = total.get("career"), total.get("year")
    if career and sum(career) >= 5:
        line = f"Career record of {_wl(career)} across {sum(career)} LTA matches"
        if year and sum(year) >= 5:
            diff = _pct(year) - _pct(career)
            if diff >= 10:
                line += f" — and flying in {season} at {_wl(year)}"
            elif diff <= -10:
                line += f" — but a tougher {season} at {_wl(year)}"
            else:
                line += f"; {_wl(year)} in {season}"
        points.append(line + ".")

    # Specialism: one discipline making up most career matches
    split = {k: sum((records.get(k) or {}).get("career") or [0, 0]) for k in ("singles", "doubles", "mixed")}
    played = sum(split.values())
    if played >= 20:
        main = max(split, key=split.get)
        if split[main] / played >= 0.6:
            rec = records[main]["career"]
            background.append(f"Primarily a {main} player — {split[main]} of {played} career matches, "
                          f"winning {_pct(rec)}%.")

    # Current streak from the most recent results
    form = stats.get("form") or []
    if form:
        last = form[-1]
        streak = len(form) - len("".join(form).rstrip(last))
        if streak >= 3:
            points.append(f"{'Won' if last == 'W' else 'Lost'} their last {streak} matches on record.")

    titles = stats.get("titles") or []
    wins = [t for t in titles if t["result"] == "Winner"]
    finals = [t for t in titles if t["result"] == "Finalist"]
    this_season = [t for t in wins if t["year"] == season]
    if this_season:
        names = " and ".join(t["tournament"] for t in this_season[:2])
        lead = "including" if len(this_season) > 2 else "at"
        points.append(f"{len(this_season)} title{'s' if len(this_season) > 1 else ''} in {season}, {lead} {names}.")
    if wins or finals:
        since = min(t["year"] for t in titles if t["year"]) if any(t["year"] for t in titles) else ""
        parts = [f"{len(wins)} title{'s' if len(wins) != 1 else ''}"] if wins else []
        if finals:
            parts.append(f"{len(finals)} runner-up finish{'es' if len(finals) != 1 else ''}")
        points.append(f"{first}'s LTA record shows {' and '.join(parts)}" + (f" since {since}." if since else "."))
        repeat = {}
        for t in wins:
            repeat[t["tournament"]] = repeat.get(t["tournament"], 0) + 1
        best = max(repeat.items(), key=lambda kv: kv[1], default=None)
        if best and best[1] >= 2:
            times = {2: "twice", 3: "three times", 4: "four times", 5: "five times"}.get(best[1], f"{best[1]} times")
            points.append(f"Has won {best[0]} {times}.")
    elif career and sum(career) >= 20:
        points.append("Still chasing a first LTA title or final.")
    return points + background


def lta_candidate_keys(player):
    """Feed name formats an LTA entrant may appear under, as normalised keys."""
    surname, first = player["surname"], player["first"]
    keys = [f"{surname} {first[:1]}", f"{first} {surname}", f"{surname}, {first}", f"{surname} {first}"]
    return [normalize_player_key(k) for k in keys if first]


def match_lta_player_key(player, known_keys):
    """Existing feed/bio key for this entrant, else the feed's 'SURNAME I' style."""
    candidates = lta_candidate_keys(player)
    for key in candidates:
        if key in known_keys:
            return key
    # Compound surnames: the feed may use only the last part ("GIMENO P" for Patricia Gisbert Gimeno)
    last_part = player["surname"].split()[-1] if player["surname"].split() else ""
    if last_part and last_part != player["surname"] and player["first"]:
        short = normalize_player_key(f"{last_part} {player['first'][:1]}")
        if short in known_keys:
            return short
    # Truncated first names in the feed, e.g. "ELIZ MALONEY" for Elizabeth Maloney
    surname, first = player["surname"].upper(), player["first"].upper()
    for key in known_keys:
        rest = None
        if key.endswith(" " + surname):
            rest = key[:-len(surname) - 1]
        elif key.startswith(surname + ", "):
            rest = key[len(surname) + 2:]
        if rest and len(rest) > 1 and first.startswith(rest):
            return key
    return candidates[0] if candidates else ""


# Columns of a bios CSV (export, LTA scrape output, and upload). lta_first /
# lta_surname are optional: when present, rows are matched to the live feed's
# player names on import instead of trusting player_key.
BIO_CSV_COLUMNS = ("player_key", "lta_first", "lta_surname",
                   "display_name", "country", "born", "plays", "hometown", "career", "notes", "lta_url",
                   "lta_stats", "padel_id", "padel_stats", "fip_url", "fip_stats")


def scrape_lta_tournament(tournament_id, progress=None, skip=None):
    """
    Fetch every entrant of an LTA tournament as bio CSV rows. Returns (rows, failed_names).
    skip(player) -> True leaves an entrant out (e.g. their profile was fetched recently).
    """
    session = lta_session()
    entrants = lta_tournament_players(session, tournament_id)
    lta_import_status["entrants"] = len(entrants)
    if skip:
        entrants = [p for p in entrants if not skip(p)]
    if progress:
        progress(0, len(entrants))
    done = [0]

    def fetch(p):
        try:
            return p, lta_player_details(session, tournament_id, p["player_no"])
        except Exception as e:
            print(f"LTA scrape: failed for player {p['player_no']}: {e}")
            return p, None
        finally:
            done[0] += 1
            if progress:
                progress(done[0], len(entrants))

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(LTA_IMPORT_WORKERS) as pool:
        results = list(pool.map(fetch, entrants))

    rows, failed = [], []
    for player, details in results:
        if details is None:
            failed.append(f"{player['first']} {player['surname']}")
            continue
        rows.append({"player_key": (lta_candidate_keys(player) or [""])[0],
                     "lta_first": player["first"], "lta_surname": player["surname"],
                     **lta_bio_fields(player, details)})
    rows.sort(key=lambda r: (r["lta_surname"].upper(), r["lta_first"].upper()))
    return rows, failed


def merge_bio_rows(rows, overwrite=False):
    """
    Save bio rows into player_bios. Rows carrying LTA names are matched to the
    live feed's player keys; others use player_key as-is. Unless overwrite is
    set, only empty fields are filled so staff-entered text is never lost.
    Returns a summary string.
    """
    # Linked duplicate keys still match, and resolve to the player they were linked to
    known_keys = set(collect_known_players()) | set(manager.player_aliases)

    # A surname + initial shared by two rows can't be matched safely
    short_counts = {}
    for row in rows:
        if row.get("lta_surname"):
            short = lta_candidate_keys({"first": row.get("lta_first") or "", "surname": row["lta_surname"]})[:1]
            if short:
                short_counts[short[0]] = short_counts.get(short[0], 0) + 1

    created = updated = unchanged = 0
    skipped = []
    claimed = {}  # feed key -> row label, so two rows never merge into one bio
    for row in rows:
        surname = (row.get("lta_surname") or "").strip()
        if surname:
            label = f"{row.get('lta_first') or ''} {surname}".strip()
            key = match_lta_player_key({"first": (row.get("lta_first") or "").strip(), "surname": surname}, known_keys)
            if short_counts.get(key, 0) > 1:
                skipped.append(f"{label} (ambiguous name)")
                continue
        else:
            key = normalize_player_key(row.get("player_key") or row.get("display_name"))
            label = key
        if not key:
            skipped.append(f"{label or 'row'} (no name)")
            continue
        key = manager.resolve_player_key(key)
        if key in claimed:
            skipped.append(f"{label} (same feed name as {claimed[key]})")
            continue
        claimed[key] = label

        existing = manager.get_player_bio(key) or {}
        incoming = {c: str(row.get(c) or '').strip() for c in manager.PLAYER_BIO_FIELDS}
        if overwrite:
            fields = {c: incoming[c] or existing.get(c) or '' for c in manager.PLAYER_BIO_FIELDS}
        else:
            fields = {c: existing.get(c) or incoming[c] for c in manager.PLAYER_BIO_FIELDS}
        # Scraped stats are machine data: a newer scrape always refreshes them
        for col in ('lta_stats', 'padel_stats', 'fip_stats'):
            if incoming[col]:
                fields[col] = incoming[col]
        if existing and all((existing.get(c) or '') == fields[c] for c in manager.PLAYER_BIO_FIELDS):
            unchanged += 1
            continue
        if manager.save_player_bio(key, fields):
            if existing:
                updated += 1
            else:
                created += 1
        else:
            skipped.append(f"{label} (save failed)")

    summary = (f"{created} new bio(s), {updated} updated, {unchanged} unchanged, {len(skipped)} skipped.")
    if skipped:
        summary += " Skipped: " + ", ".join(skipped)
    return summary


def bio_rows_to_csv(rows):
    import csv
    import io
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=BIO_CSV_COLUMNS, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def bio_rows_from_csv(text):
    import csv
    import io
    return list(csv.DictReader(io.StringIO(text.lstrip('﻿'))))


LTA_PLAYERS_REFRESH_HOURS = 6   # automatic re-import of the tournament's entrants (entries/draws change)


def run_lta_import(tournament_id, incremental=False):
    """
    Background job: scrape an LTA tournament straight into player_bios.
    incremental: skip entrants whose LTA profile was fetched in the last LTA_REFRESH_HOURS
    (the automatic refresh - only new entrants and stale profiles are fetched).
    """
    status = lta_import_status

    def progress(done, total):
        status.update(done=done, total=total, message=f"Fetched {done}/{total} LTA profiles…")

    skip = None
    if incremental:
        known_keys = set(collect_known_players()) | set(manager.player_aliases)
        bios = manager.get_all_player_bios()
        cutoff = (datetime.now() - timedelta(hours=LTA_REFRESH_HOURS)).strftime("%Y-%m-%d")

        def skip(player):
            key = manager.resolve_player_key(match_lta_player_key(player, known_keys))
            return (parse_lta_stats(bios.get(key)).get("scraped") or "") >= cutoff

    try:
        rows, failed = scrape_lta_tournament(tournament_id, progress, skip=skip)
        entrants = status.get("entrants", len(rows))
        status["message"] = (f"LTA players imported ({entrants} entrant(s)"
                             + (f", {entrants - len(rows) - len(failed)} already up to date" if incremental else "")
                             + "): " + merge_bio_rows(rows))
        if failed:
            status["message"] += " Fetch failed: " + ", ".join(failed)
        if manager:
            manager.save_setting("lta_players_import", json.dumps({
                "tournament_id": tournament_id, "at": int(time.time()), "entrants": entrants,
                "message": status["message"][:600]}))
    except Exception as e:
        status["error"] = f"LTA import failed: {e}"
    finally:
        status["running"] = False


def start_lta_player_import(tournament_id, incremental=False):
    """Start the player import in the background unless one is running. Returns True if started."""
    if not tournament_id or manager is None or lta_import_status["running"]:
        return False
    tournament_id = tournament_id.lower()
    lta_import_status.update(running=True, done=0, total=0, error="", message="Opening LTA tournament…")
    Thread(target=run_lta_import, args=(tournament_id, incremental), daemon=True).start()
    return True


def lta_players_last_import():
    try:
        return json.loads(manager.get_setting("lta_players_import") or "{}") if manager else {}
    except ValueError:
        return {}


def lta_players_info():
    """Player import status for the Config page."""
    last = lta_players_last_import()
    current = last.get("tournament_id") == lta_schedule.get("tournament_id")
    return {
        "running": lta_import_status["running"],
        "progress": lta_import_status.get("message") if lta_import_status["running"] else "",
        "error": lta_import_status.get("error") or "",
        "at": datetime.fromtimestamp(last["at"]).strftime('%Y-%m-%d %H:%M') if current and last.get("at") else "",
        "entrants": last.get("entrants") if current else None,
        "message": last.get("message") if current else "",
        "refresh_hours": LTA_PLAYERS_REFRESH_HOURS,
    }


@app.route('/api/v1/lta_players_status', methods=['GET'])
def api_lta_players_status():
    return jsonify(lta_players_info())


def lta_players_tick():
    """Scheduler: keep the current LTA tournament's players imported (new tournament, or every few hours)."""
    tid = lta_schedule.get("tournament_id")
    if not tid:
        return
    last = lta_players_last_import()
    stale = time.time() - (last.get("at") or 0) > LTA_PLAYERS_REFRESH_HOURS * 3600
    if last.get("tournament_id") != tid or stale:
        start_lta_player_import(tid, incremental=last.get("tournament_id") == tid)


@app.route('/api/v1/lta_import', methods=['GET', 'POST'])
def api_lta_import():
    """POST {url}: start importing an LTA tournament's players. GET: progress."""
    if request.method == 'POST':
        if manager is None:
            return jsonify({"error": "Cache manager not initialized."}), 503
        if lta_import_status["running"]:
            return jsonify({"error": "An LTA import is already running.", **lta_import_status}), 409
        source = (request.form.get('url') or (request.get_json(silent=True) or {}).get('url') or '').strip()
        found = LTA_TOURNAMENT_RE.search(source)
        if not found:
            return jsonify({"error": "Paste an LTA tournament link, e.g. "
                                     f"{LTA_BASE}/tournament/<id>/players"}), 400
        start_lta_player_import(found.group(1))
    return jsonify(lta_import_status)


# --------------------------------------------------------------------
# LTA lookup for every feed player (tennis counterpart of the Padel API / FIP imports):
# no tournament link needed - saved LTA profile links are refreshed, the rest are
# found with LTA's public player search and accepted only on a single exact-name match.
# --------------------------------------------------------------------
LTA_REFRESH_HOURS = 20
lta_feed_import_status = {"running": False, "done": 0, "total": 0, "message": "", "error": ""}
_LTA_SEARCH_RESULT_RE = re.compile(
    r'href="/player-profile/([0-9A-Fa-f-]{36})" class="nav-link media__link">'
    r'<span class="nav-link__value">([^<]+)</span></a>\s*(?:<span class="media__title-aside">\((\d+)\))?')


def lta_find_player(session, name):
    """
    (profile_url, reason) for a "First Surname" via LTA's player search. profile_url is
    "" unless exactly one result has exactly this name (accents/case/punctuation ignored);
    reason is then "not found" or "ambiguous (n players)".
    """
    wanted = _padel_name(name)
    if not wanted:
        return "", "no name"
    resp = session.get(f"{LTA_BASE}/find/player", params={"q": name}, timeout=30)
    resp.raise_for_status()
    exact = {guid.lower() for guid, found, _member in _LTA_SEARCH_RESULT_RE.findall(resp.text)
             if _padel_name(_lta_text(found)) == wanted}
    if len(exact) == 1:
        return f"{LTA_BASE}/player-profile/{exact.pop()}", ""
    return "", ("not found" if not exact else f"ambiguous ({len(exact)} players)")


def _lta_bio_update(bio, name, country, details):
    """Bio columns after adding LTA profile data: staff-entered text is kept, empty fields are filled."""
    first, _, surname = (name or "").strip().partition(" ")
    found = lta_bio_fields({"first": first, "surname": surname, "country": country}, details)
    fields = {c: bio.get(c) or '' for c in manager.PLAYER_BIO_FIELDS}
    for col in ("display_name", "country", "born", "hometown", "career", "notes"):
        fields[col] = fields[col] or found[col]
    fields["lta_url"], fields["lta_stats"] = found["lta_url"], found["lta_stats"]
    return fields


def run_lta_feed_import(force=False):
    """Background job: load LTA profile data for every player in the feed (see section comment)."""
    status = lta_feed_import_status
    try:
        players = collect_known_players()
        bios = manager.get_all_player_bios(include_aliases=False)
        cutoff = (datetime.now() - timedelta(hours=LTA_REFRESH_HOURS)).strftime("%Y-%m-%d")
        todo, fresh, no_name = [], 0, 0
        for key, info in players.items():
            bio = bios.get(key) or {}
            if not force and bio.get('lta_url') and (parse_lta_stats(bio).get("scraped") or "") >= cutoff:
                fresh += 1
            elif bio.get('lta_url') or padel_search_name(key, bio, info["name"]):
                todo.append((key, info))
            else:
                no_name += 1   # only "SURNAME I" known: too ambiguous to search
        session = lta_session()
        status.update(total=len(todo), message=f"Looking up {len(todo)} player(s) on LTA…")
        done = [0]

        def fetch(item):
            key, info = item
            bio = bios.get(key) or {}
            name = padel_search_name(key, bio, info["name"])
            try:
                url, reason = (bio['lta_url'], "") if bio.get('lta_url') else lta_find_player(session, name)
                details = lta_profile_details(session, url) if url else None
                if details and details["lta_url"]:
                    # Feed name (properly cased) as the fallback display name; LTA's own is preferred
                    return key, (bio.get('display_name') or info["name"], bio.get('country') or info["country"],
                                 details), ""
                return key, None, reason or "profile not readable"
            except Exception as e:
                print(f"LTA lookup: failed for {key}: {e}")
                return key, None, "error"
            finally:
                done[0] += 1
                status.update(done=done[0], message=f"Checked {done[0]}/{len(todo)} players on LTA…")

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(LTA_IMPORT_WORKERS) as pool:
            results = list(pool.map(fetch, todo))
        saved, ambiguous, missing, failed = 0, [], 0, []
        for key, found, reason in results:
            if found and manager.save_player_bio(key, _lta_bio_update(manager.get_player_bio(key) or {}, *found)):
                saved += 1
            elif reason.startswith("ambiguous"):
                ambiguous.append(f"{players[key]['name']} ({reason[11:-1]})")
            elif reason == "error" or found:
                failed.append(players[key]["name"])
            else:
                missing += 1
        status["message"] = (f"LTA lookup finished: {saved} player(s) updated, {missing} not on LTA, "
                             f"{fresh} already up to date"
                             + (f", {no_name} with only an initial (add their full name to look them up)" if no_name else "")
                             + ".")
        if ambiguous:
            status["message"] += (" Several LTA players share these names - paste the right profile link on the"
                                  " player: " + ", ".join(ambiguous) + ".")
        if failed:
            status["message"] += " Failed: " + ", ".join(failed) + "."
    except Exception as e:
        status["error"] = f"LTA lookup failed: {e}"
    finally:
        status["running"] = False


@app.route('/api/v1/lta_feed_import', methods=['GET', 'POST'])
def api_lta_feed_import():
    """POST: look up every feed player on LTA ({force: 1} refetches all). GET: progress."""
    if request.method == 'POST':
        if manager is None:
            return jsonify({"error": "Cache manager not initialized."}), 503
        if lta_feed_import_status["running"]:
            return jsonify({"error": "An LTA lookup is already running.", **lta_feed_import_status}), 409
        force = (request.form.get('force') or (request.get_json(silent=True) or {}).get('force')) in ('1', 1, True)
        lta_feed_import_status.update(running=True, done=0, total=0, error="", message="Starting LTA lookup…")
        Thread(target=run_lta_feed_import, args=(force,), daemon=True).start()
    return jsonify(lta_feed_import_status)


@app.route('/players/export.csv', methods=['GET'])
def players_export_csv():
    """Download every saved bio as CSV (backup, or to edit and re-upload)."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503
    rows = [dict(bio, player_key=key) for key, bio in sorted(manager.get_all_player_bios(include_aliases=False).items())]
    response = make_response(bio_rows_to_csv(rows))
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=player_bios.csv'
    return response


# ====================================================================
# Padel API import (padelapi.org): pro ranking, Elo, career stats,
# partner, age, height, side for players on the FIP / Premier Padel tours
# ====================================================================
PADEL_API_BASE = "https://padelapi.org/api"
# The free plan allows 10 requests a minute; raise for paid plans (Plus/Pro 60, Business 500)
PADEL_API_RATE_PER_MIN = int(os.getenv("PADEL_API_RATE_PER_MIN", "10"))
PADEL_API_SEARCH_BATCH = 10    # names per /players search (the API takes comma-separated names)
PADEL_API_REFRESH_HOURS = 20   # players fetched more recently than this are skipped on import
# Feed / LTA countries -> ISO alpha-2, for telling same-named players apart
PADEL_COUNTRY_CODES = {"GBR": "GB", "GREAT BRITAIN": "GB", "UNITED KINGDOM": "GB", "ENGLAND": "GB", "ENG": "GB",
                       "SCOTLAND": "GB", "SCO": "GB", "WALES": "GB", "WAL": "GB", "IRL": "IE", "IRELAND": "IE",
                       "ESP": "ES", "SPAIN": "ES", "ARG": "AR", "ARGENTINA": "AR", "ITA": "IT", "ITALY": "IT",
                       "FRA": "FR", "FRANCE": "FR", "POR": "PT", "PRT": "PT", "PORTUGAL": "PT", "BEL": "BE",
                       "BELGIUM": "BE", "NED": "NL", "NLD": "NL", "NETHERLANDS": "NL", "SWE": "SE", "SWEDEN": "SE",
                       "GER": "DE", "DEU": "DE", "GERMANY": "DE", "USA": "US", "UNITED STATES": "US",
                       "BRA": "BR", "BRAZIL": "BR", "MEX": "MX", "MEXICO": "MX", "CHI": "CL", "CHL": "CL",
                       "CHILE": "CL", "PAR": "PY", "PRY": "PY", "PARAGUAY": "PY", "URU": "UY", "URY": "UY",
                       "QAT": "QA", "QATAR": "QA", "UAE": "AE", "ARE": "AE", "DEN": "DK", "DNK": "DK",
                       "FIN": "FI", "FINLAND": "FI", "SUI": "CH", "CHE": "CH", "SWITZERLAND": "CH",
                       "AUT": "AT", "AUSTRIA": "AT", "POL": "PL", "POLAND": "PL", "EGY": "EG", "EGYPT": "EG"}
PADEL_ROUNDS = {1: "a final", 2: "a semi-final", 4: "a quarter-final", 8: "the last 16", 16: "the last 32"}

padel_import_status = {"running": False, "done": 0, "total": 0, "message": "", "error": ""}


class PadelApiError(Exception):
    pass


class PadelApiPlanError(PadelApiError):
    """402: the endpoint isn't part of the token's plan."""


class PadelApiClient:
    """Bearer-token client that spaces requests out to stay inside the plan's per-minute limit."""

    def __init__(self, token, per_minute=None):
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
        self.interval = 60.0 / max(1, per_minute or PADEL_API_RATE_PER_MIN)
        self.last_call = 0.0
        self.remaining = None   # X-RateLimit-Remaining from the last response
        self.stats_in_plan = True   # /players/{id}/stats needs a paid plan; set False after a 402
        self.lock = Lock()

    def get(self, path, **params):
        for attempt in range(3):
            with self.lock:
                wait = self.last_call + self.interval - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last_call = time.time()
                resp = self.session.get(f"{PADEL_API_BASE}{path}", params=params, timeout=30)
            self.remaining = resp.headers.get("X-RateLimit-Remaining", self.remaining)
            if resp.status_code == 429 and attempt < 2:
                time.sleep(int(resp.headers.get("Retry-After") or 60))
                continue
            if resp.status_code == 401:
                raise PadelApiError("Padel API rejected the token - check it on the Players page.")
            if resp.status_code == 402:
                raise PadelApiPlanError(f"Padel API: {path} isn't included in your plan.")
            if resp.status_code == 429:
                raise PadelApiError("Padel API rate limit reached - try again later.")
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
        return None


def padel_api_token():
    """Token saved on the Players page, else the PADEL_API_TOKEN env var."""
    return ((manager.get_setting("padel_api_token") if manager else None)
            or os.getenv("PADEL_API_TOKEN", "")).strip()


def _padel_name(name):
    """'Agustín  Tapia-Gómez' -> 'agustin tapia gomez' (the API strips accents too)."""
    import unicodedata
    plain = unicodedata.normalize('NFKD', name or '').encode('ascii', 'ignore').decode()
    return " ".join(re.findall(r'[a-z]+', plain.lower()))


def _padel_country(country):
    country = (country or '').strip().upper()
    return PADEL_COUNTRY_CODES.get(country, country if len(country) == 2 else '')


def padel_search_name(key, bio, feed_name=""):
    """'First Surname' to search for, or "" when only an initial is known ("SMITH J")."""
    name = _padel_name(bio.get('display_name') or _feed_full_name(feed_name or key))
    words = name.split()
    return name if len(words) >= 2 and min(len(words[0]), len(words[-1])) >= 2 else ""


def padel_search(client, names):
    """Every API player matching any of the names (one paginated search per batch)."""
    found = []
    for i in range(0, len(names), PADEL_API_SEARCH_BATCH):
        page = 1
        while True:
            resp = client.get("/players", name=",".join(names[i:i + PADEL_API_SEARCH_BATCH]), page=page)
            found.extend((resp or {}).get("data") or [])
            meta = (resp or {}).get("meta") or {}
            if not meta or meta.get("current_page", 1) >= meta.get("last_page", 1):
                break
            page += 1
    return found


def padel_match_player(name, country, results):
    """
    The API player for a "first surname" name, or None unless exactly one fits.
    Exact names win; failing that a profile with extra surnames ("ariana sanchez"
    -> "Ariana Sanchez Fallada"). Nationality breaks ties.
    """
    exact = [p for p in results if _padel_name(p.get("name")) == name]
    candidates = exact or [p for p in results if _padel_name(p.get("name")).startswith(name + " ")]
    code = _padel_country(country)
    if len(candidates) > 1 and code:
        candidates = [p for p in candidates if p.get("nationality") == code]
    unique = {p["id"]: p for p in candidates}
    return next(iter(unique.values())) if len(unique) == 1 else None


def padel_player_details(client, player):
    """API player resource + stats + current partner -> the dict stored as player_bios.padel_stats."""
    pid = player["id"]
    details = {k: player.get(k) for k in ("id", "name", "category", "nationality", "ranking", "points", "elo",
                                          "height", "side", "hand", "birthplace", "birthdate", "age", "url",
                                          "photo_url")}
    stats = {}
    if client.stats_in_plan:
        try:
            stats = client.get(f"/players/{pid}/stats") or {}
        except PadelApiPlanError:
            client.stats_in_plan = False   # don't spend the rest of the run's quota on it
    details["stats"] = {k: stats.get(k) for k in ("matches_played", "matches_won", "win_percentage", "sets_won",
                                                  "sets_lost", "games_won", "games_lost", "titles", "finals",
                                                  "semifinals", "best_round", "performance_since", "coverage")}
    pairs = client.get(f"/players/{pid}/pairs") or []
    pairs = pairs.get("data") or [] if isinstance(pairs, dict) else pairs
    # The pair marked current, else whoever they played with most recently
    latest = max(pairs, key=lambda p: (p.get("status") == "current", p.get("last_match_at") or ""), default=None)
    partner = next((p for p in (latest or {}).get("players") or [] if p.get("id") != pid), None)
    details["partner"] = ({"id": partner.get("id"), "name": partner.get("name"),
                           "nationality": partner.get("nationality"), "ranking": partner.get("ranking"),
                           "last_match_at": (latest.get("last_match_at") or "")[:10]} if partner else {})
    details["scraped"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    return details


def padel_bio_fields(details):
    """Padel API facts for empty born / plays columns, plus the padel_* columns themselves."""
    born = ""
    if details.get("birthdate"):
        y, m, d = details["birthdate"][:10].split("-")
        born = f"{d}/{m}/{y}"
    born = ", ".join(x for x in (born, details.get("birthplace")) if x)
    side = {"drive": "Drive (right) side", "backhand": "Backhand (left) side"}.get(details.get("side") or "", "")
    hand = f"{details['hand'].title()}-handed" if details.get("hand") else ""
    return {"born": born, "plays": ", ".join(x for x in (hand, side) if x),
            "padel_id": str(details.get("id") or ""), "padel_stats": json.dumps(details, ensure_ascii=False)}


def parse_padel_stats(bio):
    """Structured Padel API data saved on a bio, or {}."""
    try:
        stats = json.loads((bio or {}).get('padel_stats') or '{}')
        return stats if isinstance(stats, dict) else {}
    except (TypeError, ValueError):
        return {}


def padel_talking_points(details, name="", split=False):
    """Commentator-ready sentences from Padel API data (split=True: (performance, background))."""
    if not details:
        return ([], []) if split else []
    points, background = [], []
    first = (name or details.get("name") or "").split(" ")[0] or "They"
    tour = {"men": "men's", "women": "women's"}.get(details.get("category"), "")
    if details.get("ranking"):
        line = f"World number {details['ranking']} in the official {tour} padel ranking".replace("  ", " ")
        if details.get("points"):
            line += f" with {details['points']} points"
        points.append(line + ".")
    stats = details.get("stats") or {}
    played, won = stats.get("matches_played") or 0, stats.get("matches_won") or 0
    if played >= 5:
        since = (stats.get("performance_since") or "")[:4]
        points.append(f"Pro tour record of {_wl([won, played - won])}" + (f" since {since}." if since else "."))
    titles, finals = stats.get("titles") or 0, stats.get("finals") or 0
    if titles or finals:
        parts = [f"{titles} pro title{'s' if titles != 1 else ''}"] if titles else []
        if finals:
            parts.append(f"{finals} final{'s' if finals != 1 else ''}")
        points.append(f"{first} has " + " from ".join(parts) + ".")
    elif stats.get("best_round") in PADEL_ROUNDS and played >= 5:
        points.append(f"Best pro run so far: {PADEL_ROUNDS[stats['best_round']]}.")
    if details.get("elo"):
        background.append(f"Padel API Elo rating {details['elo']}.")

    partner = details.get("partner") or {}
    if partner.get("name"):
        background.append(f"Most recent pro partner: {partner['name']}" +
                          (f" ({partner['nationality']})" if partner.get("nationality") else "") + ".")
    who = []
    if details.get("age"):
        who.append(f"{details['age']} years old")
    if details.get("birthplace"):
        who.append(f"born in {details['birthplace']}")
    if details.get("height"):
        who.append(f"{details['height'] / 100:.2f} m tall")
    if who:
        background.append(f"{first} is " + ", ".join(who) + ".")
    side = {"drive": "drive (right)", "backhand": "backhand (left)"}.get(details.get("side") or "")
    if side or details.get("hand") == "left":
        line = f"Plays the {side} side" if side else "Plays"
        if details.get("hand") == "left":
            line += " and is left-handed" if side else " left-handed"
        background.append(line + ".")
    return (points, background) if split else points + background


def padel_fetch_by_id(client, padel_id):
    player = client.get(f"/players/{padel_id}")
    player = (player or {}).get("data", player) if isinstance(player, dict) else None
    return padel_player_details(client, player) if player and player.get("id") else None


def _padel_bio_update(bio, details):
    """Bio columns after adding Padel API data: staff-entered born / plays are never replaced."""
    found = padel_bio_fields(details)
    fields = {c: bio.get(c) or '' for c in manager.PLAYER_BIO_FIELDS}
    for col in ("born", "plays"):
        fields[col] = fields[col] or found[col]
    fields["padel_id"], fields["padel_stats"] = found["padel_id"], found["padel_stats"]
    return fields


def run_padel_import(token, force=False):
    """
    Background job: match every known player to Padel API and save their pro data.
    Players with a saved Padel API ID are refreshed by ID; the rest are searched by
    name in batches. Requests are throttled to the plan's per-minute limit.
    """
    status = padel_import_status
    try:
        client = PadelApiClient(token)
        players = collect_known_players()
        bios = manager.get_all_player_bios(include_aliases=False)
        cutoff = (datetime.now() - timedelta(hours=PADEL_API_REFRESH_HOURS)).strftime("%Y-%m-%d %H:%M")
        by_id, by_name, fresh = {}, {}, 0
        for key, info in players.items():
            bio = bios.get(key) or {}
            if not force and (parse_padel_stats(bio).get("scraped") or "") > cutoff:
                fresh += 1
            elif bio.get('padel_id'):
                by_id[key] = bio['padel_id']
            else:
                name = padel_search_name(key, bio, info["name"])
                if name:
                    by_name[key] = (name, bio.get('country') or info["country"])

        status.update(message=f"Searching Padel API for {len(by_name)} player name(s)…")
        results = padel_search(client, sorted({n for n, _c in by_name.values()}))
        matched = {key: padel_match_player(name, country, results) for key, (name, country) in by_name.items()}
        todo = [(key, None, pid) for key, pid in by_id.items()] + [(k, p, None) for k, p in matched.items() if p]

        saved, failed = [], []
        status.update(done=0, total=len(todo))
        for n, (key, player, pid) in enumerate(todo, start=1):
            status.update(done=n, message=f"Fetching Padel API stats {n}/{len(todo)}"
                                           f" ({n * 2 * client.interval / 60:.0f} of ~{len(todo) * 2 * client.interval / 60:.0f} min)…")
            try:
                details = padel_fetch_by_id(client, pid) if pid else padel_player_details(client, player)
                if details and manager.save_player_bio(key, _padel_bio_update(bios.get(key) or {}, details)):
                    saved.append(key)
                else:
                    failed.append(key)
            except PadelApiError:
                raise
            except Exception as e:
                print(f"Padel API import: failed for {key}: {e}")
                failed.append(key)

        not_found = len(by_name) - sum(1 for p in matched.values() if p)
        status["message"] = (f"Padel API import finished: {len(saved)} player(s) updated, {not_found} not found"
                             f" on Padel API (it covers pro tours only), {fresh} already up to date.")
        if failed:
            status["message"] += " Failed: " + ", ".join(failed)
        if not client.stats_in_plan:
            status["message"] += " Career stats (titles, win-loss) need a higher Padel API plan, so were skipped."
        if client.remaining is not None:
            status["message"] += f" {client.remaining} request(s) left this minute."
    except Exception as e:
        status["error"] = f"Padel API import failed: {e}"
    finally:
        status["running"] = False


@app.route('/api/v1/padel_import', methods=['GET', 'POST'])
def api_padel_import():
    """POST: start matching every known player to Padel API ({force: 1} refetches all). GET: progress."""
    if request.method == 'POST':
        if manager is None:
            return jsonify({"error": "Cache manager not initialized."}), 503
        if padel_import_status["running"]:
            return jsonify({"error": "A Padel API import is already running.", **padel_import_status}), 409
        token = padel_api_token()
        if not token:
            return jsonify({"error": "Save your Padel API token first."}), 400
        force = (request.form.get('force') or (request.get_json(silent=True) or {}).get('force')) in ('1', 1, True)
        padel_import_status.update(running=True, done=0, total=0, error="", message="Starting Padel API import…")
        Thread(target=run_padel_import, args=(token, force), daemon=True).start()
    return jsonify({**padel_import_status, "has_token": bool(padel_api_token())})


# ====================================================================
# FIP website (padelfip.com): scraped to fill what Padel API lacks -
# players outside its coverage (e.g. FIP Beyond), season / career
# win-loss, titles, best rank, latest results and coaches
# ====================================================================
FIP_BASE = "https://www.padelfip.com"
FIP_PLAYER_URL_RE = re.compile(r'^https?://(?:www\.)?padelfip\.com/player/[a-z0-9-]+/?$', re.I)
FIP_HEADERS = {"User-Agent": "Mozilla/5.0 (TennisTickerGFX player import)"}
FIP_IMPORT_WORKERS = 4

fip_import_status = {"running": False, "done": 0, "total": 0, "message": "", "error": ""}


def fip_session():
    session = requests.Session()
    session.headers.update(FIP_HEADERS)
    return session


def fip_find_player(session, name, country=''):
    """
    padelfip.com profile URL for a normalised "first surname", or "" unless one
    profile fits. Exact names win, then profiles adding surnames; country breaks ties.
    """
    resp = session.get(f"{FIP_BASE}/wp-json/wp/v2/player",
                       params={"search": name, "per_page": 50, "_fields": "link,title"}, timeout=30)
    resp.raise_for_status()
    # Pairs have their own entries ("Ariana Sanchez / Paula Josemaria"): skip them
    found = [(_padel_name(_lta_text(p["title"]["rendered"])), p["link"]) for p in resp.json()
             if "/" not in p["title"]["rendered"]]
    candidates = [link for n, link in found if n == name] or [link for n, link in found if n.startswith(name + " ")]
    code = _padel_country(country)
    if len(candidates) > 1 and code:
        # FIP shows three-letter codes; compare via the same alpha-2 mapping
        candidates = [link for link in candidates
                      if _padel_country(fip_player_details(session, link).get("country")) == code]
    return candidates[0] if len(candidates) == 1 else ""


def _fip_wl(text):
    m = re.match(r'\s*(\d+)\s*-\s*(\d+)', text or '')
    return [int(m.group(1)), int(m.group(2))] if m else None


def _fip_title(text):
    """'FIP BEYOND B2 LONDON' -> 'FIP Beyond B2 London'."""
    return re.sub(r'\bFip\b', 'FIP', (text or '').title())


def _fip_value(text):
    """Placeholder dashes ("--", "-", "(--)") -> ""."""
    text = _lta_text(text)
    return "" if re.fullmatch(r'[\s()\-–]*', text) else text


def fip_player_details(session, url):
    """Scrape a padelfip.com player page into the dict stored as player_bios.fip_stats."""
    page = session.get(url, timeout=30).text
    # The page ships commented-out template blocks with dummy figures: drop them first
    page = re.sub(r'<!--.*?-->', '', page, flags=re.S)
    stats = {"name": "", "country": "", "ranking": "", "rank": "", "points": "", "ranking_date": "",
             "season": {}, "career": {}, "partner": {}, "age": "", "dob": "", "birthplace": "",
             "height": "", "position": "", "coaches": [], "tournaments": [],
             "scraped": datetime.now().strftime("%Y-%m-%d %H:%M")}

    item = page.split('class="player__item"', 1)[-1]
    for field, pattern in (("rank", r'player__number">\s*(\d+)'),
                           ("name", r'player__name">(.*?)</h2>'),
                           ("country", r'player__country">([^<]*)<'),
                           ("points", r'player__pointTNumber">\s*(\d+)')):
        m = re.search(pattern, item, re.S)
        stats[field] = _fip_value(m.group(1)) if m else ""
    ranking = re.search(r'topplayer__title">([^<]+)<', page)
    stats["ranking"] = re.sub(r'\bFip\b', 'FIP', _lta_text(ranking.group(1))) if ranking else ""
    updated = re.search(r'player__update">.*?(\d{2}/\d{2}/\d{4})', page, re.S)
    stats["ranking_date"] = updated.group(1) if updated else ""

    # Season and career summary rows: Best Rank / W-l / Titles / Race or Cons. Win
    for row_class, name in (("tab__year", "season"), ("tab__career", "career")):
        m = re.search(rf'tab__row {row_class}">\s*<div class="tab__name">([^<]*)</div>(.*?)</div>\s*</div>\s*</div>',
                      page, re.S)
        if not m:
            continue
        row = {"year": _lta_text(m.group(1))} if name == "season" else {}
        for title, value in re.findall(r'tab__title">([^<]+)</p>\s*<span class="tab__value">([^<]*)<',
                                       m.group(2)):
            key = {"best rank": "best_rank", "w-l": "wl", "titles": "titles", "race": "race",
                   "cons. win": "cons_win"}.get(_lta_text(title).lower())
            if key:
                row[key] = _fip_wl(value) if key == "wl" else _fip_value(value)
        stats[name] = row

    partner = re.search(r'player__pairedName">.*?<a[^>]*href="([^"]+)"[^>]*>([^<]+)</a>'
                        r'(?:.*?player__pairedCountry">([^<]*)<)?', page, re.S)
    if partner:
        stats["partner"] = {"name": _lta_text(partner.group(2)), "url": partner.group(1),
                            "country": _lta_text(partner.group(3) or '')}

    # Player details: one overview__mirror block per field
    details = page.split('id="overview"', 1)[-1].split('<div class="overview__content', 1)[0]
    for block in details.split('<div class="overview__mirror')[1:]:
        title, _, body = block.split('overview__title">', 1)[-1].partition('</span>')
        title = _lta_text(title).lower()
        if title == "age":
            m = re.match(r'\s*(\d*)\s*\(([^)]*)\)', _lta_text(body))
            stats["age"], stats["dob"] = (m.group(1), _fip_value(m.group(2))) if m else ("", "")
        elif title == "born in":
            stats["birthplace"] = _fip_value(body)
        elif title == "height":
            height = _fip_value(body)
            stats["height"] = "" if height.startswith("--") else height.replace(" CM", " m")
        elif title == "playing position":
            stats["position"] = _fip_value(body)
        elif title == "coaches":
            stats["coaches"] = [c for c in (_fip_value(x) for x in re.findall(r'<p[^>]*>(.*?)</p>', body, re.S)) if c]

    # Counted tournaments, newest first
    table = page.split('id="data-tournament-table"', 1)
    if len(table) > 1:
        body = table[1].split('</table>', 1)[0]
        for cells in re.findall(r'<tr class="table__row[^>]*>(.*?)</tr>', body, re.S):
            cols = [_lta_text(c) for c in re.findall(r'<td[^>]*>(.*?)</td>', cells, re.S)]
            if len(cols) == 6:
                stats["tournaments"].append({"location": cols[0], "tournament": cols[1], "category": cols[2],
                                             "date": cols[3], "round": cols[4], "points": cols[5]})
        stats["tournaments"].sort(key=lambda t: t["date"][6:] + t["date"][3:5] + t["date"][:2], reverse=True)
    return stats


def parse_fip_stats(bio):
    """Structured padelfip.com data saved on a bio, or {}."""
    try:
        stats = json.loads((bio or {}).get('fip_stats') or '{}')
        return stats if isinstance(stats, dict) else {}
    except (TypeError, ValueError):
        return {}


def fip_talking_points(stats, name="", padel=None, split=False):
    """
    Commentator-ready sentences from padelfip.com data. With Padel API data
    present (`padel`), lines it already covers (ranking, partner, age, side) are left out.
    """
    if not stats:
        return ([], []) if split else []
    padel = padel or {}
    points, background = [], []
    first = (name or stats.get("name") or "").split(" ")[0] or "They"
    if stats.get("rank") and not padel.get("ranking"):
        line = f"Ranked {stats['rank']} in the {stats.get('ranking') or 'FIP ranking'}"
        if stats.get("points"):
            line += f" with {stats['points']} points"
        points.append(line + (f" (as of {stats['ranking_date']})." if stats.get("ranking_date") else "."))

    season, career = stats.get("season") or {}, stats.get("career") or {}
    if season.get("wl") and sum(season["wl"]):
        line = f"{_wl(season['wl'])} on the FIP tour in {season.get('year') or 'this season'}"
        if season.get("titles") and season["titles"] not in ("0", "-"):
            line += f" with {season['titles']} title{'s' if season['titles'] != '1' else ''}"
        points.append(line + ".")
    if career.get("wl") and sum(career["wl"]) >= 5:
        line = f"FIP career record {_wl(career['wl'])}"
        if career.get("titles") and career["titles"] not in ("0", "-"):
            line += f", {career['titles']} title{'s' if career['titles'] != '1' else ''}"
        if career.get("best_rank"):
            line += f", career-high ranking {career['best_rank']}"
        points.append(line + ".")
    elif career.get("best_rank") and not stats.get("rank") and not padel.get("ranking"):
        points.append(f"Career-high FIP ranking of {career['best_rank']}.")

    tournaments = stats.get("tournaments") or []
    best = next((t for t in tournaments if t["round"] == "Winner"), None)
    if best:
        points.append(f"Most recent FIP win: {_fip_title(best['tournament'])} ({_fip_title(best['category'])}), {best['date']}.")
    elif tournaments:
        last = tournaments[0]
        points.append(f"Latest FIP result: {last['round']} at {_fip_title(last['tournament'])}, {last['date']}.")

    partner = stats.get("partner") or {}
    if partner.get("name") and not (padel.get("partner") or {}).get("name"):
        background.append(f"Regular FIP partner: {partner['name']}" +
                          (f" ({partner['country']})." if partner.get("country") else "."))
    if not padel:
        who = []
        if stats.get("age"):
            who.append(f"{stats['age']} years old")
        if stats.get("birthplace"):
            who.append(f"born in {stats['birthplace']}")
        if stats.get("height"):
            who.append(f"{stats['height']} tall")
        if who:
            background.append(f"{first} is " + ", ".join(who) + ".")
        if stats.get("position"):
            background.append(f"Plays on the {stats['position'].lower()} side.")
    if stats.get("coaches"):
        background.append("Coached by " + " and ".join(stats["coaches"]) + ".")
    return (points, background) if split else points + background


def _fip_bio_update(bio, url, stats):
    """Bio columns after adding padelfip.com data: only empty born / plays are filled."""
    fields = {c: bio.get(c) or '' for c in manager.PLAYER_BIO_FIELDS}
    born = ", ".join(x for x in (stats.get("dob"), stats.get("birthplace")) if x)
    plays = f"{stats['position']} side" if stats.get("position") else ""
    fields["born"] = fields["born"] or born
    fields["plays"] = fields["plays"] or plays
    fields["fip_url"], fields["fip_stats"] = url, json.dumps(stats, ensure_ascii=False)
    return fields


def run_fip_import(force=False):
    """
    Background job: match every known player to their padelfip.com profile.
    Saved FIP links are refreshed directly; others are searched by name.
    """
    status = fip_import_status
    try:
        players = collect_known_players()
        bios = manager.get_all_player_bios(include_aliases=False)
        cutoff = (datetime.now() - timedelta(hours=PADEL_API_REFRESH_HOURS)).strftime("%Y-%m-%d %H:%M")
        todo, fresh = [], 0
        for key, info in players.items():
            bio = bios.get(key) or {}
            if not force and (parse_fip_stats(bio).get("scraped") or "") > cutoff:
                fresh += 1
            elif bio.get('fip_url') or padel_search_name(key, bio, info["name"]):
                todo.append((key, info))
        session = fip_session()
        status.update(total=len(todo), message=f"Searching padelfip.com for {len(todo)} player(s)…")
        done = [0]

        def fetch(item):
            key, info = item
            bio = bios.get(key) or {}
            try:
                url = bio.get('fip_url') or fip_find_player(
                    session, padel_search_name(key, bio, info["name"]), bio.get('country') or info["country"])
                stats = fip_player_details(session, url) if url else None
                return key, (url, stats) if stats and stats.get("name") else None
            except Exception as e:
                print(f"FIP import: failed for {key}: {e}")
                return key, None
            finally:
                done[0] += 1
                status.update(done=done[0], message=f"Checked {done[0]}/{len(todo)} players on padelfip.com…")

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(FIP_IMPORT_WORKERS) as pool:
            results = list(pool.map(fetch, todo))
        saved = 0
        for key, found in results:
            if found and manager.save_player_bio(key, _fip_bio_update(manager.get_player_bio(key) or {}, *found)):
                saved += 1
        status["message"] = (f"FIP import finished: {saved} player(s) updated from padelfip.com, "
                             f"{len(todo) - saved} not found, {fresh} already up to date.")
    except Exception as e:
        status["error"] = f"FIP import failed: {e}"
    finally:
        status["running"] = False


@app.route('/api/v1/fip_import', methods=['GET', 'POST'])
def api_fip_import():
    """POST: start matching every known player to padelfip.com ({force: 1} refetches all). GET: progress."""
    if request.method == 'POST':
        if manager is None:
            return jsonify({"error": "Cache manager not initialized."}), 503
        if fip_import_status["running"]:
            return jsonify({"error": "A FIP import is already running.", **fip_import_status}), 409
        force = (request.form.get('force') or (request.get_json(silent=True) or {}).get('force')) in ('1', 1, True)
        fip_import_status.update(running=True, done=0, total=0, error="", message="Starting FIP import…")
        Thread(target=run_fip_import, args=(force,), daemon=True).start()
    return jsonify(fip_import_status)


# ====================================================================
# LTA order of play: pre-stage every court's matches from the LTA
# tournament "Matches" pages, linked to TennisTicker matches once live
# ====================================================================
LTA_SCHEDULE_REFRESH_MIN = 5
# {"tournament_id", "url", "fetched_at", "error", "matches": [...]} - persisted in app_settings
lta_schedule = {"tournament_id": "", "url": "", "fetched_at": 0, "error": "", "matches": []}
# LTA court name -> TennisTicker court name: "learned" from linked matches, "manual" from /config
lta_court_map = {"learned": {}, "manual": {}}
lta_schedule_lock = Lock()
# TennisTicker court -> the name screens show ("LTA-IC-5" -> "Court 5"), set on /config;
# courts without one get court_display_name()'s automatic name
court_names = {}


def court_display_name(court):
    """Friendly court name for screens: the name set on /config, else auto_court_name()."""
    court = str(court or "").strip()
    return court_names.get(court) or auto_court_name(court)


def auto_court_name(court):
    """The LTA court mapped to this court without the venue ("Loughborough University - Court 5"
    -> "Court 5"), else the feed name."""
    court = str(court or "").strip()
    if not court:
        return ""
    for source in ("manual", "learned"):
        for lta_court, tt_court in lta_court_map[source].items():
            if str(tt_court).strip() == court and str(lta_court).strip():
                return str(lta_court).strip().split(" - ")[-1].strip() or court
    return court


def load_lta_schedule(mgr):
    """Restore the saved schedule and court map (called with the other persisted settings)."""
    for key, target in (("lta_schedule", lta_schedule), ("lta_court_map", lta_court_map), ("lta_staged", lta_staged),
                        ("lta_stage_prefs", lta_stage_prefs), ("court_names", court_names)):
        raw = mgr.get_setting(key)
        if raw:
            try:
                target.update(json.loads(raw))
            except ValueError:
                print(f"Ignoring unreadable setting {key}")
    if lta_schedule.get("tournament_name"):
        lta_schedule["tournament_name"] = _lta_tournament_name(lta_schedule["tournament_name"])
        if lta_schedule["tournament_name"].lower() == "matches":
            lta_schedule["tournament_name"] = ""


def save_lta_schedule():
    lta_version[0] += 1   # invalidates the cached staged rows
    if manager:
        manager.save_setting("lta_schedule", json.dumps(lta_schedule))
        manager.save_setting("lta_court_map", json.dumps(lta_court_map))
        manager.save_setting("lta_staged", json.dumps(lta_staged))
        manager.save_setting("lta_stage_prefs", json.dumps(lta_stage_prefs))


def _split_seed(text):
    m = re.match(r'^(.*?)\s*\[([^\]]+)\]$', text)
    return (m.group(1).strip(), m.group(2)) if m else (text.strip(), "")


def _parse_lta_match(block, date, time_label, index):
    titles = [_lta_text(x) for x in re.findall(r'match__header-title-item">(.*?)</li>', block, re.S)]
    draw = re.search(r'draw\.aspx\?id=[^&"]+&amp;draw=(\d+)', block)
    aside = re.search(r'match__header-aside-block[^"]*"\s+title="([^"]*)"', block)
    footer = re.search(r'match__footer-list-item">.*?nav-link__value">([^<]*)<', block, re.S)
    place = _lta_text(footer.group(1)) if footer else ""
    lta_court = place if " - " in place else ""
    duration = ""
    if aside:
        dm = re.search(r'Duration:\s*([^|]+)', aside.group(1))
        duration = dm.group(1).strip() if dm else ""

    body = block.split('match__row-wrapper', 1)[-1].split('match__result', 1)[0]
    sides, winner = [], 0
    # Row divs are exactly class="match__row " or "match__row has-won" (not match__row-title…)
    parts = re.split(r'<div class="match__row( has-won)?\s*">', body)
    for n, (won_flag, row) in enumerate(zip(parts[1::2], parts[2::2]), start=1):
        if n > 2:
            break
        if won_flag:
            winner = n
        players = []
        for pid, name in re.findall(r'player=(\d+)"[^>]*><span class="nav-link__value">([^<]+)</span>', row):
            name, seed = _split_seed(_lta_text(name))
            players.append({"id": pid, "name": name, "seed": seed})
        sides.append(players)
    while len(sides) < 2:
        sides.append([])

    result = block.split('match__result', 1)[-1].split('match__footer', 1)[0]
    sets = []
    for cells in re.findall(r'<ul class="points">(.*?)</ul>', result, re.S):
        nums = [int(x) for x in re.findall(r'points__cell[^"]*">\s*(\d+)', cells)]
        if len(nums) == 2:
            sets.append(nums)

    status = "COMPLETED" if winner else "LIVE" if sets else ("UPCOMING" if time_label else "UNSCHEDULED")
    ids = ["-".join(p["id"] for p in side) or "tbc" for side in sides]
    return {
        "key": f"{date}-{draw.group(1) if draw else 'x'}-{ids[0]}-{ids[1]}" + (f"-{index}" if "tbc" in ids else ""),
        "date": f"{date[:4]}-{date[4:6]}-{date[6:]}",
        "time": time_label,
        "event": titles[0] if titles else "",
        "round": " · ".join(titles[1:]),
        "lta_court": lta_court,
        "venue": place.split(" - ")[0] if place else "",
        "sides": sides,
        "winner": winner,
        "sets": sets,
        "duration": duration,
        "status": status,
        "tt_matchid": "",
    }


def lta_matches_in_day(session, tournament_id, date):
    """Every match on one day of the LTA order of play."""
    html = session.get(f"{LTA_BASE}/tournament/{tournament_id}/Matches/MatchesInDay", params={"date": date},
                       headers={"X-Requested-With": "XMLHttpRequest"}, timeout=30).text
    matches, time_label, index = [], "", 0
    for chunk in re.split(r'(<h5 class="sticky is-sticky match-group__header">.*?</h5>)', html, flags=re.S):
        if 'match-group__header' in chunk and chunk.startswith('<h5'):
            label = _lta_text(chunk)
            time_label = label if re.match(r'^\d{1,2}:\d{2}$', label) else ""
            continue
        for block in chunk.split('<div class="match match--list">')[1:]:
            index += 1
            matches.append(_parse_lta_match(block, date, time_label, index))
    return matches


def refresh_lta_schedule(source=None):
    """Re-pull the whole LTA order of play. Keeps TennisTicker links already made. Returns (ok, message)."""
    with lta_schedule_lock:
        if source:
            found = LTA_TOURNAMENT_RE.search(source)
            if not found:
                return False, f"Paste an LTA tournament link, e.g. {LTA_BASE}/tournament/<id>/Matches"
            if found.group(1).lower() != lta_schedule.get("tournament_id"):
                lta_schedule.update(matches=[], fetched_at=0)
                lta_court_map["learned"] = {}
            lta_schedule.update(tournament_id=found.group(1).lower(), url=source.strip())
        tid = lta_schedule.get("tournament_id")
        if not tid:
            return False, "No LTA tournament set."
        try:
            session = lta_session()
            page = session.get(f"{LTA_BASE}/tournament/{tid}/Matches", timeout=30).text
            days = sorted(set(re.findall(r'MatchesInDay\?date=(\d{8})', page)))
            title = re.search(r'<title>(.*?)</title>', page, re.S)
            tournament_name = _lta_tournament_name(_lta_text(title.group(1))) if title else ""
            matches = []
            for day in days:
                matches.extend(lta_matches_in_day(session, tid, day))
        except Exception as e:
            lta_schedule["error"] = f"LTA schedule refresh failed: {e}"
            save_lta_schedule()
            return False, lta_schedule["error"]

        links = {m["key"]: m.get("tt_matchid") for m in lta_schedule.get("matches", []) if m.get("tt_matchid")}
        for m in matches:
            m["tt_matchid"] = links.get(m["key"], "")
        lta_schedule.update(matches=matches, fetched_at=int(time.time()), error="", days=days,
                            tournament_name=tournament_name)
        save_lta_schedule()
    link_lta_schedule()
    notify_schedule_changed()
    return True, f"Loaded {len(matches)} LTA matches across {len(days)} day(s)."


def lta_schedule_tick():
    """Periodic background refresh (from the scraper loop's scheduler)."""
    if lta_schedule.get("tournament_id"):
        Thread(target=refresh_lta_schedule, daemon=True).start()
        if (lta_draws.get("tournament_id") != lta_schedule["tournament_id"]
                or time.time() - (lta_draws.get("fetched_at") or 0) >= LTA_DRAWS_REFRESH_SECONDS):
            Thread(target=refresh_lta_draws, daemon=True).start()


# --------------------------------------------------------------------
# LTA draws: knockout brackets and round-robin groups for the draw page
# --------------------------------------------------------------------
LTA_DRAWS_REFRESH_SECONDS = 10 * 60
lta_draws = {"tournament_id": "", "fetched_at": 0, "error": "", "draws": []}
_lta_draws_lock = Lock()


def load_lta_draws(mgr):
    try:
        saved = json.loads(mgr.get_setting("lta_draws") or "{}")
        if isinstance(saved, dict) and isinstance(saved.get("draws"), list):
            lta_draws.update(saved)
    except (ValueError, TypeError):
        pass


def _lta_side_players(row_html):
    players = []
    for pid, name in re.findall(r'player=(\d+)"[^>]*><span class="nav-link__value">([^<]+)</span>', row_html):
        name, seed = _split_seed(_lta_text(name))
        players.append({"id": pid, "name": name, "seed": seed})
    if not players and re.search(r'>\s*Bye\s*<', row_html):
        players.append({"id": "", "name": "Bye", "seed": ""})
    return players


def _lta_result_sets(block):
    result = block.split('match__result', 1)[-1] if 'match__result' in block else ""
    sets = []
    for cells in re.findall(r'<ul class="points">(.*?)</ul>', result, re.S):
        nums = [int(x) for x in re.findall(r'points__cell[^"]*">\s*(\d+)', cells)]
        if len(nums) == 2:
            sets.append(nums)
    return sets


def parse_lta_bracket(html):
    """Knockout draw -> [{"name": round name, "matches": [{"sides", "winner", "sets", "note"}]}]."""
    names = [_lta_text(x) for x in re.findall(r'js-subheading">(.*?)</div>', html, re.S)]
    rounds = []
    for n, slide in enumerate(re.split(r'<swiper-slide[^>]*>', html)[1:]):
        slide = slide.split('</swiper-slide>')[0]
        matches = []
        for block in re.split(r'<div class="match">', slide)[1:]:
            body = block.split('match__row-wrapper', 1)[-1].split('match__result', 1)[0]
            parts = re.split(r'<div class="match__row( has-won)?\s*">', body)
            sides, winner = [], 0
            for i, (won, row) in enumerate(zip(parts[1::2], parts[2::2]), start=1):
                if i > 2:
                    break
                if won:
                    winner = i
                sides.append(_lta_side_players(row))
            while len(sides) < 2:
                sides.append([])
            # LTA shows "Bye" in slots not filled yet (e.g. waiting for the groups); a real bye has a player opposite
            if all(len(s) == 1 and s[0]["name"] == "Bye" for s in sides):
                sides = [[], []]
            note = ""
            nm = re.search(r'match__message[^>]*>([^<]+)<', block)
            if nm:
                note = _lta_text(nm.group(1))
            matches.append({"sides": sides, "winner": winner, "sets": _lta_result_sets(block), "note": note})
        rounds.append({"name": names[n] if n < len(names) else f"Round {n + 1}", "matches": matches})
    return rounds


def parse_lta_standings(html):
    """Round-robin standings table -> [{"pos", "id", "name", "played", "won", "lost", "points", "sets", "games", "form"}]."""
    body = html.split('<tbody', 1)[-1]
    rows = []
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', body, re.S):
        pos = re.search(r'standing-status">\s*([^<]*)<', tr)
        player = re.search(r'Player/(\d+)"[^>]*><span class="nav-link__value">([^<]+)</span>', tr)
        if not player:
            continue
        cells = [_lta_text(c) for c in re.findall(r'<td class="cell-points[^"]*">(.*?)</td>', tr, re.S)]
        cells += [""] * (10 - len(cells))
        name, seed = _split_seed(_lta_text(player.group(2)))
        rows.append({
            "pos": _lta_text(pos.group(1)) if pos else "", "id": player.group(1), "name": name, "seed": seed,
            "played": cells[0], "won": cells[1], "drawn": cells[2], "lost": cells[3], "points": cells[4],
            "matches": cells[5], "sets": cells[6], "sets_pct": cells[7], "games": cells[8], "games_pct": cells[9],
            "form": re.findall(r'match__status"[^>]*>\s*([WLD])\s*<', tr),
        })
    return rows


def lta_draw_list(session, tournament_id):
    """[{"draw", "name", "size", "type", "stage"}] from the tournament's draws page."""
    html = session.get(f"{LTA_BASE}/sport/draws.aspx", params={"id": tournament_id}, timeout=30).text
    out = []
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', html, re.S):
        link = re.search(r'draw\.aspx\?id=[^&"]+&(?:amp;)?draw=(\d+)"[^>]*>(.*?)</a>', tr, re.S)
        if not link:
            continue
        cells = [_lta_text(c) for c in re.findall(r'<td[^>]*>(.*?)</td>', tr, re.S)]
        cells = [c for c in cells if c]
        kind = next((c for c in cells if c.lower() in ("elimination", "round robin", "feed in", "compass draw",
                                                      "playoff", "qualifying")), "")
        size = next((c for c in cells if c.isdigit()), "")
        stage = next((c for c in cells if c.lower() in ("main draw", "qualifying", "consolation", "playoff")), "")
        out.append({"draw": link.group(1), "name": _lta_text(link.group(2)), "size": size,
                    "type": "round_robin" if kind.lower() == "round robin" else "elimination", "stage": stage})
    return out


def refresh_lta_draws():
    """Fetch every draw of the loaded LTA tournament (brackets and group standings)."""
    tid = lta_schedule.get("tournament_id")
    if not tid or not _lta_draws_lock.acquire(blocking=False):
        return
    try:
        session = lta_session()
        draws = []
        for d in lta_draw_list(session, tid):
            base = f"{LTA_BASE}/tournament/{tid}/Draw/{d['draw']}"
            hdr = {"X-Requested-With": "XMLHttpRequest"}
            try:
                if d["type"] == "round_robin":
                    d["standings"] = parse_lta_standings(session.get(f"{base}/GetStandings", headers=hdr, timeout=30).text)
                else:
                    d["rounds"] = parse_lta_bracket(
                        session.get(f"{base}/GetDrawContent", params={"tabindex": 1}, headers=hdr, timeout=30).text)
            except requests.RequestException as e:
                d["error"] = str(e)[:200]
            draws.append(d)
        lta_draws.update(tournament_id=tid, fetched_at=int(time.time()), error="", draws=draws)
        if manager:
            manager.save_setting("lta_draws", json.dumps(lta_draws))
        print(f"LTA draws: {len(draws)} draw(s) refreshed for {lta_schedule.get('tournament_name') or tid}")
    except Exception as e:
        lta_draws.update(error=str(e)[:200])
        print(f"LTA draws refresh failed: {e}")
    finally:
        _lta_draws_lock.release()


def _draw_event(name):
    """'Mens Singles - Group A' -> 'Mens Singles'."""
    return name.split(" - ")[0].strip()


def lta_draws_view():
    """Draws grouped by event, with live matches marked from the current scores."""
    live = {}
    if manager is not None:
        entries = {e["key"]: e for e in lta_schedule.get("matches", [])}
        for m in manager.get_latest_data(all_tournaments=True):
            key = m.get("lta_key")
            if key in entries and classify_match_status(m) == "LIVE":
                e = entries[key]
                ids = frozenset(p["id"] for side in e["sides"] for p in side if p.get("id"))
                live[ids] = {"court": m.get("court") or "", "score": match_score_line(m),
                             "points": [m.get("game1") or "", m.get("game2") or ""]}
    events = {}
    for d in lta_draws.get("draws", []):
        d = json.loads(json.dumps(d))
        for rnd in d.get("rounds") or []:
            for mt in rnd["matches"]:
                ids = frozenset(p["id"] for side in mt["sides"] for p in side if p.get("id"))
                if ids and ids in live and not mt["winner"]:
                    mt["live"] = live[ids]
        if d["type"] == "round_robin":
            group_ids = {r["id"] for r in d.get("standings") or []}
            d["live"] = [v for ids, v in live.items() if ids and ids <= group_ids]
            # The group's matches from the order of play (results and what's still to play)
            d["matches"] = [{
                "p1": _lta_side_name(e["sides"][0]), "p2": _lta_side_name(e["sides"][1]), "winner": e.get("winner") or 0,
                "sets": e.get("sets") or [], "status": e["status"], "date": e["date"], "time": e["time"],
                "round": e["round"], "court": lta_display_court(e["lta_court"]) if e.get("lta_court") else "",
            } for e in lta_schedule.get("matches", []) if e.get("event") == d["name"]]
            d["matches"].sort(key=lambda x: (x["date"], x["time"] or "99:99"))
        events.setdefault(_draw_event(d["name"]), []).append(d)
    return [{"event": k, "draws": sorted(v, key=lambda d: (d["type"] != "round_robin", d["name"]))}
            for k, v in events.items()]


def _feed_name_key(name):
    """('SURNAME', 'I') from feed names: 'BYRNE J', 'Freya CHRISTIE', 'HARDIE, Ariana'."""
    name = re.sub(r'\s+', ' ', name).strip()
    if "," in name:
        surname, first = [x.strip() for x in name.split(",", 1)]
        return surname.upper(), first[:1].upper()
    parts = name.split(" ")
    if len(parts) > 1 and len(parts[-1]) == 1:
        return " ".join(parts[:-1]).upper(), parts[-1].upper()
    caps = [p for p in parts if p.isupper() and len(p) > 1]
    rest = [p for p in parts if p not in caps]
    if caps and rest:
        return " ".join(caps).upper(), rest[0][:1].upper()
    return " ".join(parts[1:]).upper(), parts[0][:1].upper()


def _lta_name_keys(name):
    """Every ('SURNAME', 'I') an LTA name could appear as: 'Patricia Gisbert Gimeno' -> GIMENO / GISBERT GIMENO."""
    parts = name.split()
    if len(parts) < 2:
        return {(name.upper(), "")}
    initial = parts[0][:1].upper()
    return {(" ".join(parts[i:]).upper(), initial) for i in range(1, len(parts))}


NAME_MATCH_THRESHOLD = 0.8   # surname similarity needed when the spellings differ


@functools.lru_cache(maxsize=50000)
def _player_similarity(feed_name, lta_name):
    """
    0..1: how well a feed name ("MCCARDLE P", "DELAWARE L") matches an LTA name
    ("Paul Mcardle", "Liam De La Mare"). First initials must agree; surnames are
    compared ignoring case, spaces and punctuation, allowing small spelling differences.
    """
    surname, initial = _feed_name_key(feed_name)
    flat = lambda s: re.sub(r"[^A-Z]", "", s.upper())
    fs = flat(surname)
    if not fs:
        return 0.0
    best = 0.0
    for lta_surname, lta_initial in _lta_name_keys(lta_name):
        if initial and lta_initial and initial != lta_initial:
            continue
        ls = flat(lta_surname)
        if not ls:
            continue
        if fs == ls:
            return 1.0
        best = max(best, difflib.SequenceMatcher(None, fs, ls).ratio())
    return best


def _side_score(feed_side, lta_side):
    """Lowest player similarity for the best pairing of the two sides (0 if they can't match)."""
    if not feed_side or len(feed_side) != len(lta_side):
        return 0.0
    names = [p["name"] for p in lta_side]
    best = 0.0
    for order in itertools.permutations(range(len(names))):
        score = min(_player_similarity(fp["name"], names[i]) for fp, i in zip(feed_side, order))
        best = max(best, score)
        if best == 1.0:
            break
    return best


def _sides_match(feed_side, lta_side):
    return _side_score(feed_side, lta_side) >= NAME_MATCH_THRESHOLD


def lta_match_score(fm, entry):
    """(orientation, score): orientation 1 = same side order, 2 = swapped, 0 = different players."""
    s1 = side_player_entries(fm.get("player1_full") or fm.get("player1"))
    s2 = side_player_entries(fm.get("player2_full") or fm.get("player2"))
    same = min(_side_score(s1, entry["sides"][0]), _side_score(s2, entry["sides"][1]))
    swapped = min(_side_score(s1, entry["sides"][1]), _side_score(s2, entry["sides"][0]))
    if max(same, swapped) < NAME_MATCH_THRESHOLD:
        return 0, 0.0
    return (1, same) if same >= swapped else (2, swapped)


def lta_orientation(fm, entry):
    """1 if the feed's side 1 is the LTA entry's side 1, 2 if the sides are swapped, 0 if the players differ."""
    return lta_match_score(fm, entry)[0]


def _pair_side(feed_side, lta_side):
    """Pair each feed player with the LTA player they are (best overall pairing)."""
    names = [p["name"] for p in lta_side]
    best, best_order = -1.0, None
    for order in itertools.permutations(range(len(names))):
        score = min((_player_similarity(fp["name"], names[i]) for fp, i in zip(feed_side, order)), default=0)
        if score > best:
            best, best_order = score, order
    return [(fp, lta_side[i]) for fp, i in zip(feed_side, best_order or [])]


def _lta_feed_style(feed_player, lta_player):
    """A player in the feed's "SURNAME I (CTRY)" form, spelt as LTA has it."""
    if _player_similarity(feed_player["name"], lta_player["name"]) == 1.0:
        name = feed_player["name"]   # same name: keep the feed's form so player keys don't change
    else:
        first, _, surname = lta_player["name"].partition(" ")
        name = f"{(surname or first).upper()} {first[:1].upper()}".strip()
    return name, (f"{name} ({feed_player['country']})" if feed_player.get("country") else name)


def apply_lta_preference(rows):
    """
    For TennisTicker matches linked to the LTA order of play, LTA's data wins:
    player names (LTA spelling, kept in the feed's format), event and round,
    tournament name, and - once LTA has recorded it - the final result. Live
    point-by-point scores still come from TennisTicker.
    """
    entries = {e["tt_matchid"]: e for e in lta_schedule.get("matches", []) if e.get("tt_matchid")}
    if not entries:
        return rows
    out = []
    for m in rows:
        e = entries.get(str(m.get("matchid") or ""))
        if not e or m.get("staged"):
            out.append(m)
            continue
        orientation, _score = lta_match_score(m, e)
        if not orientation:
            out.append(m)
            continue
        lta_sides = e["sides"] if orientation == 1 else [e["sides"][1], e["sides"][0]]
        n = dict(m)
        for idx in (1, 2):
            feed_side = side_player_entries(m.get(f"player{idx}_full") or m.get(f"player{idx}"))
            lta_side = lta_sides[idx - 1]
            if feed_side and len(feed_side) == len(lta_side):
                styled = [_lta_feed_style(fp, lp) for fp, lp in _pair_side(feed_side, lta_side)]
            else:
                styled = [_lta_feed_style({"name": "", "country": ""}, lp) for lp in lta_side]
            if not styled:
                continue
            raw = " / ".join(s[1] for s in styled)
            n[f"player{idx}"] = raw
            n[f"player{idx}_full"] = raw
            n[f"player{idx}_surname"] = " / ".join(_feed_name_key(s[0])[0] for s in styled)
        n["tt_matchname"] = m.get("matchname")
        n["matchname"] = " · ".join(x for x in (e["event"], e["round"]) if x) or m.get("matchname")
        if lta_schedule.get("tournament_name"):
            n["tname"] = lta_schedule["tournament_name"]
        n["lta_key"] = e["key"]
        n["lta_court"] = e["lta_court"]
        # LTA's recorded result is the official one
        if e["status"] == "COMPLETED" and e.get("winner") and e.get("sets"):
            for i in range(1, MAX_SETS + 1):
                for k in (f"set{i}_p1", f"set{i}_p2", f"set{i}_tb"):
                    n.pop(k, None)
            for i, (a, b) in enumerate(e["sets"][:MAX_SETS], start=1):
                n[f"set{i}_p1"], n[f"set{i}_p2"] = (a, b) if orientation == 1 else (b, a)
                n[f"set{i}_tb"] = ""
            n["sets_played_count"] = len(e["sets"])
            winner_side = e["winner"] if orientation == 1 else 3 - e["winner"]
            n["winner"] = str(winner_side)
            n["winner_name"] = n[f"player{winner_side}"]
            n["matchstatus"] = "(completed)"
            n["is_plan"] = 0
            n["game1"], n["game2"] = "", ""
            n["lta_result"] = True
        out.append(n)
    return out


def lta_sets_agree(fm, e):
    """True when a feed match has exactly LTA's recorded set scores (either way round)."""
    if not e.get("sets"):
        return False
    feed = []
    for i in range(1, MAX_SETS + 1):
        a, b = str(fm.get(f"set{i}_p1") or "").strip(), str(fm.get(f"set{i}_p2") or "").strip()
        if not a.isdigit() or not b.isdigit():
            break
        feed.append([int(a), int(b)])
    return feed == e["sets"] or feed == [[b, a] for a, b in e["sets"]]


def link_lta_schedule():
    """
    Attach TennisTicker match ids to LTA schedule entries: live matches (any day's
    unfinished entry, today first) and today's finished matches. Names may be spelt
    slightly differently between the two systems; the closest match is used.
    """
    if manager is None or not lta_schedule.get("matches"):
        return
    changed = False
    today = datetime.now().strftime("%Y-%m-%d")
    with lta_schedule_lock:
        for m in lta_schedule["matches"]:
            if str(m.get("tt_matchid") or "").startswith(STAGED_PREFIX):
                m["tt_matchid"] = ""     # only real TennisTicker ids are links
                changed = True
        linked = {m["tt_matchid"] for m in lta_schedule["matches"] if m.get("tt_matchid")}
        for fm in manager.get_latest_data():
            mid = str(fm.get("matchid") or "")
            tt_court = str(fm.get("court") or "").strip()
            status = classify_match_status(fm)
            if not mid or mid in linked or fm.get("staged") or status not in ("LIVE", "COMPLETED"):
                continue
            candidates = []
            for e in lta_schedule["matches"]:
                if e.get("tt_matchid"):
                    continue
                # Live: an unfinished entry (any day, today preferred). Finished: today's entry.
                if status == "LIVE" and e["status"] == "COMPLETED" and e["date"] != today:
                    continue
                if status == "COMPLETED" and e["date"] != today and not (
                        e["status"] == "COMPLETED" and lta_sets_agree(fm, e)):
                    continue   # an earlier day's result links only when the set scores agree too
                orientation, score = lta_match_score(fm, e)
                if orientation:
                    candidates.append((score, e))
            if not candidates:
                continue
            # Closest names first, then today's entry, then the earliest scheduled
            score, entry = sorted(candidates, key=lambda c: (-c[0], c[1]["date"] != today, c[1]["date"],
                                                             c[1]["time"] or "99:99"))[0]
            entry["tt_matchid"] = mid
            linked.add(mid)
            changed = True
            # A scorer working on the staged match carries on with the TennisTicker match
            staged_id = STAGED_PREFIX + entry["key"]
            state = manager.manual_scores.get(staged_id)
            if state is not None and mid not in manager.manual_scores:
                manager.save_manual_score(mid, state, active=True)
                manager.save_manual_score(staged_id, state, active=False)
                print(f"Manual scoring moved from {staged_id} to TennisTicker match {mid}")
            if entry["lta_court"] and tt_court:
                lta_court_map["learned"][entry["lta_court"]] = tt_court
            note = "" if score == 1.0 else f" (names matched {round(score * 100)}%)"
            print(f"LTA schedule: linked TennisTicker match {mid} ({status.lower()}) to {entry['event']} "
                  f"on {entry['lta_court'] or 'unknown court'}{note}")
        if changed:
            save_lta_schedule()
    if changed:
        notify_schedule_changed()


def lta_display_court(lta_court):
    return (lta_court_map["manual"].get(lta_court) or lta_court_map["learned"].get(lta_court) or lta_court)


def _lta_side_name(side):
    return " / ".join(p["name"] for p in side) or "TBC"


# --------------------------------------------------------------------
# Staging: an LTA match pushed onto a court as an upcoming match row
# --------------------------------------------------------------------
STAGED_PREFIX = "lta-"
# {lta_key: {"court": tt_court, "time": "HH:MM"}} - persisted with the schedule
lta_staged = {}
# Auto-staging: every match on today's order of play with a court is staged unless the
# operator unstaged it ("skipped"), so scorers can pick any of them on /score.
lta_stage_prefs = {"auto": True, "skipped": []}
lta_version = [0]          # bumped whenever schedule / staging data changes
_staged_cache = {"key": None, "value": ([], set())}


def effective_staged():
    """{lta_key: {"court", "time", "auto"}}: explicitly staged matches plus today's auto-staged ones."""
    out = {}
    if lta_stage_prefs.get("auto", True):
        today = datetime.now().strftime("%Y-%m-%d")
        skipped = set(lta_stage_prefs.get("skipped") or [])
        for e in lta_schedule.get("matches", []):
            if (e["date"] == today and e["lta_court"] and e["status"] != "COMPLETED" and e["key"] not in skipped
                    and all(e["sides"][i] for i in (0, 1))):
                out[e["key"]] = {"court": "", "time": "", "auto": True}
    for key, stage in lta_staged.items():
        out[key] = dict(stage, auto=False)
    # A staged match a scorer has worked on stays in the data until they hand it back
    if manager:
        for mid in manager.manual_scores:
            if mid.startswith(STAGED_PREFIX) and mid[len(STAGED_PREFIX):] not in out:
                out[mid[len(STAGED_PREFIX):]] = {"court": "", "time": "", "auto": True, "scored": True}
    return out


def _lta_feed_side(side):
    """LTA players as a feed-style side string the rest of the app already parses."""
    return " / ".join(p["name"] for p in side) or "TBC"


COUNTRY_CODES = {
    "great britain": "GBR", "united kingdom": "GBR", "england": "GBR", "scotland": "GBR", "wales": "GBR",
    "ireland": "IRL", "spain": "ESP", "france": "FRA", "germany": "GER", "italy": "ITA", "netherlands": "NED",
    "portugal": "POR", "sweden": "SWE", "belgium": "BEL", "switzerland": "SUI", "united states": "USA",
    "australia": "AUS", "argentina": "ARG", "brazil": "BRA", "denmark": "DEN", "norway": "NOR", "finland": "FIN",
}


def _staged_side(side, bios):
    """
    (full names, feed-style country code, feed-style full name) for an LTA side, using saved
    bios where we have them. The feed-style full name carries each player's country like the
    TennisTicker feed ("Paul Jubb (GBR) / Sam Morgan (ESP)"): graphics take flags from it.
    """
    names, fulls, countries = [], [], set()
    for p in side:
        first, _, surname = p["name"].partition(" ")
        bio = {}
        for key in lta_candidate_keys({"first": first, "surname": surname or first}):
            if key in bios:
                bio = bios[key]
                break
        name = bio.get("display_name") or p["name"]
        country = str(bio.get("country") or "").strip()
        code = COUNTRY_CODES.get(country.lower(), country.upper() if len(country) == 3 else "")
        names.append(name)
        fulls.append(f"{name} ({code})" if code else name)
        countries.add(code)
    code = countries.pop() if len(countries) == 1 else ""
    return " / ".join(names) or "TBC", code, " / ".join(fulls) or "TBC"


def lta_sport():
    """'padel' or 'tennis' for the loaded LTA tournament (from its name)."""
    return "padel" if "padel" in (lta_schedule.get("tournament_name") or "").lower() else "tennis"


def _lta_tournament_name(title_text):
    """'Matches - LTA Padel National Championships 2026 | LTA - Tennis for Britain' -> the tournament name."""
    name = title_text.split(" | ")[0].strip()
    if " - " in name and name.split(" - ", 1)[0].strip().lower() in ("matches", "players", "draws", "events", "overview"):
        name = name.split(" - ", 1)[1].strip()
    return name


def staged_match_rows(feed_rows):
    """
    Synthetic upcoming match rows for staged LTA matches, built from our own data
    (LTA order of play + player bios). A staged match stays on air - even if
    TennisTicker also lists it as planned - until TennisTicker marks it live
    (or finishes it), or LTA records a result. Returns (rows, covered_feed_ids):
    covered ids are TennisTicker's planned duplicates of staged matches.
    """
    staged_set = effective_staged()
    if not staged_set:
        return [], set()
    # Recomputed only when the feed cache, schedule/staging, bios or the date change
    cache_key = (id(feed_rows), len(feed_rows), lta_version[0], datetime.now().strftime("%Y-%m-%d"),
                 id(manager._load_player_bios()) if manager else 0, len(manager.player_aliases) if manager else 0,
                 len(staged_set), len(manager.manual_scores) if manager else 0)
    if _staged_cache["key"] == cache_key:
        return _staged_cache["value"]
    entries = {e["key"]: e for e in lta_schedule.get("matches", [])}
    feed_by_id = {str(m.get("matchid")): m for m in feed_rows}
    today = datetime.now().strftime("%Y-%m-%d")
    bios = manager.get_all_player_bios() if manager else {}
    tname_default = lta_schedule.get("tournament_name") or next(
        (str(m.get("tname")).strip() for m in feed_rows if str(m.get("tname") or "").strip()), "")
    rows, covered = [], set()
    for key, stage in list(staged_set.items()):
        e = entries.get(key)
        scored = manager is not None and (STAGED_PREFIX + key) in manager.manual_scores
        if not e or (e["status"] == "COMPLETED" and not scored):
            continue
        # The feed's copy of this match: linked by id, or the same players today
        twins = [feed_by_id[e["tt_matchid"]]] if e.get("tt_matchid") in feed_by_id else []
        if e["date"] == today:
            twins += [fm for fm in feed_rows if not fm.get("staged") and lta_orientation(fm, e)]
        if any(classify_match_status(fm) != "UPCOMING" for fm in twins) and not scored:
            continue   # TennisTicker has it live (or finished): its live data takes over
        covered.update(str(fm.get("matchid")) for fm in twins)

        (p1, c1, f1), (p2, c2, f2) = _staged_side(e["sides"][0], bios), _staged_side(e["sides"][1], bios)
        court = stage.get("court") or lta_display_court(e["lta_court"]) or e["venue"]
        same_court_tname = next((str(fm.get("tname")).strip() for fm in feed_rows
                                 if str(fm.get("court") or "") == court and str(fm.get("tname") or "").strip()), "")
        rows.append({
            "matchid": STAGED_PREFIX + key,
            "staged": True,
            "auto_staged": bool(stage.get("auto")),
            "lta_key": key,
            "court": court,
            "schedtime": stage.get("time") or e["time"],
            "schedule_date": e["date"],
            "matchname": " ".join(x for x in (e["event"], e["round"]) if x),
            "tname": lta_schedule.get("tournament_name") or same_court_tname or tname_default,
            "sport": lta_sport(),
            "tournid": "",
            "player1": p1, "player2": p2, "player1_full": f1, "player2_full": f2,
            "player1_surname": side_surnames(p1, bios).upper(), "player2_surname": side_surnames(p2, bios).upper(),
            "player1_country": c1, "player2_country": c2,
            "matchstatus": "UPCOMING", "is_plan": 1, "winner": "", "winner_name": "",
            "sets_played_count": 0, "game1": "", "game2": "", "player2serve": 0,
            "timestamp": int(time.time()),
        })
    rows += lta_result_rows(feed_rows, bios, tname_default)
    _staged_cache.update(key=cache_key, value=(rows, covered))
    return rows, covered


def _lta_entry_time(e):
    """Epoch seconds for an LTA entry's date + scheduled time (noon if no time), for ordering results."""
    hhmm = re.search(r'(\d{1,2}):(\d{2})', e.get("time") or "")
    try:
        day = datetime.strptime(e["date"], "%Y-%m-%d")
        return int(day.replace(hour=int(hhmm.group(1)) if hhmm else 12,
                               minute=int(hhmm.group(2)) if hhmm else 0).timestamp())
    except (ValueError, KeyError):
        return 0


def lta_result_rows(feed_rows, bios, tname_default=""):
    """
    Completed rows for results LTA has recorded that TennisTicker doesn't have, so every
    finished match shows on the Completed / Results views even when the feed is down.
    They carry "lta_only" and never take a court's on-air slot. Once TennisTicker has the
    same match (linked by id, or the same players finished/live in the feed), its row - with
    LTA's official result applied - is shown instead.
    """
    feed_ids = {str(m.get("matchid")) for m in feed_rows}
    played = [fm for fm in feed_rows if not fm.get("staged") and classify_match_status(fm) in ("LIVE", "COMPLETED")]
    rows = []
    for e in lta_schedule.get("matches", []):
        if e["status"] != "COMPLETED" or not e.get("winner") or not all(e["sides"][i] for i in (0, 1)):
            continue
        if e.get("tt_matchid") in feed_ids:
            continue
        if manager is not None and (STAGED_PREFIX + e["key"]) in manager.manual_scores:
            continue   # scored here: the staged row carries our own result
        if any(lta_orientation(fm, e) for fm in played):
            continue
        (p1, c1, f1), (p2, c2, f2) = _staged_side(e["sides"][0], bios), _staged_side(e["sides"][1], bios)
        row = {
            "matchid": STAGED_PREFIX + e["key"],
            "staged": True,     # not a feed row: everything that links or counts feed matches skips it
            "lta_only": True, "lta_result": True, "lta_key": e["key"], "lta_court": e["lta_court"],
            "court": lta_display_court(e["lta_court"]) or e["venue"],
            "schedtime": e["time"], "schedule_date": e["date"], "duration": e.get("duration") or "",
            "matchname": " · ".join(x for x in (e["event"], e["round"]) if x),
            "tname": lta_schedule.get("tournament_name") or tname_default,
            "sport": lta_sport(), "tournid": "",
            "player1": p1, "player2": p2, "player1_full": f1, "player2_full": f2,
            "player1_surname": side_surnames(p1, bios).upper(), "player2_surname": side_surnames(p2, bios).upper(),
            "player1_country": c1, "player2_country": c2,
            "matchstatus": "(completed)", "is_plan": 0, "winner": str(e["winner"]),
            "winner_name": p1 if e["winner"] == 1 else p2,
            "sets_played_count": len(e["sets"]), "game1": "", "game2": "", "player2serve": 0,
            "timestamp": _lta_entry_time(e),
        }
        for i, (a, b) in enumerate(e["sets"][:MAX_SETS], start=1):
            row[f"set{i}_p1"], row[f"set{i}_p2"], row[f"set{i}_tb"] = a, b, ""
        rows.append(row)
    return rows


def staged_match_alias(matchid):
    """
    The TennisTicker match id a staged match ("lta-…") became: its linked id, or
    the feed match with the same players today. None if it's still only staged.
    """
    matchid = str(matchid or "")
    if not matchid.startswith(STAGED_PREFIX) or manager is None:
        return None
    entry = next((e for e in lta_schedule.get("matches", []) if e["key"] == matchid[len(STAGED_PREFIX):]), None)
    if not entry:
        return None
    feed = manager.get_latest_data(all_tournaments=True)
    ids = {str(m.get("matchid")) for m in feed}
    if entry.get("tt_matchid") in ids:
        return entry["tt_matchid"]
    today = datetime.now().strftime("%Y-%m-%d")
    if entry["date"] == today:
        twin = next((m for m in feed if not m.get("staged") and lta_orientation(m, entry)), None)
        if twin:
            return str(twin.get("matchid"))
    return None


def staged_ids_for(tt_matchid):
    """Staged ids ("lta-…") whose match is now this TennisTicker match."""
    return [STAGED_PREFIX + e["key"] for e in lta_schedule.get("matches", [])
            if e.get("tt_matchid") == str(tt_matchid)]


def set_lta_staged(keys, staged=True, court=None, time_label=None):
    """Stage or unstage LTA matches, then push the change to every screen."""
    entries = {e["key"] for e in lta_schedule.get("matches", [])}
    changed = 0
    for key in keys:
        if key not in entries:
            continue
        skipped = lta_stage_prefs.setdefault("skipped", [])
        if staged:
            if court is not None and court.strip().lower() in ("", "unassigned"):
                continue
            if key in skipped:
                skipped.remove(key)
            current = lta_staged.get(key, {})
            lta_staged[key] = {"court": (court if court is not None else current.get("court", "")).strip(),
                               "time": (time_label if time_label is not None else current.get("time", "")).strip()}
        else:
            lta_staged.pop(key, None)
            if key not in skipped:
                skipped.append(key)   # keeps auto-staging from putting it straight back
        changed += 1
    if changed:
        save_lta_schedule()
        notify_schedule_changed()
    return changed


def notify_schedule_changed():
    """Tell open dashboards / schedule pages to re-read the schedule, and graphics the new match list."""
    socketio.emit('schedule_updated', {"timestamp": datetime.now().strftime('%H:%M:%S')}, to='dashboard')
    if manager:
        manager.broadcast_matches([])


def schedule_rows():
    """
    Merged per-match rows: LTA order of play (linked TennisTicker matches take
    their live status and score from the feed) plus TennisTicker matches that
    aren't in the LTA data, including the feed's own upcoming (plan) matches.
    """
    feed = {str(m.get("matchid")): m for m in (manager.get_latest_data() if manager else [])}
    bios = manager.get_all_player_bios() if manager else {}
    today = datetime.now().strftime("%Y-%m-%d")
    staged_set = effective_staged()
    rows, used = [], set()

    def feed_fields(fm):
        status = classify_match_status(fm)
        winner_side = 1 if fm.get("winner") == "1" else 2 if fm.get("winner") == "2" else 0
        return {
            "status": status,
            "score": match_score_line(fm),
            "p1_points": str(fm.get("game1") or "") if status == "LIVE" else "",
            "p2_points": str(fm.get("game2") or "") if status == "LIVE" else "",
            "winner": str(winner_side or ""),
            "manual": bool(fm.get("manual")),
        }

    # Feed matches not linked while live (e.g. finished before the schedule was loaded)
    # are still paired with their LTA entry for display, by players on the same day
    entries = lta_schedule.get("matches", [])
    linked_ids = {e.get("tt_matchid") for e in entries if e.get("tt_matchid")}
    display_link = {}

    def same_score(fm, e, orientation):
        """A finished feed match and an LTA entry with the same set scores (any day)."""
        feed_sets = [s.split("(")[0] for s in match_score_line(fm).split()]
        lta_sets = [f"{a}-{b}" if orientation == 1 else f"{b}-{a}" for a, b in e["sets"]]
        return bool(feed_sets) and feed_sets == lta_sets

    for mid, fm in feed.items():
        if mid in linked_ids or fm.get("staged") or classify_match_status(fm) == "UPCOMING":
            continue
        for e in entries:
            if e.get("tt_matchid") or e["key"] in display_link:
                continue
            orientation = lta_orientation(fm, e)
            # Same players today, or (for a finished match on another day) the same players and score
            if orientation and (e["date"] == today or
                                (classify_match_status(fm) == "COMPLETED" and same_score(fm, e, orientation))):
                display_link[e["key"]] = mid
                break

    for e in entries:
        fm = feed.get(e.get("tt_matchid") or display_link.get(e["key"]) or "")
        staged_fm = feed.get(STAGED_PREFIX + e["key"])   # staged and not yet carried by TennisTicker
        sides = e["sides"]
        if fm and lta_orientation(fm, e) == 2:
            sides = [sides[1], sides[0]]   # follow the feed's side order so names line up with its score
        p1, p2 = _lta_side_name(sides[0]), _lta_side_name(sides[1])
        row = {
            "court": str(fm.get("court")) if fm else lta_display_court(e["lta_court"]),
            "lta_court": e["lta_court"],
            "date": e["date"],
            "time": e["time"],
            "event": e["event"],
            "round": e["round"],
            "p1_full_name": p1,
            "p2_full_name": p2,
            "p1_seed": "/".join(p["seed"] for p in sides[0] if p["seed"]),
            "p2_seed": "/".join(p["seed"] for p in sides[1] if p["seed"]),
            "status": e["status"],
            "score": " ".join(f"{a}-{b}" for a, b in e["sets"]),
            "p1_points": "", "p2_points": "",
            "winner": str(e["winner"] or ""),
            "manual": False,
            "matchid": str(fm.get("matchid")) if fm else "",
            "lta_key": e["key"],
            "source": "lta",
            "staged": e["key"] in staged_set,
            "auto_staged": bool(staged_set.get(e["key"], {}).get("auto")),
            "stage_court": staged_set.get(e["key"], {}).get("court", ""),
            "stage_time": staged_set.get(e["key"], {}).get("time", ""),
        }
        if fm:
            used.add(str(fm.get("matchid")))
            row.update(feed_fields(fm), source="lta+tennisticker")
        elif staged_fm:
            used.add(staged_fm["matchid"])
            row.update(feed_fields(staged_fm), source="lta (staged)", matchid=staged_fm["matchid"],
                       court=staged_fm["court"], time=staged_fm["schedtime"])
            if row["status"] == "UPCOMING" and e["status"] == "UNSCHEDULED" and not row["time"]:
                row["status"] = "UNSCHEDULED"
        row["winner_full_name"] = p1 if row["winner"] == "1" else p2 if row["winner"] == "2" else ""
        rows.append(row)

    for mid, fm in feed.items():
        if mid in used or fm.get("staged"):
            continue
        p1 = full_side_name(fm.get("player1_full") or fm.get("player1"), bios)
        p2 = full_side_name(fm.get("player2_full") or fm.get("player2"), bios)
        row = {
            "court": str(fm.get("court") or ""), "lta_court": "", "date": today,
            "time": str(fm.get("schedtime") or ""), "event": str(fm.get("matchname") or ""), "round": "",
            "p1_full_name": p1, "p2_full_name": p2, "p1_seed": "", "p2_seed": "",
            "matchid": mid, "lta_key": "", "source": "tennisticker",
            "staged": False, "stage_court": "", "stage_time": "",
        }
        row.update(feed_fields(fm))
        row["winner_full_name"] = p1 if row["winner"] == "1" else p2 if row["winner"] == "2" else ""
        rows.append(row)

    order = {"LIVE": 0, "UPCOMING": 1, "UNSCHEDULED": 2, "COMPLETED": 3}
    rows.sort(key=lambda r: (r["date"], r["time"] or "99:99", order.get(r["status"], 1), r["court"]))
    return rows


def _filter_schedule_date(rows, when):
    """?date=today (default) | upcoming | all | YYYY-MM-DD."""
    today = datetime.now().strftime("%Y-%m-%d")
    when = (when or "today").lower()
    if when == "all":
        return rows
    if when == "upcoming":
        return [r for r in rows if r["date"] >= today and r["status"] != "COMPLETED"]
    if when == "today":
        when = today
    return [r for r in rows if r["date"] == when]


def _court_tokens(name):
    return {str(int(t)) if t.isdigit() else t for t in re.split(r'\W+', str(name).lower()) if t}


@app.route('/api/v1/schedule', methods=['GET'])
def api_schedule():
    """Order of play for every court: {"courts": {court: [rows]}}. ?date=today|upcoming|all|YYYY-MM-DD."""
    rows = _filter_schedule_date(schedule_rows(), request.args.get("date"))
    courts = {}
    for r in rows:
        courts.setdefault(r["court"] or "Unassigned", []).append(r)
    return jsonify({
        "status": "success",
        "lta_tournament": lta_schedule.get("url") or "",
        "lta_fetched_at": datetime.fromtimestamp(lta_schedule["fetched_at"]).strftime('%Y-%m-%d %H:%M:%S')
        if lta_schedule.get("fetched_at") else "",
        "court_count": len(courts),
        "courts": {c: courts[c] for c in sorted(courts, key=court_sort_key)},
    })


def resolve_name_to_player_key(name, known):
    """Our player key for a display name ("John Byrne" -> "BYRNE J"), or ''."""
    key = normalize_player_key(name)
    if manager:
        key = manager.resolve_player_key(key)
    if key in known:
        return key
    first, _, surname = name.partition(" ")
    candidates = lta_candidate_keys({"first": first, "surname": surname or first})
    if len(surname.split()) > 1:   # compound surname: the feed may use the last part ("GIMENO P")
        candidates.append(normalize_player_key(f"{surname.split()[-1]} {first[:1]}"))
    for candidate in candidates:
        candidate = manager.resolve_player_key(candidate) if manager else candidate
        if candidate in known:
            return candidate
    return ""


@app.route('/api/v1/search', methods=['GET'])
def api_search():
    """
    Player / match search for the commentary screen: every match (LTA order of play
    merged with TennisTicker, all days) involving a player whose name matches ?q=.
    """
    q = (request.args.get("q") or "").strip().lower()
    tokens = [x for x in re.split(r"\s+", q) if x]
    if len(q) < 2:
        return jsonify({"query": q, "players": [], "matches": []})

    def matches_name(name):
        n = name.lower()
        return all(tok in n for tok in tokens)

    known = set(collect_known_players()) | set(manager.get_all_player_bios() if manager else {})
    players, rows = {}, []
    for r in schedule_rows():
        hit_side, hit_names = 0, []
        for side, side_name in ((1, r["p1_full_name"]), (2, r["p2_full_name"])):
            names = [x.strip() for x in side_name.split(" / ") if x.strip()]
            found = [x for x in names if matches_name(x)]
            if found:
                hit_side = hit_side or side
                hit_names += found
        if not hit_side:
            continue
        result = ""
        if r["status"] == "COMPLETED" and r["winner"] in ("1", "2"):
            result = "W" if r["winner"] == str(hit_side) else "L"
        rows.append(dict(r, match_side=hit_side, players=hit_names, result=result))
        for name in hit_names:
            entry = players.setdefault(name, {"name": name, "key": resolve_name_to_player_key(name, known), "matches": 0})
            entry["matches"] += 1

    order = {"LIVE": 0, "UPCOMING": 1, "UNSCHEDULED": 2, "COMPLETED": 3}
    upcoming = sorted([r for r in rows if r["status"] != "COMPLETED"],
                      key=lambda r: (order.get(r["status"], 1), r["date"], r["time"] or "99:99"))
    done = sorted([r for r in rows if r["status"] == "COMPLETED"], key=lambda r: (r["date"], r["time"] or ""), reverse=True)
    return jsonify({
        "query": q,
        "players": sorted(players.values(), key=lambda p: (-p["matches"], p["name"])),
        "matches": (upcoming + done)[:300],
    })


@app.route('/api/v1/schedule/stage', methods=['POST'])
def api_schedule_stage():
    """
    Stage / unstage LTA matches as upcoming matches on a court.
    JSON {"keys": [...] or "key": "...", "staged": true, "court": "LTA-OC-1", "time": "16:30"}
    """
    body = request.get_json(silent=True) or {}
    keys = body.get("keys") or ([body["key"]] if body.get("key") else [])
    court = body.get("court")
    time_label = body.get("time")
    if time_label and not re.match(r'^\d{1,2}:\d{2}$', str(time_label).strip()):
        return jsonify({"error": "Time must look like 16:30."}), 400
    with lta_schedule_lock:
        changed = set_lta_staged([str(k) for k in keys], staged=bool(body.get("staged", True)),
                                 court=None if court is None else str(court),
                                 time_label=None if time_label is None else str(time_label))
    return jsonify({"status": "success", "changed": changed, "staged_count": len(lta_staged)})


@app.route('/api/v1/schedule/refresh', methods=['POST'])
def api_schedule_refresh():
    """Re-pull the LTA order of play now."""
    ok, msg = refresh_lta_schedule()
    return jsonify({"status": "success" if ok else "error", "message": msg}), (200 if ok else 400)


@app.route('/schedule')
def schedule_page():
    """Order of play for every court, with staging of upcoming matches onto courts."""
    tt_courts = sorted({str(m.get("court")) for m in (manager.get_latest_data(all_tournaments=True) if manager else [])
                        if m.get("court") and not m.get("staged")}
                       | set(lta_court_map["learned"].values()) | set(lta_court_map["manual"].values()),
                       key=court_sort_key)
    response = make_response(render_template(
        'schedule.html',
        lta_url=lta_schedule.get("url") or "",
        tournament_name=lta_schedule.get("tournament_name") or "",
        days=[f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in lta_schedule.get("days") or []]
        or sorted({m["date"] for m in lta_schedule.get("matches") or []}),
        tt_courts=tt_courts,
        pinned_courts=pinned_courts_for_display(),
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/api/v1/schedule/court/<path:court>', methods=['GET'])
def api_schedule_court(court):
    """
    One court's event list as a flat JSON array (vMix Data Source friendly), in
    order of play, numbered by "slot". Matches the TennisTicker court name or the
    LTA court name; "1" matches "LTA-OC-1" and "Rocket Padel Bristol - 01".
    """
    wanted = court.strip().lower()
    tokens = _court_tokens(court)
    rows = [
        r for r in _filter_schedule_date(schedule_rows(), request.args.get("date"))
        if wanted in (r["court"].lower(), r["lta_court"].lower())
        or (len(tokens) == 1 and (tokens <= _court_tokens(r["court"]) or tokens <= _court_tokens(r["lta_court"])))
    ]
    return jsonify([{"slot": str(i), **{k: (v if isinstance(v, str) else str(v).lower() if isinstance(v, bool) else str(v))
                                        for k, v in r.items()}}
                    for i, r in enumerate(rows, start=1)])


# ====================================================================
# Player data endpoints (bios entered via /players + computed records)
# ====================================================================

@app.route('/api/v1/players', methods=['GET'])
def api_players_list():
    """List every player seen in the feed with bio availability flags."""
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503

    players = collect_known_players()
    rows = [
        {"player_key": key, "name": info["name"], "country": info["country"], "has_bio": info["has_bio"]}
        for key, info in sorted(players.items())
    ]
    return jsonify({"status": "success", "player_count": len(rows), "players": rows})


@app.route('/api/v1/player/<path:player_name>', methods=['GET'])
def api_player_detail(player_name):
    """
    Flat, graphics-ready JSON for one player: saved bio fields plus the
    tournament W/L record and results computed from our own cached feed data.
    """
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503

    player_key = normalize_player_key(player_name)
    if not player_key:
        return jsonify({"error": "Player name required."}), 400

    player_key = manager.resolve_player_key(player_key)
    known_players = collect_known_players()
    if player_key not in known_players:
        # Staged LTA matches carry full names ("Aimee Gibson") - find the "GIBSON A" style key
        player_key = resolve_name_to_player_key(player_key, known_players) or player_key
    bio = manager.get_player_bio(player_key) or {}
    wins, losses, results = compute_player_record(player_key)
    event_stats = player_event_stats(player_key)

    if not bio and not results:
        return jsonify({"error": f"No data for player '{player_key}'."}), 404

    display_name = bio.get('display_name') or player_key.title()
    # Prefer the exact feed casing when we have seen the player in a match
    known = known_players.get(player_key)
    if known and not bio.get('display_name'):
        display_name = _feed_full_name(known['name'])   # "BUSH, Tegan" -> "Tegan Bush"

    last_completed = next((r for r in results if r['result']), None)
    lta = parse_lta_stats(bio)
    padel = parse_padel_stats(bio)
    fip = parse_fip_stats(bio)
    # Pro performance from both sources first, then who-they-are background
    padel_perf, padel_bg = padel_talking_points(padel, display_name, split=True)
    fip_perf, fip_bg = fip_talking_points(fip, display_name, padel, split=True)

    return jsonify({
        "status": "success",
        "player_key": player_key,
        "name": display_name,
        "country": bio.get('country') or (known['country'] if known else ''),
        "born": bio.get('born') or '',
        "plays": bio.get('plays') or '',
        "hometown": bio.get('hometown') or '',
        "career": bio.get('career') or '',
        "notes": bio.get('notes') or '',
        "lta_url": bio.get('lta_url') or '',
        "lta": lta,
        "padel_id": bio.get('padel_id') or '',
        "padel": padel,
        "fip_url": bio.get('fip_url') or '',
        "fip": fip,
        "event_stats": event_stats,
        # This-event points first (most relevant live), then pro (Padel API, FIP website) and LTA career points
        "talking_points": (event_talking_points(event_stats, display_name) + padel_perf + fip_perf + padel_bg + fip_bg
                           + lta_talking_points(lta, display_name)),
        "tournament_wins": wins,
        "tournament_losses": losses,
        "tournament_record": f"{wins}-{losses}",
        "last_result": (
            f"{last_completed['result']} vs {last_completed['opponent']} {last_completed['score']}".strip()
            if last_completed else ''
        ),
        "matches": results
    })


def possible_duplicate_players(player_rows):
    """
    Entries that look like the same person: same surname + first initial
    ("BYRNE J" / "John Byrne") or the same saved full name. Groups marked as
    different people on /players are left out.
    """
    dismissed = set(json.loads(manager.get_setting('player_duplicates_dismissed') or '[]')) if manager else set()
    groups = {}
    for row in player_rows:
        names = {row["key"], row["name"], (row["bio"] or {}).get("display_name") or ""}
        sigs = set()
        for n in names:
            if not n or n.upper() in ("TBC", "BYE"):
                continue
            surname, initial = _feed_name_key(n)
            if surname and initial:
                sigs.add(f"{surname}|{initial}")
        for sig in sigs:
            groups.setdefault(sig, {})[row["key"]] = row
    seen, out = set(), []
    for sig, members in groups.items():
        if len(members) < 2:
            continue
        keys = tuple(sorted(members))
        group_id = "+".join(keys)
        if keys in seen or group_id in dismissed:
            continue
        seen.add(keys)
        rows = sorted(members.values(), key=lambda r: (not r["has_bio"], -len([v for v in (r["bio"] or {}).values() if v])))
        out.append({"id": group_id, "players": rows})
    return out


@app.route('/players', methods=['GET', 'POST'])
def players_page():
    """Player bio editor: production staff maintain commentator spotter data."""
    message = None
    error = None

    if request.method == 'POST':
        form_name = (request.form.get('form_name') or '').strip().lower()

        if form_name in ('link_players', 'unlink_player', 'dismiss_duplicate') and manager is None:
            error = "Database not ready yet - try again shortly."
        elif form_name == 'link_players':
            keep = normalize_player_key(request.form.get('keep_key'))
            results = [manager.link_players(normalize_player_key(dup), keep)
                       for dup in request.form.getlist('duplicate_key') if dup.strip()]
            failed = [msg for ok, msg in results if not ok]
            if failed or not results:
                error = " ".join(failed) or "Choose a player to link."
            else:
                message = " ".join(msg for _ok, msg in results)
        elif form_name == 'unlink_player':
            ok, msg = manager.unlink_player(normalize_player_key(request.form.get('alias_key')))
            message, error = (msg, None) if ok else (None, msg)
        elif form_name == 'dismiss_duplicate':
            dismissed = set(json.loads(manager.get_setting('player_duplicates_dismissed') or '[]'))
            dismissed.add(request.form.get('group', ''))
            manager.save_setting('player_duplicates_dismissed', json.dumps(sorted(dismissed)))
            message = "Marked as different players."
        elif form_name == 'bulk_names':
            # Bulk full-name entry: save display names without touching other bio fields
            if manager is None:
                error = "Database not ready yet - try again shortly."
            else:
                saved = 0
                for key_raw, name in zip(request.form.getlist('bulk_key'),
                                         request.form.getlist('bulk_name')):
                    key = normalize_player_key(key_raw)
                    name = (name or '').strip()
                    if not key or not name:
                        continue
                    existing = manager.get_player_bio(key) or {}
                    if name == (existing.get('display_name') or ''):
                        continue
                    fields = {c: existing.get(c) or '' for c in manager.PLAYER_BIO_FIELDS}
                    fields['display_name'] = name
                    if manager.save_player_bio(key, fields):
                        saved += 1
                message = f"Saved {saved} full name(s)." if saved else "No name changes to save."
        elif form_name == 'padel_token':
            if manager is None:
                error = "Database not ready yet - try again shortly."
            else:
                token = (request.form.get('padel_api_token') or '').strip()
                manager.save_setting('padel_api_token', token)
                message = "Padel API token saved." if token else "Padel API token cleared."
        elif form_name == 'import_csv':
            upload = request.files.get('bios_file')
            if manager is None:
                error = "Database not ready yet - try again shortly."
            elif not upload or not upload.filename:
                error = "Choose a bios CSV file to import."
            else:
                try:
                    rows = bio_rows_from_csv(upload.read().decode('utf-8-sig'))
                    message = f"Imported {upload.filename}: " + merge_bio_rows(
                        rows, overwrite=request.form.get('overwrite') == '1')
                except Exception as e:
                    error = f"Could not import {upload.filename}: {e}"
        else:
            player_key = normalize_player_key(request.form.get('player_key') or request.form.get('display_name'))
            if not player_key:
                error = "Player name is required."
            elif manager is None:
                error = "Database not ready yet - try again shortly."
            else:
                existing = manager.get_player_bio(player_key) or {}
                fields = {col: request.form.get(col, '') for col in manager.PLAYER_BIO_FIELDS}
                # Scraped LTA / Padel API stats aren't editable in the form; keep them
                fields['lta_stats'] = existing.get('lta_stats') or ''
                fields['padel_id'] = re.sub(r'\D', '', fields['padel_id'].rsplit('/players/', 1)[-1].split('/')[0])
                fields['padel_stats'] = (existing.get('padel_stats') or '') if fields['padel_id'] else ''
                if not fields.get('display_name'):
                    fields['display_name'] = request.form.get('player_key', '').strip()
                fields['fip_url'] = fields['fip_url'].strip()
                fields['fip_stats'] = (existing.get('fip_stats') or '') if fields['fip_url'] else ''
                fields['lta_url'] = fields['lta_url'].strip()
                # A newly entered Padel API player ID / FIP link is fetched straight away
                fetch_note = ""
                if fields['padel_id'] and (fields['padel_id'] != existing.get('padel_id') or not fields['padel_stats']):
                    if not padel_api_token():
                        fetch_note = " Save a Padel API token to load their pro data."
                    else:
                        try:
                            details = padel_fetch_by_id(PadelApiClient(padel_api_token()), fields['padel_id'])
                            if details:
                                fields.update(_padel_bio_update(fields, details))
                                fetch_note = f" Loaded Padel API data for {details.get('name') or 'player'}."
                            else:
                                fetch_note = f" No Padel API player with ID {fields['padel_id']}."
                        except Exception as e:
                            fetch_note = f" Could not load Padel API data: {e}"
                if fields['fip_url'] and (fields['fip_url'] != existing.get('fip_url') or not fields['fip_stats']):
                    if not FIP_PLAYER_URL_RE.match(fields['fip_url']):
                        fetch_note += " FIP link not recognised - expected https://www.padelfip.com/player/…"
                    else:
                        try:
                            stats = fip_player_details(fip_session(), fields['fip_url'])
                            fields.update(_fip_bio_update(fields, fields['fip_url'], stats))
                            fetch_note += f" Loaded FIP profile for {stats.get('name') or 'player'}."
                        except Exception as e:
                            fetch_note += f" Could not load the FIP profile: {e}"
                # A newly entered LTA profile link is fetched straight away too (tennis players)
                if fields['lta_url'] and (fields['lta_url'] != existing.get('lta_url') or not fields['lta_stats']):
                    if not LTA_PROFILE_RE.search(fields['lta_url']):
                        fetch_note += f" LTA link not recognised - expected {LTA_BASE}/player-profile/…"
                    else:
                        try:
                            details = lta_profile_details(lta_session(), fields['lta_url'])
                            fields.update(_lta_bio_update(fields, fields.get('display_name') or player_key,
                                                          fields.get('country') or '', details))
                            fetch_note += f" Loaded LTA profile for {details.get('full_name') or 'player'}."
                        except Exception as e:
                            fetch_note += f" Could not load the LTA profile: {e}"
                if manager.save_player_bio(player_key, fields):
                    message = f"Saved bio for {fields.get('display_name') or player_key}." + fetch_note
                else:
                    error = "Failed to save bio - check the server logs."

    players = collect_known_players() if manager else {}
    bios = manager.get_all_player_bios() if manager else {}

    player_rows = [
        {
            "key": key,
            "name": info["name"],
            "country": info["country"],
            "has_bio": info["has_bio"],
            "bio": bios.get(key) or {},
            "aliases": manager.aliases_of(key) if manager else [],
        }
        for key, info in sorted(players.items(), key=lambda kv: kv[1]["name"].upper())
    ]

    response = make_response(render_template(
        'players.html',
        players=player_rows,
        duplicates=possible_duplicate_players(player_rows),
        # Current event's LTA tournament (from the order-of-play link on /config), to prefill the import
        lta_tournament_url=(f"{LTA_BASE}/tournament/{lta_schedule['tournament_id']}/players"
                            if lta_schedule.get("tournament_id") else ""),
        message=message,
        error=error
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


# ====================================================================
# vMix Data Source Endpoints (flat JSON, one row per court)
# ====================================================================

# A time-out ("(Time Out)": medical / toilet break) is a pause in a live match: it keeps the court
VMIX_LIVE_KEYWORDS = ("IN PROGRESS", "WARMUP", "TEST", "TIME OUT", "TIMEOUT")
VMIX_SETS_PER_ROW = 5       # per-court endpoint exposes up to 5 sets (tennis best-of-5)
VMIX_SETS_WIDE = 3          # multi-court board shows 3 sets (padel / best-of-3 tennis)
VMIX_MAX_COURTS = 8


def classify_match_status(match):
    """Bucket a cached match into LIVE / UPCOMING / COMPLETED for graphics logic."""
    status = str(match.get("matchstatus", "")).upper()
    if match.get("is_plan") or status == "UPCOMING":
        return "UPCOMING"
    if any(k in status for k in VMIX_LIVE_KEYWORDS):
        return "LIVE"
    if match.get("winner_name") or "COMPLETED" in status or "FINISHED" in status:
        return "COMPLETED"
    # Suspended / rain delay / anything else: pass the raw status through
    return status or "UPCOMING"


def is_set_won(games, opp_games):
    """True if a set score represents a completed, won set (incl. 7-6 TB and 10-point match TB)."""
    try:
        g, o = int(games), int(opp_games)
    except (TypeError, ValueError):
        return False
    if g >= 6 and g - o >= 2:
        return True
    if g == 7 and o in (5, 6):
        return True
    if g >= 10 and g - o >= 2:  # match tiebreak (padel / short formats)
        return True
    return False


def court_sort_key(court):
    """Natural sort: numbered courts first in numeric order, then named courts alphabetically."""
    m = re.search(r"(\d+)", str(court))
    if m:
        return (0, int(m.group(1)), str(court))
    return (1, 0, str(court))


def _feed_full_name(name):
    """Feed's "LESA, Giulia" / "KORPANEC DAVIES, Hermione" -> "Giulia Lesa" / "Hermione Korpanec Davies"."""
    surname, sep, first = name.partition(",")
    # Only flip real "Surname, First" names, not team entries like "Bath Doubles, 1 (W)"
    if not sep or not re.fullmatch(r"[^\W\d_][^\d(),]*", first.strip()):
        return name
    if surname.isupper():
        surname = re.sub(r"[A-Za-z]+", lambda w: w.group(0).capitalize(), surname)
    return f"{first.strip()} {surname.strip()}"


def _nice_case(word):
    """'MCGILL' / 'Mcgill' -> 'McGill', "O'NEIL" -> "O'Neil", 'JOHNSON-HAULDREN' -> 'Johnson-Hauldren'."""
    word = re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), word.lower())
    # "Mc" is reliably followed by a capital; "Mac" isn't (Macey, Machin), so it's left alone
    return re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), word)


def side_surnames(raw, bios):
    """Surnames only for a side ("Byrne / McGill"), cased from the saved full name where possible."""
    out = []
    for p in side_player_entries(raw):
        name = p["name"]
        if name.upper() == "TBC":
            out.append("TBC")
            continue
        surname, sep, first = name.partition(",")
        # Team entries like "Bath Doubles, 1 (W)" aren't "Surname, First" - keep them whole
        if sep and not re.fullmatch(r"[^\W\d_][^\d(),]*", first.strip()):
            out.append(name)
            continue
        upper, _initial = _feed_name_key(name)
        cased = ""
        for source in ((bios.get(p["key"]) or {}).get("display_name") or "", name):
            i = source.upper().find(upper)
            if upper and i >= 0 and not source[i:i + len(upper)].isupper():
                cased = source[i:i + len(upper)]
                break
        if cased and cased == cased.capitalize():
            cased = _nice_case(cased)   # plain "Mcgill" from LTA data -> "McGill"
        out.append(cased or _nice_case(upper or name))
    return " / ".join(out)


def _fix_mc(name):
    """'Paul Mcardle' -> 'Paul McArdle' (LTA lists some names with plain capitalisation)."""
    return re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), name)


def full_side_name(raw, bios):
    """Side name using each player's saved full name ("William Skidelsky / Aled Smith"), feed name as fallback."""
    return " / ".join(
        _fix_mc((bios.get(p["key"]) or {}).get("display_name") or _feed_full_name(p["name"]))
        for p in side_player_entries(raw)
    )


def advantage_points(game1, game2):
    """
    Point scores for graphics: when one side has advantage the other side's '40' is blanked.
    The blank is a single space because vMix keeps a text field's old content for an empty value.
    """
    g1, g2 = str(game1 or "").strip(), str(game2 or "").strip()
    if g1.upper() in ("A", "AD"):
        return "AD", " "
    if g2.upper() in ("A", "AD"):
        return " ", "AD"
    return g1, g2


STANDARD_POINTS = ("", "0", "00", "15", "30", "40", "A", "AD")


def tiebreak_label(match):
    """'7 POINT TIE-BREAK' / '10 POINT TIE-BREAK' while a tiebreak is being played, else ''."""
    def num(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0
    if match.get("manual") or "tiebreak_to" in match:
        to = num(match.get("tiebreak_to"))           # the scoring engine knows
    else:
        n = num(match.get("sets_played_count"))
        g1, g2 = (num(match.get(f"set{n}_p1")), num(match.get(f"set{n}_p2"))) if n else (0, 0)
        odd = any(str(match.get(k) or "").strip().upper() not in STANDARD_POINTS for k in ("game1", "game2"))
        to = 7 if g1 == g2 >= 6 else 10 if (odd and g1 == g2 == 0 and n > 1) else -1 if odd else 0
    return f"{to} POINT TIE-BREAK" if to > 0 else "TIE-BREAK" if to < 0 else ""


def feed_situation(match):
    """
    Break / set / match point worked out from a feed match's score (TennisTicker doesn't say).
    Assumes sets to 6 with a 7-point tiebreak at 6-6, best of three, and a 10-point match
    tiebreak when the points count up at 0-0 in a deciding set. None when nothing is on.
    """
    def num(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0
    n = num(match.get("sets_played_count"))
    if n < 1:
        return None
    games = [num(match.get(f"set{n}_p1")), num(match.get(f"set{n}_p2"))]
    sets_won = [0, 0]
    for i in range(1, n):
        a, b = num(match.get(f"set{i}_p1")), num(match.get(f"set{i}_p2"))
        if a != b:
            sets_won[0 if a > b else 1] += 1
    raw = [str(match.get(k) or "").strip().upper() for k in ("game1", "game2")]
    label = tiebreak_label(match)
    tb_to = 10 if label.startswith("10") else 7 if label else 0
    if tb_to:
        pts = [num(x) for x in raw]
    else:
        names = {"": 0, "0": 0, "00": 0, "15": 1, "30": 2, "40": 3, "A": 4, "AD": 4}
        if any(x not in names for x in raw):
            return None
        pts = [names[x] for x in raw]
    server = 1 if str(match.get("player2serve") or "") == "1" else 2 if str(match.get("player2serve") or "") == "2" else 0
    match_tb = tb_to == 10 and games == [0, 0]
    best = None
    for s in (0, 1):
        o = 1 - s
        if tb_to:
            if pts[s] + 1 < tb_to or pts[s] + 1 - pts[o] < 2:
                continue
            count = pts[s] - pts[o]
            wins_set = True
        else:
            if not ((pts[s] == 3 and pts[o] <= 2) or pts[s] == 4):
                continue
            count = 1 if pts[s] == 4 else 3 - pts[o]
            g = games[s] + 1
            wins_set = g >= 6 and g - games[o] >= 2
        if match_tb or (wins_set and sets_won[s] + 1 >= 2):
            kind = "match point"
        elif wins_set:
            kind = "set point"
        elif server and server != s + 1:
            kind = "break point"
        else:
            continue
        rank = {"break point": 1, "set point": 2, "match point": 3}[kind]
        if best is None or rank > best[0]:
            best = (rank, {"side": s + 1, "kind": kind, "count": max(1, count)})
    return best[1] if best else None


# matchid -> {game key: {"by_index": {points played: (side, kind) or None}}            (umpire-app / courtside)
#                       or {"last": last score seen, "nth": its chance number,
#                           "counts": {(side, kind): chances so far in this game}}}  (feed)
_situation_seen = {}


def point_situation_label(match):
    """
    '2ND SET POINT' / '3 BREAK POINTS' / 'MATCH POINT' for a live match, else ''. Chances already
    saved in the same game (or tiebreak) are remembered here so the next one is numbered.
    """
    mid = str(match.get("matchid") or "")
    sit = match.get("situation") if (match.get("manual") or "situation" in match) else feed_situation(match)
    n = match.get("sets_played_count") or 0
    game_key = f"{n}:{match.get(f'set{n}_p1')}-{match.get(f'set{n}_p2')}"
    games = _situation_seen.setdefault(mid, {})
    entry = games.setdefault(game_key, {"by_index": {}, "last": None, "nth": 0, "counts": {}})
    state_key = f"{match.get('game1')}-{match.get('game2')}"
    key = (sit["side"], sit["kind"].upper()) if sit else None
    if match.get("points_played") is not None:
        # Scored here: each point has a number that goes back on undo, so an undone chance is forgotten
        idx = int(match.get("points_played") or 0)
        for g in games.values():
            for k in [k for k in g["by_index"] if k > idx]:
                del g["by_index"][k]
        entry["by_index"][idx] = key
        nth = sum(1 for k, v in entry["by_index"].items() if v == key) if key else 0
    else:
        # Feed: count forwards - a new score with a chance on it is one more chance this game
        # (deuce games repeat scores, so this counts rather than looking scores up)
        if key and state_key != entry["last"]:
            entry["counts"][key] = entry["counts"].get(key, 0) + 1
            entry["nth"] = entry["counts"][key]
        entry["last"] = state_key
        nth = entry["nth"]
    if not sit:
        flag = str(match.get("point_flag") or "").upper()
        return flag if flag in ("GOLDEN POINT", "STAR POINT") else ""
    kind, count = key[1], int(sit.get("count") or 1)
    if count > 1:
        return f"{count} {kind}S"
    if nth == 1:
        return kind
    suffix = "TH" if 10 <= nth % 100 <= 20 else {1: "ST", 2: "ND", 3: "RD"}.get(nth % 10, "TH")
    return f"{nth}{suffix} {kind}"


def vmix_flat_row(match, sets_to_include=VMIX_SETS_PER_ROW, bios=None):
    """
    Flatten one cached match into a single-level dict of strings,
    ready for direct field mapping in vMix Data Sources.
    bios ({player_key: bio}) supplies full names; pass it once per request.
    """
    bios = bios or {}
    status = classify_match_status(match)
    # A suspended match is still in play: keep its score, games and serve on the graphics
    # ("status" still says SUSPENDED so templates can show it)
    is_live = (status == "LIVE") or "SUSPEND" in status

    # player2serve: 1 = player 1 serving, 2 = player 2 serving (TennisTicker convention)
    serve = str(match.get("player2serve") or "")
    p1_serve = "1" if (is_live and serve == "1") else ""
    p2_serve = "1" if (is_live and serve == "2") else ""

    p1_raw = match.get("player1_full") or match.get("player1")
    p2_raw = match.get("player2_full") or match.get("player2")
    winner = str(match.get("winner_name") or "")
    p1_points, p2_points = advantage_points(match.get("game1"), match.get("game2")) if is_live else ("", "")
    winner_side = (1 if winner and winner in (str(match.get("player1_full") or ""), str(match.get("player1") or ""))
                   else 2 if winner and winner in (str(match.get("player2_full") or ""), str(match.get("player2") or ""))
                   else 0)

    row = {
        "matchid": str(match.get("matchid") or ""),
        "court": str(match.get("court") or ""),
        # Friendly name for screens ("Court 5"), set on /config or taken from the LTA court
        "court_name": court_display_name(match.get("court")),
        "status": status,
        "matchname": str(match.get("matchname") or ""),
        "tournament": str(match.get("tname") or ""),
        "schedtime": str(match.get("schedtime") or ""),
        "winner_name": str(match.get("winner_name") or ""),

        # Surnames only for graphics ("Byrne / McGill"); full names are in p1_full_name / p2_full_name
        "p1_name": side_surnames(p1_raw, bios),
        "p2_name": side_surnames(p2_raw, bios),
        "p1_surname": str(match.get("player1_surname") or ""),
        "p2_surname": str(match.get("player2_surname") or ""),
        "p1_country": str(match.get("player1_country") or ""),
        "p2_country": str(match.get("player2_country") or ""),
        # Full names from player bios (/players), feed name where none is saved
        "p1_full_name": full_side_name(p1_raw, bios),
        "p2_full_name": full_side_name(p2_raw, bios),
        "winner_full_name": (full_side_name(p1_raw, bios) if winner_side == 1
                             else full_side_name(p2_raw, bios) if winner_side == 2 else ""),

        "p1_serve": p1_serve,
        "p2_serve": p2_serve,
        # Raw serving player indicator: "1" or "2", blank when not live
        "player2serve": serve if (is_live and serve in ("1", "2")) else "",

        # Point score within the current game ('00', '15', '30', '40', 'AD') – live only.
        # At advantage the other side is a single space, which vMix needs to clear a text field.
        "p1_points": p1_points,
        "p2_points": p2_points,
        # "7 POINT TIE-BREAK" during a tiebreak; a single space otherwise so vMix clears it
        "tiebreak_label": (tiebreak_label(match) or " ") if is_live else "",
        # "BREAK POINT" / "2ND SET POINT" / "3 MATCH POINTS"; a single space otherwise
        "point_situation": (str(match.get("point_situation") or "") or " ") if is_live else "",

        # Courtside scoring detail (blank unless the match is scored on /score)
        "serve_number": str(match.get("serve_number") or "") if is_live else "",
        # Doubles scored in the umpire app: the individual server / receiver of the next point
        "serving_player": str(match.get("serving_player") or "") if is_live else "",
        "receiving_player": str(match.get("receiving_player") or "") if is_live else "",
        "point_flag": str(match.get("point_flag") or "") if is_live else "",
        "result_note": str(match.get("result_note") or ""),
        # Where this row's data comes from: "manual" (scored on /score), "staged" (pre-loaded), "tennisticker"
        "data_source": "manual" if match.get("manual") else "staged" if match.get("staged")
        else ("tennisticker" if match else ""),
    }
    manual_stats = match.get("manual_stats") or {}
    for side in (1, 2):
        s = manual_stats.get(side) or manual_stats.get(str(side)) or {}
        pct = lambda v: f"{v}%" if v is not None else ""
        row[f"p{side}_aces"] = str(s.get("aces", "")) if s else ""
        row[f"p{side}_double_faults"] = str(s.get("double_faults", "")) if s else ""
        row[f"p{side}_first_serve_pct"] = pct(s.get("first_serve_pct")) if s else ""
        row[f"p{side}_first_serve_won_pct"] = pct(s.get("first_serve_won_pct")) if s else ""
        row[f"p{side}_second_serve_won_pct"] = pct(s.get("second_serve_won_pct")) if s else ""
        row[f"p{side}_winners"] = str(s.get("winners", "")) if s else ""
        row[f"p{side}_unforced_errors"] = str(s.get("unforced_errors", "")) if s else ""
        row[f"p{side}_break_points"] = f"{s['break_points_won']}/{s['break_points']}" if s else ""
        row[f"p{side}_points_won"] = str(s.get("points_won", "")) if s else ""
        row[f"p{side}_forced_errors"] = str(s.get("forced_errors", "")) if s else ""
        row[f"p{side}_break_points_saved"] = f"{s.get('break_points_saved', 0)}/{s.get('break_points_faced', 0)}" if s else ""
        row[f"p{side}_service_games"] = f"{s.get('service_games_won', 0)}/{s.get('service_games', 0)}" if s else ""
        row[f"p{side}_service_points_won_pct"] = pct(s.get("service_points_won_pct")) if s else ""
        row[f"p{side}_return_points_won_pct"] = pct(s.get("return_points_won_pct")) if s else ""
        row[f"p{side}_longest_run"] = str(s.get("longest_run", "")) if s else ""
        row[f"p{side}_last_10"] = str(s.get("last_10", "")) if s else ""
    row["stats_available"] = "1" if manual_stats and any(
        (manual_stats.get(k) or {}).get("points_won") for k in (1, 2, "1", "2")) else ""

    def as_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    sets_raw = []
    for i in range(1, sets_to_include + 1):
        p1 = match.get(f"set{i}_p1")
        p2 = match.get(f"set{i}_p2")
        present = p1 is not None and p2 is not None
        sets_raw.append((present, as_int(p1), as_int(p2), str(match.get(f"set{i}_tb") or "")))

    # Last set with any games on the board; while live this is the set in play
    # (a brand-new match sits in set 1 at 0-0).
    last_nonzero = 0
    for i, (present, p1, p2, _tb) in enumerate(sets_raw, start=1):
        if present and (p1 > 0 or p2 > 0):
            last_nonzero = i
    current_set = (last_nonzero or (1 if sets_raw[0][0] else 0)) if is_live else 0
    if is_live and last_nonzero and last_nonzero < sets_to_include:
        p1_last, p2_last = sets_raw[last_nonzero - 1][1:3]
        # The last set with games is finished, so the next set is in play at 0-0 (not "-")
        if is_set_won(p1_last, p2_last) or is_set_won(p2_last, p1_last):
            current_set = last_nonzero + 1
    if is_live and match.get("manual") and match.get("sets_played_count"):
        # Manual scoring always includes the set in play (works for short sets / Fast4 too)
        current_set = min(int(match["sets_played_count"]), sets_to_include)

    p1_sets_won = 0
    p2_sets_won = 0
    summary_parts = []

    for i, (present, p1, p2, tb) in enumerate(sets_raw, start=1):
        # Show a set only if it has games, or it is the current live set (may be 0-0,
        # including a new set the feed hasn't sent yet)
        show = (present and (p1 > 0 or p2 > 0)) or (is_live and i == current_set)

        row[f"p1_set{i}"] = str(p1) if show else "-"
        row[f"p2_set{i}"] = str(p2) if show else "-"
        row[f"set{i}_tb"] = tb if show else ""

        if show:
            summary_parts.append(f"{p1}-{p2}")
            if is_set_won(p1, p2):
                p1_sets_won += 1
            elif is_set_won(p2, p1):
                p2_sets_won += 1

    row["p1_sets_won"] = str(p1_sets_won)
    row["p2_sets_won"] = str(p2_sets_won)
    row["sets_summary"] = " ".join(summary_parts)
    row["current_set"] = str(current_set) if is_live else ""

    # Games in the set currently being played (bug-style graphics)
    if is_live and current_set:
        row["p1_games"] = row[f"p1_set{current_set}"]
        row["p2_games"] = row[f"p2_set{current_set}"]
    else:
        row["p1_games"] = ""
        row["p2_games"] = ""

    return row


def vmix_blank_row(sets_to_include=VMIX_SETS_PER_ROW):
    """Empty row with the same keys as vmix_flat_row, to pad unused court slots."""
    return {k: "" for k in vmix_flat_row({}, sets_to_include=sets_to_include)}


def select_match_per_court(all_matches):
    """
    Pick the single most relevant match per court:
    live first, then earliest upcoming, then most recently completed.
    """
    by_court = {}
    for m in all_matches:
        if m.get("lta_only"):
            continue   # results only LTA has are listed, never put on air
        court = str(m.get("court") or "").strip()
        if court:
            by_court.setdefault(court, []).append(m)

    return {court: pick_court_match(ms) for court, ms in by_court.items()}


def result_finished_at(m):
    """When a finished match's result arrived: the feed's last score change, else its row timestamp."""
    mid = str(m.get("matchid") or "")
    return (manager.feed_score_ts.get(mid) if manager else 0) or m.get("timestamp") or 0


def result_on_hold(m):
    """True while a just-finished feed match should stay its court's on-air match."""
    if RESULT_HOLD_MINUTES <= 0 or m.get("manual") or classify_match_status(m) != "COMPLETED":
        return False
    if str(m.get("matchid")) in released_results:
        return False
    return time.time() - result_finished_at(m) < RESULT_HOLD_MINUTES * 60


def pick_court_match(ms):
    """
    The one match a court shows (vMix and overlays): live; then a finished result still
    on hold (manual result awaiting "mark complete", or a feed result within the hold
    time); then staged (pre-loaded from our own data, earliest first); then the feed's
    next planned match; then the most recently completed.
    """
    live = [x for x in ms if classify_match_status(x) == "LIVE"]
    if live:
        return live[0]
    # A suspended match is still in play (rain, light, medical): it keeps the court
    suspended = [x for x in ms if "SUSPEND" in str(x.get("matchstatus") or "").upper()]
    if suspended:
        return suspended[0]
    # A manually scored match that has finished stays on air (winner graphics) until marked complete
    awaiting = [x for x in ms if x.get("awaiting_confirmation")]
    if awaiting:
        return awaiting[0]
    # A feed match that has just finished keeps the court for the result hold (scores + winner on air)
    held = [x for x in ms if result_on_hold(x)]
    if held:
        return max(held, key=result_finished_at)
    staged = [x for x in ms if x.get("staged") and classify_match_status(x) == "UPCOMING"]
    if staged:
        return sorted(staged, key=lambda x: (str(x.get("schedule_date") or ""),
                                             str(x.get("schedtime") or "") or "99:99"))[0]
    upcoming = [x for x in ms if classify_match_status(x) == "UPCOMING"]
    if upcoming:
        return sorted(upcoming, key=lambda x: str(x.get("schedtime") or ""))[0]
    completed = [x for x in ms if classify_match_status(x) == "COMPLETED"]
    if completed:
        return sorted(completed, key=lambda x: x.get("timestamp") or 0, reverse=True)[0]
    return ms[0] if ms else None


@app.route('/api/v1/vmix', methods=['GET'])
def vmix_datasource():
    """
    vMix Data Source feed: flat JSON array, ONE ROW PER COURT.
    The most relevant match per court is chosen (live > upcoming > completed).
    Optional: ?court=2 to restrict to a single court (exact-token match).
    """
    if manager is None:
        return jsonify([]), 503

    court_filter = (request.args.get("court") or "").strip().lower()

    all_matches = manager.get_latest_data()
    selected = select_match_per_court(all_matches)
    bios = manager.get_all_player_bios()
    # Logo saved on /config, on every row so any court's title can show it in an image tile
    logo = vmix_logo_url()

    rows = []
    for court in sorted(selected.keys(), key=court_sort_key):
        if court_filter:
            # Token-based match so 'court=1' does not also hit 'Court 11'
            tokens = [t.lower() for t in re.split(r'\W+', court) if t]
            if court_filter not in tokens and court_filter != court.lower():
                continue
        rows.append({**vmix_flat_row(selected[court], bios=bios), "tournament_logo": logo})

    return jsonify(rows)


@app.route('/api/v1/vmix/wide', methods=['GET'])
def vmix_datasource_wide():
    """
    Multi-court board feed: JSON array with a SINGLE row whose columns are
    flattened per court slot: court1_p1_name, court1_p1_set1, ... court4_p2_points.
    Designed to drive one vMix title showing several courts at once.

    Optional:
      ?courts=4                  number of court slots (1-8, default 4)
      ?order=Court 1,Court 2     explicit court order/selection by name
    """
    if manager is None:
        return jsonify([{}]), 503

    try:
        num_slots = max(1, min(VMIX_MAX_COURTS, int(request.args.get("courts", 4))))
    except ValueError:
        num_slots = 4

    all_matches = manager.get_latest_data()
    selected = select_match_per_court(all_matches)

    order_param = (request.args.get("order") or "").strip()
    if order_param:
        wanted = [c.strip().lower() for c in order_param.split(",") if c.strip()]
        lookup = {c.lower(): c for c in selected}
        court_order = [lookup[w] for w in wanted if w in lookup]
    else:
        court_order = sorted(selected.keys(), key=court_sort_key)

    tournament = ""
    for m in selected.values():
        if m.get("tname"):
            tournament = str(m["tname"])
            break

    row = {"tournament": tournament, "tournament_logo": vmix_logo_url()}
    blank = vmix_blank_row(sets_to_include=VMIX_SETS_WIDE)
    bios = manager.get_all_player_bios()

    for idx in range(1, num_slots + 1):
        if idx <= len(court_order):
            flat = vmix_flat_row(selected[court_order[idx - 1]], sets_to_include=VMIX_SETS_WIDE, bios=bios)
        else:
            flat = blank
        for key, value in flat.items():
            row[f"court{idx}_{key}"] = value

    return jsonify([row])


# ====================================================================
# Caspar / vMix Overlays
# ====================================================================

@app.route('/caspar/bug/', methods=['GET'])
def caspar_bug():
    """
    Render the CasparCG/vMix bug overlay.
    Behaviour:
      - If ?matchid=XXX → use that match (if found).
      - Else if exactly ONE live match → use that.
      - Else → no match data (template can handle debug/empty state).
    """
    matchid = request.args.get("matchid")
    court = request.args.get("court")
    debug_mode = request.args.get("debug", "0") == "1"

    # auto_single_live=True, fallback_any=False for bug
    match_data = resolve_match(matchid=matchid, court=court, auto_single_live=True, fallback_any=False)
    bug_logo_url = get_bug_logo_url()
    # Editor preview: a sample match when there is nothing to show, and unsaved style values
    if request.args.get("sample") == "1" and (not match_data or match_data.get("winner_name")):
        match_data = dict(SAMPLE_MATCH)
    overrides = None
    if request.args.get("style"):
        try:
            overrides = json.loads(request.args["style"])
        except (ValueError, TypeError):
            overrides = None

    return render_template(
        "caspar_bug.html",
        match_data=match_data,
        debug_mode=debug_mode,
        bug_logo_url=bug_logo_url,
        bug_style=get_bug_style(overrides),
        bug_court=str(court or (match_data or {}).get("court") or '').strip(),
        # After the winning point the bug holds the final score this long before going off
        end_bug_hold=get_gfx_style()["end_bug_hold"],
        # Match time on/off for this court (Graphics Control / API); the editor's setting until switched
        clock_on=(get_graphics_state(str(court).strip())["clock"] if court and not overrides
                  else bool(get_bug_style(overrides).get("show_match_time"))),
    )


@app.route('/caspar/bug/editor', methods=['GET', 'POST'])
@admin_required
def bug_editor():
    """Bug appearance editor: colours, position and point-box visibility with live preview."""
    message = None
    error = None

    if request.method == 'POST':
        if (request.form.get('form_name') or '') == 'reset':
            if manager:
                manager.save_setting(BUG_STYLE_SETTING_KEY, "")
                message = "Bug style reset to defaults."
            else:
                error = "Database not ready yet - try again shortly."
        else:
            ok, msg = save_bug_style_from_form(request.form)
            if ok:
                message = msg
            else:
                error = msg

    # Optional passthrough so the preview shows a specific match/court
    preview_params = []
    for key in ("matchid", "court"):
        val = (request.args.get(key) or '').strip()
        if val:
            preview_params.append(f"{key}={val}")
    preview_qs = "&".join(preview_params)

    response = make_response(render_template(
        'bug_editor.html',
        style=get_bug_style(),
        preview_qs=preview_qs,
        message=message,
        error=error
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


def court_match_list(court):
    """Every cached match on a court (full court name, else its number)."""
    if manager is None or not str(court or '').strip():
        return []
    all_matches = manager.get_latest_data()
    token = str(court).strip().lower()
    found = [x for x in all_matches if str(x.get("court") or '').strip().lower() == token]
    number = normalize_court_number(court)
    if not found and number:
        found = [x for x in all_matches if normalize_court_number(x.get("court")) == number]
    return found


def bumper_match(ms, current):
    """
    The match a bumper introduces: the court's current match until it has finished,
    then the next one due on (staged first, then by scheduled time).
    """
    if current and classify_match_status(current) != "COMPLETED" and not current.get("winner_name"):
        return current
    upcoming = [x for x in ms if classify_match_status(x) == "UPCOMING" and not x.get("winner_name")]
    upcoming.sort(key=lambda x: (not x.get("staged"), str(x.get("schedule_date") or ""),
                                 str(x.get("schedtime") or "") or "99:99"))
    return upcoming[0] if upcoming else current


# Match time as the umpire app shows it, reported with each sync:
# matchid -> {"match_s": playing time, "set_s": [finished sets' times], "stopped": bool, "rx": when received}
UMPIRE_CLOCKS = {}
_log_clock_cache = {}  # matchid -> (when worked out, clock)
UMPIRE_SCORING_ACTIONS = ("point", "ace", "fault", "game", "penalty")   # the app's clock starts at the first


def note_umpire_clock(match_id, clock):
    """Keep the match clock an umpire app sent with a sync (playing time, set times, stopped)."""
    if not isinstance(clock, dict):
        return
    try:
        match_ms = float(clock.get("match_ms"))
    except (TypeError, ValueError):
        return
    if not 0 <= match_ms <= 12 * 3600 * 1000:
        return
    sets = [float(x) / 1000 for x in (clock.get("set_ms") or []) if isinstance(x, (int, float)) and x >= 0][:5]
    state = manager.manual_scores.get(str(match_id)) if manager is not None else None
    if not state or not state.get("started_at"):
        return
    UMPIRE_CLOCKS[str(match_id)] = {"match_s": match_ms / 1000, "set_s": sets, "rx": time.time(),
                                    "stopped": bool(clock.get("paused")) or bool(clock.get("ended")),
                                    "started_at": state["started_at"]}   # a reset makes it stale


def _event_time(row):
    at = str(row.get("client_at") or "")
    if at:
        try:
            return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return float(row.get("received_at") or 0)


def umpire_log_clock(mid, state):
    """
    The umpire app's match clock worked out from its events, the same way the app does: from the
    first serve, leaving out suspensions (its manual pauses and start-time corrections stay on the
    phone, so an app that reports its clock is preferred).
    """
    # Worked out again when the score or status changes (a running clock moves on from "rx")
    key = (len(state.get("log") or []), state.get("status"), state.get("winner"), state.get("started_at"))
    cached = _log_clock_cache.get(mid)
    if cached and cached[0] == key:
        return cached[1]
    clock = None
    try:
        since = int(state.get("started_at") or 0) - 1      # events from before a reset are older
        rows = [r for r in get_officials().list_events(mid, 0, 5000) if int(r.get("received_at") or 0) >= since]
    except Exception:
        rows = []
    marks = []   # (time, stops the clock)
    for r in rows:
        action, data = str(r.get("action") or ""), r.get("data") or {}
        if action in UMPIRE_SCORING_ACTIONS:
            marks.append((_event_time(r), False, True))
        elif action == "status" and data.get("status") in ("suspended", "live"):
            marks.append((_event_time(r), data.get("status") == "suspended", False))
    scoring = [t for t, _, s in marks if s]
    if scoring:
        start = scoring[0]
        end = scoring[-1] if state.get("winner") else None
        until = end or time.time()
        stops, open_at = [], None
        for t, stop, _ in sorted(marks):
            if stop and open_at is None:
                open_at = t
            elif not stop and open_at is not None:
                stops.append((open_at, t))
                open_at = None
        if open_at is not None:
            stops.append((open_at, until))

        def played(a, b):
            return max(0.0, b - a - sum(max(0.0, min(b, t) - max(a, f)) for f, t in stops))

        bounds = [start]
        for i in range(1, len(state.get("sets") or []) + 1):
            last = max((e["ts"] for e in state.get("log") or [] if e.get("set") == i and e.get("ts")), default=0)
            bounds.append(min(max(last, bounds[-1]), until))
        clock = {"match_s": played(start, until), "rx": time.time(),
                 "set_s": [played(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)],
                 "stopped": bool(end) or open_at is not None}
    _log_clock_cache[mid] = (key, clock)
    return clock


def umpire_timing(mid):
    """
    (start, end, set ends) for a match scored in the umpire app or courtside, shaped so that
    end (or now) minus start is the playing time the app shows; None if it has not started.
    """
    state = manager.manual_scores.get(mid) if manager is not None else None
    if not state or not state.get("started_at"):
        return None
    reported = UMPIRE_CLOCKS.get(mid)
    if reported and reported.get("started_at") != state["started_at"]:
        reported = None
    clock = reported or umpire_log_clock(mid, state)
    now = time.time()
    if not clock:
        # Scored courtside with no app events: from the first point (or being set live)
        start = state["started_at"]
        ends = {}
        for e in state.get("log") or []:
            if e.get("set") and e.get("ts"):
                ends[e["set"]] = max(ends.get(e["set"], 0), int(e["ts"]))
        done = len(state.get("sets") or [])
        return int(start), int(state.get("ended_at") or 0), [ends[i] for i in range(1, done + 1) if i in ends]
    played = clock["match_s"] + (0 if clock["stopped"] else max(0.0, now - clock["rx"]))
    start = now - played
    set_ends, total = [], start
    for s in clock["set_s"][:len(state.get("sets") or [])]:
        total += s
        set_ends.append(int(round(total)))
    return int(round(start)), (int(now) if clock["stopped"] else 0), set_ends


def match_clock(m):
    """
    (start, end) epoch seconds of a match for the score card's match time; end is 0 while it is
    still being played and start is 0 when unknown. Matches scored in the umpire app follow the
    app's clock (from the first serve, without suspensions or the umpire's pauses); for feed
    matches it is the first score change we saw.
    """
    mid = str(m.get("matchid") or "")
    status = classify_match_status(m)
    if not mid or manager is None or (status not in ("LIVE", "COMPLETED") and "SUSPEND" not in status):
        return 0, 0
    timing = umpire_timing(mid)
    if timing:
        return timing[0], timing[1]
    # Warm-up and scheduled rows come before play starts
    not_started = ("WARM", "SCHED", "PLAN", "NOT STARTED", "UPCOMING", "STARTING")
    history = [h for h in manager.get_match_history(mid)
               if not any(k in str(h.get("matchstatus") or "").upper() for k in not_started)]
    if not history:
        return 0, 0
    start = int(history[0]["ts"] or 0)
    end = int(history[-1]["ts"] or 0) if status == "COMPLETED" else 0
    if end and not 0 < end - start < 8 * 3600:
        return 0, 0
    return start, end


@app.route('/api/v1/match/<match_id>/clock', methods=['GET'])
def match_clock_api(match_id):
    """When a match started (and ended), epoch seconds, plus the server's time - for match time on the bug."""
    m = resolve_match(matchid=match_id)
    start, end = match_clock(m) if m else (0, 0)
    return jsonify({"matchid": str(match_id), "start": start, "end": end, "now": int(time.time())})


def match_seeds(m):
    """("1", "") style seeds for each side from the LTA order of play (blank if unseeded or not linked)."""
    entries = lta_schedule.get("matches", []) if isinstance(lta_schedule, dict) else []
    key, mid = m.get("lta_key"), str(m.get("matchid") or "")
    entry = next((e for e in entries if e.get("key") == key), None) if key else None
    orientation = 1
    if entry is None:
        entry = next((e for e in entries if e.get("tt_matchid") and e.get("tt_matchid") == mid), None)
        if entry is not None:
            orientation = lta_orientation(m, entry) or 1
    if entry is None:
        return "", ""
    seeds = []
    for side in entry.get("sides", [])[:2]:
        found = []
        for p in side:
            s = str(p.get("seed") or "").strip()
            if s and s not in found:
                found.append(s)
        seeds.append("/".join(found))
    seeds += [""] * (2 - len(seeds))
    return (seeds[0], seeds[1]) if orientation == 1 else (seeds[1], seeds[0])


def set_end_times(m, start):
    """
    Epoch seconds at which each finished set ended, in order ([] if unknown). Scored here: the
    last point of each set. Feed: when the score first showed the next set (or the match ended).
    """
    mid = str(m.get("matchid") or "")
    if not mid or not start or manager is None:
        return []
    timing = umpire_timing(mid)
    if timing:
        return timing[2]
    ends = []
    finished = classify_match_status(m) == "COMPLETED"
    last_ts = 0
    for h in manager.get_match_history(mid):
        ts = int(h.get("ts") or 0)
        if ts < start:
            continue
        sets_shown = len(str(h.get("score") or "").split())
        while len(ends) < sets_shown - 1:
            ends.append(ts)          # a new set appeared: the one before it had ended
        last_ts = ts
    if finished and last_ts and len(ends) < (int(m.get("sets_played_count") or 0)):
        ends.append(last_ts)
    return ends


def gfx_match(m):
    """A copy of a match with the extra score card detail: seeds, match start/end time, set end times."""
    if not m:
        return m
    out = dict(m)
    out["seed1"], out["seed2"] = match_seeds(m)
    out["clock_start"], out["clock_end"] = match_clock(m)
    out["set_ends"] = set_end_times(m, out["clock_start"])
    return out


def gfx_matches(court=None, matchid=None):
    """{"current": match for the score card / winner, "next": match for the bumper}."""
    if matchid:
        m = gfx_match(resolve_match(matchid=matchid))
        return {"current": m, "next": m, "now": int(time.time())}
    ms = court_match_list(court)
    current = pick_court_match(ms) if ms else None
    nxt = bumper_match(ms, current)
    same = nxt is current
    current = gfx_match(current)
    # "now" lets the page correct for a playout machine whose clock is off when it runs the match time
    return {"current": current, "next": current if same else gfx_match(nxt), "now": int(time.time())}


_commentator_lock = Lock()


def _all_commentators():
    raw = manager.get_setting(COMMENTATOR_SETTING_KEY) if manager else None
    try:
        saved = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        saved = {}
    return saved if isinstance(saved, dict) else {}


def get_commentator(court):
    """The commentator lower third's text for a court: {"name", "role"} (name "" until one is typed in)."""
    c = _all_commentators().get(str(court or "").strip()) or {}
    return {"name": str(c.get("name") or "").strip(),
            "role": str(c.get("role") or "").strip() or COMMENTATOR_DEFAULT_ROLE}


@app.route('/api/v1/court/<path:court>/commentator', methods=['GET'])
def court_commentator(court):
    """The commentator name and role shown by the commentator lower third on a court."""
    return jsonify({"status": "success", "court": str(court).strip(), "commentator": get_commentator(court)})


@app.route('/api/v1/court/<path:court>/commentator', methods=['POST'])
@admin_required
def court_commentator_save(court):
    """Set the commentator lower third's text for a court (Graphics Control page). JSON or form: name, role."""
    if not manager:
        return jsonify({"error": "Settings are unavailable."}), 503
    court = str(court).strip()
    body = request.get_json(silent=True) or request.form or {}
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:80]
    role = re.sub(r"\s+", " ", str(body.get("role") or "")).strip()[:60]
    if not court:
        return jsonify({"error": "Court is required."}), 400
    with _commentator_lock:
        saved = _all_commentators()
        saved[court] = {"name": name, "role": role}
        manager.save_setting(COMMENTATOR_SETTING_KEY, json.dumps(saved))
    commentator = get_commentator(court)
    payload = {"court": court, "commentator": commentator}
    socketio.emit('gfx_text', payload, to=court_room(court))
    if normalize_court_number(court):
        socketio.emit('gfx_text', payload, to=f"courtnum_{normalize_court_number(court)}")
    return jsonify({"status": "success", **payload})


@app.route('/api/v1/court/<path:court>/gfx', methods=['GET'])
def court_gfx_data(court):
    """Data for the match graphics on a court: current match (score card, winner, player names) and
    bumper match, the commentator's name, plus the end-of-match timings (so an overlay picks up a
    change without being reloaded)."""
    style = get_gfx_style()
    return jsonify({**gfx_matches(court=court, matchid=request.args.get("matchid")),
                    "commentator": get_commentator(court),
                    "end": {k: style[k] for k in ("end_bug_hold", "end_scorecard_after")}})


@app.route('/caspar/gfx/', methods=['GET'])
def caspar_gfx():
    """
    Match bumper, score card and winner graphics for CasparCG / vMix (1920x1080, transparent).
      ?court=1                 follow a court (show/hide via /api/v1/graphics/<court>/<graphic>/show)
      ?graphic=bumper          a single graphic, for CasparCG play()/stop() (or ?play=1 to show on load)
      ?matchid=123             a specific match instead of the court's
      ?preview=bumper&sample=1 editor preview: shown at once, sample match if there is no data
    """
    court = (request.args.get("court") or '').strip()
    matchid = (request.args.get("matchid") or '').strip()
    graphic = (request.args.get("graphic") or '').strip().lower()
    preview = (request.args.get("preview") or '').strip().lower()
    data = gfx_matches(court=court, matchid=matchid) if (court or matchid) else {"current": None, "next": None}
    data["commentator"] = get_commentator(court) if court else {"name": "", "role": COMMENTATOR_DEFAULT_ROLE}
    overrides = None
    if request.args.get("style"):
        try:
            overrides = json.loads(request.args["style"])
        except (ValueError, TypeError):
            overrides = None
    response = make_response(render_template(
        "caspar_gfx.html",
        court=court, matchid=matchid,
        graphic=graphic if graphic in GFX_KINDS else "",
        preview=preview if preview in GFX_KINDS else "",
        sample=request.args.get("sample") == "1",
        autoplay=request.args.get("play") == "1",
        debug_mode=request.args.get("debug", "0") == "1",
        data=data, sample_match=SAMPLE_MATCH,
        style=get_gfx_style(overrides), fonts=GFX_FONTS, fonts_url=gfx_fonts_url(),
        logo_url=get_gfx_bumper_url(),
        graphics_state=get_graphics_state(court) if court else {},
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/caspar/gfx/editor', methods=['GET', 'POST'])
@admin_required
def gfx_editor():
    """Look of the bumper, score card and winner graphics, and the bumper image, with a live preview."""
    message = error = None
    if request.method == 'POST':
        action = request.form.get('form_name') or ''
        if not manager:
            error = "Database not ready yet - try again shortly."
        elif action == 'reset':
            manager.save_setting(GFX_STYLE_SETTING_KEY, "")
            message = "Graphics style reset to defaults."
        elif action == 'remove_image':
            manager.delete_media(GFX_BUMPER_MEDIA_NAME)
            message = "Bumper image removed - the graphics use the bug logo instead."
        else:
            ok, msg = save_gfx_style_from_form(request.form)
            message, error = (msg, None) if ok else (None, msg)
            upload = request.files.get('bumper_image')
            if ok and upload and upload.filename:
                ok, msg = save_gfx_bumper_upload(upload)
                message, error = (f"{message} {msg}", None) if ok else (None, msg)

    courts = sorted({str(m.get("court") or '').strip() for m in (manager.get_latest_data() if manager else [])} - {''})
    has_image = bool(manager and manager.get_media_version(GFX_BUMPER_MEDIA_NAME))
    response = make_response(render_template(
        'gfx_editor.html', style=get_gfx_style(), fonts=GFX_FONTS, courts=courts,
        logo_url=get_gfx_bumper_url(), has_image=has_image,
        preview_court=(request.args.get("court") or '').strip(),
        message=message, error=error,
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/caspar/scoreboard/', methods=['GET'])
def caspar_scoreboard():
    """
    Scoreboard overlay for CasparCG / vMix.
    Behaviour:
      - If ?matchid=XXX → use that match (if found).
      - Else if exactly ONE live match → use that.
      - Else if multiple or none → fall back to first live, then first overall.
    """
    matchid = request.args.get("matchid")
    debug_mode = request.args.get("debug", "0") == "1"

    # Slightly more forgiving: show *something* if possible.
    match_data = resolve_match(matchid, auto_single_live=True, fallback_any=True)

    return render_template(
        "scoreboard.html",
        match_data=match_data,
        debug_mode=debug_mode
    )


# ====================================================================
# Per-court graphics page + show/hide control API
# ====================================================================

GRAPHIC_NAMES = ("bug", "lower_third", "winner", "bumper", "scorecard", "clock", "player1", "player2", "commentator")
GRAPHIC_ACTIONS = ("show", "hide")
# "clock" = match time on the bug; until a court switches it, it follows the bug editor's setting
GRAPHICS_DEFAULT = {"bug": True, "lower_third": False, "winner": False, "bumper": False, "scorecard": False,
                    "clock": False, "player1": False, "player2": False, "commentator": False}
# These share the bottom of the screen: showing one takes the others off
GRAPHICS_BOTTOM = ("lower_third", "winner", "bumper", "scorecard", "player1", "player2", "commentator")
GRAPHICS_STATE = {}  # court -> {graphic: visible}


def graphics_defaults():
    return {**GRAPHICS_DEFAULT, "clock": bool(get_bug_style().get("show_match_time"))}


def get_graphics_state(court):
    defaults = graphics_defaults()
    with state_lock:
        return {**defaults, **GRAPHICS_STATE.get(court, {})}


@app.route('/api/v1/graphics/<path:court>/<graphic>/<action>', methods=['GET', 'POST'])
def graphics_command(court, graphic, action):
    """
    Show/hide a graphic on a court's graphics page (/caspar/court/).
    GET or POST e.g. /api/v1/graphics/LTA-OC-1/lower_third/show
    Graphics: bug, lower_third, winner, bumper, scorecard, clock (match time on the bug), player1 /
    player2 (one side's name lower third), commentator (name set on /control). Actions: show, hide.
    Showing a bottom graphic (lower third, winner, bumper, score card, player / commentator names)
    hides the others.
    """
    court = str(court).strip()
    graphic = graphic.strip().lower()
    action = action.strip().lower()

    if graphic not in GRAPHIC_NAMES:
        return jsonify({"error": f"Unknown graphic '{graphic}'. Use one of: {', '.join(GRAPHIC_NAMES)}."}), 400
    if action not in GRAPHIC_ACTIONS:
        return jsonify({"error": f"Unknown action '{action}'. Use 'show' or 'hide'."}), 400
    if not court:
        return jsonify({"error": "Court is required."}), 400

    defaults = graphics_defaults()
    with state_lock:
        # Only what has been switched on this court is kept; the rest follows the defaults
        # (so the clock keeps following the bug editor until someone switches it here)
        stored = dict(GRAPHICS_STATE.get(court, {}))
        if action == "show" and graphic in GRAPHICS_BOTTOM:
            stored.update({g: False for g in GRAPHICS_BOTTOM})
        stored[graphic] = (action == "show")
        GRAPHICS_STATE[court] = stored
        state = {**defaults, **stored}

    payload = {"court": court, "graphic": graphic, "action": action, "state": state}
    # Court pages subscribe by full court name or by number (the page checks "court" itself)
    socketio.emit('graphic_command', payload, to=court_room(court))
    if normalize_court_number(court):
        socketio.emit('graphic_command', payload, to=f"courtnum_{normalize_court_number(court)}")

    return jsonify({"status": "success", "court": court, "graphic": graphic,
                    "action": action, "state": state})


@app.route('/api/v1/court/<path:court>/next', methods=['GET', 'POST'])
def court_next_match(court):
    """
    End the result hold on a court so it moves straight on to its next match.
    GET works too, for vMix shortcuts / Stream Deck: /api/v1/court/LTA-OC-1/next
    """
    if manager is None:
        return jsonify({"error": "Cache manager not initialized."}), 503
    court = str(court).strip()
    held = [m for m in manager.get_latest_data() if str(m.get("court") or "").strip() == court and result_on_hold(m)]
    released_results.update(str(m.get("matchid")) for m in held)
    if held:
        manager.broadcast_matches([str(m.get("matchid")) for m in held])
    now_on = resolve_match(court=court)
    return jsonify({"status": "success", "court": court, "released": [str(m.get("matchid")) for m in held],
                    "now_showing": str(now_on.get("matchid")) if now_on else ""})


@app.route('/api/v1/graphics/<path:court>', methods=['GET'])
def graphics_state(court):
    """Current visibility state of all graphics on a court's graphics page."""
    court = str(court).strip()
    return jsonify({"status": "success", "court": court, "state": get_graphics_state(court)})


@app.route('/caspar/court/', methods=['GET'])
def caspar_court_page():
    """
    Single overlay page per court for CasparCG/vMix: score bug, lower-third
    (names + flags) and winner graphic, controlled via /api/v1/graphics/...
    The bug auto-hides and the winner graphic auto-shows when the current
    match gains a winner.
    """
    court = (request.args.get("court") or '').strip()
    debug_mode = request.args.get("debug", "0") == "1"

    match_data = resolve_match(court=court, auto_single_live=True, fallback_any=False) if court else None

    return render_template(
        "caspar_court.html",
        court=court,
        match_data=match_data,
        debug_mode=debug_mode,
        # ?preview=1: a copy on the control page; it follows the state but never sends commands itself
        preview=request.args.get("preview") == "1",
        bug_style=get_bug_style(),
        graphics_state=get_graphics_state(court),
        end_timing={k: get_gfx_style()[k] for k in ("end_bug_hold", "end_scorecard_after")},
    )


def control_court_list():
    """Courts for the graphics control index: stream (pinned) courts first, then the rest in court order."""
    courts = set()
    if manager is not None:
        courts = {str(m.get("court") or "").strip() for m in manager.get_latest_data() if m.get("court")}
    pinned = [c for c in pinned_courts_for_display() if c in courts]
    return pinned + sorted((c for c in courts if c and c not in pinned), key=court_sort_key)


@app.route('/control')
@app.route('/control/')
@admin_required
def graphics_control_index():
    """Pick a court to control its graphics (for vMix or any player showing /caspar/court/)."""
    from urllib.parse import quote
    base = request.host_url.rstrip('/')
    courts = [{"court": c, "control": f"/control/{quote(c, safe='')}",
               "overlay": f"{base}/caspar/court/?court={quote(c, safe='')}"} for c in control_court_list()]
    response = make_response(render_template('graphics_control_index.html', courts=courts))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/control/<path:court>')
@admin_required
def graphics_control(court):
    """Show/hide buttons for one court's graphics, with a live preview of its /caspar/court/ page."""
    court = str(court).strip()
    response = make_response(render_template(
        'graphics_control.html',
        court=court,
        base=request.host_url.rstrip('/'),
        graphics_state=get_graphics_state(court),
        data={**gfx_matches(court=court), "commentator": get_commentator(court)},
        bug_bottom=str(get_bug_style().get("corner") or "").startswith("bottom"),
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


# ====================================================================
# SocketIO Handlers
# ====================================================================

@socketio.on('connect')
def test_connect():
    """Lightweight connect: clients declare what they need via 'subscribe' / 'subscribe_all'."""
    print(f"Client connected: {request.sid}")


@socketio.on('subscribe')
def handle_subscribe(data):
    """
    Overlay subscription: join per-match and/or per-court rooms so this client
    only receives 'match_update' events for its own match/court.
    Payload: { matchid: "...", court: "..." } (either or both).
    Replies immediately with a snapshot of the requested match.
    """
    data = data or {}
    matchid = str(data.get('matchid') or '').strip()
    court = str(data.get('court') or '').strip()

    # Join exactly ONE room to avoid duplicate events: the court room when the
    # court is known (also catches the next match on the same court), else the
    # specific match room. A court given by full name ("LTA-IC-6") follows that court;
    # one given only as a number ("6", as in most vMix/Caspar URLs) follows whichever
    # match that number shows on the vMix feed.
    if court:
        known = manager is not None and any(
            str(m.get('court') or '').strip().lower() == court.lower() for m in manager.get_latest_data())
        number = normalize_court_number(court)
        join_room(court_room(court) if known or not number else f"courtnum_{number}")
    elif matchid:
        join_room(f"match_{matchid}")

    print(f"Client {request.sid} subscribed to match='{matchid}' court='{court}'")

    if manager and (matchid or court):
        try:
            snapshot = None
            if matchid:
                snapshot = resolve_match(matchid=matchid)
            if snapshot is None and court:
                snapshot = resolve_match(court=court, auto_single_live=True, fallback_any=True)

            if snapshot:
                emit('match_update', {
                    "timestamp": datetime.now().strftime('%H:%M:%S'),
                    "match": snapshot
                })
        except Exception as e:
            print(f"Error sending subscribe snapshot to {request.sid}: {e}")


@socketio.on('subscribe_all')
def handle_subscribe_all(_data=None):
    """
    Dashboard subscription: joins the 'dashboard' room for full live_updates
    broadcasts and the clock heartbeat. Replies with a full snapshot.
    """
    join_room('dashboard')
    print(f"Client {request.sid} subscribed to dashboard (all matches)")

    if manager:
        try:
            all_matches = manager.get_latest_data()
            emit('live_updates', {
                "timestamp": datetime.now().strftime('%H:%M:%S'),
                "live_matches": all_matches
            })
        except Exception as e:
            print(f"Error sending dashboard snapshot to {request.sid}: {e}")


@socketio.on('test_update_request')
def handle_test_update(data):
    """Responds to the test button click by sending a dummy live update to all clients (admin only)."""
    if not session.get('admin_authenticated'):
        print(f"Ignored test_update_request from {request.sid}: not signed in as admin.")
        return
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Received test update request from client. Emitting test update.")

    # Construct a simple, distinct test message to confirm the path works
    test_update_data = {
        "timestamp": datetime.now().strftime('%H:%M:%S (TEST)'),
        "live_matches": [
            {
                "matchid": "TEST_001",
                "matchname": "TEST MATCH - FORCE UPDATE",
                "matchstatus": "(TESTING)",
                # Note: Test data uses 00 for zero and AD for advantage
                "player1": "Test Player A",
                "player2": "Test Player B",
                "game1": "AD",
                "game2": "00",
                "court": "TEST COURT 99",
                "winner_name": "",
                "schedtime": "Starting at 10:00",
                "is_plan": 1
            }
        ]
    }

    # Emit the test data to dashboard clients
    socketio.emit('live_updates', test_update_data, to='dashboard')


@socketio.on('disconnect')
def test_disconnect():
    print(f"Client disconnected: {request.sid}")


# ====================================================================
# Main Execution Block
# ====================================================================
def main():
    """Starts the scraper thread and the Flask web server using SocketIO."""
    # 1. Start background scraper loop unless explicitly disabled
    if ENABLE_SCRAPER:
        scraper_thread = Thread(target=continuous_scraper_loop, daemon=True)
        scraper_thread.start()
        print("Background scraper started in a separate thread.")
    else:
        print("Background scraper disabled (ENABLE_SCRAPER=false).")

    # 2. Start the Flask web server with SocketIO
    print("\n--- Starting Flask API Server with SocketIO ---")
    print(f"   Web/Help Address: http://0.0.0.0:{SERVER_PORT}/")

    # With eventlet as the async_mode, this is now a production-capable server.
    socketio.run(app, host='0.0.0.0', port=SERVER_PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nScraper and API shutting down...")
        if manager:
            manager.close()
