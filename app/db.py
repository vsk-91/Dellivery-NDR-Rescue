import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .config import settings

_lock = threading.RLock()
_conn = None
_path = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, awb TEXT, ndr_id TEXT, brand TEXT, reason_code TEXT,
  status TEXT, handler TEXT DEFAULT 'agent', language TEXT,
  customer_name TEXT, customer_phone TEXT, city TEXT, address_json TEXT, item TEXT,
  cod_amount REAL, attempt_no INTEGER, tms_key TEXT, tenant TEXT, state_json TEXT,
  outcome TEXT, outcome_json TEXT, reminders_sent INTEGER DEFAULT 0, needs_ops_reason TEXT,
  created_at REAL, last_customer_at REAL, last_agent_at REAL, resolved_at REAL,
  llm_cost_inr REAL DEFAULT 0, llm_calls INTEGER DEFAULT 0, msgs_out INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_conv_awb ON conversations(awb);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, direction TEXT, text TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS ix_msg_conv ON messages(conversation_id);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, awb TEXT, kind TEXT, detail TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS ix_ev_awb ON events(awb);
CREATE TABLE IF NOT EXISTS writes(
  idem_key TEXT PRIMARY KEY, awb TEXT, action TEXT, status TEXT, response TEXT, conversation_id TEXT, created_at REAL,
  body TEXT, attempts INTEGER DEFAULT 0, last_error TEXT, next_retry_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS opt_outs(tenant TEXT, phone TEXT, created_at REAL, PRIMARY KEY(tenant, phone));
CREATE TABLE IF NOT EXISTS seen_ndrs(tenant TEXT, ndr_id TEXT, conversation_id TEXT, PRIMARY KEY(tenant, ndr_id));
CREATE TABLE IF NOT EXISTS brand_config(brand TEXT PRIMARY KEY, config TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


WRITE_COLS = {"body": "TEXT", "attempts": "INTEGER DEFAULT 0", "last_error": "TEXT", "next_retry_at": "REAL", "updated_at": "REAL"}


def _migrate(c):
    """Add columns introduced after the first release to an existing database."""
    have = {r["name"] for r in c.execute("PRAGMA table_info(writes)")}
    for col, typ in WRITE_COLS.items():
        if col not in have:
            c.execute(f"ALTER TABLE writes ADD COLUMN {col} {typ}")
    c.commit()


def conn():
    global _conn, _path
    p = settings.db_path
    if _conn is None or _path != p:
        if p != ":memory:":
            Path(p).parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(p, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        journal_mode = "DELETE" if settings.is_vercel else "WAL"
        _conn.execute(f"PRAGMA journal_mode={journal_mode}")
        _conn.execute("PRAGMA busy_timeout=5000")
        _conn.executescript(SCHEMA)
        _migrate(_conn)
        _path = p
    return _conn


def reset():
    global _conn
    if _conn is not None:
        _conn.close()
    _conn = None


def q(sql, args=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = q(sql, args)
    return r[0] if r else None


def x(sql, args=()):
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur


def new_id():
    return "c_" + uuid.uuid4().hex[:12]


def update_conv(cid, **kw):
    if not kw:
        return
    for k in ("state_json", "address_json", "outcome_json"):
        if k in kw and not isinstance(kw[k], str):
            kw[k] = json.dumps(kw[k], ensure_ascii=False)
    cols = ", ".join(f"{k}=?" for k in kw)
    x(f"UPDATE conversations SET {cols} WHERE id=?", (*kw.values(), cid))


def get_conv(cid):
    r = one("SELECT * FROM conversations WHERE id=?", (cid,))
    if r:
        r["state"] = json.loads(r["state_json"] or "{}")
        r["address"] = json.loads(r["address_json"] or "{}")
    return r


def add_message(cid, direction, text):
    t = time.time()
    cur = x("INSERT INTO messages(conversation_id,direction,text,created_at) VALUES(?,?,?,?)", (cid, direction, text, t))
    return cur.lastrowid


def add_event(cid, awb, kind, detail=None):
    x("INSERT INTO events(conversation_id,awb,kind,detail,created_at) VALUES(?,?,?,?,?)",
      (cid, awb, kind, json.dumps(detail or {}, ensure_ascii=False), time.time()))


def kv_get(k, default=None):
    r = one("SELECT v FROM kv WHERE k=?", (k,))
    return r["v"] if r else default


def kv_set(k, v):
    x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def info():
    import os
    p = settings.db_path
    return {"path": p, "persistent_volume": settings.db_persistent,
            "size_bytes": os.path.getsize(p) if p != ":memory:" and os.path.exists(p) else 0}
