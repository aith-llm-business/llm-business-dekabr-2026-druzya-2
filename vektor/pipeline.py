"""Explicit workflow; model processes evidence, not application privileges."""
from __future__ import annotations
import re
import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from dataclasses import asdict
from src.retriever import ContextRetriever, DEFAULT_CORPUS, load_fragments, SearchHit
from src.checkpoint3 import BenchmarkError
from src.disputa_api import GatewayError
from .contracts import (MATCH, CONFLICT, APPROVAL, UNKNOWN, ContractError, parse_transcript, hit_dict)
from .extractor import (local_extract, classify_local, INJECTION, REGULATED, split_parts,
                        QUESTION, PROPOSAL, COMMITTED, ORGANIZATIONAL, DUE, grounded_owner,
                        is_quote_request, scope_keys, is_followup, quantity_coordination, tentative_delivery, safety_gate, optional_meeting)
from .task_plan import options_for
from .rules import inspect_rules, combined_findings, merge_guard, technical_question_guard, question_policy_guard
from .discussion import group_requests


def unknown(explanation="Недостаточно проверяемых оснований для вывода.", step="Уточнить условие и найти применимое правило.", verification="insufficient"):
    return {"status": UNKNOWN, "explanation": explanation, "next_step": step, "evidence": [], "verification": verification}


def empty_usage():
    return {"model": None, "embedding_model": None, "rerank_model": None, "calls": [], "call_count": 0,
            "known_cost_usd": 0, "cost_usd": 0, "missing_cost_calls": 0, "reported_cost_calls": 0,
            "estimated_cost_calls": 0, "input_tokens": 0, "output_tokens": 0, "reserved_usd": 0,
            "run_limit_usd": None, "process_reserved_usd": None, "process_limit_usd": None, "price_as_of": None}


def sanitized_error(exc):
    if isinstance(exc, ContractError):
        return str(exc)  # ContractError messages contain no user text or secrets.
    if isinstance(exc, BenchmarkError):
        code = str(exc)
        if re.fullmatch(r"(?:http_\d+|[a-z_]{2,50})", code):
            descriptions = {"live_not_configured": "Ключ Disputa не настроен.", "http_429": "HTTP 429: внешний лимит достигнут.",
                            "rate_cooldown": "Шлюз временно ограничил запросы; новые обращения приостановлены до окончания паузы.",
                            "run_budget_exhausted": "Достигнут расчётный лимит запуска.", "estimated_budget_exhausted": "Достигнут общий расчётный лимит.",
                            "run_call_limit": "Достигнут лимит числа запросов.", "experiment_stopped": "Сетевые вызовы остановлены до перезапуска после проверки лимита."}
            return descriptions.get(code, "Внешний этап завершился ошибкой: " + code)
    return "Этап не выполнен."


def is_confirmable(item):
    if item.get("processing_state") in {"failed", "extraction_incomplete"} or item.get("related_amendments"):
        return False
    return (item["kind"] == "commitment" and item.get("status") == MATCH and bool(item.get("evidence"))
            and item.get("verification") not in {"check_error", "compound_unknown"}) or (
                item["kind"] == "organizational" and item.get("status") is None and item.get("verification") == "not_applicable")


class Pipeline:
    def __init__(self, fragments=None):
        self.fragments = fragments if fragments is not None else load_fragments(DEFAULT_CORPUS)
        self.lexical = ContextRetriever(self.fragments)
        self.by_id = {f.id: f for f in self.fragments}

    def _guard_for(self, item, rules_enabled):
        quote=item["quote"]
        findings=inspect_rules(quote,self.fragments) if rules_enabled else []
        return (technical_question_guard(quote,self.fragments)
                if rules_enabled and item["kind"]=="question" else None) or combined_findings(findings)

    def _supplement_context(self, selected, guard):
        selected=list(selected)
        if guard:
            existing={h.id for h in selected}
            for ev in guard["evidence"]:
                f=self.by_id[ev["id"]]
                if f.id not in existing:
                    selected.append(SearchHit(**asdict(f),score=1.0))
                    existing.add(f.id)
            if len(selected)>5:
                rule_ids={ev["id"] for ev in guard["evidence"]}
                selected=sorted(selected,key=lambda hit: hit.id not in rule_ids)[:5]
        return selected

    @staticmethod
    def _guard_only(quote,guard):
        if guard and (guard["verification"]=="technical_feasibility_unknown" or guard.get("procedure_only")):
            return guard
        if guard and guard["status"]==CONFLICT and len(re.findall(r"скидк\w*\s*(?:в размере\s*|на\s*)?\d+(?:[.,]\d+)?\s*%",quote,re.I))>1 and {e["id"] for e in guard["evidence"]}=={"PRC-01"}:
            return {**guard,"verification":"rule_guard_compound"}
        return None

    def _verify_item(self, item, live, mode, rules_enabled, event):
        """Independent per-item RAG and strict verdict, including the existing guards."""
        quote = item["quote"]
        b = time.perf_counter()
        can_continue = True
        selected = []
        guard = None
        try:
            guard = self._guard_for(item, rules_enabled)
            if mode == "live":
                selected, candidates, timings = live.search(quote)
                search_info = getattr(live, "last_search", None) or {}
                method = search_info.get("method", "hybrid_rerank")
            else:
                candidates = self.lexical.search(quote, top_k=10, min_score=0)
                selected, timings, method = [], {}, "lexical_candidates"
            # An exact-ID supplement follows explicit rule matches, not gold labels.
            selected = self._supplement_context(selected,guard)
            item["retrieval"] = {"selected": [hit_dict(x) for x in selected], "candidates": [hit_dict(x) for x in candidates],
                                 "timings_ms": timings, "method": method,
                                 "rule_ids": [e["id"] for e in guard["evidence"]] if guard else []}
            fallback = method in {"hybrid_fallback", "lexical_fallback"}
            if fallback:
                item["retrieval"]["fallback_reason"] = search_info.get("reason")
            event("retrieve", b, item_id=item["id"], note=(f"{len(selected)} фрагментов / {len(candidates)} кандидатов" +
                  (f" · резервный поиск ({method})" if fallback else "")))
            b = time.perf_counter()
            if guard and guard["verification"] == "technical_feasibility_unknown":
                # A process rule cannot prove technical feasibility. No
                # model generation is needed for this narrow question.
                result = guard
            elif mode == "live":
                result = self._guard_only(quote,guard) or merge_guard(live.check(quote,selected),guard)
            else:
                result = guard or unknown("Локальный режим не выявил однозначного формализованного правила.", "Проверить кандидатов поиска вручную или выполнить живой анализ.")
            if fallback and result["status"] == MATCH:
                # A missed rule in a degraded search can invalidate a positive
                # verdict. Preserve evidence but do not claim full compliance.
                result = {**unknown("Использован резервный поиск; полнота нормативных оснований не подтверждена.",
                                    "Проверить найденные основания; условие не считать согласованным.",
                                    "fallback_context_unknown"), "evidence": result["evidence"]}
            # A positive check on a compound or conditional sentence may
            # be semantically partial. Require splitting/review instead.
            if result["status"] == MATCH and not result.get("procedure_only") and re.search(r"\b(?:и|также|или|если|либо)\b", quote, re.I):
                result = {**unknown("В реплике возможны несколько условий или оговорка; полное соответствие не доказано.", "Разделить условия и проверить каждое отдельно.", "compound_unknown"), "evidence": result["evidence"]}
            result.pop("explicit_refusal", None)
            item.update(result)
            event("check_validate", b, item_id=item["id"], note=result["verification"])
        except (ContractError, BenchmarkError, GatewayError, OSError, ValueError, TypeError, KeyError) as exc:
            # A malformed or truncated item response is isolated. Do
            # not repeatedly call a stopped gateway/budget.
            can_continue = isinstance(exc, ContractError) or (
                isinstance(exc, BenchmarkError) and str(exc) == "incomplete_generation")
            err = sanitized_error(exc)
            if guard and guard["status"] in {APPROVAL, CONFLICT}:
                item.update({**guard, "verification":"rule_guard_on_error", "processing_state":"rule_only"})
            else:
                item.update(status=None,
                            explanation="Автоматическая проверка не завершена; бизнес-вердикт не установлен.",
                            next_step="Условие не считается подтверждённым.", evidence=[],
                            verification="check_error", processing_state="failed")
            event("check_validate", b, "error", item["id"], err)
        return can_continue

    def _verify_group(self, items, live, rules_enabled, event):
        """Prepare independent contexts, then replay the existing item-level guards."""
        from .runtime_batch import ReplayItem, SearchOutcome
        started=time.perf_counter()
        searches=live.search_batch({item["id"]:item["quote"] for item in items})
        event("rerank_batch",started,note=f"{len(items)} независимых пунктов")
        checks={}
        contexts={}
        for item in items:
            iid,quote=item["id"],item["quote"]
            search=searches.get(iid)
            if not isinstance(search,SearchOutcome):
                continue
            guard=self._guard_for(item,rules_enabled)
            context=self._supplement_context(search.selected,guard)
            contexts[iid]=context
            if not self._guard_only(quote,guard):
                checks[iid]=(quote,context)
        started=time.perf_counter()
        verified=live.check_batch(checks) if checks else {}
        event("compliance_batch",started,note=f"{len(checks)} независимых вердиктов")
        can_continue=True
        for item in items:
            iid=item["id"]
            result=searches.get(iid,ContractError("Отсутствует результат пакетного поиска."))
            replay=ReplayItem(result,verified.get(iid),contexts.get(iid,[]))
            if not self._verify_item(item,replay,"live",rules_enabled,event):
                can_continue=False
        return can_continue

    def _batch_verify(self,pending,live,rules_enabled,event):
        """At most three workers; the opt-in profile permits groups of four."""
        from .runtime_batch import batch_size
        started=time.perf_counter()
        try:
            count=live.prepare_searches([item["quote"] for item in pending])
            event("batch_embeddings",started,note=f"{count} реплик в пакете" if count else "Обычный поиск после отклонения пакета")
        except (ContractError,BenchmarkError,GatewayError,OSError,ValueError,TypeError,KeyError) as exc:
            event("batch_embeddings",started,"error",note=sanitized_error(exc))
            for item in pending:
                self._mark_skipped(item,event)
            return
        size=batch_size(live)
        groups=[pending[i:i+size] for i in range(0,len(pending),size)]
        workers=min(live.parallel_workers,len(groups))
        remaining=iter(enumerate(groups))
        active,finished={},{}
        can_continue=True
        with ThreadPoolExecutor(max_workers=workers,thread_name_prefix="vektor-batch") as executor:
            def fill():
                while len(active)<workers:
                    entry=next(remaining,None)
                    if entry is None: break
                    index,group=entry
                    worker=live.fork_item()
                    future=executor.submit(self._verify_group,group,worker,rules_enabled,event)
                    active[future]=(index,group,worker)
            fill()
            while active:
                done,_=wait(active,return_when=FIRST_COMPLETED)
                for future in done:
                    index,group,worker=active.pop(future)
                    finished[index]=worker
                    try:
                        if not future.result(): can_continue=False
                    except (ContractError,BenchmarkError,GatewayError,OSError,ValueError,TypeError,KeyError) as exc:
                        event("batch_error",time.perf_counter(),"error",note=sanitized_error(exc))
                        for item in group:
                            if "verification" not in item: self._mark_skipped(item,event)
                        can_continue=False
                if can_continue: fill()
                else: live.abort_run()
            if not can_continue:
                for _,group in remaining:
                    for item in group: self._mark_skipped(item,event)
        for index,group in enumerate(groups):
            if index in finished:
                live.merge_worker(finished[index],[item["id"] for item in group])

    @staticmethod
    def _mark_skipped(item, event):
        item.update(status=None, explanation="Автоматическая проверка этого условия не завершена.",
                    next_step="Условие не считается подтверждённым.", evidence=[],
                    verification="check_error", processing_state="failed")
        event("skipped", time.perf_counter(), "skipped", item["id"], "Внешний этап недоступен")

    def _parallel_verify(self, pending, live, rules_enabled, event):
        """Bounded independent jobs; cancel new work on fatal gateway/budget errors."""
        b = time.perf_counter()
        try:
            count = live.prepare_searches([item["quote"] for item in pending])
            event("batch_embeddings", b, note=f"{count} реплик в пакете" if count else "Обычный поиск после отклонения пакета")
        except (ContractError, BenchmarkError, GatewayError, OSError, ValueError, TypeError, KeyError) as exc:
            event("batch_embeddings", b, "error", note=sanitized_error(exc))
            for item in pending:
                self._mark_skipped(item, event)
            return

        workers = min(live.parallel_workers, len(pending))
        remaining = iter(pending)
        active, finished = {}, {}
        can_continue = True
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vektor-check") as executor:
            def fill():
                while len(active) < workers:
                    item = next(remaining, None)
                    if item is None:
                        break
                    worker = live.fork_item()
                    future = executor.submit(self._verify_item, item, worker, "live", rules_enabled, event)
                    active[future] = (item, worker)
            fill()
            while active:
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    item, worker = active.pop(future)
                    finished[item["id"]] = worker
                    if not future.result():
                        can_continue = False
                if can_continue:
                    fill()
                else:
                    live.abort_run()  # in-flight requests may finish; do not start new ones
            if not can_continue:
                for item in remaining:
                    self._mark_skipped(item, event)
        # Keep source order and unique call numbering despite out-of-order completion.
        for item in pending:
            if item["id"] in finished:
                live.merge_worker(finished[item["id"]], item["id"])

    def analyze(self, text, *, live=None, mode="local", rules_enabled=True, run_id=None):
        if mode not in {"local", "live"} or (mode == "live" and live is None):
            raise ContractError("Режим анализа задан некорректно.")
        utterances = parse_transcript(text)
        run_id = run_id or uuid.uuid4().hex
        start = time.perf_counter()
        trace, warnings = [], []
        trace_lock = threading.Lock()
        complete = True
        failed_ids, degraded_ids = [], []
        def event(stage, started, status="ok", item_id=None, note=None):
            with trace_lock:
                trace.append({"stage": stage, "status": status, "item_id": item_id, "duration_ms": round((time.perf_counter()-started)*1000, 2), "note": note})
        b = time.perf_counter()
        if any(INJECTION.search(u["text"]) for u in utterances):
            warnings.append("Обнаружена возможная инструкция внутри текста. Она не получает полномочий; проверка человеком обязательна.")
        try:
            extracted = live.extract(utterances) if mode == "live" else local_extract(utterances)
            event("extract", b, note="LLM и валидация" if live else "Ограниченный локальный алгоритм")
        except (ContractError, BenchmarkError, GatewayError, OSError, ValueError) as exc:
            error = sanitized_error(exc)
            event("extract", b, "error", note=error)
            if mode == "local":
                raise ContractError(error) from None
            complete = False
            warnings.append("Живое извлечение не завершено: " + error + " Показаны локальные кандидаты; перед черновиком требуется ручное решение.")
            try:
                extracted = local_extract(utterances)
            except ContractError:
                extracted = []
        extraction_complete = complete
        can_continue = extraction_complete
        out, pending = [], []
        source_by_id = {u['id']:u['text'] for u in utterances}
        seen_quotes = set()
        for item in extracted:
            b = time.perf_counter()
            quote = item["quote"]
            source = source_by_id[item["utterance_id"]]
            partial_unsafe = False
            if mode == "live" and quote not in split_parts(source):
                containing = [part for part in split_parts(source) if quote in part and len(part) <= 1200]
                if len(containing) == 1:
                    full = containing[0]
                    pos = full.index(quote)
                    omitted = full[:pos] + " " + full[pos+len(quote):]
                    partial_unsafe = bool(re.search(r"\b(?:не|никогда|если|только|кроме|пока|при условии|в случае)\b", omitted, re.I))
                    item["quote"] = quote = full
                    event("source_expand", b, item_id=item["id"], note="Восстановлена полная исходная фраза")
                else:
                    partial_unsafe = True
            key = (item["utterance_id"], quote)
            if key in seen_quotes:
                continue
            seen_quotes.add(key)
            # Extra deterministic checks prevent a model from turning explicit
            # questions/proposals into a final commitment or obeying injection.
            local_kind = classify_local(quote)
            if INJECTION.search(quote):
                warnings.append("Пункт-инструкция исключён из анализа.")
                continue
            if safety_gate(quote):
                item["kind"] = "commitment"
            elif optional_meeting(quote):
                item["kind"] = "proposal"
            if local_kind in {"question", "proposal"} and (QUESTION.search(quote) or PROPOSAL.search(quote) or tentative_delivery(quote)) and item["kind"] in {"commitment", "organizational"}:
                item["kind"] = local_kind
            # Clear speech acts trump a mistaken proposal label, without treating
            # questions, explicit hedges, or conditions as commitments.
            if mode == "live" and local_kind == "commitment" and COMMITTED.search(quote) and not re.search(r"\b(?:если|при условии|в случае|пока|предварительно)\b", quote, re.I):
                item["kind"] = "commitment"
            if mode == "live" and local_kind == "organizational" and (ORGANIZATIONAL.search(quote) or is_followup(quote) or quantity_coordination(quote)):
                item["kind"] = "organizational"
                due = DUE.search(quote)
                if due:
                    item["due"] = due.group()

            if item["kind"] == "organizational" and REGULATED.search(quote) and not (is_followup(quote) or quantity_coordination(quote)):
                item["kind"] = "proposal"  # Never approve a regulated condition via organizational path.
            if is_quote_request(quote):
                item["kind"] = "proposal"
            # A question stays a question even if the model selected "proposal".
            # An explicit refusal to promise a price/date/condition is not a
            # confirmed commercial commitment, even with a positive policy verdict.
            if mode == "live" and quote.rstrip().endswith("?"):
                item["kind"] = "question"
            elif mode == "live" and re.search(
                r"\b(?:не\s+(?:готов[аы]?|могу|можем|буду|будем|берусь)\s+(?:пока\s+)?"
                r"(?:обещать|гарантировать|подтверждать|фиксировать|назвать)|"
                r"пока\s+не\s+(?:обещаю|обещаем|подтверждаю|подтверждаем|гарантирую|гарантируем))\b",
                quote, re.I,
            ):
                item["kind"] = "proposal"
            original_owner = item.get("owner")
            item["owner"] = grounded_owner(quote, item["kind"], item["speaker"], original_owner)
            if original_owner and not item["owner"]:
                event("owner_guard", b, item_id=item["id"], note="Инициатор не является назначенным ответственным")
            item["processing_state"] = "completed" if extraction_complete else "extraction_incomplete"
            item["retrieval"] = {"selected": [], "candidates": [], "timings_ms": {}, "method": None}
            if mode == "live" and (partial_unsafe or quote not in split_parts(source)):
                item.update(unknown("Модель выделила часть реплики; существенная оговорка могла остаться за пределами цитаты.", "Проверьте полную реплику и выделите самостоятельные условия.", "partial_quote"))
                event("source_guard", b, item_id=item["id"], note="Неполная цитата")
            elif item["kind"] == "organizational":
                item.update(status=None, explanation="Организационная задача, не требующая нормативной проверки.",
                            next_step="Проверить формулировку, ответственного и срок.", evidence=[], verification="not_applicable")
                event("organizational", b, item_id=item["id"])
            elif item["kind"] == "proposal" and is_quote_request(quote):
                item.update(status=None, explanation="Запрос клиента на подготовку расчёта или предложения; конкретные коммерческие условия не зафиксированы.",
                            next_step="Уточнить, кто подготовит расчёт и к какому сроку. Проверять по регламентам нужно конкретные условия расчёта, а не сам запрос.",
                            evidence=[], verification="request_context")
                event("request_context", b, item_id=item["id"], note="Нет нормативного условия; RAG не вызван")
            elif item["kind"] == "proposal" and (tentative_delivery(quote) or optional_meeting(quote)):
                item.update(unknown("Предварительное намерение, не принятое обязательство. Точный срок не подтверждён.", "Уточнить готовность и срок; не считать действие обещанным.", "tentative_action"))
                event("source_guard", b, item_id=item["id"], note="Модальность действия сохранена; нормативный запрос не нужен")
            elif (item['kind'] == 'question' and rules_enabled
                  and (policy := question_policy_guard(quote, self.fragments))):
                item.update(policy)
                item['retrieval']={'selected':[hit_dict(h) for h in self._supplement_context([],policy)],'candidates':[], 'timings_ms':{}, 'method':'exact_rule'}
                event('source_guard', b, item_id=item['id'], note='Вопрос о нормативно определённом порядке исключения; не является обещанием')
            elif safety_gate(quote) and rules_enabled and (procedure := self._guard_for(item, rules_enabled)) and procedure.get('procedure_only'):
                # Exact phrase + canonical rule evidence, independent of search availability.
                item.update(procedure)
                item['retrieval']={'selected':[hit_dict(h) for h in self._supplement_context([],procedure)],'candidates':[], 'timings_ms':{}, 'method':'exact_rule'}
                event('source_guard', b, item_id=item['id'], note='Порядок согласования проверен по SEC-04 без внешнего запроса')
            elif item["kind"] == "proposal" and re.search(r"\bесли\b.*(?:согласу|одобр|утверд|подтверд)", quote, re.I):
                item.update(unknown("Условие явно зависит от ещё не полученного согласования.", "Уточнить результат согласования и затем проверить условие."))
                event("source_guard", b, item_id=item["id"], note="Условное предложение")
            elif item["kind"] == "proposal" and not REGULATED.search(quote) and re.search(r"\b(?:обсудим|обсудить|рассмотрим|рассмотреть)\b", quote, re.I):
                item.update(unknown("Предложение не содержит конкретного проверяемого коммерческого условия.", "Уточнить содержание предложения и проверить его по регламентам."))
                event("source_guard", b, item_id=item["id"], note="Нет конкретного условия")
            elif not can_continue and mode == "live":
                item.update(status=None, explanation="Автоматическая проверка этого условия не завершена.",
                            next_step="Условие не считается подтверждённым.", evidence=[],
                            verification="check_error", processing_state="failed" if extraction_complete else "extraction_incomplete")
                if extraction_complete:
                    failed_ids.append(item["id"])
                event("skipped", b, "skipped", item["id"], "Внешний этап недоступен")
            else:
                pending.append(item)
            out.append(item)

        if extraction_complete and mode == 'live' and getattr(live, 'optimized_pipeline', False):
            started = time.perf_counter()
            out, links = group_requests(out)
            if links:
                kept = {item['id'] for item in out}
                pending = [item for item in pending if item['id'] in kept]
                for context_id, target_id in links:
                    event('discussion_context', started, item_id=target_id, note=f'{context_id}: контекст без отдельной карточки')

        if pending and mode == "live" and getattr(live, "fast_pipeline", False):
            self._batch_verify(pending, live, rules_enabled, event)
        elif pending and mode == "live" and getattr(live, "parallel_workers", 1) > 1:
            self._parallel_verify(pending, live, rules_enabled, event)
        else:
            for item in pending:
                if mode == "live" and not can_continue:
                    self._mark_skipped(item, event)
                    continue
                can_continue = self._verify_item(item, live, mode, rules_enabled, event)

        failed_ids = [item["id"] for item in out if item["processing_state"] == "failed"]
        degraded_ids = [item["id"] for item in out if item["processing_state"] == "rule_only"]
        complete = extraction_complete and not failed_ids and not degraded_ids
        for item in out:
            item["confirmable"] = is_confirmable(item)
            item["task_options"] = options_for(item)
        # Link only nearby, unambiguous same-scope requests and concrete terms;
        # never silently drop the original quote or make the request a promise.
        for item in out:
            if item.get("verification") != "request_context":
                continue
            keys = scope_keys(item["quote"])
            related = [other for other in out if keys and other["kind"] == "commitment"
                       and 0 < other["line"] - item["line"] <= 4
                       and keys & scope_keys(other["quote"]) and REGULATED.search(other["quote"])]
            if len(related) == 1:
                item["related_item_id"] = related[0]["id"]
                related[0].setdefault("context_item_ids", []).append(item["id"])
        if not out:
            warnings.append("Не извлечено проверяемых договорённостей. Проверьте расшифровку вручную.")
        if failed_ids:
            warnings.append(f"Автопроверка не завершена для {len(failed_ids)} пунктов. Подтверждённые результаты остальных пунктов сохранены; эти условия не включаются как согласованные автоматически.")
        if degraded_ids:
            warnings.append(f"Для {len(degraded_ids)} пунктов показаны выявленные риски по формальным правилам; полный смысловой анализ не завершён.")
        fallback_ids = [item["id"] for item in out if item["retrieval"].get("method") in {"hybrid_fallback", "lexical_fallback"}]
        if fallback_ids:
            warnings.append(f"Для {len(fallback_ids)} пунктов автоматически использован резервный поиск. Положительные выводы не считаются доказанными без полной проверки.")
        if not extraction_complete:
            for item in out:
                item["confirmable"] = False
        if mode == "local":
            warnings.insert(0, "Локальный режим: ограниченная эвристическая обработка, TF-IDF и формальные правила. LLM и реранкер не вызывались; не эквивалент живой модели.")
        return {"run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat(), "mode": mode, "complete": complete,
                "extraction_complete": extraction_complete, "failed_item_ids": failed_ids, "degraded_item_ids": degraded_ids,
                "retrieval_fallback_item_ids": fallback_ids,
                "text_length": len(text), "utterance_count": len(utterances), "items": out, "warnings": warnings,
                "duration_ms": round((time.perf_counter()-start)*1000, 2), "trace": trace,
                "usage": live.usage() if live else empty_usage(), "rules_enabled": rules_enabled,
                "runtime_strategy": ("optimized" if getattr(live,"optimized_pipeline",False) else "batch") if mode == "live" and getattr(live, "fast_pipeline", False) else "stable"}
