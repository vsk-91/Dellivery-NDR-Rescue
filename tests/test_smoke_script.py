"""The real-TMS smoke script is itself tested here (against the mock); on your machine it runs against the real sandbox."""
import httpx

from scripts import smoke_test


def test_smoke_script_runs_every_flow_and_proves_the_writebacks(env):
    key = httpx.post(env.base + "/v1/sandbox/tenants", json={"name": "s"}).json()["api_key"]
    for _ in range(130):          # a feed big enough for the pagination check
        httpx.post(env.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"}, json={"reason_code": "CUSTOMER_NOT_REACHABLE"})
    rep = smoke_test.run(env.base, key, env.client)
    assert not rep.failed, [r for r in rep.rows if r[0] == "FAIL"]
    passed = [r[1] for r in rep.rows if r[0] == "PASS"]
    for action in ("reattempt", "address", "prepaid", "rto", "opt_out"):
        assert f"[{action}] write-back visible in TMS shipment" in passed
    assert "replaying the same write (same Idempotency-Key) does not change the shipment" in passed
