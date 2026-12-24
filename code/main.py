"""Main entry point for running the hybrid marketing allocation agent."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code.engine.plan import build_draft_plan
from code.llm.client import LLMClient, MissingAPIKeyError, QuotaExhaustedError
from code.llm.creative import inspect_ad_creative, should_inspect_creative
from code.llm.extract_constraints import constraints_to_engine_args, extract_constraints
from code.llm.rationale import generate_rationale
from code.llm.recommend import generate_recommendations_and_tests
from code.tools.marketing_tools import (
    get_ad_creative,
    get_ad_limits,
    get_brief,
    get_delivery_and_outcomes,
    get_eligible_scopes,
    get_request,
    get_video_segments,
)
from code.validator import validate_plan

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def process_case(
    request: dict[str, Any],
    client: LLMClient,
    vision_client: LLMClient,
    dataset_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the full hybrid pipeline for a single marketing request."""
    case_id = request["case_id"]
    as_of = request["as_of"]

    brief = get_brief(request["campaign_id"], dataset_dir=dataset_dir)
    scopes = get_eligible_scopes(case_id, include_ineligible=True, dataset_dir=dataset_dir)
    eligible_scopes = [s for s in scopes if s["eligible"] == 1]

    all_limits: list[dict[str, Any]] = []
    video_segments_by_ad: dict[str, list[dict[str, Any]]] = {}
    for s in eligible_scopes:
        sid = s["scope_id"]
        all_limits.extend(get_ad_limits(sid, as_of, dataset_dir=dataset_dir))
        for d in get_delivery_and_outcomes(sid, as_of, success_event=request["success_event"], dataset_dir=dataset_dir):
            segs = get_video_segments(d["delivery_id"], as_of, dataset_dir=dataset_dir)
            if segs:
                video_segments_by_ad.setdefault(d["ad_id"], []).extend(segs)

    # 1. Extract structured constraints (LLM #1)
    constraints = extract_constraints(client, request, brief, all_limits)
    engine_args = constraints_to_engine_args(constraints, as_of, scopes)

    # 2. Deterministic draft plan (metrics, candidates, optimizer, A/B analysis)
    plan = build_draft_plan(request, dataset_dir=dataset_dir, engine_args=engine_args)

    # 3. Selective creative inspection (LLM #2, cached per ad_id)
    inspected_creatives: dict[str, dict[str, Any]] = {}
    if should_inspect_creative(constraints, video_segments_by_ad):
        ads = get_ad_creative(campaign_id=request["campaign_id"], dataset_dir=dataset_dir)
        for ad in ads:
            aid = ad["ad_id"]
            if aid in video_segments_by_ad or ad["ad_source"] == "campaign":
                insp = inspect_ad_creative(
                    vision_client,
                    ad,
                    video_segments=video_segments_by_ad.get(aid),
                    case_id=case_id,
                    dataset_dir=dataset_dir,
                )
                inspected_creatives[aid] = insp
                for seg_id in insp.get("segment_report_ids", []):
                    if not any(r["source_id"] == seg_id for r in plan["evidence_refs_json"]):
                        plan["evidence_refs_json"].append({
                            "source_id": seg_id,
                            "detail": f"Video segment metrics for {aid} ({insp['media_path']}).",
                        })

    # 4. Creative recommendations & future test proposals (LLM #3 + deterministic feasibility)
    rec_bundle = generate_recommendations_and_tests(
        client, request, constraints, plan, inspected_creatives, video_segments_by_ad
    )
    plan["creative_recommendations_json"] = rec_bundle["creative_recommendations_json"]
    plan["comparisons_json"].extend(rec_bundle["proposed_comparisons"])

    # 5. Grounded rationale (LLM #4 + numeric check)
    plan["rationale"] = generate_rationale(client, request, plan)

    # 6. Deterministic validation
    val = validate_plan(
        request,
        plan["allocations_json"],
        plan["unallocated_budget_usd"],
        decision_metrics=plan["decision_metrics_json"],
        dataset_dir=dataset_dir,
    )
    if not val.valid:
        raise ValueError(f"Plan validation failed for {case_id}: {val.errors}")

    return {
        "case_id": plan["case_id"],
        "allocations_json": _compact_json(plan["allocations_json"]),
        "unallocated_budget_usd": plan["unallocated_budget_usd"],
        "decision_metrics_json": _compact_json(plan["decision_metrics_json"]),
        "creative_recommendations_json": _compact_json(plan["creative_recommendations_json"]),
        "comparisons_json": _compact_json(plan["comparisons_json"]),
        "evidence_refs_json": _compact_json(plan["evidence_refs_json"]),
        "rationale": plan["rationale"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run HackerRank Orchestrate marketing agent.")
    parser.add_argument("--sample", action="store_true", help="Run on dataset/sample_marketing_requests.csv")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N requests")
    parser.add_argument("--case_id", type=str, default=None, help="Process a single case_id")
    parser.add_argument("--output", type=str, default=str(REPO_ROOT / "output.csv"), help="Output CSV path")
    parser.add_argument("--workers", type=int, default=2, help="Number of parallel worker threads")
    parser.add_argument("--no-resume", action="store_true", help="Ignore existing checkpoint file")
    args = parser.parse_args(argv)

    client = LLMClient()
    vision_client = LLMClient.for_vision()
    try:
        client.require_api_key()
        vision_client.require_api_key()
    except MissingAPIKeyError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    csv_path = REPO_ROOT / "dataset" / ("sample_marketing_requests.csv" if args.sample else "marketing_requests.csv")
    with open(csv_path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    if args.case_id:
        rows = [r for r in rows if r["case_id"] == args.case_id]
        if not rows:
            print(f"ERROR: case_id={args.case_id!r} not found in {csv_path}", file=sys.stderr)
            return 1
    if args.limit is not None:
        rows = rows[: args.limit]

    ckpt_name = "sample" if args.sample else "scored"
    ckpt_path = REPO_ROOT / "code" / ".cache" / f"checkpoint_{ckpt_name}.jsonl"
    ckpt_path.parent.mkdir(parents=True, exist_ok=True)

    completed: dict[str, dict[str, Any]] = {}
    if not args.no_resume and ckpt_path.exists():
        for line in ckpt_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                completed[rec["case_id"]] = rec

    total_rows = len(rows)
    pending_rows = [r for r in rows if r["case_id"] not in completed]
    done_count = total_rows - len(pending_rows)
    print(f"Starting run: {done_count}/{total_rows} already checkpointed, {len(pending_rows)} pending (workers={args.workers}).", flush=True)
    ckpt_lock = threading.Lock()

    def _run_one(r: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        nonlocal done_count
        cid = r["case_id"]
        req = get_request(cid, csv_path=csv_path)
        out_row = process_case(req, client, vision_client)
        with ckpt_lock:
            completed[cid] = out_row
            with open(ckpt_path, "a", encoding="utf-8") as cf:
                cf.write(json.dumps(out_row, ensure_ascii=False) + "\n")
            done_count += 1
            if done_count % 10 == 0 or done_count == total_rows:
                print(f"Progress: {done_count}/{total_rows} cases done", flush=True)
        return cid, out_row

    try:
        if pending_rows:
            if args.workers <= 1:
                for r in pending_rows:
                    _run_one(r)
            else:
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    futures = [pool.submit(_run_one, r) for r in pending_rows]
                    for fut in as_completed(futures):
                        fut.result()
    except QuotaExhaustedError as exc:
        print(f"Checkpointed cases: {len(completed)}/{total_rows}", file=sys.stderr, flush=True)
        print("KEY QUOTA EXHAUSTED - change key in .env and rerun the same command", file=sys.stderr, flush=True)
        print(f"Detail: {exc}", file=sys.stderr, flush=True)
        return 3

    ordered_results = [completed[r["case_id"]] for r in rows]

    out_path = Path(args.output)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(ordered_results)

    print(f"Wrote {len(ordered_results)} rows to {out_path}")
    print("LLM usage summary:", client.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
