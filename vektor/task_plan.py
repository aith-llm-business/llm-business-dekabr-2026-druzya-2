"""Derive CRM action items from grounded findings and saved human decisions.

No extra LLM call and no independent execution of model-generated text.
"""
from __future__ import annotations

import re
from datetime import date
from .contracts import APPROVAL, CONFLICT, UNKNOWN, ContractError
from .extractor import INJECTION, QUESTION, ORGANIZATIONAL, FOLLOWUP, UNCERTAIN, PROPOSAL, is_followup, quantity_coordination, participant_side, scope_keys, tentative_delivery
from .conditions import effective_quote, dependency_scope

VERBS = {
    "пришлю":"Отправить", "пришлём":"Отправить", "пришлем":"Отправить", "пришлёт":"Отправить", "пришлет":"Отправить",
    "отправлю":"Отправить", "отправим":"Отправить", "отправит":"Отправить", "вышлю":"Отправить",
    "направлю":"Направить", "направим":"Направить", "направит":"Направить",
    "подготовлю":"Подготовить", "подготовим":"Подготовить", "подготовит":"Подготовить",
    "передам":"Передать", "передадим":"Передать", "передаст":"Передать",
    "запланирую":"Запланировать", "запланируем":"Запланировать", "назначу":"Назначить", "назначим":"Назначить",
    "проверю":"Проверить", "проверим":"Проверить", "уточню":"Уточнить", "уточним":"Уточнить",
    "соберу":"Собрать", "соберём":"Собрать", "соберем":"Собрать"
}


def short(text, limit=180):
    text = " ".join(text.split()).strip(" .")
    return text if len(text) <= limit else text[:limit-1].rstrip() + "…"


def action_title(quote):
    if quantity_coordination(quote):
        return "Уточнить количество активных пользователей"
    match = FOLLOWUP.search(quote)
    if match and match.group().casefold() in VERBS:
        prefix = re.sub(r"^(?:(?:я|мы|тогда|сначала|также)\b[, ]*)+", "", quote[:match.start()].strip(), flags=re.I).strip()
        if prefix:
            prefix = prefix[0].lower() + prefix[1:]
        return short(" ".join(x for x in (VERBS[match.group().casefold()], prefix, quote[match.end():].strip()) if x))
    return short("Выполнить обязательство: " + quote)


def options_for(item):
    """Candidate variants for the same source; human decision selects at most one."""
    quote = effective_quote(item)
    if INJECTION.search(quote) or item.get("processing_state") == "failed":
        return []
    options = []
    def add(kind, title, states, action):
        options.append({"kind":kind, "title":short(title), "states":states, "action":action})
    if item["kind"] in {"organizational","commitment"} and not UNCERTAIN.search(quote) and not QUESTION.search(quote) and not PROPOSAL.search(quote) and not re.search(r"\bдавайте\b", quote, re.I) and (
            (item["kind"] == "organizational" and ORGANIZATIONAL.search(quote)) or is_followup(quote) or quantity_coordination(quote)):
        title = action_title(quote)
        side = participant_side(item.get("speaker"))
        if side == "client":
            title = "Проконтролировать обязательство клиента: " + quote
        elif side != "manager" and item.get("speaker"):
            title = f"Проконтролировать действие участника ({item['speaker']}): {title}"
        add("execution", title, ["confirm","override"], "Проконтролировать выполнение действия участником встречи." if side != "manager" and item.get("speaker") else "Исполнить подтверждённое обязательство.")
    status = item.get("status")
    if item.get('related_amendments'):
        # Do not turn a superseded decision into an execution task.
        if quantity_coordination(quote):
            return [{'kind':'clarification','title':'Перепроверить актуальное количество пользователей по материалу встречи','states':['clarify'],'action':'Сверить изменившееся количество лицензий; не считать прежнее условие актуальным.'}]
    if status == APPROVAL:
        add("approval", "Получить согласование: " + quote, ["clarify"], "Получить необходимое согласование до подтверждения условия клиенту.")
    elif status == CONFLICT:
        if item["kind"] == "question":
            add("clarification", "Уточнить допустимый вариант: " + quote, ["revise","clarify"], "Разъяснить допустимые условия клиенту; вопрос не является принятым обязательством.")
        else:
            add("correction", "Скорректировать условие: " + quote, ["revise","clarify"], "Проверить допустимый вариант и согласовать его с клиентом; исходное условие не подтверждено.")
    elif status == UNKNOWN or item["kind"] in {"question","proposal"}:
        if tentative_delivery(quote):
            add("clarification", "Уточнить готовность и срок предоставления материала участником: " + quote, ["clarify"], "Уточнить намерение участника; не назначать ему выдуманный срок и не считать его обязательством менеджера.")
        else:
            add("clarification", "Уточнить: " + quote, ["clarify"], "Уточнить открытый вопрос; не считать исходное условие подтверждённым.")
    elif options:
        add("clarification", "Уточнить обязательство: " + quote, ["clarify"], "Уточнить содержание обязательства перед исполнением.")
    return options


def decorate_report(report):
    for item in report["items"]:
        item["task_options"] = options_for(item)
    return report


MONTHS = {v:i for i,v in enumerate("января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(),1)}


def exact_due(value):
    """Never infer year or relative dates from the analysis timestamp."""
    if not value:
        return None
    s = value.strip().casefold()
    m = re.fullmatch(r"(?:до\s+|к\s+)?(\d{4})-(\d{2})-(\d{2})", s)
    try:
        if m:
            return date(*map(int,m.groups())).isoformat()
        m = re.fullmatch(r"(?:до\s+|к\s+)?(\d{1,2})\.(\d{1,2})\.(\d{4})",s)
        if m:
            d,mo,y = map(int,m.groups())
            return date(y,mo,d).isoformat()
        m = re.fullmatch(r"(?:до\s+|к\s+)?(\d{1,2})\s+([а-яё]+)\s+(\d{4})(?:\s*г\.?)?", s)
        if m and m[2] in MONTHS:
            return date(int(m[3]),MONTHS[m[2]],int(m[1])).isoformat()
    except ValueError:
        pass
    return None


def task_due_date(value):
    """An explicit human-entered CRM date, independent of the quoted deadline."""
    if value is None or value == "":
        return None
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ContractError("Срок задачи CRM должен быть календарной датой (ГГГГ-ММ-ДД).")
    try:
        actual=date.fromisoformat(value)
    except ValueError:
        raise ContractError("Укажите существующую календарную дату для задачи CRM.") from None
    if actual.year < 1900:
        raise ContractError("Укажите дату задачи CRM начиная с 1900 года.")
    return actual.isoformat()


def plan_tasks(report, decisions):
    """Call only after validation by generate_drafts; recompute, never trust UI options."""
    items = {x["id"]:x for x in report["items"]}
    result, seen = [], set()
    for d in decisions:
        if d.get("include_task") is False:
            continue
        item = items[d["id"]]
        option = next((o for o in options_for(item) if d["decision"] in o["states"]),None)
        if not option:
            continue
        execution = option["kind"] == "execution"
        # A commercial deadline (e.g. delivery date) is not the deadline for
        # obtaining approval. Reuse it only for execution or a manual change.
        def value(key):
            original = (item.get(key) or "").strip() or None
            current = (d.get(key) or "").strip() or None
            return (current if key in d else original) if execution else (current if current != original else None)
        owner, due = value("owner"), value("due")
        explicit_date = task_due_date(d.get("task_due"))
        date_end = explicit_date or exact_due(due)
        source_owner = owner or (item.get("speaker") if execution and participant_side(item.get("speaker")) != "manager" else None)
        if execution and participant_side(item.get("speaker")) != "manager":
            owner = None if owner == item.get("speaker") else owner
        owner = report.get("meeting_manager") or owner
        key = (option["kind"], " ".join(effective_quote(item).casefold().split()).rstrip("."), owner, due, date_end)
        if key in seen:
            continue
        seen.add(key)
        rule_ids = list(dict.fromkeys(e["id"] for e in item.get("evidence",[])))
        description = "\n".join([
            option["action"], f"Исходная реплика: «{item['quote']}»",
            *([f"Уточнённое условие: {effective_quote(item)}", f"Материал: {item['amendment']['material_title']} — «{item['amendment']['excerpt']}»"] if item.get('amendment') else []),
            *[f"Связанное уточнение {a['item_id']}: {a['condition']} (материал: {a['material_title']})" for a in item.get('related_amendments',[])],
            f"Источник: {item['id']} / {item['utterance_id']}, строка {item['line']}",
            f"Основания: {', '.join(rule_ids) or 'организационный пункт / не установлены'}",
            f"Ответственный по встрече: {owner or 'требует уточнения'}",
            *([f"Исполнитель по исходной реплике: {source_owner}"] if source_owner and source_owner != owner else []),
            f"Срок по встрече: {due or 'требует уточнения'}",
            *([f"Срок выполнения задачи CRM (назначен менеджером): {explicit_date}"] if explicit_date else []),
            *([f"Рекомендация проверки: {item['next_step']}"] if not execution else []),
            *([f"Заметка менеджера: {d['note']}"] if d.get("note") else []),
            *([f"Основание подтверждения: {d['override_reason']}"] if d.get("override_reason") else [])
        ])
        result.append({"id":item["id"]+"-"+option["kind"],"item_id":item["id"],"item_ids":[item["id"]],"kind":option["kind"],
                       "title":option["title"],"description":description,"owner":owner or None,
                       "due":due or None,"date_end":date_end,"priority":"Normal" if execution else "High",
                       "rule_ids":rule_ids})
    return merge_operational_risks(merge_discount_tasks(result, items), items)


def merge_operational_risks(tasks, items):
    """Merge same-topic, nearby non-execution tasks with identical scheduling.

    Only narrowly recognized risk pairs; cross-topic or differently scoped
    actions are deliberately left separate. Retain every task's provenance.
    """
    def topic(t):
        q=effective_quote(items[t['item_id']]); ids=set(t['rule_ids'])
        if t['kind']=='execution': return None
        if 'SUP-01' in ids and re.search(r'выходн|круглосуточн|24\s*/\s*7',q,re.I):
            return 'support'
        if 'SEC-01' in ids and re.search(r'(?:реальн|производственн)\w*\s+(?:заяв\w*|данн\w*)',q,re.I):
            return 'data'
        return None
    out=[]
    for t in tasks:
        x=items[t['item_id']]; q=effective_quote(x); key=topic(t)
        prior=next((p for p in out if key and topic(p)==key and p['owner']==t['owner'] and p['due']==t['due'] and p['date_end']==t['date_end']
                    and abs(items[p['item_id']]['line']-x['line'])<=3
                    and dependency_scope(effective_quote(items[p['item_id']]))==dependency_scope(q)
                    and set(re.findall(r'\d+(?:[.,]\d+)?',effective_quote(items[p['item_id']])))==set(re.findall(r'\d+(?:[.,]\d+)?',q))),None)
        if not prior:
            out.append(t); continue
        prior['item_ids'].extend(t['item_ids'])
        prior['description']+='\n\nСвязанный пункт:\n'+t['description']
        prior['rule_ids']=list(dict.fromkeys(prior['rule_ids']+t['rule_ids']))
        correction = 'correction' in {prior['kind'],t['kind']}
        prior['title']={'support':('Уточнить и согласовать расширенный SLA; скорректировать обещание стандартной поддержки' if correction else 'Уточнить и согласовать расширенный SLA'),
                        'data':'Согласовать допустимый состав и порядок передачи тестовых данных'}[key]
    return out


def merge_discount_tasks(tasks, items):
    """Merge only nearby approval tasks anchored by the same discount/scope.

    Separate dates, branches, or explicit counts are never merged. Keep every
    original quote and rule in the combined description.
    """
    groups = []
    for task in tasks:
        item = items[task['item_id']]
        quote = effective_quote(item)
        stacking_question = bool(item['kind']=='question' and re.search(r'сверху|суммир|прибав',quote,re.I))
        is_discount = bool(re.search(r'скидк',quote,re.I) and (
            task['kind']=='approval' and bool({'PRC-01','PRC-02'} & set(task['rule_ids'])) or
            task['kind']=='clarification' and stacking_question and 'PRC-02' in task['rule_ids']))
        percentages = {p.replace(' ','') for p in re.findall(r'\d+(?:[.,]\d+)?\s*%',quote)}
        scope = set(re.findall(r'(?:для\s+)?(?:филиал|подразделен|офис|регион|отдел|площадк)\w*(?:\s+[А-ЯЁ][а-яё]+)?',quote,re.I))
        counts = set(re.findall(r'\d+\s*(?:пользовател\w*|лицензи\w*)',quote,re.I))
        previous = groups[-1] if groups else None
        if is_discount and previous and previous['discount'] and previous['task']['kind']=='approval' and 0 <= item['line']-previous['line'] <= 4:
            prior = previous['task']
            stacking = stacking_question
            nonstacking = bool(re.search(r'без\s+суммир|не\s+суммир|только\s+индивидуальн',quote,re.I))
            compatible = (task['owner']==prior['owner'] and task['due']==prior['due'] and task['date_end']==prior['date_end']
                and (not scope or not previous['scope'] or scope==previous['scope'])
                and (not counts or not previous['counts'] or counts==previous['counts'])
                and (bool(percentages & previous['percentages']) and nonstacking or stacking))
            if compatible:
                prior['item_ids'].extend(task['item_ids'])
                prior['description'] += '\n\nСвязанный пункт:\n'+task['description']
                prior['rule_ids'] = list(dict.fromkeys(prior['rule_ids']+task['rule_ids']))
                previous['stacking_conflict'] = previous.get('stacking_conflict',False) or (stacking and item.get('status')==CONFLICT)
                prior['title'] = ('Согласовать индивидуальную скидку без недопустимого суммирования' if previous['stacking_conflict']
                                  else 'Согласовать индивидуальную скидку и условия её применения')
                previous['line'] = item['line']
                previous['scope'] |= scope
                previous['counts'] |= counts
                if not stacking:
                    previous['percentages'] |= percentages
                continue
        groups.append({'task':task,'discount':is_discount,'line':item['line'],'scope':scope,'counts':counts,'percentages':percentages})
    return [g['task'] for g in groups]
