"""Полный диалоговый запуск чекпоинта 3 с устойчивым JSONL-журналом."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import ValidationError

from .. import assembly
from ..planning import Plan, fingerprint, fit_input, plan_input
from .llm import OpenAIClient, calculate_cost, convert_provider_cost

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "checkpoint-2"
DEFAULT_API_JOURNAL = ROOT / ".cache" / "tenderchat" / "checkpoint-3" / "runs.jsonl"
sys.path.insert(0, str(DATA))
import check_cases  # noqa: E402


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_new(path: Path, data):
    if path.exists():
        raise FileExistsError(f"Файл уже существует: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validate_config(config: dict, allow_template=False):
    if config.get("template") and not allow_template:
        raise ValueError("Это шаблон. Скопируйте его и задайте реальные модели и тарифы.")
    if not config.get("currency") or config.get("expected_monthly_solved", 0) <= 0:
        raise ValueError("Задайте валюту и положительную ожидаемую месячную нагрузку.")
    models = config.get("models", [])
    if not models:
        raise ValueError("В конфигурации нет моделей.")
    ids = [m.get("id", "") for m in models]
    if len(ids) != len(set(ids)) or any(not re.fullmatch(r"[\w.-]+", key) for key in ids):
        raise ValueError("Идентификаторы моделей должны быть уникальными и безопасными для run_id.")
    for model in models:
        for key in ("provider", "model", "base_url", "api_key_env", "pricing"):
            if not model.get(key):
                raise ValueError(f"Модель {model.get('id')}: не задано поле {key}.")
        if model.get("currency") != config["currency"]:
            raise ValueError("Все тарифы должны быть выражены в общей валюте конфигурации.")
        if model.get("max_attempts", 1) < 1:
            raise ValueError("max_attempts должен быть не меньше единицы.")
        pricing = model["pricing"]
        for key in ("input_per_million", "output_per_million"):
            if pricing.get(key) is None or pricing[key] < 0:
                raise ValueError(f"Модель {model['id']}: проверьте тариф {key}.")
        cached = pricing.get("cached_input_per_million")
        if cached is not None and cached < 0:
            raise ValueError("Тариф кэшированных токенов не может быть отрицательным.")


def load_config(path: Path, allow_template=False):
    config = read_json(path)
    validate_config(config, allow_template=allow_template)
    return config


def _safe_error(exc: BaseException, model: dict):
    message = str(exc)
    key = os.environ.get(model["api_key_env"])
    if key:
        message = message.replace(key, "[скрыто]")
    return f"{type(exc).__name__}: {message}"[:1000]


class CallFailure(RuntimeError):
    def __init__(self, calls, cause):
        super().__init__(str(cause))
        self.calls = calls
        self.cause = cause


def invoke(client, model: dict, stage: str, prompt: str, sleep=time.sleep):
    """Все явные попытки попадают в журнал, включая неуспешные."""
    calls = []
    attempts = model.get("max_attempts", 1)
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        record = {
            "stage": stage,
            "attempt": attempt,
            "prompt_sha256": sha256(prompt.encode()).hexdigest(),
        }
        try:
            result = client.complete(prompt, stage)
        except Exception as exc:
            record.update(
                status="error",
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                input_tokens=None,
                cached_input_tokens=None,
                output_tokens=None,
                cost=None,
                cost_source=None,
                error=_safe_error(exc, model),
            )
            calls.append(record)
            if attempt < attempts:
                sleep(model.get("retry_backoff_seconds", 1) * 2 ** (attempt - 1))
            else:
                raise CallFailure(calls, exc) from exc
        else:
            record["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
            record.update(result.usage)
            cost = convert_provider_cost(
                result.provider_cost,
                result.provider_cost_currency,
                model["currency"],
                model.get("provider_cost_conversion_rate"),
            )
            source = "provider" if cost is not None else "tariff"
            cost_error = None
            if cost is None:
                try:
                    cost = calculate_cost(result.usage, model["pricing"])
                except (TypeError, ValueError) as exc:
                    cost_error = str(exc)
            if cost is None and cost_error is None:
                cost_error = "Недостаточно данных usage или тарифа для расчёта стоимости."
            record.update(
                status="ok",
                request_id=result.request_id,
                provider_reported_cost=result.provider_cost,
                provider_reported_currency=result.provider_cost_currency,
                cost=cost,
                cost_source=source if cost is not None else None,
            )
            if cost_error:
                record["cost_error"] = cost_error
            calls.append(record)
            return result, calls
    raise AssertionError("Недостижимый цикл повторов.")


def _new_row(model: dict, turn_id: str, purchase: str):
    return {
        "run_id": f"{model['id']}:{turn_id}",
        "case_id": turn_id,
        "purchase": purchase,
        "model_id": model["id"],
        "provider": model["provider"],
        "model_version": model["model"],
        "config_sha256": fingerprint(model),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "error",
        "error": None,
        "calls": [],
        "plan": None,
        "context": None,
        "answer": None,
    }


def _finish(row, model, calls, started):
    row["calls"] = calls
    row["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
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
    external = model.get("external_cost_per_run", 0)
    row["cost"] = sum(call["cost"] or 0 for call in calls) + external
    row["currency"] = model["currency"]
    row["cost_complete"] = bool(calls) and all(call.get("cost") is not None for call in calls)
    return row


def run_case(case, turn_index, index, tokenizer, schema, profile, rules, client, model):
    """Один вопрос — два вызова LLM, локальный поиск и один полный замер."""
    turn = case.turns[turn_index]
    row = _new_row(model, turn.id, case.purchase)
    calls = []
    stage = "prepare"
    started = time.perf_counter()
    try:
        question, history = case.dialogue_input(turn_index)
        data = plan_input(case.purchase, question, history, schema, rules)
        fitted = fit_input(data, tokenizer, assembly.BUDGET)
        prompt = json.dumps(fitted, ensure_ascii=False, indent=2)
        stage = "plan"
        try:
            planned, current = invoke(client, model, "plan", prompt)
            calls.extend(current)
        except CallFailure as exc:
            calls.extend(exc.calls)
            raise exc.cause
        plan = Plan.model_validate_json(planned.text)
        row["plan"] = plan.model_dump()
        stage = "retrieval"
        context = assembly.assemble(
            index, tokenizer, question, history, plan, schema, profile, rules
        )
        answer_prompt = assembly.render(context)
        row["context"] = {
            "tokens_before": context["tokens_before"],
            "tokens_after": context["tokens_after"],
            "sources": [chunk["id"] for chunk in context["chunks"]],
            "errors": context["errors"],
            "prompt_sha256": sha256(answer_prompt.encode()).hexdigest(),
        }
        stage = "answer"
        try:
            answered, current = invoke(client, model, "answer", answer_prompt)
            calls.extend(current)
        except CallFailure as exc:
            calls.extend(exc.calls)
            raise exc.cause
        row["answer"] = answered.text
        if not answered.text.strip():
            raise ValueError("Модель вернула пустой финальный ответ.")
        row["status"] = "ok"
    except Exception as exc:
        row["status"] = "invalid_plan" if stage == "plan" and isinstance(
            exc, (ValidationError, json.JSONDecodeError)
        ) else "error"
        row["error"] = {"stage": stage, "message": _safe_error(exc, model)}
    return _finish(row, model, calls, started)


def prepare_criteria(output: Path):
    entries = read_json(DATA / "manifest.json")["purchases"]
    criteria = []
    for entry in entries:
        case = check_cases.Case.model_validate(
            check_cases.read(DATA / "cases" / f"{entry['id']}.json")
        )
        for turn in case.turns:
            expected = case.expected[turn.id]
            criteria.append({
                "case_id": turn.id,
                "purchase": case.purchase,
                "case_type": expected.case_type,
                "question": turn.question,
                "expected_summary": expected.summary,
                "success_condition": (
                    "Вывод соответствует expected_summary; нужные документальные утверждения "
                    "подкреплены источниками из контекста; пробелы и противоречия не скрыты; "
                    "при недостатке данных запрошено уточнение вместо выдуманного ответа."
                ),
            })
    if len(criteria) != 18:
        raise ValueError("Ожидалось 18 критериев по набору чекпоинта 2.")
    write_new(output, {
        "criteria_version": 1,
        "source": "data/checkpoint-2",
        "not_for_prompt": True,
        "cases": criteria,
    })


def read_jsonl(path: Path):
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    ids = [row["run_id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("В журнале повторяется run_id. Не объединяйте прогоны неявно.")
    return rows


def create_review_template(runs: Path, output: Path):
    rows = read_jsonl(runs)
    if not rows:
        raise ValueError("Журнал пуст: сначала выполните измеренные запуски.")
    write_new(output, [
        {
            "run_id": row["run_id"],
            "case_id": row["case_id"],
            "model_id": row["model_id"],
            "solved": None,
            "notes": "",
            "reviewer": "",
            "reviewed_at": "",
        }
        for row in rows
    ])


def _append(path: Path, row: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def is_loopback_base_url(url: str) -> bool:
    """Разрешает только literal loopback IP без DNS, credentials и лишних URL-частей."""
    try:
        parsed = urlsplit(url)
        address = ipaddress.ip_address(parsed.hostname or "")
        # Обращение к port также отсекает некорректные порты и порты вне диапазона.
        parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and address.is_loopback
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def authorize_run(models, output, allow_paid_run=False, allow_local_run=False):
    """Разделяет платные внешние вызовы и бесплатный вызов локального endpoint."""
    if allow_paid_run and allow_local_run:
        raise ValueError("Флаги --allow-paid-run и --allow-local-run несовместимы.")
    if allow_local_run:
        if output.resolve() == DEFAULT_API_JOURNAL.resolve():
            raise ValueError("Для локального запуска нужен отдельный журнал, не runs.jsonl.")
        for model in models:
            if model["id"] == "open-weight":
                raise ValueError("Локальный запуск не должен использовать run_id=open-weight:*.")
            if not is_loopback_base_url(model["base_url"]):
                raise ValueError(
                    f"Модель {model['id']}: --allow-local-run разрешает только "
                    "literal loopback IP в base_url."
                )
        return "local"
    if not allow_paid_run:
        raise ValueError(
            "Запуск заблокирован. Для платных вызовов добавьте --allow-paid-run; "
            "для локального loopback endpoint — --allow-local-run."
        )
    if any(is_loopback_base_url(model["base_url"]) for model in models):
        raise ValueError("Для loopback endpoint используйте --allow-local-run, не платный флаг.")
    return "paid"


def validate_local_journal(rows, models):
    """Не даёт дописать локальные результаты в журнал других моделей."""
    allowed = {model["id"] for model in models}
    foreign = sorted({row.get("model_id", "") for row in rows} - allowed)
    if foreign:
        raise ValueError(
            f"Локальный журнал содержит другие model_id: {foreign}. Используйте отдельный файл."
        )


def measurement_marker(event, model_id, planned_runs, started=None, completed_runs=None):
    """Печатает границу локального измерения без данных запросов и секретов."""
    now = time.perf_counter()
    record = {
        "record_type": "measurement_marker",
        "event": event,
        "model_id": model_id,
        "planned_runs": planned_runs,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "monotonic_seconds": round(now, 6),
    }
    if started is not None:
        record["elapsed_seconds"] = round(now - started, 6)
    if completed_runs is not None:
        record["completed_runs"] = completed_runs
        record["status"] = "complete" if completed_runs == planned_runs else "incomplete"
    print(json.dumps(record, ensure_ascii=False), flush=True)


def run_benchmark(args):
    config = load_config(args.config)
    selected_names = getattr(args, "models", None)
    models = [m for m in config["models"] if not selected_names or m["id"] in selected_names]
    unknown_models = set(selected_names or []) - {m["id"] for m in config["models"]}
    if unknown_models:
        raise ValueError(f"Неизвестные модели: {sorted(unknown_models)}")
    if not models:
        raise ValueError("Не выбрано ни одной модели.")
    local = getattr(args, "allow_local_run", False)
    authorize_run(models, getattr(args, "output", DEFAULT_API_JOURNAL),
                  getattr(args, "allow_paid_run", False), local)
    os.environ["HF_HUB_OFFLINE"] = "1"
    check_documents = __import__("check_documents")
    check_documents.check(DATA)
    check_cases.check(DATA, require_approved=True)
    profile = check_cases.read(DATA / "profile/profile.json")
    schema = check_cases.read(DATA / "profile/fields.json")
    rules = check_cases.read(DATA / "profile/restrictions.json")
    entries = check_cases.read(DATA / "manifest.json")["purchases"]
    cases = {}
    for entry in entries:
        case = check_cases.Case.model_validate(
            check_cases.read(DATA / "cases" / f"{entry['id']}.json")
        )
        for i, turn in enumerate(case.turns):
            cases[turn.id] = (entry, case, i)
    selected_ids = set(args.cases or cases)
    unknown = selected_ids - cases.keys()
    if unknown:
        raise ValueError(f"Неизвестные вопросы: {sorted(unknown)}")
    rows = read_jsonl(args.output)
    if local:
        validate_local_journal(rows, models)
    done = {row["run_id"] for row in rows}
    needed = {
        cases[key][1].purchase
        for model in models
        for key in selected_ids
        if f"{model['id']}:{key}" not in done
    }
    if not needed:
        print("Все выбранные запуски уже есть в журнале.")
        return
    from .. import retrieval, vectors

    tokenizer = vectors.tokenizer(args.model)
    encoder = vectors.Vectors(args.model, args.cache, args.device)
    indexes = {}
    for entry in entries:
        if entry["id"] in needed:
            pack = check_cases.read(DATA / entry["file"])
            indexes[entry["id"]] = retrieval.Hybrid(pack, entry, tokenizer, encoder)
    for model in models:
        pending = sorted(key for key in selected_ids if f"{model['id']}:{key}" not in done)
        if not pending:
            continue
        completed = 0
        started = time.perf_counter() if local else None
        if local:
            measurement_marker("measurement_start", model["id"], len(pending))
        try:
            client = OpenAIClient(model)
            for key in pending:
                row_id = f"{model['id']}:{key}"
                if row_id in done:
                    continue
                entry, case, i = cases[key]
                row = run_case(case, i, indexes[entry["id"]], tokenizer, schema, profile, rules,
                               client, model)
                _append(args.output, row)
                done.add(row_id)
                completed += 1
                print(f"{row_id}: {row['status']}, {row['duration_ms'] / 1000:.3f} с", flush=True)
        finally:
            if local:
                measurement_marker(
                    "measurement_end", model["id"], len(pending),
                    started=started, completed_runs=completed,
                )