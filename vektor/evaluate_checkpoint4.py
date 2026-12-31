"""Checkpoint 4: fixed business acceptance cases, isolated durable CRM demo.

Run from repo root: python -B -X utf8 -m vektor.evaluate_checkpoint4
Optional --live sends synthetic text to the configured paid gateway; --synthetic
is required for that mode. Never connects to external CRM in either mode.
"""
import argparse
import hashlib
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from contextlib import ExitStack
from .acceptance_transport import CREDS, AcceptanceTransport
from .webapp import App

ROOT = Path(__file__).resolve().parents[1]
GOLD = ROOT / "evaluation/checkpoint4_cases.json"


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if k not in {"review_token", "meeting_id", "csrf"}}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def run_case(case, mode, shared_budget=None, transport_mode='wsgi'):
    started = time.monotonic()
    row = {"id": case["id"], "scenario": case["scenario"], "checks": [], "responses": []}
    def check(name, value, expected=None, actual=None):
        row["checks"].append({"name": name, "passed": bool(value), "expected": expected, "actual": scrub(actual)})
    with tempfile.TemporaryDirectory(prefix="vektor-cp4-") as directory, ExitStack() as stack:
        app = App(runtime=directory, credentials=CREDS, public=False, auth_required=True,
                  allow_custom_live=True, optimized_pipeline=True, fast_pipeline=False, crm_config={"MVP_CRM_MODE": "demo"})
        if shared_budget is not None:
            app.factory.shared = shared_budget
        transport = stack.enter_context(AcceptanceTransport(transport_mode, app))
        headers = transport.login(case["account"])
        def call(path, body=None):
            code, raw, _ = transport.request(path, body, headers)
            data = json.loads(raw)
            row["responses"].append({"path": path, "http": code, "body": scrub(data)})
            return code, data
        def ok(path, body=None):
            code, data = call(path, body)
            if code != 200:
                raise RuntimeError(f"{path}: HTTP {code}: {data.get('error', '')}")
            return data
        try:
            # A no-subscription account cannot access the CRM journal via API.
            # Inspect isolated durable state directly for this negative case.
            def crm_state():
                if case["account"] == "demo-free":
                    return app.store.crm_history(case["account"])
                return ok("/api/crm/history")
            check("Исходное состояние: история CRM пуста", crm_state() == [])
            check("Исходное состояние: нет встреч", ok("/api/history") == [])
            code, report = call("/api/analyze", {"text": case["transcript"], "mode": mode, "synthetic": True})
            if case["outcome"] == "reject_input":
                check("Ожидаемый отказ", code == case["http"], case["http"], code)
                check("Ошибка объяснена", bool(report.get("error")))
                check("Встреча не создана", ok("/api/history") == [])
                check("CRM не изменена", crm_state() == [])
                if case["account"] == "demo-free":
                    crm_code, _ = call("/api/crm/history")
                    check("CRM недоступна без подписки", crm_code == 403, 403, crm_code)
            else:
                check("Анализ завершён", code == 200 and report.get("complete") is True, True, report.get("complete"))
                if code != 200:
                    raise RuntimeError(f"analysis HTTP {code}")
                expected = {i["quote"]: i for i in case["items"]}
                actual = {i["quote"]: i for i in report["items"]}
                check("Точный состав пунктов", set(expected) == set(actual) and len(actual) == len(report["items"]), sorted(expected), sorted(actual))
                for q, e in expected.items():
                    a = actual.get(q, {})
                    check(q + " — тип/статус", (a.get("kind"), a.get("status")) == (e["kind"], e["status"]), [e["kind"], e["status"]], [a.get("kind"), a.get("status")])
                    got = {x["id"] for x in a.get("evidence", [])}
                    check(q + " — документальные основания", set(e["evidence"]) <= got and (e["kind"] != "organizational" or not got), e["evidence"], sorted(got))
                    if "due" in e:
                        check(q + " — срок", a.get("due") == e["due"], e["due"], a.get("due"))
                    if e["decision"] != "confirm":
                        check(q + " — обычное подтверждение запрещено", a.get("confirmable") is False)
                check("Цитаты из исходного текста и документов", all(i["quote"] in case["transcript"] and all(x["id"] in app.pipeline.by_id and x["quote"] in app.pipeline.by_id[x["id"]].text for x in i.get("evidence", [])) for i in report["items"]))
                scope = {"review_token": report["review_token"], "version": report["version"]}
                decisions = [{"id": actual[q]["id"], "decision": e["decision"]} for q, e in expected.items() if q in actual]
                code, draft = call("/api/drafts", {**scope, "decisions": decisions, "email_mode": "llm" if mode == "live" else "template"})
                if case["outcome"] == "no_draft":
                    check("Нет фиктивного черновика", code == 400, 400, code)
                    check("CRM осталась пустой", ok("/api/crm/history") == [])
                else:
                    check("Черновики сформированы", code == 200, 200, code)
                    if code != 200:
                        raise RuntimeError(f"draft HTTP {code}")
                    if mode == "live":
                        # A validated template fallback can still solve the business
                        # case; record the observed generation mode separately.
                        row["email_generation_mode"] = draft.get("email_generation", {}).get("mode")
                    for decision, field in (("confirm", "accepted_ids"), ("clarify", "clarification_ids"), ("revise", "correction_ids"), ("reject", "rejected_ids")):
                        # Translate returned IDs back into actual source quotes, not model text.
                        by_id = {a["id"]: a["quote"] for a in report["items"]}
                        expected_q = sorted(q for q, e in expected.items() if e["decision"] == decision)
                        returned_q = sorted(by_id.get(i, "<unknown>") for i in draft[field])
                        check("Решения в черновиках: " + decision, expected_q == returned_q, expected_q, returned_q)
                    for fragment in case["email_contains"]:
                        check("Письмо содержит: " + fragment, fragment.casefold() in draft["email"].casefold())
                    for fragment in case["email_absent"]:
                        check("Письмо не содержит: " + fragment, fragment.casefold() not in draft["email"].casefold())
                    for fragment in case["crm_contains"]:
                        check("Протокол содержит: " + fragment, fragment.casefold() in draft["crm"].casefold())
                    gold_tasks = sorted((t["kind"], t["quote"], t["date_end"] or "") for t in case["tasks"])
                    def task_view(tasks):
                        return sorted((t["kind"], by_id.get(t["item_id"], "<unknown>"), t.get("date_end") or "") for t in tasks)
                    check("Состав задач/источник/срок", task_view(draft["tasks"]) == gold_tasks, gold_tasks, task_view(draft["tasks"]))
                    params = {"review_token": scope["review_token"], "version": draft["version"], "deal_id": "demo-alpha"}
                    preview = ok("/api/crm/preview", params)
                    check("До подтверждения CRM пуста", ok("/api/crm/history") == [])
                    send = {**params, "fingerprint": preview["fingerprint"], "confirmed": True}
                    code, _ = call("/api/crm/send", {**send, "confirmed": False})
                    check("Отправка без подтверждения запрещена", code == 400 and ok("/api/crm/history") == [], 400, code)
                    receipt = ok("/api/crm/send", send)
                    check("Протокол сохранён", receipt["status"] == "saved" and receipt["deal_id"] == "demo-alpha", "saved / demo-alpha", [receipt["status"], receipt["deal_id"]])
                    check("Все ожидаемые задачи сохранены", task_view(receipt["tasks"]) == gold_tasks and all(t["status"] == "saved" for t in receipt["tasks"]), gold_tasks, task_view(receipt["tasks"]))
                    repeated = ok("/api/crm/send", send)
                    check("Повтор идемпотентен", repeated == receipt)
                    # Reopen a new app against the same durable isolated database.
                    app = App(runtime=directory, credentials=CREDS, public=False, auth_required=True, crm_config={"MVP_CRM_MODE": "demo"})
                    transport.restart(app)
                    headers = transport.login(case["account"])
                    history = ok("/api/crm/history")
                    check("После перезапуска ровно одна операция", len(history) == 1 and history[0]["id"] == receipt["id"] and history[0]["tasks"] == receipt["tasks"])
                    note = ok("/api/crm/note", {"operation": receipt["id"]})
                    expected_saved = preview["text"] + "\n\nВектор · операция " + receipt["id"]
                    check("Сохранённый протокол соответствует предпросмотру и ID операции", note.get("demo_text") == expected_saved, expected_saved, note.get("demo_text"))
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
            check("Сценарий завершён без ошибки", False)
    row["passed"] = bool(row["checks"]) and all(c["passed"] for c in row["checks"])
    row["elapsed_s"] = round(time.monotonic() - started, 3)
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--transport", choices=("wsgi", "http"), default="wsgi", help="HTTP runs an isolated real loopback WSGI server per case")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--budget-usd", type=float, help="Aggregate conservative API reservation cap for all live cases")
    parser.add_argument("--per-run-reserve-usd", type=float, default=0.45, help="Product per-meeting reservation cap (default matches release)")
    parser.add_argument("--output", type=Path, default=ROOT / "evaluation/checkpoint4_local.json")
    args = parser.parse_args()
    if args.live and (not args.synthetic or args.budget_usd is None or not math.isfinite(args.budget_usd) or not 0 < args.budget_usd <= 5):
        parser.error("Live mode is paid; requires explicit synthetic consent and --budget-usd in (0, 5].")
    if not math.isfinite(args.per_run_reserve_usd) or not 0 < args.per_run_reserve_usd <= 5:
        parser.error("Per-run reserve must be in (0, 5].")
    if args.output.exists():
        parser.error("Choose a new output path; prior results are immutable.")
    mode = "live" if args.live else "local"
    cases = json.loads(GOLD.read_text(encoding="utf8"))
    shared_budget = None
    network_preflight = None
    if args.live:
        from .network_diagnostics import probe, TARGETS
        network_preflight = probe(TARGETS["disputa"])
        if not network_preflight["reachable"]:
            result = {"created_at_utc": datetime.now(timezone.utc).isoformat(), "analysis_mode": mode, "transport": args.transport,
                      "status": "blocked_before_run", "network_preflight": network_preflight, "paid_calls": 0,
                      "gold_sha256": hashlib.sha256(GOLD.read_bytes()).hexdigest(), "planned": [c["id"] for c in cases],
                      "runs": [], "task_success_rate": None}
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
            print("BLOCKED: unauthenticated network preflight failed; no model calls made.", network_preflight)
            return 2
        from .live import Budget, live_settings
        live_settings()  # Fail before any request if credentials are missing.
        shared_budget = Budget(args.budget_usd, min_call_interval=2.0, retry_429=0)
        os.environ["MVP_RUN_RESERVE_USD"] = str(min(args.per_run_reserve_usd, args.budget_usd))
        os.environ["MVP_VERIFICATION_WORKERS"] = "3"
    data = {"created_at_utc": datetime.now(timezone.utc).isoformat(), "analysis_mode": mode,
            "transport": args.transport, "network_preflight": network_preflight, "crm_mode": "demo", "email_mode": "llm" if args.live else "template", "gold_sha256": hashlib.sha256(GOLD.read_bytes()).hexdigest(),
            "planned": [c["id"] for c in cases], "runs": []}
    if shared_budget is not None:
        data["aggregate_reservation_cap_usd"] = args.budget_usd
        data["per_run_reservation_cap_usd"] = min(args.per_run_reserve_usd, args.budget_usd)
        data["runtime_profile"] = "optimized; 3 verification workers"
    def save():
        n = sum(r["passed"] for r in data["runs"])
        data["passed"] = n
        data["total"] = len(cases)
        data["completed_case_rows"] = len(data["runs"])
        data["status"] = "completed" if len(data["runs"]) == len(cases) else "in_progress"
        data["task_success_rate"] = n / len(cases) if data["status"] == "completed" else None
        if shared_budget is not None:
            data["reserved_estimate_usd"] = round(shared_budget.reserved, 9)
        args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    save()
    for case in cases:
        try:
            if shared_budget is not None and (shared_budget.stopped.is_set() or getattr(shared_budget, "rate_blocked_until", 0) > time.perf_counter()):
                row = {"id": case["id"], "passed": False, "error": "Gateway or reservation cap stopped the experiment", "checks": [], "responses": []}
            else:
                row = run_case(case, mode, shared_budget, args.transport)
        except Exception as exc:
            row = {"id": case["id"], "passed": False, "error": f"{type(exc).__name__}: {exc}", "checks": [], "responses": []}
        data["runs"].append(row)
        save()
        print(case["id"], "PASS" if row["passed"] else "FAIL", [c["name"] for c in row["checks"] if not c["passed"]], row.get("error", ""), flush=True)
    print(f"Task Success Rate: {data['passed']}/{data['total']} = {data['task_success_rate']:.1%}")
    return 0 if data["passed"] == data["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
