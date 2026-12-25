import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db, service, writeback
from .config import production_problems, production_warnings, settings
from .safety import install_log_masking, mask_phone
from .tms import TmsError, TmsUnavailable

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
install_log_masking()
log = logging.getLogger("app")
STATIC = Path(__file__).resolve().parent.parent / "static"


async def _background():
    """Housekeeping loop: reminders/hand-offs, write-back recovery (tick) and automatic NDR polling."""
    last_poll = 0.0
    while True:
        try:
            await service.tick()
        except Exception as e:
            log.warning("tick failed: %s", type(e).__name__)
        if settings.auto_poll and settings.tms_api_key and time.time() - last_poll >= settings.poll_interval_s:
            last_poll = time.time()
            await service.poll_cycle()
        await asyncio.sleep(settings.tick_interval_s)


@asynccontextmanager
async def lifespan(app):
    if settings.production:
        problems = production_problems()
        if problems:
            raise RuntimeError("Refusing to start in production: " + "; ".join(problems))
        for w in production_warnings():
            log.warning(w)
        log.info("production mode: TMS=%s auto_poll=%s eval_hooks=%s", settings.tms_base_url, settings.auto_poll, settings.eval_hooks)
    db.conn()
    task = asyncio.create_task(_background()) if settings.background_loop else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)


def _public(c):
    """Conversation as shown to ops: never exposes the TMS key; phone is masked."""
    if not c:
        return None
    d = {k: v for k, v in c.items() if k not in ("tms_key", "tenant", "state_json", "address_json", "customer_phone")}
    d["customer_phone_masked"] = mask_phone(c.get("customer_phone"))
    d["needs_ops"] = c["status"] == "handoff"
    return d


def _guard(fn):
    async def run(*a, **k):
        try:
            return await fn(*a, **k)
        except service.NotFound as e:
            raise HTTPException(404, str(e))
        except TmsError as e:
            raise HTTPException(404 if e.status == 404 else 502, f"TMS rejected the request ({e.status})")
        except TmsUnavailable:
            raise HTTPException(503, "TMS unavailable")
    return run


@app.get("/health")
async def health():
    return {"ok": True, "env": "production" if settings.production else "development", "eval_hooks": settings.eval_hooks,
            "runtime": "vercel" if settings.is_vercel else "server", "background_loop": settings.background_loop,
            "llm": settings.llm_enabled, "writeback_backlog": writeback.stats()["pending_retry"],
            "poller": service.poller_status(), "db": db.info()}


# ------------------------------------------------ eval hooks (env flag)
def _msgs(replies):
    return {"messages": [{"text": t} for t in replies]}


if settings.eval_hooks:
    @app.post("/api/eval/conversations")
    async def eval_start(body: dict = Body(...)):
        awb, key = body.get("awb"), body.get("tms_api_key")
        if not awb or not key:
            raise HTTPException(422, "awb and tms_api_key required")
        try:
            conv, msgs = await service.start_conversation(awb, key)
        except service.NotFound as e:
            raise HTTPException(404, str(e))
        except TmsError as e:
            raise HTTPException(404 if e.status == 404 else 502, f"TMS rejected the request ({e.status})")
        except TmsUnavailable:
            raise HTTPException(503, "TMS unavailable")
        return {"conversation_id": conv["id"], **_msgs(msgs)}

    @app.post("/api/eval/conversations/{cid}/messages")
    async def eval_message(cid: str, body: dict = Body(...)):
        try:
            replies = await service.handle_message(cid, body.get("text", ""))
        except service.NotFound:
            raise HTTPException(404, "conversation not found")
        return _msgs(replies)


# ------------------------------------------------ ops console API
@app.get("/api/conversations")
async def list_conversations(status: str = "", reason: str = "", language: str = "", brand: str = "",
                             q: str = "", limit: int = Query(200, le=1000)):
    sql, args = "SELECT * FROM conversations WHERE 1=1", []
    for col, val in (("status", status), ("reason_code", reason), ("language", language), ("brand", brand)):
        if val:
            sql += f" AND {col}=?"
            args.append(val)
    if q:
        sql += " AND (awb LIKE ? OR ndr_id LIKE ? OR id LIKE ?)"
        args += [f"%{q}%"] * 3
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    rows = db.q(sql, args)
    out = []
    for r in rows:
        last = db.one("SELECT direction,text FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (r["id"],))
        d = _public(r)
        d["last_message"] = last
        out.append(d)
    return out


@app.get("/api/conversations/{cid}")
async def get_conversation(cid: str):
    c = db.get_conv(cid)
    if not c:
        raise HTTPException(404, "not found")
    d = _public(c)
    d["messages"] = db.q("SELECT id,direction,text,created_at FROM messages WHERE conversation_id=? ORDER BY id", (cid,))
    d["timeline"] = _timeline(awb=c["awb"], cid=None)
    d["address"] = c["address"]
    d["state"] = {k: v for k, v in c["state"].items() if k != "prev_status"}
    return d


def _timeline(awb, cid=None):
    rows = db.q("SELECT id,conversation_id,kind,detail,created_at FROM events WHERE awb=? ORDER BY id", (awb,))
    for r in rows:
        r["detail"] = json.loads(r["detail"] or "{}")
    return rows


@app.get("/api/shipments/{awb}/timeline")
async def shipment_timeline(awb: str):
    return _timeline(awb)


@app.get("/api/conversations/{cid}/messages")
async def poll_messages(cid: str, after: int = 0):
    return db.q("SELECT id,direction,text,created_at FROM messages WHERE conversation_id=? AND id>? ORDER BY id", (cid, after))


@app.post("/api/conversations/{cid}/customer-message")
async def customer_message(cid: str, body: dict = Body(...)):
    try:
        replies = await service.handle_message(cid, body.get("text", ""))
    except service.NotFound:
        raise HTTPException(404, "not found")
    return _msgs(replies)


@app.post("/api/conversations/{cid}/takeover")
async def takeover(cid: str, body: dict = Body(default={})):
    return _public(await _guard(service.takeover)(cid, body.get("agent", "ops")))


@app.post("/api/conversations/{cid}/release")
async def release(cid: str, body: dict = Body(default={})):
    return _public(await _guard(service.release)(cid, body.get("agent", "ops")))


@app.post("/api/conversations/{cid}/human-message")
async def human_message(cid: str, body: dict = Body(...)):
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(422, "text required")
    try:
        await service.human_message(cid, text, body.get("agent", "ops"))
    except service.NotFound:
        raise HTTPException(404, "not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/conversations/{cid}/remind")
async def remind(cid: str):
    return _msgs(await service.send_reminder(cid))


@app.post("/api/start")
async def start(body: dict = Body(...)):
    key = body.get("tms_api_key") or settings.tms_api_key
    if not body.get("awb") or not key:
        raise HTTPException(422, "awb and a TMS key are required")
    conv, msgs = await _guard(service.start_conversation)(body["awb"], key)
    return {"conversation_id": conv["id"], **_msgs(msgs)}


@app.post("/api/poll")
async def poll():
    return await _guard(service.poll_once)()


@app.post("/api/tick")
async def tick():
    """Run one housekeeping pass (write-back recovery + reminders/hand-offs) on demand for serverless schedulers."""
    await _guard(service.tick)()
    return {"ok": True, "writeback": writeback.stats()}


@app.post("/api/webhooks/tms")
async def webhook(body: dict = Body(...)):
    """ndr.created events. Only the AWB is taken from the payload; the NDR itself is read from the TMS, so a forged
    event cannot inject customer data. Polling remains the safety net; seen_ndrs dedupes."""
    data = body.get("data") or body.get("ndr") or body
    key = settings.tms_api_key
    if not key or not data.get("awb"):
        raise HTTPException(422, "need TMS_API_KEY and an awb")
    r = await _guard(service.start_if_new)(data["awb"], key)
    return {"duplicate": True} if r is None else {"conversation_id": r[0]["id"]}


@app.get("/api/writebacks")
async def list_writebacks(status: str = "", limit: int = Query(100, le=500)):
    """Write-back outbox for ops. The request body (it holds address text) is deliberately not returned."""
    sql, args = ("SELECT idem_key,awb,action,status,attempts,last_error,next_retry_at,conversation_id,created_at,updated_at "
                 "FROM writes WHERE body IS NOT NULL"), []
    if status:
        sql += " AND status=?"
        args.append(status)
    return db.q(sql + " ORDER BY updated_at DESC LIMIT ?", (*args, limit))


@app.post("/api/writebacks/recover")
async def recover_writebacks(body: dict = Body(default={})):
    """Retry queued write-backs now (all due ones, or all with force, or one by idempotency key)."""
    return await service.recover_writes(force=bool(body.get("force")), key=body.get("key"))


@app.get("/api/metrics")
async def metrics():
    return service.metrics()


@app.get("/api/brand-config")
async def brand_configs():
    brands = [r["brand"] for r in db.q("SELECT DISTINCT brand FROM conversations WHERE brand IS NOT NULL")]
    saved = {r["brand"]: json.loads(r["config"]) for r in db.q("SELECT * FROM brand_config")}
    return {b: {**service.DEFAULT_BRAND, **saved.get(b, {})} for b in sorted(set(brands) | set(saved))} | {
        "_default": service.DEFAULT_BRAND}


@app.put("/api/brand-config/{brand}")
async def put_brand_config(brand: str, body: dict = Body(...)):
    cfg = {"tone": body.get("tone", "friendly"),
           "allowed_actions": [a for a in body.get("allowed_actions", service.DEFAULT_BRAND["allowed_actions"])
                               if a in service.DEFAULT_BRAND["allowed_actions"]],
           "languages": [l for l in body.get("languages", service.DEFAULT_BRAND["languages"])
                         if l in service.DEFAULT_BRAND["languages"]] or ["en"]}
    db.x("INSERT OR REPLACE INTO brand_config(brand,config) VALUES(?,?)", (brand, json.dumps(cfg)))
    return cfg


@app.get("/chat")
async def chat_page():
    return FileResponse(STATIC / "chat.html")


@app.get("/")
async def console():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
