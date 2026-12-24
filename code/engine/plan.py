"""Assemble a draft campaign plan matching the output_json.md contract."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code.engine.candidates import build_candidates
from code.engine.comparisons import analyze_comparisons
from code.engine.optimizer import optimize_allocation


def _format_num(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


def build_draft_plan(
    request: dict[str, Any],
    dataset_dir: Path | str | None = None,
    engine_args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic draft plan for a single request (no LLM calls)."""
    args = engine_args or {}
    cand_bundle = build_candidates(
        request,
        value_overrides_by_ad=args.get("value_overrides_by_ad"),
        min_outcomes_support=args.get("min_outcomes_support", 1),
        excluded_scope_ids=args.get("excluded_scope_ids"),
        dataset_dir=dataset_dir,
    )
    opt = optimize_allocation(
        request,
        cand_bundle["candidates"],
        indivisible_blocks=args.get("indivisible_blocks"),
    )

    eligible_scope_ids = [s["scope_id"] for s in cand_bundle["scopes"] if s["eligible"] == 1]
    comparisons_analyzed = analyze_comparisons(request, eligible_scope_ids, dataset_dir=dataset_dir)

    # Format decision_metrics_json
    decision_metrics: list[dict[str, Any]] = []
    for m in cand_bundle["all_metrics"]:
        decision_metrics.append({
            "ad_variant_id": m["ad_variant_id"],
            "scope": {"scope_id": m["scope_id"]},
            "spend_usd": float(m["spend_usd"]),
            "qualifying_outcomes": m["qualifying_outcomes"],
            "primary": {
                "name": m["primary"]["name"],
                "value": m["primary"]["value"],
                "unit": m["primary"]["unit"],
                "status": m["primary"]["status"],
            },
            "secondary": {
                "name": m["secondary"]["name"],
                "value": m["secondary"]["value"],
                "unit": m["secondary"]["unit"],
                "status": m["secondary"]["status"],
                "operator": m["secondary"]["operator"],
                "limit": m["secondary"]["limit"],
                "meets_limit": m["secondary"]["meets_limit"],
            },
        })

    # Format comparisons_json (analyzed findings; proposed tests added in LLM step)
    comparisons_out: list[dict[str, Any]] = []
    for c in comparisons_analyzed:
        comparisons_out.append({
            "status": "analyzed",
            "comparison_id": c["comparison_id"],
            "arms": [a["arm_id"] for a in c["arms"]],
            "varied": [c["arms"][0]["changed_element"]] if c["arms"] else [],
            "held_fixed": [c["arms"][0]["held_fixed"]] if c["arms"] else [],
            "finding": c["conclusion"],
        })

    # Build evidence_refs_json from all retrieved records
    evidence_refs: list[dict[str, str]] = [
        {
            "source_id": request["case_id"],
            "detail": f"Objective={request['objective']}, budget=${request['budget_usd']}, as_of={request['as_of']}",
        }
    ]
    seen_refs: set[str] = {request["case_id"]}

    for s in cand_bundle["scopes"]:
        sid = s["scope_id"]
        if s["eligible"] == 1 and sid not in seen_refs:
            seen_refs.add(sid)
            cap_str = f"${s['max_spend_usd']}" if s["max_spend_usd"] is not None else "no scope cap"
            evidence_refs.append({"source_id": sid, "detail": f"Eligible scope in {s['region']} ({cap_str})."})

    for c in cand_bundle["candidates"]:
        lid = c.get("limit_id")
        if lid and lid not in seen_refs:
            seen_refs.add(lid)
            evidence_refs.append({"source_id": lid, "detail": f"Active ad limit for {c['ad_variant_id']} in {c['scope_id']}."})

    for m in cand_bundle["all_metrics"]:
        for rid in m["outcome_report_ids"]:
            if rid not in seen_refs:
                seen_refs.add(rid)
                evidence_refs.append({"source_id": rid, "detail": f"Outcome report for {m['ad_variant_id']} in {m['scope_id']}."})
        for rid in m["secondary_report_ids"]:
            if rid not in seen_refs:
                seen_refs.add(rid)
                evidence_refs.append({"source_id": rid, "detail": f"Secondary report ({m['secondary']['status']}) for {m['ad_variant_id']}."})
        for did in m["delivery_ids"]:
            if did not in seen_refs:
                seen_refs.add(did)
                evidence_refs.append({"source_id": did, "detail": f"Delivery for {m['ad_variant_id']} in {m['scope_id']} (${m['spend_usd']})."})

    for c in comparisons_analyzed:
        cid = c["comparison_id"]
        if cid not in seen_refs:
            seen_refs.add(cid)
            evidence_refs.append({"source_id": cid, "detail": c["conclusion"]})

    unalloc_dec = opt["unallocated_budget_usd"]
    unalloc_num: int | float = int(unalloc_dec) if unalloc_dec == unalloc_dec.to_integral_value() else float(unalloc_dec)

    return {
        "case_id": request["case_id"],
        "allocations_json": opt["allocations"],
        "unallocated_budget_usd": unalloc_num,
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": [],  # Placeholder for LLM step
        "comparisons_json": comparisons_out,
        "evidence_refs_json": evidence_refs,
        "rationale": "[DRAFT] Deterministic allocation only; awaiting LLM constraint extraction and rationale.",
        "_meta": {
            "exclusions": cand_bundle["exclusions"],
            "analyzed_comparisons": comparisons_analyzed,
        },
    }
