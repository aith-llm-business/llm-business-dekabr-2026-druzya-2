"""Explicitly authorized final live test; isolated WSGI app and CRM demo only."""
import argparse
import base64
import json
import os
import tempfile
from pathlib import Path
from mvp_tests.auth_fixture import CREDS, request
from mvp_tests.release_cases import CASES, score
from vektor.contracts import APPROVAL, MATCH, CONFLICT
from vektor.webapp import App


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--pdf-dir',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--synthetic',action='store_true'); args=p.parse_args()
    if not args.synthetic or args.output.exists(): p.error('Explicit synthetic consent and a new output path are required')
    pdfs=[next(args.pdf_dir.glob(f'0{i}_*.pdf')) for i in range(1,5)]
    args.output.parent.mkdir(parents=True,exist_ok=True)
    log={'runs':[],'assistant':[],'local_e2e':{},'errors':[]}
    with args.output.open('x',encoding='utf8') as f: json.dump(log,f)
    def save(): args.output.write_text(json.dumps(log,ensure_ascii=False,indent=2),encoding='utf8')
    def load(pdf):return {'ext':'pdf','content':base64.b64encode(pdf.read_bytes()).decode(),'synthetic':True}
    def exact(report,text,by_id):
        return all(i['quote'] in text and all(e['id'] in by_id and e['quote'] in by_id[e['id']].text for e in i.get('evidence',[]))
                   and all(c['quote'] in text for c in i.get('discussion_context',[])) for i in report['items'])
    with tempfile.TemporaryDirectory() as directory:
        # Same public concurrency and durable reservation limits proposed in the template.
        os.environ['MVP_VERIFICATION_WORKERS']='3';os.environ['MVP_PROCESS_RESERVE_USD']='2.0';os.environ['MVP_RUN_RESERVE_USD']='0.45'
        app=App(runtime=directory,credentials={**CREDS,'vektor-manager':'release-test-manager-only-42'},public=True,
                auth_required=True,allow_custom_live=True,optimized_pipeline=True,crm_config={'MVP_CRM_MODE':'demo'})
        code,raw,h=request(app,'/api/login',{'username':'vektor-manager','password':'release-test-manager-only-42'})
        assert code==200
        auth={'HTTP_COOKIE':h['Set-Cookie'].split(';',1)[0],'HTTP_X_CSRF_TOKEN':json.loads(raw)['csrf']}
        def post(path,data):
            code,raw,_=request(app,path,data,auth); result=json.loads(raw)
            if code!=200: raise RuntimeError(f'{path}: HTTP {code}; {result.get("error","unknown")}')
            return result
        try:
            text=post('/api/import',load(pdfs[0]))['text']
            checks=[('По продлению для 30 пользователей',APPROVAL,'PRC-01'),('сверху прибавить?',APPROVAL,'PRC-02'),
                    ('предусмотрим отсрочку платежа',APPROVAL,'PAY-01'),('получить помощь?',APPROVAL,'SUP-01'),
                    ('стандартная техническая поддержка будет доступна круглосуточно',CONFLICT,'SUP-01'),
                    ('В стандартное внедрение включим',MATCH,'DEP-04'),('Вы сможете сделать индивидуальный коннектор',CONFLICT,'CHG-02'),
                    ('Для начала будем использовать синтетические данные',MATCH,'SEC-01'),('К передаче производственных данных',MATCH,'SEC-04'),
                    ('Я отправлю обновлённое коммерческое предложение до 12 января 2027 года',None,None),
                    ('Запрос на оценку индивидуального коннектора передам команде внедрения до 13 января 2027 года',None,None)]
            reports=[]
            for name,t,c in [('promtech_1',text,checks),('promtech_2',text,checks)]+[(x['id'],x['text'],x['checks']) for x in CASES]:
                report=post('/api/analyze',{'text':t,'mode':'live','synthetic':True});reports.append(report)
                row={'id':name,'report':report,'checks':score(report,c),'exact':exact(report,t,app.pipeline.by_id)};log['runs'].append(row);save()
                print(name,'complete',report['complete'],'seconds',round(report['duration_ms']/1000,2),'checks',sum(s['passed'] for s in row['checks']),'/',len(c),'items',len(report['items']),'folded',sum(len(i.get('discussion_context',[])) for i in report['items']),'exact',row['exact'],flush=True)
                if app.factory.shared.stopped.is_set() or getattr(app.factory.shared,'rate_blocked_until',0)>0:
                    raise RuntimeError('Gateway stopped; no further calls')
            report=reports[0]; scope={'review_token':report['review_token']}
            for file,kind in zip(pdfs[1:],('client_email','approval','colleague_email')):
                content=post('/api/assistant/attachments/import',{**scope,**load(file)})['text']
                post('/api/assistant/attachments/add',{**scope,'title':file.stem,'kind':kind,'text':content,'synthetic':True})
            for q in ['Какие условия скидки действуют после письма клиента: 25 или 30 пользователей, можно ли сложить скидки 12% и 5%?',
                      'Что подтверждает ответ команды внедрения о коннекторе, реальных данных и сроках?',
                      'Какие задачи, обязательства и следующие шаги по итогам встречи, кто и в какие сроки должен их выполнять?']:
                answer=post('/api/assistant/ask',{**scope,'question':q,'mode':'live','synthetic':True})
                by_id={s['id']:s['text'] for s in answer.get('sources',[])}
                grounded=bool(answer.get('claims')) and all(c.get('evidence') and all(e['id'] in by_id and e['quote'] in by_id[e['id']] for e in c['evidence']) for c in answer['claims'])
                log['assistant'].append({'question':q,'answer':answer,'exact':grounded});save()
                print('assistant',len(log['assistant']),answer.get('status'),'seconds',round(answer.get('duration_ms',0)/1000,2),'exact',grounded,flush=True)
                if app.factory.shared.stopped.is_set() or getattr(app.factory.shared,'rate_blocked_until',0)>0:
                    raise RuntimeError('Gateway stopped; no further calls')
            # Never invoke the external CRM or an LLM for the following checks.
            decisions=[{'id':i['id'],'decision':'confirm' if i.get('confirmable') else 'revise' if i.get('status')==CONFLICT else 'clarify'} for i in report['items']]
            draft=post('/api/drafts',{**scope,'version':report['version'],'decisions':decisions,'email_mode':'template'})
            assert draft['tasks']
            dates=post('/api/draft/task-dates',{**scope,'version':draft['version'],'dates':{draft['tasks'][0]['item_id']:'2027-01-15'}})
            payload={**scope,'version':dates['version'],'deal_id':'demo-promtech'}
            preview=post('/api/crm/preview',payload);send={**payload,'fingerprint':preview['fingerprint'],'confirmed':True}
            receipt=post('/api/crm/send',send);repeat=post('/api/crm/send',send)
            log['local_e2e']={'draft':draft,'dates':dates,'preview':preview,'receipt':receipt,'duplicate_same_operation':receipt['operation']==repeat['operation'] if 'operation' in receipt else receipt==repeat};save()
            print('local CRM demo sent',receipt.get('status'),'dedup',log['local_e2e']['duplicate_same_operation'],flush=True)
        except Exception as exc:
            log['errors'].append(type(exc).__name__+': '+str(exc));save();raise


if __name__=='__main__':main()
