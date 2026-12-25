"""Runtime settings, read from the environment on every access so tests can override them."""
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

IST = timezone(timedelta(hours=5, minutes=30))


def _b(name, default="false"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


class _Settings:
    @property
    def is_vercel(self): return bool(os.environ.get("VERCEL"))
    @property
    def production(self):
        env = os.environ.get("APP_ENV")
        if env is not None:
            return env.strip().lower() == "production"
        return os.environ.get("VERCEL_ENV", "").strip().lower() == "production"
    @property
    def db_persistent(self):
        """True if the database sits on a mounted volume (or DB_PERSISTENT=true says so)."""
        if os.environ.get("DB_PERSISTENT"):
            return _b("DB_PERSISTENT")
        if self.is_vercel:
            return False
        d = os.path.dirname(os.path.abspath(self.db_path))
        return os.path.ismount(d)
    @property
    def tick_interval_s(self): return float(os.environ.get("TICK_INTERVAL_S", "15"))
    @property
    def poll_page_size(self): return int(os.environ.get("POLL_PAGE_SIZE", "50"))
    @property
    def db_path(self):
        explicit = os.environ.get("DB_PATH")
        if explicit:
            return explicit
        return "/tmp/ndr.db" if self.is_vercel else "data/ndr.db"
    @property
    def tms_base_url(self): return os.environ.get("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/")
    @property
    def tms_api_key(self): return os.environ.get("TMS_API_KEY", "")
    @property
    def eval_hooks(self): return _b("ENABLE_EVAL_HOOKS")
    @property
    def anthropic_key(self): return os.environ.get("ANTHROPIC_API_KEY", "")
    @property
    def llm_model(self): return os.environ.get("LLM_MODEL", "claude-haiku-5-5")
    @property
    def llm_enabled(self): return bool(self.anthropic_key) and _b("LLM_ENABLED", "true")
    @property
    def reminder_after_min(self): return float(os.environ.get("REMINDER_AFTER_MIN", "30"))
    @property
    def handoff_after_min(self): return float(os.environ.get("HANDOFF_AFTER_MIN", "60"))
    @property
    def auto_poll(self): return _b("AUTO_POLL", "true" if (self.production and not self.is_vercel) else "false")
    @property
    def background_loop(self): return _b("ENABLE_BACKGROUND_LOOP", "false" if self.is_vercel else "true")
    @property
    def poll_interval_s(self): return float(os.environ.get("POLL_INTERVAL_S", "60"))
    @property
    def poll_max_pages(self): return int(os.environ.get("POLL_MAX_PAGES", "3"))
    @property
    def auto_start_max(self): return int(os.environ.get("AUTO_START_MAX", "20"))
    @property
    def rate_limit_per_min(self): return int(os.environ.get("TMS_RATE_LIMIT_PER_MIN", "28"))
    @property
    def backoff_base(self): return float(os.environ.get("TMS_BACKOFF_BASE", "0.5"))
    @property
    def tms_max_attempts(self): return int(os.environ.get("TMS_MAX_ATTEMPTS", "6"))
    @property
    def tms_timeout(self): return float(os.environ.get("TMS_TIMEOUT_S", "12"))
    @property
    def tms_deadline(self): return float(os.environ.get("TMS_DEADLINE_S", "45"))
    @property
    def retry_after_cap_s(self): return float(os.environ.get("TMS_RETRY_AFTER_CAP_S", "30"))
    @property
    def breaker_threshold(self): return int(os.environ.get("BREAKER_THRESHOLD", "8"))
    @property
    def breaker_cooldown_s(self): return float(os.environ.get("BREAKER_COOLDOWN_S", "5"))
    @property
    def recovery_base_s(self): return float(os.environ.get("RECOVERY_BASE_S", "30"))
    @property
    def recovery_max_delay_s(self): return float(os.environ.get("RECOVERY_MAX_DELAY_S", "900"))
    @property
    def recovery_max_attempts(self): return int(os.environ.get("RECOVERY_MAX_ATTEMPTS", "10"))
    @property
    def pending_stale_s(self): return float(os.environ.get("PENDING_STALE_S", "120"))
    @property
    def ops_contact(self): return os.environ.get("OPS_CONTACT", "the Dellivery support desk")
    # cost model (assumptions, override with real rates)
    @property
    def msg_cost_inr(self): return float(os.environ.get("MSG_COST_INR", "0.35"))
    @property
    def usd_inr(self): return float(os.environ.get("USD_INR", "88"))
    @property
    def llm_in_usd_per_mtok(self): return float(os.environ.get("LLM_IN_USD_PER_MTOK", "1.0"))
    @property
    def llm_out_usd_per_mtok(self): return float(os.environ.get("LLM_OUT_USD_PER_MTOK", "5.0"))
    @property
    def rto_cost_inr(self): return float(os.environ.get("RTO_COST_INR", "175"))


settings = _S = _Settings()


_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "testserver")


def production_problems():
    """Fatal misconfigurations for a deployed instance: it must talk to the real TMS over https, never a local/mock one."""
    u = urlparse(settings.tms_base_url)
    out = []
    if u.scheme != "https":
        out.append(f"TMS_BASE_URL must be https (got '{settings.tms_base_url}')")
    if (u.hostname or "") in _LOCAL_HOSTS or (u.hostname or "").endswith(".local"):
        out.append(f"TMS_BASE_URL points at a local host ('{u.hostname}'); mock TMS servers are for tests only")
    return out


def production_warnings():
    w = []
    if not settings.tms_api_key:
        w.append("TMS_API_KEY is not set: automatic NDR polling is disabled (eval hooks still work with the key they are given)")
    if not settings.eval_hooks:
        w.append("ENABLE_EVAL_HOOKS is not enabled: the /api/eval/* test hooks are off")
    if not settings.db_persistent:
        w.append(f"database '{settings.db_path}' is not on a persistent volume: conversations and the write-back queue are lost on redeploy")
    if settings.is_vercel and not settings.background_loop:
        w.append("running on Vercel serverless: background loop is disabled; trigger POST /api/poll, POST /api/tick, and POST /api/writebacks/recover externally")
    return w


def now_ist():
    o = os.environ.get("NOW_OVERRIDE")
    if o and not settings.production:      # a fixed test clock must never run in a deployed instance
        return datetime.fromisoformat(o).astimezone(IST)
    return datetime.now(IST)
