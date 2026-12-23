"""Recalculate time/token quantiles and economics from actual checkpoint-3 logs."""
from __future__ import annotations

import argparse
import html
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from .retriever import ROOT

SERVER = ROOT / "data" / "checkpoint3_server.json"
FIELDS = ("duration_s", "input_tokens", "output_tokens", "total_tokens")


def quantile(values, fraction):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    h = (len(values) - 1) * fraction
    a, b = math.floor(h), math.ceil(h)
    return values[a] + (values[b] - values[a]) * (h - a)


def complete_sum(values):
    return sum(values) if all(v is not None for v in values) else None


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def summarize(runs, calls, metadata):
    config = metadata["config"]
    expected = {(case, model) for case in metadata["cases"] for model in config["models"]}
    observed = {(r["case_id"], r["model"]) for r in runs}
    if len(observed) != len(runs) or expected != observed:
        raise ValueError("Incomplete or duplicated experiment: run all requested cases/models first.")
    groups = defaultdict(list)
    for call in calls:
        groups[call["run_id"]].append(call)
    if set(groups) - {r["run_id"] for r in runs} - {"index_setup"}:
        raise ValueError("Orphaned API calls in journal.")
    for r in runs:
        steps = groups[r["run_id"]]
        if r["call_count"] != len(steps) or len(set(s["call_number"] for s in steps)) != len(steps):
            raise ValueError(f"Call journal mismatch: {r['run_id']}")
        tokens = complete_sum([r["input_tokens"], r["output_tokens"]])
        if r["total_tokens"] != tokens:
            raise ValueError(f"Total tokens mismatch: {r['run_id']}")
        for field in ("input_tokens", "output_tokens", "cost_usd"):
            value = complete_sum([s[field] for s in steps])
            if r[field] is None and value is None:
                continue
            if r[field] is None or value is None or not math.isclose(r[field], value, abs_tol=1e-12):
                raise ValueError(f"Run/call totals mismatch: {r['run_id']} {field}")
    setup_cost = complete_sum([s["cost_usd"] for s in groups["index_setup"]]) if groups["index_setup"] else None
    fixed = None if setup_cost is None else config["fixed_api_usd_month"] + setup_cost * config["index_rebuilds_month"]
    volume = config["monthly_tasks"]
    results = []
    for model in config["models"]:
        subset = [r for r in runs if r["model"] == model]
        solved = sum(r["solved"] for r in subset)
        costs = [r["cost_usd"] for r in subset]
        total = complete_sum(costs)
        per_task = total / solved if total is not None and solved else None
        monthly = fixed + volume * per_task if fixed is not None and per_task is not None else None
        table = {}
        for field in FIELDS:
            vals = [r[field] for r in subset]
            table[field] = {"n": sum(v is not None for v in vals), "missing": sum(v is None for v in vals),
                            **{f"p{p}": quantile(vals, p/100) for p in (50, 90, 95)}}
        results.append({"model": model, "runs": len(subset), "solved": solved,
            "outcomes": dict(Counter(r["outcome"] for r in subset)), "technical_errors": sum(r["error"] is not None for r in subset),
            "call_count": sum(r["call_count"] for r in subset), "quantiles": table,
            "known_cost_usd": sum(c["cost_usd"] for r in subset for c in groups[r["run_id"]] if c["cost_usd"] is not None),
            "missing_cost_runs": sum(c is None for c in costs), "total_cost_usd": total,
            "variable_usd_per_solved": per_task, "fixed_usd_month": fixed, "monthly_usd": monthly,
            "full_usd_per_solved": monthly / volume if monthly is not None else None,
            "cost_sources": dict(Counter(c["cost_source"] for r in subset for c in groups[r["run_id"]]))})
    return {"monthly_solved_tasks": volume, "setup_cost_usd": setup_cost, "models": results,
            "quantile_method": "linear interpolation, rank=(n-1)*p; all measured runs including errors"}


def local_scenario(runs, calls, summary, cfg):
    model = cfg["model"]
    relevant = [r for r in runs if r["model"] == model]
    ids = {r["run_id"] for r in relevant}
    solved = sum(r["solved"] for r in relevant)
    steps = [c for c in calls if c["run_id"] in ids]
    generation = [c for c in steps if c["stage"] == "generation"]
    external = [c for c in steps if c["stage"] != "generation"]
    if not solved or not generation or any(c["input_tokens"] is None or c["output_tokens"] is None for c in generation):
        return None
    external_cost = complete_sum([c["cost_usd"] for c in external])
    if external_cost is None or summary["setup_cost_usd"] is None:
        return None
    # Every attempted generation, including unsuccessful outcomes, consumes capacity.
    gpu_seconds = sum(c["input_tokens"] / cfg["planning_prefill_tok_s"] + c["output_tokens"] / cfg["planning_decode_tok_s"]
                      + cfg["generation_overhead_seconds_assumption"] for c in generation)
    # Serial full-pipeline model: external latency and measured non-API overhead included.
    external_seconds = sum(c["duration_s"] for c in external)
    non_api = sum(max(0, r["duration_s"] - sum(c["duration_s"] for c in steps if c["run_id"] == r["run_id"])) for r in relevant)
    seconds_per_solved = (gpu_seconds + external_seconds + non_api) / solved
    gpu_seconds_per_solved = gpu_seconds / solved
    if seconds_per_solved <= 0:
        return None
    hours = cfg["operating_hours_month"]
    capacity = math.floor(hours * 3600 * cfg["utilization_limit"] / seconds_per_solved)
    capex = cfg["gpu_usd"] + cfg["rest_of_system_usd_assumption"]
    monthly_hardware = capex / cfg["amortization_months"]
    idle_electricity = cfg["power_idle_kw_assumption"] * hours * cfg["electricity_usd_kwh"]
    base = next(m["fixed_usd_month"] for m in summary["models"] if m["model"] == model)
    if base is None:
        return None
    fixed = base + monthly_hardware + idle_electricity + cfg["hosting_usd_month_assumption"] + cfg["maintenance_usd_month_assumption"]
    variable_power = gpu_seconds_per_solved / 3600 * (cfg["power_active_kw_assumption"] - cfg["power_idle_kw_assumption"]) * cfg["electricity_usd_kwh"]
    variable_external = external_cost / solved
    variable = variable_power + variable_external
    intersections = []
    for m in summary["models"]:
        api_var, api_fixed = m["variable_usd_per_solved"], m["fixed_usd_month"]
        x = (fixed - api_fixed) / (api_var - variable) if api_var is not None and api_fixed is not None and api_var > variable else None
        intersections.append({"api_model": m["model"], "theoretical_break_even_tasks": x,
                              "within_capacity": x is not None and 0 <= x < capacity,
                              "profitable_integer_tasks_from": math.floor(x) + 1 if x is not None and 0 <= x < capacity else None})
    expected = summary["monthly_solved_tasks"]
    return {"config": cfg, "generation_calls": len(generation), "solved_assumed": solved,
        "max_generation_input_tokens": max(c["input_tokens"] for c in generation),
        "max_generation_total_tokens": max(c["input_tokens"] + c["output_tokens"] for c in generation),
        "serial_seconds_per_solved": seconds_per_solved, "gpu_seconds_per_solved": gpu_seconds_per_solved,
        "capacity_solved_per_month": capacity, "capex_usd": capex,
        "monthly_amortization_usd": monthly_hardware, "idle_electricity_usd_month": idle_electricity,
        "fixed_usd_month": fixed, "external_usd_per_solved": variable_external,
        "variable_electricity_usd_per_solved": variable_power, "variable_usd_per_solved": variable,
        "monthly_usd_expected_load": fixed + variable * expected if expected <= capacity else None,
        "intersections": intersections}


def fmt(x, digits=6):
    return "н/д" if x is None else f"{x:.{digits}f}"


def write_report(output, summary, local, runs, calls):
    lines = ["# Расчёт квантилей и затрат", "",
        f"Расчётная нагрузка: **{summary['monthly_solved_tasks']} решённых задач/месяц**; валюта USD.",
        "Квантили рассчитаны линейной интерполяцией (индекс (n−1)×p). При малой выборке p95 служит ориентиром.",
        f"Стоимость индексации: ${fmt(summary['setup_cost_usd'])} (одно обновление в месяц).", ""]
    for m in summary["models"]:
        lines += [f"## {m['model']}", "", f"Запусков: {m['runs']}; решено: {m['solved']}; технических ошибок: {m['technical_errors']}.",
            f"Стоимость от провайдера получена для {m['cost_sources'].get('usage.cost', 0)} вызовов, "
            f"по тарифу рассчитана для {m['cost_sources'].get('public_list_price', 0)}. "
            f"Без цены – {m['cost_sources'].get('missing', 0)}.", "",
            "| Показатель за запуск | n | Пропуски | p50 | p90 | p95 |", "|---|---:|---:|---:|---:|---:|"]
        for field, label in zip(FIELDS, ("Время, с", "Входные токены", "Выходные токены", "Всего токенов")):
            q = m["quantiles"][field]
            lines.append(f"| {label} | {q['n']} | {q['missing']} | {fmt(q['p50'], 2)} | {fmt(q['p90'], 2)} | {fmt(q['p95'], 2)} |")
        lines.append("")
    lines += ["## Стоимость", "", "| Модель | Запусков | Решено | Известные расходы, USD | Запусков с неизвестной стоимостью | Всего, USD | Переменные на решённую задачу, USD | Бюджет/мес, USD | Полные на решённую задачу, USD |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for m in summary["models"]:
        lines.append(f"| {m['model']} | {m['runs']} | {m['solved']} | {fmt(m['known_cost_usd'])} | {m['missing_cost_runs']} | {fmt(m['total_cost_usd'])} | {fmt(m['variable_usd_per_solved'])} | {fmt(m['monthly_usd'])} | {fmt(m['full_usd_per_solved'])} |")
    lines += ["", "Стоимость решения = затраты на все попытки / количество решений. При неполных данных о стоимости итог обозначен «н/д»."]
    example = next((r for r in runs if r["cost_usd"] is not None and r["call_count"] > 0), None)
    if example:
        lines += ["", f"### Пример расчёта – {example['case_id']}, {example['model']}", "",
                  "| Шаг | Модель | Вход | Выход | Из кэша, токенов | Стоимость, USD | Основание |",
                  "|---|---|---:|---:|---:|---:|---|"]
        for c in sorted((c for c in calls if c["run_id"] == example["run_id"]), key=lambda c: c["call_number"]):
            lines.append(f"| {c['stage']} | {c['requested_model']} | {c['input_tokens']} | {c['output_tokens']} | {c['cached_input_tokens']} | {fmt(c['cost_usd'], 10)} | {c['cost_source']} |")
        lines += ["", f"Сумма затрат всех вызовов = **${fmt(example['cost_usd'], 10)}**. Стоимость по публичному тарифу = (обычный вход × тариф входа + чтение кэша × тариф чтения + запись кэша × тариф записи + выход × тариф выхода)/1 000 000. Источники тарифов – в [конфигурации эксперимента](../../data/checkpoint3_config.json)."]
    if local:
        lines += ["", "## Собственный сервер", "",
            f"Предел: **{local['capacity_solved_per_month']} решённых задач/мес.** при {fmt(local['serial_seconds_per_solved'], 2)} с на решённую задачу с учётом неудачных попыток.",
            f"Максимальный вход генератора: {local['max_generation_input_tokens']} токенов; максимум вход+выход: {local['max_generation_total_tokens']}.",
            f"Покупка: ${local['capex_usd']:.2f}; постоянные: ${local['fixed_usd_month']:.2f}/мес; переменные: ${local['variable_usd_per_solved']:.6f}/решённую задачу (включая оставшийся внешний RAG).",
            f"Бюджет при расчётной нагрузке: ${fmt(local['monthly_usd_expected_load'], 2)}.", "",
            "| API | Теоретическое пересечение, задач/мес | В пределах мощности? |", "|---|---:|---|"]
        for c in local["intersections"]:
            lines.append(f"| {c['api_model']} | {fmt(c['theoretical_break_even_tasks'], 1) if c['theoretical_break_even_tasks'] is not None else 'нет пересечения'} | {'да' if c['within_capacity'] else 'нет'} |")
        lines += ["", "Расчёт сервера ограничен его пропускной способностью. Параметры и источники – в [конфигурации сервера](../../data/checkpoint3_server.json)."]
    else:
        lines += ["", "Недостаточно данных по вызовам, токенам или стоимости для расчёта сервера."]
    output.write_text("\n".join(lines)+"\n", encoding="utf-8")


def plot_svg(path, summary, local):
    """Editable vector graph; render only if all workload costs are known."""
    models = summary["models"]
    if not local or any(m["variable_usd_per_solved"] is None or m["fixed_usd_month"] is None for m in models):
        return False
    capacity = local["capacity_solved_per_month"]
    expected = summary["monthly_solved_tasks"]
    xmax = max(capacity*1.15, expected*1.5, 1)
    ys = [m["fixed_usd_month"]+m["variable_usd_per_solved"]*xmax for m in models]
    ymax = max(*ys, local["fixed_usd_month"]+local["variable_usd_per_solved"]*capacity, 1)*1.17
    A, B, W, H = 105, 80, 810, 430
    def xy(x,y): return A+x/xmax*W, B+H-y/ymax*H
    def line(x1,y1,x2,y2,color="#bac7d1",dash="",width=1):
        return f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" stroke="{color}" stroke-width="{width}" {dash}/>'
    def label(x,y,t,anchor="start",size=13,color="#23374a"):
        return f'<text x="{x:.2f}" y="{y:.2f}" text-anchor="{anchor}" font-size="{size}" fill="{color}">{html.escape(str(t))}</text>'
    legend_rows=math.ceil((len(models)+1)/2)
    height=630+legend_rows*30
    parts=[f'<svg xmlns="http://www.w3.org/2000/svg" width="1050" height="{height}" viewBox="0 0 1050 {height}" font-family="Arial, sans-serif">', f'<rect width="1050" height="{height}" fill="#ffffff"/>', label(A,35,"Полные месячные расходы: API и собственный сервер",size=22)]
    for i in range(6):
        x=xmax*i/5; xx,yy=xy(x,0)
        parts.extend([line(xx,B,xx,B+H), label(xx,B+H+24,f"{x:,.0f}","middle")])
        y=ymax*i/5; xx,yy=xy(0,y)
        parts.extend([line(A,yy,A+W,yy),label(A-8,yy+4,f"${y:,.1f}","end")])
    parts += [label(A,B-16,"USD/месяц"), label(A+W,B+H+52,"Решённые задачи в месяц","end",15)]
    colors=["#1769aa","#008571","#7358ae","#a6539b","#9a730d","#1d8fb0","#4f772d","#8c564b","#385da8","#cc6699","#4c7889","#966cb1","#b8860b","#45673c","#5a5051"]
    server_color="#d44d21"
    for i,m in enumerate(models):
        c=colors[i % len(colors)]
        x1,y1=xy(0,m["fixed_usd_month"]); x2,y2=xy(xmax,m["fixed_usd_month"]+m["variable_usd_per_solved"]*xmax)
        parts += [line(x1,y1,x2,y2,c,width=3),line(A+(i%2)*405,590+(i//2)*30,A+(i%2)*405+28,590+(i//2)*30,c,width=3),label(A+(i%2)*405+35,594+(i//2)*30,m["model"]+f" (${m['monthly_usd']:.2f}/мес при {expected})")]
    x1,y1=xy(0,local["fixed_usd_month"]); x2,y2=xy(capacity,local["fixed_usd_month"]+local["variable_usd_per_solved"]*capacity)
    i=len(models); lx=A+(i%2)*405; ly=590+(i//2)*30
    parts += [line(x1,y1,x2,y2,server_color,width=3),line(lx,ly,lx+28,ly,server_color,width=3),label(lx+35,ly+4,"Свой сервер GPT-OSS 20B"+(f" (${local['monthly_usd_expected_load']:.2f}/мес при {expected})" if local["monthly_usd_expected_load"] is not None else ""))]
    for x,t,c in ((expected,"Пилот", "#405a68"),(capacity,"Предел",server_color)):
        xx,_=xy(x,0); parts += [line(xx,B,xx,B+H,c,'stroke-dasharray="6 5"',2),label(xx-4 if x==capacity else xx+4,B+15,f"{t}: {x:,}","end" if x==capacity else "start",11,c)]
    # Display API differences in the gap between the server and API curves.
    if (len(models) <= 5 and max(ys) < 0.18*ymax
            and local["fixed_usd_month"] > 0.75*ymax
            and expected < 0.18*xmax and capacity > 0.82*xmax):
        parts += ['<rect x="255" y="207" width="505" height="185" rx="8" fill="white" stroke="#bac7d1"/>',
                  label(275,232,f"Расходы API при {expected:,} решениях в месяц, USD",size=15)]
        peak = max(m["monthly_usd"] for m in models) or 1
        for j,i in enumerate(sorted(range(len(models)), key=lambda k: models[k]["monthly_usd"])):
            m = models[i]
            y = 258 + j*28
            parts += [label(275,y,m["model"]), line(478,y-4,478+190*m["monthly_usd"]/peak,y-4,colors[i],width=10),
                      label(739,y,fmt(m["monthly_usd"],4),"end")]
    for obj in local["intersections"]:
        if obj["within_capacity"]:
            x=obj["theoretical_break_even_tasks"]; xx,yy=xy(x,local["fixed_usd_month"]+x*local["variable_usd_per_solved"])
            parts += [f'<circle cx="{xx:.2f}" cy="{yy:.2f}" r="5" fill="#d44d21"/>',label(xx+7,yy-7,f"{x:,.0f}",size=12)]
    if not any(obj["within_capacity"] for obj in local["intersections"]):
        parts += [label(A,height-25,"В пределах мощности одного сервера ни одна линия API не пересекается с линией сервера.",size=13)]
    parts.append('</svg>'); path.write_text("\n".join(parts),encoding="utf-8"); return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal",type=Path)
    args=parser.parse_args()
    path=args.journal
    runs=read_jsonl(path/"runs.jsonl"); calls=read_jsonl(path/"calls.jsonl"); metadata=read_jsonl(path/"metadata.jsonl")[0]
    summary=summarize(runs,calls,metadata)
    screening = metadata["cases"] == metadata["config"].get("screening_cases")
    local = None if screening else local_scenario(
        runs, calls, summary, json.loads(SERVER.read_text(encoding="utf-8"))
    )
    summary["local_server"]=local
    (path/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    if screening:
        print("Screening: created summary.json")
        return
    write_report(path/"report.md",summary,local,runs,calls)
    print("Created summary.json and report.md; graph:",plot_svg(path/"economics.svg",summary,local))


if __name__=="__main__": main()
