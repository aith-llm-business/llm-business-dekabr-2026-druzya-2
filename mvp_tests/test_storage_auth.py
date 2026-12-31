import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vektor.webapp import App
from vektor.storage import RETENTION
from vektor.live import DurableBudget, UncappedRuntimeBudget, RunBudget, LiveBackend
from vektor.backup import backup_database
from src.checkpoint3 import BenchmarkError
from mvp_tests.auth_fixture import CREDS, login, request

TEXT = "Менеджер: Подтверждаю скидку 8%.\nМенеджер: Предоставим скидку 25%."
ANALYZE = {"text":TEXT,"synthetic":True,"mode":"local"}


class AccountStorageTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.app=App(runtime=self.path,credentials=CREDS,public=False)
        self.plus=login(self.app);self.free=login(self.app,"demo-free")

    def req(self,path,body=None,headers=None,app=None):
        status,raw,response_headers=request(app or self.app,path,body,headers)
        return status,json.loads(raw),response_headers

    def analyze(self):
        status,result,_=self.req("/api/analyze",ANALYZE,self.plus)
        self.assertEqual(status,200,result)
        return result

    def test_auth_subscription_and_server_gates(self):
        self.assertEqual(self.req("/api/config")[0],401)
        self.assertEqual(self.req("/api/analyze",ANALYZE)[0],401)
        self.assertTrue(self.req("/api/session",headers=self.plus)[1]["subscribed"])
        self.assertFalse(self.req("/api/session",headers=self.free)[1]["subscribed"])
        for path in ("/api/import","/api/analyze","/api/drafts","/api/review/save","/api/draft/save","/api/draft/task-dates"):
            with patch.object(self.app.factory,"create") as factory:
                status,result,_=self.req(path,ANALYZE,self.free)
                self.assertEqual(status,403,path);self.assertEqual(result["code"],"subscription_required");factory.assert_not_called()
        self.assertEqual(self.req("/api/knowledge",headers=self.free)[0],200)
        with self.app.store.connect() as db:db.execute("UPDATE accounts SET subscription=0 WHERE username='demo-plus'")
        self.assertEqual(self.req("/api/analyze",ANALYZE,self.plus)[0],403)

    def test_origin_csrf_and_logout(self):
        self.assertEqual(self.req("/api/login",{"username":"demo-plus","password":CREDS["demo-plus"]},{"HTTP_ORIGIN":"https://evil.test"})[0],403)
        self.assertEqual(self.req("/api/analyze",ANALYZE,{**self.plus,"HTTP_X_CSRF_TOKEN":"forged"})[0],403)
        self.assertEqual(self.req("/api/analyze",ANALYZE,{**self.plus,"HTTP_ORIGIN":"https://evil.test"})[0],403)
        status,_,hdr=self.req("/api/logout",{},self.plus);self.assertEqual(status,200);self.assertIn("Max-Age=0",hdr["Set-Cookie"])
        self.assertEqual(self.req("/api/config",headers=self.plus)[0],401)

    def test_login_rate_and_generic_error(self):
        body={"username":"demo-plus","password":"wrong-password"}
        for _ in range(4):self.assertEqual(self.req("/api/login",body)[0],401)
        self.assertEqual(self.req("/api/login",body)[0],429)
        self.assertEqual(self.req("/api/login",{"username":"unknown","password":"wrong"})[1]["error"],"Неверный логин или пароль.")

    def test_cookie_hash_and_expiry(self):
        status,_,hdr=self.req("/api/login",{"username":"demo-plus","password":CREDS["demo-plus"]})
        self.assertEqual(status,200);self.assertIn("HttpOnly",hdr["Set-Cookie"]);self.assertIn("SameSite=Strict",hdr["Set-Cookie"])
        raw=self.path.joinpath("vektor.sqlite3").read_bytes()
        self.assertNotIn(CREDS["demo-plus"].encode(),raw);self.assertNotIn(self.plus["HTTP_COOKIE"].split("=",1)[1].encode(),raw)
        with self.app.store.connect() as db:db.execute("UPDATE sessions SET expires=?",(int(time.time())-1,))
        self.assertEqual(self.req("/api/config",headers=self.plus)[0],401)
        public=App(runtime=self.path,credentials=CREDS,public=True)
        _,_,h=self.req("/api/login",{"username":"demo-plus","password":CREDS["demo-plus"]},app=public)
        self.assertIn("; Secure",h["Set-Cookie"])

    def test_persistence_review_edits_and_reopen(self):
        r=self.analyze();token=r["review_token"]
        decisions=[{"id":"M01","decision":"confirm"},{"id":"M02","decision":"revise"}]
        status,s,_=self.req("/api/review/save",{"review_token":token,"version":1,"decisions":decisions},self.plus);self.assertEqual(status,200,s)
        # New instance with same DB and existing session.
        reopened=App(runtime=self.path,credentials=CREDS,public=False)
        status,record,_=self.req("/api/history/open",{"review_token":token},self.plus,reopened)
        self.assertEqual(status,200,record);self.assertEqual(record["decisions"],decisions);self.assertEqual(record["transcript"],TEXT)
        status,draft,_=self.req("/api/drafts",{"review_token":token,"version":s["version"],"decisions":decisions},self.plus,reopened)
        self.assertEqual(status,200,draft);self.assertIn("не можем",draft["email"])
        edits={"subject":"Тема после проверки","email":"Текст после проверки","crm":"Ручная запись"}
        status,saved,_=self.req("/api/draft/save",{"review_token":token,"version":draft["version"],**edits},self.plus,reopened)
        self.assertEqual(status,200,saved)
        status,item,_=self.req("/api/history/open",{"review_token":token},self.plus,reopened)
        self.assertEqual(status,200);self.assertEqual(item["edits"],edits);self.assertEqual(item["draft"]["email"],draft["email"])
        self.assertEqual(self.req("/api/review/save",{"review_token":token,"version":1,"decisions":[]},self.plus,reopened)[0],409)
        status,_,_=self.req("/api/review/save",{"review_token":token,"version":saved["version"],"decisions":[]},self.plus,reopened);self.assertEqual(status,200)
        self.assertIsNone(self.req("/api/history/open",{"review_token":token},self.plus,reopened)[1]["draft"])

    def test_owner_isolation_delete_and_expiry(self):
        r=self.analyze();token=r["review_token"]
        self.assertEqual(self.req("/api/history",headers=self.free)[1],[])
        for path in ("/api/history/open","/api/history/delete"):
            self.assertEqual(self.req(path,{"review_token":token},self.free)[0],404)
        # Activate second account to exercise authorization separately from subscription.
        with self.app.store.connect() as db:db.execute("UPDATE accounts SET subscription=1 WHERE username='demo-free'")
        for path,body in [("/api/drafts",{"decisions":[]}),("/api/review/save",{"decisions":[]}),("/api/draft/save",{"subject":"a","email":"b","crm":"c"}),("/api/draft/task-dates",{"dates":{"M01":"2027-01-01"}})]:
            self.assertEqual(self.req(path,{"review_token":token,"version":1,**body},self.free)[0],404)
        self.assertEqual(self.req("/api/history/delete",{"review_token":token},self.plus)[0],200)
        self.assertEqual(self.req("/api/history/open",{"review_token":token},self.plus)[0],404)

    def test_daily_reserve_survives_restart_and_audit(self):
        payload=b'{"max_tokens":100}'
        first=DurableBudget(self.app.store,.001)
        reserved=first.reserve(payload)
        self.assertGreater(reserved,0)
        second=App(runtime=self.path,credentials=CREDS,public=False)
        budget=DurableBudget(second.store,.001)
        with self.assertRaises(BenchmarkError):budget.reserve(payload)
        self.assertTrue(budget.stopped.is_set())
        self.req("/api/analyze",ANALYZE,self.free)
        with self.app.store.connect() as db:
            rows=db.execute("SELECT event,actor FROM audit_events").fetchall()
            salts=db.execute("SELECT salt FROM accounts").fetchall()
        self.assertIn(("subscription_denied","demo-free"),[tuple(r) for r in rows])
        self.assertEqual(len({r[0] for r in salts}),2)
        token=self.analyze()["review_token"]
        with self.app.store.connect() as db:db.execute("UPDATE meetings SET created=? WHERE id=?",(int(time.time())-RETENTION-1,token))
        self.assertEqual(self.req("/api/history",headers=self.plus)[1],[])
        self.assertEqual(self.req("/api/history/open",{"review_token":token},self.plus)[0],404)

    def test_local_app_has_no_cumulative_reserve_but_preserves_run_caps(self):
        day=int(time.time())//86400
        # Simulate an exhausted historical daily budget, not a change to user DB.
        with self.app.store.connect() as db:
            db.execute("INSERT INTO daily_budget(day,reserved) VALUES(?,?)", (day,1.50))
        with patch.dict("os.environ", {"MVP_PROCESS_RESERVE_USD":"0.001"}):
            reopened=App(runtime=self.path,credentials=CREDS,public=False)
        shared=reopened.factory.shared
        self.assertIsInstance(shared,UncappedRuntimeBudget)
        self.assertIsNone(shared.limit)
        mock_payload=b'{"max_tokens":50000}'
        for _ in range(8):
            run=RunBudget(shared)
            run.reserve(mock_payload)
            with self.assertRaisesRegex(BenchmarkError,"run_budget_exhausted"):
                run.reserve(mock_payload)
        self.assertGreater(shared.reserved,1.50)
        self.assertFalse(shared.stopped.is_set())
        usage=LiveBackend(reopened.factory,SimpleNamespace(calls=[]),run).usage()
        self.assertIsNone(usage["process_limit_usd"])
        self.assertGreater(usage["process_reserved_usd"],1.50)
        self.assertEqual(usage["run_limit_usd"],.45)
        with reopened.store.connect() as db:
            self.assertEqual(db.execute("SELECT reserved FROM daily_budget WHERE day=?",(day,)).fetchone()[0],1.50)
        run=RunBudget(shared,max_calls=1)
        run.reserve(b'{}')
        with self.assertRaisesRegex(BenchmarkError,"run_call_limit"):
            run.wait_for_slot()
        self.assertEqual(shared.retry_429,0)
        self.assertEqual(shared.min_call_interval,2.0)
        shared.stopped.set()
        with self.assertRaisesRegex(BenchmarkError,"experiment_stopped"):
            RunBudget(shared).wait_for_slot()

    def test_public_app_keeps_cumulative_reserve(self):
        with patch.dict("os.environ", {"MVP_PROCESS_RESERVE_USD":"0.001"}):
            public=App(runtime=self.path,credentials=CREDS,public=True)
        self.assertIsInstance(public.factory.shared,DurableBudget)
        self.assertEqual(public.factory.shared.limit,.001)
        payload=b'{"max_tokens":100}'
        public.factory.shared.reserve(payload)
        with self.assertRaisesRegex(BenchmarkError,"estimated_budget_exhausted"):
            public.factory.shared.reserve(payload)

    def test_backup_restore_preserves_meeting_but_revokes_sessions(self):
        token=self.analyze()["review_token"]
        restored=self.path/"restore"
        target=backup_database(self.path/"vektor.sqlite3",restored/"vektor.sqlite3")
        self.assertTrue(target.is_file())
        with self.assertRaises(FileExistsError):backup_database(self.path/"vektor.sqlite3",target)
        app=App(runtime=restored,credentials=CREDS,public=False)
        self.assertEqual(self.req("/api/config",headers=self.plus,app=app)[0],401)
        auth=login(app)
        self.assertEqual(self.req("/api/history/open",{"review_token":token},auth,app)[1]["transcript"],TEXT)


if __name__=="__main__":unittest.main()
