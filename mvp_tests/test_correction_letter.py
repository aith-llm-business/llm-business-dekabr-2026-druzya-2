"""Safe customer correction + separate internal risk record."""
import json
import unittest
from vektor.contracts import ContractError
from vektor.drafts import generate_drafts
from vektor.email_plan import context_for_email, validate_email_plan, render_email_plan
from vektor.pipeline import Pipeline


TEXT = ("Алексей: Для головного офиса подтверждаю скидку 8%.\n"
        "Алексей: Для филиала предоставим скидку 15%.\n"
        "Алексей: Предоставим бесплатный пилот на 40 календарных дней.\n"
        "Илья: Можно ли подключить вашу платформу к нашему частному API?\n"
        "Алексей: Пришлю материалы встречи до 28 декабря.")


class CorrectionLetterTests(unittest.TestCase):
    def setUp(self):
        self.report = Pipeline().analyze(TEXT)
        self.decisions = [{"id":"M01","decision":"confirm"}, {"id":"M02","decision":"clarify"},
                          {"id":"M03","decision":"revise","note":"Внутренняя причина"},
                          {"id":"M04","decision":"clarify"}, {"id":"M05","decision":"confirm"}]

    def test_revision_part_of_email_not_commitment(self):
        d = generate_drafts(self.report,self.decisions)
        mail = d["email"]
        self.assertEqual(d["correction_ids"],["M03"])
        self.assertEqual(d["accepted_ids"],["M01","M05"])
        self.assertLess(mail.index("необходимо скорректировать"),mail.index("40 календарных дней подтвердить не можем"))
        self.assertIn("14-дневный пилот",mail); self.assertIn("до 30 календарных дней",mail)
        self.assertIn("платный проект",mail); self.assertNotIn("Предоставим бесплатный пилот на 40",mail)
        self.assertIn("Для филиала скидка 15% пока не согласована",mail)
        self.assertIn("вашему частному API",mail)
        self.assertEqual(mail.count("28 декабря"),1)
        self.assertNotIn("PIL-01",mail); self.assertNotIn("Внутренняя причина",mail)
        self.assertIn("PIL-01",d["crm"]); self.assertIn("Внутренняя причина",d["crm"])

    def test_excluded_or_pending_risk_kept_in_crm(self):
        for selected in ([],[{"id":"M03","decision":"reject"}]):
            d=generate_drafts(self.report,[{"id":"M01","decision":"confirm"}]+selected)
            self.assertEqual(d["omitted_conflict_ids"],["M03"])
            self.assertNotIn("40 календарных дней",d["email"])
            self.assertIn("Противоречия, не включённые в письмо",d["crm"])
            self.assertIn("40 календарных дней",d["crm"])
            self.assertIn("Противоречия вне письма",d["notice"])

    def test_conflict_can_be_only_item_in_letter(self):
        d=generate_drafts(self.report,[{"id":"M03","decision":"revise"}])
        self.assertFalse(d["accepted_ids"])
        self.assertIn("40 календарных дней подтвердить не можем",d["email"])

    def test_forged_revision_rejected(self):
        for mid in ("M01","M02","M04","M05"):
            with self.assertRaises(ContractError):
                generate_drafts(self.report,[{"id":mid,"decision":"revise"}])

    def test_llm_cannot_omit_or_promote_correction(self):
        d=generate_drafts(self.report,self.decisions)
        context=context_for_email(self.report,d)
        plan={"subject":"followup","intro":"business","closing":"feedback","layout":"list",
              "confirmed_order":["M01","M05"],"clarification_order":["M02","M04"],"correction_order":["M03"]}
        mail=render_email_plan(plan,context)
        self.assertIn("40 календарных дней подтвердить не можем",mail)
        for bad in ({**plan,"correction_order":[]}, {**plan,"confirmed_order":["M03","M05"]},
                    {k:v for k,v in plan.items() if k!="correction_order"}):
            with self.assertRaises(ContractError): validate_email_plan(json.dumps(bad),context)
        self.assertNotIn("Внутренняя причина",json.dumps(context,ensure_ascii=False))

    def test_pilot_alternative_requires_policy_text(self):
        item=self.report["items"][2]
        item["evidence"]=[{"id":"PIL-01","quote":"Более длительный пилот оформляется как платный проект."}]
        d=generate_drafts(self.report,[{"id":"M03","decision":"revise"}])
        self.assertNotIn("14-дневный",d["email"])
        self.assertNotIn("до 30 календарных дней",d["email"])
        self.assertIn("в таком виде подтвердить не можем",d["email"])


if __name__ == "__main__": unittest.main()
