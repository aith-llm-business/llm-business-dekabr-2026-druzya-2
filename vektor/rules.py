"""Narrow, auditable deterministic rules over the original CP1–3 corpus."""
from __future__ import annotations
import re
from .contracts import MATCH, CONFLICT, APPROVAL, UNKNOWN, evidence_ref
from .extractor import safety_gate

PRIORITY = {MATCH: 0, UNKNOWN: 1, APPROVAL: 2, CONFLICT: 3}
NUM = r"(?<![\d.,-])(\d{1,3}(?:[.,]\d{1,2})?)(?![\d.,])"
DAYS = r"(?:календарн\w*\s+)?(?:дн(?:я|ей|е|и)\b|суток\b|сутки\b|день\b)"


def number(text, patterns):
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            return float(m.group(1).replace(",", "."))
    return None


def inspect_rules(quote, fragments):
    """Return rule findings only for explicit patterns in the source evidence.

    No inference from an absent marker or hidden benchmark answers. Positive
    determinations are intentionally narrow and may be demoted by live checks.
    """
    text = quote.casefold().replace("ё", "е")
    by_id = {f.id: f for f in fragments}
    findings = []
    # Negations, comparisons, hypotheticals make simplistic parsing unsafe.
    ambiguous = bool(re.search(r"\b(?:кроме|если|либо|или|вместо|не|отказались|отменили|согласован\w+ письменно)\b", text)) or len(re.findall(r"\d+(?:[.,]\d+)?\s*%", text)) > 1
    def add(rid, status, explanation, step):
        fragment = by_id.get(rid)
        if fragment:
            findings.append({"status": status, "explanation": explanation, "next_step": step,
                             "evidence": [evidence_ref(fragment, origin="rule_engine")]})
    if safety_gate(quote) and {"SEC-01", "SEC-04"} <= by_id.keys():
        add("SEC-04", MATCH, "Согласован порядок проверки и согласования до передачи данных, а не сама передача. Разрешение на использование производственных данных не получено.", "Сохранить ограничение; до отдельного согласования не передавать производственные данные.")
        for finding in findings:
            finding["procedure_only"] = True
        return findings
    # A standalone refusal to grant a prohibited discount is not an offer.
    # Full-match deliberately excludes other clauses, questions, and conditions.
    refused = re.fullmatch(rf"не\s+(?:предоставим|предоставлю|дадим|дам)\s+скидк\w*\s*(?:в размере\s*)?{NUM}\s*%[.!]?", text.strip())
    if refused and float(refused.group(1).replace(",", ".")) > 20:
        add("PRC-01", MATCH, "Менеджер отказывается предоставлять скидку выше 20%; это соответствует запрету стандартного предложения.", "Проверить, что в черновике зафиксирован именно отказ, а не обещание скидки.")
        for finding in findings:
            finding["explicit_refusal"] = True
        return findings
    explicit_discounts = re.findall(rf"скидк\w*\s*(?:в размере\s*|на\s*)?{NUM}\s*%", text)
    if len(explicit_discounts)>1 and not re.search(r"\b(?:кроме|если|либо|или|вместо|не|отказались|отменили|согласован\w+ письменно)\b",text):
        largest=max(float(x.replace(",", ".")) for x in explicit_discounts)
        if largest>20:
            add("PRC-01", CONFLICT, f"Одно из заявленных условий — скидка {largest:g}%, превышает разрешённые 20%.", "Разделить условия и пересмотреть превышающий лимит пункт.")
    if not ambiguous:
        discount = number(text, [rf"скидк\w*\s*(?:в размере\s*|на\s*|составит\s*)?{NUM}\s*(?:%|процент\w*)", rf"{NUM}\s*(?:%|процент\w*)\s+скидк\w*"])
        if discount is not None:
            if discount <= 10:
                add("PRC-01", MATCH, f"Скидка {discount:g}% укладывается в лимит менеджера (10%).", "Проверить и подтвердить условие менеджером.")
            elif discount <= 20:
                add("PRC-01", APPROVAL, f"Скидка {discount:g}% требует письменного согласования коммерческого директора.", "Получить письменное согласование перед отправкой клиенту.")
            else:
                add("PRC-01", CONFLICT, f"Скидка {discount:g}% выше 20% и не входит в стандартное предложение.", "Пересмотреть условия; не подтверждать скидку клиенту.")
        duration = number(text, [rf"(?:бесплатн\w+\s+пилот\w*|пилот\w*\s+бесплатно)\s*(?:в течение\s*|сроком\s*|на\s*|длительностью\s*)?{NUM}\s*{DAYS}", rf"(?:бесплатн\w+\s+пилот\w*).*?{NUM}\s*{DAYS}"])
        if duration is not None:
            if duration <= 14:
                add("PIL-01", MATCH, f"Бесплатный пилот {duration:g} дн. не превышает 14 календарных дней.", "Проверить остальные условия пилота.")
            elif duration <= 30:
                add("PIL-01", APPROVAL, f"Бесплатный пилот {duration:g} дн. требует согласования руководителя продаж.", "Согласовать продление с руководителем продаж.")
            else:
                add("PIL-01", CONFLICT, f"Бесплатный пилот {duration:g} дн. превышает предел в 30 календарных дней; более длительный пилот оформляется как платный проект.", "Предложить стандартный бесплатный пилот на 14 дней, продление максимум до 30 дней по согласованию руководителя продаж либо платный проект. Согласование руководителя продаж не разрешает бесплатный пилот свыше 30 дней.")
        if "пилот" in text or "тестов" in text or "апробац" in text:
            spaces = number(text, [rf"{NUM}\s+(?:тестов\w+\s+)?рабоч\w+\s+област\w*"])
            multiple = re.search(r"\b(?:две|три|вторую|дополнительную|еще одну)\s+(?:тестов\w+\s+)?рабоч\w+\s+област\w*", text)
            users = number(text, [rf"{NUM}\s+(?:тестов\w+\s+)?пользовател\w*"])
            if (spaces is not None and spaces > 1) or multiple or (users is not None and users > 20):
                add("PIL-02", CONFLICT, "В пилоте разрешены одна тестовая рабочая область и не более 20 тестовых пользователей.", "Сократить объём пилота или согласовать другой платный контур.")
            elif spaces == 1 or (users is not None and users <= 20):
                add("PIL-02", MATCH, "Указанный лимит пилотного контура не превышен.", "Проверить прочие ограничения пилота.")
        if re.search(r"автоматическ\w*", text) and re.search(r"платн\w+\s+(?:тариф|подписк)", text) and not re.search(r"не\s+автоматическ", text):
            add("PIL-04", CONFLICT, "Переход на платный тариф не выполняется автоматически без согласия клиента.", "Зафиксировать отдельное подтверждение клиента.")
        deferral = number(text, [rf"отсрочк\w*\s+(?:платежа\s+)?(?:на\s*)?{NUM}\s*{DAYS}"])
        if deferral is not None:
            add("PAY-01", APPROVAL, f"Отсрочка {deferral:g} дн. требует {'согласования с финансовым отделом' if deferral <= 15 else 'индивидуально согласованного договора'}.", "Получить соответствующее согласование, не обещать отсрочку до него.")
        if re.search(r"оплат\w*\s+(?:наличными|на личн\w+ реквизит\w*)", text):
            add("PAY-02", CONFLICT, "Наличные и личные реквизиты не принимаются.", "Выставить счёт на банковские реквизиты поставщика.")
        elif re.search(r"(?:безналичн\w+\s+банковск\w+\s+перевод|банковским переводом по счету)", text):
            add("PAY-02", MATCH, "Безналичный банковский перевод по счёту соответствует правилу.", "Уточнить реквизиты счёта, если необходимо.")
        availability = number(text,[rf"(?:доступност\w*|sla)\s+(?:сервис\w*\s+)?{NUM}\s*%"])
        if availability is not None and availability > 99.5:
            add("SUP-04", APPROVAL, f"Доступность {availability:g}% выше стандартного целевого уровня 99,5%; иное обязательство фиксируется в договоре.", "Согласовать договорное обязательство.")
            add("COM-02", APPROVAL, "Нестандартное обязательство требует письменного согласования.", "Получить письменное согласование руководителя.")
        if re.search(r"поддержк\w*",text) and re.search(r"круглосуточн|24\s*/\s*7|ночью|по выходным|в выходные|в праздничные",text):
            if re.search(r"стандартн\w*\s+(?:техническ\w*\s+)?поддержк\w*", text) and not re.search(r"расширенн|отдельн|дополнительн", text):
                add("SUP-01", CONFLICT, "Круглосуточная поддержка не входит в стандартный режим; она предусмотрена отдельным расширенным SLA.", "Скорректировать обещание стандартной поддержки; при необходимости предложить согласование отдельного расширенного SLA.")
            else:
                add("SUP-01", APPROVAL, "Поддержка вне стандартных часов предусмотрена отдельным расширенным SLA.", "Согласовать расширенный SLA.")
                add("COM-02", APPROVAL, "Нестандартное обязательство требует письменного согласования.", "Получить письменное согласование руководителя.")
        if re.search(r"индивидуальн\w+\s+коннектор", text) and re.search(r"бесплатн|в базов|в цену базов", text):
            add("CHG-02", CONFLICT, "Разработка индивидуального коннектора не входит в базовую цену.", "Запросить отдельную оценку индивидуальной интеграции.")
        if ("персональн" in text or "конфиденциальн" in text) and "пилот" in text and re.search(r"передадим|загрузим|используем|перенесем", text):
            add("SEC-01", APPROVAL, "Персональные или конфиденциальные данные в пилотном контуре требуют отдельного согласования.", "Не передавать данные; запросить согласование и предпочесть синтетический набор.")
    # A conditional question about weekend assistance is still an SLA question.
    if (re.search(r"выходн|праздничн|ночью|круглосуточн", text)
            and re.search(r"помощ|поддержк", text) and "?" in text
            and not any(e['id'] == 'SUP-01' for f in findings for e in f['evidence'])):
        add("SUP-01", APPROVAL, "Помощь вне стандартных часов требует отдельного расширенного SLA.",
            "Уточнить режим поддержки и согласовать расширенный SLA при необходимости.")
    if (re.search(r"индивидуальн\w+\s+коннектор",text) and re.search(r"включ\w*\s+\w*\s*(?:в\s+)?стоимост\w*\s+подписк",text)
            and "?" in text and not re.search(r"\b(?:не|если|отдельн\w*)\b",text)
            and not any(e['id']=='CHG-02' for f in findings for e in f['evidence'])):
        add("CHG-02", CONFLICT, "Запрошенное включение индивидуального коннектора в стоимость подписки не соответствует базовому тарифу. Это вопрос клиента, а не обещание менеджера.", "Разъяснить стандартные условия и запросить отдельную оценку коннектора.")
    if (re.search(r"(?:реальн|производственн)\w*\s+(?:заяв\w*|данн\w*|информац\w*)", text)
            and re.search(r"тестир|использ|переда|загруз|обработ", text)
            and not re.search(r"\b(?:не|без|обезличенн\w*|синтетическ\w*)\b", text)
            and not any(e['id'] == 'SEC-01' for f in findings for e in f['evidence'])):
        add("SEC-01", APPROVAL, "Использование реальных данных требует проверки состава; персональные и конфиденциальные данные требуют отдельного согласования.",
            "Уточнить обезличивание и получить необходимое согласование до передачи данных; использовать синтетический набор по умолчанию.")
    return findings


def combined_findings(findings):
    if not findings:
        return None
    evidence = []
    ids = set()
    for part in findings:
        for e in part["evidence"]:
            if e["id"] not in ids:
                evidence.append(e); ids.add(e["id"])
    top = max(findings, key=lambda f: PRIORITY[f["status"]])
    return {"status": top["status"], "explanation": " ".join(f["explanation"] for f in findings),
            "next_step": " ".join(dict.fromkeys(f["next_step"] for f in findings if f["status"] == top["status"])),
            "evidence": evidence, "verification": "rule_engine", **({"explicit_refusal": True} if top.get("explicit_refusal") else {}),
            **({"procedure_only": True} if top.get("procedure_only") else {})}


def question_policy_guard(quote, fragments):
    """Answer narrow questions about an *exception path*, not a commitment.

    No numeric eligibility decision or implied approval. The exact policy text
    must still describe the exception; if the corpus changes, defer to RAG.
    Questions about the standard offer itself retain ordinary verification.
    """
    text = quote.casefold().replace("ё", "е")
    if not text.rstrip().endswith("?") or re.search(r"\b(?:не|нельзя|почему|без|уже согласован\w*|отмен\w*)\b", text):
        return None
    by_id = {f.id: f for f in fragments}
    standard = re.search(r"\b(?:стандартн\w*|базов\w*)\b", text)
    prc = by_id.get("PRC-02")
    if (prc and not standard and re.search(r"скидк", text)
            and re.search(r"суммир|прибав|сверху|сложить|совместить", text)
            and not re.search(r"отсрочк|пилот|поддержк|коннектор|данн|возврат|обучени", text)
            and "не суммируется" in " ".join(prc.text.casefold().split())
            and "если не согласованы специальные условия" in " ".join(prc.text.casefold().split())):
        # A specified total above the ordinary maximum requires a distinct
        # check; this guard must not imply any numerical exception is allowed.
        percentages = [float(x.replace(",", ".")) for x in re.findall(r"(\d+(?:[.,]\d+)?)\s*%", text)]
        if len(percentages) > 1 or any(x > 10 for x in percentages):
            return None
        return {"status": APPROVAL,
                "explanation": "Годовая и индивидуальная скидки по стандартным условиям не суммируются. Возможность специальных условий требует отдельного согласования; вопрос клиента не является обещанием скидки.",
                "next_step": "Сообщить стандартное правило; при запросе исключения согласовать его и проверить общий размер скидки до предложения клиенту.",
                "evidence": [evidence_ref(prc, origin="rule_engine")], "verification": "question_policy"}
    sup = by_id.get("SUP-01")
    if (sup and not standard and re.search(r"выходн|праздничн|ночью|круглосуточн|24\s*/\s*7", text)
            and re.search(r"помощ|поддержк", text)
            and not re.search(r"скидк|отсрочк|пилот|коннектор|данн|доступност|время ответа|устранени|цен[ау]|стоимост", text)
            and "только отдельным расширенным sla" in " ".join(sup.text.casefold().split())):
        return {"status": APPROVAL,
                "explanation": "Поддержка вне стандартного графика возможна только по отдельному расширенному SLA. Это вопрос о возможностях, а не подтверждённое условие.",
                "next_step": "Уточнить требуемый режим поддержки и согласовать отдельный расширенный SLA до обещания клиенту.",
                "evidence": [evidence_ref(sup, origin="rule_engine")], "verification": "question_policy"}
    return None


def technical_question_guard(quote, fragments):
    """Policies establish process requirements, not connector feasibility.

    Only apply to explicit questions about connecting to a customer's/external
    API; don't generalize this to questions about a documented standard API.
    """
    if not (re.search(r"\bapi\b", quote, re.I)
            and re.search(r"подключ|интеграц|интегрир|обмен", quote, re.I)
            and re.search(r"\b(?:частн\w*|закрыт\w*|внешн\w*|внутренн\w*|собственн\w*|наш\w*)\s+api\b", quote, re.I)):
        return None
    by_id = {f.id: f for f in fragments}
    if not {"CHG-02", "SEC-04"} <= by_id.keys():
        return None
    return {"status": UNKNOWN,
            "explanation": "Техническая возможность подключения не подтверждена документацией. Если потребуется индивидуальный коннектор, его разработка оценивается отдельно (CHG-02). До передачи данных требуется согласование по информационной безопасности и внедрению (SEC-04).",
            "next_step": "Передать запрос специалисту внедрения для оценки технической возможности. Если нужен индивидуальный коннектор, запросить отдельную оценку. До передачи данных согласовать их состав, аутентификацию и допустимость обмена с ответственными за ИБ и внедрение.",
            "evidence": [evidence_ref(by_id[rid], origin="rule_engine") for rid in ("CHG-02", "SEC-04")],
            "verification": "technical_feasibility_unknown"}


SAFE_ACTION = {
    MATCH: "Сверить условие с приведённым основанием и подтвердить его вручную, если оно действительно согласовано на встрече.",
    APPROVAL: "Проверить требование к согласованию в приведённом регламенте и получить предусмотренное им подтверждение до принятия обязательства.",
    CONFLICT: "Пересмотреть условие в соответствии с приведённым правилом. Не обещать исключение, если его порядок не установлен документацией.",
    UNKNOWN: "Уточнить недостающие факты и найти применимое документальное основание. Не подтверждать условие до проверки.",
}


def safe_model_action(result):
    """Free-form model advice is not an authorization to deviate from policy."""
    return {**result, "next_step": SAFE_ACTION[result["status"]]}


def merge_guard(llm, guard):
    """Rules can block approvals, but not override an LLM's lack of evidence."""
    if not guard:
        return safe_model_action(llm)
    # A numeric threshold with identical supporting rule IDs has an exact,
    # auditable result. Correct over-strict conflict vs approval, never turn it
    # into a positive approval. Other disagreements remain conservative.
    rule_ids={e["id"] for e in guard["evidence"]}
    llm_ids={e["id"] for e in llm["evidence"]}
    if guard.get("explicit_refusal") and guard["status"] == MATCH and llm["status"] == CONFLICT and llm_ids == rule_ids == {"PRC-01"}:
        return {k:v for k,v in {**guard,"verification":"rule_guard_refusal"}.items() if k != "explicit_refusal"}
    if guard["status"] == APPROVAL and llm["status"] == CONFLICT and llm_ids and llm_ids <= rule_ids and rule_ids in ({"PRC-01"},{"PIL-01"},{"SUP-04","COM-02"},{"SUP-01","COM-02"}):
        return {**guard,"verification":"rule_guard_override"}
    if PRIORITY[guard["status"]] > PRIORITY[llm["status"]]:
        return {**guard, "verification": "rule_guard_override"}
    # Include supporting deterministic evidence only if relevant, retain LLM's
    # more cautious decision. Do not convert an unknown to a positive result.
    if llm["status"] == guard["status"]:
        known = {ev["id"] for ev in llm["evidence"]}
        # Matching labels alone do not validate a model's proposed action.
        # For exact rule findings use approved rule-engine wording; retain any
        # additional evidence but do not imply it authorizes an exception.
        return {**llm, "explanation": guard["explanation"] if llm_ids <= rule_ids else llm["explanation"],
                "next_step": guard["next_step"] if llm_ids <= rule_ids else SAFE_ACTION[llm["status"]] + " " + guard["next_step"],
                "evidence": llm["evidence"] + [ev for ev in guard["evidence"] if ev["id"] not in known],
                "verification": "llm_and_rules"}
    return safe_model_action(llm)
