from __future__ import annotations
import argparse
import os
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler
from .webapp import App
from src.retriever import ROOT


class ThreadServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass  # no raw URLs or data in console; technical metadata via runtime/events.jsonl


def main(open_browser=False):
    p = argparse.ArgumentParser(description="Vektor B2B meeting MVP")
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8765")))
    group = p.add_mutually_exclusive_group()
    group.add_argument("--fast", dest="fast_pipeline", action="store_true", help="Enable experimental batch processing")
    group.add_argument("--stable", dest="fast_pipeline", action="store_false", help="Restore original individual checks")
    group.add_argument("--optimized", action="store_true", help="Opt in to the latency optimization experiment")
    p.set_defaults(fast_pipeline=None)
    args = p.parse_args()
    # PyCharm/local launches read the single toggle from .env; explicit environment wins.
    auth = os.getenv("MVP_AUTH_REQUIRED")
    if auth is None:
        env_path = Path(os.getenv("MVP_ENV_FILE", str(ROOT / ".env")))
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8-sig").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "MVP_AUTH_REQUIRED":
                    auth = value.strip().strip('"').strip("'")
    if auth is not None and auth not in ("0", "1"):
        p.error("MVP_AUTH_REQUIRED must be 0 or 1.")
    app = App(auth_required=(auth != "0"), fast_pipeline=args.fast_pipeline,
              optimized_pipeline=True if args.optimized else None)
    if args.host not in ("127.0.0.1", "localhost", "::1") and not app.public:
        p.error("Non-local bind requires MVP_PUBLIC=1 and HTTPS via a trusted reverse proxy.")
    with make_server(args.host, args.port, app, server_class=ThreadServer, handler_class=QuietHandler) as server:
        print(f"Vektor MVP: http://{args.host}:{args.port}", flush=True)
        print(f"Pipeline: {'optimized' if app.factory.optimized_pipeline else 'batch' if app.factory.fast_pipeline else 'stable'}", flush=True)
        print(("Sign in with a configured account." if app.auth_required else "Guest mode; browser-isolated session.") + " Public use requires TLS reverse proxy.", flush=True)
        if open_browser and args.host in ("127.0.0.1", "localhost"):
            import webbrowser, threading
            threading.Timer(.4, webbrowser.open, args=(f"http://{args.host}:{server.server_port}/",)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
