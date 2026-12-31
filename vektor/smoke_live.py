"""Explicit, bounded synthetic live test; never used by the offline evaluation."""
import json
from pathlib import Path
from datetime import datetime, timezone
from .webapp import App

def main():
    app = App()
    result = {"scope":"Одна синтетическая встреча, одна скидка 8%; это smoke test, не оценка качества", "created_at":datetime.now(timezone.utc).isoformat(), "configured":app.factory.configured()}
    if result["configured"]:
        try:
            r=app.pipeline.analyze("Менеджер: Подтверждаю скидку 8%.",mode="live",live=app.factory.create("smoke-mvp"),run_id="smoke-mvp")
            result.update(complete=r["complete"],items=[{k:x[k] for k in ("kind","status","confirmable","verification")} for x in r["items"]],duration_ms=r["duration_ms"],calls=r["usage"]["call_count"],cost_usd=r["usage"]["cost_usd"],reserved_usd=r["usage"]["reserved_usd"],warnings=r["warnings"],trace=r["trace"])
            result["passed"] = bool(r["complete"] and len(r["items"])==1 and r["items"][0]["status"]=="соответствует" and r["items"][0]["confirmable"] and r["items"][0]["evidence"])
        except Exception as exc:
            result.update(complete=False,passed=False,error_type=type(exc).__name__)
    else:
        result.update(complete=False,passed=False,error_type="live_not_configured")
    target=Path(__file__).resolve().parents[1] / "evaluation" / "live_smoke.json"
    target.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__ == "__main__": main()
