"""Проверка сборки контекста TenderChat до генерации ответа."""
import argparse
import json
import os
import sys
from hashlib import sha256
from importlib.metadata import version
from math import fsum
from pathlib import Path

from . import assembly, chunks, evaluation, retrieval, vectors
from .planning import fingerprint, fit_input, plan_input, replay

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "checkpoint-2"
EXPERIMENT = ROOT / "experiment"
CACHE = ROOT / ".cache" / "tenderchat"
sys.path.insert(0, str(DATA))
import check_cases
import check_documents


def run(args):
    os.environ["HF_HUB_OFFLINE"] = "1"
    check_documents.check(DATA)
    check_cases.check(DATA, require_approved=True)
    read = check_cases.read
    plans = read(EXPERIMENT / "plans.json")
    profile = read(DATA / "profile/profile.json")
    schema = read(DATA / "profile/fields.json")
    rules = read(DATA / "profile/restrictions.json")
    entries = read(DATA / "manifest.json")["purchases"]
    ids = {f"{entry['id']}.{n}" for entry in entries for n in range(1, 4)}
    if plans.keys() != ids:
        raise ValueError("Для каждого из 18 вопросов нужен один сохранённый запрос.")
    tok = vectors.tokenizer(args.model)
    encoder = vectors.Vectors(args.model, args.cache, args.device)
    rows, counts = [], {}
    for entry in entries:
        if args.sample != "all" and str(entry["sample"]) != args.sample:
            continue
        key = entry["id"]
        pack = read(DATA / entry["file"])
        index = retrieval.Hybrid(pack, entry, tok, encoder)
        counts[key] = len(index.chunks)
        originals = {k: fingerprint(c) for k, c in index.chunks.items()}
        case = check_cases.Case.model_validate(read(DATA / "cases" / f"{key}.json"))
        for i, turn in enumerate(case.turns):
            question, history = case.dialogue_input(i)
            inputs = plan_input(key, question, history, schema, rules)
            plan = replay(fit_input(inputs, tok, assembly.BUDGET), plans[turn.id])
            ctx = assembly.assemble(index, tok, question, history, plan, schema, profile, rules)
            row = evaluation.evaluate(case, turn.id, ctx, pack, profile, rules, originals)
            rows.append(row)
            print(f"{turn.id}  {row['found']}/{row['total']}  "
                  f"{ctx['tokens_before']} → {ctx['tokens_after']} токенов",
                  *row["missing"], *row["errors"], flush=True)
    packages = [s.split("==")[0] for s in (ROOT / "requirements.txt").read_text().splitlines() if s]
    info = {
        "model": vectors.MODEL, "revision": vectors.REVISION,
        "tokenizer_sha256": vectors.TOKENIZER_SHA, "plans_sha256": fingerprint(plans),
        "python": sys.version.split()[0], "packages": {k: version(k) for k in packages},
        "chunk_tokens": chunks.LIMIT, "overlap": chunks.OVERLAP, "chunks": counts,
        "top_each": retrieval.DEPTH, "rrf_k": retrieval.RRF_K, "top_final": retrieval.TOP,
        "window": assembly.LIMIT, "reserve": assembly.RESERVE, "max_input": assembly.BUDGET,
    }
    summary = {}
    for sample in (1, 2):
        group = [r for r in rows if r["sample"] == sample]
        if not group:
            continue
        scores = [r["recall"] for r in group if r["recall"] is not None]
        mean = fsum(scores) / len(scores) if scores else None
        summary[sample] = dict(questions=len(group), scored=len(scores), macro_recall=mean,
                               passed=sum(r["passed"] for r in group),
                               found=sum(r["found"] for r in group),
                               total=sum(r["total"] for r in group))
        print(f"Набор {sample}", summary[sample])
    compact = []
    for r in rows:
        ctx = r["context"]
        item = {k: v for k, v in r.items() if k not in ("context", "expected", "evidence")}
        item.update({k: ctx[k] for k in ("tokens_before", "tokens_after", "ranks")})
        item["sources"] = [c["id"] for c in ctx["chunks"]]
        item["prompt_sha256"] = sha256(assembly.render(ctx).encode()).hexdigest()
        compact.append(item)
    args.output.mkdir(parents=True, exist_ok=True)
    result = dict(parameters=info, summary=summary, questions=compact)
    (args.output / "results.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    evaluation.report(rows, info, args.output / "report.html")
    print("Отчёт", args.output / "report.html")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=CACHE / "bge-m3")
    parser.add_argument("--cache", type=Path, default=CACHE / "vectors")
    parser.add_argument("--output", type=Path, default=CACHE / "run")
    parser.add_argument("--sample", choices=["1", "2", "all"], default="all")
    parser.add_argument("--device", choices=["auto", "mps", "cpu"], default="auto")
    parser.add_argument("--download", action="store_true", help="Только загрузить модель.")
    args = parser.parse_args()
    if args.download:
        vectors.download(args.model)
        vectors.tokenizer(args.model)
    elif not (args.model / "tokenizer.json").exists():
        parser.error("Сначала загрузите модель командой python -m tenderchat --download")
    else:
        run(args)


if __name__ == "__main__":
    main()
