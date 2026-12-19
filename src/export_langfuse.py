"""Optional OTLP/HTTP JSON export of the frozen synthetic comparison.

Exports completed benchmark observations, not live inference spans. Durations
and token counts are measured values in metadata/output, never invented span
start/end times. No model or CRM requests are made here.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path

from .compare_retrieval import OBSERVATIONS, comparison_cases, summarize, write_json
from .disputa_api import NoRedirect
from .retriever import DEFAULT_CORPUS, ROOT, load_fragments

HOSTS = {"https://cloud.langfuse.com", "https://us.cloud.langfuse.com",
         "https://jp.cloud.langfuse.com", "https://hipaa.cloud.langfuse.com"}
RECEIPT = ROOT / ".retrieval-cache" / "langfuse_receipt.json"


def attribute(key, value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {"key": key, "value": {"stringValue": value}}


def span(trace_id, span_id, name, attrs, parent=None):
    now = time.time_ns()
    record = {"traceId": trace_id, "spanId": span_id, "name": name, "kind": 1,
              "startTimeUnixNano": str(now), "endTimeUnixNano": str(now),
              "attributes": [attribute(key, value) for key, value in attrs.items()],
              "status": {"code": 1}}
    if parent:
        record["parentSpanId"] = parent
    return record


def build_payload(result: dict) -> dict:
    run = result["observed_at_utc"]
    primary = {method: entry["test"][-1] for method, entry in result["methods"].items()}
    reference = next(iter(primary.values()))["rows"]
    lookup = {method: {row["id"]: row for row in entry["rows"]}
              for method, entry in primary.items()}
    spans = []
    for case in reference:
        trace_id, root_id = secrets.token_hex(16), secrets.token_hex(8)
        name = f"cp2-holdout-{case['id']}"
        common = {"langfuse.trace.name": name, "langfuse.environment": "checkpoint2-synthetic",
            "langfuse.trace.metadata.run": run,
            "langfuse.trace.metadata.case_id": case["id"],
            "langfuse.trace.metadata.category": case["category"],
            "langfuse.trace.metadata.source": "recorded_benchmark"}
        output = {method: {"ids": [h["id"] for h in lookup[method][case["id"]]["retrieved"]],
                           "passed": lookup[method][case["id"]]["passed"]}
                  for method in lookup}
        spans.append(span(trace_id, root_id, name, {**common, "langfuse.observation.type": "span",
            "langfuse.observation.input": {"query": case["query"], "expected_ids": case["expected_ids"]},
            "langfuse.observation.output": output}))
        for method in lookup:
            row = lookup[method][case["id"]]
            spans.append(span(trace_id, secrets.token_hex(8), method,
                {**common, "langfuse.observation.type": "retriever",
                 "langfuse.observation.metadata.method": method,
                 "langfuse.observation.metadata.measured_latency_ms": row["latency_ms"],
                 "langfuse.observation.output": {k: row[k] for k in (
                    "retrieved", "missing_ids", "extra_ids", "hit", "recall", "precision",
                    "passed", "latency_ms")}}, parent=root_id))
    # Token usage is aggregated, since the concurrent request ledger is not
    # mapped to exact cases. Do not invent per-case token counts or billed costs.
    usage = {}
    for call in result["usage"]["calls"]:
        model = call["model"]
        totals = usage.setdefault(model, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
        totals["calls"] += 1
        totals["input_tokens"] += call["input_tokens"] or 0
        totals["output_tokens"] += call["output_tokens"] or 0
    summary = {method: {k: primary[method][k] for k in (
        "hit_rate", "recall", "precision", "complete_evidence", "no_context_accuracy",
        "overall_pass_rate", "mean_latency_ms")} for method in primary}
    spans.append(span(secrets.token_hex(16), secrets.token_hex(8), "cp2-comparison-summary",
        {"langfuse.trace.name": "cp2-comparison-summary", "langfuse.environment": "checkpoint2-synthetic",
         "langfuse.trace.metadata.run": run, "langfuse.observation.type": "span",
         "langfuse.observation.output": {"metrics": summary, "usage": usage,
           "selected_on_dev": result["selected_method"],
           "estimated_usd_not_billed": result["usage"]["estimated_usd"]}}))
    return {"resourceSpans": [{"resource": {"attributes": [attribute("service.name", "checkpoint2-retrieval")]},
             "scopeSpans": [{"scope": {"name": "checkpoint2-recorded-evaluation"}, "spans": spans}]}]}


def settings():
    values = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in {"LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"}:
                values[key.strip()] = value.strip().strip('"').strip("'")
    host = (os.environ.get("LANGFUSE_BASE_URL") or values.get("LANGFUSE_BASE_URL", "")).rstrip("/")
    public = os.environ.get("LANGFUSE_PUBLIC_KEY") or values.get("LANGFUSE_PUBLIC_KEY", "")
    secret = os.environ.get("LANGFUSE_SECRET_KEY") or values.get("LANGFUSE_SECRET_KEY", "")
    if host not in HOSTS or not public.startswith("pk-lf-") or not secret.startswith("sk-lf-"):
        raise ValueError("Check official Langfuse cloud URL and project credentials in .env.")
    return host, public, secret


def export(payload: dict):
    host, public, secret = settings()
    auth = base64.b64encode(f"{public}:{secret}".encode()).decode("ascii")
    request = urllib.request.Request(host + "/api/public/otel/v1/traces",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Authorization": "Basic " + auth, "Content-Type": "application/json",
                 "x-langfuse-ingestion-version": "4"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
            status = response.status
            body = response.read()
        result = json.loads(body) if body else {}
        rejected = int(result.get("partialSuccess", {}).get("rejectedSpans", 0))
        if rejected:
            raise RuntimeError(f"Langfuse rejected {rejected} spans; no automatic retry.")
        return status
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Langfuse returned HTTP {error.code}; no automatic retry.") from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RuntimeError("Langfuse connection or response failed; no automatic retry.") from None


def main():
    parser = argparse.ArgumentParser(description="Export synthetic holdout benchmark to Langfuse.")
    parser.add_argument("--send", action="store_true", help="Explicit consent to send synthetic metrics.")
    args = parser.parse_args()
    fragments = load_fragments(DEFAULT_CORPUS)
    observed = json.loads(OBSERVATIONS.read_text(encoding="utf-8"))
    result = summarize(observed, fragments, comparison_cases(fragments))
    payload = build_payload(result)
    count = len(payload["resourceSpans"][0]["scopeSpans"][0]["spans"])
    if not args.send:
        print(f"Prepared {count} spans; no network request sent.")
        return
    if RECEIPT.exists():
        receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
        if receipt["run"] == result["observed_at_utc"]:
            raise RuntimeError("This benchmark was already exported or attempted; inspect the receipt first.")
    # Save pending receipt before sending, preventing duplicate submissions if
    # transport fails after the remote service has accepted the request.
    receipt = {"run": result["observed_at_utc"], "span_count": count, "status": "pending"}
    write_json(RECEIPT, receipt)
    status = export(payload)
    receipt.update(status="accepted", http_status=status)
    write_json(RECEIPT, receipt)
    print(f"Langfuse accepted {count} synthetic observations (HTTP {status}).")


if __name__ == "__main__":
    main()
