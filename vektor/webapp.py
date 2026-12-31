"""Small WSGI web app; no dependency or network access until explicit live run."""
from __future__ import annotations
import hmac
import json
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie, CookieError
from datetime import datetime, timezone
from pathlib import Path
from src.retriever import ROOT, load_fragments, DEFAULT_CORPUS
from .contracts import ContractError
from .runtime_extract import MAX_RUNTIME_ITEMS
from .pipeline import Pipeline, sanitized_error, empty_usage
from .live import LiveFactory
from .drafts import generate_drafts
from .email_plan import context_for_email, render_email_plan
from .accounts import account_settings
from .storage import Storage, MissingRecord, StaleRecord, GUEST_PREFIX, manager_name
from .crm import CRM, CRMUnavailable, stream_content
from .task_plan import decorate_report, task_due_date
from src.checkpoint3 import BenchmarkError

WEB = ROOT / "web"
MAX_BODY = 65_536
TTL = 3600
MAX_REPORTS = 64


def json_file(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return fallback


class ReportStore:
    def __init__(self, ttl=TTL, maximum=MAX_REPORTS):
        self.records, self.ttl, self.maximum = {}, ttl, maximum
        self.lock = threading.Lock()

    def _expire(self):
        now = time.monotonic()
        for key in list(self.records):
            if now-self.records[key][0] > self.ttl:
                del self.records[key]

    def put(self, report):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._expire()
            while len(self.records) >= self.maximum:
                del self.records[min(self.records, key=lambda key: self.records[key][0])]
            self.records[token] = (time.monotonic(), report)
        return token

    def get(self, token):
        if not isinstance(token, str) or len(token) > 100:
            raise ContractError("Некорректный идентификатор отчёта.")
        with self.lock:
            self._expire()
            if token not in self.records:
                raise ContractError("Отчёт не найден или срок хранения истёк. Повторите анализ.")
            return self.records[token][1]


class App:
    def __init__(self, *, public=None, credentials=None, allow_custom_live=None, runtime=None, auth_required=None, crm_config=None, fast_pipeline=None, optimized_pipeline=None):
        self.public = (os.getenv("MVP_PUBLIC", "0") == "1") if public is None else public
        setting = os.getenv("MVP_AUTH_REQUIRED", "1")
        if auth_required is None and setting not in ("0", "1"):
            raise ValueError("MVP_AUTH_REQUIRED must be 0 or 1.")
        self.auth_required = setting == "1" if auth_required is None else auth_required
        self.allow_custom_live = (not self.public or os.getenv("MVP_ALLOW_CUSTOM_LIVE", "0") == "1") if allow_custom_live is None else allow_custom_live
        if self.public and not self.auth_required:
            self.allow_custom_live = False  # No anonymous arbitrary text sent to the paid gateway.
        self.fragments = load_fragments(DEFAULT_CORPUS)
        self.pipeline = Pipeline(self.fragments)
        self.live_lock = threading.Lock()
        self.rate_lock = threading.Lock()
        self.journal_lock = threading.Lock()
        self.runtime = Path(runtime or os.getenv("MVP_RUNTIME_DIR", str(ROOT / "runtime")))
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.store = Storage(self.runtime / "vektor.sqlite3", credentials if credentials is not None else (account_settings() if self.auth_required else None), require_accounts=self.auth_required)
        # Local testing has no cumulative estimated reserve. Public deployments
        # keep the durable protection; the per-run caps apply in both modes.
        fast_setting = os.getenv("MVP_FAST_PIPELINE", "0")
        if fast_pipeline is None and fast_setting not in ("0", "1"):
            raise ValueError("MVP_FAST_PIPELINE must be 0 or 1.")
        optimized_setting=os.getenv("MVP_OPTIMIZED_PIPELINE","0")
        if optimized_pipeline is None and optimized_setting not in ("0","1"):
            raise ValueError("MVP_OPTIMIZED_PIPELINE must be 0 or 1.")
        # An explicit --fast or --stable selection overrides the experimental toggle.
        optimized=(optimized_setting=="1" and fast_pipeline is None) if optimized_pipeline is None else optimized_pipeline
        workers = os.getenv("MVP_VERIFICATION_WORKERS", "1" if self.public else "3")
        if workers not in ("1", "2", "3"):
            raise ValueError("MVP_VERIFICATION_WORKERS must be 1, 2 or 3.")
        self.factory = LiveFactory(self.fragments, storage=self.store, limit_process=self.public,
                                   parallel_workers=int(workers),
                                   fast_pipeline=(fast_setting == "1") if fast_pipeline is None else fast_pipeline,
                                   optimized_pipeline=optimized,index_cache_path=self.runtime/"rule_embedding_index.json")
        self.crm = CRM(self.store, public=self.public, auth_required=self.auth_required, config=crm_config)
        self.crm_times = []
        self.examples = json_file(ROOT / "data" / "mvp_examples.json", [])
        self.recent_run_times = []
        self.login_times = []
        self.guest_times = []
        self.assistant_times = []

    def _session_token(self, env):
        try:
            cookie = SimpleCookie(env.get("HTTP_COOKIE", ""))
            name = "vektor_session" if self.auth_required else "vektor_guest"
            return cookie[name].value if name in cookie else None
        except (CookieError, ValueError):
            return None

    def _cookie(self, token="", clear=False):
        name = "vektor_session" if self.auth_required else "vektor_guest"
        return (f"{name}={token}; Path=/; HttpOnly; SameSite=Strict" + ("; Secure" if self.public else "") + ("; Max-Age=0" if clear else ""))

    def _guest_ok(self):
        with self.rate_lock:
            now = time.monotonic()
            self.guest_times = [t for t in self.guest_times if now-t < 60]
            if len(self.guest_times) >= 30:
                return False
            self.guest_times.append(now)
            return True

    def _login_ok(self, username):
        with self.rate_lock:
            now = time.monotonic()
            self.login_times = [(t,u) for t,u in self.login_times if now-t < 60]
            if len(self.login_times) >= 20 or sum(u==username for _,u in self.login_times) >= 5:
                return False
            self.login_times.append((now,username))
            return True

    @staticmethod
    def _session_info(session):
        if not session:
            return {"authenticated":False}
        guest = session["username"].startswith(GUEST_PREFIX)
        return {"authenticated":True,"username":"Гость" if guest else session["username"],"display_name":"Гость" if guest else manager_name(session["username"]),"subscribed":bool(session["subscription"]),"csrf":session["csrf"],"guest":guest,"evaluation_account":session["username"]=="kirill-grinev"}

    def _body(self, env):
        if env.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ContractError("Ожидается application/json.")
        try:
            size = int(env.get("CONTENT_LENGTH", "0"))
        except ValueError:
            raise ContractError("Некорректный Content-Length.") from None
        if not 0 < size <= (2800000 if env.get("PATH_INFO") in ("/api/import", "/api/assistant/attachments/import") else MAX_BODY):
            raise ContractError("Размер запроса превышен или вход пуст.")
        def reject_duplicates(pairs):
            result = {}
            for k,v in pairs:
                if k in result:
                    raise ContractError("Повторяющееся поле входа.")
                result[k] = v
            return result
        try:
            raw = env["wsgi.input"].read(size)
            if len(raw) != size:
                raise ContractError("Неполный запрос.")
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicates,
                              parse_constant=lambda _: (_ for _ in ()).throw(ContractError("Недопустимое число.")))
        except (UnicodeError, json.JSONDecodeError):
            raise ContractError("Некорректный JSON запроса.") from None
        if not isinstance(data, dict):
            raise ContractError("Ожидается JSON-объект.")
        return data

    def _same_origin(self, env):
        origin = env.get("HTTP_ORIGIN")
        if not origin:
            return True  # CLI clients; browser requests use same origin and JSON.
        host = env.get("HTTP_HOST", "")
        allowed = {f"http://{host}", f"https://{host}"}
        return origin in allowed

    def _rate_ok(self):
        with self.rate_lock:
            now = time.monotonic()
            self.recent_run_times = [v for v in self.recent_run_times if now-v < 60]
            if len(self.recent_run_times) >= 12:
                return False
            self.recent_run_times.append(now)
            return True

    def _assistant_rate_ok(self, username):
        with self.rate_lock:
            now=time.monotonic()
            self.assistant_times=[(t,u) for t,u in self.assistant_times if now-t<60]
            if len(self.assistant_times)>=20 or sum(u==username for _,u in self.assistant_times)>=8:
                return False
            self.assistant_times.append((now,username))
            return True

    def _log_assistant(self, answer):
        usage=answer["usage"]
        row={"time":datetime.now(timezone.utc).isoformat(),"event":"assistant","mode":answer["mode"],
             "status":answer["status"],"duration_ms":answer["duration_ms"],"call_count":usage["call_count"],
             "model":usage["model"],"cost_usd":usage["cost_usd"],"reserved_usd":usage["reserved_usd"],
             "sources":len(answer["sources"]),"retrieval":answer.get("retrieval"),
             "recovery_calls":[{"stage":c.get("stage"),"model":c.get("requested_model")} for c in usage.get("calls",[]) if c.get("attempt",1)>1 or str(c.get("stage","")).endswith(("_retry","_fallback"))]}
        with self.journal_lock:
            try:
                with (self.runtime / "events.jsonl").open("a",encoding="utf-8") as f:
                    f.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+"\n")
            except OSError:
                return False
        return True

    def _log(self, report, event="analysis", count=None, review=None):
        usage = review["email_generation"]["usage"] if review is not None else report["usage"]
        row = {"time": datetime.now(timezone.utc).isoformat(), "run_id": report["run_id"],
               "event": event, "mode": report["mode"], "complete": report["complete"], "items": len(report["items"]),
               "duration_ms": review["email_generation"]["duration_ms"] if review is not None else report["duration_ms"], "model": usage["model"],
               "call_count": usage["call_count"], "cost_usd": usage["cost_usd"],
               "reserved_usd": usage["reserved_usd"], "count": count}
        row["errors"]=[{k:t.get(k) for k in ("stage","item_id","note")} for t in report["trace"] if t["status"]=="error"] if review is None else []
        if review is None:
            row["retrieval_fallback_items"]=report.get("retrieval_fallback_item_ids",[])
            row["recovery_calls"]=[{"stage":c.get("stage"),"model":c.get("requested_model"),"item_id":c.get("item_id")} for c in usage.get("calls",[]) if c.get("attempt",1)>1 or str(c.get("stage","")).endswith(("_retry","_fallback"))]
        if review is not None:
            row["review"] = {k: review[k] for k in ("accepted_ids", "override_ids", "clarification_ids", "correction_ids", "excluded_ids", "rejected_ids", "pending_ids", "omitted_conflict_ids")}
            row["email_generation"] = {k: review["email_generation"][k] for k in ("requested", "mode", "reason")}
        # Only metadata; no transcript, prompt, result content or authentication info.
        with self.journal_lock:
            try:
                with (self.runtime / "events.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            except OSError:
                # UI must not claim a persisted log when storage failed.
                return False
        return True

    def _compose_email(self, report, result, requested):
        """Keep the validated draft intact unless a constrained LLM plan succeeds."""
        t0 = time.monotonic()
        meta = {"requested": requested, "mode": "template", "reason": None, "usage": empty_usage()}
        if requested == "llm":
            meta["mode"] = "fallback"
            if not report.get("draft_llm_allowed", False):
                meta["reason"] = "LLM-генерация недоступна для этого текста."
            elif not self.factory.configured() or self.factory.shared.stopped.is_set():
                meta["reason"] = "LLM недоступна или достигнут общий лимит."
            elif not self._rate_ok():
                meta["reason"] = "Достигнут лимит частоты запросов."
            elif not self.live_lock.acquire(blocking=False):
                meta["reason"] = "Шлюз занят другим анализом."
            else:
                live = None
                try:
                    live = self.factory.create(secrets.token_hex(16))
                    context = context_for_email(report, result)
                    plan = live.email_plan(context)
                    result["email"] = render_email_plan(plan, context)
                    meta["mode"] = "llm"
                except Exception as exc:
                    # Never expose raw gateway/model text. Invalid plans leave the validated template intact.
                    meta["reason"] = ("План письма не прошёл контроль состава и формулировок." if isinstance(exc, ContractError)
                                      else sanitized_error(exc))
                finally:
                    try:
                        if live is not None:
                            meta["usage"] = live.usage()
                    finally:
                        self.live_lock.release()
        meta["duration_ms"] = round((time.monotonic()-t0)*1000, 2)
        return meta

    def _response(self, start, code, data, *, content_type="application/json; charset=utf-8", extra=None):
        payload = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = [("Content-Type", content_type), ("Content-Length", str(len(payload))),
                   ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                   ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
                   ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")]
        headers.append(("Permissions-Policy", "camera=(), microphone=(), geolocation=()"))
        if self.public:
            headers.append(("Strict-Transport-Security", "max-age=31536000"))
        if extra:
            headers.extend(extra)
        start(code, headers)
        return [payload]

    def __call__(self, env, start):
        path, method = env.get("PATH_INFO", "/"), env.get("REQUEST_METHOD", "GET")
        response = lambda code,data,**kw: self._response(start, code, data, **kw)
        if path == "/health" and method == "GET":
            # Local readiness only; do not spend API calls or expose the state
            # of credentials, provider, accounts or database records.
            if not self.store.ready():
                return response("503 Service Unavailable", {"status": "unavailable"})
            return response("200 OK", {"status": "ok"})
        if method not in ("GET", "POST"):
            return response("405 Method Not Allowed", {"error": "Метод не поддерживается."})
        if method == "POST" and not self._same_origin(env):
            return response("403 Forbidden", {"error": "Неподдерживаемый источник запроса."})
        try:
            static = {"/assets/portal.css":("portal.css","text/css; charset=utf-8"),"/assets/import.js":("import.js","text/javascript; charset=utf-8"),"/assets/crm.js":("crm.js","text/javascript; charset=utf-8"),"/assets/assistant.js":("assistant.js","text/javascript; charset=utf-8"),"/assets/assistant.css":("assistant.css","text/css; charset=utf-8"),"/":("index.html","text/html; charset=utf-8"), "/assets/app.css":("app.css","text/css; charset=utf-8"), "/assets/app.js":("app.js","text/javascript; charset=utf-8")}
            if method == "GET" and path in static:
                file, ct = static[path]
                return response("200 OK", (WEB/file).read_bytes(), content_type=ct)
            session_token = self._session_token(env)
            session = self.store.session(session_token)
            if session and session["username"].startswith(GUEST_PREFIX) == self.auth_required:
                session = None  # Switching modes must never expose another mode's history.
            if method == "GET" and path == "/api/session":
                if not self.auth_required and not session:
                    if env.get("HTTP_SEC_FETCH_SITE") == "cross-site" or not self._same_origin(env):
                        return response("403 Forbidden", {"error":"Неподдерживаемый источник запроса."})
                    if not self._guest_ok():
                        return response("429 Too Many Requests", {"error":"Слишком много новых сессий. Повторите через минуту."})
                    token = self.store.create_guest()
                    return response("200 OK", self._session_info(self.store.session(token)), extra=[("Set-Cookie", self._cookie(token))])
                return response("200 OK", self._session_info(session))
            if method == "POST" and path == "/api/login":
                if not self.auth_required:
                    return response("404 Not Found", {"error":"Вход отключён в гостевом режиме."})
                data = self._body(env)
                if set(data) != {"username","password"} or not isinstance(data["username"],str) or not isinstance(data["password"],str) or not 1<=len(data["username"])<=64 or not 1<=len(data["password"])<=128:
                    raise ContractError("Введите логин и пароль.")
                username = data["username"].strip().lower()
                if not self._login_ok(username):
                    return response("429 Too Many Requests", {"error":"Слишком много попыток. Повторите через минуту."})
                if not self.store.authenticate(username,data["password"]):
                    self.store.audit("login_failed")
                    return response("401 Unauthorized", {"error":"Неверный логин или пароль."})
                self.store.logout(session_token)
                token = self.store.login(username)
                self.store.audit("login", username)
                return response("200 OK", self._session_info(self.store.session(token)), extra=[("Set-Cookie", self._cookie(token))])
            if not session:
                return response("401 Unauthorized", {"error":"Войдите в аккаунт."})
            username = session["username"]
            if method == "POST":
                csrf = env.get("HTTP_X_CSRF_TOKEN", "")
                if not hmac.compare_digest(csrf.encode(), session["csrf"].encode()):
                    self.store.audit("csrf_rejected", username)
                    return response("403 Forbidden", {"error":"Не удалось проверить запрос. Обновите страницу."})
            if method == "POST" and path == "/api/logout":
                if not self.auth_required:
                    return response("404 Not Found", {"error":"Выход отключён в гостевом режиме."})
                self.store.logout(session_token)
                self.store.audit("logout", username)
                return response("200 OK", {"ok":True}, extra=[("Set-Cookie", self._cookie(clear=True))])
            if method == "POST" and path in ("/api/import","/api/analyze","/api/drafts","/api/review/save","/api/draft/save", "/api/draft/task-dates", "/api/crm/preview", "/api/crm/send") and not session["subscription"]:
                self.store.audit("subscription_denied", username)
                return response("403 Forbidden", {"error":"Для этого действия необходима активная подписка.","code":"subscription_required"})
            if path.startswith("/api/assistant/") and method=="POST":
                from .assistant import ask, MAX_QUESTION
                from .attachments import validate_material
                data=self._body(env)
                if "review_token" not in data or (data["review_token"] is not None and not isinstance(data["review_token"],str)):
                    raise ContractError("Укажите контекст ассистента.")
                token=data["review_token"]
                if path in ("/api/assistant/state","/api/assistant/clear"):
                    if set(data)!={"review_token"}:
                        raise ContractError("Неверный запрос контекста.")
                    if path.endswith("/clear"):
                        self.store.clear_assistant(username,token)
                        self.store.audit("assistant_cleared",username)
                        return response("200 OK",{"ok":True})
                    snapshot=self.store.assistant_snapshot(username,token)
                    return response("200 OK",{k:snapshot[k] for k in ("version","materials","messages")})
                if path=="/api/assistant/attachments/delete":
                    if set(data)!={"review_token","material_id"} or token is None:
                        raise ContractError("Неверный запрос удаления материала.")
                    self.store.delete_material(username,token,data["material_id"])
                    self.store.audit("material_deleted",username)
                    return response("200 OK",{"ok":True})
                if not session["subscription"]:
                    self.store.audit("subscription_denied",username)
                    return response("403 Forbidden",{"error":"Для новых запросов и материалов нужна активная подписка.","code":"subscription_required"})
                if path in ("/api/assistant/amend", "/api/assistant/amend/revert", "/api/assistant/amend/related"):
                    if token is None or not isinstance(data.get('item_id'),str):
                        raise ContractError("Выберите пункт сохранённой встречи.")
                    if path.endswith('/revert'):
                        if set(data) != {'review_token','version','item_id'}:
                            raise ContractError("Неверный запрос отмены уточнения.")
                        saved = self.store.amend_item(username,token,data['version'],data['item_id'])
                        self.store.audit('amendment_reverted',username)
                        return response('200 OK',saved)
                    if path.endswith('/related'):
                        if set(data)!={'review_token','version','item_id','condition'}:
                            raise ContractError("Неверный запрос связанных пунктов.")
                        snapshot=self.store.assistant_snapshot(username,token)
                        if type(data['version']) is not int or data['version']!=snapshot['version']:
                            raise StaleRecord()
                        from .conditions import related_candidates
                        return response('200 OK',{'items':related_candidates(snapshot['record']['report'],data['item_id'],data['condition'])})
                    if set(data) - {'related_ids'} != {'review_token','version','item_id','material_id','excerpt','condition','synthetic'} or data['synthetic'] is not True:
                        raise ContractError("Неверный запрос уточнения.")
                    snapshot = self.store.assistant_snapshot(username,token)
                    if type(data['version']) is not int or data['version'] != snapshot['version']:
                        raise StaleRecord()
                    report = snapshot['record']['report']
                    item = next((x for x in report['items'] if x['id']==data['item_id']),None)
                    material = next((m for m in snapshot['materials'] if m['id']==data['material_id']),None)
                    if not item or not material:
                        raise ContractError("Пункт или материал не найден.")
                    from .conditions import related_candidates
                    related_ids=data.get('related_ids',[])
                    allowed={x['id'] for x in related_candidates(report,data['item_id'],data['condition'])}
                    if not isinstance(related_ids,list) or any(not isinstance(x,str) or x not in allowed for x in related_ids):
                        raise ContractError("Некорректный список связанных пунктов.")
                    from .conditions import recheck
                    check_started = time.perf_counter()
                    live = None
                    if report['mode']=='live':
                        if not self.allow_custom_live:
                            raise ContractError("Живая проверка пользовательских материалов недоступна.")
                        if not self._assistant_rate_ok(username) or not self._rate_ok():
                            return response('429 Too Many Requests',{'error':'Повторите запрос через минуту.'})
                        if not self.live_lock.acquire(blocking=False):
                            return response('409 Conflict',{'error':'Шлюз занят. Дождитесь завершения анализа.'})
                        try:
                            live = self.factory.create(secrets.token_hex(16))
                            replacement = recheck(self.pipeline,item,material,data['excerpt'],data['condition'],live)
                            replacement['amendment']['usage'] = live.usage()
                        finally:
                            self.live_lock.release()
                    else:
                        replacement = recheck(self.pipeline,item,material,data['excerpt'],data['condition'])
                        replacement['amendment']['usage'] = empty_usage()
                    duration_ms = round((time.perf_counter()-check_started)*1000,2)
                    replacement['amendment']['duration_ms'] = duration_ms
                    replacement['amendment']['journal_saved'] = self._log({
                        'run_id':report['run_id'],'mode':report['mode'],'complete':replacement['processing_state']=='completed',
                        'items':[replacement],'duration_ms':duration_ms,'usage':replacement['amendment']['usage'],'trace':[]},
                        'amendment_check')
                    if replacement['processing_state']=='failed':
                        raise ContractError("Уточнение не применено: перепроверка недоступна. Исходный результат сохранён.")
                    saved = self.store.amend_item(username,token,data['version'],data['item_id'],replacement,related_ids)
                    self.store.audit('amendment_applied',username)
                    return response('200 OK',saved)
                if path=="/api/assistant/attachments/import":
                    if token is None or set(data)!={"review_token","ext","content","synthetic"}:
                        raise ContractError("Неверный запрос импорта материала.")
                    self.store.get(username,token)
                    if not self._assistant_rate_ok(username):
                        return response("429 Too Many Requests",{"error":"Повторите через минуту."})
                    from .importer import extract_file
                    return response("200 OK",{"text":extract_file(data,document=True)})
                if path=="/api/assistant/attachments/add":
                    if token is None:
                        raise ContractError("Материал должен принадлежать сохранённой встрече.")
                    title,kind,content=validate_material(data)
                    result=self.store.add_material(username,token,title,kind,content)
                    self.store.audit("material_added",username)
                    return response("200 OK",result)
                if path=="/api/assistant/ask":
                    if set(data)!={"review_token","question","mode","synthetic"} or data.get("synthetic") is not True or data.get("mode") not in ("local","live") or not isinstance(data.get("question"),str) or not 1<=len(data["question"].strip())<=MAX_QUESTION:
                        raise ContractError("Неверный вопрос. Только учебные данные; не более 1800 символов.")
                    snapshot=self.store.assistant_snapshot(username,token)
                    if not self._assistant_rate_ok(username):
                        return response("429 Too Many Requests",{"error":"Слишком много вопросов. Повторите через минуту."})
                    if data["mode"]=="live":
                        # In contrast to a built-in transcript, a chat question is arbitrary input.
                        if not self.allow_custom_live:
                            raise ContractError("В этом режиме доступен только локальный поиск по источникам.")
                        if not self._rate_ok():
                            return response("429 Too Many Requests",{"error":"Достигнут общий лимит частоты обращений к шлюзу."})
                        if not self.live_lock.acquire(blocking=False):
                            return response("409 Conflict",{"error":"Шлюз занят. Дождитесь завершения анализа."})
                        try:
                            live=self.factory.create(secrets.token_hex(16),assistant=True)
                            answer=ask(data["question"],snapshot,self.fragments,live=live)
                        finally:
                            self.live_lock.release()
                    else:
                        answer=ask(data["question"],snapshot,self.fragments)
                    answer["journal_saved"]=self._log_assistant(answer)
                    self.store.save_assistant(username,token,snapshot["stamp"],data["question"].strip(),answer)
                    self.store.audit("assistant_asked",username)
                    return response("200 OK",answer)
            if path.startswith("/api/crm/"):
                if not session["subscription"]:
                    return response("403 Forbidden", {"error":"Для CRM необходима активная подписка."})
                if method == "GET" and path == "/api/crm/history":
                    return response("200 OK", self.crm.history(username))
                if method == "POST" and path == "/api/crm/note":
                    data = self._body(env)
                    if set(data) != {"operation"}:
                        raise ContractError("Неверный запрос CRM.")
                    return response("200 OK", self.store.crm_note(username,data["operation"]))
                with self.rate_lock:
                    now = time.monotonic()
                    self.crm_times = [t for t in self.crm_times if now-t < 60]
                    if len(self.crm_times) >= 30:
                        return response("429 Too Many Requests", {"error":"Слишком много запросов CRM. Повторите через минуту."})
                    self.crm_times.append(now)
                if method == "GET" and path == "/api/crm/deals":
                    return response("200 OK", {"deals":self.crm.deals()})
                if method == "POST" and path in ("/api/crm/recovery/preview", "/api/crm/recovery/send"):
                    data = self._body(env)
                    required = {"operation","note_id"} if path.endswith("/preview") else {"operation","note_id","fingerprint","confirmed"}
                    if set(data) != required:
                        raise ContractError("Неверный запрос восстановления CRM.")
                    if path.endswith("/preview"):
                        return response("200 OK", self.crm.recovery_preview(username,data))
                    result = self.crm.recovery_send(username,data)
                    self.store.audit("crm_note_recovered", username)
                    return response("200 OK", result)
                if method == "POST" and path in ("/api/crm/retry/preview", "/api/crm/retry/send"):
                    data = self._body(env)
                    required = {"operation"} if path.endswith("/preview") else {"operation","fingerprint","confirmed"}
                    if set(data) != required:
                        raise ContractError("Неверный запрос повторной отправки задач.")
                    if path.endswith("/preview"):
                        return response("200 OK", self.crm.retry_preview(username,data))
                    result = self.crm.retry_send(username,data)
                    self.store.audit("crm_tasks_retry", username)
                    return response("200 OK", result)
                if method == "POST" and path in ("/api/crm/preview", "/api/crm/send"):
                    data = self._body(env)
                    required = {"review_token", "version", "deal_id"}
                    if path.endswith("/send"):
                        required |= {"fingerprint", "confirmed"}
                    if set(data) != required:
                        raise ContractError("Неверный запрос CRM.")
                    if path.endswith("/preview"):
                        return response("200 OK", self.crm.preview(username,data))
                    result = self.crm.send(username,data)
                    self.store.audit("crm_" + result["status"], username)
                    return response("200 OK", result)
            if method == "GET" and path == "/api/history":
                self.store.audit("history_viewed",username)
                return response("200 OK", self.store.list(username))
            if method == "POST" and path in ("/api/history/open", "/api/history/delete"):
                data = self._body(env)
                if set(data) != {"review_token"}:
                    raise ContractError("Неверный запрос истории.")
                record = self.store.get(username,data["review_token"])
                if path.endswith("/delete"):
                    self.store.delete(username,record["review_token"])
                    self.store.audit("meeting_deleted", username)
                    return response("200 OK", {"ok":True})
                self.store.audit("meeting_opened",username)
                decorate_report(record["report"])
                if record["draft"] is not None:
                    # Use the same current deterministic payload as CRM preview,
                    # including for legacy drafts, without rewriting stored history.
                    original = generate_drafts(record["report"],record["decisions"])
                    record["draft"]["tasks"] = original["tasks"]
                    record["draft"]["crm_content"] = stream_content(record,original)
                return response("200 OK", record)
            if method == "POST" and path == "/api/review/save":
                data = self._body(env)
                if set(data) != {"review_token","version","decisions"}:
                    raise ContractError("Неверный запрос сохранения проверки.")
                record = self.store.get(username,data["review_token"])
                generate_drafts(record["report"],data["decisions"],allow_empty=True)
                version = self.store.update(username,record["review_token"],data["version"],decisions=data["decisions"])
                self.store.audit("review_saved", username)
                return response("200 OK", {"version":version})
            if method == "POST" and path == "/api/draft/task-dates":
                data = self._body(env)
                if set(data) != {"review_token","version","dates"} or not isinstance(data["dates"],dict) or not data["dates"]:
                    raise ContractError("Неверный запрос сроков задач.")
                record = self.store.get(username,data["review_token"])
                if type(data["version"]) is not int or record["version"] != data["version"]:
                    raise StaleRecord()
                if record["draft"] is None:
                    raise ContractError("Сначала сформируйте черновики.")
                original = generate_drafts(record["report"],record["decisions"])
                allowed = {task["item_id"] for task in original["tasks"]}
                if not set(data["dates"]) <= allowed:
                    raise ContractError("Срок можно изменить только для включённой задачи CRM.")
                dates = {mid:task_due_date(value) for mid,value in data["dates"].items()}
                for task in original['tasks']:
                    if task['item_id'] in dates:
                        for mid in task.get('item_ids',[task['item_id']]):
                            dates[mid] = dates[task['item_id']]
                decisions = [dict(d,task_due=dates[d["id"]]) if d["id"] in dates else d for d in record["decisions"]]
                updated = generate_drafts(record["report"],decisions)
                if {t["id"] for t in updated["tasks"]} != {t["id"] for t in original["tasks"]}:
                    raise ContractError("Изменение срока затрагивает совпадающие задачи. Уточните состав задач при верификации.")
                # No LLM, no regeneration of the email, no loss of manual text edits.
                draft = {**record["draft"],"crm":updated["crm"],"tasks":updated["tasks"]}
                edits = record["edits"]
                manual_crm = edits is not None and edits["crm"] not in (record["draft"]["crm"],original["crm"])
                if edits is not None and not manual_crm:
                    edits = {**edits,"crm":updated["crm"]}
                version = self.store.update(username,record["review_token"],data["version"],decisions=decisions,draft=draft,edits=edits,task_dates=True)
                self.store.audit("task_dates_saved", username)
                return response("200 OK", {"version":version,"tasks":updated["tasks"],"dates":dates,
                    "crm_display":edits["crm"] if edits is not None else updated["crm"],"manual_crm":manual_crm,
                    "crm_content":stream_content({**record,"decisions":decisions,"draft":draft,"edits":edits},updated)})
            if method == "POST" and path == "/api/draft/save":
                data = self._body(env)
                if set(data) != {"review_token","version","subject","email","crm"}:
                    raise ContractError("Неверный запрос сохранения черновика.")
                edits = {k:data[k] for k in ("subject","email","crm")}
                if any(not isinstance(edits[k],str) or len(edits[k])>limit for k,limit in (("subject",250),("email",12000),("crm",18000))):
                    raise ContractError("Превышена допустимая длина черновика.")
                record = self.store.get(username,data["review_token"])
                version = self.store.update(username,record["review_token"],data["version"],edits=edits)
                self.store.audit("draft_edited", username)
                return response("200 OK", {"version":version,"crm_content":stream_content({**record,"edits":edits})})
            if method == "GET" and path == "/api/config":
                return response("200 OK", {"live_available": self.factory.configured() and not self.factory.shared.stopped.is_set(),
                    "live_configured": self.factory.configured(), "allow_custom_live": self.allow_custom_live,
                      "fast_pipeline": self.factory.fast_pipeline,
                      "optimized_pipeline":self.factory.optimized_pipeline,
                    "public": self.public, "assistant_live": self.allow_custom_live and self.factory.configured() and not self.factory.shared.stopped.is_set(), "crm": self.crm.info(), "examples": self.examples, "max_chars": 12000, "max_items": MAX_RUNTIME_ITEMS, "max_local_items": 30,
                    "total_rules": len(self.fragments), "total_docs": len({f.source for f in self.fragments})})
            if method == "GET" and path == "/api/knowledge":
                self.store.audit("knowledge_viewed",username)
                return response("200 OK", [{"id":f.id,"document":f.document,"title":f.title,"source":f.source,"text":f.text} for f in self.fragments])
            if method == "GET" and path == "/api/evaluation":
                return response("200 OK", {"checkpoint3": {"scope":"Отдельные проверки условий; не полный цикл", "model":"Gemma 4 26B A4B", "passed":22,"total":24,"p50_s":6.84,"monthly_1000_usd":0.59},
                    "checkpoint2":{"scope":"Контрольные запросы поиска", "methods":[{"name":"TF-IDF","recall":61.1},{"name":"Семантический","recall":72.2},{"name":"Гибридный","recall":72.2},{"name":"Гибридный + реранкинг","recall":91.7}],"no_context_accuracy":100},
                    "mvp":json_file(ROOT / "evaluation" / "local_report.json", None), "live":json_file(ROOT / "evaluation" / "live_smoke.json", None), "assistant":json_file(ROOT / "evaluation" / "assistant_report.json", None)})
            if method == "POST" and path == "/api/import":
                if self.public and not self.auth_required and not self._rate_ok():
                    return response("429 Too Many Requests", {"error":"Слишком много запросов, попробуйте через минуту."})
                from .importer import extract_file
                text = extract_file(self._body(env))
                self.store.audit("transcript_imported",username)
                return response("200 OK", {"text":text})
            if method == "POST" and path == "/api/analyze":
                if not self._rate_ok():
                    return response("429 Too Many Requests", {"error":"Слишком много запусков, попробуйте через минуту."})
                data = self._body(env)
                if set(data) - {"text", "mode", "synthetic"} or "text" not in data or data.get("synthetic") is not True:
                    raise ContractError("Подтвердите, что текст содержит только синтетические учебные данные.")
                mode = data.get("mode", "local")
                if not isinstance(data["text"], str) or mode not in ("local", "live"):
                    raise ContractError("Неизвестный режим.")
                self.store.require_capacity(username)
                if mode == "live":
                    if not self.allow_custom_live and data["text"] not in {x["transcript"] for x in self.examples}:
                        raise ContractError("В опубликованной демоверсии живой анализ доступен только для встроенных примеров.")
                    if not self.live_lock.acquire(blocking=False):
                        return response("409 Conflict", {"error":"Уже выполняется живой анализ. Дождитесь окончания."})
                    try:
                        rid = secrets.token_hex(16)
                        live = self.factory.create(rid)
                        report = self.pipeline.analyze(data["text"], mode="live", live=live, run_id=rid)
                    finally:
                        self.live_lock.release()
                else:
                    report = self.pipeline.analyze(data["text"])
                report["draft_llm_allowed"] = self.allow_custom_live or data["text"] in {x["transcript"] for x in self.examples}
                report["journal_saved"] = self._log(report)
                token = self.store.create(username,data["text"],report)
                self.store.audit("meeting_created", username)
                return response("200 OK", {**report, "review_token": token,"version":1})
            if method == "POST" and path == "/api/drafts":
                data = self._body(env)
                if not {"review_token", "version", "decisions"} <= set(data) <= {"review_token", "version", "decisions", "email_mode"} or data.get("email_mode", "template") not in ("template", "llm"):
                    raise ContractError("Нарушен контракт запроса черновиков.")
                record = self.store.get(username,data["review_token"])
                if type(data["version"]) is not int or record["version"] != data["version"]:
                    raise StaleRecord()
                report = record["report"]
                result = generate_drafts(report, data["decisions"])
                result["email_generation"] = self._compose_email(report, result, data.get("email_mode", "template"))
                result["journal_saved"] = self._log(report, "drafts", len(result["accepted_ids"]), review=result)
                result["version"] = self.store.update(username,record["review_token"],data["version"],decisions=data["decisions"],draft=result)
                self.store.audit("draft_generated", username)
                result["crm_content"] = stream_content({**record,"decisions":data["decisions"],"draft":result,"edits":None},result)
                return response("200 OK", result)
            return response("404 Not Found", {"error":"Страница не найдена."})
        except CRMUnavailable as e:
            return response("503 Service Unavailable", {"error":str(e)})
        except ContractError as e:
            return response("400 Bad Request", {"error": str(e)})
        except MissingRecord:
            return response("404 Not Found", {"error":"Запись не найдена или удалена."})
        except StaleRecord:
            return response("409 Conflict", {"error":"Запись изменилась в другой вкладке. Откройте её из истории заново."})
        except (BenchmarkError, OSError) as e:
            return response("503 Service Unavailable", {"error": sanitized_error(e)})
        except Exception:
            # Do not leak application/configuration or stack trace into browser.
            return response("500 Internal Server Error", {"error":"Внутренняя ошибка. Изменения не отправлены. Обратитесь к разработчику."})


def create_app():
    if os.getenv('MVP_DEPLOY_PROFILE') == 'release':
        from .preflight import release_errors
        errors = release_errors()
        if errors:
            raise ValueError('Release preflight failed: ' + '; '.join(errors))
    return App()
