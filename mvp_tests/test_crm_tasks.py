import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from vektor.crm import CRMUnavailable, CRMRejected
from vektor.drafts import generate_drafts
from vektor.pipeline import Pipeline
from vektor.task_plan import exact_due
from vektor.pdf_import import join_transcript_pages
from vektor.contracts import parse_transcript, validate_extraction, ContractError
from vektor.webapp import App
from mvp_tests.auth_fixture import request

TEXT = """Менеджер: Подтверждаю скидку 8%.
Менеджер: Предоставим скидку 15%.
Менеджер: Предоставим бесплатный пилот на 40 календарных дней.
Менеджер: Направлю коммерческое предложение и описание тарифа до 29 декабря 2026.
Менеджер: Я передам запрос специалисту по внедрению до 12 января.
Клиент: Можно ли подключить вашу платформу к нашему API?"""
DECISIONS = [
    {"id":"M01","decision":"confirm"},
    {"id":"M02","decision":"clarify"},
    {"id":"M03","decision":"revise"},
    {"id":"M04","decision":"confirm"},
    {"id":"M05","decision":"confirm"},
    {"id":"M06","decision":"clarify","include_task":False},
]
DEMO = {"MVP_CRM_MODE":"demo"}
ESPO = {"MVP_CRM_MODE":"espo","MVP_CRM_URL":"https://example.test","MVP_CRM_API_KEY":"test-key","MVP_CRM_TEST_DEAL_IDS":"deal1",
        "MVP_CRM_TASK_TEAM_ID":"team1","MVP_CRM_TASK_OWNER_MAP":'{"Менеджер встречи":"user1"}'}


class TaskPlanTest(unittest.TestCase):
    def test_confirmed_facts_vs_tasks_and_rules(self):
        r = Pipeline().analyze(TEXT)
        self.assertEqual(len(r["items"]),6)
        self.assertFalse(r["items"][0]["task_options"])
        self.assertEqual(r["items"][3]["kind"],"organizational")
        tasks = generate_drafts(r,DECISIONS)["tasks"]
        self.assertEqual([x["kind"] for x in tasks],["approval","correction","execution","execution"])
        self.assertEqual(tasks[0]["rule_ids"],["PRC-01"])
        self.assertEqual(tasks[1]["rule_ids"],["PIL-01"])
        self.assertEqual(tasks[2]["date_end"],"2026-12-29")
        self.assertEqual(tasks[2]["owner"],"Менеджер")
        self.assertIsNone(tasks[3]["date_end"])
        self.assertEqual(tasks[3]["due"],"до 12 января")
        self.assertIsNone(tasks[0]["owner"])
        self.assertIsNone(tasks[1]["due"])

    def test_manager_date_separate_from_meeting_deadline(self):
        r=Pipeline().analyze(TEXT)
        original=generate_drafts(r,DECISIONS)
        ds=[dict(d,task_due="2027-01-15") if d["id"] in ("M02","M04") else d for d in DECISIONS]
        updated=generate_drafts(r,ds)
        self.assertEqual(updated["email"],original["email"])
        tasks={t["item_id"]:t for t in updated["tasks"]}
        self.assertEqual(tasks["M02"]["date_end"],"2027-01-15")
        self.assertEqual(tasks["M04"]["date_end"],"2027-01-15")
        self.assertEqual(tasks["M04"]["due"],original["tasks"][2]["due"])
        self.assertIn("Задача CRM — до 2027-01-15",updated["crm"])
        for invalid in ("2027-02-31","29.12.2026",True,123,"1800-01-01"):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                generate_drafts(r,[dict(DECISIONS[0],task_due=invalid)])
        for absent in (None,""):
            ds=[dict(d,task_due=absent) if d["id"]=="M04" else d for d in DECISIONS]
            self.assertEqual(generate_drafts(r,ds)["tasks"][2]["date_end"],"2026-12-29")

    def test_excluded_pending_and_approved_no_unneeded_task(self):
        r=Pipeline().analyze(TEXT)
        ds=[{"id":"M01","decision":"confirm"},{"id":"M02","decision":"override","override_reason":"Письменное согласование получено"},
            {"id":"M03","decision":"reject"},{"id":"M04","decision":"pending"},{"id":"M05","decision":"confirm","include_task":False}]
        self.assertEqual(generate_drafts(r,ds)["tasks"],[])
        with self.assertRaises(ValueError):
            generate_drafts(r,[{"id":"M04","decision":"confirm","include_task":"true"}])

    def test_pdf_wrap_and_local_limit_live_unchanged(self):
        pages=["Заголовок\nМенеджер: Направлю коммерческое\nпредложение до 29 декабря.\nКлиент: Спасибо.\n1 / 2", "Заголовок\nМенеджер: Передам запрос специалисту\nпо внедрению.\nКлиент: Хорошо.\n2 / 2"]
        text=join_transcript_pages(pages)
        self.assertIn("Менеджер: Направлю коммерческое предложение до 29 декабря.",text)
        self.assertEqual(text.count("Заголовок"),1)
        self.assertNotIn("1 / 2",text)
        self.assertEqual(len(Pipeline().analyze(text)["items"]),2)
        long_text="\n".join(f"Менеджер: Отправлю документ номер {i}." for i in range(13))
        self.assertEqual(len(Pipeline().analyze(long_text)["items"]),13)
        us=parse_transcript(long_text)
        items=[{"utterance_id":u["id"],"quote":u["text"],"kind":"organizational","owner":None,"due":None} for u in us]
        with self.assertRaises(ContractError):
            validate_extraction(json.dumps({"items":items}),us)

    def test_named_owner_and_no_mixed_bypass(self):
        r=Pipeline().analyze("Менеджер: Иван отправит документы до 12 января 2027.\nМенеджер: Направлю КП и предоставим скидку 15%.")
        self.assertEqual(r["items"][0]["owner"],"Иван")
        self.assertNotEqual(r["items"][1]["kind"],"organizational")
        tasks=generate_drafts(r,[{"id":"M01","decision":"confirm","owner":" Иван "}])["tasks"]
        self.assertEqual(tasks[0]["owner"],"Иван")

    def test_no_fabricated_date_or_task(self):
        for value in ("завтра","до 12 января","до 15.01","2027-02-31",None):
            self.assertIsNone(exact_due(value))
        self.assertEqual(exact_due("до 12.01.2027"),"2027-01-12")
        self.assertEqual(exact_due("к 12 января 2027 г."),"2027-01-12")
        r=Pipeline().analyze("Менеджер: Подтверждаю скидку 8%.\nМенеджер: Если согласуем, отправлю материалы.\nМенеджер: Не отправлю КП.")
        d=[{"id":"M01","decision":"confirm"}]
        self.assertEqual(generate_drafts(r,d)["tasks"],[])


class TaskApiTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
    def setup_app(self, config):
        app=App(runtime=self.path, auth_required=False, crm_config=config)
        code,raw,headers=request(app,"/api/session")
        self.assertEqual(code,200)
        return app,{"HTTP_COOKIE":headers["Set-Cookie"].split(";")[0],"HTTP_X_CSRF_TOKEN":json.loads(raw)["csrf"]}
    def req(self,app,h,path,body=None):
        code,raw,_=request(app,path,body,h)
        return code,json.loads(raw)
    def prepared(self,app,h,deal):
        code,r=self.req(app,h,"/api/analyze",{"text":TEXT,"mode":"local","synthetic":True})
        self.assertEqual(code,200,r)
        code,d=self.req(app,h,"/api/drafts",{"review_token":r["review_token"],"version":r["version"],"decisions":DECISIONS})
        self.assertEqual(code,200,d)
        params={"review_token":r["review_token"],"version":d["version"],"deal_id":deal}
        code,p=self.req(app,h,"/api/crm/preview",params)
        self.assertEqual(code,200,p)
        self.assertEqual(len(p["tasks"]),4)
        self.assertEqual(d["crm_content"]["protocol"],p["text"])
        self.assertEqual(d["crm_content"]["supplement"],"")
        return {**params,"fingerprint":p["fingerprint"],"confirmed":True},p

    def test_demo_tasks_receipts_and_restart(self):
        app,h=self.setup_app(DEMO)
        send,p=self.prepared(app,h,"demo-alpha")
        self.assertEqual(self.req(app,h,"/api/crm/history")[1],[])
        c,row=self.req(app,h,"/api/crm/send",send)
        self.assertEqual(c,200,row)
        self.assertEqual(row["status"],"saved")
        self.assertEqual([t["status"] for t in row["tasks"]],["saved"]*4)
        self.assertEqual(self.req(app,h,"/api/crm/send",send)[1],row)
        c,p=self.req(app,h,"/api/crm/preview",{k:send[k] for k in ("review_token","version","deal_id")})
        self.assertEqual(c,200)
        self.assertEqual(p["existing"]["id"],row["id"])
        again=App(runtime=self.path,auth_required=False,crm_config=DEMO)
        hist=self.req(again,h,"/api/crm/history")[1]
        self.assertEqual(len(hist),1)
        self.assertEqual(len(hist[0]["tasks"]),4)
        self.assertEqual(self.req(again,h,"/api/crm/note",{"operation":row["id"]})[1]["tasks"],row["tasks"])

    def test_real_task_payload_and_partial_failure_no_retry(self):
        app,h=self.setup_app(ESPO)
        posts=[]
        def wire(method,path,payload=None):
            if method=="GET": return {"id":"deal1","name":"Учебная сделка"}
            posts.append((path,payload))
            if path=="Note": return {"id":"note1"}
            if len(posts)==3: raise CRMRejected()
            if len(posts)==4: raise CRMUnavailable()
            return {"id":"task"+str(len(posts))}
        with patch.object(app.crm.provider,"_call",side_effect=wire):
            send,p=self.prepared(app,h,"deal1")
            self.assertTrue(all(t["assigned_user_id"]=="user1" and t["owner"]=="Менеджер встречи" for t in p["tasks"]))
            self.assertIn("Ответственный за встречу: Менеджер встречи",p["text"])
            self.assertEqual(self.req(app,h,"/api/crm/send",{**send,"fingerprint":"bad"})[0],400)
            self.assertFalse(posts)
            code,row=self.req(app,h,"/api/crm/send",send)
            self.assertEqual(code,200,row)
            self.assertEqual(row["status"],"saved")
            self.assertEqual([t["status"] for t in row["tasks"]],["saved","rejected","unknown","saved"])
            self.assertEqual([p[0] for p in posts],["Note","Task","Task","Task","Task"])
            for path,payload in posts[1:]:
                self.assertEqual(payload["parentType"],"Opportunity")
                self.assertEqual(payload["parentId"],"deal1")
                self.assertEqual(payload["status"],"Not Started")
                self.assertEqual(payload["teamsIds"],["team1"])
                self.assertIn(row["id"],payload["description"])
            self.assertEqual(posts[3][1]["dateEndDate"],"2026-12-29")
            self.assertEqual(posts[3][1]["assignedUserId"],"user1")
            self.assertNotIn("dateEndDate",posts[4][1])
            self.req(app,h,"/api/crm/send",send)
            self.assertEqual(len(posts),5)
            code, retry = self.req(app,h,"/api/crm/retry/preview",{"operation":row["id"]})
            self.assertEqual(code,200,retry)
            self.assertEqual([t["id"] for t in retry["tasks"]],[row["tasks"][1]["id"]])
            req={"operation":row["id"],"fingerprint":retry["fingerprint"],"confirmed":True}
            self.assertEqual(self.req(app,h,"/api/crm/retry/send",{**req,"confirmed":False})[0],400)
            self.assertEqual(len(posts),5)
            code,retried=self.req(app,h,"/api/crm/retry/send",req)
            self.assertEqual(code,200,retried)
            self.assertEqual([t["status"] for t in retried["tasks"]],["saved","saved","unknown","saved"])
            self.assertEqual(retried["tasks"][1]["retry_count"],1)
            self.assertEqual(len(posts),6)
            self.assertEqual(posts[-1][0],"Task")
            self.assertEqual(self.req(app,h,"/api/crm/retry/send",req)[0],400)
            self.assertEqual(len(posts),6)

    def test_manager_date_persisted_and_sent_in_task_payload(self):
        app,h=self.setup_app(ESPO)
        code,r=self.req(app,h,"/api/analyze",{"text":TEXT,"mode":"local","synthetic":True})
        self.assertEqual(code,200,r)
        ds=[dict(d,task_due="2027-01-15") if d["id"]=="M02" else d for d in DECISIONS]
        token=r["review_token"]
        code,d=self.req(app,h,"/api/drafts",{"review_token":token,"version":r["version"],"decisions":ds})
        self.assertEqual(code,200,d)
        app=App(runtime=self.path,auth_required=False,crm_config=ESPO)
        code,record=self.req(app,h,"/api/history/open",{"review_token":token})
        self.assertEqual(code,200,record)
        self.assertEqual(record["decisions"][1]["task_due"],"2027-01-15")
        posts=[]
        def wire(method,path,payload=None):
            if method=="GET": return {"id":"deal1","name":"Учебная сделка"}
            posts.append((path,payload));return {"id":"test"+str(len(posts))}
        with patch.object(app.crm.provider,"_call",side_effect=wire):
            params={"review_token":token,"version":d["version"],"deal_id":"deal1"}
            code,preview=self.req(app,h,"/api/crm/preview",params)
            self.assertEqual(code,200,preview)
            self.assertEqual(preview["tasks"][0]["date_end"],"2027-01-15")
            self.assertEqual(posts,[])
            code,row=self.req(app,h,"/api/crm/send",{**params,"fingerprint":preview["fingerprint"],"confirmed":True})
            self.assertEqual(code,200,row)
            self.assertEqual(posts[1][0],"Task")
            self.assertEqual(posts[1][1]["dateEndDate"],"2027-01-15")

    def test_edit_task_dates_in_draft_without_regenerating_email(self):
        app,h=self.setup_app(ESPO)
        code,r=self.req(app,h,"/api/analyze",{"text":TEXT,"mode":"local","synthetic":True})
        self.assertEqual(code,200,r)
        token=r["review_token"]
        code,d=self.req(app,h,"/api/drafts",{"review_token":token,"version":r["version"],"decisions":DECISIONS})
        self.assertEqual(code,200,d)
        edits={"subject":"Ручная тема","email":"Ручной текст письма","crm":d["crm"]}
        code,updated=self.req(app,h,"/api/draft/save",{"review_token":token,"version":d["version"],**edits})
        self.assertEqual(code,200,updated)
        self.assertEqual(updated["crm_content"]["supplement"],"")
        params={"review_token":token,"version":updated["version"],"deal_id":"deal1"}
        posts=[]
        def wire(method,path,payload=None):
            if method=="GET": return {"id":"deal1","name":"Учебная сделка"}
            posts.append((path,payload));return {"id":"wire"+str(len(posts))}
        with patch.object(app.crm.provider,"_call",side_effect=wire),patch.object(app,"_compose_email",side_effect=AssertionError("No LLM")):
            code,old=self.req(app,h,"/api/crm/preview",params)
            self.assertEqual(code,200,old)
            base={"review_token":token,"version":updated["version"]}
            for dates in ({"M01":"2027-01-10"},{"M02":"2027-02-31"},{"unknown":"2027-01-10"},{}):
                self.assertEqual(self.req(app,h,"/api/draft/task-dates",{**base,"dates":dates})[0],400)
            code,saved=self.req(app,h,"/api/draft/task-dates",{**base,"dates":{"M02":"2027-01-15","M04":"2027-01-20"}})
            self.assertEqual(code,200,saved)
            self.assertFalse(saved["manual_crm"])
            self.assertIn("2027-01-20",saved["crm_display"])
            self.assertEqual(self.req(app,h,"/api/crm/send",{**params,"fingerprint":old["fingerprint"],"confirmed":True})[0],409)
            self.assertEqual(posts,[])
            self.assertEqual(self.req(app,h,"/api/draft/task-dates",{**base,"dates":{"M02":"2027-01-16"}})[0],409)
            record=self.req(app,h,"/api/history/open",{"review_token":token})[1]
            self.assertEqual(record["draft"]["email"],d["email"])
            self.assertEqual(record["draft"]["email_generation"],d["email_generation"])
            self.assertEqual(record["edits"]["subject"],edits["subject"])
            self.assertEqual(record["edits"]["email"],edits["email"])
            self.assertEqual(record["edits"]["crm"],record["draft"]["crm"])
            self.assertEqual(record["decisions"][1]["task_due"],"2027-01-15")
            params["version"]=saved["version"]
            code,new=self.req(app,h,"/api/crm/preview",params)
            self.assertEqual(code,200,new)
            self.assertNotEqual(old["fingerprint"],new["fingerprint"])
            self.assertEqual(new["tasks"][0]["date_end"],"2027-01-15")
            self.assertEqual(new["tasks"][2]["date_end"],"2027-01-20")
            code,row=self.req(app,h,"/api/crm/send",{**params,"fingerprint":new["fingerprint"],"confirmed":True})
            self.assertEqual(code,200,row)
            self.assertEqual(posts[1][1]["dateEndDate"],"2027-01-15")
            self.assertEqual(posts[3][1]["dateEndDate"],"2027-01-20")

    def test_draft_deadline_clear_and_preserve_manual_crm_supplement(self):
        app,h=self.setup_app(DEMO)
        code,r=self.req(app,h,"/api/analyze",{"text":TEXT,"mode":"local","synthetic":True})
        self.assertEqual(code,200,r)
        token=r["review_token"]
        ds=[dict(d,task_due="2027-01-15") if d["id"] in ("M02","M04") else d for d in DECISIONS]
        code,d=self.req(app,h,"/api/drafts",{"review_token":token,"version":r["version"],"decisions":ds})
        self.assertEqual(code,200,d)
        edits={"subject":"Тема","email":"Письмо","crm":"Моя ручная заметка"}
        code,updated=self.req(app,h,"/api/draft/save",{"review_token":token,"version":d["version"],**edits})
        self.assertEqual(code,200,updated)
        code,saved=self.req(app,h,"/api/draft/task-dates",{"review_token":token,"version":updated["version"],"dates":{"M02":None,"M04":None}})
        self.assertEqual(code,200,saved)
        self.assertTrue(saved["manual_crm"])
        self.assertEqual(saved["crm_display"],edits["crm"])
        tasks={t["item_id"]:t for t in saved["tasks"]}
        self.assertIsNone(tasks["M02"]["date_end"])
        self.assertEqual(tasks["M04"]["date_end"],"2026-12-29")
        again=App(runtime=self.path,auth_required=False,crm_config=DEMO)
        record=self.req(again,h,"/api/history/open",{"review_token":token})[1]
        self.assertEqual(record["edits"],edits)
        self.assertEqual(record["draft"]["tasks"],saved["tasks"])
        self.assertEqual(record["draft"]["email"],d["email"])
        code,preview=self.req(again,h,"/api/crm/preview",{"review_token":token,"version":saved["version"],"deal_id":"demo-alpha"})
        self.assertEqual(code,200,preview)
        self.assertIn(edits["crm"],preview["text"])
        content=record["draft"]["crm_content"]
        self.assertEqual(content,saved["crm_content"])
        self.assertEqual(content["supplement"],edits["crm"])
        self.assertEqual(preview["text"],content["protocol"]+"\n\nДополнение менеджера (ручная редакция):\n"+content["supplement"])
        self.assertNotIn("2027-01-15",preview["text"])

    def test_missing_manager_blocks_write_and_shows_preview(self):
        app,h=self.setup_app({**ESPO,"MVP_CRM_TASK_OWNER_MAP":"{}"})
        with patch.object(app.crm.provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}), patch.object(app.crm.provider,"post") as post:
            send,p=self.prepared(app,h,"deal1")
            self.assertTrue(p["task_blocker"])
            self.assertEqual(self.req(app,h,"/api/crm/send",send)[0],400)
            self.assertFalse(post.called)
            self.assertEqual(self.req(app,h,"/api/crm/history")[1],[])

    def test_note_failure_skips_tasks(self):
        app,h=self.setup_app(ESPO)
        with patch.object(app.crm.provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}), patch.object(app.crm.provider,"post",side_effect=CRMUnavailable()), patch.object(app.crm.provider,"create_task") as task:
            send,p=self.prepared(app,h,"deal1")
            code,row=self.req(app,h,"/api/crm/send",send)
            self.assertEqual(code,200,row)
            self.assertEqual(row["status"],"unknown")
            self.assertEqual([t["status"] for t in row["tasks"]],["not_attempted"]*4)
            self.req(app,h,"/api/crm/send",send)
            task.assert_not_called()

    def test_lost_note_receipt_recovery_sends_only_unattempted_tasks(self):
        app,h=self.setup_app(ESPO)
        provider=app.crm.provider
        committed={}
        def lost(deal_id,text):
            committed.update(id="note1",type="Post",parentType="Opportunity",parentId=deal_id,post=text)
            raise CRMUnavailable()
        with patch.object(provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}),patch.object(provider,"post",side_effect=lost) as post,patch.object(provider,"_call",side_effect=lambda method,path:dict(committed)),patch.object(provider,"create_task",side_effect=["t1","t2","t3","t4"]) as task:
            send,_=self.prepared(app,h,"deal1")
            _,row=self.req(app,h,"/api/crm/send",send)
            params={"operation":row["id"],"note_id":"note1"}
            code,preview=self.req(app,h,"/api/crm/recovery/preview",params)
            self.assertEqual(code,200,preview)
            self.assertEqual(len(preview["tasks"]),4)
            task.assert_not_called()
            confirm={**params,"fingerprint":preview["fingerprint"],"confirmed":True}
            self.assertEqual(self.req(app,h,"/api/crm/recovery/send",{**confirm,"fingerprint":"wrong"})[0],400)
            self.assertEqual(self.req(app,h,"/api/crm/recovery/send",{**confirm,"confirmed":False})[0],400)
            code,saved=self.req(app,h,"/api/crm/recovery/send",confirm)
            self.assertEqual(code,200,saved)
            self.assertEqual(saved["external_id"],"note1")
            self.assertEqual(saved["status"],"saved")
            self.assertEqual([t["status"] for t in saved["tasks"]],["saved"]*4)
            self.assertEqual(self.req(app,h,"/api/crm/recovery/send",confirm)[0],400)
            self.assertEqual(self.req(app,h,"/api/crm/send",send)[1]["id"],row["id"])
            post.assert_called_once()
            self.assertEqual(task.call_count,4)

    def test_recovery_rejects_wrong_note_or_foreign_owner_and_binds_new_preview(self):
        app,h=self.setup_app(ESPO)
        provider=app.crm.provider
        committed={}
        def lost(deal_id,text):
            committed.update(id="note1",type="Post",parentType="Opportunity",parentId=deal_id,post=text)
            raise CRMUnavailable()
        with patch.object(provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}),patch.object(provider,"post",side_effect=lost) as post,patch.object(provider,"create_task",side_effect=["t1","t2","t3","t4"]) as task:
            send,_=self.prepared(app,h,"deal1")
            _,row=self.req(app,h,"/api/crm/send",send)
            params={"operation":row["id"],"note_id":"note1"}
            for bad in ({**committed,"parentId":"different"},{**committed,"post":"different"},{**committed,"id":"note2"},{**committed,"post":"different\n\nВектор · операция "+row["id"]}):
                with patch.object(provider,"_call",return_value=bad):
                    self.assertEqual(self.req(app,h,"/api/crm/recovery/preview",params)[0],400)
            code,raw,headers=request(app,"/api/session")
            other={"HTTP_COOKIE":headers["Set-Cookie"].split(";")[0],"HTTP_X_CSRF_TOKEN":json.loads(raw)["csrf"]}
            with patch.object(provider,"_call",return_value=committed):
                self.assertEqual(self.req(app,other,"/api/crm/recovery/preview",params)[0],404)
                code,initial=self.req(app,h,"/api/crm/recovery/preview",params)
                self.assertEqual(code,200,initial)
                code,changed=self.req(app,h,"/api/draft/task-dates",{"review_token":send["review_token"],"version":send["version"],"dates":{"M03":"2027-03-01"}})
                self.assertEqual(code,200,changed)
                self.assertEqual(self.req(app,h,"/api/crm/recovery/send",{**params,"fingerprint":initial["fingerprint"],"confirmed":True})[0],400)
                code,preview=self.req(app,h,"/api/crm/recovery/preview",params)
                self.assertEqual(code,200,preview)
                self.assertNotEqual(preview["current_version"],preview["version"])
                self.assertEqual(preview["tasks"],initial["tasks"])
                self.assertNotIn("2027-03-01",json.dumps(preview["tasks"]))
                task.assert_not_called()
                code,saved=self.req(app,h,"/api/crm/recovery/send",{**params,"fingerprint":preview["fingerprint"],"confirmed":True})
                self.assertEqual(code,200,saved)
            post.assert_called_once()
            self.assertEqual(task.call_count,4)

    def test_concurrent_package_one_reservation(self):
        app,h=self.setup_app(ESPO)
        entered=threading.Event()
        release=threading.Event()
        def note(*args):
            entered.set()
            release.wait(5)
            return "note1"
        with patch.object(app.crm.provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}),patch.object(app.crm.provider,"post",side_effect=note) as post,patch.object(app.crm.provider,"create_task",side_effect=["t1","t2","t3","t4"]) as task:
            send,p=self.prepared(app,h,"deal1")
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(self.req,app,h,"/api/crm/send",send)
                self.assertTrue(entered.wait(5))
                try:
                    code,b=self.req(app,h,"/api/crm/send",send)
                    self.assertEqual(code,200,b)
                    self.assertEqual(b["status"],"pending")
                finally:
                    release.set()
                code,row=a.result(10)
                self.assertEqual(code,200,row)
                self.assertEqual(row["id"],b["id"])
            post.assert_called_once()
            self.assertEqual(task.call_count,4)


if __name__=="__main__":
    unittest.main()
