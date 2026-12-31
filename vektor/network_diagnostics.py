"""Free, unauthenticated DNS/TCP/TLS/HTTP diagnostics for known course endpoints."""
import argparse
import http.client
import json
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from src.disputa_api import BASE_URL, GatewayError, NoRedirect

TARGETS = {
    "disputa": BASE_URL + "/models",
    "vektor": "https://9949715-ec95864.twc1.net/health",
    "control": "https://github.com/",
}


def _reachable_status(status):
    # Redirects are intentionally rejected by the frozen gateway client.
    return 200 <= status < 300 or status in (400, 401, 403, 404, 405, 422)


def probe(url, timeout=5):
    """Do not send API keys, cookies, request bodies, or follow redirects."""
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname:
        raise ValueError("Expected HTTPS URL")
    started = time.monotonic()
    result = {"host": target.hostname, "purpose": "unauthenticated HTTPS reachability",
              "stage": "dns", "reachable": False}
    port = target.port or 443
    # Follow the same pre-existing proxy policy as the actual urllib LLM client.
    # Never change proxy settings or log proxy URLs/credentials.
    if urllib.request.getproxies().get("https") and not urllib.request.proxy_bypass(target.hostname):
        result["stage"] = "configured_proxy_https"
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Vektor-CP4-reachability"})
            try:
                with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
                    result["http_status"] = response.status
            except urllib.error.HTTPError as exc:
                result["http_status"] = exc.code
            result["reachable"] = _reachable_status(result["http_status"])
            if result["reachable"]:
                result["stage"] = "complete"
        except (OSError, GatewayError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            result["error_type"] = type(reason).__name__
            if getattr(reason, "errno", None) is not None:
                result["errno"] = reason.errno
        result["elapsed_s"] = round(time.monotonic() - started, 3)
        return result
    try:
        addresses = socket.getaddrinfo(target.hostname, port, type=socket.SOCK_STREAM)
        result["dns_records"] = len(addresses)
        result["stage"] = "tcp"
        with socket.create_connection((target.hostname, port), timeout=timeout) as connection:
            result["stage"] = "tls"
            with ssl.create_default_context().wrap_socket(connection, server_hostname=target.hostname) as secure:
                result["tls_version"] = secure.version()
        result["stage"] = "http"
        conn = http.client.HTTPSConnection(target.hostname, port, timeout=timeout)
        try:
            conn.request("GET", target.path or "/", headers={"User-Agent": "Vektor-CP4-reachability"})
            with conn.getresponse() as response:
                result["http_status"] = response.status
            # 401/403/404/405 prove HTTPS is reachable but do not prove authentication
            # or availability of any particular model. No paid generation is requested.
            result["reachable"] = _reachable_status(result["http_status"])
            result["stage"] = "complete" if result["reachable"] else "http"
        finally:
            conn.close()
    except (OSError, http.client.HTTPException) as exc:
        result["error_type"] = type(exc).__name__
        if getattr(exc, "errno", None) is not None:
            result["errno"] = exc.errno
    result["elapsed_s"] = round(time.monotonic() - started, 3)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output; previous evidence is immutable.")
    results = {"created_at_utc": datetime.now(timezone.utc).isoformat(),
               "paid_calls": 0, "targets": {key: probe(url) for key, url in TARGETS.items()}}
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")
    print(json.dumps(results, indent=2))
    return 0 if results["targets"]["disputa"]["reachable"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
