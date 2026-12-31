import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mvp_tests.auth_fixture import CREDS, login, request
from vektor.webapp import App

TEXT = "Менеджер: Подтверждаю скидку 8%.\nМенеджер: Предоставим скидку 25%."
BODY = {"text": TEXT, "mode": "local", "synthetic": True}


class GuestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.app = App(runtime=self.path, auth_required=False, public=True)

    def req(self, path, body=None, headers=None, app=None):
        status, raw, response_headers = request(app or self.app, path, body, headers)
        return status, json.loads(raw), response_headers

    def guest(self, headers=None):
        code, data, hdr = self.req("/api/session", headers=headers)
        self.assertEqual(code, 200)
        self.assertTrue(data["guest"] and data["subscribed"])
        self.assertEqual(data["username"], "Гость")
        cookie = hdr["Set-Cookie"]
        self.assertIn("HttpOnly; SameSite=Strict; Secure", cookie)
        self.assertTrue(cookie.startswith("vektor_guest="))
        return {"HTTP_COOKIE": cookie.split(";", 1)[0], "HTTP_X_CSRF_TOKEN": data["csrf"]}

    def test_guest_pipeline_and_persistence(self):
        guest = self.guest()
        self.assertEqual(self.req("/api/config", headers=guest)[0], 200)
        status, report, _ = self.req("/api/analyze", BODY, guest)
        self.assertEqual(status, 200, report)
        decisions = [{"id": "M01", "decision": "confirm"}, {"id": "M02", "decision": "revise"}]
        status, draft, _ = self.req("/api/drafts", {"review_token": report["review_token"], "version": 1, "decisions": decisions}, guest)
        self.assertEqual(status, 200, draft)
        self.assertIn("не можем", draft["email"])
        self.assertTrue(draft["crm"])
        restarted = App(runtime=self.path, auth_required=False, public=True)
        self.assertEqual(self.req("/api/history", headers=guest, app=restarted)[1][0]["id"], report["review_token"])

    def test_isolated_guests_and_csrf(self):
        a, b = self.guest(), self.guest()
        _, report, _ = self.req("/api/analyze", BODY, a)
        token = report["review_token"]
        self.assertEqual(self.req("/api/history", headers=b)[1], [])
        self.assertEqual(self.req("/api/history/open", {"review_token": token}, b)[0], 404)
        self.assertEqual(self.req("/api/history/delete", {"review_token": token}, b)[0], 404)
        self.assertEqual(self.req("/api/analyze", BODY, {"HTTP_COOKIE": a["HTTP_COOKIE"]})[0], 403)
        self.assertEqual(self.req("/api/analyze", BODY, {**a, "HTTP_ORIGIN": "https://other.test"})[0], 403)
        self.assertEqual(self.req("/api/session", headers={"HTTP_SEC_FETCH_SITE": "cross-site"})[0], 403)
        self.assertEqual(self.req("/api/analyze", BODY)[0], 401)

    def test_reversible_auth_does_not_share_old_account_history(self):
        auth = App(runtime=self.path, credentials=CREDS, auth_required=True, public=False)
        normal = login(auth)
        status, report, _ = self.req("/api/analyze", BODY, normal, auth)
        self.assertEqual(status, 200)
        guest = self.guest(normal)
        self.assertEqual(self.req("/api/history", headers=guest)[1], [])
        self.assertEqual(self.req("/api/history/open", {"review_token": report["review_token"]}, guest)[0], 404)
        self.assertEqual(self.req("/api/login", {"username": "demo-plus", "password": CREDS["demo-plus"]})[0], 404)
        self.assertFalse(self.req("/api/session", headers=guest, app=auth)[1]["authenticated"])
        self.assertEqual(self.req("/api/history", headers=normal, app=auth)[1][0]["id"], report["review_token"])

    def test_public_live_guard_and_expiry(self):
        guest = self.guest()
        self.assertFalse(self.app.allow_custom_live)
        with patch.object(self.app.factory, "create") as factory:
            self.assertEqual(self.req("/api/analyze", {**BODY, "mode": "live"}, guest)[0], 400)
            factory.assert_not_called()
        self.assertEqual(self.req("/api/analyze", BODY, guest)[0], 200)
        with self.app.store.connect() as db:
            db.execute("UPDATE sessions SET expires=?", (int(time.time())-1,))
        new_guest = self.guest(guest)
        self.assertEqual(self.req("/api/history", headers=new_guest)[1], [])
        with self.app.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM meetings").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
