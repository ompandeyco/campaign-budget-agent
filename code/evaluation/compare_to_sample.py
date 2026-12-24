"""Evaluate deterministic engine against the 37 sample plans and 500 scored requests."""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path

from code.engine.plan import build_draft_plan
from code.tools.marketing_tools import get_request
from code.validator import validate_plan

DATASET_DIR = Path(__file__).resolve().parents[2] / "dataset"


def _alloc_map(allocs: list[dict]) -> dict[tuple[str, str], float]:
    return {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in allocs}


def run_sample_comparison() -> None:
    with open(DATASET_DIR / "sample_marketing_requests.csv", encoding="utf-8", newline="") as f:
        sample_reqs = list(csv.DictReader(f))
    with open(DATASET_DIR / "sample_output.csv", encoding="utf-8", newline="") as f:
        sample_outs = {r["case_id"]: r for r in csv.DictReader(f)}

    valid_count = 0
    exact_pair_match = 0
    exact_amount_match = 0
    unalloc_match = 0
    ref_overlaps: list[float] = []
    disagreements: list[dict] = []

    print(f"{'case_id':<8} | {'obj':<22} | {'valid':<5} | {'pairs':<5} | {'amts':<5} | {'unalloc_diff':<12} | {'ref_ovlp'}")
    print("-" * 82)

    for row in sample_reqs:
        cid = row["case_id"]
        req = get_request(cid, csv_path=DATASET_DIR / "sample_marketing_requests.csv")
        plan = build_draft_plan(req)
        val = validate_plan(
            req,
            plan["allocations_json"],
            plan["unallocated_budget_usd"],
            decision_metrics=plan["decision_metrics_json"],
        )
        if val.valid:
            valid_count += 1

        exp = sample_outs[cid]
        got_map = _alloc_map(plan["allocations_json"])
        exp_map = _alloc_map(json.loads(exp["allocations_json"]))

        pairs_ok = set(got_map.keys()) == set(exp_map.keys())
        amts_ok = got_map == exp_map
        got_unalloc = float(plan["unallocated_budget_usd"])
        exp_unalloc = float(exp["unallocated_budget_usd"])
        unalloc_diff = round(got_unalloc - exp_unalloc, 2)

        if pairs_ok:
            exact_pair_match += 1
        if amts_ok:
            exact_amount_match += 1
        if abs(unalloc_diff) < 1e-4:
            unalloc_match += 1

        got_refs = {r["source_id"] for r in plan["evidence_refs_json"]}
        exp_refs = {r["source_id"] for r in json.loads(exp["evidence_refs_json"])}
        ovlp = len(got_refs & exp_refs) / len(exp_refs) if exp_refs else 1.0
        ref_overlaps.append(ovlp)

        print(
            f"{cid:<8} | {req['objective']:<22} | {str(val.valid):<5} | {str(pairs_ok):<5} | "
            f"{str(amts_ok):<5} | {unalloc_diff:<12} | {ovlp:.2f}"
        )

        if not amts_ok or not val.valid:
            disagreements.append({
                "case_id": cid,
                "objective": req["objective"],
                "got": got_map,
                "expected": exp_map,
                "got_unalloc": got_unalloc,
                "expected_unalloc": exp_unalloc,
                "question": req["question"],
                "val_errors": val.errors,
            })

    avg_ovlp = sum(ref_overlaps) / len(ref_overlaps)
    print("\n=== SAMPLE SUMMARY (37 cases) ===")
    print(f"Validator pass:       {valid_count}/37")
    print(f"Exact (ad,scope) set: {exact_pair_match}/37")
    print(f"Exact amounts:        {exact_amount_match}/37")
    print(f"Exact unallocated:    {unalloc_match}/37")
    print(f"Avg evidence overlap: {avg_ovlp:.2%}")

    print(f"\n=== DISAGREEMENTS ({len(disagreements)}) ===")
    for d in disagreements:
        print(f"- {d['case_id']} ({d['objective']}): got={d['got']} (unalloc={d['got_unalloc']}) vs exp={d['expected']} (unalloc={d['expected_unalloc']})")
        if d["val_errors"]:
            print(f"    val_errors: {d['val_errors']}")
        print(f"    question: {d['question'][:220]}...")


def run_scored_check() -> None:
    with open(DATASET_DIR / "marketing_requests.csv", encoding="utf-8", newline="") as f:
        scored_reqs = list(csv.DictReader(f))

    valid_count = 0
    crashes: list[tuple[str, str]] = []
    unalloc_buckets: Counter[str] = Counter()
    zero_alloc_cases: list[str] = []
    missing_primary_net_value: list[str] = []

    for row in scored_reqs:
        cid = row["case_id"]
        try:
            req = get_request(cid, csv_path=DATASET_DIR / "marketing_requests.csv")
            plan = build_draft_plan(req)
            val = validate_plan(
                req,
                plan["allocations_json"],
                plan["unallocated_budget_usd"],
                decision_metrics=plan["decision_metrics_json"],
            )
            if val.valid:
                valid_count += 1
            else:
                crashes.append((cid, f"validation failed: {val.errors}"))

            unalloc = float(plan["unallocated_budget_usd"])
            budget = float(req["budget_usd"])
            if unalloc == 0:
                unalloc_buckets["0% (fully allocated)"] += 1
            elif unalloc == budget:
                unalloc_buckets["100% (nothing allocated)"] += 1
                zero_alloc_cases.append(cid)
                if req["objective"] == "net_value" and req["outcome_value_usd"] is None:
                    missing_primary_net_value.append(cid)
            else:
                unalloc_buckets["partial (0 < unalloc < budget)"] += 1
        except Exception as exc:
            crashes.append((cid, repr(exc)))

    print("\n=== SCORED RUN SUMMARY (500 cases, deterministic only) ===")
    print(f"Validator pass: {valid_count}/500")
    print(f"Crashes/validation errors: {len(crashes)}")
    for cid, err in crashes[:10]:
        print(f"  {cid}: {err}")
    print("Unallocated distribution:", dict(unalloc_buckets))
    print(f"100% unallocated count: {len(zero_alloc_cases)} (of which net_value missing outcome_value_usd: {len(missing_primary_net_value)})")


if __name__ == "__main__":
    run_sample_comparison()
    run_scored_check()
