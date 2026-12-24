"""Unit tests for the deterministic decision engine."""

from __future__ import annotations

import unittest
from decimal import Decimal

from code.engine.metrics import compute_scope_ad_metrics, wilson_ci_pct
from code.engine.optimizer import optimize_allocation
from code.engine.plan import build_draft_plan
from code.tools.marketing_tools import get_request
from code.validator import validate_plan


class TestDecisionEngine(unittest.TestCase):
    def test_wilson_ci_bounds(self) -> None:
        low, high = wilson_ci_pct(1, 25)
        self.assertGreaterEqual(low, 0.0)
        self.assertLessEqual(high, 100.0)
        self.assertLess(low, 4.0)
        self.assertGreater(high, 4.0)

    def test_decimal_budget_reconciliation(self) -> None:
        req = {"case_id": "t1", "budget_usd": "100.00", "objective": "cost_per_outcome"}
        cands = [
            {
                "ad_variant_id": "ad_a",
                "scope_id": "s1",
                "spend_usd": Decimal("50.00"),
                "qualifying_outcomes": 10,
                "cost_per_outcome_usd": Decimal("5.00"),
                "primary": {"value": 5.0},
                "scope_cap_usd": Decimal("33.33"),
                "ad_cap_usd": None,
            },
            {
                "ad_variant_id": "ad_b",
                "scope_id": "s2",
                "spend_usd": Decimal("50.00"),
                "qualifying_outcomes": 8,
                "cost_per_outcome_usd": Decimal("6.25"),
                "primary": {"value": 6.25},
                "scope_cap_usd": Decimal("40.00"),
                "ad_cap_usd": None,
            },
        ]
        res = optimize_allocation(req, cands)
        self.assertEqual(res["allocated_budget_usd"], Decimal("73.33"))
        self.assertEqual(res["unallocated_budget_usd"], Decimal("26.67"))
        self.assertEqual(res["allocated_budget_usd"] + res["unallocated_budget_usd"], Decimal("100.00"))

    def test_draft_plan_case_01_matches_sample_allocations(self) -> None:
        req = get_request("case_01")
        plan = build_draft_plan(req)
        val = validate_plan(
            req,
            plan["allocations_json"],
            plan["unallocated_budget_usd"],
            decision_metrics=plan["decision_metrics_json"],
        )
        self.assertTrue(val.valid, val.errors)
        pairs = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in plan["allocations_json"]}
        self.assertEqual(pairs, {("ad_12", "scope_110"): 55, ("ad_13", "scope_29"): 110})
        self.assertEqual(plan["unallocated_budget_usd"], 15)
        self.assertEqual(len(plan["comparisons_json"]), 1)
        self.assertEqual(plan["comparisons_json"][0]["comparison_id"], "ab-test_01")

    def test_net_value_metrics_when_outcome_value_missing(self) -> None:
        req = get_request("case_36")
        metrics = compute_scope_ad_metrics(req, "scope_328")
        # case_36 has empty outcome_value_usd (embedded in question), so primary.status should be unavailable
        self.assertTrue(any(m["primary"]["status"] == "unavailable" for m in metrics))


if __name__ == "__main__":
    unittest.main()
