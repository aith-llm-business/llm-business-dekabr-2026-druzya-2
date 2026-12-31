"""Live evaluation on the unchanged synthetic meeting dataset; report every completed case."""
import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from .evaluate_mvp import GOLD, evaluate
from .pipeline import Pipeline
from .live import LiveFactory

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", nargs="+")
    parser.add_argument("--output", default="live_review_20261225.json")
    args = parser.parse_args()
    meetings = json.loads(GOLD.read_text(encoding="utf8"))
    if args.cases:
        meetings = [m for m in meetings if m["id"] in args.cases]
        if len(meetings) != len(set(args.cases)):
            parser.error("Unknown case")
    pipeline = Pipeline()
    factory = LiveFactory(pipeline.fragments)
    report = {"scope": "Live LLM + hybrid retrieval + rule guard, unchanged synthetic benchmark; exact source quotes.",
              "created_at": datetime.now(timezone.utc).isoformat(),
              "gold_sha256": hashlib.sha256(GOLD.read_bytes()).hexdigest(),
              "planned_cases": [m["id"] for m in meetings], "completed_cases": [], "runs": []}
    target = GOLD.parent / Path(args.output).name
    class Replay:
        def analyze(self, text, **kwargs):
            return next(r for t,r in results if t == text)
    results = []
    for m in meetings:
        r = pipeline.analyze(m["transcript"], mode="live", live=factory.create(m["id"]), run_id=m["id"])
        results.append((m["transcript"], r))
        summary = {"id": m["id"], "complete": r["complete"], "duration_ms": r["duration_ms"],
                   "usage": r["usage"], "warnings": r["warnings"], "trace": r["trace"],
                   "items": [{k:x[k] for k in ("quote","kind","status","owner","due","confirmable","verification","evidence")} for x in r["items"]]}
        report["runs"].append(summary)
        report["completed_cases"].append(m["id"])
        report["aggregate"] = evaluate(Replay(), meetings[:len(results)], True)
        report["aggregate"].pop("limitations",None)
        report["total_known_cost_usd"] = round(sum(x["usage"]["known_cost_usd"] for x in report["runs"]),9)
        report["total_calls"] = sum(x["usage"]["call_count"] for x in report["runs"])
        report["missing_cost_calls"] = sum(x["usage"]["missing_cost_calls"] for x in report["runs"])
        report["all_cases_run"] = len(results) == len(meetings)
        target.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
        print(m["id"], "complete", r["complete"], "calls", r["usage"]["call_count"], "cost", r["usage"]["cost_usd"],
              "items", [(x["quote"], x["status"],x["verification"]) for x in r["items"]], flush=True)
    print(json.dumps(report["aggregate"],ensure_ascii=False,indent=2),flush=True)

if __name__ == "__main__":
    main()
