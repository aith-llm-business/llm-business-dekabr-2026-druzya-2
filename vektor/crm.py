"""Optional CRM export. No external write without explicit, version-bound confirmation."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

from src.retriever import ROOT
from .contracts import ContractError
from .drafts import generate_drafts
from .storage import StaleRecord

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
LOG = logging.getLogger(__name__)
DEMO_DEALS = (
    {"id": "demo-alpha", "name": "ООО «Альфа» — внедрение платформы"},
    {"id": "demo-horizon", "name": "ООО «Горизонт» — пилотный проект"},
    {"id": "demo-promtech", "name": "ООО «ПромТех» — продление договора"},
)


class CRMUnavailable(Exception):
    pass


class CRMRejected(CRMUnavailable):
    """Provider explicitly rejected the request, rather than losing its receipt."""
    def __init__(self, message="CRM отклонила запрос.", *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def rejection_reason(value):
    """Classify a provider status header without logging remote text or secrets."""
    value = str(value or "").casefold()[:500]
    if "assignment failure" in value or "assignment permission" in value:
        return "assignment"
    if "parent" in value and "access" in value:
        return "parent_access"
    if "user" in value and ("access" in value or "permission" in value):
        return "user_access"
    if "team" in value and ("access" in value or "permission" in value):
        return "team_access"
    if "link" in value or "related" in value:
        return "related_record_access"
    if "create" in value and "access" in value:
        return "create_access"
    if "read" in value and "access" in value:
        return "read_access"
    if "edit" in value and "access" in value:
        return "edit_access"
    return "unspecified" if value else "no_status_reason"


def settings():
    values = {}
    path = Path(os.getenv("MVP_ENV_FILE", str(ROOT / ".env")))
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip().startswith("MVP_CRM_"):
                values[key.strip()] = value.strip().strip('"').strip("'")
    values.update({k: v for k, v in os.environ.items() if k.startswith("MVP_CRM_")})
    return values


def valid_id(value):
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


class EspoCRM:
    """Only configured synthetic opportunities; secrets remain on the server."""
    def __init__(self, base, key, ids):
        base = base.rstrip("/")
        parsed = urlsplit(base)
        if (parsed.scheme not in ("https", "http") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or (parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"))):
            raise ValueError("CRM URL must be HTTPS (HTTP only on loopback).")
        if not key or len(key) > 512 or not key.isascii() or not key.isprintable():
            raise ValueError("Configure a dedicated EspoCRM API key.")
        if not 1 <= len(ids) <= 10 or len(set(ids)) != len(ids) or not all(map(valid_id, ids)):
            raise ValueError("Configure 1–10 synthetic opportunity IDs.")
        self.base, self.key, self.ids = base, key, tuple(ids)
        # Never forward credentials through redirects or an environment proxy.
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def _call(self, method, path, payload=None):
        req = Request(self.base + "/api/v1/" + path,
                      data=None if payload is None else json.dumps(payload, ensure_ascii=False).encode(),
                      headers={"X-Api-Key": self.key, "Accept": "application/json",
                               "Content-Type": "application/json"}, method=method)
        try:
            # A slow cloud write can commit before the HTTP receipt arrives.
            # Allow a longer response window, but never retry a write blindly.
            with self.opener.open(req, timeout=25 if method == "POST" else 10) as resp:
                raw = resp.read(512_001)
                if len(raw) > 512_000:
                    raise ValueError("oversize response")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ValueError("invalid response")
                return result
        except HTTPError as exc:
            if method == "POST" and path == "Note":
                LOG.warning("EspoCRM Note HTTP %s, reason=%s", exc.code,
                            rejection_reason(exc.headers.get("X-Status-Reason") if exc.headers else None))
            if exc.code in (400,401,403,404,422):
                # Only a fixed classification is logged. Do not copy raw headers,
                # API keys, response bodies, or meeting text into diagnostics.
                if method == "POST" and path == "Task":
                    LOG.warning("EspoCRM Task rejected: HTTP %s, reason=%s", exc.code,
                                rejection_reason(exc.headers.get("X-Status-Reason") if exc.headers else None))
                raise CRMRejected(f"CRM отклонила запрос (HTTP {exc.code}). Проверьте права API и поля карточки.", http_status=exc.code) from None
            raise CRMUnavailable("CRM не подтвердила операцию. Проверьте подключение и права API.") from None
        except (URLError, OSError, ValueError, UnicodeError) as exc:
            if method == "POST" and path in ("Note", "Task"):
                reason = exc.reason if isinstance(exc, URLError) else exc
                LOG.warning("EspoCRM %s receipt unavailable: %s", path, type(reason).__name__)
            raise CRMUnavailable("CRM не подтвердила операцию. Проверьте подключение и права API.") from None

    def deal(self, deal_id):
        if deal_id not in self.ids:
            raise ContractError("Выберите разрешённую учебную сделку.")
        row = self._call("GET", "Opportunity/" + deal_id)
        if row.get("id") != deal_id or not isinstance(row.get("name"), str) or not row["name"].strip() or len(row["name"]) > 250:
            raise CRMUnavailable("CRM вернула некорректную карточку.")
        return {"id": deal_id, "name": row["name"]}

    def deals(self):
        return [self.deal(deal_id) for deal_id in self.ids]

    def post(self, deal_id, text):
        if deal_id not in self.ids:
            raise ContractError("Выберите разрешённую учебную сделку.")
        row = self._call("POST", "Note", {"type": "Post", "parentType": "Opportunity",
                                          "parentId": deal_id, "post": text})
        if not valid_id(row.get("id")):
            raise CRMUnavailable("CRM не вернула идентификатор записи.")
        return row["id"]

    def read_operation_note(self, deal_id, note_id, operation):
        """Confirm one already-created post by ID, never search client history."""
        if deal_id not in self.ids or not valid_id(note_id) or not valid_id(operation):
            raise ContractError("Укажите ID ранее созданного протокола разрешённой сделки.")
        row = self._call("GET", "Note/" + note_id)
        marker = "\n\nВектор · операция " + operation
        if (row.get("id") != note_id or row.get("type") != "Post"
                or row.get("parentType") != "Opportunity" or row.get("parentId") != deal_id
                or not isinstance(row.get("post"), str)
                or not row["post"].replace("\r\n", "\n").endswith(marker)):
            raise ContractError("Запись CRM не совпадает с отправленным протоколом. Продолжение заблокировано.")
        return row["post"].replace("\r\n", "\n")[:-len(marker)]

    def create_task(self, deal_id, task, operation):
        if deal_id not in self.ids:
            raise ContractError("Выберите разрешённую учебную сделку.")
        if not valid_id(task.get("assigned_user_id")):
            raise CRMRejected("Для задачи не назначен пользователь CRM.")
        payload = {"name":task["title"], "status":"Not Started", "priority":task["priority"],
                   "description":task["description"]+"\n\nВектор · операция "+operation+" / "+task["id"],
                   "parentType":"Opportunity", "parentId":deal_id,
                   "assignedUserId":task.get("assigned_user_id")}
        if task.get("date_end"):
            payload["dateEndDate"] = task["date_end"]
        if task.get("team_id"):
            payload["teamsIds"] = [task["team_id"]]
        row = self._call("POST","Task",payload)
        if not valid_id(row.get("id")):
            raise CRMUnavailable("CRM не вернула идентификатор задачи.")
        return row["id"]


class CRM:
    def __init__(self, store, *, public=False, auth_required=True, config=None):
        self.store = store
        cfg = settings() if config is None else config
        self.mode = cfg.get("MVP_CRM_MODE", "demo")
        self.provider = None
        self.target = "demo"
        self.reason = None
        self.task_team = cfg.get("MVP_CRM_TASK_TEAM_ID") or None
        self.owner_map = {}
        try:
            mapping = json.loads(cfg.get("MVP_CRM_TASK_OWNER_MAP") or "{}")
            if not isinstance(mapping,dict) or not all(isinstance(k,str) and k.strip() and valid_id(v) for k,v in mapping.items()):
                raise ValueError()
            if self.task_team is not None and not valid_id(self.task_team):
                raise ValueError()
            self.owner_map = {k.strip().casefold():v for k,v in mapping.items()}
        except (ValueError,TypeError):
            self.task_team = None
            self.owner_map = {}
            self.task_config_error = True
        else:
            self.task_config_error = False
        if self.mode not in ("demo", "espo", "off"):
            self.mode, self.reason = "off", "Некорректный режим CRM."
        if self.mode == "espo":
            if public and not auth_required:
                self.mode, self.reason = "off", "Для внешней CRM на публичном сервере требуется авторизация."
            else:
                try:
                    self.provider = EspoCRM(cfg.get("MVP_CRM_URL", ""), cfg.get("MVP_CRM_API_KEY", ""),
                                           [x.strip() for x in cfg.get("MVP_CRM_TEST_DEAL_IDS", "").split(",") if x.strip()])
                    self.target = "espo:" + hashlib.sha256(self.provider.base.encode()).hexdigest()[:24]
                except ValueError:
                    self.mode, self.reason = "off", "Настройте адрес, ключ и ID учебных сделок на сервере."
        if self.mode == "off" and not self.reason:
            self.reason = "Интеграция отключена."

    def info(self):
        return {"mode": self.mode, "reason": self.reason, "base_url": self.provider.base if self.mode == "espo" and self.provider else None}

    def require(self):
        if self.mode == "off":
            raise ContractError(self.reason)

    def deals(self):
        self.require()
        return list(DEMO_DEALS) if self.mode == "demo" else self.provider.deals()

    def deal(self, deal_id):
        self.require()
        if not valid_id(deal_id):
            raise ContractError("Некорректная сделка.")
        if self.mode == "demo":
            for row in DEMO_DEALS:
                if row["id"] == deal_id:
                    return row
            raise ContractError("Выберите учебную сделку.")
        return self.provider.deal(deal_id)

    def history(self, username):
        return self.store.crm_history(username)

    def _prepare(self, username, data):
        self.require()
        record = self.store.get(username, data["review_token"])
        if type(data["version"]) is not int or record["version"] != data["version"]:
            raise StaleRecord()
        if not record["draft"]:
            raise ContractError("Сначала сформируйте черновики после ручной проверки.")
        deal = self.deal(data["deal_id"])
        text = build_text(record)
        tasks = generate_drafts(record["report"],record["decisions"])["tasks"]
        if tasks and self.mode == "espo" and self.task_config_error:
            raise ContractError("Проверьте конфигурацию команды и ответственных CRM.")
        tasks = self._assign_tasks(tasks)
        fingerprint = hashlib.sha256(json.dumps(
            [self.target, record["review_token"], record["version"], deal, text, tasks],
            ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        return record, deal, text, tasks, fingerprint

    def _assign_tasks(self, tasks):
        return [{**task, "assigned_user_id":self.owner_map.get((task.get("owner") or "").strip().casefold()) if self.mode=="espo" else None,
                 "team_id":self.task_team if self.mode=="espo" else None} for task in tasks]

    def _task_blocker(self, tasks):
        if self.mode == "espo" and tasks and any(not t.get("assigned_user_id") for t in tasks):
            return "Для менеджера встречи не настроен пользователь EspoCRM. Назначение обязательно; пакет не отправлен."
        return None

    def preview(self, username, data):
        record, deal, text, tasks, fingerprint = self._prepare(username, data)
        return {"deal": deal, "text": text, "tasks":tasks, "fingerprint": fingerprint, "mode": self.mode,
                "existing": self.store.crm_existing(username,record["review_token"],self.target,deal["id"]),
                "task_blocker": self._task_blocker(tasks)}

    def send(self, username, data):
        if data.get("confirmed") is not True:
            raise ContractError("Подтвердите запись после просмотра.")
        record, deal, text, tasks, fingerprint = self._prepare(username, data)
        if data.get("fingerprint") != fingerprint:
            raise ContractError("Предпросмотр изменился. Проверьте запись заново.")
        blocker = self._task_blocker(tasks)
        if blocker:
            raise ContractError(blocker)
        op_id = secrets.token_hex(16)
        marker = f"\n\nВектор · операция {op_id}"
        payload = text + marker
        row, fresh = self.store.crm_reserve(username, record["review_token"], record["version"],
                                            self.target, self.mode, deal, op_id, fingerprint, payload, tasks)
        if not fresh or self.mode == "demo":
            return row
        # The durable reservation exists before the network call. No retry
        # after lost response, process crash or malformed provider receipt.
        try:
            external_id = self.provider.post(deal["id"], payload)
        except CRMUnavailable:
            self.store.crm_finish(username, op_id, "unknown", None)
            self.store.crm_tasks_skip(username, op_id)
            return self.store.crm_result(username,op_id)
        self.store.crm_finish(username, op_id, "saved", external_id)
        # Each task has its own durable reservation and receipt. Failure of one
        # task does not hide the already-created Note or other tasks.
        for task in tasks:
            if not self.store.crm_task_start(username,op_id,task["id"]):
                continue
            try:
                task_id = self.provider.create_task(deal["id"],task,op_id)
            except CRMRejected as exc:
                self.store.crm_task_finish(username,op_id,task["id"],"rejected",http_status=exc.http_status)
            except CRMUnavailable:
                self.store.crm_task_finish(username,op_id,task["id"],"unknown")
            else:
                self.store.crm_task_finish(username,op_id,task["id"],"saved",task_id)
        return self.store.crm_result(username,op_id)


    def retry_preview(self, username, data):
        self.require()
        if self.mode != "espo" or not valid_id(data.get("operation")):
            raise ContractError("Повтор доступен только для отклонённых задач EspoCRM.")
        row = self.store.crm_result(username,data["operation"])
        record = self.store.get(username,row["meeting_id"])
        existing = self.store.crm_existing(username,row["meeting_id"],self.target,row["deal_id"])
        if not existing or existing["id"] != row["id"] or row["status"] != "saved" or record["version"] != row["version"]:
            raise ContractError("Версия встречи или назначение сделки изменились. Проверьте запись вручную.")
        deal = self.deal(row["deal_id"])
        current = {t["id"]:t for t in self._assign_tasks(generate_drafts(record["report"],record["decisions"])["tasks"])}
        tasks = []
        for old in row["tasks"]:
            if old["status"] != "rejected" or old["retry_count"]:
                continue
            task = current.get(old["id"])
            if not task or task["title"] != old["title"] or task["due"] != old["due"]:
                raise ContractError("Содержание задачи изменилось. Проверьте её в CRM вручную.")
            tasks.append(task)
        if not tasks:
            raise ContractError("Нет задач с подтверждённым отказом, доступных для повтора.")
        fingerprint = hashlib.sha256(json.dumps([self.target,row["id"],row["version"],deal,tasks],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        return {"operation":row["id"],"version":row["version"],"deal":deal,"tasks":tasks,"fingerprint":fingerprint,"task_blocker":self._task_blocker(tasks)}

    def recovery_preview(self, username, data):
        """Reconcile only a lost Note receipt; never create a second Note."""
        self.require()
        if self.mode != "espo" or not valid_id(data.get("operation")) or not valid_id(data.get("note_id")):
            raise ContractError("Укажите ID операции и записи EspoCRM.")
        row = self.store.crm_result(username, data["operation"])
        record = self.store.get(username, row["meeting_id"])
        existing = self.store.crm_existing(username, row["meeting_id"], self.target, row["deal_id"])
        if (row["mode"] != "espo" or row["status"] != "unknown" or row["external_id"]
                or not existing or existing["id"] != row["id"] or record["version"] < row["version"]
                or not record["draft"] or any(t["status"] != "not_attempted" for t in row["tasks"])):
            raise ContractError("Операция уже обработана или встреча изменилась. Проверьте журнал CRM.")
        tasks = [{k:v for k,v in t.items() if k not in ("status", "external_id", "http_status", "retry_count")} for t in row["tasks"]]
        if tasks != self._assign_tasks(tasks) or self.task_config_error:
            raise ContractError("Назначение задач CRM изменилось. Продолжение заблокировано.")
        # Reconcile the immutable original package even if the manager has edited
        # the current draft since the lost receipt. Validate all Note text against
        # the original fingerprint, not the latest (possibly different) draft.
        note_id = data["note_id"]
        text = self.provider.read_operation_note(row["deal_id"], note_id, row["id"])
        deal = {"id":row["deal_id"],"name":row["deal_name"]}
        original_hash = hashlib.sha256(json.dumps([self.target,row["meeting_id"],row["version"],deal,text,tasks],
                                                ensure_ascii=False,separators=(",", ":")).encode()).hexdigest()
        if original_hash != self.store.crm_original_fingerprint(username, row["id"]):
            raise ContractError("Текст или задачи не совпадают с исходным пакетом. Продолжение заблокировано.")
        fingerprint = hashlib.sha256(json.dumps([self.target, row["id"], row["version"], record["version"], note_id, text, tasks],
                                              ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return {"operation":row["id"], "note_id":note_id, "version":row["version"], "current_version":record["version"], "deal_id":row["deal_id"],
                "tasks":tasks, "fingerprint":fingerprint, "task_blocker":self._task_blocker(tasks)}

    def recovery_send(self, username, data):
        if data.get("confirmed") is not True:
            raise ContractError("Подтвердите восстановление протокола и создание неотправленных задач.")
        preview = self.recovery_preview(username, data)
        if data.get("fingerprint") != preview["fingerprint"] or preview["task_blocker"]:
            raise ContractError(preview["task_blocker"] or "Предпросмотр изменился. Проверьте его заново.")
        op = preview["operation"]
        if not self.store.crm_recover_note(username, op, self.target, preview["version"], preview["current_version"], preview["note_id"]):
            raise ContractError("Операция уже обработана или встреча изменилась. Обновите журнал.")
        # Only previously unattempted tasks are newly queued, with durable reservations.
        for task in preview["tasks"]:
            if not self.store.crm_task_start(username, op, task["id"]):
                continue
            try:
                task_id = self.provider.create_task(preview["deal_id"], task, op)
            except CRMRejected as exc:
                self.store.crm_task_finish(username, op, task["id"], "rejected", http_status=exc.http_status)
            except CRMUnavailable:
                self.store.crm_task_finish(username, op, task["id"], "unknown")
            else:
                self.store.crm_task_finish(username, op, task["id"], "saved", task_id)
        return self.store.crm_result(username, op)

    def retry_send(self, username, data):
        if data.get("confirmed") is not True:
            raise ContractError("Подтвердите повтор отклонённых задач.")
        preview = self.retry_preview(username,data)
        if data.get("fingerprint") != preview["fingerprint"]:
            raise ContractError("Предпросмотр изменился. Проверьте задачи заново.")
        if preview["task_blocker"]:
            raise ContractError(preview["task_blocker"])
        op = preview["operation"]
        for task in preview["tasks"]:
            if not self.store.crm_task_retry_start(username,op,task,preview["version"]):
                continue
            try:
                task_id = self.provider.create_task(preview["deal"]["id"],task,op)
            except CRMRejected as exc:
                self.store.crm_task_finish(username,op,task["id"],"rejected",http_status=exc.http_status)
            except CRMUnavailable:
                self.store.crm_task_finish(username,op,task["id"],"unknown")
            else:
                self.store.crm_task_finish(username,op,task["id"],"saved",task_id)
        return self.store.crm_result(username,op)


def stream_content(record, original=None):
    """Canonical Stream entry and optional manager supplement, independently of a deal."""
    if original is None:
        original = generate_drafts(record["report"], record["decisions"])
    edited = (record.get("edits") or {}).get("crm")
    # Preserve manager edits; canonical findings cannot be silently removed.
    text = original["crm"].replace("ИТОГИ ВСТРЕЧИ — черновик для CRM", "ИТОГИ ВСТРЕЧИ — Вектор", 1)
    # An unchanged draft saved before the summary format changed is not a
    # human-authored supplement. Preserve only actual edits against its baseline.
    baseline = (record.get("draft") or {}).get("crm")
    supplement = edited if edited and edited != original["crm"] and edited != baseline else ""
    return {"protocol": text, "supplement": supplement}


def build_text(record):
    """Persist a reviewed snapshot, not the raw transcript or the client email."""
    content = stream_content(record)
    text = content["protocol"]
    if content["supplement"]:
        text += "\n\nДополнение менеджера (ручная редакция):\n" + content["supplement"]
    if len(text) > 48_000:
        raise ContractError("Запись CRM слишком длинная. Сократите ручное дополнение.")
    return text
