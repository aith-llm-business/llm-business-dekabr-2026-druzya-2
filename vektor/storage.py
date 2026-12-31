"""Single-instance SQLite storage; synthetic data only; all access is owner-scoped."""
from __future__ import annotations
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager, closing
from pathlib import Path
from .contracts import ContractError

SESSION_TTL = 8 * 3600
RETENTION = 30 * 86400
MAX_MEETINGS = 50
ITERATIONS = 600_000
BASE_ACCOUNTS = (("demo-plus", 1), ("demo-free", 0))
ACCOUNTS = BASE_ACCOUNTS + (("vektor-manager", 1), ("kirill-grinev", 1))
MANAGER_DISPLAY_NAMES = {"kirill-grinev": "Кирилл Гринёв"}
GUEST_PREFIX = "guest-"
MAX_GUESTS = 500


class MissingRecord(Exception):
    pass


class StaleRecord(Exception):
    pass


def manager_name(username):
    return "Менеджер встречи" if username.startswith(GUEST_PREFIX) else MANAGER_DISPLAY_NAMES.get(username, username)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS).hex()


def pack(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Storage:
    def __init__(self, path, credentials=None, *, require_accounts=True):
        self.path = Path(path)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    username TEXT PRIMARY KEY, salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                    subscription INTEGER NOT NULL CHECK(subscription IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
                    csrf TEXT NOT NULL, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meetings (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
                    created INTEGER NOT NULL, updated INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                    transcript TEXT NOT NULL, report TEXT NOT NULL, decisions TEXT NOT NULL DEFAULT '[]',
                    draft TEXT, edits TEXT
                );
                CREATE INDEX IF NOT EXISTS meetings_owner ON meetings(username, created DESC);
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, event TEXT NOT NULL, actor TEXT
                );
                CREATE TABLE IF NOT EXISTS crm_exports (
                    id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    username TEXT NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
                    target TEXT NOT NULL, mode TEXT NOT NULL, deal_id TEXT NOT NULL, deal_name TEXT NOT NULL,
                    version INTEGER NOT NULL, fingerprint TEXT NOT NULL, at INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','saved','unknown')),
                    external_id TEXT, demo_text TEXT,
                    UNIQUE(meeting_id,target,deal_id)
                );
                CREATE INDEX IF NOT EXISTS crm_owner ON crm_exports(username,at DESC);
                CREATE TABLE IF NOT EXISTS crm_tasks (
                    export_id TEXT NOT NULL REFERENCES crm_exports(id) ON DELETE CASCADE,
                    task_id TEXT NOT NULL, plan TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','pending','saved','unknown','not_attempted','rejected')),
                    external_id TEXT,
                    PRIMARY KEY(export_id,task_id)
                );
                CREATE TABLE IF NOT EXISTS daily_budget (
                    day INTEGER PRIMARY KEY, reserved REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meeting_materials (
                    id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    title TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    created INTEGER NOT NULL, UNIQUE(meeting_id, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS assistant_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
                    meeting_id TEXT REFERENCES meetings(id) ON DELETE CASCADE, at INTEGER NOT NULL,
                    question TEXT NOT NULL, answer TEXT NOT NULL, meeting_version INTEGER
                );
                CREATE INDEX IF NOT EXISTS assistant_scope ON assistant_turns(username,meeting_id,id);
                CREATE TABLE IF NOT EXISTS assistant_epochs (
                    username TEXT NOT NULL REFERENCES accounts(username) ON DELETE CASCADE,
                    scope TEXT NOT NULL, meeting_id TEXT REFERENCES meetings(id) ON DELETE CASCADE,
                    epoch INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(username,scope)
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(crm_tasks)")}
            if "http_status" not in columns:
                db.execute("ALTER TABLE crm_tasks ADD COLUMN http_status INTEGER")
            if "retry_count" not in columns:
                db.execute("ALTER TABLE crm_tasks ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            if "initial_plan" not in columns:
                db.execute("ALTER TABLE crm_tasks ADD COLUMN initial_plan TEXT")
            if credentials is not None:
                if (not {x[0] for x in BASE_ACCOUNTS} <= set(credentials) <= {x[0] for x in ACCOUNTS}
                    or any(not isinstance(p,str) or not 16 <= len(p) <= 128 for p in credentials.values())
                    or len(set(credentials.values())) != len(credentials)):
                    raise ValueError("Configure distinct account passwords, 16-128 characters (two demo accounts and optional managers).")
                for username, subscribed in ACCOUNTS:
                    if username not in credentials:
                        continue
                    existing = db.execute("SELECT salt,password_hash FROM accounts WHERE username=?", (username,)).fetchone()
                    password = credentials[username]
                    if existing and hmac.compare_digest(existing["password_hash"], password_hash(password, bytes.fromhex(existing["salt"]))):
                        continue
                    salt = secrets.token_bytes(16)
                    hashed = password_hash(password, salt)
                    db.execute("INSERT INTO accounts VALUES(?,?,?,?) ON CONFLICT(username) DO UPDATE SET salt=excluded.salt,password_hash=excluded.password_hash", (username,salt.hex(),hashed,subscribed))
                    db.execute("DELETE FROM sessions WHERE username=?", (username,))
            if require_accounts and db.execute("SELECT count(*) FROM accounts WHERE username IN ('demo-plus','demo-free')").fetchone()[0] < 2:
                raise ValueError("Initialize demo accounts: python -m vektor.accounts")
        self.cleanup()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db
        finally:
            db.close()

    def cleanup(self):
        now = int(time.time())
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            # Guest history belongs only to its browser session and expires with it.
            db.execute("DELETE FROM accounts WHERE username LIKE 'guest-%' AND NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.username=accounts.username)")
            db.execute("DELETE FROM meetings WHERE created<=?", (now-RETENTION,))
            db.execute("DELETE FROM audit_events WHERE at<=?", (now-RETENTION,))
            db.execute("DELETE FROM daily_budget WHERE day<?", (now//86400-30,))
            db.execute("DELETE FROM assistant_turns WHERE at<=?", (now-RETENTION,))

    def ready(self):
        """A cheap read-only check of the persistent schema, never create DB."""
        if not self.path.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
                db.execute('SELECT 1 FROM accounts LIMIT 1').fetchone()
                db.execute('SELECT 1 FROM meetings LIMIT 1').fetchone()
                db.execute('SELECT 1 FROM daily_budget LIMIT 1').fetchone()
            return True
        except (OSError, sqlite3.Error):
            return False

    def audit(self, event, actor=None):
        """Bounded security metadata, no IP, credentials, transcript or session ID."""
        try:
            with self.connect() as db:
                db.execute("INSERT INTO audit_events(at,event,actor) VALUES(?,?,?)", (int(time.time()),event,actor))
                db.execute("DELETE FROM audit_events WHERE id IN (SELECT id FROM audit_events ORDER BY id DESC LIMIT -1 OFFSET 5000)")
        except sqlite3.Error:
            return False
        return True

    def reserve_daily(self, estimate, limit):
        """Atomic conservative pre-call reservation; survives restarts, resets UTC day."""
        day = int(time.time())//86400
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT reserved FROM daily_budget WHERE day=?",(day,)).fetchone()
            used=row["reserved"] if row else 0.0
            if used+estimate>limit:
                return False
            db.execute("INSERT INTO daily_budget(day,reserved) VALUES(?,?) ON CONFLICT(day) DO UPDATE SET reserved=excluded.reserved",(day,used+estimate))
        return True

    def authenticate(self, username, password):
        with self.connect() as db:
            row = db.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
        # Constant work even for an unknown name; no account-enumeration errors.
        candidate = password_hash(password, bytes.fromhex(row["salt"]) if row else b"\0"*16)
        expected = row["password_hash"] if row else "0"*64
        return bool(hmac.compare_digest(candidate, expected) and row and username in {x[0] for x in ACCOUNTS})

    def create_guest(self):
        """Issue a bounded, unguessable guest owner and session, without a password."""
        self.cleanup()
        username = GUEST_PREFIX + secrets.token_hex(16)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM accounts WHERE username LIKE 'guest-%'").fetchone()[0] >= MAX_GUESTS:
                raise ContractError("Достигнут лимит гостевых сессий. Повторите позже.")
            db.execute("INSERT INTO accounts VALUES(?,?,?,1)", (username, secrets.token_hex(16), secrets.token_hex(32)))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?)", (digest(token), username, csrf, int(time.time())+SESSION_TTL))
        return token

    def login(self, username):
        self.cleanup()
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE username=? AND token_hash NOT IN (SELECT token_hash FROM sessions WHERE username=? ORDER BY expires DESC LIMIT 4)", (username,username))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?)", (digest(token),username,csrf,int(time.time())+SESSION_TTL))
        return token

    def session(self, token):
        if not isinstance(token,str) or not 40 <= len(token) <= 100:
            return None
        with self.connect() as db:
            row = db.execute("SELECT s.username,s.csrf,a.subscription FROM sessions s JOIN accounts a ON a.username=s.username WHERE s.token_hash=? AND s.expires>?", (digest(token),int(time.time()))).fetchone()
        return dict(row) if row else None

    def logout(self, token):
        if token:
            with self.connect() as db:
                db.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token),))

    def require_capacity(self, username):
        self.cleanup()
        with self.connect() as db:
            if db.execute("SELECT count(*) FROM meetings WHERE username=?", (username,)).fetchone()[0] >= MAX_MEETINGS:
                raise ContractError("Достигнут лимит хранения (50 встреч). Удалите ненужные записи в истории.")

    def create(self, username, transcript, report):
        report["meeting_manager"] = manager_name(username)
        self.cleanup()
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM meetings WHERE username=?", (username,)).fetchone()[0] >= MAX_MEETINGS:
                raise ContractError("Достигнут лимит хранения (50 встреч).")
            db.execute("INSERT INTO meetings(id,username,created,updated,transcript,report) VALUES(?,?,?,?,?,?)", (token,username,now,now,transcript,pack(report)))
        return token

    def get(self, username, token):
        if not isinstance(token,str) or len(token)>100:
            raise MissingRecord()
        self.cleanup()
        with self.connect() as db:
            row = db.execute("SELECT * FROM meetings WHERE username=? AND id=?", (username,token)).fetchone()
        if not row:
            raise MissingRecord()
        report = json.loads(row["report"])
        report["meeting_manager"] = manager_name(username)
        return {"review_token":row["id"],"version":row["version"],"transcript":row["transcript"],
                "report":report,"decisions":json.loads(row["decisions"]),
                "draft":json.loads(row["draft"]) if row["draft"] else None,"edits":json.loads(row["edits"]) if row["edits"] else None}

    def list(self, username):
        self.cleanup()
        with self.connect() as db:
            rows = db.execute("SELECT id,created,updated,report,draft FROM meetings WHERE username=? ORDER BY updated DESC, id", (username,)).fetchall()
        result = []
        for row in rows:
            report = json.loads(row["report"])
            result.append({"id":row["id"],"created":row["created"],"updated":row["updated"],"mode":report["mode"],"items":len(report["items"]),"complete":report["complete"],"has_draft":bool(row["draft"])})
        return result

    def update(self, username, token, version, *, decisions=None, draft=None, edits=None, task_dates=False):
        if type(version) is not int or version < 1:
            raise ContractError("Неверная версия записи.")
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version,decisions,draft FROM meetings WHERE id=? AND username=? AND created>?", (token,username,now-RETENTION)).fetchone()
            if not row:
                raise MissingRecord()
            if row["version"] != version:
                raise StaleRecord()
            if task_dates:
                if db.execute("""SELECT 1 FROM crm_exports e WHERE username=? AND meeting_id=? AND at>?
                    AND (e.status='pending' OR EXISTS (SELECT 1 FROM crm_tasks t WHERE t.export_id=e.id AND t.status IN ('queued','pending')))""", (username,token,now-180)).fetchone():
                    raise ContractError("Дождитесь завершения записи CRM.")
                if not row["draft"] or draft is None:
                    raise ContractError("Сначала сформируйте черновики.")
                db.execute("UPDATE meetings SET decisions=?,draft=?,edits=?,updated=?,version=version+1 WHERE id=? AND username=?",
                           (pack(decisions),pack(draft),pack(edits) if edits is not None else None,now,token,username))
            elif edits is not None:
                if not row["draft"]:
                    raise ContractError("Сначала сформируйте черновики.")
                db.execute("UPDATE meetings SET edits=?,updated=?,version=version+1 WHERE id=? AND username=?", (pack(edits),now,token,username))
            elif draft is not None or pack(decisions) != row["decisions"]:
                db.execute("UPDATE meetings SET decisions=?,draft=?,edits=NULL,updated=?,version=version+1 WHERE id=? AND username=?", (pack(decisions),pack(draft) if draft else None,now,token,username))
            else:
                return version
        return version+1

    def delete(self, username, token):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""SELECT 1 FROM crm_exports e WHERE username=? AND meeting_id=? AND at>?
                AND (e.status='pending' OR EXISTS (SELECT 1 FROM crm_tasks t WHERE t.export_id=e.id AND t.status IN ('queued','pending')))""", (username,token,int(time.time())-180)).fetchone():
                raise ContractError("Дождитесь завершения записи CRM.")
            if db.execute("DELETE FROM meetings WHERE username=? AND id=?", (username,token)).rowcount != 1:
                raise MissingRecord()

    @staticmethod
    def _assistant_meeting(db, username, token):
        if not isinstance(token, str) or len(token)>100:
            raise MissingRecord()
        row = db.execute("SELECT * FROM meetings WHERE id=? AND username=? AND created>?", (token, username, int(time.time())-RETENTION)).fetchone()
        if row is None:
            raise MissingRecord()
        return row

    def _assistant_snapshot(self, db, username, token):
        row = self._assistant_meeting(db, username, token) if token is not None else None
        materials = [dict(m) for m in db.execute("SELECT id,title,kind,text,created FROM meeting_materials WHERE meeting_id=? ORDER BY created,id", (token,))] if row else []
        turns = [dict(t) for t in db.execute("SELECT id,at,question,answer,meeting_version FROM assistant_turns WHERE username=? AND meeting_id IS ? ORDER BY id DESC LIMIT 20", (username,token))]
        turns.reverse()
        version = row["version"] if row else None
        epoch = db.execute("SELECT epoch FROM assistant_epochs WHERE username=? AND scope=?", (username,token or "")).fetchone()
        return {"version":version, "materials":materials,
                "messages":[{**t,"answer":json.loads(t["answer"])} for t in turns],
                "record":{"transcript":row["transcript"],"report":json.loads(row["report"]),"decisions":json.loads(row["decisions"])} if row else None,
                "stamp":(version, tuple(m["id"] for m in materials), tuple(t["id"] for t in turns), epoch["epoch"] if epoch else 0)}

    def assistant_snapshot(self, username, token):
        self.cleanup()
        with self.connect() as db:
            db.execute("BEGIN")
            return self._assistant_snapshot(db, username, token)

    def add_material(self, username, token, title, kind, text):
        from .attachments import MAX_MATERIALS
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._assistant_meeting(db, username, token)
            fingerprint = digest(text)
            old = db.execute("SELECT id FROM meeting_materials WHERE meeting_id=? AND fingerprint=?", (token,fingerprint)).fetchone()
            if old:
                return {"id":old["id"],"duplicate":True}
            if db.execute("SELECT count(*) FROM meeting_materials WHERE meeting_id=?", (token,)).fetchone()[0]>=MAX_MATERIALS:
                raise ContractError("Не более пяти материалов на встречу.")
            mid = secrets.token_hex(12)
            db.execute("INSERT INTO meeting_materials VALUES(?,?,?,?,?,?,?)", (mid,token,title,kind,text,fingerprint,int(time.time())))
            return {"id":mid,"duplicate":False}

    def delete_material(self, username, token, material_id):
        if not isinstance(material_id,str) or len(material_id)>100:
            raise MissingRecord()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._assistant_meeting(db, username, token)
            if any((x.get('amendment') or {}).get('material_id') == material_id for x in json.loads(row['report'])['items']):
                raise ContractError("Сначала отмените уточнение, основанное на этом материале.")
            if db.execute("DELETE FROM meeting_materials WHERE meeting_id=? AND id=?", (token,material_id)).rowcount != 1:
                raise MissingRecord()
            # Saved answers may quote the removed material (and are not a new source).
            db.execute("DELETE FROM assistant_turns WHERE username=? AND meeting_id=?", (username,token))

    def amend_item(self, username, token, version, item_id, replacement=None, related_ids=()):
        """Atomic, owner/version-bound change; reset source and explicitly selected dependencies."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._assistant_meeting(db, username, token)
            if type(version) is not int or row['version'] != version:
                raise StaleRecord()
            if db.execute("SELECT 1 FROM crm_exports WHERE username=? AND meeting_id=?", (username,token)).fetchone():
                raise ContractError("Для уже экспортированной встречи создайте новую проверку.")
            report = json.loads(row['report'])
            item = next((x for x in report['items'] if x['id']==item_id),None)
            if item is None:
                raise ContractError("Пункт встречи не найден.")
            from .conditions import related_candidates
            from .pipeline import is_confirmable
            reset_ids={item_id}
            if replacement is None:
                if not item.get('amendment'):
                    raise ContractError("Уточнение не найдено.")
                replacement = item['amendment']['original']
            else:
                amend = replacement['amendment']
                material = db.execute("SELECT text,title FROM meeting_materials WHERE meeting_id=? AND id=?",(token,amend['material_id'])).fetchone()
                if not material or amend['excerpt'] not in material['text'] or amend['material_title'] != material['title']:
                    raise ContractError("Источник уточнения больше недоступен.")
                if replacement['id'] != item_id or replacement['quote'] != item['quote']:
                    raise ContractError("Исходная цитата не может быть изменена.")
                allowed={x['id'] for x in related_candidates(report,item_id,amend['condition'])}
                if not isinstance(related_ids,(list,tuple)) or any(not isinstance(x,str) or x not in allowed for x in related_ids):
                    raise ContractError("Связанные пункты изменились. Обновите список и повторите проверку.")
                reset_ids.update(related_ids)
            # Remove stale links from this source on replacement/revert. Other
            # amendments remain independent. Direct recheck resolves links from
            # the same material only; all other dependencies require review.
            inherited=[x for x in item.get('related_amendments',[]) if replacement.get('amendment',{}).get('material_id')!=x['material_id']]
            replacement.pop('related_amendments',None)
            if inherited: replacement['related_amendments']=inherited
            replacement['confirmable']=is_confirmable(replacement)
            report['items'] = [replacement if x['id']==item_id else x for x in report['items']]
            for other in report['items']:
                if other['id']==item_id: continue
                prior=other.get('related_amendments',[])
                links=[x for x in prior if x['item_id']!=item_id]
                if other['id'] in related_ids:
                    links.append({'item_id':item_id,'condition':amend['condition'],'material_id':amend['material_id'],'material_title':amend['material_title']})
                if links!=prior:
                    reset_ids.add(other['id'])
                    if links: other['related_amendments']=links
                    else: other.pop('related_amendments',None)
                    other['confirmable']=is_confirmable(other)
            report['failed_item_ids'] = [x['id'] for x in report['items'] if x.get('processing_state')=='failed']
            report['degraded_item_ids'] = [x['id'] for x in report['items'] if x.get('processing_state')=='rule_only']
            report['retrieval_fallback_item_ids'] = [x['id'] for x in report['items'] if x.get('retrieval',{}).get('method') in ('hybrid_fallback','lexical_fallback')]
            report['complete'] = bool(report.get('extraction_complete',report['complete']) and not report['failed_item_ids'] and not report['degraded_item_ids'])
            decisions = [d for d in json.loads(row['decisions']) if d['id'] not in reset_ids]
            db.execute("UPDATE meetings SET report=?,decisions=?,draft=NULL,edits=NULL,updated=?,version=version+1 WHERE id=? AND username=?",
                       (pack(report),pack(decisions),int(time.time()),token,username))
        return self.get(username,token)

    def clear_assistant(self, username, token):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if token is not None:
                self._assistant_meeting(db, username, token)
            db.execute("DELETE FROM assistant_turns WHERE username=? AND meeting_id IS ?", (username,token))
            db.execute("INSERT INTO assistant_epochs(username,scope,meeting_id,epoch) VALUES(?,?,?,1) ON CONFLICT(username,scope) DO UPDATE SET epoch=epoch+1",(username,token or "",token))

    def save_assistant(self, username, token, stamp, question, answer):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._assistant_snapshot(db, username, token)
            if current["stamp"] != stamp:
                raise StaleRecord()
            db.execute("INSERT INTO assistant_turns(username,meeting_id,at,question,answer,meeting_version) VALUES(?,?,?,?,?,?)", (username,token,int(time.time()),question,pack(answer),current["version"]))
            db.execute("DELETE FROM assistant_turns WHERE username=? AND meeting_id IS ? AND id NOT IN (SELECT id FROM assistant_turns WHERE username=? AND meeting_id IS ? ORDER BY id DESC LIMIT 20)", (username,token,username,token))


    @staticmethod
    def _crm_row(row, db):
        result = {k: row[k] for k in ("id", "meeting_id", "mode", "deal_id", "deal_name",
                                     "version", "at", "status", "external_id", "demo_text")}
        tasks = db.execute("SELECT * FROM crm_tasks WHERE export_id=? ORDER BY rowid", (row["id"],)).fetchall()
        result["tasks"] = [{**json.loads(t["plan"]), "status":t["status"], "external_id":t["external_id"], "http_status":t["http_status"], "retry_count":t["retry_count"]} for t in tasks]
        return result

    def crm_history(self, username):
        self.cleanup()
        with self.connect() as db:
            rows = db.execute("SELECT * FROM crm_exports WHERE username=? ORDER BY at DESC,id LIMIT 150",
                              (username,)).fetchall()
            return [{k:v for k,v in self._crm_row(row,db).items() if k!="demo_text"} for row in rows]

    def crm_existing(self, username, token, target, deal_id):
        with self.connect() as db:
            row = db.execute("SELECT id,version,status FROM crm_exports WHERE meeting_id=? AND username=? AND target=? AND deal_id=?",
                             (token,username,target,deal_id)).fetchone()
            return dict(row) if row else None

    def crm_reserve(self, username, token, version, target, mode, deal, operation, fingerprint, payload, tasks=()):
        """One durable attempt per meeting and destination; atomic with version check."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version,draft FROM meetings WHERE id=? AND username=? AND created>?",
                             (token,username,int(time.time())-RETENTION)).fetchone()
            if not row:
                raise MissingRecord()
            if row["version"] != version:
                raise StaleRecord()
            if not row["draft"]:
                raise ContractError("Сначала сформируйте черновики.")
            old = db.execute("SELECT * FROM crm_exports WHERE meeting_id=? AND username=? AND target=? AND deal_id=?",
                             (token,username,target,deal["id"])).fetchone()
            if old:
                return self._crm_row(old,db), False
            status = "saved" if mode == "demo" else "pending"
            db.execute("""INSERT INTO crm_exports
                (id,meeting_id,username,target,mode,deal_id,deal_name,version,fingerprint,at,status,external_id,demo_text)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (operation,token,username,target,mode,deal["id"],deal["name"],version,fingerprint,
                        int(time.time()),status,operation if mode=="demo" else None,payload if mode=="demo" else None))
            for task in tasks:
                db.execute("INSERT INTO crm_tasks(export_id,task_id,plan,status,external_id) VALUES(?,?,?,?,?)",
                           (operation,task["id"],pack(task),"saved" if mode=="demo" else "queued",
                            operation+"-"+task["id"] if mode=="demo" else None))
            row = db.execute("SELECT * FROM crm_exports WHERE id=?",(operation,)).fetchone()
            return self._crm_row(row,db), True

    def crm_finish(self, username, operation, status, external_id):
        with self.connect() as db:
            db.execute("UPDATE crm_exports SET status=?,external_id=? WHERE id=? AND username=? AND status='pending'",
                       (status,external_id,operation,username))
            row = db.execute("SELECT * FROM crm_exports WHERE id=? AND username=?",(operation,username)).fetchone()
            if not row:
                raise MissingRecord()
            return self._crm_row(row,db)

    def crm_task_start(self, username, operation, task_id):
        """Reserve the individual external request before I/O, never resend."""
        with self.connect() as db:
            return db.execute("""UPDATE crm_tasks SET status='pending' WHERE export_id=? AND task_id=?
                AND status='queued' AND EXISTS (SELECT 1 FROM crm_exports WHERE id=? AND username=? AND status='saved')""",
                (operation,task_id,operation,username)).rowcount == 1

    def crm_original_fingerprint(self, username, operation):
        with self.connect() as db:
            row = db.execute("SELECT fingerprint FROM crm_exports WHERE id=? AND username=?", (operation,username)).fetchone()
            if row is None:
                raise MissingRecord()
            return row["fingerprint"]

    def crm_recover_note(self, username, operation, target, version, current_version, note_id):
        """Atomically acknowledge a verified remote Note and reopen only unsent tasks."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE crm_exports SET status='saved',external_id=?
                WHERE id=? AND username=? AND target=? AND mode='espo' AND status='unknown' AND external_id IS NULL
                AND version=? AND EXISTS (SELECT 1 FROM meetings m WHERE m.id=crm_exports.meeting_id AND m.version=? AND m.draft IS NOT NULL)
                AND NOT EXISTS (SELECT 1 FROM crm_tasks t WHERE t.export_id=crm_exports.id AND t.status!='not_attempted')""",
                (note_id,operation,username,target,version,current_version)).rowcount
            if changed != 1:
                return False
            db.execute("UPDATE crm_tasks SET status='queued' WHERE export_id=? AND status='not_attempted'", (operation,))
            return True

    def crm_task_retry_start(self, username, operation, task, version):
        """One explicit retry of a known rejection; no retry of ambiguous requests."""
        with self.connect() as db:
            return db.execute("""UPDATE crm_tasks SET initial_plan=plan,plan=?,status='pending',retry_count=1
                WHERE export_id=? AND task_id=? AND status='rejected' AND retry_count=0
                AND EXISTS (SELECT 1 FROM crm_exports e JOIN meetings m ON m.id=e.meeting_id
                    WHERE e.id=? AND e.username=? AND e.status='saved' AND e.version=? AND m.version=?)""",
                (pack(task),operation,task["id"],operation,username,version,version)).rowcount == 1

    def crm_task_finish(self, username, operation, task_id, status, external_id=None, http_status=None):
        with self.connect() as db:
            db.execute("""UPDATE crm_tasks SET status=?,external_id=?,http_status=? WHERE export_id=? AND task_id=?
                AND status='pending' AND EXISTS (SELECT 1 FROM crm_exports WHERE id=? AND username=?)""",
                (status,external_id,http_status,operation,task_id,operation,username))

    def crm_tasks_skip(self, username, operation):
        with self.connect() as db:
            db.execute("""UPDATE crm_tasks SET status='not_attempted' WHERE export_id=? AND status='queued'
                AND EXISTS (SELECT 1 FROM crm_exports WHERE id=? AND username=?)""", (operation,operation,username))

    def crm_result(self, username, operation):
        with self.connect() as db:
            row = db.execute("SELECT * FROM crm_exports WHERE id=? AND username=?",(operation,username)).fetchone()
            if not row:
                raise MissingRecord()
            return self._crm_row(row,db)

    def crm_note(self, username, operation):
        if not isinstance(operation, str) or len(operation) > 80:
            raise MissingRecord()
        self.cleanup()
        with self.connect() as db:
            row = db.execute("SELECT * FROM crm_exports WHERE username=? AND id=? AND mode='demo'",
                             (username,operation)).fetchone()
            if not row:
                raise MissingRecord()
            return self._crm_row(row,db)
