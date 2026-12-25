"""Smoke test against the REAL Dellivery TMS sandbox (no mock). Run it on your machine before/after deploying.

  python -m scripts.smoke_test                       # app runs in-process, real TMS, temp database
  python -m scripts.smoke_test --app https://YOUR-APP.onrender.com
  python -m scripts.smoke_test --key <existing TMS key>

It creates fresh NDRs through POST /v1/sandbox/ndr, drives real conversations through the app's /api/eval hooks, then reads
the shipment back from the TMS to prove each write-back landed. Exit code 1 if anything FAILs.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
SANDBOX = "https://d2fx6o52qv8n2b.cloudfront.net"
NEEDED = ("ndr_id", "awb", "brand", "reason_code", "customer", "address", "items")


class Report:
    def __init__(self):
        self.rows = []

    def add(self, level, name, evidence=""):
        self.rows.append((level, name, evidence))
        print(f"{level:5} {name}" + (f"  | {evidence}" if evidence else ""), flush=True)

    def ok(self, n, e=""): self.add("PASS", n, e)
    def warn(self, n, e=""): self.add("WARN", n, e)
    def fail(self, n, e=""): self.add("FAIL", n, e)
    def check(self, cond, n, e=""): (self.ok if cond else self.fail)(n, e)
    @property
    def failed(self): return any(r[0] == "FAIL" for r in self.rows)


def _json(r):
    try:
        return r.json()
    except ValueError:
        return {"text": r.text[:200]}


def run(tms_base, key, app):
    """app: an httpx.Client (with base_url) or Starlette TestClient for the NDR Rescue service."""
    import httpx

    os.environ["TMS_BASE_URL"] = tms_base
    from app import tms
    from app.config import now_ist
    tms.reset()
    rep = Report()
    H = lambda k: {"Authorization": f"Bearer {k}"}

    # 1. reachability + key
    try:
        r = httpx.get(tms_base + "/", timeout=20)
        rep.check(r.status_code == 200, "TMS reachable", f"GET / -> {r.status_code}")
    except Exception as e:
        rep.fail("TMS reachable", type(e).__name__)
        return rep
    if not key:
        r = httpx.post(tms_base + "/v1/sandbox/tenants", json={"name": f"smoke-{int(time.time())}"}, timeout=30)
        key = (_json(r) or {}).get("api_key") or (_json(r) or {}).get("key")
        rep.check(bool(key), "created sandbox tenant", f"POST /v1/sandbox/tenants -> {r.status_code}, fields {sorted(_json(r))}")
        if not key:
            return rep
    client = tms.TmsClient(key)

    # 2. NDR feed shape + pagination through the production client
    try:
        items, nxt = asyncio.run(client.ndr_page("open", 1, 5))
        rep.check(len(items) > 0, "NDR feed returns events", f"{len(items)} items, next_page={nxt}")
        if items:
            missing = [f for f in NEEDED if f not in items[0]]
            rep.check(not missing, "NDR record has the fields the agent reads", f"missing={missing}, keys={sorted(items[0])}")
        seen, page, pages = set(), 1, 0

        async def walk():
            nonlocal page, pages
            while page and pages < 3:
                its, nx = await client.ndr_page("open", page, 50)
                seen.update(i["awb"] for i in its)
                pages += 1
                page = nx
        asyncio.run(walk())
        rep.check(len(seen) > 50, "pagination walks several pages without repeats", f"{len(seen)} distinct AWBs in {pages} pages")
    except Exception as e:
        rep.fail("NDR feed", f"{type(e).__name__}: {e}")
    # 3. pincode serviceability shape
    for pin in ("411021", "000000"):
        try:
            raw = httpx.get(f"{tms_base}/v1/pincodes/{pin}", headers=H(key), timeout=20)
            res = asyncio.run(client.check_pincode(pin))
            rep.ok(f"pincode {pin}", f"raw {raw.status_code} {json.dumps(_json(raw))[:120]} -> parsed serviceable={res}")
        except Exception as e:
            rep.fail(f"pincode {pin}", type(e).__name__)

    # 4. app health + poller
    h = app.get("/health")
    rep.check(h.status_code == 200, "app /health", json.dumps(h.json())[:300] if h.status_code == 200 else str(h.status_code))
    # 5. end-to-end conversations + write-back evidence
    today = now_ist()
    off = next(o for o in (1, 2, 3) if (today + timedelta(days=o)).weekday() != 6)
    when = {1: "tomorrow", 2: "day after tomorrow", 3: "in 3 days"}[off]
    want_date = (today + timedelta(days=off)).date().isoformat()
    flows = [
        ("reattempt", "CUSTOMER_NOT_REACHABLE", [f"{when} evening please", "yes, correct"], {"date": want_date, "slot": "evening"}),
        ("address", "ADDRESS_ISSUE", ["__ADDRESS__", "yes, correct"], None),
        ("prepaid", "COD_NOT_READY", ["I will pay online, send me the link", "yes"], {}),
        ("rto", "CUSTOMER_REFUSED", ["I never ordered this, cancel it", "yes"], {}),
        ("opt_out", "CUSTOMER_NOT_REACHABLE", ["STOP"], {}),
    ]
    first_reattempt = None
    for action, reason, turns, body in flows:
        r = httpx.post(tms_base + "/v1/sandbox/ndr", headers=H(key), json={"reason_code": reason, "language": "en", "customer_name": "Smoke Test"}, timeout=30)
        ndr = _json(r)
        ndr = (tms.items_of(ndr) or [ndr])[0]
        awb = ndr.get("awb")
        if not awb:
            rep.fail(f"[{action}] create NDR", f"{r.status_code} {json.dumps(_json(r))[:200]}")
            continue
        st = app.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
        if st.status_code != 200 or not st.json().get("messages"):
            rep.fail(f"[{action}] start conversation", f"{st.status_code} {st.text[:200]}")
            continue
        cid = st.json()["conversation_id"]
        rep.ok(f"[{action}] conversation started", st.json()["messages"][0]["text"][:80])
        replies = []
        for t in turns:
            if t == "__ADDRESS__":
                pin = (ndr.get("address") or {}).get("pincode") or "411021"
                body = {"pincode": pin}
                t = f"Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode {pin}"
            m = app.post(f"/api/eval/conversations/{cid}/messages", json={"text": t})
            replies.append((m.json().get("messages") or [{}])[0].get("text", "") if m.status_code == 200 else f"HTTP {m.status_code}")
        rep.ok(f"[{action}] replies", " || ".join(x[:60] for x in replies))
        ship = asyncio.run(client.get_shipment(awb))
        blob = " | ".join(tms.strings_of(ship)).lower()
        marks = tms.markers_for("opt_out" if action == "opt_out" else action, {**{"date": "", "slot": "", "line1": "Flat 302", "pincode": ""}, **body})
        landed = all(re.search(m, blob) for m in marks)
        rep.check(landed, f"[{action}] write-back visible in TMS shipment", f"status={ship.get('status') if isinstance(ship, dict) else '?'} keys={sorted(ship) if isinstance(ship, dict) else ''}")
        if action == "reattempt":
            first_reattempt = (awb, want_date, ship)
    # 6. idempotency: replay the exact same write; the shipment must not change
    if first_reattempt:
        awb, date, before = first_reattempt
        try:
            asyncio.run(client.reattempt(awb, date, "evening"))
            after = asyncio.run(client.get_shipment(awb))
            same = json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
            rep.check(same, "replaying the same write (same Idempotency-Key) does not change the shipment")
        except Exception as e:
            rep.warn("idempotent replay", f"{type(e).__name__}: {e}")
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tms", default=os.environ.get("TMS_BASE_URL", SANDBOX))
    ap.add_argument("--key", default=os.environ.get("TMS_API_KEY"))
    ap.add_argument("--app", help="base URL of a deployed instance; default: run the app in-process")
    a = ap.parse_args()
    import httpx
    if a.app:
        app = httpx.Client(base_url=a.app.rstrip("/"), timeout=120)
    else:
        os.environ.update(ENABLE_EVAL_HOOKS="1", DB_PATH=tempfile.mkdtemp() + "/smoke.db", TMS_BASE_URL=a.tms)
        from fastapi.testclient import TestClient
        from app.main import app as fastapi_app
        app = TestClient(fastapi_app).__enter__()
    rep = run(a.tms.rstrip("/"), a.key, app)
    print(f"\n{sum(r[0]=='PASS' for r in rep.rows)} passed, {sum(r[0]=='WARN' for r in rep.rows)} warnings, {sum(r[0]=='FAIL' for r in rep.rows)} failed")
    sys.exit(1 if rep.failed else 0)


if __name__ == "__main__":
    main()
