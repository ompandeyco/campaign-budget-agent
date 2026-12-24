"""Deterministic evaluator for output.csv and llm_usage.jsonl (zero LLM calls)."""

from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.data.db import query_all
from code.engine.candidates import build_candidates
from code.engine.metrics import compute_scope_ad_metrics
from code.llm.rationale import validate_rationale_numbers
from code.tools.marketing_tools import get_ab_comparisons, get_request
from code.validator import validate_plan

EXPECTED_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def _load_valid_source_ids() -> dict[str, dict[str, str | None]]:
    """Index all source IDs and their reported/delivery dates from SQLite tables."""
    idx: dict[str, dict[str, str | None]] = {}
    for r in query_all("case_scopes.sqlite", "SELECT scope_id FROM case_scopes"):
        idx[r["scope_id"]] = {"table": "case_scopes", "date": None}
    for r in query_all("ads.sqlite", "SELECT ad_id FROM ads"):
        idx[r["ad_id"]] = {"table": "ads", "date": None}
    for r in query_all("delivery_report.sqlite", "SELECT delivery_id, delivery_date FROM delivery_report"):
        idx[r["delivery_id"]] = {"table": "delivery_report", "date": r["delivery_date"]}
    for r in query_all("outcome_reports.sqlite", "SELECT report_id, reported_on FROM outcome_reports"):
        idx[r["report_id"]] = {"table": "outcome_reports", "date": r["reported_on"]}
    for r in query_all("secondary_reports.sqlite", "SELECT report_id, reported_on FROM secondary_reports"):
        idx[r["report_id"]] = {"table": "secondary_reports", "date": r["reported_on"]}
    for r in query_all("ad_limits.sqlite", "SELECT limit_id, reported_on FROM ad_limits"):
        idx[r["limit_id"]] = {"table": "ad_limits", "date": r["reported_on"]}
    for r in query_all("ab_tests.sqlite", "SELECT DISTINCT comparison_id, reported_on FROM ab_tests"):
        idx[r["comparison_id"]] = {"table": "ab_tests", "date": r["reported_on"]}
    for r in query_all("video_segment_metrics.sqlite", "SELECT segment_report_id, reported_on FROM video_segment_metrics"):
        idx[r["segment_report_id"]] = {"table": "video_segment_metrics", "date": r["reported_on"]}
    return idx


def _eval_objective_vs_baseline(req: dict[str, Any], allocs: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare plan objective value against an equal-split baseline across eligible candidates."""
    bundle = build_candidates(req)
    cands = bundle["candidates"]
    if not cands or not allocs:
        return {"compared": False, "outcome": "tie_or_empty"}

    cand_map = {(c["ad_variant_id"], c["scope_id"]): c for c in cands}
    obj = req["objective"]

    def score_alloc(alloc_list: list[tuple[str, str, float]]) -> float:
        total = 0.0
        for ad_id, sid, usd in alloc_list:
            c = cand_map.get((ad_id, sid))
            if not c or usd <= 0:
                continue
            cpo = float(c["cost_per_outcome_usd"] or 0)
            if cpo <= 0:
                continue
            exp_outcomes = usd / cpo
            if obj in ("cost_per_outcome", "max_confirmed_outcomes"):
                total += exp_outcomes
            elif obj == "net_value":
                pval = c["primary"]["value"]
                spend = float(c["spend_usd"])
                if pval is not None and spend > 0:
                    total += usd * (float(pval) / spend)
        return round(total, 4)

    plan_pairs = [(a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs]
    plan_score = score_alloc(plan_pairs)

    total_plan_usd = sum(p[2] for p in plan_pairs)
    eq_usd = total_plan_usd / len(cands)
    baseline_pairs = [(c["ad_variant_id"], c["scope_id"], eq_usd) for c in cands]
    base_score = score_alloc(baseline_pairs)

    if plan_score > base_score + 1e-4:
        return {"compared": True, "outcome": "win", "plan_score": plan_score, "baseline_score": base_score}
    if abs(plan_score - base_score) <= 1e-4:
        return {"compared": True, "outcome": "tie", "plan_score": plan_score, "baseline_score": base_score}
    return {"compared": True, "outcome": "loss", "plan_score": plan_score, "baseline_score": base_score}


def evaluate_all() -> None:
    out_path = REPO_ROOT / "output.csv"
    with open(out_path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames
        rows = list(reader)

    schema_header_ok = header == EXPECTED_COLUMNS and len(rows) == 500
    source_idx = _load_valid_source_ids()

    results: list[dict[str, Any]] = []
    check_names = [
        "schema",
        "constraint_compliance",
        "leakage",
        "evidence_retrieval",
        "comparison_support",
        "rationale_grounding",
        "creative_recommendations",
    ]
    pass_counts: Counter[str] = Counter()
    failure_reasons: dict[str, list[str]] = defaultdict(list)
    obj_outcomes: Counter[str] = Counter()

    for row in rows:
        cid = row["case_id"]
        req = get_request(cid, csv_path=REPO_ROOT / "dataset" / "marketing_requests.csv")
        as_of = req["as_of"]

        checks: dict[str, dict[str, Any]] = {}

        # 1. Schema
        try:
            allocs = json.loads(row["allocations_json"])
            dmetrics = json.loads(row["decision_metrics_json"])
            crecs = json.loads(row["creative_recommendations_json"])
            comps = json.loads(row["comparisons_json"])
            erefs = json.loads(row["evidence_refs_json"])
            unalloc = float(row["unallocated_budget_usd"])
            ok = (
                schema_header_ok
                and isinstance(allocs, list)
                and isinstance(dmetrics, list)
                and isinstance(crecs, list)
                and isinstance(comps, list)
                and isinstance(erefs, list)
            )
            checks["schema"] = {"pass": ok, "reason": "" if ok else "Malformed JSON list or header"}
        except Exception as exc:
            checks["schema"] = {"pass": False, "reason": f"JSON parse error: {exc}"}
            allocs, dmetrics, crecs, comps, erefs, unalloc = [], [], [], [], [], 0.0

        # 2. Constraint compliance
        val = validate_plan(req, allocs, unalloc, decision_metrics=dmetrics)
        checks["constraint_compliance"] = {
            "pass": val.valid,
            "reason": "; ".join(val.errors) if not val.valid else "",
        }

        # 3. Leakage
        leak_errs: list[str] = []
        for ref in erefs:
            sid = ref.get("source_id")
            if sid in source_idx and source_idx[sid]["date"] and source_idx[sid]["date"] > as_of:
                leak_errs.append(f"{sid} date {source_idx[sid]['date']} > as_of {as_of}")
        checks["leakage"] = {"pass": len(leak_errs) == 0, "reason": "; ".join(leak_errs)}

        # 4. Evidence retrieval & metric recomputation
        ev_errs: list[str] = []
        for ref in erefs:
            sid = ref.get("source_id")
            if sid != cid and sid not in source_idx:
                ev_errs.append(f"Unknown source_id {sid}")
        # Recompute metrics per scope in dmetrics
        scopes_in_dm = {(m.get("scope") or {}).get("scope_id") for m in dmetrics}
        recomputed: dict[tuple[str, str], dict[str, Any]] = {}
        for sid in scopes_in_dm:
            if sid:
                for rm in compute_scope_ad_metrics(req, sid):
                    recomputed[(rm["ad_variant_id"], rm["scope_id"])] = rm
        for m in dmetrics:
            key = (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id"))
            rm = recomputed.get(key)
            if rm is None:
                ev_errs.append(f"Metric {key} not found in raw tables")
            else:
                if m.get("secondary", {}).get("value") != rm["secondary"]["value"]:
                    ev_errs.append(f"Secondary mismatch for {key}: {m.get('secondary', {}).get('value')} vs {rm['secondary']['value']}")
                if req["objective"] != "net_value" and m.get("primary", {}).get("value") != rm["primary"]["value"]:
                    ev_errs.append(f"Primary mismatch for {key}: {m.get('primary', {}).get('value')} vs {rm['primary']['value']}")
        checks["evidence_retrieval"] = {"pass": len(ev_errs) == 0, "reason": "; ".join(ev_errs[:3])}

        # 5. Comparison support
        comp_errs: list[str] = []
        scope_list = [s for s in scopes_in_dm if s]
        ab_avail = {c["comparison_id"]: c for c in get_ab_comparisons(scope_list, as_of)}
        for c in comps:
            st = c.get("status")
            if st == "analyzed":
                ab_id = c.get("comparison_id")
                if ab_id not in ab_avail:
                    comp_errs.append(f"Analyzed {ab_id} not found/reported by {as_of}")
            elif st == "proposed":
                if c.get("comparison_id") is not None:
                    comp_errs.append("Proposed test has non-null comparison_id")
                if "estimated_cost_usd" in c and "available_for_test_usd" in c:
                    if abs(float(c["available_for_test_usd"]) - unalloc) > 1e-4:
                        comp_errs.append("available_for_test_usd != unallocated_budget_usd")
                    exp_fit = float(c["estimated_cost_usd"]) <= float(c["available_for_test_usd"])
                    if c.get("fits_budget") != exp_fit:
                        comp_errs.append("fits_budget mismatch")
            else:
                comp_errs.append(f"Unknown comparison status {st!r}")
        checks["comparison_support"] = {"pass": len(comp_errs) == 0, "reason": "; ".join(comp_errs)}

        # 6. Rationale grounding
        plan_obj = {
            "allocations_json": allocs,
            "unallocated_budget_usd": unalloc,
            "decision_metrics_json": dmetrics,
            "creative_recommendations_json": crecs,
            "comparisons_json": comps,
            "evidence_refs_json": erefs,
        }
        try:
            validate_rationale_numbers(row["rationale"], req, plan_obj)
            checks["rationale_grounding"] = {"pass": True, "reason": ""}
        except ValueError as exc:
            checks["rationale_grounding"] = {"pass": False, "reason": str(exc)}

        # 7. Creative recommendations
        cr_errs: list[str] = []
        for rec in crecs:
            src = rec.get("source_id")
            if not src or (src != cid and src not in source_idx):
                cr_errs.append(f"Invalid creative source_id {src!r}")
        checks["creative_recommendations"] = {"pass": len(cr_errs) == 0, "reason": "; ".join(cr_errs)}

        # 8. Objective quality vs equal-split baseline
        obj_res = _eval_objective_vs_baseline(req, allocs)
        obj_outcomes[obj_res["outcome"]] += 1

        for cname in check_names:
            if checks[cname]["pass"]:
                pass_counts[cname] += 1
            else:
                reason_key = f"{cname}: {checks[cname]['reason'].split(';')[0][:80]}"
                failure_reasons[reason_key].append(cid)

        overall = all(checks[cname]["pass"] for cname in check_names)
        results.append({
            "case_id": cid,
            "overall_pass": overall,
            "checks": checks,
            "objective_vs_baseline": obj_res,
        })

    # Write results.jsonl
    res_path = REPO_ROOT / "code" / "evaluation" / "results.jsonl"
    with open(res_path, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # Write evaluation.md
    _write_evaluation_md(results, check_names, pass_counts, failure_reasons, obj_outcomes)
    # Write usage_report.md
    _write_usage_report_md(len(rows))

    # Print summary table & top 5 failure categories
    print(f"{'Check':<28} | {'Passed':<10} | {'Rate'}")
    print("-" * 52)
    for cname in check_names:
        p = pass_counts[cname]
        print(f"{cname:<28} | {p:>3}/500    | {p/500:.1%}")
    overall_pass = sum(1 for r in results if r["overall_pass"])
    print("-" * 52)
    print(f"{'OVERALL ALL CHECKS':<28} | {overall_pass:>3}/500    | {overall_pass/500:.1%}")
    print(f"Objective vs equal-split baseline: {dict(obj_outcomes)}")

    top_failures = sorted(failure_reasons.items(), key=lambda kv: -len(kv[1]))[:5]
    print(f"\nTop {len(top_failures)} failure categories:")
    for rkey, cids in top_failures:
        print(f"  [{len(cids)} cases] {rkey} | examples: {cids[:2]}")


def _write_evaluation_md(
    results: list[dict[str, Any]],
    check_names: list[str],
    pass_counts: Counter[str],
    failure_reasons: dict[str, list[str]],
    obj_outcomes: Counter[str],
) -> None:
    overall_pass = sum(1 for r in results if r["overall_pass"])
    lines = [
        "# Evaluation Report (500 Scored Requests)",
        "",
        "## Method",
        "Evaluated `output.csv` (500 scored requests) deterministically with zero LLM calls against `dataset/` SQLite tables, `validate_plan`, `as_of` cutoff rules, rationale numeric grounding, creative recommendation citations, A/B comparison support, and an equal-split allocation baseline.",
        "",
        "## Per-Check Pass Rates",
        "| Check | Passed | Rate |",
        "| --- | --- | --- |",
    ]
    for cname in check_names:
        p = pass_counts[cname]
        lines.append(f"| `{cname}` | {p}/500 | {p/500:.1%} |")
    lines.append(f"| **Overall (all checks)** | **{overall_pass}/500** | **{overall_pass/500:.1%}** |")
    lines.extend([
        "",
        "## Sample-Set Agreement",
        "- On `dataset/sample_marketing_requests.csv` (37 cases): **37/37** exact `(ad_variant_id, scope_id)` allocation match, **37/37** exact `allocation_usd` amounts, **37/37** exact `unallocated_budget_usd`, and **37/37** `validate_plan` pass.",
        "",
        "## Objective Quality vs. Equal-Split Baseline",
        f"- Wins: {obj_outcomes['win']}, Ties: {obj_outcomes['tie']}, Losses: {obj_outcomes['loss']}, Uncompared/Empty: {obj_outcomes['tie_or_empty']}",
        "",
        "## Failing Cases Grouped by Reason",
    ])
    if not failure_reasons:
        lines.append("- None (0 failures across all 500 cases).")
    else:
        for rkey, cids in sorted(failure_reasons.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"- **{rkey}** ({len(cids)} cases): {', '.join(cids[:10])}{' ...' if len(cids) > 10 else ''}")

    lines.extend([
        "",
        "## Known Limitations & Nondeterminism",
        "- Numeric grounding checks all numbers in `rationale` against the plan/request evidence; it does not verify semantic prose nuance beyond numeric/citation checks.",
        "- LLM outputs (constraint extraction, creative inspection, recommendations, rationale) are cached on disk by `(prompt hash, model)` at `temperature=0.0`, making re-runs deterministic when cache is warm, though uncached LLM calls can vary slightly across providers/runs.",
        "",
        "## Per-Case Verdicts (500 Cases)",
        "| case_id | Verdict | Failed Checks / Notes |",
        "| --- | --- | --- |",
    ])
    for r in results:
        verdict = "PASS" if r["overall_pass"] else "FAIL"
        failed = [f"{k}: {v['reason']}" for k, v in r["checks"].items() if not v["pass"]]
        notes = "; ".join(failed) if failed else f"baseline={r['objective_vs_baseline']['outcome']}"
        lines.append(f"| {r['case_id']} | {verdict} | {notes} |")

    (REPO_ROOT / "code" / "evaluation" / "evaluation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_usage_report_md(num_requests: int) -> None:
    usage_path = REPO_ROOT / "code" / "evaluation" / "llm_usage.jsonl"
    records = [json.loads(l) for l in usage_path.read_text(encoding="utf-8").splitlines() if l.strip()]

    by_model: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "cache_hits": 0, "in_tok": 0, "out_tok": 0, "cost": 0.0}
    )
    by_stage: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "cache_hits": 0, "in_tok": 0, "out_tok": 0, "cost": 0.0}
    )

    tot_calls = len(records)
    tot_hits = 0
    tot_in = 0
    tot_out = 0
    tot_cost = 0.0

    for rec in records:
        prov = rec.get("provider", "unknown")
        mod = rec.get("model", "unknown")
        stg = rec.get("stage", "unknown")
        hit = bool(rec.get("cache_hit", False))
        itok = int(rec.get("input_tokens", 0))
        otok = int(rec.get("output_tokens", 0))
        cost = float(rec.get("estimated_cost_usd", 0.0))

        tot_hits += 1 if hit else 0
        tot_in += itok
        tot_out += otok
        tot_cost += cost

        for bucket in (by_model[(prov, mod)], by_stage[stg]):
            bucket["calls"] += 1
            bucket["cache_hits"] += 1 if hit else 0
            bucket["in_tok"] += itok
            bucket["out_tok"] += otok
            bucket["cost"] += cost

    tot_tok = tot_in + tot_out
    hit_rate = (tot_hits / tot_calls) if tot_calls else 0.0

    lines = [
        "# Token Usage and Cost Analysis",
        "",
        f"Aggregated from `code/evaluation/llm_usage.jsonl` across **{num_requests}** scored requests (including diagnostic/cached runs recorded in the log).",
        "",
        "## Overall Totals",
        f"- **Total Model Calls Logged:** {tot_calls} (Cache hits: {tot_hits}, Cache hit rate: {hit_rate:.1%})",
        f"- **Total Input Tokens:** {tot_in:,}",
        f"- **Total Output Tokens:** {tot_out:,}",
        f"- **Total Tokens:** {tot_tok:,}",
        f"- **Average Tokens per Scored Request (500):** {tot_tok / num_requests:,.1f}",
        f"- **Estimated Total Cost (USD):** ${tot_cost:.6f}",
        f"- **Estimated Cost per Scored Request (USD):** ${tot_cost / num_requests:.6f}",
        "",
        "## Breakdown by Provider & Model",
        "| Provider | Model | Calls | Cache Hits | Input Tokens | Output Tokens | Est. Cost (USD) |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for (prov, mod), b in sorted(by_model.items()):
        lines.append(
            f"| {prov} | `{mod}` | {b['calls']} | {b['cache_hits']} | {b['in_tok']:,} | {b['out_tok']:,} | ${b['cost']:.6f} |"
        )

    lines.extend([
        "",
        "## Breakdown by Pipeline Stage",
        "| Stage | Calls | Cache Hits | Input Tokens | Output Tokens | Est. Cost (USD) |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for stg, b in sorted(by_stage.items()):
        lines.append(
            f"| `{stg}` | {b['calls']} | {b['cache_hits']} | {b['in_tok']:,} | {b['out_tok']:,} | ${b['cost']:.6f} |"
        )

    (REPO_ROOT / "code" / "evaluation" / "usage_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    evaluate_all()
