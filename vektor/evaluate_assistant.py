"""Reproducible, zero-cost retrieval evaluation. No semantic QA claims."""
from pathlib import Path
import json
import statistics
from .assistant import ask
from .pipeline import Pipeline

ROOT = Path(__file__).resolve().parent.parent


def run():
    corpus = json.loads((ROOT/"evaluation"/"assistant_cases.json").read_text(encoding="utf-8"))
    pipeline = Pipeline()
    transcript = corpus["transcript"]
    report = pipeline.analyze(transcript)
    snapshots = {
        "knowledge":{"record":None,"materials":[],"messages":[],"version":None},
        "meeting":{"record":{"transcript":transcript,"report":report,"decisions":[{"id":"M02","decision":"clarify"}]},
                   "materials":corpus["materials"],"messages":[],"version":2},
    }
    rows = []
    for case in corpus["cases"]:
        result = ask(case["q"], snapshots[case["scope"]], pipeline.fragments)
        ids = [s["id"] for s in result["sources"]]
        expected = set(case["expected"])
        rows.append({**case,"retrieved":ids,"found":sorted(expected & set(ids)),
                     "missing":sorted(expected-set(ids)),
                     "recall":len(expected & set(ids))/len(expected) if expected else None,
                     "source_isolation":case["scope"]!="knowledge" or all(s["kind"]=="rule" for s in result["sources"]),
                     "duration_ms":result["duration_ms"],
                     "no_generated_claim":not result["claims"] and result["status"]=="search",
                     "api_calls":result["usage"]["call_count"]})
    scored=[r for r in rows if r["recall"] is not None]
    return {"scope":"Выборка разработки: синтетические вопросы; локальный поиск источников (до 18 на запрос), без LLM. После разбора ошибок поиск доработан на этой же выборке.",
            "cases":len(rows),"scored":len(scored),"unscored":len(rows)-len(scored),
            "macro_recall":round(statistics.mean(r["recall"] for r in scored),4),
            "full_matches":sum(not r["missing"] for r in scored),
            "source_isolation":sum(r["source_isolation"] for r in rows),
            "no_generated_claim":sum(r["no_generated_claim"] for r in rows),
            "p50_ms":round(statistics.median(r["duration_ms"] for r in rows),2),
            "api_calls":sum(r["api_calls"] for r in rows),
            "semantic_qa":None,"refusal_accuracy":None,
            "results":rows}


if __name__ == "__main__":
    result=run()
    (ROOT/"evaluation"/"assistant_report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k!="results"},ensure_ascii=False,indent=2))
    for row in result["results"]:
        if row["missing"]:
            print(row["id"], "missing:", ", ".join(row["missing"]))
