"""A mock of the Dellivery TMS sandbox: pagination, 30 req/min limit (429), random 500s, lost responses
(write applied but the response is dropped), and Idempotency-Key dedupe (switchable)."""
import asyncio
import itertools
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

IST = timezone(timedelta(hours=5, minutes=30))
BAD_PINS = {"000000", "999999", "123456"}


class MockTMS:
    def __init__(self, fail_rate=0.0, lose_first_write=False, dedupe=True, rate_limit=30, seed=1, now=None, window=60.0):
        self.window = window
        self.bare_ndr_for_awb = False
        self.down = self.fail_gets = self.fail_posts = self.reject_writes = self.ndr_404_unknown = False
        self.delay = 0.0
        self.fail_rate, self.lose_first_write, self.dedupe = fail_rate, lose_first_write, dedupe
        self.rate_limit, self.rng = rate_limit, random.Random(seed)
        self.tenants = {}
        self.now = now           # callable returning aware datetime (IST)
        self.calls = 0
        self.app = self._build()

    def _today(self):
        return (self.now() if self.now else datetime.now(IST)).date()

    def tenant(self, key):
        t = self.tenants.get(key)
        if not t:
            raise HTTPException(401, "bad key")
        return t

    def writes(self, key, action=None):
        w = self.tenants[key]["writes"]
        return [x for x in w if action is None or x["action"] == action]

    def _build(self):
        app = FastAPI()
        counter = itertools.count(1)

        @app.get("/")
        async def docs():
            return PlainTextResponse("Dellivery TMS API (mock)")

        @app.post("/v1/sandbox/tenants")
        async def mk(body: dict):
            key = "k_" + uuid.uuid4().hex[:10]
            self.tenants[key] = {"ndrs": {}, "ship": {}, "writes": [], "idem": {}, "lost": set(), "hits": []}
            return {"api_key": key, "name": body.get("name")}

        @app.post("/v1/sandbox/ndr")
        async def mk_ndr(body: dict, request: Request):
            key = request.headers["authorization"].split()[-1]
            t = self.tenant(key)
            n = next(counter)
            awb = f"DLVMOCK{n:06d}"
            ndr = {"ndr_id": f"NDRMOCK{n:06d}", "awb": awb, "brand": body.get("brand", "Plum"),
                   "reason_code": body["reason_code"], "attempt_no": 1, "payment_mode": "COD", "cod_amount": 499,
                   "customer": {"name": body.get("customer_name", "Asha Rao"), "phone": f"98{n:08d}"[:10],
                                "preferred_language": body.get("language")},
                   "address": {"line1": "12, Test Road", "city": body.get("city", "Pune"), "pincode": "411001"},
                   "items": [{"sku": "S1", "name": "Kurta", "qty": 1}]}
            t["ndrs"][awb] = ndr
            t["ship"][awb] = {"awb": awb, "status": "NDR_OPEN", "payment_mode": "COD", "address": dict(ndr["address"]),
                              "reattempts": [], "timeline": [{"event": "ndr_created"}]}
            return ndr

        async def gate(request, write=False):
            key = request.headers.get("authorization", "").split()[-1]
            t = self.tenant(key)
            self.calls += 1
            now = time.time()
            t["hits"] = [h for h in t["hits"] if now - h < self.window]
            if len(t["hits"]) >= self.rate_limit:
                wait = max(0.1, self.window - (now - t["hits"][0]))
                raise HTTPException(429, "slow down", headers={"Retry-After": f"{wait:.2f}"})
            t["hits"].append(now)
            if self.down:
                raise HTTPException(503, "outage")
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.rng.random() < self.fail_rate:
                raise HTTPException(500, "random failure")
            return key, t

        @app.get("/v1/ndr")
        async def ndrs(request: Request, status: str = "open", page: int = 1, per_page: int = 50, awb: str = None):
            key, t = await gate(request)
            items = list(t["ndrs"].values())
            if awb:
                items = [i for i in items if i["awb"] == awb]
                if not items and self.ndr_404_unknown:
                    raise HTTPException(404, "unknown awb")
                if items and self.bare_ndr_for_awb:        # some APIs answer a single-record lookup with the bare object
                    return items[0]
            chunk = items[(page - 1) * per_page: page * per_page]
            nxt = page + 1 if page * per_page < len(items) else None
            return {"items": chunk, "page": page, "per_page": per_page, "next_page": nxt}

        @app.get("/v1/shipments/{awb}")
        async def ship(awb: str, request: Request):
            key, t = await gate(request)
            if self.fail_gets:
                raise HTTPException(500, "read outage")
            if awb not in t["ship"]:
                raise HTTPException(404, "nope")
            return t["ship"][awb]

        @app.get("/v1/pincodes/{pin}")
        async def pin(pin: str, request: Request):
            await gate(request)
            return {"pincode": pin, "serviceable": pin not in BAD_PINS and len(pin) == 6}

        async def do_write(action, awb, body, request, apply):
            key, t = await gate(request, True)
            if self.reject_writes:
                raise HTTPException(400, "rejected")
            if self.fail_posts:
                raise HTTPException(500, "write outage")
            if awb not in t["ship"]:
                raise HTTPException(404, "no shipment")
            idem = request.headers.get("idempotency-key")
            if self.dedupe and idem and idem in t["idem"]:
                return t["idem"][idem]
            err = apply(t["ship"][awb], body)
            if err:
                raise HTTPException(400, err)
            t["writes"].append({"action": action, "awb": awb, "body": body, "idem": idem})
            res = {"ok": True, "awb": awb, "action": action}
            if idem:
                t["idem"][idem] = res
            if self.lose_first_write and (action, awb) not in t["lost"]:
                t["lost"].add((action, awb))
                raise HTTPException(500, "response lost after apply")
            return res

        @app.post("/v1/shipments/{awb}/reattempt")
        async def reattempt(awb: str, body: dict, request: Request):
            def apply(s, b):
                d = datetime.fromisoformat(b["date"]).date()
                delta = (d - self._today()).days
                if delta < 0 or delta > 3 or d.weekday() == 6:
                    return "invalid date"
                if b.get("slot") not in ("morning", "afternoon", "evening"):
                    return "invalid slot"
                s["reattempts"].append({"date": b["date"], "slot": b["slot"]})
                s["status"] = "REATTEMPT_SCHEDULED"
                s["timeline"].append({"event": "reattempt", "detail": f'{b["date"]} {b["slot"]}'})
            return await do_write("reattempt", awb, body, request, apply)

        @app.post("/v1/shipments/{awb}/address")
        async def address(awb: str, body: dict, request: Request):
            def apply(s, b):
                if len(b.get("pincode", "")) != 6 or b["pincode"] in BAD_PINS:
                    return "pincode not serviceable"
                s["address"] = {k: b.get(k) for k in ("line1", "landmark", "city", "pincode")}
                s["timeline"].append({"event": "address_updated"})
            return await do_write("address", awb, body, request, apply)

        @app.post("/v1/shipments/{awb}/payment-mode")
        async def pay(awb: str, body: dict, request: Request):
            def apply(s, b):
                s["payment_mode"] = "PREPAID"
                s["timeline"].append({"event": "payment_mode", "detail": "prepaid"})
            return await do_write("prepaid", awb, body, request, apply)

        @app.post("/v1/shipments/{awb}/rto")
        async def rto(awb: str, body: dict, request: Request):
            def apply(s, b):
                s["status"] = "RTO_INITIATED"
                s["timeline"].append({"event": "rto", "detail": b.get("reason")})
            return await do_write("rto", awb, body, request, apply)

        @app.post("/v1/shipments/{awb}/opt-out")
        async def optout(awb: str, request: Request):
            def apply(s, b):
                s["opted_out"] = True
                s["timeline"].append({"event": "opt_out"})
            return await do_write("opt_out", awb, {}, request, apply)

        return app
