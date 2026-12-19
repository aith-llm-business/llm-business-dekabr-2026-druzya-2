"""Small OpenAI-compatible client, restricted to the course gateway."""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .retriever import ROOT

BASE_URL = "https://disputa.ru/api/llm/v1"
EMBEDDING_MODEL = "text-embedding-3-small"
RERANK_MODEL = "claude-haiku-5-5"
RERANK_MAX_OUTPUT = 1536
MAX_ESTIMATED_USD = 0.30
# Deliberately conservative estimates, NOT the provider's actual tariffs.
# The dashboard is the authoritative source of charged usage.
ESTIMATE_RATES = {"embedding_input": 0.20, "chat_input": 1.00, "chat_output": 5.00}


class GatewayError(RuntimeError):
    """Sanitized service failure; never dump headers, keys or raw request bodies."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GatewayError("Unexpected gateway redirect; stopped for safety.")


def read_settings(path: Path = ROOT / ".env") -> dict[str, str]:
    settings = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            if sep and not name.lstrip().startswith("#"):
                settings[name.strip()] = value.strip().strip('"').strip("'")
    relevant = ("OPENAI_API_KEY", "DISPUTA_API_KEY", "OPENAI_BASE_URL",
                "OPENAI_MODEL", "EMBEDDING_MODEL")
    return {name: os.environ.get(name) or settings.get(name, "") for name in relevant}


def rates_cost(kind: str, input_tokens: int, output_tokens: int = 0) -> float:
    return (input_tokens * ESTIMATE_RATES[kind + "_input"]
            + output_tokens * ESTIMATE_RATES.get(kind + "_output", 0)) / 1_000_000


@dataclass
class Budget:
    limit: float = MAX_ESTIMATED_USD
    used: float = 0.0
    calls: list[dict] = field(default_factory=list)
    _lock: object = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self):
        if not math.isfinite(self.limit) or not 0 < self.limit <= 0.50:
            raise ValueError("Estimated budget must be positive and at most USD 0.50")

    def reserve(self, kind: str, model: str, input_bytes: int, max_output: int) -> dict:
        # UTF-8 byte length plus per-request framing is a conservative token proxy.
        reservation = rates_cost(kind, input_bytes + 128, max_output)
        with self._lock:
            if self.used + reservation > self.limit:
                raise GatewayError("Estimated experiment budget reached; no request sent.")
            self.used += reservation
            record = {"kind": kind, "model": model, "reserved_estimated_usd": reservation,
                      "input_tokens": None, "output_tokens": None,
                      "estimated_usd": reservation, "status": "reserved"}
            self.calls.append(record)
            return record

    def settle(self, record: dict, usage: dict, elapsed_ms: float):
        with self._lock:
            record["latency_ms"] = round(elapsed_ms, 3)
            prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
            output = usage.get("completion_tokens", usage.get("output_tokens", 0))
            if (type(prompt) is int and prompt >= 0 and type(output) is int and output >= 0):
                estimated = rates_cost(record["kind"], prompt, output)
                self.used += estimated - record["estimated_usd"]
                record.update(input_tokens=prompt, output_tokens=output, estimated_usd=estimated)
            record["status"] = "ok"

    def summary(self) -> dict:
        with self._lock:
            return {"estimated_limit_usd": self.limit, "estimated_usd": round(self.used, 8),
                    "rates_usd_per_million_tokens_not_actual_tariffs": ESTIMATE_RATES,
                    "request_count": len(self.calls), "calls": [dict(row) for row in self.calls]}


class DisputaClient:
    def __init__(self, budget: Budget, settings: dict | None = None):
        settings = read_settings() if settings is None else settings
        key = settings.get("OPENAI_API_KEY") or settings.get("DISPUTA_API_KEY")
        if not key or not key.startswith("sk-disputa-"):
            raise GatewayError("Set the course OPENAI_API_KEY in the ignored .env file.")
        if (settings.get("OPENAI_BASE_URL") or BASE_URL).rstrip("/") != BASE_URL:
            raise GatewayError("OPENAI_BASE_URL must be the course Disputa gateway.")
        if (settings.get("EMBEDDING_MODEL") or EMBEDDING_MODEL) != EMBEDDING_MODEL:
            raise GatewayError("EMBEDDING_MODEL differs from the frozen experiment model.")
        if (settings.get("OPENAI_MODEL") or RERANK_MODEL) != RERANK_MODEL:
            raise GatewayError("OPENAI_MODEL differs from the frozen experiment model.")
        self._key = key
        self.budget = budget

    def _post(self, endpoint: str, payload: dict, kind: str) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        record = self.budget.reserve(kind, payload["model"], len(data), payload.get("max_tokens", 0))
        request = urllib.request.Request(BASE_URL + endpoint, data=data, method="POST",
            headers={"Authorization": "Bearer " + self._key, "Content-Type": "application/json"})
        begin = time.perf_counter()
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            record["status"] = "http_error"
            record["http_status"] = error.code
            # Report only recognized parameter names, not the raw response or any secrets.
            hint = ""
            try:
                details = json.load(error)
                message = str(details.get("error", details)).lower()
                for parameter in ("temperature", "max_tokens", "max_completion_tokens", "system", "model"):
                    if parameter in message:
                        hint = f" Parameter mentioned: {parameter}."
                        break
            except (ValueError, TypeError, OSError):
                pass
            raise GatewayError(f"Disputa returned HTTP {error.code}.{hint} No automatic retry.") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            record["status"] = "connection_or_response_error"
            raise GatewayError("Disputa connection or response failed; no automatic retry.") from None
        if not isinstance(result, dict):
            raise GatewayError("Invalid gateway response.")
        self.budget.settle(record, result.get("usage") or {}, (time.perf_counter()-begin)*1000)
        return result

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts or any(not text.strip() for text in texts):
            raise ValueError("Embedding inputs must be nonempty.")
        data = self._post("/embeddings", {"model": EMBEDDING_MODEL, "input": texts}, "embedding")
        items = data.get("data")
        if not isinstance(items, list) or len(items) != len(texts):
            raise GatewayError("Unexpected number of embedding vectors.")
        try:
            ordered = sorted(items, key=lambda x: x["index"])
            if [x["index"] for x in ordered] != list(range(len(texts))):
                raise ValueError
            vectors = [x["embedding"] for x in ordered]
            dimension = len(vectors[0])
            if not dimension or any(len(v) != dimension for v in vectors):
                raise ValueError
            if any(not isinstance(x, (float, int)) or not math.isfinite(x)
                   for vector in vectors for x in vector):
                raise ValueError
        except (KeyError, TypeError, ValueError, IndexError):
            raise GatewayError("Invalid embedding vectors.") from None
        return vectors

    def chat(self, system: str, user: str) -> str:
        data = self._post("/chat/completions", {
            "model": RERANK_MODEL, "max_tokens": RERANK_MAX_OUTPUT,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }, "chat")
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
            if choice.get("finish_reason") == "length" or not isinstance(text, str) or not text:
                raise ValueError
            return text
        except (IndexError, TypeError, ValueError, KeyError):
            raise GatewayError("Reranking response incomplete or invalid.") from None
