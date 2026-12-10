# Night Watch — Real-Time Fraud-Rule Engine

Deterministic HTTPS fraud-rule engine for **Byte City AI Hackathon (RUET CSE Fest 2K27, Mission 01)**.

## Architecture

```
POST /decide
  │
  ├─ app/validation.py       Strict raw-body JSON parsing (no NaN/Infinity, no Pydantic 422),
  │                          envelope + per-type validation, UNKNOWN_SESSION / UNKNOWN_ACCOUNT
  │
  ├─ app/session.py          Per-session asyncio.Lock, canonical fingerprint (excl. received_at),
  │                          idempotency cache, out-of-order buffer, chained gap timer, STALE_SEQ,
  │                          background precompilation for SESSION_START / RULES_UPDATE
  │
  ├─ app/ledger.py           7-step bank pipeline: money-in, frozen account, insufficient funds,
  │                          rule engine, per-Dhaka-hour HOLD capacity, FREEZE actions,
  │                          INTERNAL transfer credits, ANALYST_VERDICT release/capture/fraud flag
  │
  ├─ app/facts.py            Built-in facts + event.<path> dotted lookup
  ├─ app/features.py         Table-driven windowed & distinct features from catalog.json
  ├─ app/engine.py           Type-strict AST evaluator, priority/id sorting, stop, combination,
  │                          facts echo, and deterministic explanation template
  │
  └─ app/compiler/
       ├─ catalog.json/.py   Complete keyword catalog from Night_Watch_Rule_Language.pdf
       ├─ deterministic.py   Offline deterministic parser for §1.7 spoken-English rules
       ├─ lint.py            Bi-directional literal, boundary, outcome, and keyword linter
       └─ llm.py             Async OpenAI-compatible LLM chain with cache, single-flight,
                             lint retry, time-budget tracking, and deterministic fallback
```

## Local Setup & Testing

```bash
pip install -r requirements.txt
pytest -q
```

Run the server locally (always **1 worker process** so in-memory session state stays unified):

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1
```

Run the live smoke test (health check, Night 0 out-of-order replay, and 30-request concurrency stress):

```bash
python3 scripts/smoke.py http://127.0.0.1:8080
```

## Environment Variables

Secrets are read strictly from environment variables (never committed).

- `LLM_CHAIN`: JSON array of OpenAI-compatible providers tried in order, e.g.:
  ```json
  [
    {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "<your-model>", "api_key_env": "GEMINI_API_KEY"},
    {"base_url": "https://api.groq.com/openai/v1", "model": "<your-model>", "api_key_env": "GROQ_API_KEY"},
    {"base_url": "https://openrouter.ai/api/v1", "model": "<your-model>", "api_key_env": "OPENROUTER_API_KEY"}
  ]
  ```
  If `LLM_CHAIN` is unset, the compiler uses the deterministic §1.7 parser directly.

## Deployment (Single Always-On Instance)

> **Important:** Run **exactly 1 machine/instance** with **1 uvicorn worker** (`--workers 1`) and keep it awake (no cold starts > 8s, no split in-memory state).

### Option A: Render Free (No Credit Card Required)

1. Connect your GitHub repo on [render.com](https://render.com) -> **New +** -> **Blueprint** (auto-reads `render.yaml`) or **Web Service** (Runtime: **Docker**, Instance Type: **Free**, Health Check Path: `/health`).
2. Add Environment Variables in Render:
   - `GEMINI_API_KEY`: your Gemini API key
   - `LLM_CHAIN`:
     ```json
     [{"base_url":"https://generativelanguage.googleapis.com/v1beta/openai","model":"gemini-3.5-flash","api_key_env":"GEMINI_API_KEY","reasoning_effort":"low"}]
     ```
3. **Keep-alive (Required for Free tier):** Render Free spins down after 15 minutes of inactivity. Create a free monitor on [cron-job.org](https://cron-job.org) or [UptimeRobot](https://uptimerobot.com) to send `GET https://<your-app>.onrender.com/health` every **5 minutes** until **12 Dec 2026 10:00 PM BDT**.

### Option B: Fly.io (1 Machine, Always On)

```bash
fly launch --no-deploy --name night-watch-ruet --region sin
fly scale count 1
fly secrets set GEMINI_API_KEY=... GROQ_API_KEY=... LLM_CHAIN='[...]'
fly deploy --ha=false
```

In `fly.toml`, ensure `min_machines_running = 1` and `auto_stop_machines = "off"` under `[http_service]`.

### Option C: Google Cloud Run

```bash
gcloud run deploy night-watch \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --min-instances 1 \
  --max-instances 1 \
  --concurrency 80 \
  --port 8080 \
  --set-env-vars "LLM_CHAIN=[...]" \
  --set-secrets "GEMINI_API_KEY=gemini-key:latest"
```

### Option D: Railway

1. Create a new project from this GitHub repo (uses `Dockerfile`).
2. Set **Replicas = 1**, disable serverless/sleep mode (Always On).
3. Add `LLM_CHAIN` and provider key env vars in **Variables**.
4. Verify deployment:
   ```bash
   curl -fsS https://<your-service-url>/health
   python3 scripts/smoke.py https://<your-service-url>
   ```

If using any hosting tier that idles on inactivity, configure an external uptime monitor (e.g., UptimeRobot or cron `curl`) to hit `GET /health` every 5 minutes through **12 Dec 2026 10:00 PM BDT**.
