import json
import tempfile
import unittest
from pathlib import Path

from mvp_tests.auth_fixture import CREDS, login, request
from vektor.contracts import APPROVAL, CONFLICT, parse_transcript
from vektor.drafts import generate_drafts
from vektor.pipeline import Pipeline
from vektor.runtime_extract import source_segments, validate_selection
from vektor.task_plan import action_title
from vektor.webapp import App


class BusinessImprovements(unittest.TestCase):
    def test_missing_source_candidates_and_risks(self):
        text = ('Клиент: Если в выходные что-то случится, мы сможем получить помощь?\n'
                'Марина, закупки: Только в январе у нас состав пользователей может поменяться, я ещё уточню количество у руководителей.\n'
                'Сергей, ИТ: Хотелось бы тестировать на копии реальных заявок, но давайте сначала поймём, что потребуется.\n'
                'Сергей, ИТ: Я смогу передать описание API после праздников.')
        utterances = parse_transcript(text)
        items = validate_selection('{"items":[]}',source_segments(utterances),utterances)
        self.assertEqual([x['kind'] for x in items],['question','organizational','proposal','proposal'])
        report = Pipeline().analyze(text)
        support, quantity, data, tentative = report['items']
        self.assertEqual(support['status'], APPROVAL)
        self.assertIn('SUP-01',[e['id'] for e in support['evidence']])
        self.assertEqual(quantity['kind'],'organizational')
        self.assertEqual(data['status'],APPROVAL)
        self.assertIn('SEC-01',[e['id'] for e in data['evidence']])
        self.assertFalse(tentative['confirmable'])

    def test_roles_and_task_object(self):
        report = Pipeline().analyze('Сергей, ИТ: Тогда пришлю краткую схему обмена.\n'
                                    'Менеджер Алексей: Запрос на оценку индивидуального коннектора передам команде внедрения до 13 января 2027 года.')
        report['meeting_manager']='vektor-manager'
        draft=generate_drafts(report,[{'id':x['id'],'decision':'confirm'} for x in report['items']])
        self.assertIn('Сергей (ИТ) пришлёт краткую схему обмена.',draft['email'])
        self.assertNotIn('Тогда пришлю краткую схему обмена',draft['email'])
        self.assertIn('Проконтролировать действие участника',draft['tasks'][0]['title'])
        self.assertIn('Сергей, ИТ',draft['tasks'][0]['description'])
        self.assertEqual(draft['tasks'][0]['owner'],'vektor-manager')
        self.assertIn('Передать запрос на оценку индивидуального коннектора',draft['tasks'][1]['title'])

    def test_related_discount_tasks_preserve_ids_and_distinct_scopes(self):
        report=Pipeline().analyze('Менеджер: По продлению для 30 пользователей предоставим скидку 12% на годовую подписку.\n'
                                  'Клиент: А скидку за оплату сразу за год, ещё 5%, можно сверху прибавить?\n'
                                  'Менеджер: Нет, в расчёте пока учитываем только индивидуальную скидку 12%, без суммирования.\n'
                                  'Менеджер: Для филиала предоставим скидку 15%.')
        # Model verdicts for these exact quotes from the prior run; local mode
        # cannot always resolve stacked discounts, so exercise the task planner.
        for i,x in enumerate(report['items']):
            x.update(status=APPROVAL, evidence=[{'id':'PRC-02' if i==1 else 'PRC-01'}])
        decisions=[{'id':x['id'],'decision':'clarify'} for x in report['items']]
        tasks=generate_drafts(report,decisions)['tasks']
        self.assertEqual(len(tasks),2)
        self.assertEqual(tasks[0]['item_ids'],['M01','M02','M03'])
        self.assertEqual(set(tasks[0]['rule_ids']),{'PRC-01','PRC-02'})
        self.assertEqual(tasks[1]['item_ids'],['M04'])
        # The live model can classify the same stacking question as a conflict.
        report['items'][1]['status']=CONFLICT
        conflict_tasks=generate_drafts(report,decisions)['tasks']
        self.assertEqual(conflict_tasks[0]['item_ids'],['M01','M02','M03'])
        self.assertIn('без недопустимого суммирования',conflict_tasks[0]['title'])
        different=[dict(d,task_due='2027-01-15') if d['id']=='M02' else d for d in decisions]
        self.assertEqual(len(generate_drafts(report,different)['tasks']),4)
        no_task=[dict(d,include_task=False) if d['id']=='M02' else d for d in decisions]
        self.assertNotIn('M02',[mid for t in generate_drafts(report,no_task)['tasks'] for mid in t['item_ids']])

    def test_group_date_via_api_and_export(self):
        with tempfile.TemporaryDirectory() as directory:
            app=App(runtime=Path(directory),credentials=CREDS,auth_required=True,public=False,crm_config={'MVP_CRM_MODE':'demo'})
            auth=login(app)
            text=('Менеджер: Предоставим скидку 12%.\nКлиент: Ещё 5% скидки сверху можно прибавить?\n'
                  'Менеджер: В расчёте только индивидуальная скидка 12%, без суммирования.')
            report=app.pipeline.analyze(text)
            for i,x in enumerate(report['items']):
                x.update(status=CONFLICT if i==1 else APPROVAL,evidence=[{'id':'PRC-02' if i==1 else 'PRC-01'}])
            token=app.store.create('demo-plus',text,report)
            def post(path,body,expected=200):
                code,raw,_=request(app,path,{'review_token':token,**body},auth)
                self.assertEqual(code,expected,raw)
                return json.loads(raw)
            decisions=[{'id':x['id'],'decision':'clarify'} for x in report['items']]
            draft=post('/api/drafts',{'version':1,'decisions':decisions})
            self.assertEqual(len(draft['tasks']),1)
            dates=post('/api/draft/task-dates',{'version':draft['version'],'dates':{'M01':'2027-01-15'}})
            self.assertEqual(dates['dates'],{x['id']:'2027-01-15' for x in report['items']})
            self.assertEqual(len(dates['tasks']),1)
            preview=post('/api/crm/preview',{'version':dates['version'],'deal_id':'demo-promtech'})
            self.assertEqual(preview['tasks'][0]['date_end'],'2027-01-15')
            payload={'version':dates['version'],'deal_id':'demo-promtech','fingerprint':preview['fingerprint'],'confirmed':True}
            self.assertEqual(post('/api/crm/send',payload)['id'],post('/api/crm/send',payload)['id'])

    def test_amendment_through_http_preserves_source_and_resets_only_one_review(self):
        with tempfile.TemporaryDirectory() as directory:
            app=App(runtime=Path(directory),credentials=CREDS,auth_required=True,public=False,crm_config={'MVP_CRM_MODE':'demo'})
            auth=login(app); other=login(app,'demo-free')
            def post(path,body,header=auth,expected=200):
                code,raw,_=request(app,path,body,header)
                self.assertEqual(code,expected,raw)
                return json.loads(raw)
            report=post('/api/analyze',{'text':'Менеджер: По продлению для 30 пользователей предоставим скидку 12%.\nМенеджер: Отправлю документы.','synthetic':True,'mode':'local'})
            token=report['review_token']; scope={'review_token':token}
            material=post('/api/assistant/attachments/add',{**scope,'title':'Письмо клиента','kind':'client_email','text':'На первый год оставляем 25 пользователей вместо 30.','synthetic':True})
            original=report['items'][0]['quote']
            draft=post('/api/drafts',{**scope,'version':report['version'],'decisions':[{'id':'M01','decision':'clarify'},{'id':'M02','decision':'confirm'}]})
            payload={**scope,'version':draft['version'],'item_id':'M01','material_id':material['id'],'excerpt':'25 пользователей вместо 30','condition':'По продлению для 25 пользователей предоставим скидку 12%.','synthetic':True}
            post('/api/assistant/amend',{**payload,'excerpt':'несуществующая цитата'},expected=400)
            post('/api/assistant/amend',payload,other,expected=403)
            updated=post('/api/assistant/amend',payload)
            item=updated['report']['items'][0]
            self.assertEqual(item['quote'],original)
            self.assertEqual(item['amendment']['original']['quote'],original)
            self.assertEqual(item['status'],APPROVAL)
            self.assertEqual(updated['decisions'],[{'id':'M02','decision':'confirm'}])
            self.assertIsNone(updated['draft'])
            post('/api/assistant/amend',payload,expected=409)
            post('/api/assistant/attachments/delete',{**scope,'material_id':material['id']},expected=400)
            generated=post('/api/drafts',{**scope,'version':updated['version'],'decisions':[{'id':'M01','decision':'clarify'},{'id':'M02','decision':'confirm'}]})
            self.assertIn('25 пользователей',generated['email']);self.assertNotIn('30 пользователей',generated['email'])
            self.assertIn('Исходная реплика (до уточнения)',generated['crm'])
            self.assertIn('25 пользователей',generated['tasks'][0]['title'])
            reverted=post('/api/assistant/amend/revert',{**scope,'version':generated['version'],'item_id':'M01'})
            self.assertNotIn('amendment',reverted['report']['items'][0]);self.assertEqual(reverted['report']['items'][0]['quote'],original)
            post('/api/assistant/attachments/delete',{**scope,'material_id':material['id']})


if __name__=='__main__':
    unittest.main()
