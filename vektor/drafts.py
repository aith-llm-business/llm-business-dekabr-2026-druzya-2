"""Server-side human review and conservative draft composition."""
from __future__ import annotations
from .contracts import ContractError, bounded_string, CONFLICT, APPROVAL, UNKNOWN
from .pipeline import is_confirmable
from .task_plan import plan_tasks, task_due_date
from .email_plan import context_for_email, default_email
from .conditions import effective_quote
from .extractor import participant_side


def generate_drafts(report, decisions, *, allow_empty=False):
    if not isinstance(decisions, list) or len(decisions) > len(report["items"]):
        raise ContractError("Неверный список решений менеджера.")
    items = {x["id"]: x for x in report["items"]}
    seen = set()
    accepted = []
    clarifications = []
    corrections = []
    excluded = []
    rejected = []
    reviewed_by_id = {}
    for d in decisions:
        if not isinstance(d, dict) or set(d) - {"id", "decision", "owner", "due", "note", "override_reason", "include_task", "task_due"}:
            raise ContractError("Недопустимые поля решения.")
        if "include_task" in d and type(d["include_task"]) is not bool:
            raise ContractError("Некорректный выбор задачи CRM.")
        task_due_date(d.get("task_due"))
        mid = d.get("id")
        state = d.get("decision")
        if not isinstance(mid, str) or mid not in items or mid in seen or state not in ("confirm", "override", "clarify", "revise", "reject", "pending"):
            raise ContractError("Некорректный пункт или действие менеджера.")
        seen.add(mid)
        original = items[mid]
        owner = bounded_string(d.get("owner"), required=False, maximum=100)
        due = bounded_string(d.get("due"), required=False, maximum=100)
        note = bounded_string(d.get("note"), required=False, maximum=500)
        reason = bounded_string(d.get("override_reason"), required=False, maximum=500)
        reviewed = {**original, "review_owner": owner or original.get("owner"),
                    "review_due": due or original.get("due"), "review_note": note,
                    "review_decision": state, "override_reason": reason,
                    "owner_edited": bool(owner and owner != original.get("owner")),
                    "due_edited": bool(due and due != original.get("due"))}
        reviewed_by_id[mid] = reviewed
        if state in ("confirm", "override"):
            # The report remains immutable. Only an explicit, reasoned human
            # override may supersede the automated verdict in a draft.
            if state == "confirm" and (not report.get("extraction_complete", report.get("complete")) or not is_confirmable(original) or not original.get("confirmable")):
                raise ContractError("Для спорного или непроверенного пункта выберите ручное подтверждение и укажите основание.")
            if state == "override":
                if original["kind"] not in ("commitment", "organizational"):
                    raise ContractError("Вопросы и предложения включаются для уточнения, а не как принятые обязательства.")
                if not reason or len(reason) < 10:
                    raise ContractError("Укажите основание ручного подтверждения (не менее 10 символов).")
            accepted.append(reviewed)
        elif state == "clarify":
            clarifications.append(reviewed)
        elif state == "revise":
            if original.get("status") != CONFLICT:
                raise ContractError("Корректировка в письме предназначена для выявленного противоречия.")
            corrections.append(reviewed)
        else:
            excluded.append(mid)
            if state == "reject":
                rejected.append(mid)
    excluded.extend(mid for mid in items if mid not in seen)
    if not allow_empty and not accepted and not clarifications and not corrections:
        raise ContractError("Выберите хотя бы один пункт для подтверждения, корректировки или уточнения.")
    omitted_conflicts = [mid for mid in excluded if items[mid].get("status") == CONFLICT]
    overrides = [x["id"] for x in accepted if x["review_decision"] == "override"]
    notice = "Локальные черновики. Не отправлено клиенту и не записано в CRM."
    if overrides:
        notice += f" Ручное подтверждение: {len(overrides)}. Проверьте перед отправкой."
    if omitted_conflicts:
        notice += f" Противоречия вне письма: {len(omitted_conflicts)}; сохранены во внутренней записи CRM."
    result = {
            "accepted_ids": [x["id"] for x in accepted], "excluded_ids": excluded,
            "rejected_ids": rejected, "pending_ids": [mid for mid in excluded if mid not in rejected],
            "clarification_ids": [x["id"] for x in clarifications], "correction_ids": [x["id"] for x in corrections],
            "override_ids": overrides, "omitted_conflict_ids": omitted_conflicts,
            "notice": notice}
    result["tasks"] = plan_tasks(report, decisions)
    result["crm"] = crm_summary(report, reviewed_by_id, result)
    result["email"] = default_email(context_for_email(report, result))
    return result


def crm_summary(report, reviewed, result):
    """One compact, human-readable entry per finding; keep the trace and risk.

    The meeting transcript is not rewritten or sent wholesale. Unreviewed risks
    remain visible, and the separately created CRM tasks are marked, not repeated.
    """
    manager = report.get("meeting_manager")
    lines = ["ИТОГИ ВСТРЕЧИ — черновик для CRM"]
    if manager:
        lines.append("Ответственный за встречу: " + manager)
    if not report.get("complete"):
        lines.append("Внимание: автоматическая проверка незавершена для части встречи; непроверенные условия не считаются подтверждёнными без явного решения менеджера.")
    task_by_item = {mid:t for t in result["tasks"] for mid in t.get('item_ids',[t['item_id']])}
    states = {"confirm":"подтверждено", "override":"подтверждено вручную", "clarify":"на уточнении",
              "revise":"к корректировке", "reject":"исключено из письма", "pending":"ожидает решения"}
    groups = {"confirmed": [], "actions": [], "attention": [], "omitted": []}
    for original in report["items"]:
        item = reviewed.get(original["id"], original)
        decision = item.get("review_decision", "pending")
        is_risk = item.get("status") in (CONFLICT, APPROVAL, UNKNOWN) or item.get("kind") in ("question", "proposal") or item.get("processing_state") in ("failed", "extraction_incomplete")
        if decision in ("confirm", "override"):
            section = "actions" if item.get("kind") == "organizational" else "confirmed"
        elif item["id"] in result["omitted_conflict_ids"]:
            section = "omitted"
        elif is_risk or decision in ("clarify", "revise"):
            section = "attention"
        else:
            continue
        entry = ["• " + effective_quote(item)]
        if item.get('speaker') and participant_side(item['speaker']) != 'manager':
            entry.append('  Участник встречи: ' + item['speaker'])
        if item.get('amendment'):
            entry.append(f"  Уточнение менеджера по материалу: {item['amendment']['material_title']} — «{item['amendment']['excerpt']}»")
            entry.append(f"  Исходная реплика (до уточнения): «{item['quote']}»")
        for amendment in item.get('related_amendments', []):
            entry.append(f"  Связанное уточнение ({amendment['item_id']}): {amendment['condition']} — прежнее условие требует пересмотра.")
        if section in ("attention", "omitted") or decision == "override":
            verdict = ("автопроверка не завершена" if item.get("processing_state") in ("failed", "extraction_incomplete") else item.get("status") or ("открытый вопрос" if item.get("kind") in ("question", "proposal") else "организационный пункт"))
            entry.append(f"  {verdict} · {states[decision]}" + (" — " + item["override_reason"] if decision == "override" else ""))
        if section in ("attention", "omitted") and item.get("next_step"):
            entry.append("  Что дальше: " + item["next_step"])
        details = []
        due = item.get("review_due", item.get("due"))
        if due:
            details.append("Срок: " + due)
        owner = item.get("review_owner", item.get("owner"))
        if owner and (not manager or item.get("owner_edited") or owner not in (manager, "Менеджер", "Менеджер встречи")):
            details.append("Исполнитель по встрече: " + owner)
        if item["id"] in task_by_item:
            task = task_by_item[item["id"]]
            details.append("Задача CRM" + (" — до " + task["date_end"] if task.get("date_end") else ""))
        if details:
            entry.append("  " + " · ".join(details))
        if item.get("review_note"):
            entry.append("  Внутренняя заметка: " + item["review_note"])
        rule_ids = list(dict.fromkeys(e["id"] for e in item.get("evidence", [])))
        source = f'{item["id"]} / {item["utterance_id"]}, строка {item["line"]}'
        if rule_ids:
            source += " · " + ", ".join(rule_ids)
        entry.append("  Основание: " + source)
        groups[section].append("\n".join(entry))
    for section, title in (("confirmed", "Подтверждённые договорённости"),
                           ("actions", "Следующие действия"),
                           ("attention", "Риски и открытые вопросы"),
                           ("omitted", "Противоречия, не включённые в письмо")):
        if groups[section]:
            lines.extend(["", title + ":", "\n\n".join(groups[section])])
    return "\n".join(lines)
