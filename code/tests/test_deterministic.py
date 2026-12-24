"""Unit tests for leakage-safe tools and plan validator using real dataset rows."""

from __future__ import annotations

import csv
import json
import unittest
from pathlib import Path

from code.tools.marketing_tools import (
    get_ab_comparisons,
    get_ad_creative,
    get_ad_limits,
    get_brief,
    get_delivery_and_outcomes,
    get_eligible_scopes,
    get_request,
    get_secondary_metric,
    get_video_segments,
)
from code.validator import validate_plan

DATASET_DIR = Path(__file__).resolve().parents[2] / "dataset"


def _load_sample_output(case_id: str) -> dict:
    with open(DATASET_DIR / "sample_output.csv", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row["case_id"] == case_id:
                return row
    raise KeyError(case_id)


class TestLeakageFiltering(unittest.TestCase):
    def test_case_01_pending_vs_confirmed_by_as_of(self) -> None:
        # In case_01 (as_of=2026-06-05), delivery_04 (ad_12 in scope_29) has a pending secondary report
        req = get_request("case_01")
        deliveries = get_delivery_and_outcomes("scope_29", req["as_of"], req["success_event"])
        d04 = next(d for d in deliveries if d["delivery_id"] == "delivery_04")
        self.assertEqual(d04["outcome_status"], "confirmed")

        sec_at_cutoff = get_secondary_metric(
            "delivery_04", req["secondary_metric"], req["as_of"], req["secondary_operator"], req["secondary_limit_pct"]
        )
        self.assertEqual(sec_at_cutoff["status"], "pending")
        self.assertIsNone(sec_at_cutoff["meets_limit"])

        # Before delivery_04's delivery_date (2026-05-31), it must not appear at all
        deliveries_early = get_delivery_and_outcomes("scope_29", "2026-05-30", req["success_event"])
        self.assertFalse(any(d["delivery_id"] == "delivery_04" for d in deliveries_early))

    def test_ab_comparisons_respect_as_of(self) -> None:
        # ab-test_01 was reported on 2026-06-03
        comps_before = get_ab_comparisons(["scope_110"], "2026-06-02")
        self.assertEqual(comps_before, [])
        comps_after = get_ab_comparisons(["scope_110"], "2026-06-05")
        self.assertEqual(len(comps_after), 1)
        self.assertEqual(comps_after[0]["comparison_id"], "ab-test_01")

    def test_video_segments_respect_as_of(self) -> None:
        # delivery_03 video segments reported on 2026-05-28
        self.assertEqual(get_video_segments("delivery_03", "2026-05-27"), [])
        segs = get_video_segments("delivery_03", "2026-05-28")
        self.assertGreaterEqual(len(segs), 2)
        self.assertEqual(segs[1]["timestamp_range"], "00:03–00:04")

    def test_ad_limits_superseded_quote(self) -> None:
        # case_63 scope_345 has two quotes for ad_28 (one provisional $137, one signed $131)
        req = get_request("case_63")
        limits = get_ad_limits("scope_345", req["as_of"], ad_id="ad_28")
        self.assertEqual(len(limits), 1)
        self.assertEqual(limits[0]["max_spend_usd"], 131.0)


class TestValidator(unittest.TestCase):
    def test_sample_outputs_pass_validation(self) -> None:
        for cid in ("case_01", "case_02", "case_03"):
            req = get_request(cid)
            out = _load_sample_output(cid)
            allocs = json.loads(out["allocations_json"])
            unalloc = float(out["unallocated_budget_usd"])
            dmetrics = json.loads(out["decision_metrics_json"])
            res = validate_plan(req, allocs, unalloc, decision_metrics=dmetrics)
            self.assertTrue(res.valid, f"{cid} failed validation: {res.errors}")

    def test_rejects_budget_mismatch(self) -> None:
        req = get_request("case_01")
        allocs = [{"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55}]
        res = validate_plan(req, allocs, unallocated_budget_usd=100)  # 55 + 100 != 180
        self.assertFalse(res.valid)
        self.assertTrue(any("Budget mismatch" in e for e in res.errors))

    def test_rejects_ad_limit_exceeded(self) -> None:
        req = get_request("case_01")
        # ad_12 in scope_110 is capped at $55 by ad-limit_01
        allocs = [{"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 70}]
        res = validate_plan(req, allocs, unallocated_budget_usd=110)
        self.assertFalse(res.valid)
        self.assertTrue(any("ad_limit" in e for e in res.errors))

    def test_rejects_secondary_limit_failure(self) -> None:
        req = get_request("case_01")
        # ad_13 in scope_110 has 12% uninstall rate > 10% limit
        allocs = [{"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 50}]
        res = validate_plan(req, allocs, unallocated_budget_usd=130)
        self.assertFalse(res.valid)
        self.assertTrue(any("fails secondary limit" in e for e in res.errors))

    def test_rejects_pending_secondary_metric(self) -> None:
        req = get_request("case_01")
        # ad_12 in scope_29 has pending secondary metric as of 2026-06-05
        allocs = [{"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_29"}, "allocation_usd": 50}]
        res = validate_plan(req, allocs, unallocated_budget_usd=130)
        self.assertFalse(res.valid)
        self.assertTrue(any("no confirmed secondary metric" in e for e in res.errors))

    def test_rejects_ineligible_scope(self) -> None:
        req = get_request("case_02")
        ineligible = [s for s in get_eligible_scopes("case_02", include_ineligible=True) if s["eligible"] != 1]
        self.assertTrue(ineligible)
        bad_scope = ineligible[0]["scope_id"]
        allocs = [{"ad_variant_id": "ad_04", "scope": {"scope_id": bad_scope}, "allocation_usd": 50}]
        res = validate_plan(req, allocs, unallocated_budget_usd=req["budget_usd"] - 50)
        self.assertFalse(res.valid)
        self.assertTrue(any("not eligible" in e for e in res.errors))

    def test_rejects_peer_ad(self) -> None:
        req = get_request("case_01")
        peer_ads = [a for a in get_ad_creative(campaign_id=req["campaign_id"]) if a["ad_source"] == "peer"]
        if peer_ads:
            allocs = [{"ad_variant_id": peer_ads[0]["ad_id"], "scope": {"scope_id": "scope_29"}, "allocation_usd": 10}]
            res = validate_plan(req, allocs, unallocated_budget_usd=req["budget_usd"] - 10)
            self.assertFalse(res.valid)
            self.assertTrue(any("peer ads cannot be funded" in e for e in res.errors))

    def test_brief_lookup(self) -> None:
        brief = get_brief("campaign_03")
        self.assertIn("Starbucks", brief["title"])


if __name__ == "__main__":
    unittest.main()
