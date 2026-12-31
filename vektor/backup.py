"""Operator-triggered SQLite backup. Restore offline into runtime; sessions are removed."""
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from src.retriever import ROOT


def backup_database(source: Path, destination: Path):
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        raise FileNotFoundError("Database not initialized.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Never replace an existing backup.
    with destination.open("xb"):
        pass
    try:
        src = sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(destination)
            try:
                src.backup(dst)
                dst.execute("PRAGMA secure_delete=ON")
                dst.execute("DELETE FROM sessions")
                dst.commit()
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed.")
            finally:
                dst.close()
        finally:
            src.close()
    except Exception:
        destination.unlink(missing_ok=True)  # only file exclusively created above
        raise
    return destination


def main():
    runtime = Path(os.getenv("MVP_RUNTIME_DIR", str(ROOT/"runtime")))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = backup_database(runtime/"vektor.sqlite3",runtime/"backups"/f"vektor-{stamp}.sqlite3")
    print(f"Backup integrity OK; no sessions: {path}")


if __name__ == "__main__":
    main()
