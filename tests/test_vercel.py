"""Vercel serverless compatibility checks."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import config, db, tms

ROOT = Path(__file__).resolve().parent.parent
REAL = "https://d2fx6o52qv8n2b.cloudfront.net"


def test_vercel_json_is_valid_fastapi_config():
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert cfg["framework"] == "fastapi"
    fn = cfg["functions"]["app/main.py"]
    assert fn["maxDuration"] == 60
    assert "tests" in fn["excludeFiles"] and "data" in fn["excludeFiles"]
    assert "builds" not in cfg  # do not mix legacy builds with functions


def test_vercel_ignore_excludes_non_runtime_files():
    ign = {line.strip() for line in (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines() if line.strip()}
    assert {"tests/", "scripts/", "docs/", "data/", "venv/", ".env"} <= ign


def test_vercel_defaults_disable_background_loop_and_use_tmp_db(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("DB_PERSISTENT", raising=False)
    monkeypatch.delenv("AUTO_POLL", raising=False)
    monkeypatch.delenv("ENABLE_BACKGROUND_LOOP", raising=False)

    assert config.settings.is_vercel is True
    assert config.settings.production is True
    assert config.settings.db_path == "/tmp/ndr.db"
    assert config.settings.db_persistent is False
    assert config.settings.auto_poll is False
    assert config.settings.background_loop is False
    assert any("Vercel" in w for w in config.production_warnings())


def test_vercel_boots_without_background_loop_and_exposes_tick(monkeypatch, tmp_path):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("TMS_BASE_URL", REAL)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "v.db"))
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    monkeypatch.delenv("AUTO_POLL", raising=False)
    monkeypatch.delenv("ENABLE_BACKGROUND_LOOP", raising=False)
    db.reset()
    tms.reset()

    from app.main import app
    with TestClient(app) as c:
        h = c.get("/health").json()
        assert h["ok"] is True
        assert h["env"] == "production"
        assert h["runtime"] == "vercel"
        assert h["background_loop"] is False
        assert h["db"]["persistent_volume"] is False
        assert h["poller"]["enabled"] is False
        assert c.get("/").status_code == 200
        assert c.get("/chat").status_code == 200
        t = c.post("/api/tick")
        assert t.status_code == 200
        assert t.json()["ok"] is True
        assert "writeback" in t.json()

    mode = db.one("PRAGMA journal_mode")["journal_mode"]
    assert mode.lower() == "delete"
    db.reset()
