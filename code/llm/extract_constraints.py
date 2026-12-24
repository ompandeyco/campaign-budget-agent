"""Structured constraint extraction from question, brief, and ad_limits notes."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from code.llm.client import LLMClient

CONSTRAINT_SCHEMA_DOC = """
Return a JSON object with these exact keys:
{
  "outcome_value_overrides": [
    {"ad_id": "ad_09", "value_usd": 22.0, "effective_on": "2026-12-15", "quote": "exact substring from source"}
  ],
  "min_confirmed_outcomes": {"value": 9, "quote": "exact substring from source"} or null,
  "indivisible_blocks": [
    {"ad_id": "ad_28", "market_or_scope": "Dallas-Fort Worth", "block_cost_usd": 131.0, "quote": "exact substring from source"}
  ],
  "excluded_markets": [
    {"market_or_scope": "Boston", "quote": "exact substring from source"}
  ],
  "test_pricing": {
    "per_arm_usd": 40.0,
    "one_time_fee_usd": 15.0,
    "num_arms": 2,
    "quote": "exact substring from source"
  } or null,
  "test_deadline": {
    "deadline_date": "2026-06-15",
    "delivery_days": 2,
    "reporting_days": 3,
    "quote": "exact substring from source"
  } or null,
  "creative_request": {
    "needs_creative_rec": true,
    "needs_new_brief": false,
    "asks_visual_audio": true,
    "quote": "exact substring from source"
  } or null,
  "ab_test_request": {
    "needs_ab_proposal": true,
    "quote": "exact substring from source"
  } or null
}
Every non-null item MUST include a "quote" copied verbatim from the provided source text.
If a category does not apply, use [] for lists or null for objects.
"""


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _verify_quote(quote: Any, source_norm: str, label: str) -> None:
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError(f"Missing verbatim quote for {label}")
    if _norm_ws(quote) not in source_norm:
        raise ValueError(f"Quote for {label} not found verbatim in source text: {quote!r}")


def validate_constraints_payload(payload: dict[str, Any], source_text: str) -> None:
    """Validate structure and verify every constraint has a verbatim quote in source_text."""
    required_keys = {
        "outcome_value_overrides",
        "min_confirmed_outcomes",
        "indivisible_blocks",
        "excluded_markets",
        "test_pricing",
        "test_deadline",
        "creative_request",
        "ab_test_request",
    }
    missing = required_keys - set(payload.keys())
    if missing:
        raise ValueError(f"Missing keys in constraints JSON: {sorted(missing)}")

    source_norm = _norm_ws(source_text)

    for idx, item in enumerate(payload["outcome_value_overrides"] or []):
        _verify_quote(item.get("quote"), source_norm, f"outcome_value_overrides[{idx}]")
        if not item.get("ad_id") or item.get("value_usd") is None:
            raise ValueError(f"outcome_value_overrides[{idx}] missing ad_id or value_usd")

    if payload["min_confirmed_outcomes"] is not None:
        mco = payload["min_confirmed_outcomes"]
        _verify_quote(mco.get("quote"), source_norm, "min_confirmed_outcomes")
        if not isinstance(mco.get("value"), int) or mco["value"] < 1:
            raise ValueError("min_confirmed_outcomes.value must be a positive integer")

    for idx, item in enumerate(payload["indivisible_blocks"] or []):
        _verify_quote(item.get("quote"), source_norm, f"indivisible_blocks[{idx}]")
        if item.get("block_cost_usd") is None:
            raise ValueError(f"indivisible_blocks[{idx}] missing block_cost_usd")

    for idx, item in enumerate(payload["excluded_markets"] or []):
        _verify_quote(item.get("quote"), source_norm, f"excluded_markets[{idx}]")
        if not item.get("market_or_scope"):
            raise ValueError(f"excluded_markets[{idx}] missing market_or_scope")

    for obj_key in ("test_pricing", "test_deadline", "creative_request", "ab_test_request"):
        if payload[obj_key] is not None:
            _verify_quote(payload[obj_key].get("quote"), source_norm, obj_key)


def extract_constraints(
    client: LLMClient,
    request: dict[str, Any],
    brief: dict[str, Any],
    ad_limits: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract and quote-verify structured constraints from question, brief, and ad_limits."""
    limit_notes = "\n".join(
        f"- {lim['limit_id']} ({lim['scope_id']}, {lim['ad_id']}): {lim.get('reason', '')}"
        for lim in ad_limits
        if lim.get("reason")
    )
    source_text = (
        f"REQUEST QUESTION (as_of={request['as_of']}, decision_deadline={request['decision_deadline']}):\n"
        f"{request['question']}\n\n"
        f"CAMPAIGN BRIEF:\n{brief['content']}\n\n"
        f"AD LIMIT NOTES:\n{limit_notes}"
    )

    messages = [
        {
            "role": "system",
            "content": (
                "You extract structured constraints from marketing requests. "
                "Output strict JSON only. Never invent numbers or quotes.\n" + CONSTRAINT_SCHEMA_DOC
            ),
        },
        {"role": "user", "content": source_text},
    ]

    return client.complete_json(
        messages=messages,
        stage="extract_constraints",
        case_id=request["case_id"],
        validator=lambda p: validate_constraints_payload(p, source_text),
    )


def constraints_to_engine_args(
    constraints: dict[str, Any],
    as_of: str,
    scopes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Convert validated constraints into deterministic arguments for candidates/optimizer."""
    value_overrides: dict[str, Decimal] = {}
    for ov in constraints.get("outcome_value_overrides") or []:
        eff = ov.get("effective_on")
        if eff and eff > as_of:
            continue
        value_overrides[ov["ad_id"]] = Decimal(str(ov["value_usd"]))

    min_outcomes = 1
    if constraints.get("min_confirmed_outcomes") is not None:
        min_outcomes = max(1, int(constraints["min_confirmed_outcomes"]["value"]))

    excluded_scope_ids: set[str] = set()
    for ex in constraints.get("excluded_markets") or []:
        needle = ex["market_or_scope"].lower().strip()
        for s in scopes:
            if (
                s["scope_id"].lower() == needle
                or (s.get("region") and needle in s["region"].lower())
                or (s.get("country") and s["country"].lower() == needle)
            ):
                excluded_scope_ids.add(s["scope_id"])

    indivisible_blocks: dict[tuple[str, str], Decimal] = {}
    for blk in constraints.get("indivisible_blocks") or []:
        ad_id = blk.get("ad_id")
        mkt = (blk.get("market_or_scope") or "").lower().strip()
        cost = Decimal(str(blk["block_cost_usd"]))
        for s in scopes:
            if not mkt or s["scope_id"].lower() == mkt or (s.get("region") and mkt in s["region"].lower()):
                if ad_id:
                    indivisible_blocks[(ad_id, s["scope_id"])] = cost

    return {
        "value_overrides_by_ad": value_overrides or None,
        "min_outcomes_support": min_outcomes,
        "excluded_scope_ids": excluded_scope_ids or None,
        "indivisible_blocks": indivisible_blocks or None,
    }
