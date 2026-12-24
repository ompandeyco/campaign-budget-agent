"""Grounded rationale generation with strict numeric hallucination checks."""

from __future__ import annotations

import json
import re
from typing import Any

from code.llm.client import LLMClient


def _extract_numbers(text: str) -> list[str]:
    return re.findall(r"\b\d+(?:\.\d+)?\b", text)


def _allowed_numbers_from_plan(request: dict[str, Any], plan: dict[str, Any]) -> set[str]:
    """Collect all numbers present in deterministic evidence so rationale cannot invent any."""
    blob = json.dumps({
        "as_of": request.get("as_of"),
        "decision_deadline": request.get("decision_deadline"),
        "question": request.get("question"),
        "budget_usd": request["budget_usd"],
        "secondary_limit_pct": request["secondary_limit_pct"],
        "allocations": plan["allocations_json"],
        "unallocated_budget_usd": plan["unallocated_budget_usd"],
        "decision_metrics": plan["decision_metrics_json"],
        "creative_recommendations": plan.get("creative_recommendations_json", []),
        "comparisons": plan["comparisons_json"],
        "evidence_refs": plan["evidence_refs_json"],
    })
    nums = set(_extract_numbers(blob))
    # Also allow integer/1-decimal equivalents (e.g. 10.0 -> 10)
    expanded = set(nums)
    for n in nums:
        try:
            f = float(n)
            if f.is_integer():
                expanded.add(str(int(f)))
            expanded.add(f"{f:.1f}")
            expanded.add(f"{f:.2f}")
        except ValueError:
            pass
    return expanded


def validate_rationale_numbers(rationale: str, request: dict[str, Any], plan: dict[str, Any]) -> None:
    """Verify every number in rationale appears in the grounded plan evidence."""
    if not rationale.strip():
        raise ValueError("Rationale must not be empty")
    allowed = _allowed_numbers_from_plan(request, plan)
    found = _extract_numbers(rationale)
    bad = [n for n in found if n not in allowed]
    if bad:
        raise ValueError(f"Rationale contains ungrounded numbers not in evidence: {bad}")


def _fallback_rationale(request: dict[str, Any], plan: dict[str, Any]) -> str:
    """Build a short deterministic rationale from allocations and decision_metrics."""
    allocs = plan.get("allocations_json") or []
    unalloc = plan.get("unallocated_budget_usd", 0)
    if allocs:
        parts = [f"{a['ad_variant_id']} in {a['scope']['scope_id']} (${a['allocation_usd']})" for a in allocs]
        alloc_text = "Allocated " + ", ".join(parts)
    else:
        alloc_text = "No placements funded"
    return (
        f"{alloc_text}, leaving ${unalloc} unallocated out of ${request['budget_usd']} "
        f"under {request['objective']} with {request['secondary_metric']} "
        f"{request['secondary_operator']} {request['secondary_limit_pct']}% as of {request['as_of']}."
    )


def generate_rationale(
    client: LLMClient,
    request: dict[str, Any],
    plan: dict[str, Any],
) -> str:
    """Generate a concise, grounded rationale explaining the plan and what would change it."""
    ctx = {
        "question": request["question"],
        "as_of": request["as_of"],
        "budget_usd": request["budget_usd"],
        "objective": request["objective"],
        "secondary_metric": request["secondary_metric"],
        "secondary_operator": request["secondary_operator"],
        "secondary_limit_pct": request["secondary_limit_pct"],
        "allocations": plan["allocations_json"],
        "unallocated_budget_usd": plan["unallocated_budget_usd"],
        "decision_metrics": plan["decision_metrics_json"],
        "comparisons": plan["comparisons_json"],
        "creative_recommendations": plan["creative_recommendations_json"],
    }

    messages = [
        {
            "role": "system",
            "content": (
                "Write a concise (2-4 sentences) marketing budget rationale based ONLY on the provided JSON. "
                "Explain which ads/scopes are funded, why others were excluded (caps, failed secondary limit, pending at as_of), "
                "and what evidence or test result would change the plan. "
                "Use unallocated_budget_usd as the available budget for any proposed test. "
                "Do NOT invent or round any numbers; every number you write must appear verbatim in the provided JSON."
            ),
        },
        {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)},
    ]

    orig_retries = getattr(client, "max_retries", 2)
    try:
        client.max_retries = min(2, orig_retries)
        return client.complete_text(
            messages=messages,
            stage="rationale",
            case_id=request["case_id"],
            validator=lambda txt: validate_rationale_numbers(txt, request, plan),
        )
    except ValueError as exc:
        print(f"FALLBACK_RATIONALE: {request['case_id']} ({exc})", flush=True)
        return _fallback_rationale(request, plan)
    finally:
        client.max_retries = orig_retries
