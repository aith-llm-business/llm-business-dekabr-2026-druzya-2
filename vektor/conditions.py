"""Effective manager-reviewed conditions, distinct from immutable meeting quotes."""
import re
from datetime import datetime, timezone
from .extractor import INJECTION, QUESTION, PROPOSAL, REQUEST_CUE, DUE, grounded_owner, quantity_coordination, scope_keys
from .contracts import ContractError


def effective_quote(item):
    return (item.get("amendment") or {}).get("condition", item["quote"])


def dependency_scope(quote):
    """Preserve explicit names of scoped units, rather than only their type."""
    names = re.findall(r'\b(?i:филиал|подразделен|офис|регион|отдел|площадк)\w*\s+(?:«[^»]+»|[A-ZА-ЯЁ][\w-]+|№\s*\d+|\d+)', quote)
    return scope_keys(quote), {n.casefold() for n in names}


def related_candidates(report, item_id, condition):
    """Narrow dependency suggestions, never automatically rewrite another quote."""
    source = next((x for x in report['items'] if x['id']==item_id), None)
    if source is None:
        raise ContractError("Пункт встречи не найден.")
    old = effective_quote(source)
    if not isinstance(condition, str) or len(condition)>1200:
        raise ContractError("Недопустимое уточнение.")
    count = re.compile(r'\b(\d+)\s*(?:пользовател\w*|лицензи\w*)', re.I)
    percent = re.compile(r'\b\d+(?:[.,]\d+)?\s*%')
    old_counts, new_counts = set(count.findall(old)), set(count.findall(condition))
    old_pct, new_pct = set(percent.findall(old)), set(percent.findall(condition))
    count_changed = bool(old_counts and new_counts and old_counts != new_counts)
    discount_changed = bool(re.search(r'скидк', old+' '+condition, re.I) and (count_changed or old_pct != new_pct))
    if not (count_changed or discount_changed):
        return []
    candidates=[]
    for other in report['items']:
        q=effective_quote(other)
        if other['id']==item_id or abs(other['line']-source['line'])>6:
            continue
        # Different named scope or explicit independent count is not a dependency.
        if dependency_scope(q) != dependency_scope(old):
            continue
        counts=set(count.findall(q)); percentages=set(percent.findall(q))
        if counts and not counts & old_counts:
            continue
        stacking=bool(re.search(r'скидк',q,re.I) and re.search(r'суммир|сверху|прибав',q,re.I))
        same_discount=bool(re.search(r'скидк',q,re.I) and percentages & old_pct)
        if (count_changed and (quantity_coordination(q) or bool(counts & old_counts))) or (discount_changed and (stacking or same_discount)):
            candidates.append({'id':other['id'],'quote':q,'reason':'Связано с изменённым количеством лицензий или скидкой; проверьте актуальность.'})
    return candidates


def recheck(pipeline, original, material, excerpt, condition, live=None):
    """Never treat a document as normative evidence or prove its authenticity."""
    if not isinstance(excerpt, str) or not 1 <= len(excerpt) <= 1200 or excerpt not in material['text']:
        raise ContractError("Укажите дословный фрагмент выбранного материала (до 1200 символов).")
    if not isinstance(condition, str) or not 5 <= len(condition.strip()) <= 1200 or INJECTION.search(condition):
        raise ContractError("Укажите корректное уточнённое условие (до 1200 символов).")
    from .pipeline import is_confirmable
    from .task_plan import options_for
    condition = condition.strip()
    base = original.get('amendment', {}).get('original', original)
    # A question/proposal or document cannot silently become an agreement.
    kind = base['kind']
    if QUESTION.search(condition):
        kind = 'question'
    elif PROPOSAL.search(condition) or REQUEST_CUE.search(condition) or re.search(r'\bзапрошен\w*\b',condition,re.I):
        kind = 'proposal'
    elif kind == 'organizational':
        # Changed conditions require a normative check, not organizational bypass.
        kind = 'proposal'
    candidate = {**base, 'quote':condition, 'kind':kind, 'processing_state':'completed',
                 'owner':grounded_owner(condition,kind,base.get('speaker')), 'due':None,
                 'retrieval':{'selected':[], 'candidates':[], 'timings_ms':{}, 'method':'not_started'}}
    due = DUE.search(condition)
    if due:
        candidate['due'] = due.group()
    pipeline._verify_item(candidate, live, 'live' if live else 'local', True, lambda *a,**kw: None)
    result = {**candidate, 'quote':base['quote'], 'amendment':{
        'condition':condition,'material_id':material['id'],'material_title':material['title'],
        'excerpt':excerpt,'original':base,'mode':'live' if live else 'local','created_at':datetime.now(timezone.utc).isoformat()}}
    result['confirmable'] = is_confirmable(result)
    result['task_options'] = options_for(result)
    return result
