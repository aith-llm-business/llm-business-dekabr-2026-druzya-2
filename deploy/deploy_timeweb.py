"""Fresh Timeweb VPS deployment, run on the operator's own PC with OpenSSH.
No network calls in --check; secrets selected from the ignored local .env only.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
KEY = RUNTIME / "timeweb-deploy-20261230"
DOMAIN = "9949715-ec95864.twc1.net"
IP = "201.34.129.163"


def read_env(path):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[A-Z0-9_]+", k.strip()):
            values[k.strip()] = v.strip().strip("\"").strip("'")
    return values


def config(domain):
    source = read_env(ROOT / ".env")
    cfg = read_env(ROOT / "deploy" / "env.example")
    selected = ("OPENAI_BASE_URL", "OPENAI_API_KEY", "MVP_PLUS_PASSWORD", "MVP_FREE_PASSWORD",
                "MVP_MANAGER_PASSWORD", "MVP_KIRILL_PASSWORD", "MVP_CRM_URL", "MVP_CRM_API_KEY",
                "MVP_CRM_TEST_DEAL_IDS", "MVP_CRM_TASK_TEAM_ID", "MVP_CRM_TASK_OWNER_MAP")
    for key in selected:
        value = source.get(key, "")
        if not value and key != "MVP_CRM_TASK_TEAM_ID":
            raise ValueError(f"Missing required local configuration: {key}")
        if any(c in value for c in "\r\n\0'"):
            raise ValueError(f"Unsupported dotenv value: {key}")
        cfg[key] = value
    cfg["VEKTOR_DOMAIN"] = domain
    passwords = [cfg[k] for k in selected if k.endswith("_PASSWORD")]
    if len(set(passwords)) != 4 or any(not 16 <= len(p) <= 128 for p in passwords):
        raise ValueError("Four distinct account passwords are required")
    mapping = json.loads(cfg["MVP_CRM_TASK_OWNER_MAP"])
    teacher = mapping.get("kirill-grinev")
    if not teacher or teacher != mapping.get("Кирилл Гринёв") or teacher == mapping.get("vektor-manager"):
        raise ValueError("Teacher CRM assignment missing or not separate")
    # Validate exactly the deploy configuration, including the application's release invariants.
    sys.path.insert(0, str(ROOT))
    from vektor.preflight import release_errors
    before = dict(os.environ)
    try:
        os.environ.update(cfg | {"MVP_PUBLIC": "1"})
        errors = release_errors()
    finally:
        os.environ.clear()
        os.environ.update(before)
    if errors:
        raise ValueError("; ".join(errors))
    return cfg


def run(args, *, capture=False):
    return sp.run([str(a) for a in args], check=True, cwd=ROOT,
                  capture_output=capture, text=capture, encoding="utf-8" if capture else None).stdout


def verified_host_key(ip, fingerprint, host_key=None):
    if host_key is None:
        try:
            scan = run(["ssh-keyscan", "-T", "10", "-t", "ed25519", ip], capture=True)
        except sp.CalledProcessError as exc:
            detail = (exc.stderr or "no SSH response").strip()[:600]
            raise RuntimeError(f"SSH key scan failed ({detail}). Check TCP port 22 and SSH service. Alternatively, use --host-key with the public host key from the trusted server console.") from None
        entries = [line.split()[1:] for line in scan.splitlines() if line.split()[:1] == [ip]]
    else:
        entries = [host_key.split()]
    verified = set()
    for parts in entries:
        if len(parts) < 2 or parts[0] != "ssh-ed25519":
            continue
        actual = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(parts[1], validate=True)).digest()).decode().rstrip("=")
        if hmac.compare_digest(actual, fingerprint):
            verified.add(f"{ip} {parts[0]} {parts[1]}")
    if len(verified) != 1:
        raise ValueError("SSH host key did not match the independently verified console fingerprint; stopped")
    return verified.pop()


def deploy(ip, domain, fingerprint, cfg, host_key=None):
    if not KEY.is_file():
        raise ValueError("Local deployment key missing; do not send private keys in chat")
    key_line = verified_host_key(ip, fingerprint, host_key)
    known = RUNTIME / "timeweb-known-hosts"
    known.write_text(key_line + "\n", encoding="ascii")
    opts = ["-i", str(KEY), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known.as_posix()}"]
    host = "root@" + ip
    def remote(command, *, capture=False):
        return run(["ssh", *opts, host, command], capture=capture)
    print("Verified host key. Checking remote prerequisites...")
    stage = remote("set -eu; test ! -e /opt/vektor; docker compose version >&2; command -v python3 >&2; mktemp -d /root/vektor-deploy.XXXXXX", capture=True).strip()
    if not re.fullmatch(r"/root/vektor-deploy\.[A-Za-z0-9]+", stage):
        raise ValueError("Unexpected staging path; stopped")
    try:
        run([sys.executable, ROOT / "deploy" / "make_bundle.py"])
        with tempfile.TemporaryDirectory(prefix="vektor-deploy-", dir=RUNTIME) as td:
            envpath = Path(td) / ".env.deploy"
            envpath.write_text("".join(f"{k}='{v}'\n" for k,v in cfg.items()), encoding="utf-8")
            run(["scp", *opts, ROOT / "deploy" / "vektor-release.zip", f"{host}:{stage}/release.zip"])
            run(["scp", *opts, envpath, f"{host}:{stage}/.env.deploy"])
        cmd = f"""set -eu
umask 077
chmod 600 {stage}/.env.deploy
mkdir -m 755 /opt/vektor
umask 022
python3 -m zipfile -e {stage}/release.zip /opt/vektor
install -m 600 {stage}/.env.deploy /opt/vektor/.env.deploy
cd /opt/vektor
{('cp deploy/Caddyfile.ip deploy/Caddyfile' if domain == ip else ':')}
docker compose --env-file .env.deploy config --quiet
docker compose --env-file .env.deploy build vektor
docker compose --env-file .env.deploy run --rm --no-deps vektor python -m vektor.preflight
docker compose --env-file .env.deploy up -d
docker compose --env-file .env.deploy ps
"""
        remote(cmd)
    finally:
        # Only remove the two specific files in our newly created staging directory.
        remote(f"rm -f {stage}/.env.deploy {stage}/release.zip; rmdir {stage}")
    url = "https://" + domain + "/health"
    print("Waiting for verified HTTPS health endpoint:", url)
    for _ in range(24):
        try:
            with urlopen(url, timeout=5) as response:
                result = json.load(response)
                if result.get("status") == "ok":
                    print("HTTPS health OK. Open https://" + domain + "/")
                    return
        except (OSError, ValueError):
            time.sleep(5)
    raise RuntimeError("Containers were started, but public HTTPS health is not confirmed. Check DNS and Caddy logs.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ip", default=IP)
    p.add_argument("--domain", help="Optional DNS hostname; defaults to the public server IPv4 with a short-lived trusted certificate")
    p.add_argument("--fingerprint", help="SHA256 fingerprint from trusted server console (not ssh-keyscan)")
    p.add_argument("--host-key", help="Public ssh-ed25519 host key copied from trusted server console")
    p.add_argument("--check", action="store_true", help="Validate local configuration only; no network")
    a = p.parse_args()
    ip = str(ipaddress.IPv4Address(a.ip))
    domain = a.domain or ip
    cfg = config(domain)
    print("Local release configuration OK; four accounts and teacher CRM assignment validated.")
    if a.check:
        return
    fingerprint = a.fingerprint or input("Paste SHA256 host fingerprint from Timeweb console: ").strip()
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        p.error("Expected SHA256:... host fingerprint")
    try:
        deploy(ip, domain, fingerprint, cfg, a.host_key)
    except (RuntimeError, ValueError, sp.CalledProcessError) as exc:
        print(f"DEPLOY STOPPED: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
