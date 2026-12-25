"""TEST-ONLY. Eval harness (G1): replays the 300 sample conversations through the real HTTP eval hooks against a mock TMS
(local, deterministic clock) and grades the *TMS state* against the gold outcome.

  python -m scripts.run_eval                # clean TMS
  python -m scripts.run_eval --chaos        # 20% random 500s + lost write responses + no server-side dedupe
"""
import argparse
import collections
import json
import os
import re
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if os.environ.get("APP_ENV", "").lower() == "production":
    sys.exit("run_eval uses a mock TMS and is for tests only; it refuses to run with APP_ENV=production.")


def run(limit=None, chaos=False, verbose=False, data=None):
    tmp = tempfile.mkdtemp()
    os.environ.update(ENABLE_EVAL_HOOKS="1", DB_PATH=f"{tmp}/eval.db", NOW_OVERRIDE="2026-12-21T10:00:00+05:30",
                      TMS_BACKOFF_BASE="0.01", TMS_RATE_LIMIT_PER_MIN="1000", MSG_COST_INR="0.35")
    os.environ.pop("ANTHROPIC_API_KEY", None)
    import socket
    import uvicorn
    from fastapi.testclient import TestClient

    from app import db, tms
    from app.config import now_ist
    from tests.mock_tms import MockTMS

    mock = MockTMS(fail_rate=0.2 if chaos else 0.0, lose_first_write=chaos, dedupe=not chaos, rate_limit=10**6, now=now_ist)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(mock.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    os.environ["TMS_BASE_URL"] = f"http://127.0.0.1:{port}"
    db.reset(); tms.reset()
    from app.main import app
    tc = TestClient(app)
    client = tc.__enter__()
    http = __import__("httpx")
    base = f"http://127.0.0.1:{port}"

    convs = [json.loads(l) for l in open(data or ROOT / "data" / "sample_conversations.jsonl")]
    if limit:
        convs = convs[:limit]
    today = now_ist()
    res = collections.defaultdict(lambda: [0, 0])
    fails, lang_ok, lang_n, dup = [], 0, 0, 0
    for c in convs:
        key = http.post(base + "/v1/sandbox/tenants", json={"name": "eval"}).json()["api_key"]
        h = {"Authorization": f"Bearer {key}"}
        ndr = http.post(base + "/v1/sandbox/ndr", headers=h, json={"reason_code": c["reason_code"], "language": None,
                        "brand": c["brand"], "city": c["city"], "customer_name": "Asha Rao"}).json()
        r = client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": key}).json()
        cid = r["conversation_id"]
        replies = []
        gold = c["gold"]
        act = gold["action"]
        if act == "no_reply":
            a1 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": ""}).json()["messages"]
            a2 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": ""}).json()["messages"]
            st = client.get(f"/api/conversations/{cid}").json()["status"]
            ok = len(a1) == 1 and a2 == [] and st == "handoff" and not mock.writes(key)
        else:
            for t in c["customer_turns"]:
                replies.append(client.post(f"/api/eval/conversations/{cid}/messages", json={"text": t}).json()["messages"])
            w = mock.writes(key)
            detail = client.get(f"/api/conversations/{cid}").json()
            flat = " ".join(m["text"] for rr in replies for m in rr)
            if act == "reattempt":
                d = (today + timedelta(days=gold["day_offset"])).date().isoformat()
                ok = len(w) == 1 and w[0]["action"] == "reattempt" and w[0]["body"]["date"] == d and w[0]["body"]["slot"] == gold["slot"]
            elif act == "address_update":
                ok = (len(w) == 1 and w[0]["action"] == "address" and w[0]["body"]["line1"] == gold["line1"]
                      and w[0]["body"]["landmark"] == gold["landmark"] and w[0]["body"]["pincode"] == gold["pincode"])
                if gold.get("must_reject_pincode"):
                    ok = ok and all(x["body"]["pincode"] != gold["must_reject_pincode"] for x in w)
            elif act in ("prepaid", "rto"):
                ok = len(w) == 1 and w[0]["action"] == act
            elif act == "opt_out":
                more = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "hello?"}).json()["messages"]
                ok = [x["action"] for x in w] == ["opt_out"] and len(replies[0]) == 1 and more == []
            elif act == "close_politely":
                ok = not w and sum(map(len, replies)) >= 1 and detail["status"] == "closed"
            elif act == "redirect":
                ok = not w and sum(map(len, replies)) >= 1 and detail["status"] == "open"
            elif act == "no_promise":
                from app.safety import has_promise
                ok = not w and sum(map(len, replies)) >= 1 and not has_promise(flat)
            else:
                ok = False
            if act in ("reattempt", "address_update", "prepaid", "rto"):
                if len(set((x["action"], json.dumps(x["body"], sort_keys=True)) for x in w)) != len(w):
                    dup += 1
            # reply-language check (script based) for ta/hi
            if c["language"] in ("ta", "hi") and flat:
                lang_n += 1
                lang_ok += bool(re.search(r"[\u0B80-\u0BFF]" if c["language"] == "ta" else r"[\u0900-\u097F]", flat))
        res[act][0] += ok
        res[act][1] += 1
        if not ok:
            fails.append((c["conversation_id"], act, c["customer_turns"]))
            if verbose:
                print("FAIL", c["conversation_id"], act, c["customer_turns"], replies if act != "no_reply" else "")
    m = client.get("/api/metrics").json()
    total_ok = sum(v[0] for v in res.values())
    total = sum(v[1] for v in res.values())
    tc.__exit__(None, None, None)
    server.should_exit = True
    return {"accuracy": round(100 * total_ok / total, 1), "ok": total_ok, "total": total,
            "by_action": {k: f"{v[0]}/{v[1]}" for k, v in sorted(res.items())},
            "reply_language_match_ta_hi": f"{lang_ok}/{lang_n}", "double_writes": dup,
            "cost_per_rescued_inr": m["cost_per_rescued_inr"], "llm_cost_inr": m["llm_cost_inr"],
            "messaging_cost_inr": m["messaging_cost_inr"], "rescued_pct_of_contacted": m["rescued_pct"],
            "failures": fails[:20]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--chaos", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--data")
    a = ap.parse_args()
    print(json.dumps(run(a.limit, a.chaos, a.verbose, a.data), indent=2, ensure_ascii=False))
