"""Isolated CP4 request transports; never connects to an externally hosted app."""
import http.client
import io
import json
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

# Known fixture credentials only. Never use these on a deployed service.
CREDS = {"demo-plus": "test-plus-only-123456", "demo-free": "test-free-only-123456"}


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_args):
        pass


class AcceptanceTransport:
    """Run the same acceptance checks via WSGI or a real loopback TCP/HTTP socket."""

    def __init__(self, mode, app):
        self.mode = mode
        self.server = self.thread = None
        self.app = app
        if mode == "http":
            self.server = make_server("127.0.0.1", 0, app, handler_class=QuietHandler)
            self.thread = threading.Thread(target=self.server.serve_forever,
                                           kwargs={"poll_interval": 0.05}, daemon=True)
            self.thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self.server is not None:
            self.server.shutdown()
            self.thread.join()
            self.server.server_close()
            self.server = self.thread = None

    def restart(self, app):
        mode = self.mode
        self.close()
        self.__init__(mode, app)

    def request(self, path, body=None, headers=None):
        headers = headers or {}
        raw = json.dumps(body, ensure_ascii=False).encode("utf8") if body is not None else b""
        method = "POST" if body is not None else "GET"
        if self.mode == "http":
            conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=350)
            try:
                actual_headers = {"Content-Type": "application/json",
                                  "Origin": f"http://127.0.0.1:{self.server.server_port}"}
                actual_headers.update({key.removeprefix("HTTP_").replace("_", "-"): val
                                       for key, val in headers.items()})
                conn.request(method, path, body=raw if body is not None else None, headers=actual_headers)
                with conn.getresponse() as resp:
                    return resp.status, resp.read(), {k.lower(): v for k, v in resp.getheaders()}
            finally:
                conn.close()
        env = {"PATH_INFO": path, "REQUEST_METHOD": method, "CONTENT_TYPE": "application/json",
               "CONTENT_LENGTH": str(len(raw)), "HTTP_HOST": "localhost:8765",
               "wsgi.input": io.BytesIO(raw), **headers}
        result = []
        data = b"".join(self.app(env, lambda s, h: result.extend([s, h])))
        return int(result[0].split()[0]), data, {k.lower(): v for k, v in result[1]}

    def login(self, username):
        status, data, headers = self.request("/api/login", {"username": username, "password": CREDS[username]})
        if status != 200:
            raise RuntimeError(f"Fixture login failed: HTTP {status}")
        return {"HTTP_COOKIE": headers["set-cookie"].split(";", 1)[0],
                "HTTP_X_CSRF_TOKEN": json.loads(data)["csrf"]}
