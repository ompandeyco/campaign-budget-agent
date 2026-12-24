"""Deterministic plan validator for eligibility, caps, budget reconciliation, and secondary limits."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code.tools.marketing_tools import (
    get_ad_creative,
    get_ad_limits,
    get_delivery_and_outcomes,
    get_eligible_scopes,
    get_secondary_metric,
)


@dataclass
class ValidationResult:
    """Result of validating a campaign allocation plan."""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_plan(
    request: dict[str, Any],
    allocations: list[dict[str, Any]],
    unallocated_budget_usd: float,
    decision_metrics: list[dict[str, Any]] | None = None,
    dataset_dir: Path | str | None = None,
) -> ValidationResult:
    """Validate a plan against eligibility, caps, capacity, budget, and secondary limits."""
    errors: list[str] = []
    warnings: list[str] = []

    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    as_of = request["as_of"]
    budget_usd = float(request["budget_usd"])
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = float(request["secondary_limit_pct"])

    # 1. Budget reconciliation
    if unallocated_budget_usd < -1e-6:
        errors.append(f"unallocated_budget_usd cannot be negative ({unallocated_budget_usd})")

    total_allocated = 0.0
    spend_by_scope: dict[str, float] = {}
    spend_by_ad_scope: dict[tuple[str, str], float] = {}

    for idx, alloc in enumerate(allocations):
        ad_id = alloc.get("ad_variant_id")
        scope_obj = alloc.get("scope") or {}
        scope_id = scope_obj.get("scope_id")
        amount = alloc.get("allocation_usd")

        if not ad_id or not scope_id or amount is None:
            errors.append(f"Allocation[{idx}] missing ad_variant_id, scope.scope_id, or allocation_usd")
            continue

        amount_f = float(amount)
        if amount_f < 0:
            errors.append(f"Allocation[{idx}] ({ad_id}, {scope_id}) has negative amount {amount_f}")
            continue
        if amount_f == 0:
            warnings.append(f"Allocation[{idx}] ({ad_id}, {scope_id}) has zero allocation_usd")

        total_allocated += amount_f
        spend_by_scope[scope_id] = spend_by_scope.get(scope_id, 0.0) + amount_f
        spend_by_ad_scope[(ad_id, scope_id)] = spend_by_ad_scope.get((ad_id, scope_id), 0.0) + amount_f

    if abs((total_allocated + float(unallocated_budget_usd)) - budget_usd) > 1e-4:
        errors.append(
            f"Budget mismatch: allocated ({total_allocated}) + unallocated ({unallocated_budget_usd}) != budget ({budget_usd})"
        )

    # 2. Scope eligibility & per-scope caps
    all_scopes = get_eligible_scopes(case_id, include_ineligible=True, dataset_dir=dataset_dir)
    scope_map = {s["scope_id"]: s for s in all_scopes}

    for scope_id, scope_spend in spend_by_scope.items():
        scope = scope_map.get(scope_id)
        if scope is None:
            errors.append(f"Scope {scope_id} does not belong to case_id={case_id}")
            continue
        if scope["eligible"] != 1:
            errors.append(f"Scope {scope_id} is not eligible (eligible={scope['eligible']})")
        max_scope = scope.get("max_spend_usd")
        if max_scope is not None and scope_spend > float(max_scope) + 1e-4:
            errors.append(f"Scope {scope_id} spend {scope_spend} exceeds scope cap {max_scope}")

    # 3. Ad eligibility, per-ad limits, remaining capacity, and secondary metric check
    campaign_ads = {a["ad_id"]: a for a in get_ad_creative(campaign_id=campaign_id, dataset_dir=dataset_dir)}

    for (ad_id, scope_id), ad_spend in spend_by_ad_scope.items():
        if ad_spend <= 0:
            continue

        ad_row = campaign_ads.get(ad_id)
        if ad_row is None:
            # Check if it exists in another campaign
            other = get_ad_creative(ad_id=ad_id, dataset_dir=dataset_dir)
            if other:
                errors.append(f"Ad {ad_id} belongs to {other[0]['campaign_id']}, not {campaign_id}")
            else:
                errors.append(f"Ad {ad_id} does not exist in ads.sqlite")
            continue
        if ad_row["ad_source"] != "campaign":
            errors.append(f"Ad {ad_id} has ad_source={ad_row['ad_source']!r}; peer ads cannot be funded")

        # Per-ad limits as of as_of
        limits = get_ad_limits(scope_id, as_of, ad_id=ad_id, dataset_dir=dataset_dir)
        for lim in limits:
            if lim.get("max_spend_usd") is not None and ad_spend > float(lim["max_spend_usd"]) + 1e-4:
                errors.append(
                    f"Ad {ad_id} in {scope_id} spend {ad_spend} exceeds ad_limit {lim['max_spend_usd']} ({lim['limit_id']})"
                )
            if lim.get("remaining_capacity") is not None and int(lim["remaining_capacity"]) <= 0:
                errors.append(
                    f"Ad {ad_id} in {scope_id} has remaining_capacity={lim['remaining_capacity']} ({lim['limit_id']})"
                )

        # Secondary metric & outcome support as of as_of
        if scope_id in scope_map:
            deliveries = get_delivery_and_outcomes(
                scope_id, as_of, success_event=request["success_event"], dataset_dir=dataset_dir
            )
            ad_deliveries = [d for d in deliveries if d["ad_id"] == ad_id]
            if not ad_deliveries:
                errors.append(f"Ad {ad_id} in {scope_id} has no deliveries by as_of={as_of}")
                continue

            sec_results = [
                get_secondary_metric(
                    d["delivery_id"],
                    sec_metric,
                    as_of,
                    operator=sec_op,
                    limit_pct=sec_limit,
                    dataset_dir=dataset_dir,
                )
                for d in ad_deliveries
            ]
            confirmed_secs = [s for s in sec_results if s["status"] == "confirmed"]
            if not confirmed_secs:
                statuses = [s["status"] for s in sec_results]
                errors.append(
                    f"Ad {ad_id} in {scope_id} has no confirmed secondary metric by as_of={as_of} (statuses={statuses})"
                )
            else:
                # Pool numerator/denominator across confirmed deliveries in this scope
                tot_num = sum(s["numerator"] for s in confirmed_secs)
                tot_den = sum(s["denominator"] for s in confirmed_secs)
                if tot_den <= 0:
                    errors.append(f"Ad {ad_id} in {scope_id} has zero secondary denominator")
                else:
                    pooled_pct = (tot_num / tot_den) * 100.0
                    passed = (pooled_pct <= sec_limit + 1e-9) if sec_op == "<=" else (pooled_pct >= sec_limit - 1e-9)
                    if not passed:
                        errors.append(
                            f"Ad {ad_id} in {scope_id} fails secondary limit: {pooled_pct:.2f}% {sec_op} {sec_limit}%"
                        )

    # 4. Optional consistency check against decision_metrics_json
    if decision_metrics is not None:
        dm_by_key = {
            (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")): m
            for m in decision_metrics
        }
        for (ad_id, scope_id), ad_spend in spend_by_ad_scope.items():
            if ad_spend <= 0:
                continue
            dm = dm_by_key.get((ad_id, scope_id))
            if dm is None:
                warnings.append(f"Funded ({ad_id}, {scope_id}) missing from decision_metrics_json")
            elif (dm.get("secondary") or {}).get("meets_limit") is not True:
                errors.append(f"Funded ({ad_id}, {scope_id}) does not have secondary.meets_limit=true in decision_metrics_json")

    return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)
