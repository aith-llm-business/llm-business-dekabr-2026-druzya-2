"""Package only deployment inputs. Never include local secrets, DB or raw experiment logs."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = ("Dockerfile", ".dockerignore", "compose.yaml", "deploy/Caddyfile", "deploy/Caddyfile.ip",
         "deploy/env.example", "deploy/README.md", "deploy/make_bundle.py",
         "deploy/compose.crm.yaml", "deploy/crm.env.example", "docs/crm-integration.md",
         "README.md", "docs/mvp/PLAN_RELEASE_20261230.md", "docs/mvp/LATENCY_AB_20261230.md",
         "docs/mvp/REVIEW_RELEASE_20261230.md",
         "evaluation/local_report.json", "evaluation/live_smoke.json")
DIRECTORIES = ("src", "vektor", "vendor", "web", "data")


def main():
    paths = [ROOT / name for name in FILES]
    for dirname in DIRECTORIES:
        paths.extend(p for p in (ROOT / dirname).rglob("*") if p.is_file()
                     and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(ROOT).parts)
                     and p.suffix.lower() not in {".pyc", ".pyo", ".sqlite", ".sqlite3", ".db", ".jsonl", ".pem", ".key"})
    target = ROOT / "deploy" / "vektor-release.zip"
    # Do not follow symlinks when collecting deployment inputs.
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT) or not path.is_file():
            raise ValueError(f"Invalid deployment input: {path.relative_to(ROOT)}")
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for path in sorted(paths):
            archive.write(path, path.relative_to(ROOT).as_posix())
    print(f"{target.name}: {len(paths)} files, {target.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
