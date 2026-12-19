"""Compare four context assemblers on the same frozen dev/holdout protocol."""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .advanced_retriever import (
    AdvancedRetriever, CANDIDATE_K, METHODS, PROMPT_VERSION, RERANK_PROMPT,
    SEMANTIC_WEIGHT, corpus_fingerprint, select_hits,
)
from .disputa_api import Budget, DisputaClient, EMBEDDING_MODEL, RERANK_MODEL, RERANK_MAX_OUTPUT
from .evaluate import DEFAULT_CASES, load_cases
from .retriever import DEFAULT_CORPUS, ROOT, load_fragments

HOLDOUT = ROOT / "data" / "holdout_cases.json"
OBSERVATIONS = ROOT / "results" / "advanced_observations.json"
OUTPUT = ROOT / "results" / "advanced_metrics.json"
EXAMPLES = ROOT / "results" / "example_context.json"
PARTIAL = ROOT / ".retrieval-cache" / "partial.json"
TOP_K = 5
KS = (1, 3, 5)
GRIDS = {
    "lexical": [i / 100 for i in range(0, 41, 2)],
    "semantic": [i / 100 for i in range(0, 91, 2)],
    "hybrid": [i / 100 for i in range(0, 81, 2)],
    "rerank": [1/3, 2/3, 1.0],
}


def write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def comparison_cases(fragments) -> list[dict]:
    valid_ids = {f.id for f in fragments}
    old = load_cases(DEFAULT_CASES, valid_ids)
    dev = [case for case in old if case["split"] == "dev"]
    new = json.loads(HOLDOUT.read_text(encoding="utf-8"))["cases"]
    seen = {case["id"] for case in old}
    for case in new:
        gold = case["expected_ids"]
        if (case["split"] != "test" or case["id"] in seen or not case["query"].strip()
                or not case["rationale"].strip() or not set(gold) <= valid_ids
                or len(gold) != len(set(gold)) or case["category"] not in
                {"typical", "complex", "no_context"}
                or bool(gold) == (case["category"] == "no_context")):
            raise ValueError(f"Invalid holdout case: {case['id']}")
        seen.add(case["id"])
    if not new or not any(c["expected_ids"] for c in new) or not any(not c["expected_ids"] for c in new):
        raise ValueError("Holdout needs positives and negatives.")
    return dev + new


def evaluate_rankings(case_rows, method: str, k: int, threshold: float) -> dict:
    rows = []
    for case in case_rows:
        ranked = case["rankings"][method]
        selected = [hit for hit in ranked if hit["score"] > 0 and
                    hit["score"] + 1e-9 >= threshold][:k]
        expected = set(case["expected_ids"])
        found = {hit["id"] for hit in selected}
        count = len(expected & found)
        rows.append({"id": case["id"], "category": case["category"], "query": case["query"],
                     "expected_ids": case["expected_ids"], "retrieved": selected,
                     "hit": bool(count) if expected else None,
                     "recall": count / len(expected) if expected else None,
                     "precision": count / len(found) if found and expected else (0.0 if expected else None),
                     "missing_ids": sorted(expected - found),
                     "extra_ids": sorted(found - expected),
                     "passed": expected <= found if expected else not found,
                     "latency_ms": case["latency_ms"][method]})
    positives = [row for row in rows if row["expected_ids"]]
    negatives = [row for row in rows if not row["expected_ids"]]
    mean = lambda values: statistics.mean(values) if values else None
    return {"k": k, "threshold": threshold, "case_count": len(rows),
            "answerable_count": len(positives), "no_context_count": len(negatives),
            "hit_rate": mean([r["hit"] for r in positives]),
            "recall": mean([r["recall"] for r in positives]),
            "precision": mean([r["precision"] for r in positives]),
            "complete_evidence": mean([r["passed"] for r in positives]),
            "no_context_accuracy": mean([r["passed"] for r in negatives]),
            "overall_pass_rate": mean([r["passed"] for r in rows]),
            "mean_latency_ms": mean([r["latency_ms"] for r in rows]),
            "rows": rows}


def calibration(dev):
    choices = {}
    for method in METHODS:
        trials = []
        for threshold in GRIDS[method]:
            result = evaluate_rankings(dev, method, TOP_K, threshold)
            objective = (result["complete_evidence"] + result["no_context_accuracy"]) / 2
            trials.append({"threshold": threshold, "objective": objective,
                           "complete_evidence": result["complete_evidence"],
                           "no_context_accuracy": result["no_context_accuracy"],
                           "recall": result["recall"], "precision": result["precision"]})
        best = max(trials, key=lambda x: (x["objective"], x["recall"], x["precision"], x["threshold"]))
        choices[method] = {"selected_threshold": best["threshold"],
                           "objective": best["objective"], "dev_recall": best["recall"],
                           "dev_precision": best["precision"], "trials": trials}
    # Exact ties favor the method with fewer external calls/operations.
    method = max(METHODS, key=lambda m: (choices[m]["objective"], choices[m]["dev_recall"],
                 choices[m]["dev_precision"], -METHODS.index(m)))
    return choices, method


def make_meta(fragments, cases):
    return {"corpus_sha256": corpus_fingerprint(fragments), "cases_sha256": fingerprint(cases),
            "prompt_sha256": fingerprint(RERANK_PROMPT), "prompt_version": PROMPT_VERSION,
            "embedding_model": EMBEDDING_MODEL, "reranker_model": RERANK_MODEL,
            "rerank_max_output": RERANK_MAX_OUTPUT,
            "candidate_k": CANDIDATE_K, "semantic_weight": SEMANTIC_WEIGHT,
            "primary_k": TOP_K, "threshold_grids": GRIDS}


def run_live(fragments, cases, limit: float) -> dict:
    budget = Budget(limit)
    client = DisputaClient(budget)
    observation = {"metadata": make_meta(fragments, cases),
                   "started_at_utc": datetime.now(timezone.utc).isoformat(),
                   "rows": []}
    try:
        index = AdvancedRetriever(fragments, client)
        observation["index_time_ms"] = {"lexical": index.lexical_index_ms,
                                        "embedding": index.embedding_index_ms}
        def rank_case(case):
            rankings, latency = index.all_rankings(case["query"])
            return {**case, "rankings": {method: [{"id": hit.id, "score": hit.score}
                    for hit in hits] for method, hits in rankings.items()},
                    "latency_ms": {name: round(ms, 3) for name, ms in latency.items()}}

        def save_row(row):
            observation["rows"].append(row)
            observation["usage"] = budget.summary()
            write_json(PARTIAL, observation)
            print(f"{len(observation['rows'])}/{len(cases)} {row['id']} ({row['split']}) "
                  f"estimated cost USD {budget.used:.5f}", flush=True)

        dev = [case for case in cases if case["split"] == "dev"]
        test = [case for case in cases if case["split"] == "test"]
        # One sequential smoke case first, then at most three in flight.
        save_row(rank_case(dev[0]))
        for split in (dev[1:], test):
            if split is test:
                choices, selected = calibration(observation["rows"])
                observation["frozen_calibration"] = {"choices": choices, "selected_method": selected}
                print(f"Dev calibration frozen: {selected}", flush=True)
            # Keep batches bounded so a failure doesn't submit the remaining benchmark.
            with ThreadPoolExecutor(max_workers=3) as pool:
                for start in range(0, len(split), 3):
                    for row in pool.map(rank_case, split[start:start+3]):
                        save_row(row)
    finally:
        observation["usage"] = budget.summary()
        write_json(PARTIAL, observation)
    observation["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
    observation["max_parallel_queries"] = 3
    return observation


def summarize(observation, fragments, cases):
    if observation["metadata"] != make_meta(fragments, cases):
        raise ValueError("Corpus, dataset or frozen configuration changed.")
    if [row["id"] for row in observation["rows"]] != [case["id"] for case in cases]:
        raise ValueError("Incomplete or reordered recorded observations.")
    for row, case in zip(observation["rows"], cases):
        if any(row[key] != value for key, value in case.items()):
            raise ValueError("Recorded case metadata differs.")
        if set(row["rankings"]) != set(METHODS):
            raise ValueError("Incomplete method rankings.")
    dev = [row for row in observation["rows"] if row["split"] == "dev"]
    test = [row for row in observation["rows"] if row["split"] == "test"]
    choices, selected = calibration(dev)
    if observation["frozen_calibration"] != {"choices": choices, "selected_method": selected}:
        raise ValueError("Dev calibration does not match the recorded frozen selection.")
    result = {**observation["metadata"], "selected_method": selected,
              "selection_rule": "dev balanced Complete Evidence@5 and No-context Accuracy; ties by recall, precision, simpler method",
              "dev_count": len(dev), "test_count": len(test),
              "corpus_fragments": len(fragments), "document_count": len({f.source for f in fragments}),
              "index_time_ms": observation["index_time_ms"], "usage": observation["usage"],
              "observed_at_utc": observation["completed_at_utc"], "methods": {}}
    for method, choice in choices.items():
        threshold = choice["selected_threshold"]
        result["methods"][method] = {**choice,
            "dev": evaluate_rankings(dev, method, TOP_K, threshold),
            "test": [evaluate_rankings(test, method, k, threshold) for k in KS]}
    return result


def main():
    parser = argparse.ArgumentParser(description="Live comparison or offline replay of measured rankings.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="Send synthetic text to Disputa and use course credits.")
    mode.add_argument("--replay", action="store_true", help="Recompute metrics using the saved rankings (no API calls).")
    parser.add_argument("--max-estimated-usd", type=float, default=0.30)
    args = parser.parse_args()
    fragments = load_fragments(DEFAULT_CORPUS)
    cases = comparison_cases(fragments)
    if args.live:
        observation = run_live(fragments, cases, args.max_estimated_usd)
        write_json(OBSERVATIONS, observation)
    else:
        observation = json.loads(OBSERVATIONS.read_text(encoding="utf-8"))
    result = summarize(observation, fragments, cases)
    write_json(OUTPUT, result)
    by_id = {fragment.id: fragment for fragment in fragments}
    rows = result["methods"]["rerank"]["test"][-1]["rows"]
    write_json(EXAMPLES, {"description": "Reconstructed measured outputs; no new API calls.",
        "method": "rerank", "top_k": TOP_K, "threshold": result["methods"]["rerank"]["selected_threshold"],
        "examples": [{"id": row["id"], "query": row["query"], "expected_ids": row["expected_ids"],
            "context": [{**asdict(by_id[hit["id"]]), "score": hit["score"]} for hit in row["retrieved"]]}
            for row in rows if row["id"] in {"H01", "H13", "H20"}]})
    print(f"Selected from dev: {result['selected_method']}")
    for method, entry in result["methods"].items():
        row = entry["test"][-1]
        print(f"{method:9s} threshold={row['threshold']:.3f} "
              f"Hit={row['hit_rate']:.1%} Recall={row['recall']:.1%} "
              f"Complete={row['complete_evidence']:.1%} No-context={row['no_context_accuracy']:.1%} "
              f"Pass={row['overall_pass_rate']:.1%} Latency={row['mean_latency_ms']:.0f} ms")


if __name__ == "__main__":
    main()
