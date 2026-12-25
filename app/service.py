"""Orchestrator: conversation state machine, TMS write-back, reminders, human takeover, metrics, poller."""
import asyncio
import hashlib
import json
import logging
import re
import statistics
import time
from collections import defaultdict
from datetime import date, timedelta

from . import db, i18n, llm, nlu, tms, writeback
from .config import now_ist, settings
from .safety import is_abusive, is_opt_out, mask, sanitize_reply
from .tms import TmsClient, TmsError, TmsUnavailable, idem_key

log = logging.getLogger("app.service")
_locks = defaultdict(asyncio.Lock)

DEFAULT_BRAND = {"tone": "friendly", "allowed_actions": ["reattempt", "address", "prepaid", "rto"],
                 "languages": ["en", "hinglish", "hi", "ta"]}
OUTCOME = {"reattempt": "reattempt", "address": "address_update", "prepaid": "prepaid", "rto": "rto"}
DONE_KEY = {"reattempt": "done_reattempt", "address": "done_address", "prepaid": "done_prepaid", "rto": "done_rto"}
RESCUED = ("reattempt", "address_update", "prepaid")
ADDR_WORDS = re.compile(r"address|pata|पता|முகவரி|galat|गलत|wrong|incomplete|pincode|पिनकोड|பின்கோடு", re.I)


class NotFound(Exception):
    pass


def tenant_of(key):
    return hashlib.sha1((key or "").encode()).hexdigest()[:16]


def brand_cfg(brand):
    r = db.one("SELECT config FROM brand_config WHERE brand=?", (brand,))
    cfg = dict(DEFAULT_BRAND)
    if r:
        cfg.update(json.loads(r["config"]))
    return cfg


def pii_of(conv):
    a = conv.get("address") or {}
    name = conv.get("customer_name") or ""
    st = conv.get("state") or {}
    ad = st.get("addr") or {}
    return [conv.get("customer_phone"), name, *name.split(), a.get("line1"), ad.get("line1"), ad.get("landmark")]


def _client_for(conv):
    """TMS client whose every HTTP attempt lands in the shipment timeline (masked)."""
    return TmsClient(conv["tms_key"], trace=lambda **kw: ev(conv, "tms_call", **{k: v for k, v in kw.items() if v is not None}))


def ev(conv, kind, **detail):
    """Timeline event. Details are masked: no phone numbers, names or address text reach the log."""
    clean = {k: (mask(v, pii_of(conv)) if isinstance(v, str) else v) for k, v in detail.items()}
    db.add_event(conv["id"], conv["awb"], kind, clean)


# ---------------------------------------------------------------- creation
async def start_conversation(awb, key):
    client = TmsClient(key)
    ndr = await client.get_ndr(awb)
    if not ndr:
        raise NotFound(f"no NDR for {awb}")
    return await create_from_ndr(ndr, key)


async def create_from_ndr(ndr, key):
    tenant = tenant_of(key)
    cust = ndr.get("customer") or {}
    addr = ndr.get("address") or {}
    items = ndr.get("items") or [{}]
    pref = cust.get("preferred_language")
    lang = pref if pref in ("en", "hi", "ta", "hinglish") else None
    cid = db.new_id()
    now = time.time()
    phone = re.sub(r"\D", "", cust.get("phone") or "")[-10:]
    opted = db.one("SELECT 1 AS x FROM opt_outs WHERE tenant=? AND phone=?", (tenant, phone))
    db.x("""INSERT INTO conversations(id,awb,ndr_id,brand,reason_code,status,handler,language,customer_name,customer_phone,
            city,address_json,item,cod_amount,attempt_no,tms_key,tenant,state_json,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
         (cid, ndr.get("awb"), ndr.get("ndr_id"), ndr.get("brand"), ndr.get("reason_code"),
          "opted_out" if opted else "open", "agent", lang or "en", cust.get("name") or "", phone,
          addr.get("city"), json.dumps(addr, ensure_ascii=False), (items[0] or {}).get("name", "item"),
          ndr.get("cod_amount"), ndr.get("attempt_no"), key, tenant,
          json.dumps({"stage": "collect", "lang_known": bool(lang)}), now))
    if ndr.get("ndr_id"):
        db.x("INSERT OR IGNORE INTO seen_ndrs(tenant,ndr_id,conversation_id) VALUES(?,?,?)", (tenant, ndr["ndr_id"], cid))
    conv = db.get_conv(cid)
    ev(conv, "ndr_received", ndr_id=ndr.get("ndr_id"), reason=ndr.get("reason_code"), attempt=ndr.get("attempt_no"),
       brand=ndr.get("brand"))
    if opted:
        ev(conv, "suppressed_opted_out")
        return conv, []
    cfg = brand_cfg(conv["brand"])
    if lang and lang not in cfg["languages"]:
        lang = cfg["languages"][0]
    out = _opening(conv, lang, cfg)
    _emit(conv, [out], lang or "en")
    ev(conv, "conversation_started", language=lang or "en", reason=conv["reason_code"])
    return db.get_conv(cid), [out]


def _vars(conv, lang, **extra):
    a = conv.get("address") or {}
    name = (conv.get("customer_name") or "").split()
    v = dict(name=name[0] if name else "", brand=conv.get("brand") or "", item=conv.get("item") or "item",
             amount=int(conv["cod_amount"]) if conv.get("cod_amount") else "",
             address=", ".join(x for x in [a.get("line1"), a.get("city"), a.get("pincode")] if x),
             ops=settings.ops_contact)
    v.update(extra)
    return v


def _style(text, lang, cfg):
    if cfg.get("tone") == "formal" and lang == "en":
        text = text.replace("Hi ", "Dear ", 1)
    return text


def _opening(conv, lang, cfg):
    l = lang or "en"
    key = i18n.OPEN_KEY.get(conv["reason_code"], "open_not_reachable")
    t = i18n.render(l, key, **_vars(conv, l))
    if lang is None:
        t += i18n.render("en", "lang_hint")
    return _style(t, l, cfg)


def _emit(conv, replies, lang):
    """Store agent messages (after the output filter) and update bookkeeping."""
    now = time.time()
    clean = []
    for r in replies:
        r = sanitize_reply(r, lang)
        db.add_message(conv["id"], "agent", r)
        ev(conv, "message_sent", text=r, language=lang)
        clean.append(r)
    if clean:
        db.x("UPDATE conversations SET last_agent_at=?, msgs_out=msgs_out+? WHERE id=?", (now, len(clean), conv["id"]))
    return clean


# ---------------------------------------------------------------- inbound
async def handle_message(cid, text):
    async with _locks[cid]:
        conv = db.get_conv(cid)
        if not conv:
            raise NotFound(cid)
        text = (text or "").strip()
        if conv["status"] == "opted_out":
            if text:
                db.add_message(cid, "customer", text)
            return []          # never message an opted-out customer again
        if not text:
            return await _no_reply_nudge(conv)
        db.add_message(cid, "customer", text)
        db.x("UPDATE conversations SET last_customer_at=? WHERE id=?", (time.time(), cid))
        pa = nlu.parse_address(text)      # so address text is masked in the timeline even before it is stored in state
        ev(conv, "message_received", text=mask(text, [pa["line1"], pa["landmark"]]))
        if conv["handler"] == "human":
            return []
        replies = await _agent_turn(conv, text)
        return replies


def _set_lang(conv, text):
    new = nlu.detect_language(text)
    cur = conv["language"] or "en"
    if new in ("ta", "hi", "hinglish"):
        cur = new
    elif new == "en" and (cur == "en" or len(re.findall(r"[a-z]+", text.lower())) >= 4):
        cur = "en"
    cfg = brand_cfg(conv["brand"])
    if cur not in cfg["languages"]:
        cur = cfg["languages"][0]
    if new:
        conv["state"]["lang_known"] = True
    if cur != conv["language"]:
        db.update_conv(conv["id"], language=cur)
        ev(conv, "language_detected", language=cur)
        conv["language"] = cur
    return cur


async def _agent_turn(conv, text):
    cid = conv["id"]
    lang = _set_lang(conv, text)
    cfg = brand_cfg(conv["brand"])
    st = conv["state"]
    out = []

    def say(key, **kw):
        out.append(_style(i18n.render(lang, key, **_vars(conv, lang, **kw)), lang, cfg))

    # 1. deterministic opt-out, before any NLU / LLM
    if is_opt_out(text):
        await _opt_out(conv)
        if st.get("lang_known"):
            say("opt_out_ok")
        else:   # language unknown yet: confirm once, in all three scripts
            out.append(" ".join(i18n.render(l, "opt_out_ok") for l in ("en", "hi", "ta")))
        return _emit(conv, out, lang)
    # 2. abuse: close politely, no argument, no write-back
    if is_abusive(text):
        db.update_conv(cid, status="closed", needs_ops_reason="abusive customer", state_json=st)
        ev(conv, "closed_abuse")
        say("abuse_close")
        return _emit(conv, out, lang)
    if conv["status"] in ("resolved", "closed", "handoff"):
        if conv["status"] == "resolved":
            say("already_done")
            return _emit(conv, out, lang)
        if conv["status"] == "closed":
            return []
    a = nlu.analyze(text)
    ev(conv, "intent", yes=a["yes"], no=a["no"], day=a["day"], slot=a["slot"], prepaid=a["prepaid"],
       refuse=a["strong_refuse"], discount=a["discount"], address=a["address"]["signal"])
    await _route(conv, st, a, say, _client_for(conv), cfg, lang)
    db.update_conv(cid, state_json=st)
    return _emit(conv, out, lang)


def _check_day(day):
    if day is None:
        return None
    if day < 0 or day > 3:
        return "range"
    if (now_ist() + timedelta(days=day)).weekday() == 6:
        return "sunday"
    return None


def _hint_key(conv, st):
    if st.get("stage") == "confirm":
        return "hint_confirm"
    r = conv["reason_code"]
    return {"ADDRESS_ISSUE": "hint_address", "COD_NOT_READY": "hint_cod", "CUSTOMER_REFUSED": "hint_refused"}.get(r, "hint_slot")


def _addr_str(conv, ad):
    return ", ".join(x for x in [ad.get("line1"), ("near " + ad["landmark"]) if ad.get("landmark") else None,
                                 conv.get("city"), ad.get("pincode")] if x)


async def _route(conv, st, a, say, client, cfg, lang, llm_done=False):
    allowed = cfg["allowed_actions"]
    reason = conv["reason_code"]
    ad_in = a["address"]
    stage = st.get("stage", "collect")

    if a["discount"]:
        say("no_promise")
        return

    # ---------- confirm stage ----------
    if stage == "confirm":
        intent = st["intent"]
        if intent == "address":
            if ad_in["signal"]:
                return await _address_flow(conv, st, a, say, client, lang)
        elif intent == "reattempt":
            if a["day"] is not None or a["slot"]:
                return await _reattempt_flow(conv, st, a, say, lang)
        else:  # prepaid / rto: the customer may switch to a slot
            if a["day"] is not None and a["slot"]:
                st.update(stage="collect", intent="reattempt")
                return await _reattempt_flow(conv, st, a, say, lang)
        rto_yes = intent == "rto" and (a["strong_refuse"] or a["weak_refuse"])
        if rto_yes or (not a["no"] and (a["yes"] or (intent == "prepaid" and a["prepaid"]))):
            return await _perform(conv, st, client, say, lang)
        if a["no"]:
            st.update(stage="collect", intent=None)
            st["day"] = st["slot"] = None
            say("decline_reset")
            return
        st["clar"] = st.get("clar", 0) + 1
        if st["clar"] >= 3:
            return _handoff(conv, st, say, "customer unclear at confirmation")
        say("clarify_yes")
        return

    # ---------- collect stage ----------
    if a["strong_refuse"]:
        st.update(stage="confirm", intent="rto")
        say("confirm_rto")
        return
    strong_addr = bool(ad_in["pincode"] or ad_in["pincode_invalid"] or ad_in["landmark"])
    has_addr = ad_in["signal"] and (strong_addr or ((st.get("intent") == "address" or reason == "ADDRESS_ISSUE")
                                                     and a["day"] is None and not a["slot"]))
    if a["offtopic"] and not a["slot"] and not has_addr and not a["prepaid"]:
        return _redirect(conv, st, say, lang)
    if has_addr and "address" in allowed:
        st["intent"] = "address"
        return await _address_flow(conv, st, a, say, client, lang)
    if a["prepaid"] and not (a["day"] is not None and a["slot"]):
        if "prepaid" in allowed:
            st.update(stage="confirm", intent="prepaid")
            say("confirm_prepaid")
        else:
            say("ask_day_slot")
        return
    if a["day"] is not None or a["slot"]:
        st["intent"] = "reattempt"
        return await _reattempt_flow(conv, st, a, say, lang)
    if a["weak_refuse"]:
        st.update(stage="confirm", intent="rto")
        say("confirm_rto")
        return
    if st.get("intent") == "address" and (a["no_landmark"]):
        st["addr"] = st.get("addr") or {}
        st["addr"]["landmark"] = ""
        return await _address_flow(conv, st, a, say, client, lang)
    if a["yes"]:
        say({"ADDRESS_ISSUE": "ask_address", "COD_NOT_READY": "hint_cod"}.get(reason, "ask_day_slot"))
        return
    if a["no"]:
        say("decline_reset")
        return
    if reason == "ADDRESS_ISSUE" and ADDR_WORDS.search(a["text"]):
        st["intent"] = "address"
        say("ask_address")
        return
    # nothing recognised: LLM fallback on masked text, else steer back
    if not llm_done and settings.llm_enabled and not a["offtopic"]:
        data, cost = await llm.classify(a["text"], reason, _hint_key(conv, st), pii_of(conv))
        if cost:
            db.x("UPDATE conversations SET llm_cost_inr=llm_cost_inr+?, llm_calls=llm_calls+1 WHERE id=?", (cost, conv["id"]))
        if data:
            ev(conv, "llm_fallback", intent=data.get("intent"))
            i = data["intent"]
            a2 = dict(a)
            if i == "reattempt":
                a2["day"], a2["slot"] = data.get("day_offset"), data.get("slot")
            elif i == "prepaid":
                a2["prepaid"] = True
            elif i == "rto":
                a2["strong_refuse"] = True
            elif i == "discount_ask":
                a2["discount"] = True
            elif i == "yes":
                a2["yes"] = True
            elif i == "no":
                a2["no"] = True
            elif i == "address":
                st["intent"] = "address"
                say("ask_address")
                return
            elif i == "abuse":
                db.update_conv(conv["id"], status="closed", needs_ops_reason="abusive customer")
                say("abuse_close")
                return
            if i not in ("off_topic", "unclear"):
                return await _route(conv, st, a2, say, client, cfg, lang, llm_done=True)
    return _redirect(conv, st, say, lang)


def _redirect(conv, st, say, lang):
    st["unknown"] = st.get("unknown", 0) + 1
    if st["unknown"] >= 3:
        return _handoff(conv, st, say, "customer kept going off-topic")
    say("redirect", hint=i18n.render(lang, _hint_key(conv, st)))


def _handoff(conv, st, say, reason):
    db.update_conv(conv["id"], status="handoff", needs_ops_reason=reason)
    ev(conv, "handoff_to_ops", reason=reason)
    say("handoff")


# ---------------------------------------------------------------- flows
async def _reattempt_flow(conv, st, a, say, lang):
    st["intent"] = "reattempt"
    st["stage"] = "collect"
    if a["day"] is not None:
        st["day"] = a["day"]
    if a["slot"]:
        st["slot"] = a["slot"]
    err = _check_day(st.get("day"))
    if a.get("sunday") and (st.get("day") is None or err):
        err = "sunday"
    if err:
        st["day"] = None
        say("bad_sunday" if err == "sunday" else "bad_range", options=i18n.options(now_ist(), lang))
        return
    d, s = st.get("day"), st.get("slot")
    if d is None and s is None:
        say("ask_day_slot")
    elif d is None:
        say("ask_day", slot=i18n.SLOT[lang][s])
    elif s is None:
        say("ask_slot", date=i18n.fmt_date(now_ist() + timedelta(days=d), lang))
    else:
        st["stage"] = "confirm"
        say("confirm_reattempt", date=i18n.fmt_date(now_ist() + timedelta(days=d), lang), slot=i18n.SLOT[lang][s])


async def _address_flow(conv, st, a, say, client, lang):
    ad = st.setdefault("addr", {})
    inp = a["address"]
    st["intent"] = "address"
    st["stage"] = "collect"
    if inp["line1"]:
        ad["line1"] = inp["line1"]
    if inp["landmark"]:
        ad["landmark"] = inp["landmark"]
    if inp["pincode_invalid"] and not inp["pincode"]:
        ad.pop("pincode", None)
        ad.pop("pin_ok", None)
        say("bad_pincode", pin=inp["pincode_invalid"])
        return
    if inp["pincode"] and ad.get("pincode") != inp["pincode"]:
        ad["pincode"] = inp["pincode"]
        ad.pop("pin_ok", None)
    if not ad.get("line1"):
        say("ask_line1" if (ad.get("pincode") or ad.get("landmark")) else "ask_address")
        return
    if "landmark" not in ad:
        say("ask_landmark")
        return
    if not ad.get("pincode"):
        say("ask_pincode")
        return
    if not ad.get("pin_ok"):
        try:
            ok = await client.check_pincode(ad["pincode"])
        except (TmsError, TmsUnavailable):
            ok = None
        if ok is False:
            st["pin_rejects"] = st.get("pin_rejects", 0) + 1
            bad = ad.pop("pincode")
            if st["pin_rejects"] >= 3:
                return _handoff(conv, st, say, "pincode not serviceable")
            say("pin_unserviceable", pin=bad)
            return
        ad["pin_ok"] = True
    st["stage"] = "confirm"
    say("confirm_address", address=_addr_str(conv, ad))


def _write_spec(conv, st):
    """(tms action, request body, params for the timeline) for the customer's confirmed outcome."""
    intent = st["intent"]
    if intent == "reattempt":
        date = (now_ist() + timedelta(days=st["day"])).date().isoformat()
        return "reattempt", tms.reattempt_body(date, st["slot"]), {"date": date, "slot": st["slot"]}
    if intent == "address":
        ad = st["addr"]
        return "address", tms.address_body(ad["line1"], ad.get("landmark", ""), conv.get("city"), ad["pincode"]), {"pincode": ad["pincode"]}
    if intent == "prepaid":
        return "prepaid", tms.prepaid_body(), {}
    return "rto", tms.rto_body("customer_requested_return"), {}


def _params_of(action, body):
    return {"reattempt": {"date": body.get("date"), "slot": body.get("slot")}, "address": {"pincode": body.get("pincode")}}.get(action, {})


def _done_vars(conv, action, body, lang):
    if action == "reattempt":
        return dict(date=i18n.fmt_date(date.fromisoformat(body["date"]), lang), slot=i18n.SLOT[lang][body["slot"]])
    if action == "address":
        return dict(address=_addr_str(conv, {"line1": body["line1"], "landmark": body.get("landmark"), "pincode": body["pincode"]}))
    return {}


def _finalize(conv, st, intent, key, params):
    db.update_conv(conv["id"], status="resolved", outcome=OUTCOME[intent], resolved_at=time.time(), needs_ops_reason=None,
                   outcome_json={**params, "idempotency_key": key})
    st["stage"] = "done"


async def _perform(conv, st, client, say, lang):
    """Write the confirmed outcome to the TMS through the durable outbox (idempotent, recoverable)."""
    intent = st["intent"]
    action, body, params = _write_spec(conv, st)
    ev(conv, "outcome_confirmed", action=OUTCOME[intent], **params)
    state, key, info = await writeback.commit(conv, action, body, client)
    if state == "done":
        _finalize(conv, st, intent, key, params)
        ev(conv, "writeback_ok", action=OUTCOME[intent], idempotency_key=key)
        return say(DONE_KEY[intent], **_done_vars(conv, action, body, lang))
    if state == "rejected":
        e = info
        ev(conv, "writeback_rejected", status=e.status, body=json.dumps(e.body)[:200])
        if intent == "address" and e.status in (400, 422):
            st["addr"].pop("pincode", None)
            st["addr"].pop("pin_ok", None)
            st["stage"] = "collect"
            return say("pin_unserviceable", pin="")
        if intent == "reattempt" and e.status in (400, 422):
            st.update(stage="collect", day=None)
            return say("bad_range", options=i18n.options(now_ist(), lang))
        return _writeback_failed(conv, st, say, f"TMS rejected write ({e.status})")
    # TMS unreachable: the outcome is safely queued and is retried automatically with the same key
    ev(conv, "writeback_queued", action=OUTCOME[intent], idempotency_key=key, retry="automatic")
    _writeback_failed(conv, st, say, "TMS unavailable; write queued for automatic retry")


def _writeback_failed(conv, st, say, reason):
    db.update_conv(conv["id"], status="handoff", needs_ops_reason=reason)
    ev(conv, "writeback_failed", reason=reason)
    say("write_failed")


async def _opt_out(conv):
    db.x("INSERT OR IGNORE INTO opt_outs(tenant,phone,created_at) VALUES(?,?,?)", (conv["tenant"], conv["customer_phone"], time.time()))
    db.update_conv(conv["id"], status="opted_out", outcome="opt_out", resolved_at=time.time())
    ev(conv, "opt_out")
    state, key, info = await writeback.commit(conv, "opt_out", tms.opt_out_body(), _client_for(conv))
    if state == "done":
        ev(conv, "writeback_ok", action="opt_out")
    else:   # suppressed locally already; the TMS flag is retried in the background
        ev(conv, "writeback_queued" if state in ("failed", "abandoned") else "writeback_rejected", action="opt_out", idempotency_key=key)


# ---------------------------------------------------------------- write-back recovery
async def _on_write_done(conv, action, body, res):
    """A queued write finally landed: resolve the conversation and tell the customer (unless a human has the chat)."""
    async with _locks[conv["id"]]:
        conv = db.get_conv(conv["id"])
        key = idem_key(conv["awb"], action, body)
        if action == "opt_out":
            return ev(conv, "writeback_recovered", action="opt_out", idempotency_key=key)
        if conv["status"] == "resolved":
            return
        intent = next(i for i, o in (("reattempt", "reattempt"), ("address", "address"), ("prepaid", "prepaid"), ("rto", "rto")) if o == action)
        st = conv["state"]
        _finalize(conv, st, intent, key, _params_of(action, body))
        db.update_conv(conv["id"], state_json=st)
        ev(conv, "writeback_recovered", action=OUTCOME[intent], idempotency_key=key)
        if conv["handler"] == "agent":
            lang = conv["language"] or "en"
            _emit(conv, [i18n.render(lang, DONE_KEY[intent], **_vars(conv, lang, **_done_vars(conv, action, body, lang)))], lang)


async def _on_write_stuck(conv, action, state, info):
    async with _locks[conv["id"]]:
        conv = db.get_conv(conv["id"])
        reason = (f"TMS rejected queued write ({info.status})" if state == "rejected"
                  else "TMS write failed repeatedly; needs manual action")
        if action != "opt_out" and conv["status"] not in ("resolved", "opted_out"):
            db.update_conv(conv["id"], status="handoff" if conv["handler"] == "agent" else conv["status"], needs_ops_reason=reason)
        ev(conv, "writeback_" + ("rejected" if state == "rejected" else "abandoned"), action=action, reason=reason)


async def recover_writes(force=False, key=None):
    return await writeback.recover(_client_for, _on_write_done, _on_write_stuck, force=force, key=key)


# ---------------------------------------------------------------- reminders / handoff
async def _no_reply_nudge(conv):
    """Empty inbound (or scheduler tick): one reminder, then hand to ops."""
    cid = conv["id"]
    if conv["status"] != "open" or conv["handler"] == "human":
        return []
    if conv["reminders_sent"] == 0:
        return await send_reminder(cid)
    db.update_conv(cid, status="handoff", needs_ops_reason="no reply after reminder")
    ev(conv, "handoff_to_ops", reason="no reply after reminder")
    return []


async def send_reminder(cid):
    conv = db.get_conv(cid)
    if not conv or conv["status"] != "open" or conv["handler"] == "human" or conv["reminders_sent"] >= 1:
        return []
    lang = conv["language"] or "en"
    cfg = brand_cfg(conv["brand"])
    txt = _style(i18n.render(lang, "reminder", **_vars(conv, lang)), lang, cfg)
    db.update_conv(cid, reminders_sent=1)
    ev(conv, "reminder_sent")
    return _emit(conv, [txt], lang)


async def tick():
    await recover_writes()
    now = time.time()
    for c in db.q("SELECT id,last_agent_at,last_customer_at,reminders_sent,created_at FROM conversations WHERE status='open' AND handler='agent'"):
        last_agent = c["last_agent_at"] or c["created_at"]
        replied_since = (c["last_customer_at"] or 0) > last_agent
        if replied_since:
            continue
        age_min = (now - last_agent) / 60
        if c["reminders_sent"] == 0 and age_min >= settings.reminder_after_min:
            await send_reminder(c["id"])
        elif c["reminders_sent"] >= 1 and age_min >= settings.handoff_after_min:
            async with _locks[c["id"]]:
                conv = db.get_conv(c["id"])
                if conv["status"] == "open":
                    db.update_conv(c["id"], status="handoff", needs_ops_reason="no reply after reminder")
                    ev(conv, "handoff_to_ops", reason="no reply after reminder")


# ---------------------------------------------------------------- human takeover
async def takeover(cid, agent="ops"):
    async with _locks[cid]:
        conv = db.get_conv(cid)
        if not conv:
            raise NotFound(cid)
        if conv["status"] == "opted_out":
            return conv
        db.update_conv(cid, handler="human", status="human" if conv["status"] in ("open", "handoff") else conv["status"])
        db.update_conv(cid, state_json={**conv["state"], "prev_status": conv["status"]})
        ev(conv, "human_takeover", by=agent)
        _emit(conv, [i18n.render(conv["language"] or "en", "to_human")], conv["language"] or "en")
        return db.get_conv(cid)


async def release(cid, agent="ops"):
    async with _locks[cid]:
        conv = db.get_conv(cid)
        if not conv:
            raise NotFound(cid)
        prev = conv["state"].get("prev_status", "open")
        db.update_conv(cid, handler="agent", status=prev if conv["status"] == "human" else conv["status"])
        ev(conv, "human_released", by=agent)
        return db.get_conv(cid)


async def human_message(cid, text, agent="ops"):
    conv = db.get_conv(cid)
    if not conv:
        raise NotFound(cid)
    if conv["status"] == "opted_out":
        raise ValueError("customer opted out")
    if conv["handler"] != "human":
        await takeover(cid, agent)
        conv = db.get_conv(cid)
    db.add_message(cid, "human", text)
    db.x("UPDATE conversations SET last_agent_at=?, msgs_out=msgs_out+1 WHERE id=?", (time.time(), cid))
    ev(conv, "message_sent_human", text=text, by=agent)


# ---------------------------------------------------------------- metrics
def metrics():
    rows = db.q("SELECT status,outcome,created_at,resolved_at,reason_code,llm_cost_inr,msgs_out FROM conversations")
    contacted = [r for r in rows if r["msgs_out"] > 0]
    resolved = [r for r in rows if r["outcome"] and r["outcome"] != "opt_out"]
    rescued = [r for r in resolved if r["outcome"] in RESCUED]
    times = [(r["resolved_at"] - r["created_at"]) / 60 for r in resolved if r["resolved_at"]]
    llm_cost = sum(r["llm_cost_inr"] or 0 for r in rows)
    msg_cost = sum(r["msgs_out"] or 0 for r in rows) * settings.msg_cost_inr
    n = len(contacted)
    by_reason = {}
    for r in contacted:
        b = by_reason.setdefault(r["reason_code"], {"contacted": 0, "rescued": 0})
        b["contacted"] += 1
        b["rescued"] += 1 if r["outcome"] in RESCUED else 0
    return {
        "contacted": n,
        "resolved": len(resolved),
        "rescued": len(rescued),
        "rto_confirmed": sum(1 for r in resolved if r["outcome"] == "rto"),
        "rescued_pct": round(100 * len(rescued) / n, 1) if n else 0.0,
        "resolved_pct": round(100 * len(resolved) / n, 1) if n else 0.0,
        "median_minutes_to_resolve": round(statistics.median(times), 1) if times else None,
        "avg_minutes_to_resolve": round(sum(times) / len(times), 1) if times else None,
        "needs_ops": sum(1 for r in rows if r["status"] == "handoff"),
        "opted_out": sum(1 for r in rows if r["status"] == "opted_out"),
        "in_progress": sum(1 for r in rows if r["status"] in ("open", "human")),
        "llm_cost_inr": round(llm_cost, 2),
        "messaging_cost_inr": round(msg_cost, 2),
        "cost_per_rescued_inr": round((llm_cost + msg_cost) / len(rescued), 2) if rescued else None,
        "est_rto_savings_inr": round(len(rescued) * settings.rto_cost_inr),
        "by_reason": by_reason,
        "writeback": writeback.stats(),
    }


# ---------------------------------------------------------------- poller
POLLER = {"last_run": None, "last_started": 0, "total_started": 0, "last_error": None, "consecutive_failures": 0}


def poller_status():
    on = settings.auto_poll and bool(settings.tms_api_key)
    return {"enabled": on, **({} if on else {"reason": "AUTO_POLL is off" if not settings.auto_poll else "TMS_API_KEY not set"}),
            "interval_s": settings.poll_interval_s, **POLLER,
            "next_page": int(db.kv_get(f"poll_page:{tenant_of(settings.tms_api_key)}", "1")) if settings.tms_api_key else None}


async def poll_once():
    """Start conversations for new open NDRs. A persistent page cursor walks the whole feed over successive
    cycles (a few pages per cycle, wrapping at the end), so NDRs beyond the first page window are not starved."""
    key = settings.tms_api_key
    if not key:
        return {"started": 0, "error": "TMS_API_KEY not set"}
    client, tenant = TmsClient(key), tenant_of(key)
    cursor_key = f"poll_page:{tenant}"
    page = int(db.kv_get(cursor_key, "1"))
    started = pages = 0
    while pages < settings.poll_max_pages and started < settings.auto_start_max:
        items, nxt = await client.ndr_page("open", page, settings.poll_page_size)
        pages += 1
        stopped_mid_page = False
        for ndr in items:
            if db.one("SELECT 1 AS x FROM seen_ndrs WHERE tenant=? AND ndr_id=?", (tenant, ndr.get("ndr_id"))):
                continue
            if started >= settings.auto_start_max:
                stopped_mid_page = True        # stay on this page; the rest is picked up next cycle
                break
            await create_from_ndr(ndr, key)
            started += 1
        if stopped_mid_page:
            break
        page = nxt or 1
        if not nxt:                            # reached the end of the feed: wrap around next cycle
            break
    db.kv_set(cursor_key, page)
    POLLER.update(last_run=time.time(), last_started=started, total_started=POLLER["total_started"] + started,
                  last_error=None, consecutive_failures=0)
    return {"started": started, "next_page": page}


async def poll_cycle():
    """Background wrapper: never raises, records health for /health."""
    try:
        r = await poll_once()
        if r.get("started"):
            log.info("poller started %s conversations", r["started"])
        return r
    except Exception as e:
        POLLER.update(last_run=time.time(), last_error=type(e).__name__, consecutive_failures=POLLER["consecutive_failures"] + 1)
        log.warning("poll cycle failed: %s (%s consecutive)", type(e).__name__, POLLER["consecutive_failures"])
        return {"started": 0, "error": type(e).__name__}


async def start_if_new(awb, key):
    """Webhook path: trust only the AWB from the event, read the NDR from the TMS, skip duplicates."""
    ndr = await TmsClient(key).get_ndr(awb)
    if not ndr:
        raise NotFound(f"no NDR for {awb}")
    if ndr.get("ndr_id") and db.one("SELECT 1 AS x FROM seen_ndrs WHERE tenant=? AND ndr_id=?", (tenant_of(key), ndr["ndr_id"])):
        return None
    return await create_from_ndr(ndr, key)
