"""Calibrate the lexical retrieval threshold on dev; measure once on held-out test."""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

from .retriever import ContextRetriever, DEFAULT_CORPUS, ROOT, load_fragments

DEFAULT_CASES = ROOT / "data" / "test_cases.json"
OUTPUT = ROOT / "results" / "metrics.json"
TOP_K_VALUES = (1, 3, 5)
PRIMARY_K = 5
THRESHOLDS = tuple(round(i * 0.02, 2) for i in range(21))


def load_cases(path: Path, fragment_ids: set[str]) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    ids = set()
    for case in cases:
        if case["id"] in ids:
            raise ValueError(f"Duplicate case: {case['id']}")
        ids.add(case["id"])
        if not case["query"].strip() or case["split"] not in {"dev", "test"}:
            raise ValueError(f"Invalid query or split: {case['id']}")
        expected = case["expected_ids"]
        if len(set(expected)) != len(expected) or not set(expected) <= fragment_ids:
            raise ValueError(f"Invalid expected fragments: {case['id']}")
        if case["category"] not in {"typical", "complex", "no_context"}:
            raise ValueError(f"Invalid case category: {case['id']}")
        if bool(expected) == (case["category"] == "no_context"):
            raise ValueError(f"Category and expected fragments disagree: {case['id']}")
    for split in ("dev", "test"):
        subset = [case for case in cases if case["split"] == split]
        if not any(case["expected_ids"] for case in subset) or not any(
            not case["expected_ids"] for case in subset
        ):
            raise ValueError(f"{split} split must include answerable and no-context cases")
    return cases


def evaluate_cases(retriever: ContextRetriever, cases: list[dict], k: int, threshold: float) -> dict:
    rows = []
    for case in cases:
        begin = time.perf_counter()
        hits = retriever.search(case["query"], top_k=k, min_score=threshold)
        elapsed_ms = (time.perf_counter() - begin) * 1000
        expected = set(case["expected_ids"])
        retrieved = [{"id": hit.id, "score": hit.score} for hit in hits]
        found = {hit.id for hit in hits}
        missing = sorted(expected - found)
        answerable = bool(expected)
        rows.append({
            "id": case["id"],
            "category": case["category"],
            "query": case["query"],
            "expected_ids": case["expected_ids"],
            "retrieved": retrieved,
            "hit": bool(expected & found) if answerable else None,
            "recall": len(expected & found) / len(expected) if answerable else None,
            "missing_ids": missing,
            "passed": not missing if answerable else not found,
            "latency_ms": round(elapsed_ms, 4),
        })
    positives = [row for row in rows if row["expected_ids"]]
    negatives = [row for row in rows if not row["expected_ids"]]
    mean = lambda values: statistics.mean(values) if values else None
    hit_rate = mean([row["hit"] for row in positives])
    recall = mean([row["recall"] for row in positives])
    complete = mean([row["passed"] for row in positives])
    no_context_accuracy = mean([row["passed"] for row in negatives])
    return {
        "k": k,
        "min_score": threshold,
        "case_count": len(rows),
        "answerable_count": len(positives),
        "no_context_count": len(negatives),
        "hit_rate": hit_rate,
        "recall": recall,
        "complete_evidence": complete,
        "no_context_accuracy": no_context_accuracy,
        "overall_pass_rate": mean([row["passed"] for row in rows]),
        "mean_latency_ms": mean([row["latency_ms"] for row in rows]),
        "rows": rows,
    }


def select_threshold(retriever: ContextRetriever, dev: list[dict]) -> tuple[float, list[dict]]:
    """Optimize macro-average of complete evidence and empty result accuracy on dev."""
    trials = []
    for threshold in THRESHOLDS:
        result = evaluate_cases(retriever, dev, PRIMARY_K, threshold)
        objective = (result["complete_evidence"] + result["no_context_accuracy"]) / 2
        trials.append({
            "min_score": threshold,
            "objective": objective,
            "complete_evidence": result["complete_evidence"],
            "no_context_accuracy": result["no_context_accuracy"],
            "recall": result["recall"],
        })
    # Prefer evidence recall when the balanced objective ties, then lowest threshold.
    best = max(trials, key=lambda x: (x["objective"], x["recall"], -x["min_score"]))
    return best["min_score"], trials


def run_evaluation(corpus: Path, cases_path: Path) -> dict:
    begin = time.perf_counter()
    fragments = load_fragments(corpus)
    retriever = ContextRetriever(fragments)
    index_ms = (time.perf_counter() - begin) * 1000
    cases = load_cases(cases_path, {fragment.id for fragment in fragments})
    dev = [case for case in cases if case["split"] == "dev"]
    test = [case for case in cases if case["split"] == "test"]
    threshold, trials = select_threshold(retriever, dev)
    return {
        "method": "TF-IDF cosine similarity (word 0.4 + character n-grams 0.6)",
        "corpus_fragments": len(fragments),
        "document_count": len({fragment.source for fragment in fragments}),
        "index_time_ms": round(index_ms, 4),
        "primary_k": PRIMARY_K,
        "selected_min_score": threshold,
        "threshold_selection": {
            "split": "dev",
            "objective": "(Complete Evidence@5 + No-context Accuracy) / 2",
            "trials": trials,
        },
        "dev": evaluate_cases(retriever, dev, PRIMARY_K, threshold),
        "test": [evaluate_cases(retriever, test, k, threshold) for k in TOP_K_VALUES],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate context retrieval.")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    result = run_evaluation(args.corpus, args.cases)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Selected dev threshold: {result['selected_min_score']:.2f}")
    for row in result["test"]:
        print(f"K={row['k']}  Hit={row['hit_rate']:.1%}  Recall={row['recall']:.1%}"
              f"  Complete={row['complete_evidence']:.1%}"
              f"  No-context={row['no_context_accuracy']:.1%}"
              f"  Passed={row['overall_pass_rate']:.1%}")
    print(f"Details: {args.output}")


if __name__ == "__main__":
    main()
