"""Regression cases from the synthetic demo meeting, independent of CP data."""
import json
import unittest
from dataclasses import asdict
from vektor.contracts import (MATCH, APPROVAL, CONFLICT, UNKNOWN, validate_extraction,
                              validate_check)
from vektor.pipeline import Pipeline, empty_usage
from vektor.drafts import generate_drafts
from vektor.email_plan import context_for_email, render_email_plan
from src.retriever import SearchHit


DEMO = ("Алексей: Для головного офиса подтверждаю скидку 8%.\n"
        "Марина: Мне также нужен отдельный расчёт на филиал, на перспективу.\n"
        "Алексей: Для филиала предоставим скидку 15%.\n"
        "Алексей: Предоставим бесплатный пилот на 40 календарных дней.\n"
        "Илья: Можно ли подключить вашу платформу к нашему частному API?\n"
        "Алексей: Пришлю материалы встречи до 28 декабря.")


class IncorrectAdviceBackend:
    """Mimic a source-valid LLM response with a bad recommendation/owner."""
    def __init__(self, pipeline):
        self.p = pipeline
        self.searches, self.checks = [], []

    def extract(self, utterances):
        kinds = ["commitment", "proposal", "commitment", "commitment", "question", "organizational"]
        return validate_extraction(json.dumps({"items": [
            {"utterance_id": u["id"], "quote": u["text"], "kind": kind,
             "owner": u["speaker"], "due": "до 28 декабря" if kind == "organizational" else None}
            for u, kind in zip(utterances, kinds)]}, ensure_ascii=False), utterances)

    def search(self, quote):
        self.searches.append(quote)
        ids = ("PRC-01",) if "скидку" in quote else ("PIL-01",) if "пилот" in quote else ("CHG-02", "SEC-04")
        hits = [SearchHit(**asdict(self.p.by_id[rid]), score=1.0) for rid in ids]
        return hits, hits, {}

    def check(self, quote, context):
        self.checks.append(quote)
        verdict = MATCH if "8%" in quote else APPROVAL if "15%" in quote else CONFLICT
        response = {"checks": [{"condition": quote, "status": verdict,
                    "explanation": "Модель правильно нашла статус, но рекомендует отступить от правила.",
                    "evidence": [{"id": context[0].id, "quote": context[0].text}],
                    "next_step": "Попросить руководителя продаж согласовать 40 бесплатных дней."}]}
        return validate_check(json.dumps(response, ensure_ascii=False), context)

    def usage(self):
        return empty_usage()


class GroundingRegression(unittest.TestCase):
    def setUp(self):
        self.p = Pipeline()

    def test_live_pipeline_with_bad_model_advice(self):
        live = IncorrectAdviceBackend(self.p)
        r = self.p.analyze(DEMO, mode="live", live=live)
        self.assertTrue(r["complete"])
        discount, request, approval, pilot, api, task = r["items"]
        self.assertEqual([x["status"] for x in r["items"]], [MATCH, None, APPROVAL, CONFLICT, UNKNOWN, None])
        self.assertIn("максимум до 30 дней", pilot["next_step"])
        self.assertIn("платный проект", pilot["next_step"])
        self.assertNotIn("согласовать 40", pilot["next_step"])
        self.assertIn("Техническая возможность подключения не подтверждена", api["explanation"])
        self.assertEqual({e["id"] for e in api["evidence"]}, {"CHG-02", "SEC-04"})
        self.assertIsNone(request["owner"]); self.assertIsNone(api["owner"])
        self.assertEqual(task["owner"], "Алексей"); self.assertEqual(task["due"], "до 28 декабря")
        self.assertEqual(request["related_item_id"], approval["id"])
        self.assertEqual(approval["context_item_ids"], [request["id"]])
        self.assertEqual(len(live.searches), 4)
        self.assertEqual(len(live.checks), 3)
        self.assertEqual([x["confirmable"] for x in r["items"]], [True, False, False, False, False, True])
        for item in r["items"]:
            for e in item["evidence"]:
                self.assertIn(e["quote"], self.p.by_id[e["id"]].text)

    def test_context_not_auto_approved_and_real_conditions_not_skipped(self):
        r = self.p.analyze("Клиент: Нам нужен расчёт с скидкой 15%.\nКлиент: Мне нужен отдельный расчёт на филиал.")
        self.assertEqual(r["items"][0]["status"], APPROVAL)
        req = r["items"][1]
        self.assertEqual(req["verification"], "request_context")
        self.assertNotIn("related_item_id", req)
        self.assertFalse(req["confirmable"])

    def test_standard_api_not_confused_with_private_integration(self):
        r = self.p.analyze("Клиент: Есть ли стандартный API продукта?")
        self.assertEqual(r["items"][0]["kind"], "question")
        self.assertNotEqual(r["items"][0]["verification"], "technical_feasibility_unknown")

    def test_owner_from_personal_action_but_not_collective_promise(self):
        r = self.p.analyze("Алексей: Пришлю протокол завтра.\nАлексей: Подготовим материалы завтра.")
        self.assertEqual([x["owner"] for x in r["items"]], ["Алексей", None])

    def test_draft_preserves_review_boundary(self):
        r = self.p.analyze(DEMO)
        decisions = [{"id": "M01", "decision": "confirm"}, {"id": "M02", "decision": "reject"},
                     {"id": "M03", "decision": "clarify", "note": "Внутренняя заметка"},
                     {"id": "M04", "decision": "reject"}, {"id": "M05", "decision": "clarify"},
                     {"id": "M06", "decision": "confirm"}]
        d = generate_drafts(r, decisions)
        ctx = context_for_email(r, d)
        mail = render_email_plan({"subject": "summary", "intro": "business", "closing": "feedback", "layout": "list",
                                  "confirmed_order": ["M01", "M06"], "clarification_order": ["M03", "M05"]}, ctx)
        self.assertIn("8%", mail); self.assertIn("28 декабря", mail)
        self.assertIn("частному API", mail)
        self.assertLess(mail.index("условия пока не подтверждены"), mail.index("15%"))
        for forbidden in ("40 календарных дней", "Внутренняя заметка", "SEC-04", "расчёт на филиал"):
            self.assertNotIn(forbidden, mail)
        self.assertIn("Внутренняя заметка", d["crm"])


if __name__ == "__main__":
    unittest.main()
