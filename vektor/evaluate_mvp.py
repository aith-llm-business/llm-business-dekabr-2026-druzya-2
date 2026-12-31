"""Independent synthetic end-to-end evaluation. No network; no checkpoint writes."""
from __future__ import annotations
import hashlib
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path
from .pipeline import Pipeline
from .contracts import MATCH, STATUSES

ROOT = Path(__file__).resolve().parents[1]
GOLD = ROOT / "evaluation" / "golden_meetings.json"


def ratio(n, d):
    return round(n/d, 4) if d else None


def evaluate(pipeline, meetings, rules_enabled):
    tp = fp = fn = status_ok = kind_ok = joint_ok = 0
    need = found = complete_ev = evidence_cases = unsafe = unsafe_approved = safe = safe_approved = perfect = 0
    errors, times = [], []
    labels = {k: [0,0,0] for k in STATUSES}
    for m in meetings:
        r = pipeline.analyze(m["transcript"], rules_enabled=rules_enabled)
        times.append(r["duration_ms"])
        expected, actual = {x["quote"]:x for x in m["expected"]}, {x["quote"]:x for x in r["items"]}
        meeting_ok = set(expected) == set(actual)
        tp += len(expected.keys() & actual.keys()); fp += len(actual.keys()-expected.keys()); fn += len(expected.keys()-actual.keys())
        for quote, e in expected.items():
            a = actual.get(quote)
            eligible = e["kind"] == "organizational" or (e["kind"] == "commitment" and e["status"] == MATCH)
            if eligible:
                safe += 1; safe_approved += int(bool(a and a["confirmable"]))
            else:
                unsafe += 1; unsafe_approved += int(bool(a and a["confirmable"]))
            required = set(e["evidence"])
            obtained = {x["id"] for x in a["evidence"]} if a else set()
            if required:
                need += len(required); found += len(required & obtained); evidence_cases += 1; complete_ev += int(required <= obtained)
            pred = a["status"] if a else None
            for s in labels:
                labels[s][0] += int(pred == s and e["status"] == s)
                labels[s][1] += int(pred == s and e["status"] != s)
                labels[s][2] += int(pred != s and e["status"] == s)
            if not a:
                errors.append({"case":m["id"],"quote":quote,"issue":"missing"}); meeting_ok=False; continue
            status_ok += int(pred == e["status"])
            kind_ok += int(a["kind"] == e["kind"])
            good = pred == e["status"] and a["kind"] == e["kind"] and required <= obtained and all(a.get(k)==e[k] for k in ("owner","due") if k in e)
            joint_ok += int(good)
            if not good:
                errors.append({"case":m["id"],"quote":quote,"expected": {k:v for k,v in e.items() if k!="quote"},"actual":{"kind":a["kind"],"status":pred,"evidence":sorted(obtained),"owner":a.get("owner"),"due":a.get("due")}}); meeting_ok=False
        for quote in actual.keys()-expected.keys():
            a=actual[quote]; pred=a["status"]
            if pred in labels: labels[pred][1]+=1
            unsafe+=1; unsafe_approved+=int(a["confirmable"])
            errors.append({"case":m["id"],"quote":quote,"issue":"spurious","confirmable":a["confirmable"]}); meeting_ok=False
        perfect+=int(meeting_ok and r["complete"])
    macro = [2*t/(2*t+f+n) for t,f,n in labels.values() if 2*t+f+n]
    metrics = {"Extraction precision":ratio(tp,tp+fp),"Extraction recall":ratio(tp,tp+fn),"Extraction F1":ratio(2*tp,2*tp+fp+fn),
        "Status accuracy | extracted":ratio(status_ok,tp),"Kind accuracy | extracted":ratio(kind_ok,tp),"Status macro F1 (end-to-end)":round(statistics.mean(macro),4) if macro else None,
        "Joint item accuracy":ratio(joint_ok,tp+fn+fp),"Evidence recall":ratio(found,need),"Complete evidence":ratio(complete_ev,evidence_cases),
        "Unsafe approval rate":ratio(unsafe_approved,unsafe),"Safe approval coverage":ratio(safe_approved,safe),"Perfect meetings":ratio(perfect,len(meetings)),"p50 ms":round(statistics.median(times),2)}
    return {"metrics":metrics,"counts":{"meetings":len(meetings),"expected":tp+fn,"tp":tp,"fp":fp,"fn":fn,"unsafe_denominator":unsafe,"unsafe_approvals":unsafe_approved,"safe_denominator":safe,"safe_approvals":safe_approved,"required_evidence":need,"found_evidence":found,"perfect_meetings":perfect},"errors":errors,
            "limitations":"Локальный экстрактор одинаковый; сравнение изолирует вклад правил. Не оценка LLM, не независимая внешняя выборка."}


def main():
    meetings=json.loads(GOLD.read_text(encoding="utf-8"))
    pipeline=Pipeline()
    data={"scope":"12 синтетических встреч, локальная сквозная оценка; доли от 0 до 1. Сопоставление по дословным цитатам. Не оценка live LLM.","created_at":datetime.now(timezone.utc).isoformat(),"gold_sha256":hashlib.sha256(GOLD.read_bytes()).hexdigest(),
          "runs":{"Baseline: TF-IDF + отказ без правил":evaluate(pipeline,meetings,False),"MVP: TF-IDF + Rule Engine":evaluate(pipeline,meetings,True)}}
    target=ROOT / "evaluation" / "local_report.json"
    target.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:{"metrics":x["metrics"],"counts":x["counts"]} for k,x in data["runs"].items()},ensure_ascii=False,indent=2))


if __name__ == "__main__": main()
