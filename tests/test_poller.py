"""Automatic NDR polling and background processing."""
import time

import httpx
import pytest


def seed(env, n, reason="CUSTOMER_NOT_REACHABLE"):
    key = httpx.post(env.base + "/v1/sandbox/tenants", json={"name": "p"}).json()["api_key"]
    awbs = [httpx.post(env.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"},
                       json={"reason_code": reason, "brand": "Plum", "customer_name": f"Cust {i}"}).json()["awb"] for i in range(n)]
    return key, awbs


def poll(env):
    return env.client.post("/api/poll").json()


def convs(env):
    return env.client.get("/api/conversations?limit=1000").json()


def test_poll_without_key_reports_instead_of_crashing(env, monkeypatch):
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    assert "TMS_API_KEY" in poll(env)["error"]


def test_poll_starts_a_conversation_per_ndr_and_never_twice(env, monkeypatch):
    key, awbs = seed(env, 5)
    monkeypatch.setenv("TMS_API_KEY", key)
    assert poll(env)["started"] == 5
    assert sorted(c["awb"] for c in convs(env)) == sorted(awbs)
    assert all(c["last_message"]["direction"] == "agent" for c in convs(env))     # opening message was sent
    assert poll(env)["started"] == 0 and len(convs(env)) == 5


def test_cursor_walks_the_whole_feed_across_cycles_and_wraps(env, monkeypatch):
    """Regression: the old poller re-read only the first pages forever, starving everything after them."""
    key, awbs = seed(env, 7)
    monkeypatch.setenv("TMS_API_KEY", key)
    monkeypatch.setenv("POLL_PAGE_SIZE", "2")
    monkeypatch.setenv("POLL_MAX_PAGES", "1")
    started = [poll(env)["started"] for _ in range(4)]
    assert started == [2, 2, 2, 1]
    assert sorted(c["awb"] for c in convs(env)) == sorted(awbs)
    assert env.client.get("/health").json()["poller"]["next_page"] == 1             # reached the end, wrapped to the start
    assert poll(env)["started"] == 0                                                 # rescans from page 1, nothing new


def test_start_cap_per_cycle_does_not_skip_ndrs(env, monkeypatch):
    key, awbs = seed(env, 5)
    monkeypatch.setenv("TMS_API_KEY", key)
    monkeypatch.setenv("AUTO_START_MAX", "2")
    assert [poll(env)["started"] for _ in range(4)] == [2, 2, 1, 0]
    assert len(convs(env)) == 5


def test_poll_during_tms_outage_is_a_503_not_a_crash(env, monkeypatch):
    key, _ = seed(env, 2)
    monkeypatch.setenv("TMS_API_KEY", key)
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "2")
    env.mock.down = True
    assert env.client.post("/api/poll").status_code == 503
    env.mock.down = False
    assert poll(env)["started"] == 2


@pytest.fixture()
def fast(monkeypatch, request):
    """App whose background loop runs every 100ms (set before the app starts)."""
    for k, v in {"TICK_INTERVAL_S": "0.1", "POLL_INTERVAL_S": "0.1", "TMS_MAX_ATTEMPTS": "1"}.items():
        monkeypatch.setenv(k, v)
    return request.getfixturevalue("env")


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.1)
    return None


def test_background_loop_polls_by_itself_survives_an_outage_and_reports_health(fast, monkeypatch):
    env = fast
    key, awbs = seed(env, 3)
    monkeypatch.setenv("TMS_API_KEY", key)
    monkeypatch.setenv("AUTO_POLL", "true")
    assert wait_for(lambda: len(convs(env)) == 3), "poller did not start conversations on its own"
    h = env.client.get("/health").json()["poller"]
    assert h["enabled"] and h["total_started"] == 3 and h["last_error"] is None

    env.mock.down = True                                    # outage: more NDRs arrive, the TMS is unreachable
    key2 = httpx.post(env.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"}, json={"reason_code": "ADDRESS_ISSUE"}).json()["awb"]
    h = wait_for(lambda: (lambda p: p if p["consecutive_failures"] >= 1 else None)(env.client.get("/health").json()["poller"]))
    assert h and h["last_error"] == "TmsUnavailable"
    assert env.client.get("/health").status_code == 200     # the app itself stays up

    env.mock.down = False                                   # TMS back: the poller recovers on its own
    assert wait_for(lambda: any(c["awb"] == key2 for c in convs(env)))
    h = env.client.get("/health").json()["poller"]
    assert h["consecutive_failures"] == 0 and h["total_started"] == 4


def test_background_loop_recovers_queued_writes_by_itself(fast, monkeypatch):
    env = fast
    monkeypatch.setenv("RECOVERY_BASE_S", "0.2")
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning")
    env.mock.down = True
    env.say(cid, "yes")
    assert env.client.get(f"/api/conversations/{cid}").json()["status"] == "handoff"
    env.mock.down = False
    assert wait_for(lambda: env.client.get(f"/api/conversations/{cid}").json()["status"] == "resolved"), "write-back was not recovered"
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_webhook_trusts_only_the_awb_and_dedupes(env, monkeypatch):
    key, awbs = seed(env, 1, reason="CUSTOMER_NOT_REACHABLE")
    monkeypatch.setenv("TMS_API_KEY", key)
    forged = {"event": "ndr.created", "data": {"awb": awbs[0], "ndr_id": "X", "reason_code": "ADDRESS_ISSUE",
                                              "customer": {"name": "Mallory", "phone": "9000000000"}}}
    r = env.client.post("/api/webhooks/tms", json=forged).json()
    c = env.client.get(f"/api/conversations/{r['conversation_id']}").json()
    assert c["reason_code"] == "CUSTOMER_NOT_REACHABLE"                       # from the TMS, not the payload
    assert "Mallory" not in str(c["messages"]) and "Hi Cust," in c["messages"][0]["text"]
    assert env.client.post("/api/webhooks/tms", json=forged).json() == {"duplicate": True}
    assert poll(env)["started"] == 0                                           # poller also sees it as already started
