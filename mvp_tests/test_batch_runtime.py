import json
import threading
import unittest
from dataclasses import asdict
from types import SimpleNamespace

from mvp_tests.test_parallel_runtime import VectorClient, SimulatedBackend
from src.checkpoint3 import BenchmarkError
from src.retriever import SearchHit
from vektor.assistant import ask, meeting_fact_route
from vektor.contracts import MATCH, UNKNOWN
from vektor.live import LiveBackend
from vektor.pipeline import Pipeline, empty_usage
from vektor.runtime_batch import SearchOutcome
from vektor.runtime_check import validate_single_check


QUOTES = {"M01":"Предоставим скидку 8%.","M02":"Предусмотрим отсрочку 15 дней.","M03":"Поддержка 24/7?"}


class BatchClient(VectorClient):
    def __init__(self, fault=None):
        super().__init__(); self.calls=[]; self.fault=fault

    def chat(self,system,payload):
        self.calls.append({"stage":"rerank"})
        return super().chat(system,payload)

    def _chat(self,stage,model,system,payload,max_tokens):
        self.calls.append({"stage":stage})
        data=json.loads(payload)
        if self.fault=="rate": raise BenchmarkError("http_429")
        if stage=="rerank_batch":
            out={i:{rid:(n+1)%4 for n,rid in enumerate(v["candidate_ids"])} for i,v in data["items"].items()}
        elif stage=="compliance_batch":
            out={i:self.verdict(v["fragment_ids"][0]) for i,v in data["items"].items()}
            if self.fault=="wrong_source": out["M02"]["evidence_ids"]=["PRC-01"]
            if self.fault in {"question_unknown","question_unknown_rate"}: out["M03"]={"status":UNKNOWN,"explanation":"Вопрос клиента.","next_step":"Уточнить.","evidence_ids":[]}
        else:
            if self.fault=="question_unknown_rate": raise BenchmarkError("http_429")
            return json.dumps(self.verdict(data["fragments"][0]["id"]))
        if self.fault=="missing": out.pop("M02",None)
        return json.dumps(out)

    @staticmethod
    def verdict(rid):
        return {"status":MATCH,"explanation":"Проверено по правилу.","next_step":"Уточнить.","evidence_ids":[rid]}


class BatchTests(unittest.TestCase):
    def setUp(self): self.p=Pipeline()

    def backend(self,fault=None):
        return LiveBackend(SimpleNamespace(fragments=self.p.fragments,cached_retriever=None,lock=threading.Lock(),parallel_workers=3,fast_pipeline=True,generator="fake",fallback_generator="fake"),BatchClient(fault),None)

    def test_ranking_equal_to_independent_and_calls_reduced(self):
        a,b=self.backend(),self.backend()
        a.prepare_searches(list(QUOTES.values()));b.prepare_searches(list(QUOTES.values()))
        expected={i:a.search(q)[:2] for i,q in QUOTES.items()}
        actual=b.search_batch(QUOTES)
        self.assertEqual({i:(v.selected,v.candidates) for i,v in actual.items()},expected)
        self.assertEqual([c["stage"] for c in b.client.calls],["rerank_batch"])

    def test_missing_ranking_only_one_retry(self):
        b=self.backend("missing");b.prepare_searches(list(QUOTES.values()))
        result=b.search_batch(QUOTES)
        self.assertTrue(all(isinstance(r,SearchOutcome) for r in result.values()))
        self.assertEqual([c["stage"] for c in b.client.calls],["rerank_batch","rerank"])
        self.assertEqual(b.client.calls[-1]["item_ids"],["M02"])

    def test_cross_source_check_only_one_retry(self):
        b=self.backend("wrong_source")
        rules=[SearchHit(**asdict(f),score=1.0) for f in self.p.fragments if f.id!="PRC-01"][:3]
        items={i:(q,[hit]) for (i,q),hit in zip(QUOTES.items(),rules)}
        result=b.check_batch(items)
        self.assertEqual([result[i]["evidence"][0]["id"] for i in QUOTES], [h.id for h in rules])
        self.assertEqual([c["stage"] for c in b.client.calls],["compliance_batch","compliance_generation"])
        self.assertEqual(b.client.calls[-1]["item_ids"],["M02"])

    def test_fatal_error_is_not_retried(self):
        b=self.backend("rate");b.prepare_searches(list(QUOTES.values()))
        result=b.search_batch(QUOTES)
        self.assertTrue(all(isinstance(r,BenchmarkError) for r in result.values()))
        self.assertEqual(len(b.client.calls),1)

    def test_unknown_question_with_direct_rule_is_rechecked(self):
        b=self.backend("question_unknown")
        hits=[SearchHit(**asdict(f),score=1.0) for f in self.p.fragments[:3]]
        items={i:(q,[hit]) for (i,q),hit in zip(QUOTES.items(),hits)}
        result=b.check_batch(items)
        self.assertEqual(result["M03"]["status"],MATCH)
        self.assertEqual([c["stage"] for c in b.client.calls],["compliance_batch","compliance_generation"])
        self.assertEqual(b.client.calls[-1]["item_ids"],["M03"])

    def test_optional_recheck_failure_keeps_conservative_verdict(self):
        b=self.backend("question_unknown_rate")
        hits=[SearchHit(**asdict(f),score=1.0) for f in self.p.fragments[:3]]
        items={i:(q,[hit]) for (i,q),hit in zip(QUOTES.items(),hits)}
        result=b.check_batch(items)
        self.assertEqual(result["M03"]["status"],UNKNOWN)
        self.assertEqual(result["M03"]["evidence"],[])
        self.assertEqual(len(b.client.calls),2)

    def test_group_replays_same_guard_and_verdict(self):
        class BatchSim(SimulatedBackend):
            fast_pipeline=True
            def search_batch(self,queries):
                return {i:SearchOutcome(*self.search(q),{"method":"hybrid_rerank","reason":None}) for i,q in queries.items()}
            def check_batch(self,items): return {i:self.check(q,c) for i,(q,c) in items.items()}
        text="\n".join(f"Менеджер: Предоставим скидку {n}%." for n in (6,8,12,18))
        a=self.p.analyze(text,mode="live",live=SimulatedBackend(self.p))
        b=self.p.analyze(text,mode="live",live=BatchSim(self.p,3))
        self.assertTrue(b["complete"])
        self.assertEqual(b["runtime_strategy"],"batch")
        self.assertEqual(a["items"],b["items"])


class RouteTests(unittest.TestCase):
    def test_route_and_fallback(self):
        text="Менеджер: Отправлю коммерческое предложение до 12 января 2027 года."
        p=Pipeline(); report=p.analyze(text)
        snapshot={"record":{"transcript":text,"decisions":[],"report":report},"messages":[],"materials":[],"version":1}
        q="Когда менеджер обязался отправить коммерческое предложение?"
        self.assertTrue(meeting_fact_route(q,snapshot))
        self.assertFalse(meeting_fact_route("Когда можно предоставить скидку по регламенту?",snapshot))
        self.assertFalse(meeting_fact_route("Когда это нужно отправить?",snapshot))
        class Fake:
            fast_pipeline=True
            def __init__(self,refuse=False): self.searches=0;self.answers=0;self.refuse=refuse
            def search(self,q): self.searches+=1;self.last_search={"method":"hybrid_rerank","reason":None}; return p.fragments[:1],[],{}
            def assistant(self,s,payload):
                self.answers+=1
                if self.refuse and self.answers==1: return '{"status":"insufficient","claims":[]}'
                source=json.loads(payload)["sources"][0]
                return json.dumps({"status":"answered","claims":[{"text":"Цитата источника.","evidence":[{"id":source["id"],"quote":source["text"][:60]}]}]})
            def usage(self): return empty_usage()
        a=Fake();result=ask(q,snapshot,p.fragments,live=a)
        self.assertEqual(result["status"],"answered");self.assertEqual(a.searches,0)
        self.assertEqual(result["retrieval"]["method"],"meeting_context")
        b=Fake(True);result=ask(q,snapshot,p.fragments,live=b)
        self.assertEqual(result["status"],"answered");self.assertEqual(b.searches,1);self.assertEqual(b.answers,2)
