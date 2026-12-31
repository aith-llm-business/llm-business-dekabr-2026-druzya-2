"""Fault injection for runtime-only recovery, with no external API calls."""
import json
import threading
import time
import unittest
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import patch

from src.checkpoint3 import BenchmarkError, RateLimitError
from src.retriever import SearchHit
from vektor.assistant import ask
from vektor.contracts import MATCH, UNKNOWN, CONFLICT, validate_extraction
from vektor.live import LiveBackend, RuntimeClient, RunBudget, UncappedRuntimeBudget, RATES, MemoryJournal
from vektor.pipeline import Pipeline, empty_usage
from vektor.runtime_check import validate_single_check


class VectorClient:
    def __init__(self, response):
        self.case_id = 'meeting'
        self.response = response

    def embed(self, texts):
        return [[1.0, float(len(t) % 7 + 1), float(sum(map(ord, t)) % 11 + 1)] for t in texts]

    def chat(self, system, payload):
        if isinstance(self.response, Exception):
            raise self.response
        if self.response == 'zero':
            return json.dumps({f['id']: 0 for f in json.loads(payload)['fragments']})
        return self.response


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = Pipeline()
        self.hit = SearchHit(**asdict(self.pipeline.by_id['PRC-01']), score=1.0)

    def backend(self, client):
        return LiveBackend(SimpleNamespace(fragments=self.pipeline.fragments, cached_retriever=None,
                           lock=threading.Lock(), generator='primary', fallback_generator='backup'), client, None)

    def test_rerank_truncation_and_invalid_grades_fallback(self):
        for response in (BenchmarkError('incomplete_generation'), '{"invalid":4}'):
            with self.subTest(response=response):
                live = self.backend(VectorClient(response))
                selected, candidates, _ = live.search('Скидка 12% для клиента')
                self.assertEqual(live.last_search['method'], 'hybrid_fallback')
                self.assertTrue(selected)
                self.assertEqual(selected, [h for h in candidates if h.score > 0][:5])

    def test_zero_relevance_is_not_a_technical_failure(self):
        live = self.backend(VectorClient('zero'))
        selected, _, _ = live.search('Скидка 12%')
        self.assertEqual(selected, [])
        self.assertEqual(live.last_search['method'], 'hybrid_rerank')

    def test_reranker_quota_is_not_bypassed(self):
        live = self.backend(VectorClient(BenchmarkError('http_429')))
        with self.assertRaisesRegex(BenchmarkError, 'http_429'):
            live.search('Скидка 12%')

    def test_embedding_failure_uses_local_search(self):
        client = VectorClient('zero')
        def broken(_): raise BenchmarkError('http_503')
        client.embed = broken
        live = self.backend(client)
        self.assertEqual(live.prepare_searches(['Скидка 12%']), 0)
        selected, _, _ = live.search('Скидка 12%')
        self.assertTrue(selected)
        self.assertEqual(live.last_search['method'], 'lexical_fallback')

    def test_alternate_model_after_two_incomplete_generations(self):
        good = json.dumps({'status':MATCH, 'explanation':'Есть основание.', 'next_step':'Проверить.',
                           'evidence_ids':['PRC-01']}, ensure_ascii=False)
        calls=[]
        def chat(stage,model,system,payload,max_tokens):
            calls.append((stage,model,max_tokens))
            if len(calls)<=2: raise BenchmarkError('incomplete_generation')
            return good
        live=self.backend(SimpleNamespace(_chat=chat))
        result=live.check('Скидка 8%.',[self.hit])
        self.assertEqual(result['status'],MATCH)
        self.assertEqual([x[:2] for x in calls],[('compliance_generation','primary'),
              ('compliance_generation_retry','primary'),('compliance_generation_fallback','backup')])

    def test_assistant_recovers_truncated_answer_then_validates_backup(self):
        hit=self.hit; calls=[]
        class Fake:
            last_search={'method':'hybrid_fallback','reason':'reranker_error'}
            def search(self,q): return [hit],[hit],{}
            def assistant(self,*args): calls.append('normal'); raise BenchmarkError('incomplete_generation')
            def repair_assistant(self,*args): calls.append('repair'); return '{"status":"answered","claims":[]}'
            def fallback_assistant(self,*args):
                calls.append('backup')
                return json.dumps({'status':'answered','claims':[{'text':'Скидка согласуется.',
                      'evidence':[{'id':hit.id,'quote':hit.text}]}]}, ensure_ascii=False)
            def usage(self): return empty_usage()
        answer=ask('Кто согласует скидку?',{'version':0,'record':None,'materials':[],'messages':[]},
                   self.pipeline.fragments,live=Fake())
        self.assertEqual(answer['status'],'answered')
        self.assertEqual(answer['retrieval']['method'],'hybrid_fallback')
        self.assertEqual(calls,['normal','repair','backup'])
        self.assertEqual(answer['claims'][0]['evidence'][0]['quote'],hit.text)

    def test_fallback_cannot_prove_positive_verdict(self):
        hit=self.hit
        class Fake:
            last_search={'method':'hybrid_fallback','reason':'reranker_error'}
            def extract(self,u):
                return validate_extraction(json.dumps({'items':[{'utterance_id':x['id'],'quote':x['text'],
                    'kind':'commitment','owner':None,'due':None} for x in u]},ensure_ascii=False),u)
            def search(self,q): return [hit],[hit],{}
            def check(self,q,c):
                return validate_single_check(json.dumps({'status':MATCH,'explanation':'Есть основание.',
                   'next_step':'Проверить.','evidence_ids':[hit.id]},ensure_ascii=False),q,c)
            def usage(self): return empty_usage()
        report=self.pipeline.analyze('Менеджер: Предоставим скидку 8%.\nМенеджер: Предоставим скидку 25%.',mode='live',live=Fake())
        self.assertEqual(report['retrieval_fallback_item_ids'],['M01','M02'])
        self.assertEqual([x['status'] for x in report['items']],[UNKNOWN,CONFLICT])
        self.assertFalse(any(x['confirmable'] for x in report['items']))

    def test_runtime_rate_cooldown_does_not_reset_budget(self):
        shared=UncappedRuntimeBudget(); budget=RunBudget(shared)
        client=RuntimeClient('test',RATES,budget,MemoryJournal(),'r','case','model')
        with patch.object(client,'_post_once',side_effect=RateLimitError(90)) as post:
            with self.assertRaises(RateLimitError): client.post('stage','/test',{})
            self.assertEqual(post.call_count,1)
        self.assertTrue(budget.rate_blocked())
        self.assertFalse(shared.stopped.is_set())
        with self.assertRaisesRegex(BenchmarkError,'rate_cooldown'):
            RunBudget(shared).wait_for_slot()
        # Simulate passage of time; no counter/limit reset or paid request.
        with patch('vektor.live.time.perf_counter',return_value=time.perf_counter()+91):
            self.assertFalse(budget.rate_blocked())

    def test_short_transport_retry_is_bounded_long_timeout_not_retried(self):
        for seconds,expected in ((0.1,2),(30,1)):
            with self.subTest(seconds=seconds):
                client=RuntimeClient('test',RATES,RunBudget(UncappedRuntimeBudget()),MemoryJournal(),'r','case','model')
                def once(*args):
                    client.calls.append({'duration_s':seconds})
                    raise BenchmarkError('http_503')
                with patch.object(client,'_post_once',side_effect=once) as post:
                    with self.assertRaisesRegex(BenchmarkError,'http_503'):
                        client.post('stage','/test',{})
                    self.assertEqual(post.call_count,expected)
