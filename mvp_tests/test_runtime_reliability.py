"""Regression tests for isolated, budgeted runtime verification and PDF import."""
import json
import unittest
from dataclasses import asdict
from types import SimpleNamespace
from src.checkpoint3 import BenchmarkError
from src.retriever import SearchHit
from vektor.contracts import ContractError, MATCH, APPROVAL, CONFLICT, UNKNOWN, validate_extraction, parse_transcript
from vektor.runtime_check import validate_single_check
from vektor.runtime_extract import source_segments, validate_selection, MAX_MODEL_SELECTION, MAX_RUNTIME_ITEMS
from vektor.pipeline import Pipeline, empty_usage
from vektor.live import LiveBackend
from vektor.pdf_import import join_transcript_pages
from vektor.drafts import generate_drafts


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.stages = []
        self.systems = []

    def _chat(self, stage, model, system, payload, max_tokens):
        self.stages.append(stage)
        self.systems.append(system)
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.p = Pipeline()
        self.quote = "Подтверждаю скидку 8%."
        self.hit = SearchHit(**asdict(self.p.by_id["PRC-01"]), score=1.0)
        self.good = {"status":MATCH,"explanation":"Скидка в пределах лимита.",
                     "next_step":"Сверить условие.","evidence":[{"id":self.hit.id,"quote":self.hit.text}]}

    def backend(self, *responses):
        c = FakeClient(*responses)
        return LiveBackend(SimpleNamespace(generator="test"),c,None), c

    def raw(self, obj):
        return json.dumps(obj, ensure_ascii=False)

    def test_single_object_and_legacy(self):
        for value in (self.good, {"check":self.good}, {"checks":[{"condition":self.quote, **self.good}]}):
            self.assertEqual(validate_single_check(self.raw(value),self.quote,[self.hit])["status"],MATCH)
        for wrong in ([self.good], {"checks":[]}, {"checks":[self.good,self.good]},
                      {"condition":"чужое условие",**self.good}, {**self.good,"extra":1},
                      {**self.good,"status":"новый статус"}, {**self.good,"evidence":[]},
                      {**self.good,"evidence":[{"id":"PRC-01","quote":"не существующая цитата"}]}):
            with self.subTest(value=str(wrong)[:75]), self.assertRaises(ContractError):
                validate_single_check(self.raw(wrong),self.quote,[self.hit])

    def test_runtime_evidence_ids_resolve_exact_source(self):
        addressed = {k:v for k,v in self.good.items() if k != "evidence"}
        addressed["evidence_ids"] = [self.hit.id]
        result = validate_single_check(self.raw(addressed),self.quote,[self.hit])
        self.assertEqual(result["evidence"][0]["quote"],self.hit.text)
        for ids in (["INVENTED"], [], [None], [self.hit.id]*6):
            with self.subTest(ids=ids), self.assertRaises(ContractError):
                validate_single_check(self.raw({**addressed,"evidence_ids":ids}),self.quote,[self.hit])

    def test_source_selection_resolves_exact_quotes_and_dates(self):
        u = parse_transcript("Менеджер: Понял. Не предоставим скидку 25%.\nМенеджер: Пришлю КП до 12 января 2027 года.")
        segments = source_segments(u)
        llm,c = self.backend(self.raw({"items":[{"segment_id":"S003","kind":"organizational"},
                                                 {"segment_id":"S002","kind":"commitment"}]}))
        items = llm.extract(u)
        self.assertEqual([i["quote"] for i in items],["Не предоставим скидку 25%.","Пришлю КП до 12 января 2027 года."])
        self.assertEqual(items[1]["due"],"до 12 января 2027")
        self.assertEqual(items[1]["owner"],"Менеджер")
        self.assertEqual(items[0]["utterance_id"],"U001")
        self.assertEqual(len(c.stages),1)
        for chosen in ([{"segment_id":"S999","kind":"commitment"}],
                       [{"segment_id":"S002","kind":"invented"}],
                       [{"segment_id":"S002","kind":"commitment","quote":"скидку 5%"}],
                       [{"segment_id":"S002","kind":"commitment"},{"segment_id":"S002","kind":"proposal"}]):
            with self.subTest(chosen=chosen), self.assertRaises(ContractError):
                validate_selection(self.raw({"items":chosen}),segments,u)

    def test_bad_segment_id_is_repaired_once(self):
        u=parse_transcript("Менеджер: Подтверждаю скидку 8%.")
        bad=self.raw({"items":[{"segment_id":"S404","kind":"commitment"}]})
        good=self.raw({"items":[{"segment_id":"S001","kind":"commitment"}]})
        llm,c=self.backend(bad,good)
        self.assertEqual(llm.extract(u)[0]["quote"],self.quote)
        self.assertEqual(c.stages,["meeting_extraction","meeting_extraction_retry"])
        llm,c=self.backend(bad,bad)
        with self.assertRaises(ContractError):
            llm.extract(u)
        self.assertEqual(len(c.stages),2)

    def test_selection_limit_and_order(self):
        u=parse_transcript("\n".join(f"Менеджер: Пришлю документ №{n}." for n in range(1,MAX_MODEL_SELECTION+2)))
        segments=source_segments(u)
        selected=[{"segment_id":s["segment_id"],"kind":"organizational"} for s in segments]
        self.assertEqual(len(validate_selection(self.raw({"items":selected[:-1]}),segments,u)),MAX_MODEL_SELECTION)
        with self.assertRaises(ContractError):
            validate_selection(self.raw({"items":selected}),segments,u)

    def test_omitted_high_impact_candidates_remain_visible(self):
        u=parse_transcript("Клиент: Скидку 5% можно прибавить сверху?\n"
                           "Менеджер: Используем синтетические данные.\n"
                           "Менеджер: К передаче производственных данных вернёмся только после согласования.\n"
                           "Клиент: Спасибо!\nМенеджер: Пришлю КП.")
        segments=source_segments(u)
        items=validate_selection(self.raw({"items":[{"segment_id":segments[-1]["segment_id"],"kind":"organizational"}]}),segments,u)
        self.assertEqual([i["utterance_id"] for i in items],["U001","U002","U003","U005"])
        self.assertEqual([i["kind"] for i in items],["question","proposal","proposal","organizational"])
        self.assertFalse(any(i["owner"] for i in items[:-1]))

    def test_dated_followup_survives_full_model_selection(self):
        lines=[f"Менеджер: Пришлю документ №{n}." for n in range(1,MAX_MODEL_SELECTION+1)]
        lines.extend(["Менеджер: Я отправлю обновлённое коммерческое предложение до 12 января 2027 года.",
                      "Менеджер: Если согласуем, отправлю КП до 13 января 2027 года."])
        u=parse_transcript("\n".join(lines))
        segments=source_segments(u)
        selected=[{"segment_id":s["segment_id"],"kind":"organizational"} for s in segments[:MAX_MODEL_SELECTION]]
        items=validate_selection(self.raw({"items":selected}),segments,u)
        self.assertEqual(len(items),MAX_MODEL_SELECTION+1)
        self.assertLessEqual(len(items),MAX_RUNTIME_ITEMS)
        self.assertEqual(items[-1]["due"],"до 12 января 2027")
        self.assertEqual(items[-1]["kind"],"organizational")
        self.assertNotIn("13 января"," ".join(i["quote"] for i in items))

    def test_conflicting_question_is_not_a_promise_to_correct(self):
        from vektor.task_plan import options_for
        from vektor.email_plan import client_copy
        item={"quote":"Можно включить индивидуальный коннектор бесплатно?","kind":"question","status":CONFLICT}
        self.assertEqual(options_for(item)[0]["kind"],"clarification")
        self.assertIn("вопросу",client_copy(item,"correction"))

    def test_multicheck_repair_is_automatic_and_bounded(self):
        bad = self.raw({"checks":[self.good,self.good]})
        llm, c = self.backend(bad,self.raw(self.good))
        self.assertEqual(llm.check(self.quote,[self.hit])["status"],MATCH)
        self.assertEqual(c.stages,["compliance_generation","compliance_generation_retry"])
        self.assertIn("РОВНО ОДИН JSON-объект",c.systems[0])
        self.assertNotIn("Разделяй независимые условия",c.systems[0])
        llm,c = self.backend(bad,bad)
        with self.assertRaises(ContractError):
            llm.check(self.quote,[self.hit])
        self.assertEqual(len(c.stages),2)

    def test_fake_citation_repaired_or_rejected(self):
        bad = self.raw({**self.good,"evidence":[{"id":"PRC-01","quote":"несуществующая цитата"}]})
        llm,c = self.backend(bad,self.raw(self.good))
        self.assertEqual(llm.check(self.quote,[self.hit])["evidence"][0]["quote"],self.hit.text)
        self.assertEqual(len(c.stages),2)
        llm,c = self.backend(bad,bad)
        with self.assertRaises(ContractError): llm.check(self.quote,[self.hit])

    def test_budget_no_retry_and_no_empty_context_call(self):
        llm,c = self.backend(BenchmarkError("run_budget_exhausted"))
        with self.assertRaises(BenchmarkError): llm.check(self.quote,[self.hit])
        self.assertEqual(len(c.stages),1)
        llm,c=self.backend()
        self.assertEqual(llm.check(self.quote,[])["status"],UNKNOWN)
        self.assertEqual(c.stages,[])

    def test_pdf_running_header_is_not_a_speaker_turn(self):
        pages=["Общий заголовок\nСинтетический документ\n1\nНазвание встречи\nМенеджер: Подтверждаю скидку\n8%.\nКлиент: Спасибо.",
               "Общий заголовок\nСинтетический документ\n2\nМенеджер: Пришлю документы\nзавтра.\nКлиент: Отлично."]
        result=join_transcript_pages(pages)
        self.assertEqual(result.count("Общий заголовок"),1)
        self.assertIn("Клиент: Спасибо.\nМенеджер: Пришлю документы завтра.",result)
        self.assertIn("Менеджер: Подтверждаю скидку 8%.",result)

    def test_standard_support_vs_separate_sla(self):
        r=self.p.analyze("Менеджер: Стандартная техническая поддержка будет доступна круглосуточно, включая выходные.\nМенеджер: Подтверждаю поддержку ночью и в выходные.")
        self.assertEqual([i["status"] for i in r["items"]],[CONFLICT,APPROVAL])

    def test_isolated_error_keeps_safe_items_and_crm(self):
        p=self.p
        class Backend:
            def __init__(self): self.checked=[]
            def extract(self,u):
                return validate_extraction(json.dumps({"items":[{"utterance_id":x["id"],"quote":x["text"],
                    "kind":"organizational" if "Пришлю" in x["text"] else "commitment","owner":None,"due":None}
                    for x in u]},ensure_ascii=False),u)
            def search(self,q):
                hits=[SearchHit(**asdict(p.by_id["PRC-01"]),score=1.0)]
                return hits,hits,{}
            def check(self,q,c):
                self.checked.append(q)
                if "12%" in q or "специальный тариф" in q:
                    raise ContractError("Синтетический сбой контракта.")
                return validate_single_check(json.dumps({"status":MATCH,"explanation":"Допустимо.",
                         "next_step":"Сверить.","evidence":[{"id":"PRC-01","quote":p.by_id["PRC-01"].text}]},ensure_ascii=False),q,c)
            def usage(self): return empty_usage()
        live=Backend()
        r=p.analyze("Менеджер: Предоставим скидку 12%.\nМенеджер: Предоставим специальный тариф.\nМенеджер: Подтверждаю скидку 8%.\nМенеджер: Пришлю материалы завтра.",mode="live",live=live)
        self.assertFalse(r["complete"])
        self.assertTrue(r["extraction_complete"])
        self.assertEqual(r["failed_item_ids"],["M02"])
        self.assertEqual(r["degraded_item_ids"],["M01"])
        self.assertEqual([i["status"] for i in r["items"]],[APPROVAL,None,MATCH,None])
        self.assertEqual([i["confirmable"] for i in r["items"]],[False,False,True,True])
        self.assertEqual(len(live.checked),3)
        self.assertEqual(r["items"][1]["task_options"],[])
        with self.assertRaises(ContractError):
            generate_drafts(r,[{"id":"M02","decision":"confirm"}])
        drafts=generate_drafts(r,[{"id":"M03","decision":"confirm"},{"id":"M04","decision":"confirm"}])
        self.assertIn("8%",drafts["email"])
        self.assertNotIn("специальный тариф",drafts["email"])
        self.assertIn("автопроверка не завершена",drafts["crm"])
        self.assertIn("специальный тариф",drafts["crm"])
        self.assertEqual([x["item_id"] for x in drafts["tasks"]],["M04"])
