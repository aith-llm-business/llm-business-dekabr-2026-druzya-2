import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mvp_tests.test_parallel_runtime import VectorClient, SimulatedBackend
from mvp_tests.test_batch_runtime import BatchClient, QUOTES
from vektor.contracts import ContractError, parse_transcript
from vektor.index_cache import load_index, save_index
from vektor.live import LiveBackend, LiveFactory
from vektor.pipeline import Pipeline
from vektor.runtime_batch import SearchOutcome
from vektor.runtime_extract import source_segments, validate_selection, MAX_RUNTIME_ITEMS
from vektor.webapp import App


class LatencyProfileTests(unittest.TestCase):
    def setUp(self):
        self.p=Pipeline()

    def backend(self,path=None,optimized=True,client=None):
        factory=SimpleNamespace(fragments=self.p.fragments, cached_retriever=None, lock=threading.Lock(),
            parallel_workers=3, fast_pipeline=True, optimized_pipeline=optimized, batch_size=4 if optimized else 3,
            index_cache_path=path, generator='fake', fallback_generator='fake')
        return LiveBackend(factory,client or VectorClient(),None)

    def test_persistent_index_exact_ranking_and_no_query_storage(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'index.json'
            text='Предоставим скидку 8%.'
            baseline=self.backend(optimized=False); baseline.prepare_searches([text]); expected=baseline.search(text)[:2]
            first=self.backend(path); first.prepare_searches([text]); self.assertEqual(first.search(text)[:2],expected)
            self.assertEqual(first.index_source,'remote')
            self.assertEqual(len(first.client.embeds),2)
            second=self.backend(path); second.prepare_searches([text]); self.assertEqual(second.search(text)[:2],expected)
            self.assertEqual(second.index_source,'disk')
            self.assertEqual(second.client.embeds,[[text]])
            self.assertNotIn(text,path.read_text(encoding='utf8'))
            self.assertEqual(set(json.loads(path.read_text(encoding='utf8'))),{'metadata','vectors','checksum'})
            # A third request in the same process must not read/rebuild the disk cache.
            third=LiveBackend(second.factory,VectorClient(),None);third.prepare_searches([text])
            self.assertEqual(third.index_source,'memory');self.assertEqual(third.client.embeds,[[text]])

    def test_changed_or_corrupt_cache_rebuilds_without_accepting_invalid_vectors(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'index.json';first=self.backend(path);first.prepare_searches(['Скидка 8%.'])
            self.assertIsNotNone(load_index(path,self.p.fragments))
            self.assertIsNone(load_index(path,[replace(self.p.fragments[0],text='Новое правило.'),*self.p.fragments[1:]]))
            data=json.loads(path.read_text(encoding='utf8'));data['vectors'][0][0]+=1
            path.write_text(json.dumps(data),encoding='utf8')
            self.assertIsNone(load_index(path,self.p.fragments))
            b=self.backend(path);b.prepare_searches(['Скидка 8%.']);self.assertEqual(b.index_source,'remote')
            self.assertEqual(len(b.client.embeds),2)
            self.assertFalse(save_index(path,self.p.fragments,[[float('nan')]]*len(self.p.fragments)))
            self.assertIsNotNone(load_index(path,self.p.fragments))

    def test_compact_selection_preserves_quote_and_rejects_unknown_duplicate_ids(self):
        utterances=parse_transcript('Менеджер: Привет. Не предоставим скидку 25%.\nМенеджер: Пришлю КП до 12 января 2027 года.\nКлиент: А скидку 5% можно прибавить сверху?')
        segments=source_segments(utterances)
        old={'items':[{'segment_id':'S002','kind':'commitment'},{'segment_id':'S003','kind':'organizational'}]}
        new={'items':{'S002':'commitment','S003':'organizational'}}
        expected=validate_selection(json.dumps(old),segments,utterances)
        self.assertEqual(validate_selection(json.dumps(new),segments,utterances,compact=True),expected)
        self.assertEqual(validate_selection(json.dumps(old),segments,utterances,compact=True),expected)
        self.assertEqual(len(expected),3)  # explicit risk candidate still recovered
        for raw in ('{"items":{"S999":"commitment"}}','{"items":{"S002":"invented"}}',
                    '{"items":{"S002":"commitment","S002":"proposal"}}','{"items":{},"other":1}'):
            with self.subTest(raw=raw),self.assertRaises(ContractError): validate_selection(raw,segments,utterances,compact=True)
        many=parse_transcript('\n'.join(f'Менеджер: Пришлю документ {n}.' for n in range(1,MAX_RUNTIME_ITEMS+2)))
        seg=source_segments(many); mapping={s['segment_id']:'organizational' for s in seg}
        self.assertEqual(len(validate_selection(json.dumps({'items':dict(list(mapping.items())[:MAX_RUNTIME_ITEMS])}),seg,many,compact=True)),MAX_RUNTIME_ITEMS)
        with self.assertRaises(ContractError): validate_selection(json.dumps({'items':mapping}),seg,many,compact=True)

    def test_four_item_batch_same_ranking_and_independent_source_validation(self):
        queries={**QUOTES,'M04':'Подтверждаю скидку 12%.'}
        a=self.backend(optimized=False,client=BatchClient());b=self.backend(client=BatchClient())
        a.prepare_searches(list(queries.values()));b.prepare_searches(list(queries.values()))
        expected={i:a.search(q)[:2] for i,q in queries.items()};actual=b.search_batch(queries)
        self.assertEqual({i:(r.selected,r.candidates) for i,r in actual.items()},expected)
        self.assertEqual([r['stage'] for r in b.client.calls],['rerank_batch'])
        with self.assertRaises(ValueError): a.search_batch(queries)

    def test_group_of_four_preserves_pipeline_guards_and_report_order(self):
        class OptimizedSim(SimulatedBackend):
            fast_pipeline=True;optimized_pipeline=True;batch_size=4
            def search_batch(self,queries):
                return {i:SearchOutcome(*self.search(q),{'method':'hybrid_rerank','reason':None}) for i,q in queries.items()}
            def check_batch(self,items): return {i:self.check(q,c) for i,(q,c) in items.items()}
        text='\n'.join(f'Менеджер: Предоставим скидку {n}%.' for n in (6,8,12,18,21))
        baseline=self.p.analyze(text,mode='live',live=SimulatedBackend(self.p))
        candidate=self.p.analyze(text,mode='live',live=OptimizedSim(self.p,3))
        self.assertEqual(candidate['runtime_strategy'],'optimized');self.assertTrue(candidate['complete'])
        self.assertEqual(candidate['items'],baseline['items'])

    def test_eleven_checked_items_use_three_groups_instead_of_four(self):
        class Counted(SimulatedBackend):
            fast_pipeline=True
            def __init__(self,p,size):
                super().__init__(p,3);self.batch_size=size;self.optimized_pipeline=size==4
                self.search_groups=[];self.check_groups=[]
            def search_batch(self,queries):
                self.search_groups.append(len(queries))
                return {i:SearchOutcome(*self.search(q),{'method':'hybrid_rerank','reason':None}) for i,q in queries.items()}
            def check_batch(self,items):
                self.check_groups.append(len(items));return {i:self.check(q,c) for i,(q,c) in items.items()}
        text='\n'.join(f'Менеджер: Предоставим скидку {n}%.' for n in range(1,12))
        old,new=Counted(self.p,3),Counted(self.p,4)
        a=self.p.analyze(text,mode='live',live=old);b=self.p.analyze(text,mode='live',live=new)
        self.assertEqual(a['items'],b['items'])
        self.assertEqual(sorted(old.search_groups),[2,3,3,3]);self.assertEqual(sorted(new.search_groups),[3,4,4])
        self.assertEqual(len(old.check_groups),4);self.assertEqual(len(new.check_groups),3)

    def test_profile_is_opt_in_and_explicit_fast_disables_it(self):
        with tempfile.TemporaryDirectory() as root, patch.dict('os.environ',{'MVP_OPTIMIZED_PIPELINE':'1'}):
            optimized=App(runtime=Path(root)/'a',auth_required=False,public=False,crm_config={'MVP_CRM_MODE':'demo'})
            baseline=App(runtime=Path(root)/'b',auth_required=False,public=False,fast_pipeline=True,crm_config={'MVP_CRM_MODE':'demo'})
            self.assertTrue(optimized.factory.optimized_pipeline);self.assertTrue(optimized.factory.fast_pipeline)
            self.assertEqual(optimized.factory.batch_size,4)
            self.assertFalse(baseline.factory.optimized_pipeline);self.assertEqual(baseline.factory.batch_size,3)


if __name__=='__main__': unittest.main()
