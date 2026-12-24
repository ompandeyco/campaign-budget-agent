# Agent Architecture: HackerRank Orchestrate (December 2026)

## 1. End-to-End Pipeline

For each row in `marketing_requests.csv` (or `sample_marketing_requests.csv`):

1. **Load Request (`get_request`)**: Read the request row (`case_id`, `campaign_id`, `question`, `as_of`, `decision_deadline`, `budget_usd`, `objective`, `success_event`, `outcome_value_usd`, `incentive_cost_usd`, `secondary_metric`, `secondary_operator`, `secondary_limit_pct`).
2. **Retrieve Brief (`get_brief`)**: Load the matching campaign brief from `dataset/campaign_briefs/` by `Campaign ID` (`campaign_id`).
3. **Extract Question Constraints (LLM #1 — Structured Extraction)**: Parse free-text `question` into a validated JSON schema (e.g., excluded markets/scopes, minimum confirmed outcomes threshold, per-ad/per-unit `net_value` overrides and effective dates, indivisible block quotes, test pricing/fees, test result deadlines, creative/A/B focus).
4. **Gather Eligible Scopes, Ads & Limits as of `as_of`**:
   - `get_eligible_scopes(case_id)` → scopes where `eligible == 1` (and `max_spend_usd != 0` unless reporting closed scopes).
   - `get_ad_limits(scope_id, as_of)` → active per-`(scope_id, ad_id)` caps with `reported_on <= as_of` and `effective_on <= as_of` (latest effective/reported record supersedes earlier provisional ones).
   - `get_ad_creative(ad_id)` → campaign and peer ad copy, CTA, `ad_source`, and `media_path`.
5. **Pull Performance, Secondary Metrics & A/B Evidence as of `as_of`**:
   - `get_delivery_and_outcomes(scope_id, as_of, success_event)` → deliveries and `stage='outcome'` reports with `reported_on <= as_of`.
   - `get_secondary_metric(delivery_id, metric, as_of)` → secondary metric rates with `reported_on <= as_of`, marking `pending` when `numerator IS NULL` or `settles_on > as_of`.
   - `get_ab_comparisons(campaign_id_or_scope_id, as_of)` → completed A/B comparisons with `reported_on <= as_of`, joined to arm deliveries, outcomes, and secondary metrics.
   - `get_video_segments(delivery_id, as_of)` → timestamp-level playback and CTA metrics with `reported_on <= as_of`.
6. **Optional Selective Creative Inspection (LLM #2 — Multimodal, Cached)**:
   - Triggered **only** when `video_segment_metrics` exist for a candidate/comparison delivery, a creative recommendation or new brief is needed, or `question` asks about visual/audio creative details.
   - Cached on disk per `ad_id` so each asset is inspected at most once across all 500 requests.
7. **Candidate Generation (Deterministic)**:
   - Build `(ad_variant_id, scope_id)` candidates from campaign ads (`ad_source == 'campaign'`) in eligible scopes (`eligible == 1`), computing primary and secondary metrics deterministically in Python.
   - Filter out candidates with `secondary.meets_limit is False`, `secondary.status == 'pending'`, `primary.status != 'confirmed'`, or failing any extracted constraint (e.g., minimum confirmed outcomes, excluded market).
8. **Allocation Optimizer (Deterministic)**:
   - Rank/optimize eligible, limit-passing candidates according to `objective` (`cost_per_outcome` minimize, `net_value` maximize, `max_confirmed_outcomes` maximize), respecting:
     - `ad_limits.max_spend_usd` and `remaining_capacity`
     - `case_scopes.max_spend_usd` (`NULL` = no scope-level cap beyond `budget_usd`; `0.0` = $0 cap)
     - Indivisible block constraints if specified
     - Total `budget_usd`
   - Leave any unsupported budget in `unallocated_budget_usd`.
9. **Comparison & Rationale Synthesis (LLM #3 — Reasoning & Narrative)**:
   - Given deterministic metrics, allocations, `ab_tests`, and cached creative notes, write `comparisons_json`, `creative_recommendations_json`, and `rationale` without performing arithmetic or changing allocations.
10. **Validator (`validator.py`)**:
    - Deterministically verify eligibility, scope caps, ad caps, remaining capacity, budget reconciliation (`sum(allocation_usd) + unallocated_budget_usd == budget_usd`), secondary limit compliance, and JSON schema/cutoff rules.
11. **Output Row**: Serialize compact single-line JSON cells and write to `output.csv`.

---

## 2. Deterministic Tool List

All data-access tools live in `code/data/` (read-only SQLite helpers) and `code/tools/`:

| Tool | Signature | Inputs | Outputs | Tables / Files Read |
| --- | --- | --- | --- | --- |
| `get_request` | `get_request(case_id: str, csv_path: Path \| None = None) -> dict` | `case_id` | Parsed request dict with typed numeric/date fields | `marketing_requests.csv` / `sample_marketing_requests.csv` |
| `get_brief` | `get_brief(campaign_id: str) -> dict` | `campaign_id` | Brief title, markdown text, parsed sections | `dataset/campaign_briefs/*.md` |
| `get_eligible_scopes` | `get_eligible_scopes(case_id: str, include_ineligible: bool = False) -> list[dict]` | `case_id` | Scope dicts (`scope_id`, market, audience, channel, `eligible`, `max_spend_usd`) | `case_scopes.sqlite` (`case_scopes`) |
| `get_ad_limits` | `get_ad_limits(scope_id: str, as_of: str, ad_id: str \| None = None) -> list[dict]` | `scope_id`, `as_of`, optional `ad_id` | Active limits as of `as_of` (resolving superseded quotes) | `ad_limits.sqlite` (`ad_limits`) |
| `get_delivery_and_outcomes` | `get_delivery_and_outcomes(scope_id: str, as_of: str, success_event: str \| None = None) -> list[dict]` | `scope_id`, `as_of`, optional `success_event` | Deliveries joined with `stage='outcome'` (and `funnel`) reports where `reported_on <= as_of`, plus status (`confirmed`/`pending`/`unavailable`) | `delivery_report.sqlite`, `outcome_reports.sqlite` |
| `get_secondary_metric` | `get_secondary_metric(delivery_id: str, metric: str, as_of: str, operator: str = "<=", limit_pct: float \| None = None) -> dict` | `delivery_id`, `metric`, `as_of`, `operator`, `limit_pct` | `report_id`, `numerator`, `denominator`, `value_pct`, `status` (`confirmed`/`pending`/`unavailable`), `meets_limit` | `secondary_reports.sqlite` (`secondary_reports`) |
| `get_ab_comparisons` | `get_ab_comparisons(scope_ids: list[str], as_of: str) -> list[dict]` | `scope_ids`, `as_of` | Completed comparisons (`reported_on <= as_of`) grouped by `comparison_id` with arm deliveries | `ab_tests.sqlite`, `delivery_report.sqlite` |
| `get_video_segments` | `get_video_segments(delivery_id: str, as_of: str) -> list[dict]` | `delivery_id`, `as_of` | Segment rows (`reported_on <= as_of`) with `start_ts`, `end_ts`, playback retention, `cta_clicks` | `video_segment_metrics.sqlite` |
| `get_ad_creative` | `get_ad_creative(ad_id: str \| None = None, campaign_id: str \| None = None) -> list[dict]` | `ad_id` or `campaign_id` | `ad_id`, `campaign_id`, `ad_source`, `brand`, `ad_copy`, `cta`, `media_path` | `ads.sqlite` (`ads`) |

---

## 3. LLM vs. Deterministic Boundaries

- **Deterministic Python Only:**
  - All SQLite/CSV/brief reading and `as_of` cutoff filtering
  - Metric computation (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`, secondary percentage rates, `meets_limit`)
  - Candidate filtering, cap resolution (`case_scopes.max_spend_usd`, `ad_limits`), budget optimization, and `unallocated_budget_usd` calculation
  - Plan validation (`code/validator.py`) and CSV serialization
- **LLM Calls (`code/llm/client.py`):**
  1. **Question Constraint Extraction:** Parse free-text `question` nuances into a strict JSON schema.
  2. **Selective Creative Media Inspection:** Inspect `.jpg`/`.mp4` assets only when relevant, cached per `ad_id`.
  3. **Comparison Reasoning & Rationale:** Synthesize `comparisons_json`, `creative_recommendations_json`, and `rationale` grounded in deterministic tool outputs.

---

## 4. `as_of` Leakage Prevention

Every time-stamped table is filtered deterministically against `as_of` (ISO `YYYY-MM-DD`):
- `outcome_reports`: `reported_on <= as_of`. If `settles_on` is non-null and `settles_on > as_of`, status is `pending` (not `confirmed`).
- `secondary_reports`: `reported_on <= as_of`. If `numerator IS NULL` or `denominator IS NULL` or (`settles_on` is non-null and `settles_on > as_of`), status is `pending` (`value = None`, `meets_limit = None`).
- `delivery_report`: `delivery_date <= as_of`.
- `ad_limits`: `reported_on <= as_of` and `effective_on <= as_of`.
- `ab_tests` and `video_segment_metrics`: `reported_on <= as_of`.

---

## 5. `NULL` Scope Caps & Unallocated Budget

- **Rule for `case_scopes.max_spend_usd IS NULL` on `eligible == 1`:** Checked across all 37 sample requests (0 occurrences) and 73 scored cases (80 scopes). In those scored cases (e.g., `case_38`, `case_60`, `case_63`), `NULL` indicates no separate scope-level cap is set in `case_scopes`; spend in that scope is bounded by `budget_usd` and any active `ad_limits` or `question` constraints. Explicit `0.0` means $0 allowed.
- **Rule for `ad_limits.remaining_capacity` (Explicit Assumption):** Inspection of all 18 `remaining_capacity IS NOT NULL` rows in `ad_limits.sqlite` (`ad-limit_01` in `case_01` with `remaining_capacity = 12` and `max_spend_usd = 55.0`, plus 17 rows with `remaining_capacity = 0` and `max_spend_usd = 0.0` referencing inventory/pickup slots/stock) confirms `remaining_capacity` is a **count of remaining qualifying outcomes/fulfillment units**. When `remaining_capacity is not None`, we convert it to a spend cap via `remaining_capacity * observed_cost_per_outcome` (or `$0` if `remaining_capacity <= 0`) and enforce `min(max_spend_usd, remaining_capacity_spend_cap)`.
- **Unsupported Spend:** Whenever eligible, limit-passing, confirmed candidates cannot absorb `budget_usd` (due to scope caps, ad limits, pending reports, or secondary limit failures), the remainder is placed in `unallocated_budget_usd`. `sum(allocation_usd) + unallocated_budget_usd == budget_usd` always holds. Proposed test costs are **not** deducted from `unallocated_budget_usd`.

---

## 6. A/B Comparisons & Future Test Proposals

- **Completed (`status: "analyzed"`):** When `ab_tests` has records for the relevant scopes/campaign with `reported_on <= as_of`, retrieve both arms' deliveries, outcomes, and secondary metrics. Explain what changed (`varied`), what stayed fixed (`held_fixed`), and whether the result supports funding or disqualifies an arm.
- **Proposed (`status: "proposed"`):** Propose a future test when evidence is pending/inconclusive, a creative edit is suggested (e.g., from `video_segment_metrics` or peer ads), or the `question` asks what to test next. Specify `arms`, `varied`, `held_fixed`, `decision_rule`, and—when test prices or deadlines are given in `question`—`estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, and `fits_deadline`.
