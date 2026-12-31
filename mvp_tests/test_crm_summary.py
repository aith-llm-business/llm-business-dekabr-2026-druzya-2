"""Readable CRM note: every finding appears once, including unresolved risks."""
import copy
import unittest

from vektor.crm import build_text, rejection_reason
from vektor.drafts import generate_drafts
from vektor.pipeline import Pipeline


TEXT = ("Менеджер: Подтверждаю скидку 8%.\n"
        "Менеджер: Предоставим скидку 15%.\n"
        "Менеджер: Предоставим бесплатный пилот на 40 календарных дней.\n"
        "Менеджер: Отправлю материалы встречи до 30 декабря 2026.\n"
        "Клиент: Можно ли подключить вашу платформу к нашему частному API?")


class CRMSummaryTest(unittest.TestCase):
    def setUp(self):
        self.report = Pipeline().analyze(TEXT)
        self.report["meeting_manager"] = "vektor-manager"
        self.decisions = [
            {"id":"M01", "decision":"confirm"},
            {"id":"M02", "decision":"clarify"},
            {"id":"M03", "decision":"reject", "note":"Не обещать клиенту"},
            {"id":"M04", "decision":"confirm"},
        ]

    def test_summary_has_one_entry_per_finding(self):
        prior = copy.deepcopy(self.report)
        draft = generate_drafts(self.report, self.decisions)
        text = draft["crm"]
        self.assertIn("Ответственный за встречу: vektor-manager", text)
        for header in ("Подтверждённые договорённости", "Следующие действия", "Риски и открытые вопросы",
                       "Противоречия, не включённые в письмо"):
            self.assertIn(header, text)
        for item in self.report["items"]:
            self.assertEqual(text.count(item["quote"]), 1)
            self.assertIn(item["utterance_id"], text)
        self.assertIn("требует согласования · на уточнении", text)
        self.assertIn("противоречит · исключено из письма", text)
        self.assertIn("ожидает решения", text)
        self.assertIn("Не обещать клиенту", text)
        self.assertIn("PRC-01", text)
        self.assertIn("PIL-01", text)
        self.assertNotIn("Срок: не указан", text)
        self.assertNotIn("Не обещать клиенту", draft["email"])
        self.assertEqual(self.report, prior)
        live_text = build_text({"report": self.report, "decisions": self.decisions, "draft": draft})
        self.assertEqual(live_text, text.replace("черновик для CRM", "Вектор", 1))

    def test_old_unchanged_draft_not_repeated_but_manual_edit_preserved(self):
        older_text = "Прежний длинный автоматически сгенерированный черновик"
        rec = {"report": self.report, "decisions": self.decisions, "draft": {"crm": older_text}, "edits": {"crm": older_text}}
        self.assertNotIn(older_text, build_text(rec))
        rec["edits"]["crm"] = "Ручной комментарий менеджера"
        self.assertIn("Ручной комментарий менеджера", build_text(rec))
        self.assertIn("40 календарных дней", build_text(rec))

    def test_provider_diagnostic_is_classified_not_copied(self):
        self.assertEqual(rejection_reason("Assignment failure: assigned user or team not allowed."), "assignment")
        self.assertEqual(rejection_reason("No parent edit access."), "parent_access")
        self.assertEqual(rejection_reason("raw provider text with a secret"), "unspecified")
        self.assertEqual(rejection_reason(None), "no_status_reason")


if __name__ == "__main__":
    unittest.main()
