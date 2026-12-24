"""Unit tests for the LLM layer (validation, quote-span checks, feasibility, missing API key)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from code.llm.client import LLMClient, MissingAPIKeyError
from code.llm.extract_constraints import constraints_to_engine_args, validate_constraints_payload
from code.llm.rationale import validate_rationale_numbers
from code.llm.recommend import compute_test_feasibility
from code.main import main as cli_main, process_case
from code.tools.marketing_tools import get_eligible_scopes, get_request


class TestLLMLayer(unittest.TestCase):
    def test_missing_api_key_fails_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = LLMClient(api_key="", cache_dir=Path(tmp) / "c", usage_log_path=Path(tmp) / "u.jsonl")
            with self.assertRaises(MissingAPIKeyError):
                client.require_api_key()

    def test_constraint_quote_span_validation(self) -> None:
        src = "The signed contribution terms are $22 per qualifying unit for ad_09. Require at least 9 confirmed outcomes."
        valid_payload = {
            "outcome_value_overrides": [
                {"ad_id": "ad_09", "value_usd": 22.0, "effective_on": None, "quote": "$22 per qualifying unit for ad_09"}
            ],
            "min_confirmed_outcomes": {"value": 9, "quote": "at least 9 confirmed outcomes"},
            "indivisible_blocks": [],
            "excluded_markets": [],
            "test_pricing": None,
            "test_deadline": None,
            "creative_request": None,
            "ab_test_request": None,
        }
        validate_constraints_payload(valid_payload, src)

        bad_payload = dict(valid_payload)
        bad_payload["min_confirmed_outcomes"] = {"value": 9, "quote": "fabricated quote not in text"}
        with self.assertRaises(ValueError):
            validate_constraints_payload(bad_payload, src)

    def test_rationale_number_grounding(self) -> None:
        req = get_request("case_01")
        plan = {
            "allocations_json": [{"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_110"}, "allocation_usd": 55}],
            "unallocated_budget_usd": 125,
            "decision_metrics_json": [{"primary": {"value": 9.0}, "secondary": {"value": 4.0, "limit": 10}}],
            "comparisons_json": [],
            "evidence_refs_json": [],
        }
        validate_rationale_numbers("Fund ad_12 at $55 with $9 cost per outcome and 4% uninstall rate under 10%.", req, plan)
        with self.assertRaises(ValueError):
            validate_rationale_numbers("Fund ad_12 at $999.", req, plan)

    def test_compute_test_feasibility(self) -> None:
        constraints = {
            "test_pricing": {"per_arm_usd": 35, "one_time_fee_usd": 10, "num_arms": 2, "quote": "x"},
            "test_deadline": {"deadline_date": "2026-06-10", "delivery_days": 2, "reporting_days": 3, "quote": "y"},
        }
        feas = compute_test_feasibility(constraints, unallocated_budget_usd=85, as_of="2026-06-05")
        self.assertEqual(feas["estimated_cost_usd"], 80)
        self.assertEqual(feas["available_for_test_usd"], 85)
        self.assertTrue(feas["fits_budget"])
        self.assertTrue(feas["fits_deadline"])

    def test_constraints_enable_net_value_case_36(self) -> None:
        req = get_request("case_36")
        scopes = get_eligible_scopes("case_36")
        constraints = {
            "outcome_value_overrides": [
                {"ad_id": "ad_09", "value_usd": 22.0, "effective_on": "2026-12-15", "quote": "x"},
                {"ad_id": "ad_11", "value_usd": 25.0, "effective_on": "2026-12-15", "quote": "y"},
            ],
            "min_confirmed_outcomes": None,
            "indivisible_blocks": [],
            "excluded_markets": [],
            "test_pricing": None,
            "test_deadline": None,
            "creative_request": None,
            "ab_test_request": None,
        }
        args = constraints_to_engine_args(constraints, req["as_of"], scopes)
        self.assertIsNotNone(args["value_overrides_by_ad"])
        self.assertEqual(float(args["value_overrides_by_ad"]["ad_09"]), 22.0)

    def test_process_case_with_mocked_llm(self) -> None:
        req = get_request("case_01")
        mock_client = MagicMock(spec=LLMClient)
        mock_client.complete_json.side_effect = [
            {
                "outcome_value_overrides": [],
                "min_confirmed_outcomes": None,
                "indivisible_blocks": [],
                "excluded_markets": [],
                "test_pricing": None,
                "test_deadline": None,
                "creative_request": None,
                "ab_test_request": {"needs_ab_proposal": True, "quote": "propose a single opening-shot test"},
            },
            {
                "creative_recommendations": [],
                "proposed_tests": [
                    {
                        "arms": ["current opening", "order ahead shown first"],
                        "varied": ["opening scene"],
                        "held_fixed": ["Seattle audience", "copy", "CTA", "offer", "placement"],
                        "decision_rule": "Switch if CPO improves and uninstalls stay <= 10%.",
                    }
                ],
            },
        ]
        mock_client.complete_text.return_value = "Fund ad_12 ($55) in Boston and ad_13 ($110) in Seattle, leaving $15 unallocated."
        mock_vision = MagicMock(spec=LLMClient)
        mock_vision.complete_json.return_value = {
            "what_is_shown": "Phone showing order ahead",
            "text_overlay": "Order ahead in the app",
            "cta_placement": "00:03-00:04",
            "pacing": "CTA appears at 3s",
            "notable_issues": "Opening 3s delays product demo",
        }
        out = process_case(req, mock_client, mock_vision)
        self.assertEqual(out["case_id"], "case_01")
        self.assertEqual(out["unallocated_budget_usd"], 15)


if __name__ == "__main__":
    unittest.main()
