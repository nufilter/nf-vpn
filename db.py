"""SQLite storage: settings, free devices, private subscription tokens."""
import json
import secrets
import sqlite3
import threading
import time

import config as C

_lock = threading.RLock()
_conn = sqlite3.connect(C.DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.executescript("""
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS devices (
    device TEXT PRIMARY KEY, username TEXT NOT NULL, platform TEXT, ip TEXT,
    created_at INTEGER NOT NULL, seen_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS devices_ip ON devices(ip, created_at);
CREATE TABLE IF NOT EXISTS sub_tokens (
    token TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS users (tg_id INTEGER PRIMARY KEY, first_seen INTEGER, last_seen INTEGER);
""")
_conn.commit()


def _q(sql, args=(), one=False, write=False):
    with _lock:
        cur = _conn.execute(sql, args)
        if write:
            _conn.commit()
            return cur.rowcount
        return cur.fetchone() if one else cur.fetchall()


def get_setting(key, default=None):
    r = _q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r and r["value"] is not None else default


def set_setting(key, value):
    _q("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       (key, None if value is None else str(value)), write=True)


# ---------- devices ----------
def free_device(device):
    return _q("SELECT * FROM devices WHERE device=?", (device,), one=True)


def free_add_device(device, username, platform, ip):
    now = int(time.time())
    _q("INSERT OR REPLACE INTO devices(device, username, platform, ip, created_at, seen_at) VALUES(?,?,?,?,?,?)",
       (device, username, platform, ip, now, now), write=True)


def device_move(old, new):
    """Moves a phone from its old random id to its new stable id (quota account + support chat). Never overwrites:
    if the new id already has an account, nothing moves."""
    if not free_device(old) or free_device(new):
        return False
    _q("UPDATE devices SET device=? WHERE device=?", (new, old), write=True)
    _q("UPDATE support_msgs SET device=? WHERE device=?", (new, old), write=True)
    _q("UPDATE support_map SET device=? WHERE device=?", (new, old), write=True)
    return True


def free_seen(device, ip):
    _q("UPDATE devices SET seen_at=?, ip=CASE WHEN ?='' THEN ip ELSE ? END WHERE device=?",
       (int(time.time()), ip, ip, device), write=True)


def free_new_from_ip(ip, since):
    return _q("SELECT COUNT(*) n FROM devices WHERE ip=? AND created_at>=?", (ip, since), one=True)["n"]


def free_stale(before):
    return _q("SELECT * FROM devices WHERE seen_at<?", (before,))


def free_delete(device):
    _q("DELETE FROM devices WHERE device=?", (device,), write=True)


def free_stats():
    day = int(time.time()) - 86400
    out = {}
    for p in ("android", "ios"):
        out[p] = _q("SELECT COUNT(*) n FROM devices WHERE platform=?", (p,), one=True)["n"]
        out[p + "_new"] = _q("SELECT COUNT(*) n FROM devices WHERE platform=? AND created_at>=?", (p, day), one=True)["n"]
        out[p + "_active"] = _q("SELECT COUNT(*) n FROM devices WHERE platform=? AND seen_at>=?", (p, day), one=True)["n"]
    out["bot_users"] = _q("SELECT COUNT(*) n FROM users", one=True)["n"]
    return out


# ---------- private sub tokens ----------
def sub_token_for(username):
    r = _q("SELECT token FROM sub_tokens WHERE username=?", (username,), one=True)
    if r:
        return r["token"]
    tok = secrets.token_urlsafe(18)
    _q("INSERT OR IGNORE INTO sub_tokens(token, username, created_at) VALUES(?,?,?)", (tok, username, int(time.time())), write=True)
    return _q("SELECT token FROM sub_tokens WHERE username=?", (username,), one=True)["token"]


def sub_lookup(token):
    return _q("SELECT * FROM sub_tokens WHERE token=?", (token,), one=True)


def sub_forget(username):
    _q("DELETE FROM sub_tokens WHERE username=?", (username,), write=True)


# ---------- bot users ----------
def touch_user(tg_id):
    now = int(time.time())
    _q("INSERT INTO users(tg_id, first_seen, last_seen) VALUES(?,?,?) ON CONFLICT(tg_id) DO UPDATE SET last_seen=excluded.last_seen",
       (tg_id, now, now), write=True)


# ---------- in-app support chat ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS support_msgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS support_dev ON support_msgs(device, id);
CREATE TABLE IF NOT EXISTS support_map (chat_id INTEGER, message_id INTEGER, device TEXT, PRIMARY KEY(chat_id, message_id));
CREATE TABLE IF NOT EXISTS tg_proxies (
    server TEXT NOT NULL, port INTEGER NOT NULL, secret TEXT NOT NULL, source TEXT, first_seen INTEGER, last_seen INTEGER,
    PRIMARY KEY(server, port, secret));
""")
_conn.commit()


def support_add(device, sender, text):
    with _lock:
        cur = _conn.execute("INSERT INTO support_msgs(device, sender, text, ts) VALUES(?,?,?,?)", (device, sender, text, int(time.time())))
        _conn.commit()
        return cur.lastrowid


def support_list(device, after=0, limit=200):
    return [dict(r) for r in _q("SELECT id, sender, text, ts FROM support_msgs WHERE device=? AND id>? ORDER BY id DESC LIMIT ?",
                                (device, after, limit))][::-1]


def support_last_admin(device):
    r = _q("SELECT MAX(id) m FROM support_msgs WHERE device=? AND sender='admin'", (device,), one=True)
    return r["m"] or 0


def support_recent_count(device, since):
    return _q("SELECT COUNT(*) n FROM support_msgs WHERE device=? AND sender='user' AND ts>=?", (device, since), one=True)["n"]


def support_map_add(chat_id, message_id, device):
    _q("INSERT OR REPLACE INTO support_map(chat_id, message_id, device) VALUES(?,?,?)", (chat_id, message_id, device), write=True)


def support_map_get(chat_id, message_id):
    r = _q("SELECT device FROM support_map WHERE chat_id=? AND message_id=?", (chat_id, message_id), one=True)
    return r["device"] if r else None


# ---------- telegram proxies ----------
try:
    _conn.execute("ALTER TABLE tg_proxies ADD COLUMN ping INTEGER DEFAULT 0")
    _conn.commit()
except sqlite3.OperationalError:
    pass  # already there


def proxy_upsert(server, port, secret, source, ping=0):
    now = int(time.time())
    with _lock:
        cur = _conn.execute("UPDATE tg_proxies SET last_seen=?, source=?, ping=? WHERE server=? AND port=? AND secret=?",
                            (now, source, ping, server, port, secret))
        new = cur.rowcount == 0
        if new:
            _conn.execute("INSERT INTO tg_proxies(server, port, secret, source, first_seen, last_seen, ping) VALUES(?,?,?,?,?,?,?)",
                          (server, port, secret, source, now, now, ping))
        _conn.commit()
        return new


def proxy_latest(limit=150):
    """Newest first; the ones that answered the server's test before the dead ones."""
    return [dict(r) for r in _q("SELECT server, port, secret, last_seen, ping FROM tg_proxies "
                                "ORDER BY (ping > 0) DESC, last_seen DESC, ping ASC LIMIT ?", (limit,))]


def proxy_alive_count():
    return _q("SELECT COUNT(*) n FROM tg_proxies WHERE ping > 0", one=True)["n"]


def proxy_count():
    return _q("SELECT COUNT(*) n FROM tg_proxies", one=True)["n"]


def proxy_prune(keep=2000, older_than_days=7):
    _q("DELETE FROM tg_proxies WHERE last_seen < ?", (int(time.time()) - older_than_days * 86400,), write=True)
    _q("DELETE FROM tg_proxies WHERE rowid NOT IN (SELECT rowid FROM tg_proxies ORDER BY last_seen DESC LIMIT ?)", (keep,), write=True)


# ---------- web app (iPhone / computer): one config per browser per day ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS web_users (
    token TEXT NOT NULL, day TEXT NOT NULL, username TEXT NOT NULL, ip TEXT, created_at INTEGER NOT NULL,
    PRIMARY KEY(token, day));
CREATE INDEX IF NOT EXISTS web_ip ON web_users(ip, day);
""")
_conn.commit()


def web_get(token, day):
    return _q("SELECT * FROM web_users WHERE token=? AND day=?", (token, day), one=True)


def web_add(token, day, username, ip):
    _q("INSERT OR REPLACE INTO web_users(token, day, username, ip, created_at) VALUES(?,?,?,?,?)",
       (token, day, username, ip, int(time.time())), write=True)


def web_new_from_ip(ip, day):
    return _q("SELECT COUNT(*) n FROM web_users WHERE ip=? AND day=?", (ip, day), one=True)["n"]


def web_old(day):
    return _q("SELECT * FROM web_users WHERE day<?", (day,))


def web_delete(token, day):
    _q("DELETE FROM web_users WHERE token=? AND day=?", (token, day), write=True)


def web_count(day):
    return _q("SELECT COUNT(*) n FROM web_users WHERE day=?", (day,), one=True)["n"]


# ---------- web app: Telegram confirmation (one config per Telegram account per day) ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS web_tokens (token TEXT NOT NULL, day TEXT NOT NULL, tg_id INTEGER NOT NULL, fp TEXT, ip TEXT,
    created_at INTEGER NOT NULL, PRIMARY KEY(token, day));
CREATE INDEX IF NOT EXISTS web_tokens_fp ON web_tokens(day, fp);
CREATE TABLE IF NOT EXISTS web_codes (code TEXT PRIMARY KEY, token TEXT NOT NULL, fp TEXT, ip TEXT, created_at INTEGER NOT NULL);
""")
_conn.commit()


def web_code_add(code, token, fp, ip):
    _q("DELETE FROM web_codes WHERE created_at < ?", (int(time.time()) - 3600,), write=True)
    _q("INSERT OR REPLACE INTO web_codes(code, token, fp, ip, created_at) VALUES(?,?,?,?,?)", (code, token, fp, ip, int(time.time())), write=True)


def web_code_get(code, max_age=1800):
    return _q("SELECT * FROM web_codes WHERE code=? AND created_at>=?", (code, int(time.time()) - max_age), one=True)


def web_code_del(code):
    _q("DELETE FROM web_codes WHERE code=?", (code,), write=True)


def web_token_get(token, day):
    return _q("SELECT * FROM web_tokens WHERE token=? AND day=?", (token, day), one=True)


def web_token_set(token, day, tg_id, fp, ip):
    _q("INSERT OR REPLACE INTO web_tokens(token, day, tg_id, fp, ip, created_at) VALUES(?,?,?,?,?,?)",
       (token, day, tg_id, fp, ip, int(time.time())), write=True)


def web_accounts_on_device(day, fp, ip, except_tg):
    """How many other Telegram accounts already took today's config from this device (same fingerprint and IP)."""
    return _q("SELECT COUNT(DISTINCT tg_id) n FROM web_tokens WHERE day=? AND fp=? AND ip=? AND tg_id<>?",
              (day, fp, ip, except_tg), one=True)["n"]


def web_accounts_on_ip(day, ip, except_tg):
    return _q("SELECT COUNT(DISTINCT tg_id) n FROM web_tokens WHERE day=? AND ip=? AND tg_id<>?", (day, ip, except_tg), one=True)["n"]


def web_tokens_prune(day):
    _q("DELETE FROM web_tokens WHERE day<?", (day,), write=True)


# ---------- announcements shown as phone notifications ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS notices (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, text TEXT, url TEXT, created_at INTEGER NOT NULL);
""")
_conn.commit()


def notice_add(title, text, url=""):
    with _lock:
        cur = _conn.execute("INSERT INTO notices(title, text, url, created_at) VALUES(?,?,?,?)", (title, text, url, int(time.time())))
        _conn.commit()
        return cur.lastrowid


def notices_after(after, max_age=3 * 86400, limit=5):
    return [dict(r) for r in _q("SELECT id, title, text, url, created_at ts FROM notices WHERE id>? AND created_at>=? ORDER BY id LIMIT ?",
                                (after, int(time.time()) - max_age, limit))]


def notice_max():
    return _q("SELECT MAX(id) m FROM notices", one=True)["m"] or 0


def notice_last():
    return _q("SELECT * FROM notices ORDER BY id DESC LIMIT 1", one=True)


def notice_delete(nid):
    _q("DELETE FROM notices WHERE id=?", (nid,), write=True)


# ---------- statistics ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS counters (day TEXT NOT NULL, key TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, key));
CREATE TABLE IF NOT EXISTS traffic_daily (day TEXT NOT NULL, cat TEXT NOT NULL, bytes INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, cat));
CREATE TABLE IF NOT EXISTS usage_last (username TEXT PRIMARY KEY, lifetime INTEGER NOT NULL, cat TEXT, updated_at INTEGER);
CREATE TABLE IF NOT EXISTS user_daily (day TEXT NOT NULL, username TEXT NOT NULL, bytes INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, username));
CREATE TABLE IF NOT EXISTS seen_daily (day TEXT NOT NULL, kind TEXT NOT NULL, who TEXT NOT NULL, PRIMARY KEY(day, kind, who));
""")
_conn.commit()


def tehran_day(offset_days=0):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 12600 - offset_days * 86400))


def count_inc(key, n=1):
    _q("INSERT INTO counters(day, key, n) VALUES(?,?,?) ON CONFLICT(day, key) DO UPDATE SET n=n+excluded.n", (tehran_day(), key, n), write=True)


def seen(kind, who):
    """Unique visitors of a kind per day (e.g. devices that opened the app)."""
    _q("INSERT OR IGNORE INTO seen_daily(day, kind, who) VALUES(?,?,?)", (tehran_day(), kind, str(who)), write=True)


def counter_days(key, days):
    since = tehran_day(days - 1)
    return {r["day"]: r["n"] for r in _q("SELECT day, n FROM counters WHERE key=? AND day>=?", (key, since))}


def seen_count(kind, days=1):
    since = tehran_day(days - 1)
    return _q("SELECT COUNT(DISTINCT who) n FROM seen_daily WHERE kind=? AND day>=?", (kind, since), one=True)["n"]


def usage_record(username, lifetime, cat, baseline=False):
    """Adds what this user used since the last check to today's traffic. Returns the delta.
    baseline=True only remembers the current value (first run: old traffic is not booked as today's)."""
    r = _q("SELECT lifetime FROM usage_last WHERE username=?", (username,), one=True)
    prev = r["lifetime"] if r else (lifetime if baseline else 0)
    delta = lifetime - prev if lifetime >= prev else lifetime
    _q("INSERT OR REPLACE INTO usage_last(username, lifetime, cat, updated_at) VALUES(?,?,?,?)", (username, lifetime, cat, int(time.time())), write=True)
    if delta > 0:
        d = tehran_day()
        _q("INSERT INTO traffic_daily(day, cat, bytes) VALUES(?,?,?) ON CONFLICT(day, cat) DO UPDATE SET bytes=bytes+excluded.bytes", (d, cat, delta), write=True)
        _q("INSERT INTO user_daily(day, username, bytes) VALUES(?,?,?) ON CONFLICT(day, username) DO UPDATE SET bytes=bytes+excluded.bytes", (d, username, delta), write=True)
    return delta


def usage_forget(username):
    _q("DELETE FROM usage_last WHERE username=?", (username,), write=True)


def traffic_days(days):
    since = tehran_day(days - 1)
    out = {}
    for r in _q("SELECT day, cat, bytes FROM traffic_daily WHERE day>=?", (since,)):
        out.setdefault(r["day"], {})[r["cat"]] = r["bytes"]
    return out


def top_users(day, n=5):
    return [dict(r) for r in _q("SELECT username, bytes FROM user_daily WHERE day=? ORDER BY bytes DESC LIMIT ?", (day, n))]


def device_platform(username):
    r = _q("SELECT platform FROM devices WHERE username=? LIMIT 1", (username,), one=True)
    return r["platform"] if r else None


def stats_prune(keep_days=90):
    since = tehran_day(keep_days)
    for t in ("counters", "traffic_daily", "user_daily", "seen_daily"):
        _q(f"DELETE FROM {t} WHERE day<?", (since,), write=True)


def all_user_ids():
    return [r["tg_id"] for r in _q("SELECT tg_id FROM users WHERE tg_id > 0 ORDER BY last_seen DESC")]


# ---------- changelog mini app ----------
_conn.executescript("""
CREATE TABLE IF NOT EXISTS news_items (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT, images TEXT, created_at INTEGER NOT NULL);
""")
_conn.commit()


def news_add(title, body, images, created_at=None):
    with _lock:
        cur = _conn.execute("INSERT INTO news_items(title, body, images, created_at) VALUES(?,?,?,?)",
                            (title, body, json.dumps(images), int(created_at or time.time())))
        _conn.commit()
        return cur.lastrowid


def news_list(limit=50):
    out = []
    for r in _q("SELECT * FROM news_items ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)):
        d = dict(r)
        try:
            d["images"] = json.loads(d.get("images") or "[]")
        except ValueError:
            d["images"] = []
        out.append(d)
    return out


def news_set_images(nid, images):
    _q("UPDATE news_items SET images=? WHERE id=?", (json.dumps(images), nid), write=True)


def news_delete(nid):
    _q("DELETE FROM news_items WHERE id=?", (nid,), write=True)


def news_count():
    return _q("SELECT COUNT(*) n FROM news_items", one=True)["n"]


# ---------- 2-day configs (iPhone bot / web app) ----------
def free_expired_tg(before):
    return _q("SELECT * FROM devices WHERE device LIKE 'tg:%' AND created_at<=?", (before,))


def web_latest(token):
    return _q("SELECT * FROM web_users WHERE token=? ORDER BY created_at DESC LIMIT 1", (token,), one=True)


def web_expired(before):
    return _q("SELECT * FROM web_users WHERE created_at<=?", (before,))


def news_update(nid, title, body):
    _q("UPDATE news_items SET title=?, body=? WHERE id=?", (title, body, nid), write=True)


# ---- clean IPs found by the app's scanner (shared as suggestions with users on the same operator) ----
_conn.executescript("""
CREATE TABLE IF NOT EXISTS clean_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, device TEXT NOT NULL,
  kind TEXT NOT NULL, asn INTEGER NOT NULL DEFAULT 0, isp TEXT, note TEXT, ip TEXT NOT NULL, ping INTEGER, jitter INTEGER, loss INTEGER);
CREATE INDEX IF NOT EXISTS clean_reports_k ON clean_reports(kind, asn, at);
CREATE INDEX IF NOT EXISTS clean_reports_d ON clean_reports(device, at);
""")
_conn.commit()


def clean_add(device, kind, asn, isp, note, rows):
    now = int(time.time())
    with _lock:
        _conn.executemany("INSERT INTO clean_reports(at, device, kind, asn, isp, note, ip, ping, jitter, loss) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          [(now, device, kind, asn, isp, note, ip, ping, jit, loss) for ip, ping, jit, loss in rows])
        _conn.execute("DELETE FROM clean_reports WHERE at<?", (now - 30 * 86400,))
        _conn.commit()


def clean_last(device):
    r = _q("SELECT MAX(at) t FROM clean_reports WHERE device=?", (device,), one=True)
    return (r and r["t"]) or 0


def clean_suggest(kind, asn, days=3, limit=15, exclude_device=""):
    """IPs other users on this operator found clean recently: most-confirmed first, then fastest."""
    since = int(time.time()) - days * 86400
    sql = ("SELECT ip, COUNT(DISTINCT device) n, CAST(AVG(ping) AS INTEGER) ping, MAX(at) last FROM clean_reports "
           "WHERE kind=? AND at>=? AND device<>? {} GROUP BY ip ORDER BY n DESC, ping ASC LIMIT ?")
    if asn:
        rows = _q(sql.format("AND asn=?"), (kind, since, exclude_device, asn, limit))
        if rows:
            return "asn", [dict(r) for r in rows]
    return "all", [dict(r) for r in _q(sql.format(""), (kind, since, exclude_device, limit))]


def clean_ip_count(kind, ip, days=3):
    r = _q("SELECT COUNT(DISTINCT device) n FROM clean_reports WHERE kind=? AND ip=? AND at>=?", (kind, ip, int(time.time()) - days * 86400), one=True)
    return (r and r["n"]) or 0


def clean_recent_reports(kind, asn, limit=30, days=7):
    """The newest scan reports of one operator, newest first: [[ip, …] in the app's order (best first), …]."""
    since = int(time.time()) - days * 86400
    reps = _q("SELECT device, at FROM clean_reports WHERE kind=? AND asn=? AND at>=? GROUP BY device, at "
              "ORDER BY at DESC, MAX(id) DESC LIMIT ?", (kind, asn, since, limit))
    return [[r["ip"] for r in _q("SELECT ip FROM clean_reports WHERE device=? AND at=? AND kind=? ORDER BY id", (g["device"], g["at"], kind))]
            for g in reps]


def clean_summary(days=3):
    """[(kind, asn, isp, reports, people, [(ip, people, ping), …])] for the admin."""
    since = int(time.time()) - days * 86400
    groups = _q("SELECT kind, asn, MAX(isp) isp, COUNT(DISTINCT device||at) reports, COUNT(DISTINCT device) people FROM clean_reports "
                "WHERE at>=? GROUP BY kind, asn ORDER BY kind, people DESC", (since,))
    out = []
    for g in groups:
        top = _q("SELECT ip, COUNT(DISTINCT device) n, CAST(AVG(ping) AS INTEGER) ping FROM clean_reports WHERE kind=? AND asn=? AND at>=? "
                 "GROUP BY ip ORDER BY n DESC, ping ASC LIMIT 3", (g["kind"], g["asn"], since))
        out.append((g["kind"], g["asn"], g["isp"] or "", g["reports"], g["people"], [(t["ip"], t["n"], t["ping"]) for t in top]))
    return out


# ---- iPhone web app (home-screen app): login with Telegram, the session is kept on the phone ----
_conn.executescript("""
CREATE TABLE IF NOT EXISTS iphone_sessions (token TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, created_at INTEGER NOT NULL, seen_at INTEGER);
CREATE INDEX IF NOT EXISTS iphone_sessions_tg ON iphone_sessions(tg_id);
""")
_conn.commit()


def iphone_session_add(token, tg_id):
    now = int(time.time())
    _q("INSERT OR REPLACE INTO iphone_sessions(token, tg_id, created_at, seen_at) VALUES(?,?,?,?)", (token, int(tg_id), now, now), write=True)


def iphone_session_get(token):
    r = _q("SELECT tg_id FROM iphone_sessions WHERE token=?", (token,), one=True)
    if r:
        _q("UPDATE iphone_sessions SET seen_at=? WHERE token=?", (int(time.time()), token), write=True)
    return int(r["tg_id"]) if r else 0


def iphone_session_del(token):
    _q("DELETE FROM iphone_sessions WHERE token=?", (token,), write=True)


def iphone_stats():
    r = _q("SELECT COUNT(DISTINCT tg_id) n FROM iphone_sessions", one=True)
    return int(r["n"] or 0) if r else 0
