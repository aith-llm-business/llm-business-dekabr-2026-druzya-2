"""Tests of the acceptance runner itself, without paid requests."""
import json
import socket
import ssl
import tempfile
import unittest
from unittest.mock import patch

from vektor.acceptance_transport import AcceptanceTransport, CREDS
from vektor.network_diagnostics import probe
from vektor.webapp import App
from src.checkpoint3 import BenchmarkError


class NetworkDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.proxy = patch("vektor.network_diagnostics.urllib.request.getproxies", return_value={})
        self.getproxies = self.proxy.start()
        self.addCleanup(self.proxy.stop)

    @patch("vektor.network_diagnostics.urllib.request.proxy_bypass", return_value=False)
    @patch("vektor.network_diagnostics.urllib.request.build_opener")
    def test_configured_proxy_uses_gateway_transport_without_disclosing_address(self, opener, _bypass):
        self.getproxies.return_value = {"https": "http://example.invalid:8080"}
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 401
        result = probe("https://disputa.ru/api/llm/v1/models")
        self.assertTrue(result["reachable"])
        self.assertNotIn("example.invalid", json.dumps(result))
        request = opener.return_value.open.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))

    @patch("vektor.network_diagnostics.socket.getaddrinfo", side_effect=socket.gaierror(11001, "lookup failed"))
    @patch("vektor.network_diagnostics.socket.create_connection")
    def test_dns_failure_prevents_connection(self, connect, _lookup):
        result = probe("https://disputa.ru/api/llm/v1/models")
        self.assertEqual(result["stage"], "dns")
        self.assertEqual(result["errno"], 11001)
        self.assertFalse(result["reachable"])
        connect.assert_not_called()

    @patch("vektor.network_diagnostics.socket.getaddrinfo", return_value=[object()])
    @patch("vektor.network_diagnostics.socket.create_connection", side_effect=PermissionError(13, "denied"))
    def test_tcp_denial_is_not_model_failure(self, _connect, _lookup):
        result = probe("https://disputa.ru/api/llm/v1/models")
        self.assertEqual((result["stage"], result["error_type"]), ("tcp", "PermissionError"))
        self.assertFalse(result["reachable"])

    @patch("vektor.network_diagnostics.socket.getaddrinfo", return_value=[object()])
    @patch("vektor.network_diagnostics.socket.create_connection")
    @patch("vektor.network_diagnostics.ssl.create_default_context")
    def test_tls_verification_failure(self, context, _connect, _lookup):
        context.return_value.wrap_socket.side_effect = ssl.SSLCertVerificationError("invalid")
        result = probe("https://disputa.ru/api/llm/v1/models")
        self.assertEqual(result["stage"], "tls")
        self.assertFalse(result["reachable"])

    @patch("vektor.network_diagnostics.socket.getaddrinfo", return_value=[object()])
    @patch("vektor.network_diagnostics.socket.create_connection")
    @patch("vektor.network_diagnostics.ssl.create_default_context")
    @patch("vektor.network_diagnostics.http.client.HTTPSConnection")
    def test_unauthenticated_status_is_only_transport_evidence(self, https, context, _connect, _lookup):
        context.return_value.wrap_socket.return_value.__enter__.return_value.version.return_value = "TLSv1.3"
        conn = https.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        for status, expected in [(200, True), (401, True), (403, True), (404, True), (302, False), (407, False), (429, False), (503, False)]:
            with self.subTest(status=status):
                response.status = status
                r = probe("https://disputa.ru/api/llm/v1/models")
                self.assertEqual(r["reachable"], expected)
                self.assertEqual(r["http_status"], status)
                self.assertNotIn("Authorization", conn.request.call_args.kwargs["headers"])
                self.assertEqual(conn.request.call_args.args, ("GET", "/api/llm/v1/models"))


class AcceptanceTransportTests(unittest.TestCase):
    @patch("vektor.live.live_settings", return_value="fixture-only-not-a-real-key")
    @patch("vektor.live.RuntimeClient._post_once", side_effect=BenchmarkError("connection_or_response_error"))
    def test_live_outage_does_not_confirm_or_export_over_http(self, model, _settings):
        with tempfile.TemporaryDirectory() as runtime:
            app = App(public=False, runtime=runtime, credentials=CREDS, auth_required=True,
                      optimized_pipeline=True, allow_custom_live=True, crm_config={"MVP_CRM_MODE": "demo"})
            with AcceptanceTransport("http", app) as http:
                headers = http.login("demo-plus")
                payload = {"text": "Менеджер: Подтверждаю скидку 8%.", "mode": "live", "synthetic": True}
                status, raw, _ = http.request("/api/analyze", payload, headers)
                self.assertEqual(status, 200)
                report = json.loads(raw)
                self.assertFalse(report["complete"])
                self.assertFalse(report["extraction_complete"])
                self.assertTrue(report["items"])
                self.assertTrue(all(not row["confirmable"] for row in report["items"]))
                status, _, _ = http.request("/api/drafts", {
                    "review_token": report["review_token"], "version": report["version"],
                    "decisions": [{"id": report["items"][0]["id"], "decision": "confirm"}],
                    "email_mode": "template"}, headers)
                self.assertEqual(status, 400)
                status, raw, _ = http.request("/api/crm/history", headers=headers)
                self.assertEqual((status, json.loads(raw)), (200, []))
                self.assertEqual(http.request("/health")[0], 200)
                status, raw, _ = http.request("/api/analyze", {**payload, "mode": "local"}, headers)
                recovered = json.loads(raw)
                self.assertEqual(status, 200)
                self.assertTrue(recovered["complete"])
                self.assertEqual(recovered["mode"], "local")
                self.assertTrue(model.called)
    def test_real_http_auth_and_subscription(self):
        with tempfile.TemporaryDirectory() as runtime:
            app = App(public=False, runtime=runtime, credentials=CREDS, auth_required=True,
                      crm_config={"MVP_CRM_MODE": "demo"})
            with AcceptanceTransport("http", app) as http:
                self.assertEqual(http.request("/health")[0], 200)
                self.assertEqual(http.request("/api/history")[0], 401)
                headers = http.login("demo-free")
                status, body, _ = http.request("/api/analyze", {"text": "training", "mode": "local", "synthetic": True}, headers)
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body)["code"], "subscription_required")
                bad_headers = {**headers, "HTTP_X_CSRF_TOKEN": "wrong"}
                status, _, _ = http.request("/api/analyze", {"text": "training"}, bad_headers)
                self.assertEqual(status, 403)
                server_port = http.server.server_port
                app2 = App(public=False, runtime=runtime, credentials=CREDS, auth_required=True,
                           crm_config={"MVP_CRM_MODE": "demo"})
                http.restart(app2)
                self.assertEqual(http.request("/health")[0], 200)
                self.assertTrue(server_port > 0)


if __name__ == "__main__":
    unittest.main()
