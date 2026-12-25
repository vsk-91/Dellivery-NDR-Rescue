import asyncio
import time

import httpx
import pytest

from app import tms
from app.tms import RateLimiter, TmsClient, TmsError, items_of


def mk(env, n=0, reason="CUSTOMER_NOT_REACHABLE"):
    key = httpx.post(env.base + "/v1/sandbox/tenants", json={"name": "x"}).json()["api_key"]
    awbs = [httpx.post(env.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"},
                       json={"reason_code": reason}).json()["awb"] for _ in range(max(n, 1))]
    return key, awbs


def run(coro):
    return asyncio.run(coro)


def test_pagination_walks_every_page(env):
    key, awbs = mk(env, 7)

    async def go():
        return [x["awb"] async for x in TmsClient(key).iter_ndr("open", per_page=3)]
    assert run(go()) == awbs


def test_retries_random_500s(env):
    env.mock.fail_rate = 0.5
    key, awbs = mk(env)
    env.mock.fail_rate = 0.5

    async def go():
        return await TmsClient(key).get_ndr(awbs[0])
    assert run(go())["awb"] == awbs[0]


def test_lost_response_with_server_side_dedupe_writes_once(env):
    env.mock.lose_first_write = True
    key, awbs = mk(env)

    async def go():
        return await TmsClient(key).reattempt(awbs[0], "2026-12-22", "morning")
    run(go())
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_lost_response_without_dedupe_is_caught_by_verify_before_retry(env):
    """Worst case: the TMS ignores Idempotency-Key AND loses the response. We read the shipment before
    retrying, see the write landed, and do not send it a second time."""
    env.mock.lose_first_write, env.mock.dedupe = True, False
    key, awbs = mk(env)

    async def go():
        return await TmsClient(key).reattempt(awbs[0], "2026-12-22", "morning")
    run(go())
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_same_write_twice_is_deduped_by_key(env):
    key, awbs = mk(env)

    async def go():
        c = TmsClient(key)
        await c.reattempt(awbs[0], "2026-12-22", "morning")
        await c.reattempt(awbs[0], "2026-12-22", "morning")
    run(go())
    assert len(env.mock.writes(key, "reattempt")) == 1


def test_4xx_is_not_retried(env):
    key, awbs = mk(env)
    before = env.mock.calls

    async def go():
        await TmsClient(key).reattempt(awbs[0], "2026-12-27", "morning")   # a Sunday
    with pytest.raises(TmsError):
        run(go())
    assert env.mock.calls - before == 1


def test_429_honours_retry_after(env):
    env.mock.rate_limit, env.mock.window = 2, 1.0
    key, awbs = mk(env)       # sandbox/ndr isn't gated, so the budget is untouched
    t0 = time.time()

    async def go():
        c = TmsClient(key)
        for _ in range(3):
            await c.get_shipment(awbs[0])
    run(go())
    assert time.time() - t0 >= 0.9


def test_rate_limiter_never_exceeds_window():
    async def go():
        rl = RateLimiter(5)
        stamps = []
        # shrink the window for the test by pre-filling
        for _ in range(5):
            await rl.acquire(); stamps.append(time.monotonic())
        rl.calls = type(rl.calls)(t - 59.7 for t in rl.calls)    # oldest call is now 0.3s from expiry
        t0 = time.monotonic()
        await rl.acquire()
        return time.monotonic() - t0
    assert 0.2 < run(go()) < 1.0


def test_tolerates_other_payload_shapes():
    assert items_of({"data": [{"awb": "A"}]}) == [{"awb": "A"}]
    assert items_of({"results": {"items": [{"awb": "B"}]}}) == [{"awb": "B"}]
    assert items_of([{"awb": "C"}]) == [{"awb": "C"}]
    assert items_of({"awb": "D"}) == [{"awb": "D"}]
    # a bare NDR carries its own "items" (line items): it is a record, not a page of records
    ndr = {"awb": "E", "items": [{"sku": "S1", "name": "Kurta", "qty": 1}]}
    assert items_of(ndr) == [ndr]
    assert items_of({"items": [ndr], "next_page": None}) == [ndr]


def test_end_to_end_conversation_survives_chaos_without_double_booking(env):
    env.mock.fail_rate, env.mock.lose_first_write, env.mock.dedupe = 0.3, True, False
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow afternoon"); env.say(cid, "yes")
    assert len(env.mock.writes(key, "reattempt")) == 1
