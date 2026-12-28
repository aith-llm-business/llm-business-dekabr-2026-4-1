"""Квантили, полная стоимость, мощность сервера и график по JSONL-журналу."""
from __future__ import annotations

import json
import math
from copy import deepcopy
from pathlib import Path

import numpy as np

from .llm import calculate_cost, convert_provider_cost


def percentiles(values):
    values = sorted(float(value) for value in values if value is not None)
    if not values:
        return {"p50": None, "p90": None, "p95": None, "n": 0}
    return {
        **{
            key: float(np.percentile(values, int(key[1:]), method="linear"))
            for key in ("p50", "p90", "p95")
        },
        "n": len(values),
    }


def load_reviews(path: Path):
    reviews = json.loads(path.read_text(encoding="utf-8"))
    by_id = {}
    for review in reviews:
        run_id = review["run_id"]
        if run_id in by_id:
            raise ValueError(f"Повторяется разметка {run_id}.")
        if not isinstance(review.get("solved"), bool):
            raise ValueError(f"Для {run_id} нужно заполнить solved: true или false.")
        if not review.get("reviewer") or not review.get("reviewed_at"):
            raise ValueError(f"Для {run_id} укажите проверяющего и дату проверки.")
        by_id[run_id] = review
    return by_id


def _metric(group, key, tokens=False):
    usable = [row for row in group if not tokens or row.get("usage_complete")]
    values = [row.get(key) for row in usable if row.get(key) is not None]
    result = percentiles(values)
    result["missing"] = len(group) - result["n"]
    return result


def recalculate_rows(rows, config):
    """Повторно считает агрегаты и тарифные расходы, не изменяя исходный журнал."""
    configured = {model["id"]: model for model in config["models"]}
    result = deepcopy(rows)
    for row in result:
        model = configured[row["model_id"]]
        calls = row["calls"]
        for call in calls:
            if call["status"] != "ok":
                call["cost"] = None
                continue
            reported = call.get("provider_reported_cost")
            if reported is not None:
                provider_cost = convert_provider_cost(
                    reported,
                    model.get("provider_cost_currency") or call.get("provider_reported_currency"),
                    model["currency"],
                    model.get("provider_cost_conversion_rate"),
                )
                if provider_cost is not None:
                    call["cost"] = provider_cost
                    call["cost_source"] = "provider"
                    call.pop("cost_error", None)
                    continue
            elif call.get("cost_source") == "provider":
                # Старые журналы могут содержать только уже нормализованный provider cost.
                continue
            try:
                call["cost"] = calculate_cost(call, model["pricing"])
                call["cost_source"] = "tariff" if call["cost"] is not None else None
            except (TypeError, ValueError) as exc:
                call["cost"] = None
                call["cost_source"] = None
                call["cost_error"] = str(exc)
        row["call_count"] = len(calls)
        row["retries"] = sum(call["attempt"] - 1 for call in calls)
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            row[key] = sum(call.get(key) or 0 for call in calls)
        row["total_tokens"] = row["input_tokens"] + row["output_tokens"]
        row["usage_complete"] = bool(calls) and all(
            call["status"] == "ok"
            and call.get("input_tokens") is not None
            and call.get("output_tokens") is not None
            for call in calls
        )
        row["cost"] = sum(call["cost"] or 0 for call in calls) + model.get(
            "external_cost_per_run", 0
        )
        row["cost_complete"] = bool(calls) and all(call.get("cost") is not None for call in calls)
        row["currency"] = model["currency"]
    return result


def summarize_models(rows, reviews, config):
    summaries = {}
    known_ids = {row["run_id"] for row in rows}
    if set(reviews) != known_ids:
        missing = sorted(known_ids - set(reviews))
        extra = sorted(set(reviews) - known_ids)
        raise ValueError(f"Разметка не совпадает с журналом. Нет: {missing}; лишние: {extra}.")
    for model in config["models"]:
        group = [row for row in rows if row["model_id"] == model["id"]]
        if not group:
            continue
        for row in group:
            if row["status"] != "ok" and reviews[row["run_id"]]["solved"]:
                raise ValueError(f"Ошибочный запуск {row['run_id']} нельзя считать решённым.")
        solved = sum(reviews[row["run_id"]]["solved"] for row in group)
        complete_cost = all(row.get("cost_complete") for row in group)
        total_cost = sum(row["cost"] for row in group)
        cost_per_solved = total_cost / solved if complete_cost and solved else None
        expected = config["expected_monthly_solved"]
        fixed = model.get("fixed_monthly_cost", 0)
        budget = fixed + expected * cost_per_solved if cost_per_solved is not None else None
        summaries[model["id"]] = {
            "label": model.get("label", model["id"]),
            "provider": model["provider"],
            "model_version": model["model"],
            "runs": len(group),
            "solved": solved,
            "errors": sum(row["status"] != "ok" for row in group),
            "metrics": {
                "duration_ms": _metric(group, "duration_ms"),
                "input_tokens": _metric(group, "input_tokens", tokens=True),
                "output_tokens": _metric(group, "output_tokens", tokens=True),
                "total_tokens": _metric(group, "total_tokens", tokens=True),
            },
            "cost_complete": complete_cost,
            "total_cost": total_cost,
            "variable_cost_per_solved": cost_per_solved,
            "fixed_monthly_cost": fixed,
            "monthly_budget": budget,
            "full_monthly_cost_per_solved": budget / expected if budget is not None else None,
            "currency": model["currency"],
            "pricing_source_url": model.get("pricing_source_url"),
            "pricing_checked_at": model.get("pricing_checked_at"),
            "cost_incomplete_note": model.get("cost_incomplete_note"),
            "cost_basis": model.get("cost_basis"),
        }
    return summaries


def build_cost_example(rows, config):
    """Выбирает первый полный тарифный запуск и раскрывает его расчёт по вызовам."""
    configured = {model["id"]: model for model in config["models"]}
    candidates = sorted(
        (
            row for row in rows
            if row.get("status") == "ok"
            and row.get("cost_complete")
            and row.get("calls")
            and all(
                call.get("cost_source") == "tariff" and call.get("cost") is not None
                for call in row["calls"]
            )
        ),
        key=lambda row: row["run_id"],
    )
    if not candidates:
        return None
    row = candidates[0]
    model = configured[row["model_id"]]
    pricing = model["pricing"]
    calls = []
    for call in row["calls"]:
        input_tokens = call["input_tokens"]
        cached = call.get("cached_input_tokens") or 0
        output_tokens = call["output_tokens"]
        calls.append({
            "stage": call["stage"],
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "output_tokens": output_tokens,
            "regular_input_tokens": input_tokens - cached,
            "cost": calculate_cost(call, pricing),
        })
    return {
        "run_id": row["run_id"],
        "model_id": row["model_id"],
        "label": model.get("label", model["id"]),
        "calls": calls,
        "call_count": len(calls),
        "retries": row["retries"],
        "pricing_per_million": pricing,
        "external_cost": model.get("external_cost_per_run", 0),
        "total_cost": row["cost"],
        "currency": model["currency"],
    }


def summarize_server(server, models, config):
    if server.get("template"):
        raise ValueError("Сначала замените шаблонные параметры сервера измерениями и ценами.")
    source = models.get(server["source_model"])
    if not source or not source["runs"]:
        raise ValueError("Для сервера нужна измеренная доля решённых задач открытой модели.")
    success_rate = source["solved"] / source["runs"]
    seconds = server["seconds_per_full_run"]
    if success_rate <= 0 or seconds <= 0:
        raise ValueError("Нельзя оценить мощность: нет решённых задач или длительности запуска.")
    fixed_parts = {
        "amortization": server["purchase_cost"] / server["service_life_months"],
        "hosting": server.get("monthly_hosting", 0),
        "maintenance": server.get("monthly_maintenance", 0),
        "other": server.get("other_fixed_monthly", 0),
    }
    fixed = sum(fixed_parts.values())
    energy = (
        server["average_power_kw"]
        * server["electricity_price_per_kwh"]
        * seconds / 3600 / success_rate
    )
    variable = (
        energy
        + server.get("remaining_external_cost_per_solved", 0)
        + server.get("other_variable_cost_per_solved", 0)
    )
    capacity = math.floor(
        server["hours_available_per_month"] * 3600
        * server["parallel_workers"]
        * server["target_utilization"]
        * success_rate / seconds
    )
    expected = config["expected_monthly_solved"]
    budget = fixed + expected * variable if expected <= capacity else None
    result = {
        "label": server.get("label", "Собственный сервер"),
        "source_model": server["source_model"],
        "success_rate": success_rate,
        "fixed_parts": fixed_parts,
        "fixed_monthly_cost": fixed,
        "energy_variable_cost_per_solved": energy,
        "variable_cost_per_solved": variable,
        "capacity_solved_per_month": capacity,
        "monthly_budget_at_expected_load": budget,
        "full_monthly_cost_per_solved_at_expected_load": (
            budget / expected if budget is not None else None
        ),
        "expected_load_within_capacity": expected <= capacity,
        "currency": config["currency"],
        "sources": {
            key: server.get(key)
            for key in (
                "hardware_source_url", "hardware_specs_source_url", "model_source_url",
                "model_config_source_url", "vllm_source_url", "benchmark_source_url",
                "benchmark_status", "electricity_source_url", "prices_checked_at",
                "memory_assumption", "capacity_assumption", "power_assumption",
                "electricity_assumption", "fixed_cost_assumption"
            )
        },
        "intersections": [],
    }
    for model_id, model in models.items():
        api_variable = model["variable_cost_per_solved"]
        if api_variable is None:
            continue
        denominator = api_variable - variable
        if abs(denominator) < 1e-15:
            continue
        load = (fixed - model["fixed_monthly_cost"]) / denominator
        if 0 <= load <= capacity:
            result["intersections"].append({
                "api_model": model_id,
                "solved_tasks_per_month": load,
                "monthly_cost": model["fixed_monthly_cost"] + load * api_variable,
            })
    return result


def plot_costs(path: Path, models, server, config):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    expected = config["expected_monthly_solved"]
    capacity = server["capacity_solved_per_month"] if server else 0
    intersections = [x["solved_tasks_per_month"] for x in (server or {}).get("intersections", [])]
    upper = max([expected * 2, capacity * 1.1, *intersections, 1])
    figure, axis = plt.subplots(figsize=(10, 6))
    for model in models.values():
        variable = model["variable_cost_per_solved"]
        if variable is None:
            axis.plot(
                [], [], color="none",
                label=f"{model['label']} — полная стоимость неизвестна",
            )
            continue
        x = np.linspace(0, upper, 200)
        y = model["fixed_monthly_cost"] + x * variable
        axis.plot(x, y, label=model["label"])
    if server:
        x = np.linspace(0, capacity, 200)
        y = server["fixed_monthly_cost"] + x * server["variable_cost_per_solved"]
        axis.plot(x, y, linewidth=3, label=server["label"])
        axis.axvline(capacity, color="gray", linestyle=":", label="Предел мощности сервера")
        for point in server["intersections"]:
            axis.scatter(point["solved_tasks_per_month"], point["monthly_cost"], zorder=5)
    axis.axvline(expected, color="black", linestyle="--", label="Ожидаемая нагрузка")
    axis.set_xlabel("Решённые задачи в месяц")
    axis.set_ylabel(f"Полные расходы в месяц, {config['currency']}")
    axis.set_xlim(0, upper)
    axis.set_ylim(bottom=0)
    axis.grid(alpha=0.25)
    axis.legend()
    figure.tight_layout()
    figure.savefig(path, dpi=160)
    plt.close(figure)


def _number(value, digits=3):
    return "—" if value is None else f"{value:.{digits}f}"


def render_report(summary):
    lines = [
        "# TenderChat. Экономика LLM-пайплайна",
        "",
        "Отчёт сформирован только по сохранённому журналу и ручной разметке `solved`. "
        "Стоимость включает все запуски, в том числе неуспешные.",
        "",
        f"Ожидаемая нагрузка: **{summary['expected_monthly_solved']} решённых задач в месяц**. "
        f"Валюта: **{summary['currency']}**.",
    ]
    if summary.get("load_assumption"):
        lines += ["", f"**Допущение о нагрузке.** {summary['load_assumption']}"]
    lines += [
        "",
        "## Время и токены за полный запуск",
        "",
        "Квантили рассчитаны методом NumPy `linear`. При менее чем 20 измеренных запусках "
        "оценка p95 особенно неустойчива и фактически описывает область максимума.",
    ]
    for model in summary["models"].values():
        lines += [
            "",
            f"### {model['label']}",
            "",
            f"Провайдер: `{model['provider']}`; версия: `{model['model_version']}`; "
            f"запусков: {model['runs']}.",
            "",
            "| Показатель | p50 | p90 | p95 | Измерено | Пропущено |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        labels = {
            "duration_ms": "Время, с",
            "input_tokens": "Входные токены",
            "output_tokens": "Выходные токены",
            "total_tokens": "Всего токенов",
        }
        for key, label in labels.items():
            metric = model["metrics"][key]
            divisor = 1000 if key == "duration_ms" else 1
            values = [metric[p] / divisor if metric[p] is not None else None
                      for p in ("p50", "p90", "p95")]
            digits = 3 if key == "duration_ms" else 1
            lines.append(
                f"| {label} | " + " | ".join(_number(v, digits) for v in values)
                + f" | {metric['n']} | {metric['missing']} |"
            )
    lines += ["", "## Полная стоимость"]
    methodology = summary.get("pricing_methodology")
    if methodology:
        lines += ["", methodology["scope"]]
        if methodology.get("usd_rub_rate"):
            lines += [
                "",
                f"Пересчёт: {methodology['formula']} Курс ЦБ РФ на {methodology['rate_date']}: "
                f"**{methodology['usd_rub_rate']} RUB/USD** ([источник]({methodology['rate_source_url']})).",
            ]
    lines += [
        "",
        "| Модель | Запусков | Решено | Ошибок | Расходы набор | Переменные на решённую | Месячный бюджет | Полная месячная на решённую |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    pricing_notes = []
    for model in summary["models"].values():
        lines.append(
            f"| {model['label']} | {model['runs']} | {model['solved']} | {model['errors']} "
            f"| {_number(model['total_cost'])} | {_number(model['variable_cost_per_solved'])} "
            f"| {_number(model['monthly_budget'])} | {_number(model['full_monthly_cost_per_solved'])} |"
        )
        if model.get("pricing_source_url"):
            pricing_notes.append(
                f"Тариф {model['label']}: [источник]({model['pricing_source_url']}), "
                f"дата проверки: {model.get('pricing_checked_at') or 'не указана'}."
            )
        if model.get("cost_basis"):
            pricing_notes.append(f"Основа стоимости {model['label']}: {model['cost_basis']}")
        if not model["cost_complete"]:
            detail = model.get("cost_incomplete_note") or (
                "Есть вызовы без полного usage, тарифа или подтверждённой валюты provider cost."
            )
            pricing_notes.append(f"**{model['label']}: стоимость неполна.** {detail}")
    for note in pricing_notes:
        lines += ["", note]
    example = summary.get("cost_example")
    if example:
        pricing = example["pricing_per_million"]
        lines += [
            "",
            "### Пример расчёта одного запуска по журналу",
            "",
            f"Запуск `{example['run_id']}` ({example['label']}): вызовов — {example['call_count']}, "
            f"повторов — {example['retries']}. Тарифы RUB за 1 млн токенов: входные — "
            f"{pricing['input_per_million']}, кэшированные — {pricing['cached_input_per_million']}, "
            f"выходные — {pricing['output_per_million']}.",
        ]
        for call in example["calls"]:
            formula = (
                f"({call['regular_input_tokens']} × {pricing['input_per_million']} + "
                f"{call['cached_input_tokens']} × {pricing['cached_input_per_million']} + "
                f"{call['output_tokens']} × {pricing['output_per_million']}) / 1 000 000"
            )
            lines += [
                "",
                f"- `{call['stage']}`: {formula} = **{call['cost']:.12f} {example['currency']}**.",
            ]
        call_costs = " + ".join(f"{call['cost']:.12f}" for call in example["calls"])
        lines += [
            "",
            f"Итого: {call_costs} + внешние расходы {example['external_cost']} = "
            f"**{example['total_cost']:.12f} {example['currency']}** за полный запуск. "
            "В стоимость набора затем входят все такие запуски, включая неуспешные; "
            "деление на число решённых задач выполняется только на уровне всего набора.",
        ]
    server = summary.get("server")
    if server:
        lines += [
            "",
            "## Собственный сервер",
            "",
            f"Постоянные расходы: **{_number(server['fixed_monthly_cost'])} {summary['currency']}/мес**; "
            f"переменные: **{_number(server['variable_cost_per_solved'])} {summary['currency']} "
            "на решённую задачу**.",
            "",
            f"Расчётный предел: **{server['capacity_solved_per_month']} решённых задач/мес**. "
            "Линия сервера на графике заканчивается на этом пределе.",
            "",
            "| Точка пересечения с API | Задач/мес | Расходы/мес |",
            "| --- | ---: | ---: |",
        ]
        if server["intersections"]:
            for point in server["intersections"]:
                lines.append(
                    f"| {point['api_model']} | {_number(point['solved_tasks_per_month'], 1)} "
                    f"| {_number(point['monthly_cost'])} |"
                )
        else:
            lines.append("| Нет пересечения в пределах мощности | — | — |")
        sources = server["sources"]
        lines += [
            "",
            f"Сценарий: **{server['label']}**. Доля успеха источника: "
            f"**{server['success_rate']:.2%}**.",
            "",
            f"Бюджет при ожидаемой нагрузке: "
            f"**{_number(server['monthly_budget_at_expected_load'])} {summary['currency']}/мес**; "
            "полная месячная стоимость решённой задачи: "
            f"**{_number(server['full_monthly_cost_per_solved_at_expected_load'])} "
            f"{summary['currency']}**.",
        ]
        if sources.get("benchmark_status") != "measured":
            lines += [
                "",
                "**Локальный серверный сценарий не измерен на физическом GPU. Длительность, "
                "потребляемая мощность, расход памяти и предел обработки полного пайплайна "
                "являются расчётными допущениями. Опубликованный benchmark служит только "
                "внешним ориентиром и не заменяет локальный замер.**",
            ]
        for key, title in (
            ("memory_assumption", "Память"),
            ("capacity_assumption", "Предельная мощность"),
            ("power_assumption", "Мощность станции"),
            ("electricity_assumption", "Тариф электроэнергии"),
            ("fixed_cost_assumption", "Постоянные расходы"),
        ):
            if sources.get(key):
                lines += ["", f"**{title}.** {sources[key]}"]
        source_links = []
        for key, title in (
            ("model_source_url", "модель"),
            ("model_config_source_url", "конфигурация модели"),
            ("vllm_source_url", "запуск vLLM"),
            ("benchmark_source_url", "опубликованный замер GPT-OSS 20B на RTX 6000 Ada"),
            ("hardware_source_url", "оборудование и цена"),
            ("hardware_specs_source_url", "характеристики GPU"),
            ("electricity_source_url", "тариф электроэнергии"),
        ):
            if sources.get(key):
                source_links.append(f"[{title}]({sources[key]})")
        if source_links:
            lines += ["", "Источники серверного сценария: " + ", ".join(source_links) + "."]
        source_model = summary["models"].get(server["source_model"])
        if source_model and not source_model["cost_complete"]:
            lines += [
                "",
                f"**Ограничение сравнения API и сервера.** Полная стоимость "
                f"{source_model['label']} неизвестна, поэтому её линия API на графике не строится, "
                "а точка пересечения с собственным сервером и диапазон выгодности этой пары "
                "не рассчитываются. Это ограничение исходных данных, а не нулевая стоимость API. "
                "Пересечения в таблице выше относятся только к API-моделям с полной стоимостью.",
            ]
    recommendation = summary.get("pilot_recommendation")
    if recommendation:
        lines += [
            "",
            "## Выбор модели и способа запуска для пилота",
            "",
            f"**{recommendation['model_id']}, {recommendation['deployment']}.** "
            f"{recommendation['rationale']}",
        ]
        if recommendation.get("review_condition"):
            lines += ["", f"**Когда пересмотреть решение.** {recommendation['review_condition']}"]
    if summary.get("issues"):
        lines += [
            "",
            "## Ошибки и пропуски",
            "",
            "| Запуск | Модель | Статус | Этап | Usage полон | Стоимость полна |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for issue in summary["issues"]:
            error = issue.get("error") or {}
            lines.append(
                f"| {issue['run_id']} | {issue['model_id']} | {issue['status']} "
                f"| {error.get('stage', '—')} | {issue['usage_complete']} | {issue['cost_complete']} |"
            )
    lines += ["", "![График полной стоимости](costs.png)", ""]
    return "\n".join(lines)


def analyze(rows, reviews, config, server=None):
    if not rows:
        raise ValueError("Журнал пуст.")
    rows = recalculate_rows(rows, config)
    models = summarize_models(rows, reviews, config)
    return {
        "quantile_method": "numpy.percentile(method='linear')",
        "p95_reliability": "Низкая при менее чем 20 измеренных запусках на модель.",
        "expected_monthly_solved": config["expected_monthly_solved"],
        "load_assumption": config.get("load_assumption"),
        "currency": config["currency"],
        "models": models,
        "pricing_methodology": config.get("pricing_methodology"),
        "cost_example": build_cost_example(rows, config),
        "server": summarize_server(server, models, config) if server else None,
        "pilot_recommendation": config.get("pilot_recommendation"),
        "issues": [
            {
                "run_id": row["run_id"],
                "model_id": row["model_id"],
                "status": row["status"],
                "error": row.get("error"),
                "usage_complete": row["usage_complete"],
                "cost_complete": row["cost_complete"],
            }
            for row in rows
            if row["status"] != "ok" or not row["usage_complete"] or not row["cost_complete"]
        ],
    }


def write_analysis(summary, output: Path):
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    config = {
        "expected_monthly_solved": summary["expected_monthly_solved"],
        "currency": summary["currency"],
    }
    plot_costs(output / "costs.png", summary["models"], summary.get("server"), config)
    (output / "report.md").write_text(render_report(summary), encoding="utf-8")