import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvp_tests.auth_fixture import CREDS, request, login
from vektor.accounts import account_settings
from vektor.storage import Storage, manager_name
from vektor.webapp import App
from vektor.activity import activity_report


MANAGER = "vektor-manager"
PASSWORD = "manager-test-only-123456"
CONFIG = {
    "MVP_CRM_MODE": "espo",
    "MVP_CRM_URL": "https://example.test",
    "MVP_CRM_API_KEY": "test-key",
    "MVP_CRM_TEST_DEAL_IDS": "deal1",
    "MVP_CRM_TASK_TEAM_ID": "team1",
    "MVP_CRM_TASK_OWNER_MAP": json.dumps({MANAGER: "manager1", "Менеджер встречи": "manager1"}),
}


class ManagerAccountTests(unittest.TestCase):
    def test_evaluator_named_account_isolated_activity_and_crm_assignment(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder); evaluator="kirill-grinev"; password="evaluator-test-only-123456"
            config={**CONFIG,"MVP_CRM_TASK_OWNER_MAP":json.dumps({MANAGER:"manager1","Кирилл Гринёв":"evaluator1"})}
            app=App(runtime=path,credentials={**CREDS,MANAGER:PASSWORD,evaluator:password},public=False,auth_required=True,crm_config=config)
            def sign(name,pwd):
                code,raw,headers=request(app,"/api/login",{"username":name,"password":pwd})
                self.assertEqual(code,200,raw)
                return {"HTTP_COOKIE":headers["Set-Cookie"].split(";",1)[0],"HTTP_X_CSRF_TOKEN":json.loads(raw)["csrf"]}
            h=sign(evaluator,password); other=sign(MANAGER,PASSWORD)
            session=json.loads(request(app,"/api/session",headers=h)[1]); self.assertEqual(session["display_name"],"Кирилл Гринёв"); self.assertTrue(session["subscribed"]); self.assertTrue(session["evaluation_account"])
            code,raw,_=request(app,"/api/analyze",{"text":"Менеджер: Отправлю документы до 30 декабря 2026.","mode":"local","synthetic":True},h)
            self.assertEqual(code,200,raw); report=json.loads(raw); token=report["review_token"]
            self.assertEqual(report["meeting_manager"],"Кирилл Гринёв")
            self.assertEqual(request(app,"/api/history/open",{"review_token":token},other)[0],404)
            self.assertEqual(request(app,"/api/assistant/ask",{"review_token":token,"question":"Что должен сделать менеджер?","mode":"local","synthetic":True},h)[0],200)
            code,raw,_=request(app,"/api/drafts",{"review_token":token,"version":report["version"],"decisions":[{"id":"M01","decision":"confirm"}]},h)
            self.assertEqual(code,200,raw); draft=json.loads(raw)
            with patch.object(app.crm.provider,"deal",return_value={"id":"deal1","name":"Учебная сделка"}):
                code,raw,_=request(app,"/api/crm/preview",{"review_token":token,"version":draft["version"],"deal_id":"deal1"},h)
                self.assertEqual(code,200,raw); tasks=json.loads(raw)["tasks"]
                self.assertEqual(len(tasks),1); self.assertEqual(tasks[0]["assigned_user_id"],"evaluator1")
            activity=activity_report(path/"vektor.sqlite3",evaluator)
            self.assertEqual(len(activity["meetings"]),1); self.assertEqual(activity["assistant_turns"],1)
            self.assertEqual(activity["event_counts"]["assistant_asked"],1)
            self.assertEqual(activity["meetings"][0]["decisions"],{"confirm":1})
            self.assertEqual(activity_report(path/"vektor.sqlite3",MANAGER)["meetings"],[])
            self.assertNotIn(password.encode(),(path/"vektor.sqlite3").read_bytes())

    def test_manager_login_subscription_isolation_and_assignment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            # Existing two-account installation and guest session survive provisioning.
            store = Storage(path / "vektor.sqlite3", CREDS)
            guest = store.create_guest()
            app = App(runtime=path, credentials={**CREDS, MANAGER: PASSWORD},
                      public=False, auth_required=True, crm_config=CONFIG)
            self.assertTrue(app.store.session(guest))
            status, data, headers = request(app, "/api/login", {"username": MANAGER, "password": PASSWORD})
            self.assertEqual(status, 200)
            auth = {"HTTP_COOKIE": headers["Set-Cookie"].split(";", 1)[0],
                    "HTTP_X_CSRF_TOKEN": json.loads(data)["csrf"]}
            _, session, _ = request(app, "/api/session", headers=auth)
            self.assertTrue(json.loads(session)["subscribed"])
            status, raw, _ = request(app, "/api/analyze", {"text": "Менеджер: Отправлю документы до 30 декабря 2026.", "synthetic": True, "mode": "local"}, auth)
            self.assertEqual(status, 200, raw)
            report = json.loads(raw)
            record = app.store.get(MANAGER, report["review_token"])
            self.assertEqual(record["report"]["meeting_manager"], MANAGER)
            self.assertEqual(app.store.list("demo-plus"), [])
            for name in (MANAGER, manager_name(app.store.session(guest)["username"])):
                tasks = app.crm._assign_tasks([{"owner": name}])
                self.assertEqual(tasks[0]["assigned_user_id"], "manager1")
                self.assertEqual(tasks[0]["team_id"], "team1")
                self.assertIsNone(app.crm._task_blocker(tasks))
            self.assertNotIn(PASSWORD.encode(), (path / "vektor.sqlite3").read_bytes())
            self.assertTrue(Storage(path / "vektor.sqlite3", CREDS).authenticate(MANAGER, PASSWORD))

    def test_manager_history_isolation_persistence_and_removal(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            creds={**CREDS,MANAGER:PASSWORD}
            app=App(runtime=path,credentials=creds,public=False,auth_required=True,crm_config=CONFIG)
            def manager_auth(app):
                status,data,headers=request(app,"/api/login",{"username":MANAGER,"password":PASSWORD})
                self.assertEqual(status,200)
                return {"HTTP_COOKIE":headers["Set-Cookie"].split(";",1)[0],"HTTP_X_CSRF_TOKEN":json.loads(data)["csrf"]}
            h=manager_auth(app); other=login(app)
            status,raw,_=request(app,"/api/analyze",{"text":"Менеджер: Подтверждаю скидку 8%.","mode":"local","synthetic":True},h)
            self.assertEqual(status,200,raw)
            token=json.loads(raw)["review_token"]
            payload={"review_token":token}
            self.assertEqual(request(app,"/api/assistant/attachments/add",{**payload,"title":"Письмо","kind":"other","text":"Учебное письмо о скидке.","synthetic":True},h)[0],200)
            self.assertEqual(request(app,"/api/assistant/ask",{**payload,"question":"Какая скидка?","mode":"local","synthetic":True},h)[0],200)
            self.assertEqual(json.loads(request(app,"/api/history",headers=other)[1]),[])
            for endpoint in ("open","delete"):
                self.assertEqual(request(app,"/api/history/"+endpoint,payload,other)[0],404)
            restarted=App(runtime=path,credentials=creds,public=False,auth_required=True,crm_config=CONFIG)
            new_auth=manager_auth(restarted)
            self.assertEqual(len(json.loads(request(restarted,"/api/history",headers=new_auth)[1])),1)
            self.assertEqual(request(restarted,"/api/history/open",payload,new_auth)[0],200)
            self.assertEqual(request(restarted,"/api/history/delete",payload,new_auth)[0],200)
            self.assertEqual(json.loads(request(restarted,"/api/history",headers=new_auth)[1]),[])
            self.assertEqual(request(restarted,"/api/history/open",payload,new_auth)[0],404)
            with restarted.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM meeting_materials").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT count(*) FROM assistant_turns").fetchone()[0],0)

    def test_optional_secret_and_distinct_passwords(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
            path = Path(folder) / ".env"
            path.write_text(f"MVP_PLUS_PASSWORD={CREDS['demo-plus']}\nMVP_FREE_PASSWORD={CREDS['demo-free']}\nMVP_MANAGER_PASSWORD={PASSWORD}\n")
            self.assertEqual(account_settings(path), {**CREDS, MANAGER: PASSWORD})
            with self.assertRaises(ValueError):
                Storage(path.parent / "test.sqlite3", {**CREDS, MANAGER: CREDS["demo-plus"]})


if __name__ == "__main__":
    unittest.main()
