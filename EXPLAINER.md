# Night Watch — Explanation Video Outline (~2.5–3 minutes)

1. **Problem & Constraints (0:00 – 0:30)**
   - Night Watch is Byte City Bank's real-time fraud engine behind `GET /health` and `POST /decide`.
   - Four core challenges: spoken-English rules that change mid-night, real-time atomic balances under 30-request concurrency bursts, messy out-of-order / duplicate / dropped event delivery, and deterministic replay.

2. **Strict Validation & Per-Session Sequencer (0:30 – 1:10)**
   - Hand-rolled raw JSON parsing in `app/validation.py` rejects `NaN`/`Infinity`, booleans-as-ints, floats, and invalid Dhaka timestamps with exact `400` codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`) without touching state or taking a `seq` turn.
   - `app/session.py` isolates each night with its own `asyncio.Lock` (no global lock across nights), hashes events without `received_at` for idempotency and `409 PAYLOAD_MISMATCH`, buffers out-of-order events, and chains `gap_timeout_ms` timers to skip dropped sequences (`409 STALE_SEQ`).

3. **7-Step Bank Ledger & Analyst Verdicts (1:10 – 1:45)**
   - `app/ledger.py` enforces the exact 7-step pipeline: money-in credits even into frozen accounts, step 2 `ACCOUNT_FROZEN`, step 3 `INSUFFICIENT_FUNDS`, step 4 rule engine, step 5 per-Dhaka-hour `HOLD_CAPACITY_EXCEEDED`, step 6 `FREEZE` actions, and step 7 atomic debit/reservation/internal credit.
   - `ANALYST_VERDICT` releases or captures open holds (crediting `INTERNAL` receivers on `LEGIT`) and marks `counterparty.confirmed_fraud` on `FRAUD` transfer verdicts.

4. **Table-Driven Features & Type-Strict AST Engine (1:45 – 2:15)**
   - `app/compiler/catalog.json` encodes all 12 event types, 36 `event.*` fields, 8 built-in facts, and 49 `f.*` features directly from the Rule Language specification.
   - `app/features.py` evaluates windows `[t - W*60, t]` and `include_current` flags strictly from the table; `app/engine.py` evaluates ASTs with `bool != int`, missing-is-false semantics (even for `neq`/`not_in`), NFC Bangla `contains_any`, and deterministic template explanations (never echoing `memo` or using an LLM at runtime).

5. **Hybrid Compiler & Reliability (2:15 – 2:50)**
   - `app/compiler/llm.py` + `lint.py` + `deterministic.py` precompile `SESSION_START` and `RULES_UPDATE` asynchronously upon arrival (even while waiting on a gap), deduplicate identical rule texts via single-flight cache, validate every AST with a bi-directional literal/boundary/outcome linter, and respect the 8-second request budget with instant deterministic fallback.
   - Deployed as a single always-on `--workers 1` container and verified with 89 automated tests plus `scripts/smoke.py`.
