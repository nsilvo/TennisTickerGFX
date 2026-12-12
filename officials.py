"""
File: officials.py
Description: Umpire / scorer accounts for the scoring apps: officials, their devices and
             sign-in tokens, court/match assignments, one-scorer-per-match leases and the
             scoring event log (audit trail + idempotent app sync).
             Works on the app's shared DB connection (SQLite or Postgres) through
             manager.db_lock, like the rest of server.py.
"""
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

ROLES = ("umpire", "scorer", "referee")
ROLE_LABELS = {
    "umpire": "Umpire · assigned courts/matches only",
    "scorer": "Scorer · any match (courtside / commentary)",
    "referee": "Referee · any match, can take over and reopen",
}
ACCESS_TTL = 15 * 60               # app access token
REFRESH_TTL = 30 * 24 * 3600       # app refresh token (rotated on every use)
REFRESH_RETRY_GRACE = 120          # seconds the previous refresh token still works (lost reply)
WEB_SESSION_TTL = 12 * 3600        # browser sign-in (matches the Flask session lifetime)
ENROL_TTL = 24 * 3600              # one-time enrolment code
LEASE_TTL = 120                    # seconds a scoring lease lasts without renewal
MAX_PIN_FAILURES = 5
PIN_LOCK_SECONDS = 15 * 60
PIN_LENGTH = 6
# Enrolment codes: no 0/O/1/I/L so they can be read out or typed from a printout
ENROL_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def _now():
    return int(time.time())


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


def normalise_code(code):
    return "".join(ch for ch in str(code or "").upper() if ch in ENROL_ALPHABET)


def valid_pin(pin):
    pin = str(pin or "")
    return len(pin) == PIN_LENGTH and pin.isdigit()


def today():
    return datetime.now().strftime("%Y-%m-%d")


class AuthError(Exception):
    """Sign-in failure with an HTTP status and a message safe to show the user."""
    def __init__(self, message, status=401, code="auth"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


class OfficialsStore:
    """All officials data, on the app DB (manager.conn guarded by manager.db_lock)."""

    def __init__(self, manager):
        self.m = manager
        self.create_tables()

    # ------------------------------------------------------------------
    # DB helpers
    # ------------------------------------------------------------------
    @property
    def ph(self):
        return "?" if self.m.param_style == "sqlite" else "%s"

    def _sql(self, sql):
        return sql.replace("?", self.ph)

    def _exec(self, sql, params=(), fetch=None, commit=False):
        """Run one statement under the DB lock. fetch: None, 'one' or 'all' (rows as dicts)."""
        with self.m.db_lock:
            cur = self.m.conn.cursor()
            try:
                cur.execute(self._sql(sql), params)
                result = None
                if fetch:
                    cols = [d[0] for d in cur.description] if cur.description else []
                    if fetch == "one":
                        row = cur.fetchone()
                        result = dict(zip(cols, row)) if row else None
                    else:
                        result = [dict(zip(cols, r)) for r in cur.fetchall()]
                if commit:
                    self.m.conn.commit()
                return result
            except Exception:
                try:
                    self.m.conn.rollback()
                except Exception:
                    pass
                raise

    def create_tables(self):
        statements = [
            """CREATE TABLE IF NOT EXISTS officials (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE,
                name TEXT,
                role TEXT,
                pin_hash TEXT,
                active INTEGER,
                enrol_hash TEXT,
                enrol_expires INTEGER,
                failed_attempts INTEGER,
                locked_until INTEGER,
                created_at INTEGER,
                last_seen INTEGER
            )""",
            """CREATE TABLE IF NOT EXISTS official_devices (
                id TEXT PRIMARY KEY,
                official_id TEXT,
                kind TEXT,
                name TEXT,
                platform TEXT,
                app_version TEXT,
                status TEXT,
                access_hash TEXT,
                access_expires INTEGER,
                refresh_hash TEXT,
                prev_refresh_hash TEXT,
                refresh_expires INTEGER,
                revoked INTEGER,
                created_at INTEGER,
                last_seen INTEGER,
                last_ip TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_official_devices_access ON official_devices (access_hash)",
            "CREATE INDEX IF NOT EXISTS idx_official_devices_refresh ON official_devices (refresh_hash)",
            """CREATE TABLE IF NOT EXISTS official_assignments (
                id TEXT PRIMARY KEY,
                official_id TEXT,
                day TEXT,
                court TEXT,
                matchid TEXT,
                created_at INTEGER
            )""",
            """CREATE TABLE IF NOT EXISTS match_leases (
                matchid TEXT PRIMARY KEY,
                holder TEXT,
                holder_name TEXT,
                official_id TEXT,
                acquired_at INTEGER,
                renewed_at INTEGER,
                expires_at INTEGER,
                takeover_holder TEXT,
                takeover_name TEXT,
                takeover_at INTEGER
            )""",
            """CREATE TABLE IF NOT EXISTS scoring_events (
                event_key TEXT PRIMARY KEY,
                matchid TEXT,
                srv_seq INTEGER,
                source TEXT,
                official_id TEXT,
                official_name TEXT,
                device_id TEXT,
                client_seq INTEGER,
                client_at TEXT,
                received_at INTEGER,
                ip TEXT,
                action TEXT,
                data TEXT,
                result TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_scoring_events_match ON scoring_events (matchid, srv_seq)",
            "CREATE INDEX IF NOT EXISTS idx_scoring_events_action ON scoring_events (action, matchid)",
        ]
        with self.m.db_lock:
            cur = self.m.conn.cursor()
            for sql in statements:
                cur.execute(sql)
            self.m.conn.commit()
            # Columns added after the first release (audit chain, request signing)
            for table, column, kind in (("scoring_events", "received_ms", "BIGINT"),
                                        ("scoring_events", "prev_hash", "TEXT"),
                                        ("scoring_events", "hash", "TEXT"),
                                        ("scoring_events", "signed", "INTEGER"),
                                        ("official_devices", "signing_key", "TEXT"),
                                        ("official_devices", "refreshed_at", "INTEGER")):
                try:
                    if self.m.param_style == "sqlite":
                        cols = [r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()]
                        if column not in cols:
                            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                    else:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}")
                    self.m.conn.commit()
                except Exception as e:
                    print(f"officials: could not add {table}.{column}: {e}")
                    try:
                        self.m.conn.rollback()
                    except Exception:
                        pass

    # ------------------------------------------------------------------
    # Officials
    # ------------------------------------------------------------------
    def list_officials(self):
        return self._exec("SELECT * FROM officials ORDER BY active DESC, name", fetch="all")

    def get_official(self, official_id):
        return self._exec("SELECT * FROM officials WHERE id=?", (official_id,), fetch="one")

    def get_by_username(self, username):
        return self._exec("SELECT * FROM officials WHERE username=?",
                          (str(username or "").strip().lower(),), fetch="one")

    def create_official(self, name, username, role):
        name = str(name or "").strip()
        username = "".join(ch for ch in str(username or "").strip().lower() if ch.isalnum() or ch in "._-")
        if not name:
            raise ValueError("Enter the official's name.")
        if not username:
            raise ValueError("Enter a username (letters, digits, . _ -).")
        if role not in ROLES:
            raise ValueError("Choose a role.")
        if self.get_by_username(username):
            raise ValueError(f"Username '{username}' is already used.")
        official_id = _new_id("off")
        self._exec("""INSERT INTO officials (id, username, name, role, pin_hash, active, enrol_hash, enrol_expires,
                      failed_attempts, locked_until, created_at, last_seen)
                      VALUES (?, ?, ?, ?, '', 1, '', 0, 0, 0, ?, 0)""",
                   (official_id, username, name, role, _now()), commit=True)
        return official_id, self.new_enrolment_code(official_id)

    def new_enrolment_code(self, official_id):
        """Issue a one-time code (valid ENROL_TTL) used to set the PIN on a device or browser."""
        raw = "".join(secrets.choice(ENROL_ALPHABET) for _ in range(8))
        self._exec("UPDATE officials SET enrol_hash=?, enrol_expires=?, failed_attempts=0, locked_until=0 WHERE id=?",
                   (_hash_token(raw), _now() + ENROL_TTL, official_id), commit=True)
        return f"{raw[:4]}-{raw[4:]}"

    def update_official(self, official_id, **fields):
        allowed = {k: v for k, v in fields.items() if k in ("name", "role", "active")}
        if "role" in allowed and allowed["role"] not in ROLES:
            raise ValueError("Unknown role.")
        if not allowed:
            return
        sets = ", ".join(f"{k}=?" for k in allowed)
        self._exec(f"UPDATE officials SET {sets} WHERE id=?", (*allowed.values(), official_id), commit=True)
        if allowed.get("active") == 0:
            self.revoke_official_devices(official_id)

    def unlock_official(self, official_id):
        self._exec("UPDATE officials SET failed_attempts=0, locked_until=0 WHERE id=?", (official_id,), commit=True)

    def delete_official(self, official_id):
        self.revoke_official_devices(official_id)
        self._exec("DELETE FROM official_assignments WHERE official_id=?", (official_id,), commit=True)
        self._exec("DELETE FROM officials WHERE id=?", (official_id,), commit=True)

    def _check_lock(self, off):
        if not off or not off.get("active"):
            raise AuthError("Unknown or disabled account.")
        if (off.get("locked_until") or 0) > _now():
            mins = max(1, ((off["locked_until"] - _now()) + 59) // 60)
            raise AuthError(f"Too many wrong PINs. Try again in {mins} min or ask the admin to unlock.", 429, "locked")

    def _record_failure(self, off):
        failures = (off.get("failed_attempts") or 0) + 1
        locked = _now() + PIN_LOCK_SECONDS if failures >= MAX_PIN_FAILURES else 0
        self._exec("UPDATE officials SET failed_attempts=?, locked_until=? WHERE id=?",
                   (0 if locked else failures, locked, off["id"]), commit=True)
        if locked:
            raise AuthError("Too many wrong PINs. The account is locked for 15 minutes.", 429, "locked")
        left = MAX_PIN_FAILURES - failures
        raise AuthError(f"Wrong username or PIN ({left} attempt{'s' if left != 1 else ''} left).")

    def verify_pin(self, username, pin):
        off = self.get_by_username(username)
        if off is None:
            # Same work and message as a wrong PIN so usernames can't be probed
            check_password_hash(generate_password_hash("000000"), str(pin or ""))
            raise AuthError("Wrong username or PIN.")
        self._check_lock(off)
        if not off.get("pin_hash"):
            raise AuthError("This account has no PIN yet - sign in with the enrolment code from the admin.",
                            401, "needs_enrolment")
        if not check_password_hash(off["pin_hash"], str(pin or "")):
            self._record_failure(off)
        self._exec("UPDATE officials SET failed_attempts=0, locked_until=0, last_seen=? WHERE id=?",
                   (_now(), off["id"]), commit=True)
        return self.get_official(off["id"])

    def enrol(self, code, pin):
        """Redeem an enrolment code and set the PIN. Returns the official."""
        code = normalise_code(code)
        if len(code) != 8:
            raise AuthError("Enter the 8-character enrolment code.", 400, "bad_code")
        if not valid_pin(pin):
            raise AuthError(f"The PIN must be {PIN_LENGTH} digits.", 400, "bad_pin")
        if len(set(str(pin))) == 1 or str(pin) in ("123456", "654321", "012345"):
            raise AuthError("That PIN is too easy to guess - choose another.", 400, "weak_pin")
        off = self._exec("SELECT * FROM officials WHERE enrol_hash=?", (_hash_token(code),), fetch="one")
        if off is None or (off.get("enrol_expires") or 0) < _now():
            raise AuthError("That enrolment code is wrong or has expired - ask the admin for a new one.")
        self._check_lock(off)
        self._exec("""UPDATE officials SET pin_hash=?, enrol_hash='', enrol_expires=0, failed_attempts=0,
                      locked_until=0, last_seen=? WHERE id=?""",
                   (generate_password_hash(str(pin)), _now(), off["id"]), commit=True)
        # A new PIN signs out every device that used the old one
        self.revoke_official_devices(off["id"])
        return self.get_official(off["id"])

    # ------------------------------------------------------------------
    # Devices and tokens
    # ------------------------------------------------------------------
    def create_device(self, official_id, kind, info=None, ip=""):
        """kind: 'app' (gets access + refresh tokens) or 'web' (browser session). Returns (device_id, tokens)."""
        info = info or {}
        device_id = _new_id("dev")
        now = _now()
        tokens = {}
        access_hash = refresh_hash = ""
        access_exp = refresh_exp = 0
        signing_key = ""
        if kind == "app":
            # Per-device key: the app signs every sync request with it (HMAC-SHA256), so each
            # scoring event in the audit log is provably from this device and unaltered in transit
            signing_key = secrets.token_urlsafe(32)
            tokens = {"access_token": "at_" + secrets.token_urlsafe(32),
                      "refresh_token": "rt_" + secrets.token_urlsafe(32),
                      "access_expires_in": ACCESS_TTL, "refresh_expires_in": REFRESH_TTL,
                      "signing_key": signing_key}
            access_hash, refresh_hash = _hash_token(tokens["access_token"]), _hash_token(tokens["refresh_token"])
            access_exp, refresh_exp = now + ACCESS_TTL, now + REFRESH_TTL
        else:
            refresh_exp = now + WEB_SESSION_TTL
        self._exec("""INSERT INTO official_devices (id, official_id, kind, name, platform, app_version, status,
                      access_hash, access_expires, refresh_hash, prev_refresh_hash, refresh_expires, revoked,
                      created_at, last_seen, last_ip, signing_key)
                      VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, '', ?, 0, ?, ?, ?, ?)""",
                   (device_id, official_id, kind, str(info.get("name") or "")[:80],
                    str(info.get("platform") or ("web" if kind == "web" else ""))[:40],
                    str(info.get("app_version") or "")[:40],
                    access_hash, access_exp, refresh_hash, refresh_exp, now, now, ip[:64], signing_key), commit=True)
        return device_id, tokens

    def refresh(self, refresh_token, ip=""):
        """Rotate an app's tokens. Re-use of an already-rotated token revokes the device (stolen token)."""
        h = _hash_token(str(refresh_token or ""))
        dev = self._exec("SELECT * FROM official_devices WHERE refresh_hash=? AND kind='app'", (h,), fetch="one")
        retry = False
        if dev is None:
            stolen = self._exec("SELECT * FROM official_devices WHERE prev_refresh_hash=? AND kind='app'",
                                (h,), fetch="one")
            if stolen and (stolen.get("refreshed_at") or 0) > 0 \
                    and _now() - stolen["refreshed_at"] <= REFRESH_RETRY_GRACE:
                # The app retried a refresh whose reply it never got (dropped connection courtside):
                # the tokens from that refresh were never used, so issue new ones rather than treat
                # it as a stolen token. Using the new access token closes this window.
                dev, retry = stolen, True
            elif stolen:
                self.revoke_device(stolen["id"])
                raise AuthError("This sign-in was used on another device and has been revoked. Sign in again.",
                                401, "revoked")
            else:
                raise AuthError("Signed out - sign in again.", 401, "expired")
        if dev.get("revoked") or (dev.get("refresh_expires") or 0) < _now():
            raise AuthError("Signed out - sign in again.", 401, "expired")
        off = self.get_official(dev["official_id"])
        if not off or not off.get("active"):
            raise AuthError("This account is disabled.", 401, "disabled")
        access, new_refresh = "at_" + secrets.token_urlsafe(32), "rt_" + secrets.token_urlsafe(32)
        now = _now()
        # On a retry the previous token stays the one that may be re-presented (the lost reply's tokens die)
        self._exec(f"""UPDATE official_devices SET access_hash=?, access_expires=?,
                      {'' if retry else 'prev_refresh_hash=refresh_hash, refreshed_at=' + str(now) + ','}
                      refresh_hash=?, refresh_expires=?, last_seen=?, last_ip=? WHERE id=?""",
                   (_hash_token(access), now + ACCESS_TTL, _hash_token(new_refresh), now + REFRESH_TTL, now,
                    ip[:64], dev["id"]), commit=True)
        return dev["id"], off, {"access_token": access, "refresh_token": new_refresh,
                                "access_expires_in": ACCESS_TTL, "refresh_expires_in": REFRESH_TTL}

    def authenticate_access(self, access_token, ip=""):
        """(official, device) for a valid app access token, else AuthError."""
        token = str(access_token or "")
        if not token.startswith("at_"):
            raise AuthError("Sign in required.", 401, "no_token")
        dev = self._exec("SELECT * FROM official_devices WHERE access_hash=? AND kind='app'",
                         (_hash_token(token),), fetch="one")
        if dev is None or dev.get("revoked"):
            raise AuthError("Signed out - sign in again.", 401, "revoked")
        if (dev.get("access_expires") or 0) < _now():
            raise AuthError("Access token expired - refresh it.", 401, "token_expired")
        if dev.get("refreshed_at"):
            # The device has its new tokens: an older refresh token is no longer a lost-reply retry
            self._exec("UPDATE official_devices SET refreshed_at=0 WHERE id=?", (dev["id"],), commit=True)
        return self._device_official(dev, ip)

    def authenticate_web(self, device_id, ip=""):
        """(official, device) for a browser session's device id, else AuthError."""
        dev = self._exec("SELECT * FROM official_devices WHERE id=? AND kind='web'", (str(device_id or ""),),
                         fetch="one")
        if dev is None or dev.get("revoked") or (dev.get("refresh_expires") or 0) < _now():
            raise AuthError("Signed out - sign in again.", 401, "revoked")
        return self._device_official(dev, ip)

    def _device_official(self, dev, ip):
        off = self.get_official(dev["official_id"])
        if not off or not off.get("active"):
            raise AuthError("This account is disabled.", 401, "disabled")
        now = _now()
        if now - (dev.get("last_seen") or 0) >= 30:   # don't write on every request
            self._exec("UPDATE official_devices SET last_seen=?, last_ip=? WHERE id=?", (now, ip[:64], dev["id"]),
                       commit=True)
            self._exec("UPDATE officials SET last_seen=? WHERE id=?", (now, off["id"]), commit=True)
        return off, dev

    def update_device_status(self, device_id, status):
        """Battery / signal / app version reported by the app with each sync."""
        if not isinstance(status, dict):
            return
        clean = {k: status[k] for k in ("battery", "charging", "signal", "network", "queue")
                 if k in status and isinstance(status[k], (int, float, str, bool))}
        params = [json.dumps(clean)]
        sql = "UPDATE official_devices SET status=?"
        if status.get("app_version"):
            sql += ", app_version=?"
            params.append(str(status["app_version"])[:40])
        self._exec(sql + " WHERE id=?", (*params, device_id), commit=True)

    def revoke_device(self, device_id):
        self._exec("UPDATE official_devices SET revoked=1, access_hash='', refresh_hash='' WHERE id=?",
                   (device_id,), commit=True)
        self._exec("DELETE FROM match_leases WHERE holder=?", (device_id,), commit=True)

    def revoke_official_devices(self, official_id):
        for dev in self._exec("SELECT id FROM official_devices WHERE official_id=? AND revoked=0",
                              (official_id,), fetch="all"):
            self.revoke_device(dev["id"])

    def list_devices(self, include_revoked=False, since_days=14):
        cutoff = _now() - since_days * 86400
        sql = """SELECT d.*, o.name AS official_name, o.username FROM official_devices d
                 LEFT JOIN officials o ON o.id = d.official_id WHERE d.last_seen >= ?"""
        if not include_revoked:
            sql += " AND d.revoked = 0"
        rows = self._exec(sql + " ORDER BY d.last_seen DESC", (cutoff,), fetch="all")
        for r in rows:
            try:
                r["status"] = json.loads(r.get("status") or "{}")
            except ValueError:
                r["status"] = {}
        return rows

    # ------------------------------------------------------------------
    # Assignments
    # ------------------------------------------------------------------
    def add_assignment(self, official_id, day="", court="", matchid=""):
        court, matchid, day = str(court or "").strip(), str(matchid or "").strip(), str(day or "").strip()
        if not court and not matchid:
            raise ValueError("Give a court or a match id.")
        if day:
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                raise ValueError("Day must be YYYY-MM-DD (or blank for every day).")
        self._exec("""INSERT INTO official_assignments (id, official_id, day, court, matchid, created_at)
                      VALUES (?, ?, ?, ?, ?, ?)""", (_new_id("asg"), official_id, day, court, matchid, _now()),
                   commit=True)

    def remove_assignment(self, assignment_id):
        self._exec("DELETE FROM official_assignments WHERE id=?", (assignment_id,), commit=True)

    def list_assignments(self, official_id=None):
        if official_id:
            return self._exec("SELECT * FROM official_assignments WHERE official_id=? ORDER BY day, court, matchid",
                              (official_id,), fetch="all")
        return self._exec("SELECT * FROM official_assignments ORDER BY day, court, matchid", fetch="all")

    def assignments_today(self, official_id):
        day = today()
        return [a for a in self.list_assignments(official_id) if a["day"] in ("", day)]

    # ------------------------------------------------------------------
    # Leases (one scoring device per match)
    # ------------------------------------------------------------------
    def get_lease(self, matchid):
        lease = self._exec("SELECT * FROM match_leases WHERE matchid=?", (str(matchid),), fetch="one")
        if lease and (lease.get("expires_at") or 0) < _now():
            return None
        return lease

    def list_leases(self):
        return self._exec("SELECT * FROM match_leases WHERE expires_at >= ? ORDER BY matchid", (_now(),),
                          fetch="all")

    def claim_lease(self, matchid, holder, holder_name, official_id, force=False):
        """
        Take or renew the lease. Returns (ok, lease). Not ok when another holder has a live lease
        (unless force). A pending takeover request by `holder` on a free lease is cleared.
        """
        matchid, now = str(matchid), _now()
        with self.m.db_lock:
            cur = self.m.conn.cursor()
            try:
                cur.execute(self._sql("SELECT holder, acquired_at, expires_at, takeover_holder FROM match_leases "
                                      "WHERE matchid=?"), (matchid,))
                row = cur.fetchone()
                if row and row[0] != holder and (row[2] or 0) >= now and not force:
                    self.m.conn.commit()
                    return False, self.get_lease_unlocked(cur, matchid)
                acquired = row[1] if row and row[0] == holder and (row[2] or 0) >= now else now
                keep_takeover = row and row[0] == holder and row[3] and row[3] != holder
                if row:
                    cur.execute(self._sql("""UPDATE match_leases SET holder=?, holder_name=?, official_id=?,
                        acquired_at=?, renewed_at=?, expires_at=?""" + (
                        "" if keep_takeover else ", takeover_holder='', takeover_name='', takeover_at=0") +
                        " WHERE matchid=?"), (holder, holder_name, official_id, acquired, now, now + LEASE_TTL,
                                              matchid))
                else:
                    cur.execute(self._sql("""INSERT INTO match_leases (matchid, holder, holder_name, official_id,
                        acquired_at, renewed_at, expires_at, takeover_holder, takeover_name, takeover_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 0)"""),
                                (matchid, holder, holder_name, official_id, acquired, now, now + LEASE_TTL))
                self.m.conn.commit()
                return True, self.get_lease_unlocked(cur, matchid)
            except Exception:
                try:
                    self.m.conn.rollback()
                except Exception:
                    pass
                raise

    def get_lease_unlocked(self, cur, matchid):
        cur.execute(self._sql("SELECT * FROM match_leases WHERE matchid=?"), (matchid,))
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    def request_takeover(self, matchid, holder, holder_name):
        self._exec("""UPDATE match_leases SET takeover_holder=?, takeover_name=?, takeover_at=?
                      WHERE matchid=? AND holder<>?""", (holder, holder_name, _now(), str(matchid), holder),
                   commit=True)
        return self.get_lease(matchid)

    def release_lease(self, matchid, holder=None):
        """Hand the match back (holder only), or clear it (holder=None, admin/referee)."""
        if holder is None:
            self._exec("DELETE FROM match_leases WHERE matchid=?", (str(matchid),), commit=True)
        else:
            self._exec("DELETE FROM match_leases WHERE matchid=? AND holder=?", (str(matchid), holder), commit=True)

    # ------------------------------------------------------------------
    # Scoring event log
    # ------------------------------------------------------------------
    def event_seen(self, event_key):
        return self._exec("SELECT event_key, srv_seq, result FROM scoring_events WHERE event_key=?",
                          (event_key,), fetch="one")

    # ---- tamper-evident chain -------------------------------------------------
    # Each match's events form a hash chain: hash = HMAC-SHA256(audit_key, prev_hash + canonical event).
    # Editing, deleting or reordering any stored event breaks every later hash, and without the
    # audit key (server environment, not in the database) the chain can't be recomputed to hide it.
    CHAIN_FIELDS = ("event_key", "matchid", "srv_seq", "source", "official_id", "official_name", "device_id",
                    "client_seq", "client_at", "received_ms", "ip", "action", "data", "result", "signed")

    def audit_key(self):
        return getattr(self, "_audit_key", None) or b"unset-audit-key"

    def set_audit_key(self, key):
        self._audit_key = key.encode("utf-8") if isinstance(key, str) else key

    def _chain_hash(self, prev_hash, row):
        canonical = json.dumps({k: row.get(k) for k in self.CHAIN_FIELDS}, sort_keys=True, separators=(",", ":"),
                               default=str)
        return hmac.new(self.audit_key(), (prev_hash + "|" + canonical).encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _genesis(matchid):
        return "genesis:" + str(matchid)

    def record_event(self, matchid, event_key, actor, action, data, result, client_seq=None, client_at="",
                     signed=False):
        """
        Append to the audit log. srv_seq orders events per match (catch-up after reconnect/takeover);
        received_ms is the server's receive time; hash chains each event to the one before.
        Returns a receipt {srv_seq, received_ms, hash}.
        """
        with self.m.db_lock:
            cur = self.m.conn.cursor()
            try:
                cur.execute(self._sql("SELECT srv_seq, hash FROM scoring_events WHERE matchid=? "
                                      "ORDER BY srv_seq DESC LIMIT 1"), (str(matchid),))
                last = cur.fetchone()
                seq = (last[0] if last else 0) + 1
                prev_hash = (last[1] if last and last[1] else self._genesis(matchid))
                row = {"event_key": event_key, "matchid": str(matchid), "srv_seq": seq,
                       "source": actor.get("source", ""), "official_id": actor.get("official_id", ""),
                       "official_name": actor.get("name", ""), "device_id": actor.get("holder", ""),
                       "client_seq": client_seq, "client_at": str(client_at or "")[:40],
                       "received_ms": int(time.time() * 1000), "ip": str(actor.get("ip") or "")[:64],
                       "action": action, "data": json.dumps(data or {}, sort_keys=True)[:4000], "result": result,
                       "signed": 1 if signed else 0}
                row["hash"] = self._chain_hash(prev_hash, row)
                cur.execute(self._sql("""INSERT INTO scoring_events (event_key, matchid, srv_seq, source, official_id,
                    official_name, device_id, client_seq, client_at, received_at, ip, action, data, result,
                    received_ms, prev_hash, hash, signed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""),
                    (row["event_key"], row["matchid"], seq, row["source"], row["official_id"], row["official_name"],
                     row["device_id"], client_seq, row["client_at"], row["received_ms"] // 1000, row["ip"],
                     action, row["data"], result, row["received_ms"], prev_hash, row["hash"], row["signed"]))
                self.m.conn.commit()
                return {"srv_seq": seq, "received_ms": row["received_ms"], "hash": row["hash"]}
            except Exception:
                try:
                    self.m.conn.rollback()
                except Exception:
                    pass
                raise

    def verify_chain(self, matchid):
        """Re-check a match's audit chain. Returns {ok, events, broken_at, reason}."""
        rows = self._exec("SELECT * FROM scoring_events WHERE matchid=? ORDER BY srv_seq", (str(matchid),),
                          fetch="all")
        prev = self._genesis(matchid)
        expected_seq = 1
        for r in rows:
            if r.get("hash") is None:   # logged before the chain existed
                prev, expected_seq = self._genesis(matchid), r["srv_seq"] + 1
                continue
            if r["srv_seq"] != expected_seq:
                return {"ok": False, "events": len(rows), "broken_at": r["srv_seq"],
                        "reason": f"event {expected_seq} is missing"}
            if r.get("prev_hash") != prev or self._chain_hash(prev, r) != r["hash"]:
                return {"ok": False, "events": len(rows), "broken_at": r["srv_seq"],
                        "reason": "event was altered or reordered"}
            prev, expected_seq = r["hash"], expected_seq + 1
        return {"ok": True, "events": len(rows), "broken_at": None, "reason": ""}

    def audit_rows(self, matchid):
        rows = self._exec("""SELECT srv_seq, event_key, source, official_name, device_id, client_seq, client_at,
                             received_ms, received_at, ip, action, data, result, signed, hash
                             FROM scoring_events WHERE matchid=? ORDER BY srv_seq""", (str(matchid),), fetch="all")
        return rows

    def audited_matches(self, limit=200):
        return self._exec("""SELECT matchid, COUNT(*) AS events, MIN(received_at) AS first_at,
                             MAX(received_at) AS last_at FROM scoring_events GROUP BY matchid
                             ORDER BY MAX(received_at) DESC LIMIT ?""", (int(limit),), fetch="all")

    # ---- per-device delivery tracking -------------------------------------------
    def device_sync(self, device_id, matchid):
        """
        What the server holds from one device for one match: acked_through = highest client seq N
        with every seq 1..N received; missing = gaps below the highest seq received (the app resends).
        """
        # A referee reset starts the match again: devices number their events from 1 after it
        since = self.reset_info(matchid)["since"]
        rows = self._exec("SELECT client_seq FROM scoring_events WHERE device_id=? AND matchid=? "
                          "AND client_seq IS NOT NULL AND srv_seq>?", (device_id, str(matchid), since), fetch="all")
        seqs = {r["client_seq"] for r in rows if r.get("client_seq") is not None and r["client_seq"] > 0}
        top = max(seqs) if seqs else 0
        acked = 0
        while acked + 1 in seqs:
            acked += 1
        missing = [s for s in range(acked + 1, top) if s not in seqs][:200]
        return {"acked_through": acked, "highest": top, "missing": missing}

    # ---- referee resets -----------------------------------------------------------
    # A reset is an event in the match's audit log. The number of resets is the match's "epoch":
    # apps keep the epoch their copy belongs to and wipe that copy when the server's is higher.
    def reset_info(self, matchid):
        """{"epoch": resets so far, "since": srv_seq of the last reset (0 if none)}."""
        row = self._exec("SELECT COUNT(*) AS n, COALESCE(MAX(srv_seq), 0) AS since FROM scoring_events "
                         "WHERE matchid=? AND action='reset' AND result='ok'", (str(matchid),), fetch="one") or {}
        return {"epoch": int(row.get("n") or 0), "since": int(row.get("since") or 0)}

    def reset_epochs(self):
        """{matchid: epoch} for every match that has been reset (for the match list)."""
        rows = self._exec("SELECT matchid, COUNT(*) AS n FROM scoring_events WHERE action='reset' AND result='ok' "
                          "GROUP BY matchid", fetch="all") or []
        return {str(r["matchid"]): int(r["n"]) for r in rows}

    def device_signing_key(self, device_id):
        row = self._exec("SELECT signing_key FROM official_devices WHERE id=?", (device_id,), fetch="one")
        return (row or {}).get("signing_key") or ""

    def last_seq(self, matchid):
        row = self._exec("SELECT COALESCE(MAX(srv_seq), 0) AS seq FROM scoring_events WHERE matchid=?",
                         (str(matchid),), fetch="one")
        return int((row or {}).get("seq") or 0)

    def list_events(self, matchid, after=0, limit=500):
        rows = self._exec("""SELECT event_key, srv_seq, source, official_name, device_id, client_seq, client_at,
                             received_at, action, data, result FROM scoring_events
                             WHERE matchid=? AND srv_seq>? ORDER BY srv_seq LIMIT ?""",
                          (str(matchid), int(after or 0), int(limit)), fetch="all")
        for r in rows:
            try:
                r["data"] = json.loads(r.get("data") or "{}")
            except ValueError:
                r["data"] = {}
        return rows


def constant_time_equals(a, b):
    return hmac.compare_digest(str(a or ""), str(b or ""))


SIGNATURE_WINDOW_MS = 5 * 60 * 1000


def request_signature(signing_key, timestamp_ms, body_bytes):
    """HMAC-SHA256 hex of "<timestamp_ms>." + raw body, keyed with the device's signing key."""
    msg = str(timestamp_ms).encode("ascii") + b"." + (body_bytes or b"")
    return hmac.new(signing_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def check_signature(signing_key, timestamp, signature, body_bytes, now_ms=None):
    """(ok, reason). The timestamp must be within SIGNATURE_WINDOW_MS of the server clock."""
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False, "missing or bad X-Timestamp"
    now_ms = now_ms or int(time.time() * 1000)
    if abs(now_ms - ts) > SIGNATURE_WINDOW_MS:
        return False, "request time is more than 5 minutes from the server clock - check the device clock"
    if not signature or not hmac.compare_digest(request_signature(signing_key, ts, body_bytes), str(signature)):
        return False, "bad signature"
    return True, ""


class RateLimiter:
    """Small in-memory sliding-window limiter (single process server)."""

    def __init__(self, limit, window):
        self.limit, self.window = limit, window
        self.hits = {}

    def allow(self, key):
        now = time.time()
        recent = [t for t in self.hits.get(key, []) if now - t < self.window]
        if len(recent) >= self.limit:
            self.hits[key] = recent
            return False
        recent.append(now)
        self.hits[key] = recent
        if len(self.hits) > 5000:   # forget idle keys
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
        return True
