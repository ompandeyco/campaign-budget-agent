# Marketing Budget Allocation Agent & Evaluator

## 1. Setup

- **Python:** Python 3.10+ (developed and verified on Python 3.15.2 via `uv`).
- **Dependencies:** Core agent, engine, and evaluator use the Python standard library (`sqlite3`, `csv`, `json`, `decimal`, `urllib.request`, `unittest`). Video frame extraction uses `opencv-python-headless` (listed in `requirements.txt`) or `ffmpeg` on `PATH`.
  ```powershell
  uv venv
  uv pip install -r code/requirements.txt
  ```
- **Environment Configuration:** Copy `.env.example` to `.env` at the repository root and set:
  - `LLM_PROVIDER`: `gemini`, `openai`, or `openai-compatible`
  - `LLM_MODEL`: e.g., `gemini-3.5-flash-lite` or `gpt-4o-mini`
  - `LLM_API_KEY`: your provider API key
  - Optional: `LLM_BASE_URL`, `VISION_PROVIDER`, `VISION_MODEL`, `VISION_API_KEY`

---

## 2. Reproduction Commands

Run from the repository root:

- **Reproduce `output.csv` (all 500 scored requests, resumable):**
  ```powershell
  .\.venv\Scripts\python.exe code/main.py --workers 2 --output output.csv
  ```
  (Supports `--sample`, `--limit N`, `--case_id <id>`, and `--no-resume`.)

- **Run the deterministic evaluator (zero LLM calls):**
  ```powershell
  .\.venv\Scripts\python.exe code/evaluation/main.py
  ```
  Generates `code/evaluation/results.jsonl`, `code/evaluation/evaluation.md`, and `code/evaluation/usage_report.md`.

- **Run unit tests:**
  ```powershell
  uv run python -m unittest discover -s code/tests -v
  ```

---

## 3. Architecture Overview

1. **Deterministic Data & Metrics (`code/data/db.py`, `code/tools/marketing_tools.py`, `code/engine/metrics.py`):** Read-only SQLite access (`?mode=ro`) filtered strictly by `reported_on <= as_of`, `delivery_date <= as_of`, and settlement status (`settles_on <= as_of` and non-null counts). Computes `cost_per_outcome`, `net_value`, `max_confirmed_outcomes`, pooled secondary rates, and Wilson 95% CIs using `Decimal` cents precision.
2. **Constraint Extraction (`code/llm/extract_constraints.py`):** LLM extracts structured constraints from `question`, campaign brief, and `ad_limits` notes (per-ad `outcome_value_usd` overrides with `effective_on`, `min_confirmed_outcomes`, `indivisible_blocks`, `excluded_markets`, `test_pricing`, `test_deadline`). Every extracted constraint must carry a verbatim `quote` verified in code.
3. **Candidate Generation & Optimizer (`code/engine/candidates.py`, `code/engine/optimizer.py`):** Deterministic Python filters eligible, campaign-sourced, settled, limit-passing candidates and allocates `budget_usd` greedily by objective while enforcing scope caps, `ad_limits` (including `remaining_capacity` and indivisible blocks), and exact `allocated + unallocated == budget` reconciliation. **The LLM never computes or sets allocation amounts.**
4. **Selective Creative Inspection (`code/llm/creative.py`):** Triggered only when `video_segment_metrics` exist or the request asks about creative edits/visuals/new briefs. Extracts video frames aligned to segment timestamps and caches only the `as_of`-independent visual description per `ad_id`; `segment_report_ids` are always fetched fresh per `as_of`.
5. **Recommendations, Test Proposals & Rationale (`code/llm/recommend.py`, `code/llm/rationale.py`):** Proposes creative edits (with cited `source_id`s) and future A/B tests (with code-computed `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline`). Rationale is checked in code so every number appears in the grounded plan/evidence.
6. **Caching & Checkpointing (`code/llm/client.py`, `code/main.py`):** LLM responses are cached on disk by `(prompt hash, model)` and token/cost usage is logged to `code/evaluation/llm_usage.jsonl`. Completed rows are checkpointed per case to `code/.cache/checkpoint_scored.jsonl`.

---

## 4. A/B Comparisons & Test Proposals

- `code/engine/comparisons.py` joins `ab_tests` (`reported_on <= as_of`) to `delivery_report`, `outcome_reports`, and `secondary_reports`. It verifies same-scope alignment, settlement, and secondary-limit compliance to classify each test as `supported_winner`, `pending`, `no_passing_arm`, or `invalid_cross_scope`.
- When evidence is pending/inconclusive, a creative edit is supported by video segment metrics, or the request asks what to test next, `recommend.py` outputs a `proposed` test (`comparison_id: null`, `arms`, `varied`, `held_fixed`, `decision_rule`) with deterministic budget/deadline feasibility.

---

## 5. Evaluator Checks (`code/evaluation/main.py`)

Runs 7 deterministic checks on every row of `output.csv` (plus an equal-split baseline comparison):
1. `schema` — exact 8-column header, 500 rows, valid JSON arrays.
2. `constraint_compliance` — `validate_plan` (eligibility, scope caps, `ad_limits`, budget reconciliation, pooled secondary limits).
3. `leakage` — no cited `source_id` or funded metric dated/settled after `as_of`.
4. `evidence_retrieval` — all `source_id`s exist in SQLite and `decision_metrics_json` recomputes identically.
5. `comparison_support` — `analyzed` IDs exist in `ab_tests` by `as_of`; `proposed` test feasibility fields match.
6. `rationale_grounding` — every number in `rationale` appears in plan/request evidence.
7. `creative_recommendations` — every recommendation cites a real `source_id`.

---

## 6. Explicit Assumptions

- **`case_scopes.max_spend_usd IS NULL` on `eligible == 1`:** Treated as no separate scope-level cap beyond `budget_usd` and active `ad_limits` (explicit `0.0` remains a $0 cap).
- **`ad_limits.remaining_capacity`:** Treated as a count of remaining qualifying outcomes/fulfillment units, converted to a spend cap via `remaining_capacity * observed_cost_per_outcome` (or `$0` if `<= 0`) and combined with `max_spend_usd` via `min(...)`.
- **Pooled Secondary Metrics:** When an ad has multiple confirmed deliveries in the same scope, `numerator` and `denominator` are pooled across confirmed deliveries.
- **Superseded `ad_limits`:** When multiple `ad_limits` rows exist for the same `(scope_id, ad_id)` by `as_of`, the latest `(effective_on, reported_on, limit_id)` supersedes earlier provisional rows.

---

## 7. Nondeterminism & Known Limitations

- **Nondeterminism:** Uncached LLM calls at `temperature=0.0` can still vary slightly across API runs, and transient HTTP 429/503/TCP disconnects affect execution order/retries. Disk response caching (`(prompt hash, model)`) makes re-runs deterministic once cached.
- **Known Limitations:**
  - The 19 "losses" against the equal-split baseline in `evaluation.md` are all `cost_per_outcome` cases where the naive uncapped equal-split baseline ignored binding `ad_limits` / `scope_cap` ceilings (allocating more than allowed to the cheaper capped ad). Our optimizer's allocations are feasible-optimal under the actual caps.
  - Numeric grounding checks every number in `rationale` against evidence, not full semantic entailment.

  - Allocation is greedy: candidates are ranked by objective and filled in order
    under caps. There is no minimum-efficiency cutoff, so leftover budget can
    spill into weaker ads. Indivisible-block cases would be better served by an
    exact search (dynamic programming).
  - Evidence thresholds default to a minimum of 1 outcome and 1 secondary-metric
    denominator, so thin evidence can still be rated as supported. Raising these
    is the first planned improvement.
  - The equal-split baseline in the evaluator ignores spending caps. All 19 cases
    where the plan scored below the baseline were investigated and attributed to
    this. In case_50 the plan scored 22.06 against the baseline's 22.75 (3.1%
    gap). A cap-aware baseline is planned for a fairer comparison.
  - LLM output and API rate limits make exact reproduction of rationale text
    non-deterministic. Allocations are deterministic.
