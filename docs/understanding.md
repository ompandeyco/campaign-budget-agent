# Project Understanding: HackerRank Orchestrate (December 2026)

## 1. Task & Output Schema

### Task
Build an AI agent (in `code/`) that recommends how to allocate each client's remaining campaign budget across ad variants and delivery scopes for 500 scored requests in `dataset/marketing_requests.csv`, writing the resulting plans to `output.csv` at the repository root. The agent must also be paired with an evaluator (`code/evaluation/main.py`) that produces `code/evaluation/evaluation.md` (one verdict per scored `case_id`) and `code/evaluation/usage_report.md` (token usage and cost breakdown).

### Exact `output.csv` Schema
UTF-8, LF line endings, 500 data rows (one per scored `case_id`), with these 8 columns in exact order:

1. `case_id` — Request ID from `marketing_requests.csv`.
2. `allocations_json` — JSON array of `{"ad_variant_id": "...", "scope": {"scope_id": "..."}, "allocation_usd": <number>}` for each funded placement.
3. `unallocated_budget_usd` — Remaining `budget_usd` after subtracting the sum of `allocation_usd` in `allocations_json` (does **not** subtract proposed test costs).
4. `decision_metrics_json` — JSON array of objects per ad/scope evaluated, each containing `ad_variant_id`, `scope` (`{"scope_id": "..."}`), optional `spend_usd` / `qualifying_outcomes`, `primary` (`name`, `value`, `unit`, `status`), and `secondary` (`name`, `value`, `unit`, `status`, `operator`, `limit`, `meets_limit`).
5. `creative_recommendations_json` — JSON array of creative edits/creations (`ad_variant_id` or `null` for new creative, `element`, `proposed_change`, optional `reference`, `reason`, `source_id`).
6. `comparisons_json` — JSON array of completed (`status: "analyzed"`, `comparison_id`, `arms`, `varied`, `held_fixed`, `finding`) and/or proposed (`status: "proposed"`, `comparison_id: null`, `arms`, `varied`, `held_fixed`, `decision_rule`, plus optional `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline`) A/B tests.
7. `evidence_refs_json` — JSON array of `{"source_id": "...", "detail": "..."}` citing all reports, scopes, limits, deliveries, comparisons, or creatives used.
8. `rationale` — Concise plain-text explanation of how the plan satisfies the client's goal, budget, secondary limit, and cutoff constraints.

All `_json` cells must be compact, single-line JSON arrays (`[]` when empty; `null` for pending/undefined values; numeric `0` for measured zero).

---

## 2. Input Fields (`marketing_requests.csv` & `campaign_briefs/`)

`marketing_requests.csv` (500 rows) and `sample_marketing_requests.csv` (37 rows) share 13 columns:

| Column | Meaning |
| --- | --- |
| `case_id` | Unique identifier for the client decision request (joins to `case_scopes.sqlite`). |
| `campaign_id` | Shared campaign identifier (joins to `ads.sqlite` and `dataset/campaign_briefs/*.md`). |
| `question` | Natural-language request specifying nuances, constraints (e.g., minimum confirmed outcomes, excluded markets, test pricing/deadlines, creative/A/B questions, or per-unit values). |
| `as_of` | **Reporting cutoff date** (YYYY-MM-DD). Only evidence reported/effective on or before `as_of` may be used for today's allocation decision. |
| `decision_deadline` | Date by which the booking/decision must be made (used to judge whether pending reports or proposed tests can settle in time). |
| `budget_usd` | Total remaining budget available to allocate for this request. |
| `objective` | Primary optimization goal: `cost_per_outcome` (418 rows), `net_value` (52 rows), or `max_confirmed_outcomes` (30 rows). |
| `success_event` | The qualifying outcome event name in `outcome_reports.sqlite` (e.g., `first_fulfilled_attributed_app_order`). |
| `outcome_value_usd` | Dollar value per qualifying outcome (populated in 36/500 rows; other `net_value` cases specify per-ad/per-unit contribution in `question`). |
| `incentive_cost_usd` | Incentive/rebate cost per outcome (populated in 10/500 rows; must be accounted for in `net_value` calculations). |
| `secondary_metric` | Metric name in `secondary_reports.sqlite` that must be protected (e.g., `seven_day_uninstall_rate`). |
| `secondary_operator` | Comparison operator for the secondary limit: `<=` (490 rows) or `>=` (10 rows). |
| `secondary_limit_pct` | Numeric threshold (in percent, e.g. `10.0` for 10%) that the secondary metric must satisfy. |

Each of the 30 files in `dataset/campaign_briefs/*.md` provides the shared `Campaign ID`, campaign goal, target audience, primary metric, qualifying outcome definition, total budget, testing allowance, and decision deadline.

---

## 3. SQLite Schema & Relationships

```
marketing_requests.csv
  ├── case_id ──────────────────► case_scopes.sqlite (case_scopes.case_id)
  │                                   │
  │                                   ├── scope_id ──► delivery_report.sqlite (scope_id)
  │                                   └── scope_id ──► ad_limits.sqlite (scope_id)
  │
  └── campaign_id ──────────────► ads.sqlite (ads.campaign_id)
                                      │
                                      ├── ad_id ─────► delivery_report.sqlite (ad_id)
                                      ├── ad_id ─────► ad_limits.sqlite (ad_id)
                                      └── media_path ► dataset/media/...

delivery_report.sqlite (delivery_id)
  ├── delivery_id ──► outcome_reports.sqlite (delivery_id)
  ├── delivery_id ──► secondary_reports.sqlite (delivery_id)
  ├── delivery_id ──► ab_tests.sqlite (delivery_id)
  └── delivery_id ──► video_segment_metrics.sqlite (delivery_id)
```

### Which Table Answers Which Question
- **`case_scopes.sqlite` (`case_scopes`, 1,239 rows):** Market, region, audience, platform, channel, device, OS, language, age band, `eligible` (`1`, `0`, or `NULL`), and scope-level `max_spend_usd`. Answers *where* we are allowed to spend and the scope spend cap.
- **`ads.sqlite` (`ads`, 221 rows):** `ad_id`, `campaign_id`, `ad_copy`, `cta`, `media_path`, `ad_source` (`campaign` = 207, `peer` = 14), `brand`. Answers *what* the ad says/shows and whether it is a client or peer ad.
- **`ad_limits.sqlite` (`ad_limits`, 792 rows):** `(scope_id, ad_id)`-specific `max_spend_usd`, `remaining_capacity`, `effective_on`, `reported_on`, `reason`. Answers ad-level spend/fulfillment caps.
- **`delivery_report.sqlite` (`delivery_report`, 2,155 rows):** `delivery_id`, `scope_id`, `ad_id`, `delivery_date`, `impressions`, `clicks`, `interactions`, `video_starts`, `spend_usd`. Answers *how much* ran and *what* was spent.
- **`outcome_reports.sqlite` (`outcome_reports`, 4,571 rows):** `report_id`, `delivery_id`, `event`, `stage` (`funnel` or `outcome`), `count`, `reported_on`, `settles_on`, `measurement_definition`. Answers funnel and qualifying outcome counts and whether an outcome is settled or pending.
- **`secondary_reports.sqlite` (`secondary_reports`, 2,193 rows):** `report_id`, `delivery_id`, `metric`, `numerator`, `denominator`, `window_days`, `reported_on`, `settles_on`. Answers secondary metric rates (`numerator / denominator * 100`) and whether the report is pending (`numerator IS NULL` / `settles_on` after `as_of`).
- **`ab_tests.sqlite` (`ab_tests`, 210 rows):** `comparison_id`, `arm_id`, `delivery_id`, `assignment_method`, `changed_element`, `held_fixed`, `reported_on`. Links deliveries into randomized A/B test arms.
- **`video_segment_metrics.sqlite` (`video_segment_metrics`, 594 rows):** `segment_report_id`, `delivery_id`, `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`, `reported_on`. Answers segment-level retention and CTA engagement for video deliveries.

---

## 4. Plan Validity Rules

1. **Eligibility:** Only fund `(ad_variant_id, scope_id)` pairs where `case_scopes.eligible == 1`, `ads.ad_source == 'campaign'`, and the request/question does not exclude that market/scope.
2. **Per-Ad Limits (`ad_limits`):** Respect `ad_limits.max_spend_usd` (and `remaining_capacity` when present) for `(scope_id, ad_id)` when `effective_on <= as_of` / `reported_on <= as_of`. A limit of `0.0` blocks funding that ad in that scope.
3. **Scope Caps (`case_scopes.max_spend_usd`):** Total spend allocated to a `scope_id` across all ads must not exceed `case_scopes.max_spend_usd` (if `0.0`, no spend is allowed; if `NULL`, check `question`/budget).
4. **Budget Reconciliation:** `sum(allocation_usd) + unallocated_budget_usd == budget_usd`, with `allocation_usd >= 0` and `unallocated_budget_usd >= 0`. Unsupported spend must be left unallocated.
5. **Secondary Metric Limit:** Funded `(ad_variant_id, scope_id)` options must satisfy `secondary_metric <operator> secondary_limit_pct` using confirmed evidence available by `as_of`. Pending (`status: "pending"`) or failing (`meets_limit: false`) options cannot be funded as proven winners (unless explicitly handled by a request rule).
6. **No Data Leakage After `as_of`:** Any report (`outcome_reports`, `secondary_reports`, `ab_tests`, `video_segment_metrics`, `ad_limits`) with `reported_on > as_of` (or `settles_on > as_of` for pending results) must **not** be treated as known/confirmed at decision time.

---

## 5. A/B Tests & Video Segment Metrics

- **Completed A/B Tests (`ab_tests.sqlite` where `reported_on <= as_of`):**
  - Join `ab_tests` → `delivery_report` → `outcome_reports` & `secondary_reports` via `delivery_id`.
  - Compare arms on both primary and secondary metrics, noting `varied` vs `held_fixed`. Only credit a specific creative element if the test isolates it.
  - If an arm spans multiple deliveries, pool only when evidence supports pooling.
- **Proposed A/B Tests:**
  - When evidence is insufficient, pending, or a creative edit is warranted, propose a test with `status: "proposed"`, `comparison_id: null`, `arms`, `varied`, `held_fixed`, and `decision_rule`.
  - When `question` provides test prices/fees or a result deadline, compute `estimated_cost_usd`, `available_for_test_usd` (`unallocated_budget_usd`), `fits_budget`, and `fits_deadline` (accounting for delivery + reporting/settlement window).
- **Video Segment Metrics (`video_segment_metrics.sqlite`):**
  - Inspect `segment_start_ms`–`segment_end_ms` (converted to `MM:SS–MM:SS`), playback drop-off (`playbacks_at_start` → `playbacks_at_end`), and `cta_clicks`.
  - If a high-CTA or key product-demo segment appears late (e.g., `00:03–00:04`), recommend testing a cut that opens with that segment, citing the exact timestamp and `segment_report_id` (and inspecting the `.mp4`/`.jpg` media in `dataset/media/` when visual/audio details matter).

---

## 6. Ambiguities, Traps & Edge Cases Observed

1. **City Name vs. Scope Eligibility Trap (`case_02`):** Multiple scopes can exist for the same city/region (e.g., Chicago with `eligible=0` vs `eligible=1`). Never aggregate or select by city name alone; always join via `scope_id` and check `eligible == 1`.
2. **Pending Reports (`settles_on` / `numerator IS NULL`):** A pending secondary report (e.g., arriving `as_of + 1 day`) cannot be used to justify funding today, even if its primary metric looks better.
3. **`net_value` Without `outcome_value_usd` (`case_36`):** 16 of 52 `net_value` requests have an empty `outcome_value_usd` column and instead embed per-ad or per-unit contribution values (and effective dates!) inside `question`.
4. **Conflicting / Multiple Deliveries & Measurement Definitions:** `outcome_reports` has both `stage='funnel'` and `stage='outcome'` rows, plus `measurement_definition` on 522 rows. We must filter strictly to `stage='outcome'` and matching `event == success_event` (and check `measurement_definition` compatibility).
5. **Zero/Null Caps & `remaining_capacity`:** `case_scopes.max_spend_usd` can be `0.0` (buy closed, e.g., Twin Cities in `case_03`) or `NULL` (80 eligible rows). `ad_limits` can also cap `remaining_capacity` (units) rather than just USD.
6. **Peer Ads (`ad_source == 'peer'`):** 14 ads are competitor/peer ads (`eligible` is `NULL` in `case_scopes`). They can inspire creative recommendations or serve as benchmarks (when goal/audience/window match) but must **never** be funded.
7. **Operator Direction (`>=` vs `<=`):** 10 requests in `marketing_requests.csv` use `>=` for `secondary_operator` (e.g., minimum retention/completion rate) rather than `<=`.
8. **Multimodal Inspection:** Media files in `dataset/media/` include `.jpg` and `.mp4` (including multi-frame carousel images `-01.jpg`, `-02.jpg`, etc.). Creative recommendations and timestamp citations require inspecting actual media/segment data when text alone is insufficient.
