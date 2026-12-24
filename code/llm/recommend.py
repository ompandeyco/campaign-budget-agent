"""Creative recommendations and future A/B test proposals with code-computed cost/fit."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from code.llm.client import LLMClient


def compute_test_feasibility(
    constraints: dict[str, Any],
    unallocated_budget_usd: float,
    as_of: str,
) -> dict[str, Any]:
    """Compute test cost, available budget, fits_budget, and fits_deadline deterministically."""
    pricing = constraints.get("test_pricing")
    deadline = constraints.get("test_deadline")
    out: dict[str, Any] = {}

    if pricing is not None:
        per_arm = float(pricing.get("per_arm_usd") or 0.0)
        num_arms = int(pricing.get("num_arms") or 2)
        fee = float(pricing.get("one_time_fee_usd") or 0.0)
        est_cost = round(per_arm * num_arms + fee, 2)
        avail = round(float(unallocated_budget_usd), 2)
        out["estimated_cost_usd"] = int(est_cost) if est_cost.is_integer() else est_cost
        out["available_for_test_usd"] = int(avail) if avail.is_integer() else avail
        out["fits_budget"] = est_cost <= avail

    if deadline is not None and deadline.get("deadline_date"):
        d_days = int(deadline.get("delivery_days") or 0)
        r_days = int(deadline.get("reporting_days") or 0)
        as_of_dt = datetime.strptime(as_of, "%Y-%m-%d")
        dl_dt = datetime.strptime(deadline["deadline_date"], "%Y-%m-%d")
        settle_dt = as_of_dt + timedelta(days=d_days + r_days)
        out["fits_deadline"] = settle_dt <= dl_dt

    return out


def generate_recommendations_and_tests(
    client: LLMClient,
    request: dict[str, Any],
    constraints: dict[str, Any],
    draft_plan: dict[str, Any],
    inspected_creatives: dict[str, dict[str, Any]],
    video_segments_by_ad: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Generate grounded creative_recommendations_json and proposed comparisons_json."""
    analyzed_comps = draft_plan["_meta"]["analyzed_comparisons"]
    needs_creative = bool(
        (constraints.get("creative_request") or {}).get("needs_creative_rec")
        or (constraints.get("creative_request") or {}).get("needs_new_brief")
        or any(video_segments_by_ad.values())
    )
    needs_test = bool(
        (constraints.get("ab_test_request") or {}).get("needs_ab_proposal")
        or any(c.get("propose_followup") for c in analyzed_comps)
        or needs_creative
    )

    if not needs_creative and not needs_test:
        return {"creative_recommendations_json": [], "proposed_comparisons": []}

    feasibility = compute_test_feasibility(
        constraints, draft_plan["unallocated_budget_usd"], request["as_of"]
    )

    payload_ctx = {
        "question": request["question"],
        "objective": request["objective"],
        "secondary_metric": request["secondary_metric"],
        "secondary_operator": request["secondary_operator"],
        "secondary_limit_pct": request["secondary_limit_pct"],
        "decision_metrics": draft_plan["decision_metrics_json"],
        "analyzed_comparisons": draft_plan["comparisons_json"],
        "inspected_creatives": inspected_creatives,
        "video_segments_by_ad": video_segments_by_ad,
        "needs_creative_rec": needs_creative,
        "needs_test_proposal": needs_test,
    }

    messages = [
        {
            "role": "system",
            "content": (
                "You recommend creative edits (only when requested or supported by video segments/inspections) "
                "and propose future A/B tests (only when needed). Return strict JSON with keys:\n"
                '{"creative_recommendations": [{"ad_variant_id": "ad_13 or null", "element": "...", '
                '"proposed_change": "...", "reference": "timestamp/detail", "reason": "...", "source_id": "..."}], '
                '"proposed_tests": [{"arms": ["arm a", "arm b"], "varied": ["..."], "held_fixed": ["..."], '
                '"decision_rule": "..."}]}\n'
                "Every creative recommendation must cite a real source_id from video_segments or inspected_creatives."
            ),
        },
        {"role": "user", "content": json.dumps(payload_ctx, ensure_ascii=False)},
    ]

    valid_sources = set(inspected_creatives.keys()) | {
        s["segment_report_id"] for segs in video_segments_by_ad.values() for s in segs
    }

    def _validate(p: dict[str, Any]) -> None:
        if "creative_recommendations" not in p or "proposed_tests" not in p:
            raise ValueError("Missing creative_recommendations or proposed_tests")
        for rec in p["creative_recommendations"]:
            src = rec.get("source_id")
            if valid_sources and src and src not in valid_sources and src != request["case_id"]:
                raise ValueError(f"Creative recommendation cites unknown source_id={src!r}")

    out = client.complete_json(
        messages=messages, stage="recommend_and_propose", case_id=request["case_id"], validator=_validate
    )

    proposed_out: list[dict[str, Any]] = []
    for t in out.get("proposed_tests") or []:
        entry = {
            "status": "proposed",
            "comparison_id": None,
            "arms": t["arms"],
            "varied": t["varied"],
            "held_fixed": t["held_fixed"],
            "decision_rule": t["decision_rule"],
            **feasibility,
        }
        proposed_out.append(entry)

    return {
        "creative_recommendations_json": out.get("creative_recommendations") or [],
        "proposed_comparisons": proposed_out,
    }
