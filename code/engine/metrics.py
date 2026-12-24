"""Deterministic metric computation, leakage-safe as of as_of."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from code.tools.marketing_tools import get_delivery_and_outcomes, get_secondary_metric

TWO_PLACES = Decimal("0.01")


def to_decimal(val: float | int | str | Decimal) -> Decimal:
    return Decimal(str(val))


def round_usd(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def wilson_ci_pct(numerator: int, denominator: int, z: float = 1.96) -> tuple[float, float]:
    """Compute Wilson score 95% confidence interval (in percent) for a binomial rate."""
    if denominator <= 0:
        return (0.0, 100.0)
    p = numerator / denominator
    n = float(denominator)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    low = max(0.0, (center - half) * 100.0)
    high = min(100.0, (center + half) * 100.0)
    return (round(low, 2), round(high, 2))


def compute_scope_ad_metrics(
    request: dict[str, Any],
    scope_id: str,
    value_overrides_by_ad: dict[str, Decimal] | None = None,
    min_outcomes_support: int = 1,
    min_secondary_denom: int = 1,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Compute leakage-safe metrics per (scope_id, ad_id) as of request['as_of']."""
    as_of = request["as_of"]
    objective = request["objective"]
    success_event = request["success_event"]
    sec_metric = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_limit = float(request["secondary_limit_pct"])

    base_outcome_val = (
        to_decimal(request["outcome_value_usd"]) if request.get("outcome_value_usd") is not None else None
    )
    incentive_cost = (
        to_decimal(request["incentive_cost_usd"]) if request.get("incentive_cost_usd") is not None else Decimal("0")
    )

    deliveries = get_delivery_and_outcomes(scope_id, as_of, success_event=success_event, dataset_dir=dataset_dir)
    if not deliveries:
        return []

    by_ad: dict[str, list[dict[str, Any]]] = {}
    for d in deliveries:
        by_ad.setdefault(d["ad_id"], []).append(d)

    results: list[dict[str, Any]] = []
    for ad_id, ad_deliveries in sorted(by_ad.items()):
        total_spend = sum((to_decimal(d["spend_usd"]) for d in ad_deliveries), Decimal("0"))
        total_impressions = sum(int(d["impressions"] or 0) for d in ad_deliveries)
        total_clicks = sum(int(d["clicks"] or 0) for d in ad_deliveries)
        delivery_ids = [d["delivery_id"] for d in ad_deliveries]
        outcome_report_ids: list[str] = []
        for d in ad_deliveries:
            outcome_report_ids.extend(d["outcome_report_ids"])

        # Outcome aggregation: require all deliveries for (scope, ad) to be confirmed if any exist
        statuses = [d["outcome_status"] for d in ad_deliveries]
        if all(s == "confirmed" for s in statuses):
            outcome_status = "confirmed"
            total_outcomes: int | None = sum(int(d["qualifying_outcomes"]) for d in ad_deliveries)
        elif any(s == "pending" for s in statuses):
            outcome_status = "pending"
            total_outcomes = None
        else:
            outcome_status = "unavailable"
            total_outcomes = None

        # Primary metric calculation
        cpo: Decimal | None = None
        if outcome_status == "confirmed" and total_outcomes is not None and total_outcomes > 0:
            cpo = round_usd(total_spend / Decimal(total_outcomes))

        primary_unit = "USD" if objective in ("cost_per_outcome", "net_value") else "count"
        primary_val: float | int | None = None
        primary_status = outcome_status

        if objective == "cost_per_outcome":
            if outcome_status == "confirmed":
                if total_outcomes and total_outcomes > 0:
                    primary_val = float(cpo)  # type: ignore[arg-type]
                else:
                    primary_status = "unavailable"
        elif objective == "max_confirmed_outcomes":
            if outcome_status == "confirmed" and total_outcomes is not None:
                primary_val = int(total_outcomes)
        elif objective == "net_value":
            override_val = value_overrides_by_ad.get(ad_id) if value_overrides_by_ad else None
            effective_val = override_val if override_val is not None else base_outcome_val
            if outcome_status == "confirmed" and total_outcomes is not None:
                if effective_val is not None:
                    net_val = (Decimal(total_outcomes) * (effective_val - incentive_cost)) - total_spend
                    primary_val = float(round_usd(net_val))
                else:
                    primary_status = "unavailable"
        else:
            raise ValueError(f"Unsupported objective: {objective!r}")

        # Secondary metric aggregation (pooled across confirmed deliveries)
        sec_rows = [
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
        sec_report_ids = [s["report_id"] for s in sec_rows if s.get("report_id")]
        sec_statuses = [s["status"] for s in sec_rows]

        sec_num: int | None = None
        sec_den: int | None = None
        sec_val_pct: float | None = None
        sec_meets: bool | None = None
        ci_low: float | None = None
        ci_high: float | None = None
        ci_crosses_limit: bool | None = None

        if all(s == "confirmed" for s in sec_statuses):
            sec_status = "confirmed"
            sec_num = sum(int(s["numerator"]) for s in sec_rows)
            sec_den = sum(int(s["denominator"]) for s in sec_rows)
            if sec_den > 0:
                sec_val_pct = round((sec_num / sec_den) * 100.0, 2)
                sec_meets = (sec_val_pct <= sec_limit) if sec_op == "<=" else (sec_val_pct >= sec_limit)
                ci_low, ci_high = wilson_ci_pct(sec_num, sec_den)
                ci_crosses_limit = ci_low <= sec_limit <= ci_high
            else:
                sec_status = "unavailable"
        elif any(s == "pending" for s in sec_statuses):
            sec_status = "pending"
        else:
            sec_status = "unavailable"

        # Statistical support assessment
        has_sufficient_sample = (
            primary_status == "confirmed"
            and sec_status == "confirmed"
            and (total_outcomes or 0) >= min_outcomes_support
            and (sec_den or 0) >= min_secondary_denom
        )
        if not has_sufficient_sample:
            support_level = "insufficient"
        elif (total_outcomes or 0) < 5 or (sec_den or 0) < 10:
            support_level = "weak"
        elif ci_crosses_limit:
            support_level = "moderate"
        else:
            support_level = "strong"

        results.append({
            "ad_variant_id": ad_id,
            "scope_id": scope_id,
            "delivery_ids": delivery_ids,
            "outcome_report_ids": outcome_report_ids,
            "secondary_report_ids": sec_report_ids,
            "spend_usd": round_usd(total_spend),
            "impressions": total_impressions,
            "clicks": total_clicks,
            "qualifying_outcomes": total_outcomes,
            "cost_per_outcome_usd": cpo,
            "primary": {
                "name": objective,
                "value": primary_val,
                "unit": primary_unit,
                "status": primary_status,
            },
            "secondary": {
                "name": sec_metric,
                "value": sec_val_pct,
                "unit": "percent",
                "status": sec_status,
                "operator": sec_op,
                "limit": sec_limit,
                "meets_limit": sec_meets,
                "numerator": sec_num,
                "denominator": sec_den,
                "ci_95_low_pct": ci_low,
                "ci_95_high_pct": ci_high,
                "ci_crosses_limit": ci_crosses_limit,
            },
            "support_level": support_level,
            "has_sufficient_sample": has_sufficient_sample,
        })

    return results
