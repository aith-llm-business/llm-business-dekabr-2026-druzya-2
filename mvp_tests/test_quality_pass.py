import json
import tempfile
import unittest
from pathlib import Path

from mvp_tests.auth_fixture import CREDS, login, request
from vektor.assistant import context_sources, preserve_action_coverage
from vektor.conditions import related_candidates
from vektor.contracts import MATCH, APPROVAL, CONFLICT
from vektor.drafts import generate_drafts
from vektor.email_plan import client_copy
from vektor.pipeline import Pipeline, is_confirmable
from vektor.webapp import App


class QualityPass(unittest.TestCase):
    def test_safety_procedure_is_not_transfer_authorization(self):
        report=Pipeline().analyze('Менеджер: К передаче производственных данных вернёмся только после проверки состава и согласования с безопасностью.\nКлиент: Хотелось бы тестировать на копии реальных заявок, но давайте сначала поймём, что потребуется.\nСергей, ИТ: Я смогу передать описание API после праздников.\nМенеджер: Хорошо, давайте после этого коротко созвонимся.')
        safety,data,tentative,meeting=report['items']
        self.assertEqual(safety['status'],MATCH)
        self.assertTrue(safety['confirmable'])
        self.assertEqual(safety['retrieval']['method'],'exact_rule')
        self.assertEqual(data['status'],APPROVAL)
        self.assertIn('заранее обезличенные данные',client_copy(data,'clarification'))
        self.assertFalse(tentative['confirmable'])
        self.assertFalse(meeting['confirmable'])
        self.assertIn('Пока передача не согласована',client_copy(safety,'confirmed'))
        self.assertNotEqual(Pipeline().analyze('Менеджер: Передадим производственные данные без согласования.')['items'][0].get('status'),MATCH)

    def test_policy_alternatives_require_actual_evidence(self):
        report=Pipeline().analyze('Менеджер: Предоставим круглосуточную стандартную техническую поддержку в выходные.\nКлиент: Вы сможете сделать индивидуальный коннектор и включить его в стоимость подписки?')
        support,connector=report['items']
        self.assertEqual(support['status'],CONFLICT)
        self.assertEqual(connector['status'],CONFLICT)
        self.assertIn('09:00',client_copy(support,'correction'))
        self.assertIn('расширенный SLA',client_copy(support,'correction'))
        self.assertIn('отдельной оценки',client_copy(connector,'clarification'))
        self.assertNotIn('09:00',client_copy({**support,'evidence':[]},'correction'))
        self.assertNotIn('отдельной оценки',client_copy({**connector,'evidence':[]},'clarification'))

    def test_related_amendment_resets_selected_decisions_only(self):
        text=('Менеджер: По продлению для 30 пользователей предоставим скидку 12% на годовую подписку.\n'
              'Клиент: А скидку за оплату сразу за год, ещё 5%, можно сверху прибавить?\n'
              'Менеджер: В расчёте пока учитываем только индивидуальную скидку 12%, без суммирования.\n'
              'Клиент: Только в январе состав пользователей может поменяться, я ещё уточню количество у руководителей.\n'
              'Менеджер: Для филиала предоставим скидку 12%.\n'
              'Менеджер: Отправлю коммерческое предложение до 13 января 2027 года.')
        with tempfile.TemporaryDirectory() as directory:
            app=App(runtime=Path(directory),credentials=CREDS,auth_required=True,public=False,crm_config={'MVP_CRM_MODE':'demo'})
            auth=login(app)
            report=app.pipeline.analyze(text)
            source=report['items'][0]; token=app.store.create('demo-plus',text,report)
            def post(path,body,expected=200):
                code,raw,_=request(app,path,{'review_token':token,**body},auth)
                self.assertEqual(code,expected,raw)
                return json.loads(raw)
            decisions=[{'id':x['id'],'decision':'confirm' if x['confirmable'] else 'clarify'} for x in report['items']]
            draft=post('/api/drafts',{'version':1,'decisions':decisions})
            excerpt='Уточнение: 25 пользователей вместо 30.'
            material=post('/api/assistant/attachments/add',{'title':'Письмо клиента','kind':'client_email','text':excerpt,'synthetic':True})
            condition='По продлению для 25 пользователей запрошена индивидуальная скидка 12% на годовую подписку.'
            payload={'version':draft['version'],'item_id':source['id'],'condition':condition}
            candidates=post('/api/assistant/amend/related',payload)['items']
            ids=[x['id'] for x in candidates]
            self.assertEqual(ids,['M02','M03','M04'])
            self.assertEqual(ids,[x['id'] for x in related_candidates(report,'M01',condition)])
            update=post('/api/assistant/amend',{**payload,'material_id':material['id'],'excerpt':excerpt,'synthetic':True,'related_ids':ids})
            self.assertEqual([d['id'] for d in update['decisions']],['M05','M06'])
            self.assertIsNone(update['draft'])
            self.assertEqual(update['report']['items'][0]['quote'],source['quote'])
            for x in update['report']['items'][1:4]:
                self.assertTrue(x['related_amendments']); self.assertFalse(is_confirmable(x))
            revised=update['decisions']+[{'id':mid,'decision':'clarify'} for mid in ['M01',*ids]]
            after=post('/api/drafts',{'version':update['version'],'decisions':revised})
            self.assertIn('25 пользователей',after['email'])
            self.assertIn('прежний вариант пока не подтверждаем',after['email'])
            reverted=post('/api/assistant/amend/revert',{'version':after['version'],'item_id':'M01'})
            self.assertFalse(any(x.get('related_amendments') for x in reverted['report']['items']))

    def test_assistant_preserves_exact_due_and_tentative(self):
        text=('Менеджер: Отправлю коммерческое предложение до 11 января 2027 года.\n'
              'Менеджер: Запрос на оценку индивидуального коннектора передам команде внедрения до 13 января 2027 года.\n'
              'Сергей, ИТ: Тогда пришлю краткую схему обмена.\n'
              'Марина, закупки: Только в январе состав пользователей может поменяться, я ещё уточню количество у руководителей.\n'
              'Сергей, ИТ: Я смогу передать описание API после праздников.')
        pipeline=Pipeline();report=pipeline.analyze(text)
        snapshot={'record':{'transcript':text,'report':report,'decisions':[]},'materials':[],'messages':[],'version':1}
        question='Какие задачи и обязательства по итогам встречи?'
        sources,_=context_sources(question,snapshot,pipeline.fragments)
        s=next(s for s in sources if s.kind=='utterance' and 'смогу' in s.text)
        quantity=next(s for s in sources if s.kind=='utterance' and 'руководителей' in s.text)
        scheme=next(s for s in sources if s.kind=='utterance' and 'схему' in s.text)
        answer={'status':'answered','claims':[{'text':'Сергей пришлёт схему и передаст описание API после праздников.','evidence':[{'id':s.id,'quote':s.text},{'id':scheme.id,'quote':scheme.text}]},
             {'text':'Марина уточнит количество руководителей.','evidence':[{'id':quantity.id,'quote':quantity.text}]}]}
        answer=preserve_action_coverage(answer,sources,question,snapshot)
        rendered=' '.join(c['text'] for c in answer['claims'])
        self.assertIn('Предварительное намерение',rendered)
        self.assertIn('11 января 2027',rendered);self.assertIn('13 января 2027',rendered)
        self.assertIn('краткую схему обмена',rendered)
        self.assertNotIn('количество руководителей',rendered)
        self.assertNotIn('и передаст описание API',rendered)
        self.assertTrue(all(e['quote'] in next(s.text for s in sources if s.id==e['id']) for c in answer['claims'] for e in c['evidence']))

    def test_merge_support_preserves_scope_and_dates(self):
        report=Pipeline().analyze('Клиент: Если в выходные что-то случится, мы сможем получить помощь?\nМенеджер: Предоставим круглосуточную стандартную техническую поддержку в выходные.')
        decisions=[{'id':x['id'],'decision':'revise' if x['status']==CONFLICT else 'clarify'} for x in report['items']]
        tasks=generate_drafts(report,decisions)['tasks']
        self.assertEqual(len(tasks),1);self.assertEqual(tasks[0]['item_ids'],['M01','M02'])
        self.assertIn('расширенный SLA',tasks[0]['title'])
        decisions[1]['task_due']='2027-01-15'
        self.assertEqual(len(generate_drafts(report,decisions)['tasks']),2)


if __name__=='__main__':
    unittest.main()
