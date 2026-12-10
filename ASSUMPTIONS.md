# Assumptions & PDF Silence Decisions

No conflicts were found between `Night_Watch_Problem_Statement.pdf`, `Night_Watch_Rule_Language.pdf`, and `Night_Watch_Night_0.json`; all specifications in the PDFs are implemented verbatim.

Where the PDFs are silent on an edge detail, the behaviour is isolated in a single function and documented below:

1. **Idempotency fingerprint (`app/session.py: event_fingerprint`)**
   - Canonical JSON (`sort_keys=True`, compact separators) of the event dict **excluding `received_at`**.
   - A re-sent duplicate carrying a different network `received_at` matches and returns the cached `(status, body)`. Any difference in any other field returns `409 PAYLOAD_MISMATCH`.

2. **Rule combination policy (`app/engine.py: combine_matched_rules`)**
   - When multiple enabled rules match in `(priority, id)` evaluation order:
     - Final `decision` is the strictest among matched rules: `DECLINE > HOLD > APPROVE`.
     - `matched_rules` lists all matched rule IDs in evaluation order.
     - `reason_codes` includes reasons **only from matched rules whose decision equals the winning decision**, in evaluation order, de-duplicated, dropping `"NONE"` whenever any non-`"NONE"` winning reason is present (and returning `["NONE"]` if all winning reasons are `"NONE"`).
     - `freeze` is `True` iff the final decision is `DECLINE` and at least one matched `DECLINE` rule has `freeze = True`.
   - When zero rules match, uses the live ruleset's `default.decision` and `[default.reason]`.

3. **Numeric & string validation boundaries (`app/validation.py: validate_event_shape`)**
   - `seq` and `ref_seq`: strict non-bool integer `>= 1`.
   - `amount`: strict non-bool integer `> 0`.
   - `customer.account_age_days`, `customer.last_active_days`, `customer.avg_monthly_out`, `config.hold_capacity_per_hour`, `config.gap_timeout_ms`: strict non-bool integer `>= 0`.
   - `session_id`, `customer.id`, `config.accounts[].account_id`, `config.accounts[].customer_id`, `rule.id`: non-empty strings.
   - Unknown extra fields on any event are accepted and ignored.

4. **Dhaka hour key for HOLD capacity (`app/ledger.py: Ledger.process_money_event`)**
   - Since all valid timestamps are `YYYY-MM-DDTHH:MM:SS+06:00`, the Dhaka hour bucket key is `event["ts"][:13]` (`YYYY-MM-DDTHH`).
   - Only final `HOLD` decisions consume hourly capacity; a `HOLD` converted to `APPROVE` at step 5 (`HOLD_CAPACITY_EXCEEDED`) does not consume capacity, and analyst verdicts never refund capacity.

5. **Best-effort compilation vs `422 COMPILATION_FAILED` (`app/compiler/llm.py: RuleCompiler.compile_ruleset`)**
   - Each rule in a ruleset is compiled via: exact-text cache -> LLM provider chain (within remaining request budget) -> deterministic §1.7 parser fallback.
   - If a rule cannot be compiled by either path while other rules in the ruleset succeed, it is logged and skipped (best-effort) so the night receives `ACK` rather than failing the ruleset. `422 COMPILATION_FAILED` is raised only if a non-empty ruleset has zero compilable rules.

6. **Failed `SESSION_START` handling (`app/session.py: SessionManager._process_in_order`)**
   - If `SESSION_START` returns `422 COMPILATION_FAILED`, the session is still created with its `config`, `accounts`, and an empty ruleset preserving `config.rules.default`, and `next_seq` advances to `2` so subsequent events proceed normally.

7. **Unknown keywords in `facts` echo (`app/engine.py: collect_enabled_fact_names`)**
   - Keywords outside the PDF keyword table (`unknown.*`) are omitted from response `facts` (per Problem Statement §8.2: *"Names that are not in the keyword table are not graded: echo them as null or leave them out"*).
