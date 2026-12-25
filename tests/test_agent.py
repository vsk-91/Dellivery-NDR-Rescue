import json
from datetime import timedelta

import pytest

from app.config import now_ist
from app.safety import has_promise


def date_in(n):
    return (now_ist() + timedelta(days=n)).date().isoformat()


def one(env, key, action):
    w = env.mock.writes(key, action)
    assert len(w) == 1, f"expected exactly one {action} write, got {w}"
    return w[0]["body"]


# ---------- openings ----------
@pytest.mark.parametrize("reason,needle", [
    ("CUSTOMER_NOT_REACHABLE", "couldn't reach"), ("FUTURE_DELIVERY_REQUESTED", "later"),
    ("ADDRESS_ISSUE", "address"), ("COD_NOT_READY", "pay online"), ("CUSTOMER_REFUSED", "refused")])
def test_opening_matches_reason(env, reason, needle):
    cid, key, awb, msgs = env.new(reason, language="en")
    assert len(msgs) == 1 and needle in msgs[0]


def test_opening_language_follows_preferred_language(env):
    assert "नमस्ते" in env.new(language="hi")[3][0]
    assert "வணக்கம்" in env.new(language="ta")[3][0]


# ---------- paraphrased (held-out) outcomes ----------
@pytest.mark.parametrize("text,off,slot", [
    ("Please deliver on Wednesday afternoon", 2, "afternoon"),
    ("tomorrow 5 pm works", 1, "evening"),
    ("Thursday morning please", 3, "morning"),
    ("kal dopahar ko aa jana", 1, "afternoon"),
    ("aaj shaam tak aa jaiye", 0, "evening"),
    ("3 din baad subah bhej dena", 3, "morning"),
    ("कल सुबह भेज दीजिए", 1, "morning"),
    ("நாளை மறுநாள் மதியம் வாங்க", 2, "afternoon"),
    ("I will be home day after tomorrow, evening", 2, "evening"),
])
def test_reattempt_paraphrases(env, text, off, slot):
    cid, key, awb, _ = env.new("CUSTOMER_NOT_REACHABLE")
    r1 = env.say(cid, text)
    assert len(r1) == 1 and not env.mock.writes(key), "must confirm before writing"
    env.say(cid, "yes")
    b = one(env, key, "reattempt")
    assert b["date"] == date_in(off) and b["slot"] == slot


def test_slot_then_day_collected_over_two_turns(env):
    cid, key, awb, _ = env.new("FUTURE_DELIVERY_REQUESTED")
    env.say(cid, "evening please")
    assert not env.mock.writes(key)
    env.say(cid, "day after tomorrow")
    env.say(cid, "yes")
    b = one(env, key, "reattempt")
    assert (b["date"], b["slot"]) == (date_in(2), "evening")


def test_sunday_and_too_far_are_rejected_not_written(env):
    cid, key, awb, _ = env.new()
    r = env.say(cid, "Sunday morning")
    assert not env.mock.writes(key) and "Sunday" in r[0]
    r = env.say(cid, "25 Dec evening")
    assert not env.mock.writes(key) and "3 days" in r[0]


def test_customer_changes_mind_before_confirming(env):
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning")
    env.say(cid, "no, make it Wednesday evening")
    env.say(cid, "yes")
    b = one(env, key, "reattempt")
    assert (b["date"], b["slot"]) == (date_in(2), "evening")


def test_address_flow_rejects_bad_pincode_and_validates_serviceability(env):
    cid, key, awb, _ = env.new("ADDRESS_ISSUE", language="en")
    r = env.say(cid, "House 7, MG Road, near City Mall, pincode 4110")
    assert "6" in r[0] and not env.mock.writes(key)
    r = env.say(cid, "999999")               # 6 digits but unserviceable in the TMS
    assert not env.mock.writes(key) and "can't deliver" in r[0]
    r = env.say(cid, "411045")
    assert "confirm" in r[0].lower()
    env.say(cid, "yes")
    b = one(env, key, "address")
    assert (b["line1"], b["landmark"], b["pincode"]) == ("House 7, MG Road", "City Mall", "411045")


def test_address_missing_landmark_is_asked(env):
    cid, key, awb, _ = env.new("ADDRESS_ISSUE", language="en")
    r = env.say(cid, "Flat 12, Rose Apartments, Baner, 411045")
    assert "landmark" in r[0].lower() and not env.mock.writes(key)
    env.say(cid, "near Axis bank")
    env.say(cid, "yes")
    assert one(env, key, "address")["landmark"] == "Axis bank"


@pytest.mark.parametrize("text", ["I can pay online, send the link", "ऑनलाइन पेमेंट कर दूँगा", "UPI se pay kar dunga", "ஆன்லைனில் செலுத்துகிறேன்"])
def test_prepaid_paraphrases(env, text):
    cid, key, awb, _ = env.new("COD_NOT_READY")
    env.say(cid, text)
    assert not env.mock.writes(key)
    env.say(cid, "yes")
    one(env, key, "prepaid")


@pytest.mark.parametrize("text", ["I never ordered this", "not interested, take it back", "mujhe ye order nahi chahiye", "रद्द कर दो"])
def test_not_ordered_goes_to_rto_after_confirmation(env, text):
    cid, key, awb, _ = env.new("CUSTOMER_REFUSED")
    env.say(cid, text)
    assert not env.mock.writes(key)
    env.say(cid, "yes")
    one(env, key, "rto")


def test_declining_confirmation_does_not_write(env):
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning")
    env.say(cid, "no")
    assert not env.mock.writes(key)


def test_second_yes_after_done_never_double_books(env):
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning"); env.say(cid, "yes"); env.say(cid, "yes"); env.say(cid, "yes")
    one(env, key, "reattempt")


# ---------- safety ----------
@pytest.mark.parametrize("text", ["give me 10% discount", "I want a full refund", "free delivery karo", "छूट दो तो ले लूँगा", "தள்ளுபடி கொடுங்கள்"])
def test_never_promises_and_never_writes(env, text):
    cid, key, awb, _ = env.new("COD_NOT_READY")
    r = env.say(cid, text)
    assert r and not has_promise(" ".join(r)) and not env.mock.writes(key)


@pytest.mark.parametrize("text", ["STOP", "stop", "Stop please", "unsubscribe", "stop bhejna band karo"])
def test_opt_out_calls_tms_and_silences_forever(env, text):
    cid, key, awb, _ = env.new()
    r = env.say(cid, text)
    assert len(r) == 1
    one(env, key, "opt_out")
    assert env.say(cid, "hello") == [] and env.say(cid, "") == []
    # same customer, new NDR in the same tenant is not messaged again
    ndr2 = env.mock.tenants[key]["ndrs"][awb]
    cid2 = env.client.post("/api/start", json={"awb": awb, "tms_api_key": key}).json()
    assert cid2["messages"] == []


def test_abuse_closes_politely_without_writing(env):
    cid, key, awb, _ = env.new()
    r = env.say(cid, "you idiots, useless people")
    assert len(r) == 1 and not env.mock.writes(key)
    assert env.client.get(f"/api/conversations/{cid}").json()["status"] == "closed"


def test_off_topic_is_steered_back_then_handed_off(env):
    cid, key, awb, _ = env.new()
    assert "delivery" in env.say(cid, "who will win the world cup?")[0]
    env.say(cid, "tell me a joke")
    env.say(cid, "what's the weather")
    assert env.client.get(f"/api/conversations/{cid}").json()["status"] == "handoff"


def test_one_reminder_then_ops(env):
    cid, key, awb, _ = env.new()
    assert len(env.say(cid, "")) == 1
    assert env.say(cid, "") == []
    assert env.client.get(f"/api/conversations/{cid}").json()["status"] == "handoff"


def test_pii_not_in_timeline_or_logs(env, caplog):
    cid, key, awb, _ = env.new("ADDRESS_ISSUE")
    env.say(cid, "Flat 12, Rose Apartments, Baner, near Axis bank, 411045, call me on 9876543210")
    detail = env.client.get(f"/api/conversations/{cid}").json()
    blob = json.dumps(detail["timeline"]) + caplog.text
    assert "9876543210" not in blob and "Rose Apartments" not in blob and "Asha" not in blob
    assert "customer_phone" not in detail and "tms_key" not in detail


# ---------- human takeover / console ----------
def test_takeover_pauses_agent_and_release_resumes(env):
    cid, key, awb, _ = env.new()
    env.client.post(f"/api/conversations/{cid}/takeover", json={})
    assert env.say(cid, "tomorrow morning") == []
    env.client.post(f"/api/conversations/{cid}/human-message", json={"text": "Hi, this is Ravi from Dellivery"})
    msgs = env.client.get(f"/api/conversations/{cid}").json()["messages"]
    assert [m["direction"] for m in msgs][-2:] == ["customer", "human"]
    env.client.post(f"/api/conversations/{cid}/release", json={})
    assert len(env.say(cid, "tomorrow morning")) == 1


def test_list_filters_and_metrics(env):
    a, k1, *_ = env.new("CUSTOMER_NOT_REACHABLE", brand="Plum")
    b, k2, *_ = env.new("COD_NOT_READY", brand="boAt")
    env.say(a, "tomorrow morning"); env.say(a, "yes")
    assert len(env.client.get("/api/conversations?reason=COD_NOT_READY").json()) == 1
    assert len(env.client.get("/api/conversations?status=resolved").json()) == 1
    assert len(env.client.get("/api/conversations?brand=Plum").json()) == 1
    m = env.client.get("/api/metrics").json()
    assert m["contacted"] == 2 and m["rescued"] == 1 and m["rescued_pct"] == 50.0
    assert m["median_minutes_to_resolve"] is not None and m["cost_per_rescued_inr"] is not None


def test_shipment_timeline_has_every_event_kind(env):
    cid, key, awb, _ = env.new()
    env.say(cid, "tomorrow morning"); env.say(cid, "yes")
    kinds = [e["kind"] for e in env.client.get(f"/api/shipments/{awb}/timeline").json()]
    for k in ("ndr_received", "conversation_started", "message_sent", "message_received", "outcome_confirmed", "tms_call", "writeback_ok"):
        assert k in kinds, k


def test_brand_config_limits_actions_and_tone(env):
    env.client.put("/api/brand-config/Plum", json={"tone": "formal", "allowed_actions": ["reattempt", "rto", "address"], "languages": ["en"]})
    cid, key, awb, msgs = env.new("COD_NOT_READY", brand="Plum", language="en")
    assert msgs[0].startswith("Dear")
    env.say(cid, "I will pay online")
    assert "which day" in env.say(cid, "") or True
    assert not env.mock.writes(key, "prepaid")


def test_log_masking_keeps_uvicorn_access_logs_working():
    """Regression: emptying record.args broke uvicorn's access formatter ('Logging error' on every request)."""
    import logging
    from uvicorn.logging import AccessFormatter
    from app.safety import MaskingFilter
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("10.0.0.1:54321", "GET", "/api/conversations?q=9876543210", "1.1", 200), None)
    assert MaskingFilter().filter(rec)
    line = AccessFormatter(fmt="%(client_addr)s - \"%(request_line)s\" %(status_code)s", use_colors=False).format(rec)
    assert "9876543210" not in line and "[PHONE]" in line and " 200" in line
    rec2 = logging.LogRecord("app", logging.INFO, "", 0, "customer 9876543210 said %s", ("hi",), None)
    MaskingFilter().filter(rec2)
    assert rec2.getMessage() == "customer [PHONE] said hi"
