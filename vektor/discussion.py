"""Conservative contextual grouping before RAG, not semantic deletion.

Only non-specific requests with a uniquely identifiable later concrete answer
are folded into the answer's context. All source quotes remain in the report.
Numeric conditions, open questions, negative/conditional decisions and tasks
are never folded. The source transcript remains authoritative.
"""
from __future__ import annotations

import re
from .extractor import DUE, INJECTION, QUESTION, participant_side, scope_keys


def _topic_request(quote):
    text = quote.casefold().replace('ё', 'е').strip().rstrip('.!')
    if (QUESTION.search(quote) or DUE.search(quote) or INJECTION.search(quote)
            or scope_keys(quote) or re.search(r'\d|%|\b(?:если|не|только|кроме|дополнительн\w*|отдельн\w*|очно|бесплатн\w*)\b', text)):
        return None
    if re.fullmatch(r'(?:и\s+)?(?:мы\s+)?(?:просим|попросили бы|хотели бы|нам нужно)\s+обучени[ея](?:\s+для\s+(?:новых\s+)?(?:сотрудников|пользователей))?', text):
        return 'training'
    if re.fullmatch(r'(?:еще\s+)?(?:хотели бы|просим|нужна|бухгалтерия просила|финансовый отдел просил)\s+отсрочк[ау](?:\s+платежа)?(?:,\s+(?:у нас\s+)?(?:бухгалтерия|казначейство|финансовый отдел)\s+согласу\w+\s+платеж\w*\s+пакетами)?', text):
        return 'deferral'
    return None


def _topic_answer(item, topic):
    text = item['quote'].casefold().replace('ё', 'е')
    if (item['kind'] != 'commitment' or participant_side(item.get('speaker')) != 'manager'
            or item.get('processing_state') != 'completed' or item.get('verification') == 'partial_quote'
            or QUESTION.search(text) or INJECTION.search(text) or scope_keys(text)
            or re.search(r'\b(?:если|не|кроме|вместо|пока|предварительно|возможно)\b', text)):
        return False
    if topic == 'training':
        return bool(re.search(r'\b(?:включим|проведем|предоставим|организуем)\b', text)
                    and re.search(r'обучени|обучающ\w+\s+сесси', text)
                    and not re.search(r'скидк|отсрочк|коннектор|пилот|включим дополнительн', text))
    return bool(re.search(r'\b(?:предусмотрим|предоставим|дадим|согласовали)\b', text)
                and re.search(r'отсрочк\w*', text) and re.search(r'\d+\s+(?:календарн\w+\s+)?(?:дн\w*|сут\w*)', text)
                and not re.search(r'скидк|обучени|коннектор|пилот', text))


def group_requests(items):
    """Return (kept, links). No hidden task/decision for folded context.

    Preserve IDs, exact source coordinates, and order. If there is not exactly
    one nearby candidate, keep the request for manual verification as before.
    """
    folded = set()
    links = []
    for item in items:
        if (item.get('kind') != 'proposal' or item.get('owner') or item.get('due')
                or item.get('processing_state') != 'completed' or item.get('verification') == 'partial_quote'
                or participant_side(item.get('speaker')) == 'manager'):
            continue
        topic = _topic_request(item['quote'])
        if not topic:
            continue
        answers = [other for other in items if 0 < other['line'] - item['line'] <= 4 and _topic_answer(other, topic)]
        if len(answers) != 1:
            continue
        target = answers[0]
        target.setdefault('discussion_context', []).append({key: item.get(key) for key in ('id', 'utterance_id', 'line', 'speaker', 'quote', 'kind')})
        folded.add(item['id'])
        links.append((item['id'], target['id']))
    return [item for item in items if item['id'] not in folded], links
