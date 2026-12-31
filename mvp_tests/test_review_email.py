import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from vektor.contracts import ContractError
from vektor.drafts import generate_drafts
from vektor.email_plan import context_for_email, validate_email_plan, render_email_plan
from vektor.pipeline import Pipeline, empty_usage
from vektor.webapp import App
from mvp_tests.auth_fixture import CREDS, login
from src.checkpoint3 import BenchmarkError


TEXT = ('Менеджер: Подтверждаю скидку 8%.\n'
        'Менеджер: Предоставим скидку 15%.\n'
        'Менеджер: Предоставим скидку 25%.\n'
        'Клиент: Сколько стоит лицензия в регионе?\n'
        'Менеджер: Пришлю протокол завтра.')
DECISIONS = [{'id': 'M01', 'decision': 'confirm', 'note': 'СЕКРЕТНАЯ ЗАМЕТКА', 'owner': 'NEW 55%'},
             {'id': 'M02', 'decision': 'clarify'}, {'id': 'M03', 'decision': 'reject'},
             {'id': 'M05', 'decision': 'override', 'override_reason': 'ВНУТРЕННЕЕ ОСНОВАНИЕ'}]
PLAN = {'subject': 'followup', 'intro': 'business', 'closing': 'feedback', 'layout': 'paragraphs',
        'confirmed_order': ['M05', 'M01'], 'clarification_order': ['M02']}


class EmailPlanTests(unittest.TestCase):
    def setUp(self):
        self.report = Pipeline().analyze(TEXT)
        self.drafts = generate_drafts(self.report, DECISIONS)
        self.context = context_for_email(self.report, self.drafts)

    def test_only_reviewed_public_facts(self):
        self.assertEqual(self.drafts['rejected_ids'], ['M03'])
        self.assertEqual(self.drafts['pending_ids'], ['M04'])
        serialized = json.dumps(self.context, ensure_ascii=False)
        for forbidden in ('25%', 'СЕКРЕТНАЯ ЗАМЕТКА', 'NEW 55%', 'ВНУТРЕННЕЕ ОСНОВАНИЕ', 'M03', 'M04', 'evidence', 'status'):
            self.assertNotIn(forbidden, serialized)
        self.assertIn('15%', serialized)
        self.assertIn('NEW 55%', self.drafts['crm'])

    def test_safe_composition(self):
        plan = validate_email_plan(json.dumps(PLAN), self.context)
        mail = render_email_plan(plan, self.context)
        self.assertIn('Тема: По итогам нашей встречи', mail)
        self.assertLess(mail.index('Пришлю протокол'), mail.index('8%'))
        self.assertLess(mail.index('условия пока не подтверждены'), mail.index('15%'))
        self.assertNotIn('25%', mail)
        self.assertNotIn('55%', mail)
        self.assertNotIn('ВНУТРЕННЕЕ', mail)

    def test_invalid_plan_rejected(self):
        for key, value in [('confirmed_order', ['M05', 'M02']), ('confirmed_order', ['M01', 'M01']),
                           ('clarification_order', []), ('confirmed_order', ['M05', 'M03']),
                           ('intro', 'Скидка 100%'), ('subject', {}), ('layout', 'freeform'),
                           ('clarification_order', [['M02']]), ('closing', 'неизвестно')]:
            with self.subTest(key=key, value=value):
                bad = {**PLAN, key: value}
                with self.assertRaises(ContractError): validate_email_plan(json.dumps(bad), self.context)
        for bad in ({**PLAN, 'body': 'Произвольный текст'}, {k: v for k, v in PLAN.items() if k != 'closing'}):
            with self.assertRaises(ContractError): validate_email_plan(json.dumps(bad), self.context)

    def test_clarification_only(self):
        d = generate_drafts(self.report, [{'id': 'M02', 'decision': 'clarify'}])
        ctx = context_for_email(self.report, d)
        mail = render_email_plan({**PLAN, 'confirmed_order': []}, ctx)
        self.assertIn('условия пока не подтверждены', mail)
        self.assertNotIn('согласованы следующие пункты', mail)


class DraftEndpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.app = App(public=False, credentials=CREDS, runtime=tmp.name)
        self.auth=login(self.app)
        self.report = self.req('/api/analyze', {'text': TEXT, 'mode': 'local', 'synthetic': True})[1]
        self.backend = Mock()
        self.backend.usage.return_value = {**empty_usage(), 'model': 'mock', 'call_count': 1, 'cost_usd': .001, 'reserved_usd': .01}
        self.backend.email_plan.return_value = PLAN
        self.app.factory.configured = Mock(return_value=True)
        self.app.factory.create = Mock(return_value=self.backend)

    def req(self, path, body):
        raw = json.dumps(body, ensure_ascii=False).encode()
        env = {'PATH_INFO':path, 'REQUEST_METHOD':'POST', 'CONTENT_TYPE':'application/json', 'CONTENT_LENGTH':str(len(raw)), 'HTTP_HOST':'localhost:8765', 'wsgi.input':io.BytesIO(raw),**self.auth}
        state = []
        data = b''.join(self.app(env, lambda s,h: state.append(s)))
        return int(state[0].split()[0]), json.loads(data)

    def draft(self, mode='llm', decisions=DECISIONS):
        result=self.req('/api/drafts', {'review_token':self.report['review_token'], 'version':self.report['version'], 'decisions':decisions, 'email_mode':mode})
        if result[0]==200:self.report['version']=result[1]['version']
        return result

    def test_live_email_success_and_separate_usage(self):
        status, d = self.draft()
        self.assertEqual(status, 200)
        self.assertEqual(d['email_generation']['mode'], 'llm')
        self.assertEqual(d['email_generation']['usage']['call_count'], 1)
        self.assertIn('По итогам нашей встречи', d['email'])
        self.assertEqual(self.backend.email_plan.call_args.args[0], context_for_email(self.report, d))
        log = [json.loads(x) for x in (self.runtime/'events.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([x['call_count'] for x in log], [0, 1])
        self.assertNotIn('СЕКРЕТНАЯ', json.dumps(log, ensure_ascii=False))
        self.assertEqual(log[1]['review']['pending_ids'], ['M04'])

    def test_template_uses_no_api(self):
        status, d = self.draft('template')
        self.assertEqual(status, 200); self.assertEqual(d['email_generation']['mode'], 'template')
        self.app.factory.create.assert_not_called()

    def test_invalid_plan_fallback_and_usage(self):
        self.backend.email_plan.return_value = {**PLAN, 'intro':'Гарантируем скидку 100%'}
        status, d = self.draft()
        self.assertEqual(status, 200); self.assertEqual(d['email_generation']['mode'], 'fallback')
        self.assertNotIn('100%', d['email']); self.assertEqual(d['email_generation']['usage']['call_count'], 1)

    def test_gateway_error_fallback(self):
        self.backend.email_plan.side_effect = BenchmarkError('http_429')
        status, d = self.draft()
        self.assertEqual(status, 200); self.assertEqual(d['email_generation']['mode'], 'fallback')
        self.assertIn('429', d['email_generation']['reason'])

    def test_disabled_gateway_and_public_restriction(self):
        self.app.factory.configured.return_value = False
        self.assertEqual(self.draft()[1]['email_generation']['mode'], 'fallback')
        self.app.factory.configured.return_value = True
        record=self.app.store.get('demo-plus',self.report['review_token'])
        record['report']['draft_llm_allowed']=False
        with self.app.store.connect() as db:db.execute('UPDATE meetings SET report=? WHERE id=?',(json.dumps(record['report']),self.report['review_token']))
        self.assertEqual(self.draft()[1]['email_generation']['mode'], 'fallback')
        self.app.factory.create.assert_not_called()

    def test_review_guard_before_llm(self):
        status, _ = self.draft(decisions=[{'id':'M03','decision':'confirm'}])
        self.assertEqual(status, 400)
        self.app.factory.create.assert_not_called()

    def test_bad_mode(self):
        self.assertEqual(self.draft('external')[0], 400)
        self.app.factory.create.assert_not_called()
