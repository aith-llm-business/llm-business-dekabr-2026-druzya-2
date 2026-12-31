"""Owner-operated, read-only activity summary (no web endpoint or credentials)."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing

from src.retriever import ROOT


def activity_report(path: Path, username: str):
    if not path.is_file():
        raise FileNotFoundError("Database does not exist.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        account = db.execute("SELECT subscription FROM accounts WHERE username=?", (username,)).fetchone()
        if account is None:
            raise ValueError("Unknown account.")
        events = [dict(x) for x in db.execute("SELECT at,event FROM audit_events WHERE actor=? ORDER BY at,id", (username,))]
        meetings = []
        for row in db.execute("SELECT id,created,updated,version,report,decisions,draft IS NOT NULL AS has_draft FROM meetings WHERE username=? ORDER BY updated DESC,id", (username,)):
            report, decisions = json.loads(row["report"]), json.loads(row["decisions"])
            mt = {k:row[k] for k in ("created","updated","version","has_draft")}
            mt.update(mode=report.get("mode"), item_count=len(report.get("items", [])),
                      decisions=dict(Counter(d.get("decision", "pending") for d in decisions)),
                      materials=db.execute("SELECT count(*) FROM meeting_materials WHERE meeting_id=?", (row["id"],)).fetchone()[0],
                      assistant_turns=db.execute("SELECT count(*) FROM assistant_turns WHERE username=? AND meeting_id=?", (username,row["id"])).fetchone()[0])
            meetings.append(mt)
        exports = []
        for row in db.execute("SELECT id,at,status,deal_name,external_id FROM crm_exports WHERE username=? ORDER BY at DESC", (username,)):
            tasks = dict(db.execute("SELECT status,count(*) FROM crm_tasks WHERE export_id=? GROUP BY status", (row["id"],)))
            exports.append({"at":row["at"],"status":row["status"],"deal_name":row["deal_name"],"note_id":row["external_id"],"tasks":tasks})
        return {"username":username,"subscription":bool(account["subscription"]),"events":events,
                "event_counts":dict(Counter(e["event"] for e in events)),"meetings":meetings,"crm_exports":exports,
                "assistant_turns":db.execute("SELECT count(*) FROM assistant_turns WHERE username=?", (username,)).fetchone()[0]}


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")


def main():
    parser=argparse.ArgumentParser(description="Read an account's retained Vektor activity; operator access to SQLite required.")
    parser.add_argument("username")
    parser.add_argument("--db", type=Path, default=Path(os.getenv("MVP_RUNTIME_DIR", str(ROOT / "runtime"))) / "vektor.sqlite3")
    args=parser.parse_args()
    result=activity_report(args.db,args.username)
    for event in result["events"]:
        event["at"]=iso(event["at"])
    for meeting in result["meetings"]:
        for k in ("created","updated"):
            meeting[k]=iso(meeting[k])
    for export in result["crm_exports"]:
        export["at"]=iso(export["at"])
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
