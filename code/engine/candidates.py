"""Candidate generation with explicit exclusion reasons."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from code.engine.metrics import compute_scope_ad_metrics, round_usd, to_decimal
from code.tools.marketing_tools import get_ad_creative, get_ad_limits, get_eligible_scopes


def build_candidates(
    request: dict[str, Any],
    value_overrides_by_ad: dict[str, Decimal] | None = None,
    min_outcomes_support: int = 1,
    min_secondary_denom: int = 1,
    excluded_scope_ids: set[str] | None = None,
    dataset_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build eligible, supported (scope, ad) candidates and record all exclusions."""
    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    as_of = request["as_of"]

    all_scopes = get_eligible_scopes(case_id, include_ineligible=True, dataset_dir=dataset_dir)
    all_ads = get_ad_creative(campaign_id=campaign_id, dataset_dir=dataset_dir)
    ad_map = {a["ad_id"]: a for a in all_ads}

    candidates: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    all_metrics: list[dict[str, Any]] = []

    for scope in all_scopes:
        sid = scope["scope_id"]
        if scope["eligible"] != 1:
            exclusions.append({"scope_id": sid, "ad_variant_id": None, "reason": "ineligible_scope"})
            continue
        if excluded_scope_ids and sid in excluded_scope_ids:
            exclusions.append({"scope_id": sid, "ad_variant_id": None, "reason": "excluded_by_request"})
            continue

        scope_cap = to_decimal(scope["max_spend_usd"]) if scope.get("max_spend_usd") is not None else None
        if scope_cap is not None and scope_cap <= Decimal("0"):
            exclusions.append({"scope_id": sid, "ad_variant_id": None, "reason": "scope_cap_zero"})
            # Still compute metrics for decision_metrics_json visibility
            scope_metrics = compute_scope_ad_metrics(
                request,
                sid,
                value_overrides_by_ad=value_overrides_by_ad,
                min_outcomes_support=min_outcomes_support,
                min_secondary_denom=min_secondary_denom,
                dataset_dir=dataset_dir,
            )
            all_metrics.extend(scope_metrics)
            continue

        limits = get_ad_limits(sid, as_of, dataset_dir=dataset_dir)
        limits_by_ad = {lim["ad_id"]: lim for lim in limits}

        scope_metrics = compute_scope_ad_metrics(
            request,
            sid,
            value_overrides_by_ad=value_overrides_by_ad,
            min_outcomes_support=min_outcomes_support,
            min_secondary_denom=min_secondary_denom,
            dataset_dir=dataset_dir,
        )
        all_metrics.extend(scope_metrics)

        for m in scope_metrics:
            ad_id = m["ad_variant_id"]
            ad_info = ad_map.get(ad_id)
            if ad_info is None or ad_info["ad_source"] != "campaign":
                exclusions.append({"scope_id": sid, "ad_variant_id": ad_id, "reason": "peer_or_foreign_ad"})
                continue

            if m["primary"]["status"] != "confirmed":
                exclusions.append({
                    "scope_id": sid,
                    "ad_variant_id": ad_id,
                    "reason": f"primary_{m['primary']['status']}",
                })
                continue

            if m["secondary"]["status"] != "confirmed":
                exclusions.append({
                    "scope_id": sid,
                    "ad_variant_id": ad_id,
                    "reason": f"secondary_{m['secondary']['status']}",
                })
                continue

            if m["secondary"]["meets_limit"] is not True:
                exclusions.append({
                    "scope_id": sid,
                    "ad_variant_id": ad_id,
                    "reason": "secondary_limit_failed",
                })
                continue

            if not m["has_sufficient_sample"]:
                exclusions.append({
                    "scope_id": sid,
                    "ad_variant_id": ad_id,
                    "reason": "insufficient_sample",
                })
                continue

            # Resolve ad-level spend cap and remaining_capacity
            lim = limits_by_ad.get(ad_id)
            ad_cap: Decimal | None = None
            limit_id: str | None = None
            indivisible_usd: Decimal | None = None
            if lim is not None:
                limit_id = lim["limit_id"]
                if lim.get("max_spend_usd") is not None:
                    ad_cap = round_usd(to_decimal(lim["max_spend_usd"]))
                    reason_l = (lim.get("reason") or "").lower()
                    if "indivisible" in reason_l or "no partial" in reason_l:
                        indivisible_usd = ad_cap
                if lim.get("remaining_capacity") is not None:
                    rem_cap = int(lim["remaining_capacity"])
                    if rem_cap <= 0:
                        ad_cap = Decimal("0.00")
                    elif m["cost_per_outcome_usd"] is not None and m["cost_per_outcome_usd"] > Decimal("0"):
                        cap_from_units = round_usd(Decimal(rem_cap) * m["cost_per_outcome_usd"])
                        ad_cap = cap_from_units if ad_cap is None else min(ad_cap, cap_from_units)

            if ad_cap is not None and ad_cap <= Decimal("0"):
                exclusions.append({
                    "scope_id": sid,
                    "ad_variant_id": ad_id,
                    "reason": "ad_limit_zero",
                    "limit_id": limit_id,
                })
                continue

            candidates.append({
                **m,
                "scope_cap_usd": scope_cap,
                "ad_cap_usd": ad_cap,
                "indivisible_block_usd": indivisible_usd,
                "limit_id": limit_id,
            })

    return {
        "candidates": candidates,
        "exclusions": exclusions,
        "all_metrics": all_metrics,
        "scopes": all_scopes,
    }
