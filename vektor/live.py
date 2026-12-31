"""Live adapter over the actual checkpoint-3 client and checkpoint-2 RAG."""
from __future__ import annotations
import copy
import json
import os
import math
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from src.advanced_retriever import (AdvancedRetriever, select_hits, RERANK_PROMPT,
                                    reranker_input, parse_grades, CANDIDATE_K, fragment_text)
from src.checkpoint3 import Client, Budget, BenchmarkError, RateLimitError, CONFIG, TOP_K, THRESHOLD
from src.disputa_api import GatewayError
from src.disputa_api import BASE_URL, EMBEDDING_MODEL, RERANK_MODEL, read_settings
from src.retriever import ROOT, ContextRetriever, SearchHit
from .contracts import ContractError
from .runtime_extract import (EXTRACT_SYSTEM, REPAIR_EXTRACT, COMPACT_EXTRACT_SYSTEM,
                              COMPACT_REPAIR_EXTRACT, source_segments, validate_selection)
from .runtime_check import CHECK_SYSTEM, REPAIR_CHECK, validate_single_check
from .index_cache import load_index, save_index

MODEL = "google/gemma-4-26b-a4b-it"
FALLBACK_MODEL = "gpt-6-luna"  # independently evaluated at checkpoint 3; same gateway
MAX_CALLS = 52
DEFAULT_RUN_RESERVE = 0.45
DEFAULT_PROCESS_RESERVE = 1.50
PRICE_CONFIG = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
RATES = PRICE_CONFIG["rates_per_million"]

TRANSIENT_ERRORS = {"http_408", "http_500", "http_502", "http_503", "http_504",
                    "connection_or_response_error", "invalid_response"}


def is_generation_error(exc):
    return isinstance(exc, ContractError) or (isinstance(exc, BenchmarkError) and
                                              str(exc) == "incomplete_generation")


def is_retrieval_error(exc):
    # Auth, quota, budget and cancellation are not retrieval failures to bypass.
    return isinstance(exc, (GatewayError, ValueError)) or (isinstance(exc, BenchmarkError) and
        str(exc) in TRANSIENT_ERRORS | {"incomplete_generation", "invalid_embeddings"})


class RuntimeClient(Client):
    """Product-only retry policy; the frozen experimental client stays unchanged.

    Retry a short transient transport error once. Do not retry a long timeout or
    a rate-limited request. Rate limits block the shared runtime until Retry-After
    (at least 60 s), rather than permanently stopping it or resetting quotas.
    """
    def post(self, stage, endpoint, payload):
        for attempt in (1, 2):
            try:
                return self._post_once(stage, endpoint, payload, attempt)
            except RateLimitError as exc:
                self.budget.block_rate(max(60.0, exc.retry_after or 0.0))
                raise
            except BenchmarkError as exc:
                duration = self.calls[-1].get("duration_s", 90) if self.calls else 90
                if attempt == 2 or str(exc) not in TRANSIENT_ERRORS or duration > 12:
                    raise
                self.budget.cooldown(1.0)


class MemoryJournal:
    def append(self, name, row):
        pass  # Client.calls is retained; a safe metadata-only trace is written by the app.


class CachedQueryClient:
    """Serve precomputed embeddings to the unmodified checkpoint retriever."""
    def __init__(self, client, vectors):
        self.client, self.vectors = client, vectors

    def embed(self, texts):
        if all(text in self.vectors for text in texts):
            return [self.vectors[text] for text in texts]
        return self.client.embed(texts)

    def chat(self, system, user):
        return self.client.chat(system, user)


class RunBudget:
    """CP3-compatible budget; shared process reserve + per-run caps."""
    def __init__(self, shared, limit=DEFAULT_RUN_RESERVE, max_calls=MAX_CALLS):
        self.shared, self.limit, self.max_calls = shared, limit, max_calls
        self.stopped = shared.stopped
        self.cancelled = threading.Event()
        self.retry_429 = 0
        self.reserved = 0.0
        self.count = 0
        self.lock = threading.Lock()

    def wait_for_slot(self):
        # Prevent needless waiting when the call limit is reached.
        if self.cancelled.is_set():
            raise BenchmarkError("run_cancelled")
        if self.count >= self.max_calls:
            raise BenchmarkError("run_call_limit")
        if self.rate_blocked():
            raise BenchmarkError("rate_cooldown")
        waited = self.shared.wait_for_slot()
        if self.cancelled.is_set():
            raise BenchmarkError("run_cancelled")
        if self.rate_blocked():
            raise BenchmarkError("rate_cooldown")
        return waited

    def rate_blocked(self):
        with self.shared.lock:
            return time.perf_counter() < getattr(self.shared, "rate_blocked_until", 0.0)

    def block_rate(self, seconds):
        with self.shared.lock:
            self.shared.rate_blocked_until = max(getattr(self.shared, "rate_blocked_until", 0.0),
                                                 time.perf_counter() + seconds)

    def reserve(self, payload):
        estimate = (len(payload) + 256 + 5 * json.loads(payload).get("max_tokens", 0)) / 1e6
        with self.lock:
            if self.cancelled.is_set() or self.stopped.is_set():
                raise BenchmarkError("run_cancelled" if self.cancelled.is_set() else "experiment_stopped")
            if self.rate_blocked():
                raise BenchmarkError("rate_cooldown")
            if self.count >= self.max_calls or self.reserved + estimate > self.limit:
                raise BenchmarkError("run_budget_exhausted")
            authorized = self.shared.reserve(payload)
            self.reserved += authorized
            self.count += 1
            return authorized

    def cooldown(self, seconds):
        self.shared.cooldown(seconds)


class DurableBudget(Budget):
    """Keep the existing process cap and additionally reserve against a daily SQLite cap."""
    def __init__(self, storage, limit, **kw):
        super().__init__(limit, **kw)
        self.storage = storage

    def reserve(self, payload):
        estimate = super().reserve(payload)
        try:
            allowed = self.storage.reserve_daily(estimate, self.limit)
        except Exception:
            self.stopped.set()
            raise BenchmarkError("budget_storage_unavailable") from None
        if not allowed:
            self.stopped.set()
            raise BenchmarkError("estimated_budget_exhausted")
        return estimate


class UncappedRuntimeBudget(Budget):
    """Local application: account for reservations without a cumulative cap.

    Keep checkpoint-3 pacing/circuit-breaker behavior and per-run RunBudget.
    No daily SQLite reservation is made or reset.
    """
    def __init__(self, **kw):
        super().__init__(DEFAULT_PROCESS_RESERVE, **kw)
        self.limit = None

    def reserve(self, payload):
        estimate = (len(payload) + 256 + 5 * json.loads(payload).get("max_tokens", 0)) / 1e6
        with self.lock:
            if self.stopped.is_set():
                raise BenchmarkError("experiment_stopped")
            self.reserved += estimate
        return estimate


def read_limit(name, default, maximum=5.0):
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or not 0 < value <= maximum:
        raise ValueError(f"Некорректный лимит {name}.")
    return value


def live_settings():
    path = Path(os.getenv("MVP_ENV_FILE", str(ROOT / ".env")))
    settings = read_settings(path)
    key = settings.get("OPENAI_API_KEY") or settings.get("DISPUTA_API_KEY")
    if not key or not key.startswith("sk-disputa-"):
        raise BenchmarkError("live_not_configured")
    if (settings.get("OPENAI_BASE_URL") or BASE_URL).rstrip("/") != BASE_URL:
        raise BenchmarkError("unexpected_gateway")
    return key


class LiveFactory:
    def __init__(self, fragments, *, generator=MODEL, storage=None, limit_process=True, parallel_workers=1, fast_pipeline=False,
                 optimized_pipeline=False, index_cache_path=None):
        if generator not in PRICE_CONFIG["models"]:
            raise ValueError("Generator not in evaluated course configuration.")
        self.generator = generator
        self.fallback_generator = FALLBACK_MODEL if generator != FALLBACK_MODEL else MODEL
        self.fragments = fragments
        self.lexical = ContextRetriever(fragments)
        if type(parallel_workers) is not int or not 1 <= parallel_workers <= 3:
            raise ValueError("Expected 1 to 3 verification workers.")
        self.parallel_workers = parallel_workers
        self.optimized_pipeline = bool(optimized_pipeline)
        self.fast_pipeline = bool(fast_pipeline or self.optimized_pipeline)
        self.batch_size = 4 if self.optimized_pipeline else 3
        self.index_cache_path = Path(index_cache_path) if self.optimized_pipeline and index_cache_path is not None else None
        if limit_process:
            limit = read_limit("MVP_PROCESS_RESERVE_USD", DEFAULT_PROCESS_RESERVE)
            self.shared = (DurableBudget(storage, limit, min_call_interval=2.0, retry_429=0) if storage is not None else Budget(limit, min_call_interval=2.0, retry_429=0))
        else:
            self.shared = UncappedRuntimeBudget(min_call_interval=2.0, retry_429=0)
        self.cached_retriever = None
        self.lock = threading.Lock()

    def configured(self):
        try:
            live_settings()
            return True
        except (BenchmarkError, OSError):
            return False

    def create(self, run_id=None, *, assistant=False):
        key = live_settings()
        limit = read_limit("MVP_RUN_RESERVE_USD", DEFAULT_RUN_RESERVE)
        reserved = RunBudget(self.shared, min(limit,0.12) if assistant else limit, max_calls=5 if assistant else MAX_CALLS)
        client = RuntimeClient(key, RATES, reserved, MemoryJournal(), run_id or uuid.uuid4().hex, "meeting", self.generator)
        return LiveBackend(self, client, reserved)


class LiveBackend:
    def __init__(self, factory, client, budget):
        self.factory, self.client, self.budget = factory, client, budget
        self.query_vectors = {}
        self.lexical_only_reason = None
        self.last_search = None
        self.parallel_workers = getattr(factory, "parallel_workers", 1)
        self.fast_pipeline = getattr(factory, "fast_pipeline", False)
        self.optimized_pipeline = getattr(factory, "optimized_pipeline", False)
        self.batch_size = getattr(factory,"batch_size",3)
        self.index_source = None

    def extract(self, utterances):
        segments = source_segments(utterances)
        if self.optimized_pipeline:
            payload = json.dumps({"segments": segments}, ensure_ascii=False, separators=(",", ":"))
            return self._validated_chat("meeting_extraction", COMPACT_EXTRACT_SYSTEM, payload, 2048,
                                        lambda raw: validate_selection(raw, segments, utterances,compact=True,fragments=self.factory.fragments),
                                        COMPACT_REPAIR_EXTRACT)
        payload = json.dumps({"segments": segments}, ensure_ascii=False)
        return self._validated_chat("meeting_extraction", EXTRACT_SYSTEM, payload, 2048,
                                    lambda raw: validate_selection(raw, segments, utterances),
                                    REPAIR_EXTRACT)

    def email_plan(self, context):
        from .email_plan import EMAIL_SYSTEM, validate_email_plan
        payload = json.dumps(context, ensure_ascii=False)
        # A single, separately budgeted call; invalid output falls back to template, no retries.
        return validate_email_plan(self.client._chat("email_composition", self.factory.generator, EMAIL_SYSTEM, payload, 1200), context)

    def assistant(self, system, payload):
        # No autonomous tool use; assistant.ask can request one bounded repair.
        return self.client._chat("assistant_answer", self.factory.generator, system, payload, 2000)

    def repair_assistant(self, system, payload):
        return self.client._chat("assistant_answer_retry", self.factory.generator, system, payload, 3024)

    def fallback_assistant(self, system, payload):
        return self.client._chat("assistant_answer_fallback", self.factory.fallback_generator, system, payload, 3024)
    
    def _validated_chat(self, stage, system, payload, max_tokens, validator, correction):
        try:
            return validator(self.client._chat(stage, self.factory.generator, system, payload, max_tokens))
        except (ContractError, BenchmarkError) as exc:
            if not is_generation_error(exc):
                raise
            repaired = system + "\n" + correction
            try:
                return validator(self.client._chat(stage + "_retry", self.factory.generator,
                                                  repaired, payload, max_tokens + 1024))
            except (ContractError, BenchmarkError) as retry_error:
                backup = getattr(self.factory, "fallback_generator", None)
                if not backup or not is_generation_error(retry_error):
                    raise
                return validator(self.client._chat(stage + "_fallback", backup,
                                                  repaired, payload, max_tokens + 1024))

    def _retriever(self):
        with self.factory.lock:
            if self.factory.cached_retriever is None:
                # The index is one-time setup in memory; include its cost in the first run.
                original_case=self.client.case_id
                self.client.case_id = None
                try:
                    if self.optimized_pipeline and getattr(self.factory,"index_cache_path",None) is not None:
                        corpus=[fragment_text(f) for f in self.factory.fragments]
                        vectors=load_index(self.factory.index_cache_path,self.factory.fragments)
                        self.index_source="disk" if vectors is not None else "remote"
                        if vectors is None:
                            vectors=self.client.embed(corpus)
                        self.factory.cached_retriever=AdvancedRetriever(self.factory.fragments,
                            CachedQueryClient(self.client,dict(zip(corpus,vectors))))
                        if self.index_source=="remote":
                            save_index(self.factory.index_cache_path,self.factory.fragments,vectors)
                    else:
                        self.factory.cached_retriever = AdvancedRetriever(self.factory.fragments, self.client)
                        self.index_source="remote"
                finally:
                    self.client.case_id = original_case
                # Keep only vector/index state; release the first run's credential-bearing client.
                self.factory.cached_retriever.client = None
            elif self.index_source is None:
                self.index_source="memory"
            retriever = copy.copy(self.factory.cached_retriever)
        retriever.client = self.client
        return retriever

    def prepare_searches(self, quotes):
        """One independently indexed embedding per query, in a single API request."""
        unique = list(dict.fromkeys(quotes))
        if not unique:
            return 0
        try:
            self._retriever()  # ensure the shared corpus index exists before workers
        except (BenchmarkError, GatewayError, ValueError) as exc:
            if not is_retrieval_error(exc):
                raise
            self.lexical_only_reason = "embedding_index_error"
            return 0
        try:
            vectors = self.client.embed(unique)
        except BenchmarkError as exc:
            # The endpoint already supports batches for corpus embeddings. If
            # a batch-specific contract is rejected, use the ordinary path.
            if str(exc) in {"invalid_embeddings", "http_400", "http_413", "http_422"}:
                return 0
            if is_retrieval_error(exc):
                self.lexical_only_reason = "embedding_batch_error"
                return 0
            raise
        self.query_vectors = dict(zip(unique, vectors))
        return len(unique)

    def fork_item(self):
        """A separate client journal per worker, one thread-safe run budget."""
        client = RuntimeClient(self.client.key, RATES, self.budget, MemoryJournal(),
                        self.client.run_id, self.client.case_id, self.factory.generator)
        worker = LiveBackend(self.factory, client, self.budget)
        worker.query_vectors = self.query_vectors
        worker.lexical_only_reason = self.lexical_only_reason
        worker.index_source = self.index_source
        worker.parallel_workers = 1
        return worker

    def merge_worker(self, worker, item_id):
        # Preserve unique call numbers and source association. Worker logs are
        # collected in source order, not interpreted as sequential wall time.
        for row in worker.client.calls:
            attribution = {"item_id": item_id} if isinstance(item_id,str) else {"item_ids": list(item_id)}
            self.client.calls.append({**attribution, **row, "call_number": len(self.client.calls) + 1})

    def search_batch(self, queries):
        from .runtime_batch import search_batch
        return search_batch(self,queries)

    def check_batch(self, items):
        from .runtime_batch import check_batch
        return check_batch(self,items)

    def abort_run(self):
        self.budget.cancelled.set()

    def _lexical_fallback(self, quote, reason):
        start = time.perf_counter()
        index = getattr(self.factory, "lexical", None) or ContextRetriever(self.factory.fragments)
        hits = index.search(quote, top_k=CANDIDATE_K, min_score=0.10)
        self.last_search = {"method": "lexical_fallback", "reason": reason}
        return hits[:TOP_K], hits, {"lexical": (time.perf_counter()-start)*1000}

    def search(self, quote):
        """Identical successful CP2/3 ranking; gracefully degrade only on failure.

        Do not compare hybrid scores to the calibrated reranker-grade threshold.
        A fallback returns candidates, not evidence of relevance or compliance.
        """
        self.last_search = {"method": "hybrid_rerank", "reason": None}
        if self.lexical_only_reason:
            return self._lexical_fallback(quote, self.lexical_only_reason)
        try:
            retriever = self._retriever()
            if quote in self.query_vectors:
                retriever.client = CachedQueryClient(self.client, self.query_vectors)
            rankings, timings = retriever.all_rankings(quote, rerank=False)
        except (BenchmarkError, GatewayError, ValueError) as exc:
            if not is_retrieval_error(exc):
                raise
            return self._lexical_fallback(quote, "embedding_search_error")
        candidates = rankings["hybrid"][:CANDIDATE_K]
        if not candidates:
            return [], [], timings
        start = time.perf_counter()
        try:
            grades = parse_grades(self.client.chat(RERANK_PROMPT, reranker_input(quote, candidates)),
                                  {h.id for h in candidates})
            reranked = [SearchHit(**{**asdict(h), "score": grades[h.id]/3})
                        for h in sorted(candidates, key=lambda h: (-grades[h.id], -h.score, h.id))]
            selected = select_hits(reranked, TOP_K, THRESHOLD)
        except (BenchmarkError, GatewayError, ValueError) as exc:
            if not is_retrieval_error(exc):
                raise
            # An optional reranker cannot discard already retrieved sources.
            self.last_search = {"method": "hybrid_fallback", "reason": "reranker_error"}
            selected = [h for h in candidates if h.score > 0][:TOP_K]
        timings["rerank"] = timings["hybrid"] + (time.perf_counter()-start)*1000
        return selected, candidates, timings

    def check(self, quote, context):
        if not context:
            from .contracts import UNKNOWN
            return {"status": UNKNOWN, "explanation": "Поиск не нашёл достаточного основания.",
                    "next_step": "Запросить уточнение или применимый регламент.", "evidence": [], "verification": "empty_context"}
        payload = json.dumps({"query": quote, "fragments": [{"id": h.id, "title": h.title, "text": h.text} for h in context]}, ensure_ascii=False)
        return self._validated_chat("compliance_generation", CHECK_SYSTEM, payload, 2048,
                                    lambda raw: validate_single_check(raw, quote, context),
                                    REPAIR_CHECK)

    def usage(self):
        calls = [dict(c) for c in self.client.calls]
        known_costs = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
        observed = [c for c in calls if c.get("cost_source") == "usage.cost"]
        complete = len(known_costs) == len(calls)
        def total(k):
            return sum(c[k] for c in calls) if all(c.get(k) is not None for c in calls) else None
        return {"model": self.factory.generator, "embedding_model": EMBEDDING_MODEL, "rerank_model": RERANK_MODEL,
                "calls": calls, "call_count": len(calls), "known_cost_usd": round(sum(known_costs), 9),
                "cost_usd": round(sum(known_costs), 9) if complete else None, "missing_cost_calls": len(calls)-len(known_costs),
                "reported_cost_calls": len(observed), "estimated_cost_calls": len(known_costs)-len(observed),
                "input_tokens": total("input_tokens"), "output_tokens": total("output_tokens"),
                "reserved_usd": round(self.budget.reserved, 8), "run_limit_usd": self.budget.limit,
                "process_reserved_usd": round(self.factory.shared.reserved, 8), "process_limit_usd": self.factory.shared.limit,
                "price_as_of": PRICE_CONFIG["as_of"], "index_source":self.index_source}
