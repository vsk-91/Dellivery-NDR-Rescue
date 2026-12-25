import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["ENABLE_EVAL_HOOKS"] = "1"
os.environ["NOW_OVERRIDE"] = "2026-12-21T10:00:00+05:30"   # a Monday: +1 Tue, +2 Wed, +3 Thu, no Sunday in range
os.environ["TMS_BACKOFF_BASE"] = "0.01"
os.environ["TMS_RATE_LIMIT_PER_MIN"] = "1000"
os.environ["BREAKER_THRESHOLD"] = "1000"     # reliability tests opt in explicitly
os.environ.pop("ANTHROPIC_API_KEY", None)

import httpx
import uvicorn

from tests.mock_tms import MockTMS


class Env:
    pass


@pytest.fixture()
def env(tmp_path):
    import app.db as db
    import app.tms as tms
    from app.config import now_ist
    os.environ["DB_PATH"] = str(tmp_path / "t.db")
    mock = MockTMS(now=now_ist, rate_limit=10 ** 6)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(mock.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    os.environ["TMS_BASE_URL"] = f"http://127.0.0.1:{port}"
    db.reset(); tms.reset()
    from app import service
    service.POLLER.update(last_run=None, last_started=0, total_started=0, last_error=None, consecutive_failures=0)
    from fastapi.testclient import TestClient
    from app.main import app
    e = Env()
    e.mock, e.base = mock, f"http://127.0.0.1:{port}"
    with TestClient(app) as c:
        e.client = c

        def new(reason="CUSTOMER_NOT_REACHABLE", brand="Plum", language=None, city="Pune", key=None):
            if key is None:
                key = httpx.post(e.base + "/v1/sandbox/tenants", json={"name": "t"}).json()["api_key"]
            ndr = httpx.post(e.base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"},
                             json={"reason_code": reason, "language": language, "brand": brand, "city": city}).json()
            r = c.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": key}).json()
            return r["conversation_id"], key, ndr["awb"], [m["text"] for m in r["messages"]]

        def say(cid, text):
            return [m["text"] for m in c.post(f"/api/eval/conversations/{cid}/messages", json={"text": text}).json()["messages"]]

        e.new, e.say = new, say
        yield e
    server.should_exit = True
