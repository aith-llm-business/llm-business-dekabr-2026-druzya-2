"""Product-only throughput changes: same ranking and verdict, bounded concurrency."""
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from types import SimpleNamespace

from src.checkpoint3 import BenchmarkError
from src.retriever import SearchHit
from vektor.contracts import ContractError, MATCH, validate_extraction
from vektor.live import LiveBackend, RunBudget, UncappedRuntimeBudget
from vektor.pipeline import Pipeline, empty_usage
from vektor.runtime_check import validate_single_check


class VectorClient:
    def __init__(self, reject_batch=None):
        self.case_id = "meeting"
        self.embeds = []
        self.reject_batch = reject_batch

    def embed(self, texts):
        self.embeds.append(list(texts))
        if self.case_id and len(texts)>1 and self.reject_batch:
            raise BenchmarkError(self.reject_batch)
        return [[1.0, float(len(t)%7+1), float(sum(map(ord,t))%11+1)] for t in texts]

    def chat(self, system, payload):
        d=json.loads(payload)
        return json.dumps({f["id"]:(i+1)%4 for i,f in enumerate(d["fragments"])})


class SimulatedBackend:
    def __init__(self, pipeline, workers=1, error=None):
        self.parallel_workers = workers
        self.hit = SearchHit(**asdict(pipeline.by_id["PRC-01"]),score=1.0)
        self.lock = threading.Lock()
        self.inflight = self.peak = 0
        self.started, self.prepared, self.merged = [], [], []
        self.abort = False
        self.error = error

    def extract(self, u):
        return validate_extraction(json.dumps({"items":[
            {"utterance_id":x["id"],"quote":x["text"],"kind":"organizational" if "Отправлю" in x["text"] else "commitment",
             "owner":None,"due":None} for x in u]},ensure_ascii=False),u)

    def prepare_searches(self, quotes):
        self.prepared = quotes
        return len(quotes)

    def fork_item(self):
        return self

    def merge_worker(self, worker, item_id):
        self.merged.append(item_id)

    def abort_run(self):
        self.abort = True

    def search(self, q):
        with self.lock:
            self.started.append(q)
            self.inflight += 1
            self.peak = max(self.peak,self.inflight)
        try:
            if self.error and q.startswith("Предоставим скидку 6%"):
                raise self.error
            time.sleep(.025)
            return [self.hit],[self.hit],{}
        finally:
            with self.lock:
                self.inflight -= 1

    def check(self,q,c):
        return validate_single_check(json.dumps({"status":MATCH,"explanation":"Скидка в рамках правила.",
                    "next_step":"Проверить.","evidence_ids":[self.hit.id]},ensure_ascii=False),q,c)

    def usage(self):
        return empty_usage()


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.p=Pipeline()

    def backend(self, client):
        return LiveBackend(SimpleNamespace(fragments=self.p.fragments,cached_retriever=None,
                          lock=threading.Lock(),parallel_workers=3),client,None)

    def test_batched_embeddings_preserve_ranking_and_rule_ids(self):
        quotes=["Предоставим скидку 8%.","Предусмотрим отсрочку 15 дней.","Поддержка 24/7?"]
        serial_client=VectorClient()
        serial=self.backend(serial_client)
        expected=[serial.search(q) for q in quotes]
        batch_client=VectorClient()
        batch=self.backend(batch_client)
        self.assertEqual(batch.prepare_searches(quotes+[quotes[0]]),3)
        actual=[batch.search(q) for q in quotes]
        self.assertEqual([x[:2] for x in actual],[x[:2] for x in expected])
        self.assertEqual(len(serial_client.embeds),4)
        self.assertEqual(len(batch_client.embeds),2)
        self.assertEqual(batch_client.embeds[1],quotes)

    def test_rejected_batch_falls_back_but_rate_limit_does_not(self):
        quotes=["Скидка 8%.","Скидка 15%."]
        client=VectorClient("http_400")
        backend=self.backend(client)
        self.assertEqual(backend.prepare_searches(quotes),0)
        backend.search(quotes[0])
        self.assertEqual(client.embeds[-1],[quotes[0]])
        with self.assertRaisesRegex(BenchmarkError,"http_429"):
            self.backend(VectorClient("http_429")).prepare_searches(quotes)

    def test_parallel_verdicts_equivalent_source_order_and_bounded(self):
        text="\n".join(f"Менеджер: Предоставим скидку {n}%." for n in range(6,12))+"\nМенеджер: Отправлю КП до 12 января 2027 года."
        a,b=SimulatedBackend(self.p),SimulatedBackend(self.p,3)
        serial=self.p.analyze(text,mode="live",live=a)
        parallel=self.p.analyze(text,mode="live",live=b)
        self.assertTrue(serial["complete"] and parallel["complete"])
        self.assertEqual(serial["items"],parallel["items"])
        self.assertEqual(b.peak,3)
        self.assertEqual(len(b.prepared),6)  # organizational action does not invoke RAG
        self.assertEqual(b.merged,[f"M{i:02}" for i in range(1,7)])

    def test_fatal_failure_stops_new_jobs_and_keeps_other_items(self):
        text="\n".join(f"Менеджер: Предоставим скидку {n}%." for n in range(6,12))+"\nМенеджер: Отправлю КП."
        backend=SimulatedBackend(self.p,3,BenchmarkError("http_429"))
        report=self.p.analyze(text,mode="live",live=backend)
        self.assertFalse(report["complete"])
        self.assertTrue(backend.abort)
        self.assertEqual(len(backend.started),3)
        self.assertTrue(set(["M01","M04","M05","M06"])<=set(report["failed_item_ids"]))
        self.assertTrue(report["items"][-1]["confirmable"])

    def test_recoverable_contract_failure_continues_independent_jobs(self):
        text="\n".join(f"Менеджер: Предоставим скидку {n}%." for n in range(6,12))
        backend=SimulatedBackend(self.p,3,ContractError("test error"))
        r=self.p.analyze(text,mode="live",live=backend)
        self.assertEqual(len(backend.started),6)
        self.assertFalse(backend.abort)
        self.assertEqual(r["failed_item_ids"],["M01"])
        self.assertFalse(r["items"][0]["confirmable"])

    def test_question_and_explicit_non_promise_cannot_be_confirmed(self):
        text=("Клиент: А скидку за оплату сразу за год, ещё 5%, можно сверху прибавить?\n"
              "Менеджер: Про индивидуальный коннектор я пока не готов обещать ни цену, ни дату, передам описание команде внедрения.")
        r=self.p.analyze(text,mode="live",live=SimulatedBackend(self.p,3),rules_enabled=False)
        self.assertEqual([i["kind"] for i in r["items"]],["question","proposal"])
        self.assertTrue(all(i["status"]==MATCH for i in r["items"]))
        self.assertFalse(any(i["confirmable"] for i in r["items"]))

    def test_parallel_budget_enforces_call_count_and_cancellation(self):
        budget=RunBudget(UncappedRuntimeBudget(),max_calls=3)
        def reserve(_):
            try:
                budget.reserve(b'{}')
                return True
            except BenchmarkError:
                return False
        with ThreadPoolExecutor(max_workers=10) as pool:
            self.assertEqual(sum(pool.map(reserve,range(10))),3)
        budget.cancelled.set()
        with self.assertRaisesRegex(BenchmarkError,"run_cancelled"):
            budget.wait_for_slot()

    def test_merge_worker_logs_unique_call_ids(self):
        parent=self.backend(VectorClient())
        parent.client.calls=[{"call_number":1,"stage":"meeting_extraction"}]
        worker=SimpleNamespace(client=SimpleNamespace(calls=[{"call_number":1,"stage":"rerank"},{"call_number":2,"stage":"compliance_generation"}]))
        parent.merge_worker(worker,"M01")
        parent.merge_worker(worker,"M02")
        self.assertEqual([x["call_number"] for x in parent.client.calls],list(range(1,6)))
        self.assertEqual([x["item_id"] for x in parent.client.calls[1:]],["M01","M01","M02","M02"])
