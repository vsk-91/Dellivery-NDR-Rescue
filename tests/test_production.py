"""Production configuration guards: real TMS only, no mock/demo in the deployed runtime."""
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, tms

ROOT = Path(__file__).resolve().parent.parent
REAL = "https://d2fx6o52qv8n2b.cloudfront.net"


def prod(monkeypatch, tmp_path, url=REAL, **extra):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("TMS_BASE_URL", url)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    db.reset(); tms.reset()


@pytest.mark.parametrize("url,n", [("http://127.0.0.1:9000", 2), ("https://localhost", 1), ("http://tms.example.com", 1), (REAL, 0)])
def test_production_rejects_local_or_insecure_tms(monkeypatch, url, n):
    monkeypatch.setenv("TMS_BASE_URL", url)
    assert len(config.production_problems()) == n


def test_app_refuses_to_start_against_a_local_tms_in_production(monkeypatch, tmp_path):
    from app.main import app
    prod(monkeypatch, tmp_path, url="http://127.0.0.1:9000")
    with pytest.raises(RuntimeError, match="local host"):
        with TestClient(app):
            pass
    db.reset()


def test_production_boots_with_the_real_url_and_reports_its_state(monkeypatch, tmp_path):
    from app.main import app
    prod(monkeypatch, tmp_path)
    with TestClient(app) as c:
        h = c.get("/health").json()
    assert h["env"] == "production" and h["eval_hooks"] is True
    assert h["poller"]["enabled"] is False and "TMS_API_KEY" in h["poller"]["reason"]
    assert h["db"]["persistent_volume"] is False                      # a tmp dir is not a volume: the warning case
    db.reset()


def test_production_enables_auto_poll_by_default_and_ignores_the_test_clock(monkeypatch, tmp_path):
    prod(monkeypatch, tmp_path)
    monkeypatch.delenv("AUTO_POLL", raising=False)
    assert config.settings.auto_poll is True
    monkeypatch.setenv("AUTO_POLL", "false")
    assert config.settings.auto_poll is False
    monkeypatch.setenv("NOW_OVERRIDE", "2001-01-01T10:00:00+05:30")
    assert config.now_ist().year >= 2026                              # override ignored in production
    monkeypatch.setenv("APP_ENV", "development")
    assert config.now_ist().year == 2001


def test_db_persistence_flag_can_be_declared(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "x.db"))
    assert config.settings.db_persistent is False
    monkeypatch.setenv("DB_PERSISTENT", "true")
    assert config.settings.db_persistent is True


def test_runtime_code_never_references_the_mock_or_tests():
    for f in list((ROOT / "app").glob("*.py")) + list((ROOT / "static").glob("*")):
        t = f.read_text(encoding="utf-8")
        assert not re.search(r"mock_tms|MockTMS|from tests|import tests|demo_seed", t), f.name


def test_container_ships_only_the_app():
    d = (ROOT / "Dockerfile").read_text()
    copied = re.findall(r"^COPY\s+(\S+)", d, re.M)
    assert set(copied) == {"requirements.txt", "app", "static"}
    for need in ("APP_ENV=production", "ENABLE_EVAL_HOOKS=true", "AUTO_POLL=true", "DB_PATH=/data/ndr.db", "--workers 1"):
        assert need in d
    ign = (ROOT / ".dockerignore").read_text().split()
    assert {"tests", "scripts", "data"} <= set(ign)
    assert "pytest" not in (ROOT / "requirements.txt").read_text()


def test_render_blueprint_is_production_with_a_persistent_disk():
    r = (ROOT / "render.yaml").read_text()
    for need in ("runtime: docker", "mountPath: /data", "APP_ENV", "production", "ENABLE_EVAL_HOOKS", "AUTO_POLL",
                 "/data/ndr.db", REAL, "TMS_API_KEY", "healthCheckPath: /health"):
        assert need in r, need
    assert "plan: free" not in r and not re.search(r"localhost|127\.0\.0\.1|mock", r)
    key_block = r[r.index("TMS_API_KEY"):]
    assert "sync: false" in key_block.splitlines()[1]                 # the credential is never in the repo


def test_mock_based_eval_harness_refuses_to_run_in_production():
    p = subprocess.run([sys.executable, "-m", "scripts.run_eval", "--limit", "1"], cwd=ROOT, capture_output=True, text=True,
                       env={**__import__("os").environ, "APP_ENV": "production"})
    assert p.returncode != 0 and "tests only" in (p.stdout + p.stderr)
