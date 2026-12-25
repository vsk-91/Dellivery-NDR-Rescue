"""Durable write-back outbox.

Every TMS write is recorded in the `writes` table *before* it is sent. So a customer's confirmed outcome is never
lost to an outage: failed writes are retried in the background with the SAME idempotency key, and a replay first
checks the shipment so a write that already landed (response lost) is never applied twice.

status: pending (in flight / crashed) -> done | rejected (TMS 4xx, never retried) | failed (retry scheduled)
        -> abandoned (max attempts, needs a human)
"""
import asyncio
import json
import random
import time
from collections import defaultdict

from . import db
from .config import settings
from .tms import TmsError, TmsUnavailable, idem_key

_inflight = set()
_locks = defaultdict(asyncio.Lock)


def retry_delay(attempts):
    return min(settings.recovery_max_delay_s, settings.recovery_base_s * 2 ** max(0, attempts - 1)) * (0.8 + 0.4 * random.random())


def get(key):
    return db.one("SELECT * FROM writes WHERE idem_key=?", (key,))


def _save(key, awb, action, body, cid, status, attempts, error=None, response=None, next_retry=None):
    now = time.time()
    db.x("""INSERT INTO writes(idem_key,awb,action,status,response,conversation_id,created_at,body,attempts,last_error,next_retry_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(idem_key) DO UPDATE SET status=excluded.status, response=COALESCE(excluded.response, response),
              conversation_id=excluded.conversation_id, body=COALESCE(excluded.body, body), attempts=excluded.attempts,
              last_error=excluded.last_error, next_retry_at=excluded.next_retry_at, updated_at=excluded.updated_at""",
         (key, awb, action, status, response, cid, now, json.dumps(body, ensure_ascii=False), attempts, error, next_retry, now))


async def commit(conv, action, body, client, verify_first=None):
    """Send one write exactly-once-ish. Returns (state, key, info): state in done|rejected|failed|abandoned,
    info = response dict (done), TmsError (rejected) or TmsUnavailable (failed/abandoned)."""
    awb, cid = conv["awb"], conv["id"]
    key = idem_key(awb, action, body)
    row = get(key)
    if row and row["status"] == "done":
        return "done", key, json.loads(row["response"] or "{}")
    async with _locks[key]:
        row = get(key)
        if row and row["status"] == "done":            # another conversation / retry finished it while we waited
            return "done", key, json.loads(row["response"] or "{}")
        attempts = (row["attempts"] or 0) + 1 if row else 1
        prior = bool(row) and row["status"] in ("failed", "pending", "abandoned")
        _save(key, awb, action, body, cid, "pending", attempts)
        _inflight.add(key)
        try:
            _, res = await client.write(awb, action, body, verify_first=prior if verify_first is None else verify_first)
        except TmsError as e:
            _save(key, awb, action, body, cid, "rejected", attempts, error=f"{e.status} {json.dumps(e.body)[:150]}")
            return "rejected", key, e
        except TmsUnavailable as e:
            status = "abandoned" if attempts >= settings.recovery_max_attempts else "failed"
            _save(key, awb, action, body, cid, status, attempts, error=str(e), next_retry=time.time() + retry_delay(attempts))
            return status, key, e
        finally:
            _inflight.discard(key)
        _save(key, awb, action, body, cid, "done", attempts, response=json.dumps(res)[:500])
        return "done", key, res


async def recover(make_client, on_done, on_stuck, force=False, key=None, limit=20):
    """Retry due failed writes (and writes left 'pending' by a crash). Returns counts by outcome.
    force: ignore the back-off schedule; key: retry just that write (also if abandoned)."""
    now = time.time()
    if key:
        rows = db.q("SELECT * FROM writes WHERE idem_key=? AND status IN ('failed','pending','abandoned')", (key,))
    else:
        rows = db.q("""SELECT * FROM writes WHERE body IS NOT NULL AND (
                         (status='failed' AND (? OR next_retry_at IS NULL OR next_retry_at<=?))
                         OR (status='pending' AND updated_at<?)) ORDER BY updated_at LIMIT ?""",
                    (1 if force else 0, now, now - settings.pending_stale_s, limit))
    out = {"done": 0, "failed": 0, "rejected": 0, "abandoned": 0}
    for row in rows:
        if row["idem_key"] in _inflight:
            continue
        conv = db.get_conv(row["conversation_id"])
        if not conv:
            db.x("UPDATE writes SET status='abandoned', last_error='conversation missing' WHERE idem_key=?", (row["idem_key"],))
            out["abandoned"] += 1
            continue
        body = json.loads(row["body"])
        state, _, info = await commit(conv, row["action"], body, make_client(conv), verify_first=True)
        out[state] += 1
        if state == "done":
            await on_done(conv, row["action"], body, info)
        elif state in ("rejected", "abandoned"):
            await on_stuck(conv, row["action"], state, info)
    return out


def stats():
    r = db.q("SELECT status, COUNT(*) AS n FROM writes WHERE body IS NOT NULL GROUP BY status")
    c = {x["status"]: x["n"] for x in r}
    return {"pending_retry": c.get("failed", 0) + c.get("pending", 0), "rejected": c.get("rejected", 0),
            "abandoned": c.get("abandoned", 0), "done": c.get("done", 0)}
