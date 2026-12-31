"""Input/output contracts. All model text is untrusted data."""
from __future__ import annotations
import json
import re
from dataclasses import asdict

MATCH = "соответствует"
CONFLICT = "противоречит"
APPROVAL = "требует согласования"
UNKNOWN = "недостаточно данных"
STATUSES = frozenset((MATCH, CONFLICT, APPROVAL, UNKNOWN))
KINDS = frozenset(("commitment", "proposal", "question", "organizational"))
MAX_CHARS = 12_000
MAX_UTTERANCES = 180
MAX_ITEMS = 12  # live LLM contract, unchanged
MAX_LOCAL_ITEMS = 30


class ContractError(ValueError):
    pass


def unique_json(raw: str):
    if not isinstance(raw, str) or len(raw) > 100_000:
        raise ContractError("Некорректная длина ответа модели.")
    raw = raw.strip()
    if raw.startswith("```json") and raw.endswith("```"):
        raw = raw[7:-3].strip()
    elif raw.startswith("```") and raw.endswith("```"):
        raw = raw[3:-3].strip()
    def pairs(items):
        out = {}
        for key, val in items:
            if key in out:
                raise ContractError("Повтор поля JSON.")
            out[key] = val
        return out
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ContractError("Недопустимое число.")))
    except (json.JSONDecodeError, TypeError) as exc:
        raise ContractError("Модель вернула невалидный JSON.") from exc


def bounded_string(value, *, maximum=700, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise ContractError("Некорректное текстовое поле.")
    return value.strip() or None


def parse_transcript(text: str) -> list[dict]:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARS:
        raise ContractError(f"Введите расшифровку длиной от 1 до {MAX_CHARS} символов.")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in text):
        raise ContractError("В тексте недопустимые управляющие символы.")
    rows = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        # Prefix is a speaker label rather than a model-provided identity.
        header = re.match(r"^([^:]{1,60}):\s*(.+)$", line)
        speaker, content = (header[1].strip(), header[2].strip()) if header else (None, line)
        rows.append({"id": f"U{len(rows)+1:03}", "line": line_no, "speaker": speaker, "text": content})
    if not rows or len(rows) > MAX_UTTERANCES:
        raise ContractError(f"Допускается до {MAX_UTTERANCES} непустых реплик.")
    return rows


def validate_extraction(raw: str, utterances: list[dict], *, max_items=MAX_ITEMS) -> list[dict]:
    doc = unique_json(raw)
    if not isinstance(doc, dict) or set(doc) != {"items"} or not isinstance(doc["items"], list):
        raise ContractError("Нарушена схема извлечения items.")
    if len(doc["items"]) > max_items:
        raise ContractError("Слишком много пунктов — разделите встречу на части.")
    sources = {u["id"]: u for u in utterances}
    seen = set()
    items = []
    for item in doc["items"]:
        if not isinstance(item, dict) or set(item) != {"utterance_id", "quote", "kind", "owner", "due"}:
            raise ContractError("Нарушена схема пункта извлечения.")
        uid, kind = item["utterance_id"], item["kind"]
        if not isinstance(uid, str) or uid not in sources or not isinstance(kind, str) or kind not in KINDS:
            raise ContractError("Неизвестная реплика или тип.")
        u = sources[uid]
        quote = bounded_string(item["quote"], maximum=1200)
        if quote not in u["text"] or len(quote) < 4:
            raise ContractError("Цитата договорённости не найдена в исходной реплике.")
        if (uid, quote) in seen:
            continue
        seen.add((uid, quote))
        owner = bounded_string(item["owner"], maximum=100, required=False)
        due = bounded_string(item["due"], maximum=100, required=False)
        if owner and owner not in quote and owner != u["speaker"]:
            raise ContractError("Ответственный отсутствует в цитате/имени говорящего.")
        if due and due not in quote:
            raise ContractError("Срок отсутствует в цитате.")
        items.append({"id": f"M{len(items)+1:02}", "utterance_id": uid, "line": u["line"],
                      "speaker": u["speaker"], "quote": quote, "kind": kind, "owner": owner, "due": due})
    return items


def evidence_ref(hit, quote=None, origin="retrieval"):
    # Exact source text supplied for display; no arbitrary URL from a model.
    return {"id": hit.id, "document": hit.document, "title": hit.title,
            "source": hit.source, "quote": quote if quote is not None else hit.text,
            "origin": origin}


def validate_check(raw: str, context: list) -> dict:
    """Runtime validation deliberately has no expected_ids/gold input."""
    result = unique_json(raw)
    if not isinstance(result, dict) or set(result) != {"checks"} or not isinstance(result["checks"], list) or len(result["checks"]) != 1:
        raise ContractError("Ожидался ровно один результат проверки.")
    check = result["checks"][0]
    if not isinstance(check, dict) or set(check) != {"condition", "status", "explanation", "evidence", "next_step"}:
        raise ContractError("Нарушена схема проверки.")
    status = check["status"]
    if not isinstance(status, str) or status not in STATUSES:
        raise ContractError("Неизвестный статус проверки.")
    both = {h.id: h for h in context}
    evidence = check["evidence"]
    if not isinstance(evidence, list) or len(evidence) > 5:
        raise ContractError("Некорректный массив источников.")
    sources = []
    seen = set()
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {"id", "quote"}:
            raise ContractError("Некорректная запись источника.")
        rid = item["id"]
        quote = bounded_string(item["quote"], maximum=2000)
        if not isinstance(rid, str) or rid not in both or len(quote) < 5:
            raise ContractError("Неизвестный идентификатор правила.")
        # Existing CP3 contract normalizes whitespace. Preserve the actual source
        # slice, not the model's spelling; do not accept paraphrases.
        norm_quote = " ".join(quote.split())
        words = norm_quote.split(" ")
        pattern = r"\s+".join(re.escape(word) for word in words)
        match = re.search(pattern, both[rid].text)
        if not match:
            raise ContractError("Цитата отсутствует в найденном фрагменте.")
        if (rid, match.group()) not in seen:
            sources.append(evidence_ref(both[rid], match.group()))
            seen.add((rid, match.group()))
    if status != UNKNOWN and not sources:
        raise ContractError("Утверждение без документального основания заблокировано.")
    bounded_string(check["condition"], maximum=1200)  # condition is never copied into the draft
    return {"status": status, "explanation": bounded_string(check["explanation"], maximum=1200),
            "next_step": bounded_string(check["next_step"], maximum=800), "evidence": sources,
            "verification": "llm_validated"}


def hit_dict(hit):
    return asdict(hit)
