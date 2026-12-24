"""Deterministic A/B comparison analysis as of as_of."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code.tools.marketing_tools import get_ab_comparisons, get_delivery_and_outcomes, get_secondary_metric


def analyze_comparisons(
    request: dict[str, Any],
    scope_ids: list[str],
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Analyze completed A/B comparisons available as of as_of and determine support."""
    as_of = request["as_of"]
    success_event = request["success_event"]
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = float(request["secondary_limit_pct"])

    raw_comps = get_ab_comparisons(scope_ids, as_of, dataset_dir=dataset_dir)
    if not raw_comps:
        return []

    # Cache delivery outcomes by scope_id
    outcomes_by_scope: dict[str, dict[str, dict[str, Any]]] = {}
    for sid in scope_ids:
        dels = get_delivery_and_outcomes(sid, as_of, success_event=success_event, dataset_dir=dataset_dir)
        outcomes_by_scope[sid] = {d["delivery_id"]: d for d in dels}

    analyzed: list[dict[str, Any]] = []
    for comp in raw_comps:
        cid = comp["comparison_id"]
        arm_results: list[dict[str, Any]] = []
        arm_scopes: set[str] = set()

        for arm in comp["arms"]:
            did = arm["delivery_id"]
            sid = arm["delivery"]["scope_id"]
            arm_scopes.add(sid)
            d_info = outcomes_by_scope.get(sid, {}).get(did)
            spend = float(arm["delivery"]["spend_usd"])
            outcomes = d_info["qualifying_outcomes"] if d_info else None
            out_status = d_info["outcome_status"] if d_info else "unavailable"
            cpo = round(spend / outcomes, 2) if (out_status == "confirmed" and outcomes and outcomes > 0) else None

            sec = get_secondary_metric(
                did, sec_metric, as_of, operator=sec_op, limit_pct=sec_limit, dataset_dir=dataset_dir
            )
            arm_results.append({
                "arm_id": arm["arm_id"],
                "delivery_id": did,
                "ad_id": arm["delivery"]["ad_id"],
                "scope_id": sid,
                "spend_usd": spend,
                "qualifying_outcomes": outcomes,
                "outcome_status": out_status,
                "cost_per_outcome_usd": cpo,
                "secondary_pct": sec["value_pct"],
                "secondary_status": sec["status"],
                "meets_limit": sec["meets_limit"],
                "changed_element": arm["changed_element"],
                "held_fixed": arm["held_fixed"],
            })

        same_scope = len(arm_scopes) == 1
        all_settled = all(
            a["outcome_status"] == "confirmed" and a["secondary_status"] == "confirmed"
            for a in arm_results
        )
        passing_arms = [a for a in arm_results if a["meets_limit"] is True and a["cost_per_outcome_usd"] is not None]

        lift_info: dict[str, Any] = {}
        if len(arm_results) >= 2 and all(a["cost_per_outcome_usd"] is not None for a in arm_results[:2]):
            a0, a1 = arm_results[0], arm_results[1]
            c0, c1 = a0["cost_per_outcome_usd"], a1["cost_per_outcome_usd"]
            if c0 and c0 > 0:
                lift_info = {
                    "cpo_diff_usd": round(c1 - c0, 2),
                    "cpo_pct_change": round(((c1 - c0) / c0) * 100.0, 2),
                }

        if not same_scope:
            support_level = "invalid_cross_scope"
            conclusion = "Arms ran in different scopes; cannot isolate creative effect."
            propose_followup = True
        elif not all_settled:
            support_level = "pending"
            conclusion = "At least one arm has unsettled outcomes or secondary metrics as of cutoff."
            propose_followup = True
        elif len(passing_arms) == 1:
            winner = passing_arms[0]
            support_level = "supported_winner"
            conclusion = (
                f"{winner['arm_id']} ({winner['ad_id']}) meets {sec_metric} {sec_op} {sec_limit}% "
                f"at ${winner['cost_per_outcome_usd']}/outcome; other arm(s) failed or were unsettled."
            )
            propose_followup = False
        elif len(passing_arms) >= 2:
            winner = min(passing_arms, key=lambda x: x["cost_per_outcome_usd"])
            support_level = "supported_winner"
            conclusion = (
                f"All arms pass {sec_metric} limit; {winner['arm_id']} ({winner['ad_id']}) leads at "
                f"${winner['cost_per_outcome_usd']}/outcome."
            )
            propose_followup = False
        else:
            support_level = "no_passing_arm"
            conclusion = f"No arm passed {sec_metric} {sec_op} {sec_limit}%."
            propose_followup = True

        analyzed.append({
            "status": "analyzed",
            "comparison_id": cid,
            "same_scope": same_scope,
            "all_settled": all_settled,
            "support_level": support_level,
            "metric": request["objective"],
            "lift": lift_info,
            "arms": arm_results,
            "conclusion": conclusion,
            "propose_followup": propose_followup,
        })

    return analyzed
