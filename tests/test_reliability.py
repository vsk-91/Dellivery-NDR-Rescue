"""Priority 1: TMS reliability, idempotency and write-back recovery."""
import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate

import httpx
import pytest

from app import db, tms
from app.tms import TmsClient, TmsUnavailable, parse_retry_after


def mk(env, reason="CUSTOMER_NOT_REACHABLE"):
    key = httpx.post(env.base + "/v1/sandbox/tenants", json={"name": "x"}).json()["api_key"]
    awb = httpx.post(env.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"}, json={"reason_code": reason}).json()["awb"]
    return key, awb


def run(coro):
    return asyncio.run(coro)


def confirm_reattempt_during_outage(env, monkeypatch, **mock_flags):
    """Customer confirms a slot while the TMS is down. Returns (cid, key, awb, reply to the 'yes')."""
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "2")
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning")
    for k, v in (mock_flags or {"down": True}).items():
        setattr(env.mock, k, v)
    return cid, key, awb, env.say(cid, "yes")


def recover(env, **body):
    return env.client.post("/api/writebacks/recover", json=body).json()


def conv(env, cid):
    return env.client.get(f"/api/conversations/{cid}").json()


# ---------------------------------------------------------------- client hardening
def test_retry_after_parsing_seconds_date_garbage_and_cap():
    assert parse_retry_after("2") == 2.0
    assert parse_retry_after("-5") == 0.0
    assert parse_retry_after("9999") == 30.0                 # capped
    assert parse_retry_after("garbage") is None and parse_retry_after(None) is None
    d = parse_retry_after(formatdate(time.time() + 5, usegmt=True))
    assert 3.0 <= d <= 5.5


def test_final_verify_after_retries_are_exhausted(env, monkeypatch):
    """Response lost on the only allowed attempt and the TMS keeps no idempotency keys: the write is still reported
    as applied, because we look at the shipment once more before giving up."""
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "1")
    env.mock.lose_first_write, env.mock.dedupe = True, False
    key, awb = mk(env)
    _, res = run(TmsClient(key).reattempt(awb, "2026-12-22", "morning"))
    assert res.get("_verified") and len(env.mock.writes(key, "reattempt")) == 1


def test_inconclusive_verification_never_retries_blind(env, monkeypatch):
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "3")
    env.mock.lose_first_write, env.mock.dedupe, env.mock.fail_gets = True, False, True
    key, awb = mk(env)
    with pytest.raises(TmsUnavailable):
        run(TmsClient(key).reattempt(awb, "2026-12-22", "morning"))
    assert len(env.mock.writes(key, "reattempt")) == 1        # applied once; no blind second POST


def test_overall_deadline_bounds_the_time_spent(env, monkeypatch):
    monkeypatch.setenv("TMS_TIMEOUT_S", "0.2")
    monkeypatch.setenv("TMS_DEADLINE_S", "1.0")
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "50")
    key, awb = mk(env)
    env.mock.delay = 2.0
    t0 = time.time()
    with pytest.raises(TmsUnavailable):
        run(TmsClient(key).get_shipment(awb))
    assert time.time() - t0 < 3.0


def test_circuit_breaker_fails_fast_then_recovers(env, monkeypatch):
    monkeypatch.setenv("BREAKER_THRESHOLD", "3")
    monkeypatch.setenv("BREAKER_COOLDOWN_S", "0.6")
    key, awb = mk(env)
    env.mock.down = True

    async def go():
        c = TmsClient(key)
        with pytest.raises(TmsUnavailable):
            await c.get_shipment(awb)
        calls_after_open = env.mock.calls
        with pytest.raises(TmsUnavailable):          # breaker open: no request reaches the TMS
            await c.get_shipment(awb)
        assert env.mock.calls == calls_after_open
        await asyncio.sleep(0.7)
        env.mock.down = False
        return await c.get_shipment(awb)
    assert run(go())["awb"] == awb


# ---------------------------------------------------------------- outbox + recovery
def test_outage_queues_the_confirmed_write_and_recovery_completes_it(env, monkeypatch):
    cid, key, awb, reply = confirm_reattempt_during_outage(env, monkeypatch)
    assert "couldn't update our system" in reply[0]
    assert not env.mock.writes(key)
    assert conv(env, cid)["status"] == "handoff"
    wb = env.client.get("/api/writebacks").json()
    assert len(wb) == 1 and wb[0]["status"] == "failed" and wb[0]["attempts"] == 1
    assert "body" not in wb[0]                                   # address text never leaves via the ops API
    assert env.client.get("/api/metrics").json()["writeback"]["pending_retry"] == 1
    assert env.client.get("/health").json()["writeback_backlog"] == 1

    env.mock.down = False
    assert recover(env, force=True)["done"] == 1
    assert len(env.mock.writes(key, "reattempt")) == 1
    c = conv(env, cid)
    assert c["status"] == "resolved" and c["outcome"] == "reattempt" and not c["needs_ops_reason"]
    assert "scheduled" in c["messages"][-1]["text"] and c["messages"][-1]["direction"] == "agent"
    kinds = [e["kind"] for e in c["timeline"]]
    assert "writeback_queued" in kinds and "writeback_recovered" in kinds
    # running recovery again must not write again
    assert sum(recover(env, force=True).values()) == 0
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_recovery_respects_the_backoff_schedule(env, monkeypatch):
    monkeypatch.setenv("RECOVERY_BASE_S", "3600")
    cid, key, awb, _ = confirm_reattempt_during_outage(env, monkeypatch)
    env.mock.down = False
    assert sum(recover(env).values()) == 0 and not env.mock.writes(key)       # not due yet
    assert recover(env, force=True)["done"] == 1


def test_recovery_after_lost_response_does_not_double_apply_without_server_dedupe(env, monkeypatch):
    """Worst case end-to-end: the write lands, its response is lost, the follow-up read is also down, and the TMS has
    no idempotency support. The write is queued; recovery verifies first and finds it already applied."""
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "3")
    cid, key, awb, _ = confirm_reattempt_during_outage(env, monkeypatch, lose_first_write=True, dedupe=False, fail_gets=True)
    assert len(env.mock.writes(key, "reattempt")) == 1
    assert conv(env, cid)["status"] == "handoff"
    env.mock.fail_gets = False
    assert recover(env, force=True)["done"] == 1
    assert len(env.mock.writes(key, "reattempt")) == 1
    assert conv(env, cid)["status"] == "resolved"


def test_rejected_on_recovery_is_not_retried_and_goes_to_the_desk(env, monkeypatch):
    cid, key, awb, _ = confirm_reattempt_during_outage(env, monkeypatch)
    env.mock.down, env.mock.reject_writes = False, True
    assert recover(env, force=True)["rejected"] == 1
    c = conv(env, cid)
    assert c["status"] == "handoff" and "rejected" in c["needs_ops_reason"]
    calls = env.mock.calls
    assert sum(recover(env, force=True).values()) == 0 and env.mock.calls == calls


def test_abandoned_after_max_attempts_then_manual_retry_by_key(env, monkeypatch):
    monkeypatch.setenv("RECOVERY_MAX_ATTEMPTS", "2")
    cid, key, awb, _ = confirm_reattempt_during_outage(env, monkeypatch)
    assert recover(env, force=True)["abandoned"] == 1               # 2nd attempt, TMS still down
    row = env.client.get("/api/writebacks?status=abandoned").json()[0]
    assert "manual" in conv(env, cid)["needs_ops_reason"]
    calls = env.mock.calls
    assert sum(recover(env, force=True).values()) == 0 and env.mock.calls == calls
    env.mock.down = False
    assert recover(env, key=row["idem_key"])["done"] == 1           # the desk presses "retry"
    assert conv(env, cid)["status"] == "resolved"


def test_opt_out_survives_an_outage(env, monkeypatch):
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "2")
    cid, key, awb, _ = env.new()
    env.mock.down = True
    assert len(env.say(cid, "STOP")) == 1                            # customer is silenced locally, immediately
    assert conv(env, cid)["status"] == "opted_out" and not env.mock.writes(key)
    env.mock.down = False
    assert recover(env, force=True)["done"] == 1
    assert len(env.mock.writes(key, "opt_out")) == 1
    assert env.say(cid, "hello") == []


def test_recovered_write_stays_silent_when_a_human_has_the_chat(env, monkeypatch):
    cid, key, awb, _ = confirm_reattempt_during_outage(env, monkeypatch)
    env.client.post(f"/api/conversations/{cid}/takeover", json={})
    before = len(conv(env, cid)["messages"])
    env.mock.down = False
    recover(env, force=True)
    c = conv(env, cid)
    assert c["outcome"] == "reattempt" and len(c["messages"]) == before     # desk tells the customer itself
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_stale_pending_write_from_a_crash_is_recovered(env):
    """Process died after recording 'pending' but before the TMS call finished."""
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning")
    from app.config import now_ist
    from datetime import timedelta
    body = tms.reattempt_body((now_ist() + timedelta(days=1)).date().isoformat(), "morning")
    k = tms.idem_key(awb, "reattempt", body)
    import json
    db.x("INSERT INTO writes(idem_key,awb,action,status,conversation_id,created_at,body,attempts,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (k, awb, "reattempt", "pending", cid, time.time() - 600, json.dumps(body), 1, time.time() - 600))
    assert recover(env)["done"] == 1
    assert len(env.mock.writes(key, "reattempt")) == 1 and conv(env, cid)["status"] == "resolved"


# ---------------------------------------------------------------- exactly-once under concurrency
def test_concurrent_confirmations_apply_once_even_without_server_dedupe(env):
    env.mock.dedupe = False
    cid1, key, awb, _ = env.new()
    r = env.client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": key}).json()
    cid2 = r["conversation_id"]
    for c in (cid1, cid2):
        env.say(c, "tomorrow morning")
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda c: env.say(c, "yes"), [cid1, cid1, cid2, cid2]))
    assert len(env.mock.writes(key, "reattempt")) == 1
    assert conv(env, cid1)["status"] == "resolved" and conv(env, cid2)["status"] == "resolved"


# ---------------------------------------------------------------- misc fixes
def test_unknown_awb_from_the_tms_is_a_404_not_a_502(env):
    env.mock.ndr_404_unknown = True
    key = httpx.post(env.base + "/v1/sandbox/tenants", json={"name": "x"}).json()["api_key"]
    r = env.client.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": key})
    assert r.status_code == 404


def test_old_database_is_migrated_in_place(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE writes(idem_key TEXT PRIMARY KEY, awb TEXT, action TEXT, status TEXT, response TEXT, conversation_id TEXT, created_at REAL)")
    c.execute("INSERT INTO writes VALUES('k1','A1','reattempt','done','{}','c1',1.0)")
    c.commit(); c.close()
    monkeypatch.setenv("DB_PATH", path)
    db.reset()
    try:
        cols = {r["name"] for r in db.conn().execute("PRAGMA table_info(writes)")}
        assert {"body", "attempts", "last_error", "next_retry_at", "updated_at"} <= cols
        assert db.one("SELECT status FROM writes WHERE idem_key='k1'")["status"] == "done"
    finally:
        db.reset()


def test_awb_lookup_works_when_the_tms_returns_a_bare_ndr_object(env):
    """Regression: an NDR has its own 'items' (line items); the parser used to mistake them for the result list."""
    env.mock.bare_ndr_for_awb = True
    cid, key, awb, msgs = env.new()
    assert msgs and conv(env, cid)["awb"] == awb
