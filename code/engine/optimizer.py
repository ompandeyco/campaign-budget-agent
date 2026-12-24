"""Deterministic budget allocation optimizer using Decimal cents precision."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from code.engine.metrics import round_usd, to_decimal


def _rank_key(candidate: dict[str, Any], objective: str) -> tuple[Any, ...]:
    """Return sort key (smaller is better) for ranking candidates by objective."""
    cpo = candidate["cost_per_outcome_usd"]
    spend = candidate["spend_usd"]
    outcomes = candidate["qualifying_outcomes"] or 0
    pval = candidate["primary"]["value"]

    if objective == "cost_per_outcome":
        return (float(cpo) if cpo is not None else float("inf"), -outcomes, candidate["ad_variant_id"], candidate["scope_id"])
    if objective == "max_confirmed_outcomes":
        # Maximize outcomes per dollar of budget (= minimize cost per outcome)
        eff_cpo = float(cpo) if cpo is not None else float("inf")
        return (eff_cpo, -outcomes, candidate["ad_variant_id"], candidate["scope_id"])
    if objective == "net_value":
        # Maximize net value per dollar spent
        nv_per_dollar = (float(pval) / float(spend)) if (pval is not None and spend > 0) else float("-inf")
        return (-nv_per_dollar, -float(pval or 0), candidate["ad_variant_id"], candidate["scope_id"])
    raise ValueError(f"Unsupported objective: {objective!r}")


def optimize_allocation(
    request: dict[str, Any],
    candidates: list[dict[str, Any]],
    indivisible_blocks: dict[tuple[str, str], Decimal] | None = None,
) -> dict[str, Any]:
    """Allocate budget_usd across supported candidates while respecting all caps."""
    budget = round_usd(to_decimal(request["budget_usd"]))
    objective = request["objective"]

    if not candidates or budget <= Decimal("0"):
        return {
            "allocations": [],
            "allocated_budget_usd": Decimal("0.00"),
            "unallocated_budget_usd": budget,
        }

    ranked = sorted(candidates, key=lambda c: _rank_key(c, objective))
    remaining_budget = budget
    scope_spent: dict[str, Decimal] = {}
    allocations: list[dict[str, Any]] = []

    for c in ranked:
        if remaining_budget <= Decimal("0"):
            break

        # For net_value, do not fund negative expected net value
        if objective == "net_value" and (c["primary"]["value"] is None or float(c["primary"]["value"]) <= 0.0):
            continue

        sid = c["scope_id"]
        ad_id = c["ad_variant_id"]
        scope_cap: Decimal | None = c.get("scope_cap_usd")
        ad_cap: Decimal | None = c.get("ad_cap_usd")

        max_for_scope = remaining_budget
        if scope_cap is not None:
            already = scope_spent.get(sid, Decimal("0.00"))
            max_for_scope = min(max_for_scope, max(Decimal("0.00"), scope_cap - already))

        if ad_cap is not None:
            max_for_scope = min(max_for_scope, ad_cap)

        alloc_amt = round_usd(max_for_scope)
        block_cost = c.get("indivisible_block_usd")
        if indivisible_blocks and (ad_id, sid) in indivisible_blocks:
            block_cost = indivisible_blocks[(ad_id, sid)]
        if block_cost is not None:
            block_cost_d = round_usd(block_cost)
            if alloc_amt < block_cost_d:
                continue
            alloc_amt = block_cost_d

        if alloc_amt <= Decimal("0"):
            continue

        scope_spent[sid] = scope_spent.get(sid, Decimal("0.00")) + alloc_amt
        remaining_budget = round_usd(remaining_budget - alloc_amt)

        alloc_num: int | float = int(alloc_amt) if alloc_amt == alloc_amt.to_integral_value() else float(alloc_amt)
        allocations.append({
            "ad_variant_id": ad_id,
            "scope": {"scope_id": sid},
            "allocation_usd": alloc_num,
        })

    allocated_total = round_usd(budget - remaining_budget)
    return {
        "allocations": allocations,
        "allocated_budget_usd": allocated_total,
        "unallocated_budget_usd": remaining_budget,
    }
