"""Deterministic tools for querying requests, briefs, scopes, performance, and creatives."""

from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from code.data.db import get_dataset_dir, is_settled_by, query_all, query_one


def _parse_optional_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def get_request(
    case_id: str,
    csv_path: Path | str | None = None,
    dataset_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Load a single marketing request by case_id with typed numeric fields."""
    base = get_dataset_dir(dataset_dir)
    candidates = [Path(csv_path)] if csv_path else [
        base / "marketing_requests.csv",
        base / "sample_marketing_requests.csv",
    ]
    for path in candidates:
        if not path.exists():
            continue
        with open(path, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row["case_id"] == case_id:
                    return {
                        "case_id": row["case_id"],
                        "campaign_id": row["campaign_id"],
                        "question": row["question"],
                        "as_of": row["as_of"],
                        "decision_deadline": row["decision_deadline"],
                        "budget_usd": float(row["budget_usd"]),
                        "objective": row["objective"],
                        "success_event": row["success_event"],
                        "outcome_value_usd": _parse_optional_float(row.get("outcome_value_usd")),
                        "incentive_cost_usd": _parse_optional_float(row.get("incentive_cost_usd")),
                        "secondary_metric": row["secondary_metric"],
                        "secondary_operator": row["secondary_operator"],
                        "secondary_limit_pct": float(row["secondary_limit_pct"]),
                        "source_csv": path.name,
                    }
    raise KeyError(f"Request case_id={case_id!r} not found in {[str(p) for p in candidates]}")


@lru_cache(maxsize=64)
def _load_brief_index(briefs_dir_str: str) -> dict[str, dict[str, Any]]:
    briefs_dir = Path(briefs_dir_str)
    index: dict[str, dict[str, Any]] = {}
    for md_path in sorted(briefs_dir.glob("*.md")):
        text = md_path.read_text(encoding="utf-8")
        m = re.search(r"\*\*Campaign ID\*\*\s+`([^`]+)`", text)
        if m:
            cid = m.group(1).strip()
            title_line = text.splitlines()[0].lstrip("# ").strip() if text else md_path.stem
            index[cid] = {
                "campaign_id": cid,
                "title": title_line,
                "file_name": md_path.name,
                "content": text,
            }
    return index


def get_brief(campaign_id: str, dataset_dir: Path | str | None = None) -> dict[str, Any]:
    """Retrieve the campaign brief markdown for a given campaign_id."""
    briefs_dir = get_dataset_dir(dataset_dir) / "campaign_briefs"
    index = _load_brief_index(str(briefs_dir.resolve()))
    if campaign_id not in index:
        raise KeyError(f"Campaign brief for campaign_id={campaign_id!r} not found")
    return dict(index[campaign_id])


def get_eligible_scopes(
    case_id: str,
    include_ineligible: bool = False,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return case scopes for case_id, filtered to eligible == 1 by default."""
    if include_ineligible:
        sql = "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id"
    else:
        sql = "SELECT * FROM case_scopes WHERE case_id = ? AND eligible = 1 ORDER BY scope_id"
    return query_all("case_scopes.sqlite", sql, (case_id,), dataset_dir=dataset_dir)


def get_ad_limits(
    scope_id: str,
    as_of: str,
    ad_id: str | None = None,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return active ad_limits for scope_id as of as_of, resolving superseded quotes."""
    params: list[Any] = [scope_id, as_of, as_of]
    ad_filter = ""
    if ad_id is not None:
        ad_filter = " AND ad_id = ?"
        params.append(ad_id)

    sql = f"""
        SELECT * FROM ad_limits
        WHERE scope_id = ?
          AND reported_on <= ?
          AND (effective_on IS NULL OR effective_on <= ?)
          {ad_filter}
        ORDER BY effective_on DESC, reported_on DESC, limit_id DESC
    """
    rows = query_all("ad_limits.sqlite", sql, params, dataset_dir=dataset_dir)
    # Keep the latest effective/reported limit per (scope_id, ad_id)
    latest_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["scope_id"], row["ad_id"])
        if key not in latest_by_key:
            latest_by_key[key] = row
    return list(latest_by_key.values())


def get_delivery_and_outcomes(
    scope_id: str,
    as_of: str,
    success_event: str | None = None,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return deliveries in scope_id with delivery_date <= as_of and outcome reports <= as_of."""
    deliveries = query_all(
        "delivery_report.sqlite",
        "SELECT * FROM delivery_report WHERE scope_id = ? AND delivery_date <= ? ORDER BY delivery_date, delivery_id",
        (scope_id, as_of),
        dataset_dir=dataset_dir,
    )
    if not deliveries:
        return []

    delivery_ids = [d["delivery_id"] for d in deliveries]
    placeholders = ",".join("?" for _ in delivery_ids)
    outcome_rows = query_all(
        "outcome_reports.sqlite",
        f"""
        SELECT * FROM outcome_reports
        WHERE delivery_id IN ({placeholders})
          AND reported_on <= ?
        ORDER BY reported_on, report_id
        """,
        (*delivery_ids, as_of),
        dataset_dir=dataset_dir,
    )

    by_delivery: dict[str, list[dict[str, Any]]] = {did: [] for did in delivery_ids}
    for o in outcome_rows:
        by_delivery[o["delivery_id"]].append(o)

    results: list[dict[str, Any]] = []
    for d in deliveries:
        reports = by_delivery[d["delivery_id"]]
        matching_outcomes = [
            r for r in reports
            if r["stage"] == "outcome" and (success_event is None or r["event"] == success_event)
        ]
        qualifying_count: int | None = None
        outcome_status = "unavailable"
        outcome_report_ids: list[str] = []

        if matching_outcomes:
            # Prefer settled reports; if any matching report is unsettled at as_of, mark pending
            outcome_report_ids = [r["report_id"] for r in matching_outcomes]
            if all(is_settled_by(r.get("settles_on"), as_of) and r["count"] is not None for r in matching_outcomes):
                qualifying_count = sum(int(r["count"]) for r in matching_outcomes)
                outcome_status = "confirmed"
            else:
                outcome_status = "pending"

        results.append({
            **d,
            "qualifying_outcomes": qualifying_count,
            "outcome_status": outcome_status,
            "outcome_report_ids": outcome_report_ids,
            "all_reports": reports,
        })
    return results


def get_secondary_metric(
    delivery_id: str,
    metric: str,
    as_of: str,
    operator: str = "<=",
    limit_pct: float | None = None,
    dataset_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Retrieve secondary metric for a delivery_id as of as_of, handling pending/unavailable."""
    row = query_one(
        "secondary_reports.sqlite",
        """
        SELECT * FROM secondary_reports
        WHERE delivery_id = ? AND metric = ? AND reported_on <= ?
        ORDER BY reported_on DESC, report_id DESC
        LIMIT 1
        """,
        (delivery_id, metric, as_of),
        dataset_dir=dataset_dir,
    )
    if row is None:
        return {
            "report_id": None,
            "delivery_id": delivery_id,
            "metric": metric,
            "numerator": None,
            "denominator": None,
            "value_pct": None,
            "status": "unavailable",
            "operator": operator,
            "limit_pct": limit_pct,
            "meets_limit": None,
            "settles_on": None,
        }

    num = row["numerator"]
    den = row["denominator"]
    settles_on = row.get("settles_on")

    if num is None or den is None or not is_settled_by(settles_on, as_of):
        return {
            "report_id": row["report_id"],
            "delivery_id": delivery_id,
            "metric": metric,
            "numerator": num,
            "denominator": den,
            "value_pct": None,
            "status": "pending",
            "operator": operator,
            "limit_pct": limit_pct,
            "meets_limit": None,
            "settles_on": settles_on,
            "window_days": row.get("window_days"),
        }

    if den == 0:
        return {
            "report_id": row["report_id"],
            "delivery_id": delivery_id,
            "metric": metric,
            "numerator": num,
            "denominator": den,
            "value_pct": None,
            "status": "unavailable",
            "operator": operator,
            "limit_pct": limit_pct,
            "meets_limit": None,
            "settles_on": settles_on,
            "window_days": row.get("window_days"),
        }

    value_pct = round((float(num) / float(den)) * 100.0, 2)
    meets_limit: bool | None = None
    if limit_pct is not None:
        if operator == "<=":
            meets_limit = value_pct <= limit_pct
        elif operator == ">=":
            meets_limit = value_pct >= limit_pct
        else:
            raise ValueError(f"Unsupported secondary operator: {operator!r}")

    return {
        "report_id": row["report_id"],
        "delivery_id": delivery_id,
        "metric": metric,
        "numerator": int(num),
        "denominator": int(den),
        "value_pct": value_pct,
        "status": "confirmed",
        "operator": operator,
        "limit_pct": limit_pct,
        "meets_limit": meets_limit,
        "settles_on": settles_on,
        "window_days": row.get("window_days"),
    }


def get_ab_comparisons(
    scope_ids: list[str],
    as_of: str,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return completed A/B comparisons for deliveries in scope_ids reported by as_of."""
    if not scope_ids:
        return []
    placeholders = ",".join("?" for _ in scope_ids)
    deliveries = query_all(
        "delivery_report.sqlite",
        f"""
        SELECT delivery_id, scope_id, ad_id, delivery_date, spend_usd, impressions, clicks
        FROM delivery_report
        WHERE scope_id IN ({placeholders}) AND delivery_date <= ?
        """,
        (*scope_ids, as_of),
        dataset_dir=dataset_dir,
    )
    if not deliveries:
        return []

    delivery_map = {d["delivery_id"]: d for d in deliveries}
    d_placeholders = ",".join("?" for _ in delivery_map)
    ab_rows = query_all(
        "ab_tests.sqlite",
        f"""
        SELECT * FROM ab_tests
        WHERE delivery_id IN ({d_placeholders}) AND reported_on <= ?
        ORDER BY comparison_id, arm_id, delivery_id
        """,
        (*delivery_map.keys(), as_of),
        dataset_dir=dataset_dir,
    )

    grouped: dict[str, dict[str, Any]] = {}
    for row in ab_rows:
        cid = row["comparison_id"]
        if cid not in grouped:
            grouped[cid] = {
                "comparison_id": cid,
                "reported_on": row["reported_on"],
                "arms": [],
            }
        grouped[cid]["arms"].append({
            "arm_id": row["arm_id"],
            "delivery_id": row["delivery_id"],
            "assignment_method": row["assignment_method"],
            "changed_element": row["changed_element"],
            "held_fixed": row["held_fixed"],
            "delivery": delivery_map[row["delivery_id"]],
        })
    return list(grouped.values())


def _ms_to_ts(ms: int) -> str:
    total_sec = ms // 1000
    mins, secs = divmod(total_sec, 60)
    return f"{mins:02d}:{secs:02d}"


def get_video_segments(
    delivery_id: str,
    as_of: str,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return video segment metrics for delivery_id reported by as_of."""
    rows = query_all(
        "video_segment_metrics.sqlite",
        """
        SELECT * FROM video_segment_metrics
        WHERE delivery_id = ? AND reported_on <= ?
        ORDER BY segment_start_ms, segment_report_id
        """,
        (delivery_id, as_of),
        dataset_dir=dataset_dir,
    )
    for r in rows:
        r["timestamp_range"] = f"{_ms_to_ts(r['segment_start_ms'])}–{_ms_to_ts(r['segment_end_ms'])}"
    return rows


def get_ad_creative(
    ad_id: str | None = None,
    campaign_id: str | None = None,
    dataset_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Retrieve creative metadata (copy, CTA, media_path, ad_source) from ads.sqlite."""
    if ad_id is not None:
        return query_all("ads.sqlite", "SELECT * FROM ads WHERE ad_id = ?", (ad_id,), dataset_dir=dataset_dir)
    if campaign_id is not None:
        return query_all(
            "ads.sqlite",
            "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id",
            (campaign_id,),
            dataset_dir=dataset_dir,
        )
    raise ValueError("Must provide either ad_id or campaign_id")
