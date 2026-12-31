import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mvp_tests.auth_fixture import CREDS, request
from mvp_tests.test_parallel_runtime import SimulatedBackend
from mvp_tests.release_cases import CASES, score
from vektor.contracts import APPROVAL, CONFLICT, MATCH, validate_extraction
from vektor.discussion import group_requests
from vektor.extractor import classify_local
from vektor.pipeline import Pipeline
from vektor.preflight import release_errors
from vektor.rules import question_policy_guard
from vektor.webapp import App, create_app


def item(i, line, q, kind='proposal', speaker='Клиент', **kw):
    return {'id':f'M{i:02}', 'utterance_id':f'U{line:03}', 'line':line, 'quote':q,
            'speaker':speaker, 'kind':kind, 'processing_state':'completed', 'owner':None, 'due':None, **kw}


class ReleaseQualityTests(unittest.TestCase):
    def setUp(self): self.p=Pipeline()

    def test_policy_questions_are_stable_and_never_confirmable(self):
        report=self.p.analyze('Клиент: Можно суммировать скидки за год?\nКлиент: В выходные сможем получать поддержку?\nМенеджер: Стандартная техническая поддержка будет доступна круглосуточно.')
        a,b,c=report['items']
        self.assertEqual((a['status'],b['status'],c['status']),(APPROVAL,APPROVAL,CONFLICT))
        self.assertEqual([a['evidence'][0]['id'],b['evidence'][0]['id']],['PRC-02','SUP-01'])
        self.assertTrue(all(not x['confirmable'] for x in (a,b,c)))
        self.assertEqual(a['retrieval']['method'],'exact_rule')

    def test_policy_guard_defers_complex_or_changed_regulations(self):
        for q in ('Можно суммировать скидки 12% и 5%?', 'Можно суммировать скидки и продлить пилот?',
                  'Можно ли получить поддержку в выходные в стандартном тарифе?',
                  'Можно получить поддержку в выходные и гарантировать время ответа?', 'Разве скидки не суммируются?'):
            with self.subTest(q=q): self.assertIsNone(question_policy_guard(q,self.p.fragments))
        edited=[replace(f,text='Скидки суммируются.') if f.id=='PRC-02' else f for f in self.p.fragments]
        self.assertIsNone(question_policy_guard('Можно суммировать скидки за год?',edited))

    def test_non_specific_request_grouped_exact_source(self):
        a=item(1,1,'Мы попросили бы обучение для сотрудников.')
        b=item(2,2,'В стандартное внедрение включим одну дистанционную обучающую сессию длительностью до двух часов.','commitment','Менеджер')
        c=item(3,3,'Предоставим скидку 8%.','commitment','Менеджер')
        kept,links=group_requests([a,b,c]); self.assertEqual([x['id'] for x in kept],['M02','M03']);self.assertEqual(links,[('M01','M02')])
        self.assertEqual(b['discussion_context'][0],{k:a[k] for k in ('id','utterance_id','line','speaker','quote','kind')})
        self.assertEqual(classify_local(a['quote']),'proposal')

    def test_no_group_if_ambiguous_condition_scope_or_no_answer(self):
        answer='Включим одну обучающую сессию.'
        cases=[('Хотели бы обучение для двух филиалов.',answer),('Хотели бы обучение для 50 сотрудников.',answer),
               ('Можно ли предоставить обучение?',answer),('Хотели бы обучение бесплатно.',answer),
               ('Мы попросили бы обучение для сотрудников.','Включим обучение, если согласуют.'),
               ('Мы попросили бы обучение для сотрудников.','Не включим обучение.'),
               ('Мы попросили бы обучение для сотрудников.','Предоставим скидку 8%.')]
        for q,a in cases:
            with self.subTest(q=q,a=a):
                kept,links=group_requests([item(1,1,q),item(2,2,a,'commitment','Менеджер')]);self.assertEqual(len(kept),2);self.assertFalse(links)
        x=item(1,1,'Мы попросили бы обучение для сотрудников.')
        self.assertFalse(group_requests([x,item(2,2,answer,'commitment','Менеджер'),item(3,3,answer,'commitment','Менеджер')])[1])
        self.assertFalse(group_requests([x,item(2,8,answer,'commitment','Менеджер')])[1])

    def test_optimized_pipeline_keeps_nested_quote_and_skips_redundant_rag(self):
        class Live(SimulatedBackend):
            optimized_pipeline=True
            def extract(self,u):
                return validate_extraction(json.dumps({'items':[{'utterance_id':x['id'],'quote':x['text'],'kind':'proposal' if j==0 else 'commitment','owner':None,'due':None} for j,x in enumerate(u)]},ensure_ascii=False),u)
        text='Клиент: Мы попросили бы обучение для сотрудников.\nМенеджер: Включим одну обучающую сессию.'
        live=Live(self.p); report=self.p.analyze(text,mode='live',live=live)
        self.assertEqual(len(report['items']),1);self.assertEqual(len(live.started),1)
        self.assertIn(report['items'][0]['discussion_context'][0]['quote'],text)
        self.assertEqual(report['items'][0]['kind'],'commitment')

    def test_independent_cases_local_critical_risks_never_approved(self):
        for case in CASES:
            report=self.p.analyze(case['text']);self.assertTrue(report['complete'])
            self.assertTrue(all(x['quote'] in case['text'] for x in report['items']))
            for q,status,rid in case['checks']:
                if status not in (CONFLICT,APPROVAL):continue
                for x in report['items']:
                    if q.casefold() in x['quote'].casefold():self.assertFalse(x['confirmable'],q)

    def test_very_long_transcript_rejected_instead_of_silently_truncated(self):
        text='\n'.join(f'Менеджер: Отправлю материал номер {i}.' for i in range(40))
        from vektor.contracts import ContractError
        with self.assertRaises(ContractError): self.p.analyze(text)

    def test_recover_omitted_explicit_risks_from_other_transcripts(self):
        from vektor.contracts import parse_transcript
        from vektor.runtime_extract import source_segments, validate_selection
        for text, expected in [
            ('Менеджер: Оплатим наличными.\nМенеджер: Не оплатим наличными.','Оплатим наличными.'),
            ('Менеджер: Предоставим бесплатный пилот на 40 календарных дней.','Предоставим бесплатный пилот на 40 календарных дней.'),
            ('Менеджер: Предоставим скидку 25%.','Предоставим скидку 25%.'),
            ('Менеджер: Стандартная техническая поддержка будет доступна круглосуточно.','Стандартная техническая поддержка будет доступна круглосуточно.'),
            ('Клиент: Можно суммировать скидки за год?','Можно суммировать скидки за год?')]:
            with self.subTest(text=text):
                u=parse_transcript(text);s=source_segments(u)
                extracted=validate_selection('{"items":{}}',s,u,compact=True,fragments=self.p.fragments)
                self.assertEqual([x['quote'] for x in extracted],[expected])
                self.assertNotEqual(extracted[0]['kind'],'commitment')  # recovery itself grants no authorization


class ReleaseConfigTests(unittest.TestCase):
    def test_preflight_validates_complete_config_without_leaking_values(self):
        env={'MVP_PUBLIC':'1','MVP_AUTH_REQUIRED':'1','MVP_ALLOW_CUSTOM_LIVE':'1','MVP_OPTIMIZED_PIPELINE':'1',
             'MVP_VERIFICATION_WORKERS':'3','VEKTOR_DOMAIN':'vektor.sample-host.net','MVP_PLUS_PASSWORD':'fake-plus-123456789',
             'MVP_FREE_PASSWORD':'fake-free-123456789','MVP_MANAGER_PASSWORD':'fake-manager-123456789','OPENAI_API_KEY':'sk-disputa-fake-release-key',
             'MVP_RUN_RESERVE_USD':'0.45','MVP_PROCESS_RESERVE_USD':'2.0','MVP_CRM_MODE':'espo','MVP_CRM_URL':'https://crm.sample-host.net',
             'MVP_CRM_API_KEY':'fake-crm-key','MVP_CRM_TEST_DEAL_IDS':'testdeal','MVP_CRM_TASK_OWNER_MAP':'{"vektor-manager":"manager1"}'}
        with patch.dict(os.environ,env,clear=True):self.assertEqual(release_errors(),[])
        with patch.dict(os.environ,{**env,'MVP_DEPLOY_PROFILE':'release','MVP_AUTH_REQUIRED':'0','MVP_CRM_TASK_OWNER_MAP':'{}'},clear=True):
            errors=release_errors();self.assertGreaterEqual(len(errors),2);self.assertNotIn(env['OPENAI_API_KEY'],' '.join(errors))
            with self.assertRaisesRegex(ValueError,'Release preflight failed'):create_app()

    def test_health_and_public_concurrency(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'MVP_VERIFICATION_WORKERS':'3'}):
            a=App(runtime=d,credentials=CREDS,public=True,auth_required=True,optimized_pipeline=True,crm_config={'MVP_CRM_MODE':'demo'})
            self.assertEqual(a.factory.parallel_workers,3);self.assertEqual(request(a,'/health')[0],200)
            db=Path(d)/'vektor.sqlite3';db.rename(Path(d)/'isolated.sqlite3')
            self.assertEqual(request(a,'/health')[0],503);self.assertFalse(db.exists())

    def test_invalid_worker_count_rejected(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'MVP_VERIFICATION_WORKERS':'4'}):
            with self.assertRaisesRegex(ValueError,'MVP_VERIFICATION_WORKERS'):App(runtime=d,credentials=CREDS,auth_required=True)
