import json
import tempfile
import unittest
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from vektor.webapp import App
from vektor.crm import EspoCRM, CRMUnavailable
from mvp_tests.auth_fixture import CREDS, request, login

BODY = {"text":"Менеджер: Подтверждаю скидку 8%.\nМенеджер: Предоставим скидку 25%.\nМенеджер: Предоставим скидку 15%.", "mode":"local","synthetic":True}
DEMO = {"MVP_CRM_MODE":"demo"}
ESPO = {"MVP_CRM_MODE":"espo","MVP_CRM_URL":"https://crm.example.test","MVP_CRM_API_KEY":"test-api-key","MVP_CRM_TEST_DEAL_IDS":"synthetic1"}


class CRMTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.app=App(runtime=self.path, auth_required=False, crm_config=DEMO)
        self.headers=self.guest()

    def req(self,path,body=None,headers=None,app=None):
        code,raw,_=request(app or self.app,path,body,self.headers if headers is None else headers)
        return code,json.loads(raw)

    def guest(self, app=None):
        code,raw,h=request(app or self.app,"/api/session")
        self.assertEqual(code,200)
        return {"HTTP_COOKIE":h["Set-Cookie"].split(";")[0],"HTTP_X_CSRF_TOKEN":json.loads(raw)["csrf"]}

    def draft(self, app=None, headers=None, deal="demo-alpha"):
        code,r=self.req("/api/analyze",BODY,headers,app)
        self.assertEqual(code,200,r)
        decisions=[{"id":"M01","decision":"confirm"},{"id":"M02","decision":"reject"}]
        code,d=self.req("/api/drafts",{"review_token":r["review_token"],"version":1,"decisions":decisions},headers,app)
        self.assertEqual(code,200,d)
        return {"review_token":r["review_token"],"version":d["version"],"deal_id":deal}

    def preview(self, p, app=None, headers=None):
        code,d=self.req("/api/crm/preview",p,headers,app)
        self.assertEqual(code,200,d)
        self.assertIn("Противоречия", d["text"])
        self.assertIn("15%",d["text"])
        self.assertIn("требует согласования", d["text"])
        return {**p,"fingerprint":d["fingerprint"],"confirmed":True}

    def test_demo_end_to_end_persistence_and_dedup(self):
        self.assertEqual(len(self.req("/api/crm/deals")[1]["deals"]),3)
        p=self.draft()
        send=self.preview(p)
        self.assertEqual(self.req("/api/crm/history")[1],[])
        self.assertEqual(self.req("/api/crm/send",{**send,"confirmed":False})[0],400)
        code, row=self.req("/api/crm/send",send)
        self.assertEqual(code,200,row)
        self.assertEqual(row["status"],"saved")
        self.assertIn("15%",row["demo_text"])
        self.assertEqual(self.req("/api/crm/send",send)[1]["id"],row["id"])
        restarted=App(runtime=self.path,auth_required=False,crm_config=DEMO)
        self.assertEqual(len(self.req("/api/crm/history",app=restarted)[1]),1)
        self.assertEqual(self.req("/api/crm/note",{"operation":row["id"]},app=restarted)[1]["demo_text"],row["demo_text"])

    def test_isolation_csrf_and_preview_integrity(self):
        p=self.draft(); send=self.preview(p); other=self.guest()
        self.assertEqual(self.req("/api/crm/preview",p,other)[0],404)
        self.assertEqual(self.req("/api/crm/send",send,{"HTTP_COOKIE":self.headers["HTTP_COOKIE"]})[0],403)
        self.assertEqual(self.req("/api/crm/send",{**send,"deal_id":"demo-horizon"})[0],400)
        self.assertEqual(self.req("/api/crm/send",{**send,"fingerprint":"invalid"})[0],400)
        row=self.req("/api/crm/send",send)[1]
        self.assertEqual(self.req("/api/crm/history",headers=other)[1],[])
        self.assertEqual(self.req("/api/crm/note",{"operation":row["id"]},other)[0],404)

    def test_version_and_edited_text(self):
        p=self.draft(); send=self.preview(p)
        code,d=self.req("/api/draft/save",{"review_token":p["review_token"],"version":p["version"],"subject":"test","email":"test","crm":"Ручное дополнение."})
        self.assertEqual(code,200,d)
        self.assertEqual(self.req("/api/crm/send",send)[0],409)
        p["version"]=d["version"]
        code,d=self.req("/api/crm/preview",p)
        self.assertEqual(code,200,d)
        self.assertIn("Ручное дополнение",d["text"])
        self.assertIn("25%",d["text"])

    def test_real_adapter_and_unknown_no_retry(self):
        app=App(runtime=self.path,auth_required=False,crm_config=ESPO)
        p=self.draft(app=app,deal="synthetic1")
        provider=app.crm.provider
        with patch.object(provider,"_call",side_effect=lambda method,path,payload=None: {"id":"synthetic1","name":"Учебная сделка"} if method=="GET" else {"id":"note1"}) as call:
            send=self.preview(p,app)
            self.assertEqual(self.req("/api/crm/history",app=app)[1],[])
            code,row=self.req("/api/crm/send",send,app=app)
            self.assertEqual(code,200,row)
            self.assertEqual(row["external_id"],"note1")
            self.assertIsNone(row["demo_text"])
            self.req("/api/crm/send",send,app=app)
            posts=[args for args in call.call_args_list if args.args[0]=="POST"]
            self.assertEqual(len(posts),1)
            self.assertEqual(posts[0].args[1],"Note")
            self.assertEqual(posts[0].args[2]["parentType"],"Opportunity")
            self.assertEqual(posts[0].args[2]["parentId"],"synthetic1")
        p=self.draft(app=app,deal="synthetic1")
        with patch.object(provider,"deal",return_value={"id":"synthetic1","name":"Учебная сделка"}),patch.object(provider,"post",side_effect=CRMUnavailable()) as post:
            send=self.preview(p,app)
            self.assertEqual(self.req("/api/crm/send",send,app=app)[1]["status"],"unknown")
            self.assertEqual(self.req("/api/crm/send",send,app=app)[1]["status"],"unknown")
            post.assert_called_once()

    def test_http_wire_contract(self):
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def reply(self,payload):
                raw=json.dumps(payload).encode()
                self.send_response(200); self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(raw))); self.end_headers()
                self.wfile.write(raw)
            def do_GET(self):
                seen.append(("GET",self.path,self.headers.get("X-Api-Key")))
                self.reply({"id":"synthetic1","name":"Учебная сделка"})
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(("POST",self.path,self.headers.get("X-Api-Key"),payload))
                self.reply({"id":"note-wire"})
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            cfg={**ESPO,"MVP_CRM_URL":f"http://127.0.0.1:{server.server_port}"}
            app=App(runtime=self.path,auth_required=False,crm_config=cfg)
            p=self.draft(app=app,deal="synthetic1")
            send=self.preview(p,app)
            code,row=self.req("/api/crm/send",send,app=app)
            self.assertEqual(code,200,row)
            self.assertEqual(row["external_id"],"note-wire")
            posts=[r for r in seen if r[0]=="POST"]
            self.assertEqual(len(posts),1)
            self.assertEqual(posts[0][:3],("POST","/api/v1/Note","test-api-key"))
            self.assertEqual(posts[0][3]["type"],"Post")
            self.assertEqual(posts[0][3]["parentId"],"synthetic1")
            self.assertIn("25%",posts[0][3]["post"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_disabled_and_subscription(self):
        public=App(runtime=self.path,auth_required=False,public=True,crm_config=ESPO)
        self.assertEqual(public.crm.mode,"off")
        self.assertEqual(self.req("/api/crm/deals",app=public)[0],400)
        paid=App(runtime=self.path,auth_required=True,credentials=CREDS,crm_config=DEMO)
        free=login(paid,"demo-free")
        self.assertEqual(self.req("/api/crm/deals",headers=free,app=paid)[0],403)
        for url in ("http://external.test","https://user:password@external.test","https://example.test?q=1"):
            with self.assertRaises(ValueError):
                EspoCRM(url,"test-key",["deal1"])


if __name__=="__main__":
    unittest.main()
