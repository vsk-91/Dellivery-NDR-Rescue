"""TMS client: token-bucket rate limit, retries with exponential backoff + jitter, overall deadline,
circuit breaker, pagination, idempotent write-backs (Idempotency-Key + verify-before-retry when a
response is lost, including one last verification after retries are exhausted)."""
import asyncio
import hashlib
import json
import logging
import random
import re
import time
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .config import settings

log = logging.getLogger("app.tms")


class TmsError(Exception):
    """Non-retryable (4xx) answer from the TMS."""
    def __init__(self, status, body):
        super().__init__(f"TMS {status}")
        self.status, self.body = status, body


class TmsUnavailable(Exception):
    """Retries exhausted / deadline hit / circuit open; the outcome of a write may be unknown."""


class RateLimiter:
    """Sliding-window limiter: at most `limit` calls in any 60s window."""
    def __init__(self, limit):
        self.limit, self.calls, self.lock = limit, deque(), asyncio.Lock()
        self.penalty_until = 0.0

    async def acquire(self):
        while True:
            async with self.lock:
                now = time.monotonic()
                while self.calls and now - self.calls[0] >= 60:
                    self.calls.popleft()
                wait = 0.0
                if now < self.penalty_until:
                    wait = self.penalty_until - now
                elif len(self.calls) >= self.limit:
                    wait = 60 - (now - self.calls[0]) + 0.05
                else:
                    self.calls.append(now)
                    return
            await asyncio.sleep(wait)

    def penalise(self, seconds):
        self.penalty_until = max(self.penalty_until, time.monotonic() + seconds)


class Breaker:
    """Per-key circuit breaker. After N consecutive transport/5xx failures we fail fast for a cooldown, so an
    outage does not burn the 30 requests/minute budget on retries that cannot succeed."""
    def __init__(self):
        self.failures, self.open_until = 0, 0.0

    def allow(self):
        return time.monotonic() >= self.open_until

    def success(self):
        self.failures = 0

    def failure(self):
        self.failures += 1
        if self.failures >= settings.breaker_threshold:
            self.open_until = time.monotonic() + settings.breaker_cooldown_s


_limiters, _breakers, _clients = {}, {}, {}


def _hash(key):
    return hashlib.sha1(key.encode()).hexdigest()


def _limiter(key):
    k, lim = _hash(key), settings.rate_limit_per_min
    if k not in _limiters or _limiters[k].limit != lim:
        _limiters[k] = RateLimiter(lim)
    return _limiters[k]


def _breaker(key):
    return _breakers.setdefault(_hash(key), Breaker())


def http():
    """One AsyncClient per running event loop (production has exactly one)."""
    loop = asyncio.get_running_loop()
    c = _clients.get(id(loop))
    if c is None or c.is_closed:
        c = _clients[id(loop)] = httpx.AsyncClient()
    return c


def reset():
    _clients.clear()
    _limiters.clear()
    _breakers.clear()


def parse_retry_after(value, now=None):
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date), capped; None if unusable."""
    if value is None:
        return None
    v = str(value).strip()
    try:
        secs = float(v)
    except ValueError:
        try:
            dt = parsedate_to_datetime(v)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = (dt - (now or datetime.now(timezone.utc))).total_seconds()
    return min(max(secs, 0.0), settings.retry_after_cap_s)


def items_of(payload):
    """Tolerant extraction of a list of records from a paginated payload."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if "awb" in payload:        # a bare record (an NDR also has its own "items": its line items)
            return [payload]
        for k in ("items", "data", "results", "ndrs", "events", "ndr", "records"):
            v = payload.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = items_of(v)
                if inner:
                    return inner
    return []


def strings_of(o):
    """All string/number VALUES in a JSON document (keys excluded, so a field named 'rto' is not evidence)."""
    if isinstance(o, dict):
        return [x for v in o.values() for x in strings_of(v)]
    if isinstance(o, list):
        return [x for v in o for x in strings_of(v)]
    return [str(o)] if o is not None and not isinstance(o, bool) else []


def idem_key(awb, action, params):
    raw = json.dumps([awb, action, params], sort_keys=True, ensure_ascii=False)
    return "dly-" + hashlib.sha256(raw.encode()).hexdigest()[:40]


# ---- write catalogue: one place that knows each action's path, body and "did it land?" evidence ----
ACTIONS = {
    "reattempt": "/v1/shipments/{awb}/reattempt",
    "address": "/v1/shipments/{awb}/address",
    "prepaid": "/v1/shipments/{awb}/payment-mode",
    "rto": "/v1/shipments/{awb}/rto",
    "opt_out": "/v1/shipments/{awb}/opt-out",
}


def reattempt_body(date, slot, note="Rescheduled via WhatsApp agent"):
    return {"date": date, "slot": slot, "note": note}


def address_body(line1, landmark, city, pincode):
    return {"line1": line1, "landmark": landmark or "", "city": city, "pincode": pincode}


def prepaid_body():
    return {"mode": "prepaid"}


def rto_body(reason):
    return {"reason": reason}


def opt_out_body():
    return {}


def markers_for(action, body):
    """Regexes that must all appear in the shipment's string values if the write has been applied."""
    if action == "reattempt":
        return [re.escape(body["date"]), re.escape(body["slot"])]
    if action == "address":
        return [re.escape(body["pincode"]), re.escape(body["line1"][:12].lower())]
    if action == "prepaid":
        return [r"prepaid"]
    if action == "rto":
        return [r"(?<![a-z])rto"]
    return [r"opt(?:ed)?[\s_-]?out"]


class TmsClient:
    def __init__(self, api_key, trace=None):
        self.key = api_key
        self.trace = trace or (lambda **kw: None)
        self.rl = _limiter(api_key)
        self.breaker = _breaker(api_key)

    # ---- low level ----
    async def _backoff(self, attempt, deadline, retry_after=None):
        d = retry_after if retry_after is not None else min(8.0, settings.backoff_base * (2 ** attempt)) * (0.5 + random.random())
        await asyncio.sleep(max(0.0, min(d, deadline - time.monotonic())))

    async def _verified(self, verify, method, path, attempt):
        """True = the write has landed, False = it has not, None = could not tell (never retry blind on None)."""
        try:
            applied = await asyncio.wait_for(verify(), timeout=settings.tms_timeout * 2)
        except Exception as e:
            log.warning("verify inconclusive: %s", type(e).__name__)
            return None
        if applied:
            self.trace(method=method, path=path, status="verified-applied", attempt=attempt)
        return bool(applied)

    async def request(self, method, path, *, params=None, body=None, idem=None, verify=None, verify_first=False):
        """verify: async callable -> bool ("has this write already landed?"). It runs before retrying a write after an
        ambiguous failure, once more after retries/deadline are exhausted, and first when verify_first (recovery)."""
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        if idem:
            headers["Idempotency-Key"] = idem
        url = settings.tms_base_url + path
        is_write = method.upper() != "GET"
        deadline = time.monotonic() + settings.tms_deadline
        ambiguous, inconclusive, last = False, False, "no attempt"
        if is_write and verify is not None and verify_first:
            v = await self._verified(verify, method, path, -1)
            if v:
                return {"_verified": True}
            if v is None:
                raise TmsUnavailable(f"{method} {path} not sent: could not verify current state")
        for attempt in range(settings.tms_max_attempts):
            if time.monotonic() >= deadline:
                last = "deadline"
                break
            if not self.breaker.allow():
                last = "circuit open"
                self.trace(method=method, path=path, status="circuit-open", attempt=attempt)
                break
            if is_write and ambiguous and verify is not None:
                v = await self._verified(verify, method, path, attempt)
                if v:
                    return {"_verified": True}
                if v is None:       # a lost response and no way to check: do not risk a duplicate, leave it to recovery
                    inconclusive, last = True, "verification inconclusive"
                    break
            await self.rl.acquire()
            t0 = time.monotonic()
            try:
                r = await http().request(method, url, params=params, json=body, headers=headers,
                                         timeout=max(0.05, min(settings.tms_timeout, deadline - time.monotonic())))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                ambiguous = True
                last = type(e).__name__
                self.breaker.failure()
                self.trace(method=method, path=path, status=last, attempt=attempt, idem=idem)
                await self._backoff(attempt, deadline)
                continue
            self.trace(method=method, path=path, status=r.status_code, attempt=attempt, idem=idem,
                       ms=int((time.monotonic() - t0) * 1000))
            if 200 <= r.status_code < 300:
                self.breaker.success()
                try:
                    return r.json() if r.content else {}
                except ValueError:
                    return {}
            if r.status_code == 429:
                self.breaker.success()          # the server is healthy, just busy
                wait = parse_retry_after(r.headers.get("Retry-After"))
                if wait is not None:
                    self.rl.penalise(wait)
                last = "429"
                await self._backoff(attempt, deadline, wait)
                continue
            if r.status_code >= 500:
                ambiguous = True                # a 5xx on a write may still have been applied
                last = str(r.status_code)
                self.breaker.failure()
                await self._backoff(attempt, deadline)
                continue
            self.breaker.success()
            if r.status_code == 409 and is_write:
                return {"_duplicate": True}
            try:
                body_j = r.json()
            except ValueError:
                body_j = {"text": r.text[:200]}
            raise TmsError(r.status_code, body_j)
        # exhausted: a write whose response was lost may have landed, so look once more before giving up
        if is_write and ambiguous and verify is not None and not inconclusive:
            if await self._verified(verify, method, path, settings.tms_max_attempts):
                return {"_verified": True}
        raise TmsUnavailable(f"{method} {path} failed ({last})")

    # ---- reads ----
    async def get_ndr(self, awb):
        p = await self.request("GET", "/v1/ndr", params={"awb": awb})
        for it in items_of(p):
            if it.get("awb") == awb:
                return it
        return None

    async def ndr_page(self, status="open", page=1, per_page=50):
        """One page of NDR events: (items, next_page or None)."""
        p = await self.request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page})
        return items_of(p), (p.get("next_page") if isinstance(p, dict) else None)

    async def iter_ndr(self, status="open", per_page=50, max_pages=None):
        page, n = 1, 0
        while page:
            items, nxt = await self.ndr_page(status, page, per_page)
            for it in items:
                yield it
            n += 1
            page = nxt if nxt and (max_pages is None or n < max_pages) else None

    async def get_shipment(self, awb):
        return await self.request("GET", f"/v1/shipments/{awb}")

    async def check_pincode(self, pin):
        """True/False; None if the TMS can't tell us (then the address write is the final judge)."""
        try:
            p = await self.request("GET", f"/v1/pincodes/{pin}")
        except TmsError as e:
            if e.status == 404:
                return False
            raise
        if isinstance(p, dict):
            for k, v in p.items():
                if isinstance(v, bool) and ("serviceab" in k.lower() or "deliver" in k.lower()):
                    return v
            blob = json.dumps(p).lower()
            if "not serviceable" in blob or "unserviceable" in blob:
                return False
        return True

    # ---- idempotent writes ----
    async def write(self, awb, action, body, verify_first=False):
        """Returns (idempotency_key, response). verify_first: look at the shipment before the first send
        (used when replaying a write that may already have been applied)."""
        key = idem_key(awb, action, body)
        markers = markers_for(action, body)

        async def verify():
            blob = " | ".join(strings_of(await self.get_shipment(awb))).lower()
            return all(re.search(m, blob) for m in markers)

        res = await self.request("POST", ACTIONS[action].format(awb=awb), body=body, idem=key, verify=verify,
                                 verify_first=verify_first)
        return key, res

    async def reattempt(self, awb, date, slot, note="Rescheduled via WhatsApp agent"):
        return await self.write(awb, "reattempt", reattempt_body(date, slot, note))

    async def update_address(self, awb, line1, landmark, city, pincode):
        return await self.write(awb, "address", address_body(line1, landmark, city, pincode))

    async def switch_prepaid(self, awb):
        return await self.write(awb, "prepaid", prepaid_body())

    async def rto(self, awb, reason):
        return await self.write(awb, "rto", rto_body(reason))

    async def opt_out(self, awb):
        return await self.write(awb, "opt_out", opt_out_body())
