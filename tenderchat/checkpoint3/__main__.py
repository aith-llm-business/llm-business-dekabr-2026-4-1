"""Команды подготовки, измеренного прогона и пересчёта третьего чекпоинта."""
import argparse
import json
from pathlib import Path

from .analysis import analyze, load_reviews, write_analysis
from .runner import (
    DEFAULT_API_JOURNAL,
    ROOT,
    create_review_template,
    load_config,
    prepare_criteria,
    read_jsonl,
    run_benchmark,
)

EXPERIMENT = ROOT / "experiment" / "checkpoint-3"


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="Проверить конфигурацию и критерии без сети.")
    validate.add_argument("--config", type=Path, default=EXPERIMENT / "config.example.json")
    validate.add_argument("--criteria", type=Path, default=EXPERIMENT / "success-criteria.json")

    prepare = commands.add_parser("prepare-criteria", help="Зафиксировать критерии до прогона.")
    prepare.add_argument("--output", type=Path, default=EXPERIMENT / "success-criteria.json")

    run = commands.add_parser("run", help="Выполнить полный прогон с вызовами API.")
    run.add_argument("--config", type=Path, default=EXPERIMENT / "config.json")
    run.add_argument("--output", type=Path, default=DEFAULT_API_JOURNAL)
    run.add_argument("--models", nargs="+", help="Идентификаторы моделей из конфигурации.")
    run.add_argument("--cases", nargs="+", help="Номера вопросов, например 15.1 15.2.")
    run.add_argument("--model", type=Path, default=ROOT / ".cache" / "tenderchat" / "bge-m3")
    run.add_argument("--cache", type=Path, default=ROOT / ".cache" / "tenderchat" / "vectors")
    run.add_argument("--device", choices=["auto", "mps", "cpu"], default="auto")
    safety = run.add_mutually_exclusive_group()
    safety.add_argument("--allow-paid-run", action="store_true",
                        help="Явно разрешить платные вызовы внешних API.")
    safety.add_argument("--allow-local-run", action="store_true",
                        help="Разрешить только literal loopback endpoint и отдельный журнал.")

    review = commands.add_parser("review-template", help="Создать форму ручной разметки ответов.")
    review.add_argument("--runs", type=Path, required=True)
    review.add_argument("--output", type=Path, required=True)

    calculate = commands.add_parser("analyze", help="Пересчитать показатели по журналу без сети.")
    calculate.add_argument("--config", type=Path, default=EXPERIMENT / "config.json")
    calculate.add_argument("--runs", type=Path, required=True)
    calculate.add_argument("--reviews", type=Path, required=True)
    calculate.add_argument("--server", type=Path)
    calculate.add_argument("--output", type=Path, required=True)
    return result


def main():
    command = parser()
    args = command.parse_args()
    try:
        if args.command == "validate":
            config = load_config(args.config, allow_template=True)
            criteria = json.loads(args.criteria.read_text(encoding="utf-8"))
            ids = [case["case_id"] for case in criteria["cases"]]
            if len(ids) != 18 or len(ids) != len(set(ids)) or not criteria.get("not_for_prompt"):
                raise ValueError("Нужны 18 уникальных критериев с признаком not_for_prompt.")
            print(f"Конфигурация: {len(config['models'])} моделей; критериев: {len(ids)}. API не вызывался.")
        elif args.command == "prepare-criteria":
            prepare_criteria(args.output)
            print(f"Критерии сохранены: {args.output}")
        elif args.command == "run":
            run_benchmark(args)
        elif args.command == "review-template":
            create_review_template(args.runs, args.output)
            print(f"Форма проверки сохранена: {args.output}")
        elif args.command == "analyze":
            config = load_config(args.config)
            rows = read_jsonl(args.runs)
            reviews = load_reviews(args.reviews)
            server = json.loads(args.server.read_text(encoding="utf-8")) if args.server else None
            summary = analyze(rows, reviews, config, server)
            write_analysis(summary, args.output)
            print(f"Расчёты и график сохранены: {args.output}")
    except (ValueError, FileExistsError, KeyError, json.JSONDecodeError) as exc:
        command.error(str(exc))


if __name__ == "__main__":
    main()