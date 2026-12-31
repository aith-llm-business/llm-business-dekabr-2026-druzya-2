"""Explicit local provisioning: secrets in ignored .env; DB stores only password hashes."""
import argparse
import os
from pathlib import Path
import secrets
from src.retriever import ROOT

NAMES = {"demo-plus":"MVP_PLUS_PASSWORD", "demo-free":"MVP_FREE_PASSWORD"}
MANAGER = {"vektor-manager":"MVP_MANAGER_PASSWORD"}
EVALUATOR = {"kirill-grinev":"MVP_KIRILL_PASSWORD"}


def account_settings(path=None):
    path = Path(path or ROOT / ".env")
    settings = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in (NAMES | MANAGER | EVALUATOR).values():
                settings[key.strip()] = value.strip().strip('"').strip("'")
    result = {name:os.environ.get(var) or settings.get(var, "") for name,var in NAMES.items()}
    manager = {name:os.environ.get(var) or settings.get(var, "") for name,var in (MANAGER | EVALUATOR).items()}
    if (any(result.values()) or any(manager.values())) and not all(result.values()):
        raise ValueError("Set both MVP_PLUS_PASSWORD and MVP_FREE_PASSWORD.")
    return (result | {name:pwd for name,pwd in manager.items() if pwd}) if all(result.values()) else None


def main():
    parser = argparse.ArgumentParser(description="Provision local Vektor accounts in .env.")
    parser.add_argument("--manager", action="store_true", help="Also provision the dedicated meeting manager.")
    parser.add_argument("--evaluator", action="store_true", help="Also provision the separate evaluator manager account.")
    args = parser.parse_args()
    path = ROOT / ".env"
    existing = account_settings(path) or {}
    names = NAMES | (MANAGER if args.manager else {}) | (EVALUATOR if args.evaluator else {})
    values = {name:secrets.token_urlsafe(24) for name in names if name not in existing}
    if not values:
        print("Account passwords already configured; see local .env or environment.")
        return
    with path.open("a", encoding="utf-8") as f:
        f.write("\n# Local demo accounts (do not publish)\n"+"\n".join(f"{names[name]}={pwd}" for name,pwd in values.items())+"\n")
    print("Local demo accounts configured in .env. Keep credentials private.")


if __name__ == "__main__":
    main()
