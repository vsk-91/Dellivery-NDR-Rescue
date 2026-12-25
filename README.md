# Dellivery NDR Rescue

An AI agent that WhatsApp-chats customers whose cash-on-delivery shipment failed (unreachable, wrong address, not ready with cash, refused), fixes it (new slot, corrected address, prepaid switch, or a confirmed return) in the customer's language, and writes the result back to the TMS. Includes an ops console with live list, conversation view, human takeover, per-shipment timeline and metrics.

- Discovery note: [`docs/discovery.md`](docs/discovery.md)
- Walkthrough prep (ops-head role-play, trade-offs, week 1): [`docs/walkthrough.md`](docs/walkthrough.md)

## Architecture

```mermaid
flowchart LR
  TMS[(Dellivery TMS<br/>30 rpm, flaky)] -- poll /v1/ndr · webhook --> ORCH
  subgraph App[FastAPI app]
    ORCH[Orchestrator<br/>state machine] --> NLU[Rule NLU<br/>en · hinglish · hi · ta]
    ORCH -. only if nothing recognised<br/>masked text .-> LLM[(Claude)]
    ORCH --> SAFE[Safety<br/>PII mask · STOP · abuse · output filter]
    ORCH --> CLIENT[TMS client<br/>rate limit · retry · idempotency]
    ORCH --> DB[(SQLite<br/>conversations · messages · events · writes)]
  end
  CLIENT -- reattempt · address · payment-mode · rto · opt-out --> TMS
  CHAT[WhatsApp-style web chat<br/>/chat?c=ID] <--> ORCH
  CONSOLE[Ops console /] <--> DB
  EVAL[/api/eval hooks/] --> ORCH
```

Channel is an adapter: the web chat posts to `/api/conversations/{id}/customer-message`; a Twilio/Telegram bot would call the same function (`service.handle_message`).

## How the hard parts work

**Idempotent write-back (M2/M4).** Each write carries `Idempotency-Key = sha256(awb, action, params)`, so a retry (or a second conversation with the same outcome) is deduped by the TMS. If a write's response is lost (timeout, 5xx), *before* retrying we `GET /v1/shipments/{awb}` and look for the write's effect (date+slot, pincode+line1, "prepaid", RTO status) in the string *values*; if it landed we stop. A conversation writes exactly once (status flips to `resolved`), and a "yes" after done never re-writes. Verified in tests with a TMS that applies the write then drops the response, with and without server-side dedupe.

**TMS client.** Sliding-window rate limiter per API key (default 28/min, under the 30 limit), exponential backoff with jitter on 5xx/timeouts, `Retry-After` on 429, 4xx never retried, 409 treated as already-applied, pagination via `next_page`, tolerant parsing of list payloads. A conversation costs 2–4 calls (NDR read, optional pincode check, one write).

**Conversation agent (M3).** Opening message by failure reason, in `preferred_language` (else English with a language hint). Language is detected per message (Tamil/Devanagari script, Hinglish marker words) and replies come back in that script. Flow: collect → confirm back → write. Address needs house no., landmark and a 6-digit pincode; a malformed pincode is rejected and re-asked, a serviceable check hits `/v1/pincodes/{pin}` before anything is written. Slots: today to +3 days, no Sundays, morning/afternoon/evening. "Never ordered"/refusal → one confirmation, then RTO. One reminder on no reply, then hand to the desk. Abuse → polite close, no write-back. Off-topic → steered back; 3 strikes → desk.

**Understanding vs speaking.** Extraction is rule-based (fast, free, auditable). An LLM is called only when the rules recognise nothing, only with masked text, only if `ANTHROPIC_API_KEY` is set, and it only *classifies*. **All replies are templates**, so the agent cannot invent a refund/discount promise; an output filter backs that up and templates avoid the words "discount"/"refund" altogether.

**Safety (M6).** Phones, emails, long numbers, names and address text are masked in LLM prompts, timeline events and logs (a logging filter is the last net). Console shows phone as `XXXXXX1234`; TMS key is never returned by the API. `STOP`-style messages are matched deterministically *before* NLU/LLM, call the TMS opt-out endpoint, are confirmed once, and the customer is never messaged again (suppressed at conversation start too; scoped per TMS tenant).

**Write-back recovery.** Every write is recorded in the `writes` table (the outbox) *before* it is sent. If the TMS is down when a customer confirms, the outcome is queued (customer is told the team will confirm; conversation shows "needs desk: write queued") and retried in the background with the same idempotency key on an exponential schedule (30s, 1m, 2m … capped at 15m, max 10 attempts). A replay first reads the shipment, so a write that already landed is never applied twice; if the TMS can't tell us, we do not retry blind. On success the conversation resolves and the customer gets the confirmation message (unless a human has the chat). 4xx rejections are never retried and go to the desk; exhausted writes become `abandoned` and can be retried by hand. Opt-outs use the same outbox. Ops endpoints: `GET /api/writebacks`, `POST /api/writebacks/recover {force?, key?}`; backlog is in `/api/metrics` and `/health`.

**Client hardening.** Overall deadline per call (default 45s) so a request can't hang past a test harness timeout; circuit breaker (8 consecutive failures → fail fast 5s) so an outage doesn't burn the 30 rpm budget; `Retry-After` as seconds or HTTP-date, capped; one last verification after retries are exhausted.

## Production configuration

The deployed service talks **only to the real Dellivery TMS** over https. There is no mock or demo mode in the runtime: the mock TMS lives in `tests/` and is never copied into the Docker image, and with `APP_ENV=production` the app **refuses to start** if `TMS_BASE_URL` is not https or points at a local host. A fixed test clock (`NOW_OVERRIDE`) is ignored in production.

| Env | Production value | |
|---|---|---|
| `APP_ENV` | `production` | enables the guards above, and turns auto-polling on by default |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | the real sandbox |
| `TMS_API_KEY` | *(secret)* | used by the poller / webhook / console "Start". Without it polling is off (`/health` says so) |
| `ENABLE_EVAL_HOOKS` | `true` | `POST /api/eval/conversations[/{id}/messages]`, payloads unchanged |
| `AUTO_POLL`, `POLL_INTERVAL_S` | `true`, 60 | poll open NDRs every minute |
| `AUTO_START_MAX`, `POLL_MAX_PAGES`, `POLL_PAGE_SIZE` | 20, 3, 50 | per cycle: at most 20 new chats, 3 pages read; a persistent cursor walks the whole feed over successive cycles |
| `DB_PATH` | `/data/ndr.db` | SQLite on a **persistent disk** mounted at `/data` |
| `ANTHROPIC_API_KEY` | optional | LLM fallback classifier |
| `REMINDER_AFTER_MIN`, `HANDOFF_AFTER_MIN` | 30, 60 | one reminder, then the desk |
| `TMS_DEADLINE_S`, `TMS_TIMEOUT_S`, `TMS_MAX_ATTEMPTS` | 45, 12, 6 | per-call deadline, per-attempt timeout, attempts |
| `BREAKER_THRESHOLD`, `BREAKER_COOLDOWN_S` | 8, 5 | circuit breaker |
| `RECOVERY_BASE_S`, `RECOVERY_MAX_DELAY_S`, `RECOVERY_MAX_ATTEMPTS` | 30, 900, 10 | write-back retry schedule |
| `MSG_COST_INR`, `LLM_*_USD_PER_MTOK`, `USD_INR` | 0.35, 1 / 5, 88 | cost model: **assumptions, set real rates** |
| `OPS_CONTACT` | "the Dellivery support desk" | shown when a customer is closed politely |

`GET /health` (always 200) reports `env`, `eval_hooks`, `writeback_backlog`, the poller (`enabled`, `last_run`, `total_started`, `last_error`, `consecutive_failures`, `next_page`) and the database (`path`, `persistent_volume`, `size_bytes`). There is **no login**, by design for this submission: keep the URL private, because the console shows customer conversations.

## Deploy on Render (step by step)

1. **Create your TMS key** (cmd): `curl -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants -H "Content-Type: application/json" -d "{\"name\":\"dellivery-ndr-rescue\"}"` and copy the `api_key`.
2. **Push the project to a public GitHub repo** (created after the brief unlocks). `.env` and `*.db` are git-ignored.
3. In Render: **New → Blueprint**, pick the repo. `render.yaml` defines a Docker web service on the **Starter** plan with a **1 GB disk at `/data`**. Paste your key when asked for `TMS_API_KEY`, then **Apply**.
   *Why not the free plan:* free services sleep after 15 minutes (the poller stops and the first eval call times out) and have no persistent disk, so the queue and conversations would be lost on every deploy.
4. When the deploy is live open `https://<service>.onrender.com/health`. Expect `"env":"production"`, `"poller":{"enabled":true,...}`, `"db":{"persistent_volume":true,...}`. If `persistent_volume` is `false`, the disk is not mounted at `/data`.
5. **Run the smoke test against the live URL** (below). Then give the graders the URL; the hooks are `/api/eval/...`.
6. Keep **one instance** (`--workers 1`): locks, the TMS rate limiter and SQLite are in-process.

Other hosts: `docker build -t ndr . && docker run -p 8000:8000 -v ndr-data:/data -e TMS_API_KEY=... ndr` (Railway/Fly: attach a volume at `/data`).

## Run locally against the real TMS (Windows cmd)

```cmd
pip install -r requirements-dev.txt
set APP_ENV=development
set TMS_API_KEY=your_key
set ENABLE_EVAL_HOOKS=true
set AUTO_POLL=true
uvicorn app.main:app --port 8000
```

Open http://localhost:8000 (console) and /chat?c=<conversation id>. Leave `AUTO_POLL` off to start conversations by hand with "Start conversation".

## Tests and evaluation (these use the mock TMS; test-only)

```cmd
python -m pytest -q -W ignore       # 97 tests
python -m scripts.run_eval          # 300 sample conversations through the real eval hooks
python -m scripts.run_eval --chaos  # + 20% random 500s, lost write responses, TMS ignoring idempotency keys
```

Latest result: **97 passed; 300/300 outcome accuracy in both runs; 0 double-writes; 106/106 Tamil/Hindi conversations answered in script; ₹1.57 per rescued shipment** (all messaging at the assumed ₹0.35/message; LLM ₹0). The rules were tuned while looking at these 300, so 100% is a floor for known phrasings, not a forecast for hidden ones.

## Smoke test against the real TMS

`scripts/smoke_test.py` uses no mock. It reads the real NDR feed and pagination, checks pincode responses, creates fresh NDRs via `POST /v1/sandbox/ndr`, drives five real conversations (re-attempt, address, prepaid, RTO, STOP) through the app, then **reads each shipment back from the TMS** to prove the write-back landed, and replays a write with the same Idempotency-Key to prove nothing changes.

```cmd
set TMS_API_KEY=your_key
python -m scripts.smoke_test                                  :: app in-process, real TMS
python -m scripts.smoke_test --app https://<service>.onrender.com --key your_key   :: the deployed app
```

Every line is `PASS` / `WARN` / `FAIL` with the evidence (status codes, raw pincode response, shipment keys). Exit code 1 on any FAIL. Paste a FAIL line back to me and I can fix the exact field.

## What was NOT verified against the real TMS

The build environment cannot resolve the sandbox host (egress allowlist), so **nothing here has run against the real TMS**. I could only read its docs page. Verified: endpoints, bodies, auth and the `Idempotency-Key` header match those docs. Still unconfirmed until you run the smoke test:

- the shape of `GET /v1/ndr?awb=` (envelope or bare object: both are handled and tested), the NDR list envelope and `next_page`;
- the pincode response field, the response of `POST /v1/sandbox/ndr`, and the **shipment document**: write-back verification (used when a response is lost) looks for the date/slot/pincode/"prepaid"/RTO text in the shipment's values, so if the TMS words these differently the verification is conservative (it will not retry blind; the write waits in the recovery queue);
- whether the real TMS dedupes on `Idempotency-Key`, its real error rate, and whether resolved NDRs leave the `status=open` feed (the poller's cursor wraps, so it is safe either way);
- the Docker image build and the Render deployment/disk (no Docker or Render access here; the same start command was run directly in production mode and behaved correctly, including with the TMS unreachable);
- the Claude fallback classifier (needs a key); native-speaker review of Hindi/Hinglish/Tamil wording; WhatsApp is **not integrated** (web chat adapter only).
