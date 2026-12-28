"""Сверка итогового контекста с эталоном и автономный отчёт чекпоинта 2."""

import json
import re
from collections import defaultdict
from html import escape
from math import fsum
from pathlib import Path

from .assembly import BUDGET, render
from .planning import fingerprint


def _address(location):
    return json.dumps(location, sort_keys=True, ensure_ascii=False)


def _sources(doc):
    """Индекс исходного текста. У длинной ячейки Word несколько абзацев."""
    for p in doc.get("paragraphs", []):
        yield ("p", p["p"]), p["text"]
    for table in doc.get("tables", []):
        for row in table["rows"]:
            for c in row["cells"]:
                key = ("table", table["table"], c["address"])
                if "text" in c:
                    yield (*key, None), c["text"]
                for p in c.get("paragraphs", []):
                    yield (*key, p["p"]), p["text"]
    for sheet in doc.get("sheets", []):
        for row in sheet["rows"]:
            for c in row["cells"]:
                yield ("sheet", sheet["sheet"], c["address"]), str(c["value"])
    for name, key, attr in (("footnotes", "footnote", "id"), ("headers", "header", "part")):
        for record in doc.get(name, []):
            yield (key, record[attr]), record["text"]
    for i, figure in enumerate(doc.get("figures", []), 1):
        yield ("figure", i), figure["text"]


def _key(loc):
    for name in ("figure", "footnote", "header"):
        if name in loc:
            return name, loc[name]
    if "table" in loc:
        return "table", loc["table"], loc["cell"], loc.get("p")
    if "sheet" in loc:
        return "sheet", loc["sheet"], loc["cell"]
    return "p", loc.get("p")


def _covered(original, parts, quote):
    """Объединяем интервалы одного источника независимо от порядка поиска."""
    if any(quote in part for part in parts):
        return True
    intervals = []
    for part in parts:
        pos = original.find(part)
        # При неоднозначной позиции обрывка нельзя восстановить границы цитаты.
        if pos >= 0 and original.find(part, pos + 1) == -1:
            intervals.append((pos, pos + len(part)))
    start = end = 0
    for left, right in sorted(intervals):
        if left > end:
            start = left
        end = max(end, right)
        if quote in original[start:end]:
            return True
    return False


class _Documents:
    def __init__(self, pack, context, errors, originals):
        docs = {doc["id"]: doc for doc in pack["documents"]}
        self.originals = {}
        self.parts = defaultdict(set)
        for chunk in context["chunks"]:
            code = chunk["document"]
            doc = docs.get(code)
            if (chunk["purchase"] != pack["purchase"] or not doc
                    or chunk["revision"] != doc["revision_sha256"] or chunk["path"] != doc["path"]):
                errors.append(f"Посторонний источник или другая редакция {code}.")
                continue
            if originals is not None and originals.get(chunk["id"]) != fingerprint(chunk):
                errors.append(f"Содержимое фрагмента {chunk['id']} изменилось после разбиения.")
                continue
            if code not in self.originals:
                self.originals[code] = dict(_sources(doc))
            for part in chunk["parts"]:
                loc, text = part["location"], part["text"]
                original = self.originals[code].get(_key(loc))
                if (original is None or text not in original or text not in chunk["text"]
                        or any(h["text"] not in chunk["text"] for h in loc.get("headers", []))):
                    errors.append(f"Текст фрагмента {chunk['id']} расходится с источником {code}.")
                    continue
                if text:
                    self.parts[code, chunk["revision"], _address(loc)].add(text)

    def contains(self, code, revision, loc, quote):
        parts = self.parts.get((code, revision, _address(loc)))
        return bool(parts) and _covered(self.originals[code][_key(loc)], parts, quote)

    def full_cell(self, source, items):
        """Сверяем всю ячейку, включая абзацы, которых нет в коротких цитатах."""
        for item in items:
            if item.kind != "document":
                continue
            for src in item.sources():
                for part in (src, *src.also):
                    loc = part.location
                    if "cell" not in loc:
                        continue
                    area = loc.get("sheet") or f"таблица {loc.get('table')}"
                    if source != f"{src.document}/{area}/{loc['cell']}":
                        continue
                    cell_key = _key(loc)[:3]
                    cell = self.originals.get(src.document, {})
                    texts = [(k, v) for k, v in cell.items() if k[:3] == cell_key and v]
                    return bool(texts) and all(self.contains(
                        src.document, src.revision,
                        dict(loc, p=k[3]) if len(k) == 4 and k[3] is not None else loc,
                        text,
                    ) for k, text in texts)
        return False


def _profile(actual, profile, expected, errors):
    """Проверяем все переданные значения. Строки связываем по коду, а не по позиции."""
    source = {**profile["fields"], **profile["characteristics"]}
    fields = actual["fields"]
    used = set(fields)
    rows = {}
    for key, value in fields.items():
        if key not in source or value != source[key]:
            errors.append(f"Поле {key} расходится с профилем.")
    for table, records in actual["tables"].items():
        originals = profile["tables"].get(table, [])
        id_key = f"{table}.id"
        for record in records:
            used.update(record)
            row_id = record.get(id_key, {}).get("value")
            if not any(all(k in ref and ref[k] == v for k, v in record.items())
                       for ref in originals):
                errors.append(f"Строка {table} {row_id or ''} расходится с профилем.")
            if row_id is not None:
                if (table, row_id) in rows:
                    errors.append(f"Код {row_id} в таблице {table} повторяется.")
                rows[table, row_id] = record
    extra = sorted(used.difference(expected.allowed_profile))
    if extra:
        errors.append("Лишние поля профиля " + ", ".join(extra) + ".")
    required = {k: v.model_dump() for k, v in expected.completeness.items()}
    for key in sorted(required.keys() | actual["completeness"].keys()):
        if key not in required or actual["completeness"].get(key) != required[key]:
            errors.append(f"Проверьте признак полноты списка {key} и время его изменения.")
    return rows


def evaluate(case, turn_id: str, context: dict, pack: dict, profile: dict, rules: dict,
             originals=None) -> dict:
    """Учитываем только данные, оставшиеся после сокращения до лимита."""
    expected = case.expected[turn_id]
    evidence = {k: case.evidence[k] for k in expected.required}
    errors = list(context["errors"])
    index = next(i for i, turn in enumerate(case.turns) if turn.id == turn_id)
    question, history = case.dialogue_input(index)
    actual_history = [tuple(pair) for pair in context["history"]]
    if case.purchase != pack["purchase"] or case.purchase != context["purchase"]:
        errors.append("Закупка в контексте не совпадает с выбранной.")
    if context["question"] != question or not context["query"].strip():
        errors.append("Не сохранён исходный вопрос или поисковый запрос.")
    if ((actual_history and actual_history != history[-len(actual_history):])
            or (context["tokens_before"] <= BUDGET and actual_history != history)):
        errors.append("Нарушена последовательность реплик выбранной закупки.")
    if context["tokens_after"] > BUDGET:
        errors.append("Размер запроса превышает 7 168 токенов.")
    if len(context["chunks"]) > 5:
        errors.append("В контексте более пяти фрагментов.")
    docs = _Documents(pack, context, errors, originals)
    actual = context["profile"]
    rows = _profile(actual, profile, expected, errors)
    allowed_rules = {r["id"]: r for r in rules["rules"]}
    restrictions = {}
    required_rules = {item.rule_id for item in evidence.values() if item.kind == "restriction"}
    for rule in context["restrictions"]:
        if rule["id"] not in required_rules:
            errors.append(f"Лишнее ограничение {rule['id']}.")
        if rule != allowed_rules.get(rule["id"]):
            errors.append(f"Ограничение {rule['id']} расходится с источником.")
        else:
            restrictions[rule["id"]] = rule

    def found(item):
        if item.kind == "document":
            return item.matches(docs.contains)
        if item.kind == "restriction":
            rule = restrictions.get(item.rule_id, {})
            return rule.get("text") == item.text and rule.get("changed_at") == item.changed_at
        table = next(iter(item.values)).split(".")[0]
        record = actual["fields"] if item.row is None else rows.get((table, item.row), {})
        return all(record.get(k) == v.model_dump() for k, v in item.values.items())

    missing = [k for k, item in evidence.items() if not found(item)]
    for gap in expected.gaps:
        if gap.check == "null_value":
            table, row, field = re.fullmatch(r"(\w+)\[(\w+)]\.(\w+)", gap.source).groups()
            value = rows.get((table, row), {}).get(f"{table}.{field}")
            if value != {"value": None, "changed_at": gap.changed_at}:
                errors.append(f"Не подтверждено пустое значение {gap.source} "
                              "с кодом записи и временем изменения.")
        elif gap.check == "full_cell" and not docs.full_cell(gap.source, evidence.values()):
            errors.append(f"Нет полного текста ячейки {gap.source}.")
        # Для evidence все необходимые основания уже проверены в required.
    total = len(evidence)
    count = total - len(missing)
    return {
        "id": turn_id, "sample": case.sample, "found": count, "total": total,
        "recall": count / total if total else None, "passed": not (missing or errors),
        "missing": missing, "errors": list(dict.fromkeys(errors)), "context": context,
        "expected": expected.model_dump(),
        "evidence": {k: item.model_dump() for k, item in evidence.items()},
    }


def _percent(value):
    return "нет данных" if value is None else f"{100 * value:.1f} %".replace(".", ",")


def _dump(data):
    return "<pre>" + escape(json.dumps(data, ensure_ascii=False, indent=2, default=str)) + "</pre>"


def _bar(row):
    score = row["recall"]
    if score is None:
        return "вне среднего"
    return (f'<span class="track"><span style="width:{100 * score:.4f}%"></span></span>'
            f'<span class="value">{_percent(score)}</span>')


def _detail(row):
    ctx = row["context"]
    question = escape(ctx["question"])
    summary = escape(row["expected"]["summary"])
    marks = []
    for key, item in row["evidence"].items():
        status = "Пропущено" if key in row["missing"] else "Найдено"
        if item["kind"] == "document":
            text = item["quote"]
            label = item["document"] + " · " + text[:105] + ("…" if len(text) > 105 else "")
        elif item["kind"] == "profile":
            label = (item["row"] or "Профиль") + " · " + ", ".join(item["values"])
        else:
            label = "Ограничение · " + item["rule_id"]
        marks.append(f'<details><summary>{status} · {escape(label)}</summary>'
                     f'<small>{escape(key)}</small>{_dump(item)}</details>')
    errors = "".join(f"<li>{escape(message)}</li>" for message in row["errors"])
    if errors:
        errors = f"<ul>{errors}</ul>"
    elif row["missing"]:
        errors = "<p>Контекст неполный. Ниже отмечены пропущенные пункты.</p>"
    else:
        errors = "<p>Все обязательные сведения найдены. Состав контекста проверен.</p>"
    return (
        f'<details id="q{escape(row["id"])}"><summary>{escape(row["id"])} · {question}</summary>'
        f'<p>Найдено {row["found"]} из {row["total"]}. Полнота составляет {_percent(row["recall"])}.</p>'
        f'{errors}<p><b>Эталон.</b> {summary}</p>'
        f'<p><b>Поисковый запрос.</b> {escape(ctx["query"])}</p>'
        f'<details><summary>Условия проверки</summary>{_dump(row["expected"])}</details>'
        + "".join(marks)
        + f'<details><summary>Полный текст запроса после сокращения</summary>'
          f'<pre>{escape(render(ctx))}</pre></details>'
        + f'<details><summary>Координаты, состав контекста и позиции в поиске</summary>{_dump(ctx)}</details>'
        '</details>'
    )


def _section(group, sample):
    title = "Проверка работоспособности" if sample == 1 else "Итоговый замер"
    scores = [r["recall"] for r in group if r["recall"] is not None]
    passed = sum(r["passed"] for r in group)
    table = []
    for row in group:
        ctx = row["context"]
        status = "Пройден" if row["passed"] else "Ошибка"
        table.append(
            f'<tr><td><a href="#q{escape(row["id"])}">{escape(row["id"])}</a></td>'
            f'<td>{row["found"]}/{row["total"]}</td><td>{_bar(row)}</td>'
            f'<td>{ctx["tokens_before"]}</td><td>{ctx["tokens_after"]}</td>'
            f'<td>{status}</td></tr>'
        )
    return (
        f'<section id="sample{sample}"><h2>Набор {sample}. {title}</h2>'
        f"<p>Средняя полнота {_percent(fsum(scores) / len(scores) if scores else None)}. "
        f"Пройдено тестов {passed} из {len(group)}. "
        f"Вопросов без доступных обязательных сведений {len(group) - len(scores)}.</p>"
        '<div class="scroll"><table><thead><tr><th>Вопрос</th><th>Найдено</th><th>Полнота</th>'
        '<th>Токены<br>до</th><th>Токены<br>после</th><th>Тест</th></tr></thead><tbody>'
        + "".join(table) + "</tbody></table></div>"
        + "".join(_detail(r) for r in group) + "</section>"
    )


_STYLE = """
:root{--bg:#f5f6f8;--fg:#151a22;--muted:#5b6575;--line:#d9dde4;--accent:#2b55e0;--panel:#fff}
@media screen and (prefers-color-scheme:dark){
:root{--bg:#0e1218;--fg:#e7eaf0;--muted:#97a1b2;--line:#283040;--accent:#7c9bff;--panel:#151b24}}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--fg);font:16px/1.6 "IBM Plex Sans",Arial,sans-serif;
max-width:752px;padding:32px 16px 64px;margin:auto}
h1,h2{font:600 clamp(30px,6vw,44px)/1.1 Georgia,serif;text-wrap:balance}
h2{font-size:24px}header,section,details[open]{display:flex;flex-direction:column;gap:14px}
section{margin-top:40px}p{max-width:65ch}header p{font-size:18px;color:var(--muted)}
small,th,pre,.value{font:500 12px/1.5 "IBM Plex Mono",monospace}
small,th{text-transform:uppercase;letter-spacing:.06em}small,a{color:var(--accent)}
a:focus-visible,summary:focus-visible{outline:2px solid var(--accent)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{padding:9px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
td:first-child,th:first-child,td:last-child,th:last-child{text-align:left}
.track,.track span,.value{display:inline-block}.track{background:var(--line);width:98px;height:7px}
.track span{background:var(--accent);height:100%;display:block}.value{min-width:76px;font-size:14px}
details{border-radius:8px;background:var(--panel);padding:10px 14px;overflow-wrap:anywhere}
details details{border-top:1px solid var(--line);padding-left:0;border-radius:0}
details:target{outline:2px solid var(--accent)}summary{cursor:pointer}
pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:65vh;overflow:auto;tab-size:2}
li{margin-left:20px}nav{margin-top:16px}details{min-width:0}section,div,pre{min-width:0}
@media(max-width:600px){
.track{display:none}.value{min-width:0;font-size:12px}
td,th{padding:7px 3px;font-size:11px;letter-spacing:0}th{text-transform:none}
body{padding:18px 10px 40px}details{padding:9px}table{font-size:12px}}
@page{size:A4;margin:20mm}
@media print{body{background:white;padding:0;max-width:none;font-size:11.5pt}
h1{font-size:30pt}h2{font-size:18pt;break-after:avoid}
td,th{padding:4px;font-size:9pt}tr{break-inside:avoid}
pre{max-height:none;overflow:visible;font-size:9pt}.track{print-color-adjust:exact}}
"""


def report(rows: list[dict], metadata: dict, path: Path):
    """Формируем статический отчёт. В итоговое среднее входит только второй набор."""
    groups = {i: [row for row in rows if row["sample"] == i] for i in (1, 2)}
    scores = [r["recall"] for r in groups[2] if r["recall"] is not None]
    average = fsum(scores) / len(scores) if scores else None
    intro = (
        f'Средняя полнота контекста (Macro Recall) по второму набору составляет {_percent(average)}. '
        f'В расчёт вошло вопросов {len(scores)} из {len(groups[2])}.'
        if groups[2] else 'Проверка работоспособности. Итоговый замер не запускался.'
    )
    content = (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>TenderChat. Полнота контекста</title><style>{_STYLE}</style></head><body>'
        '<header><small>TenderChat · Чекпоинт 2</small><h1>Проверка сборки контекста</h1>'
        f'<p>{intro}</p></header><nav>'
        + " · ".join(f'<a href="#sample{i}">Набор {i}</a>' for i, g in groups.items() if g)
        + '</nav>'
        '<section><h2>Как читать результат</h2>'
        '<p>Для каждого вопроса делим число найденных пунктов на число обязательных. '
        'Несколько источников одного факта засчитываем один раз. Иногда для ответа нужны '
        'несколько документов, поэтому одного совпадения недостаточно. Полноту усредняем '
        'по вопросам с одинаковым весом без промежуточного округления.</p>'
        '<p>Для успешного теста нужны все обязательные пункты и корректный состав контекста. '
        'Лишнее поле профиля приводит к ошибке даже при полноте 100 %. '
        'Оцениваем данные до генерации ответа. В таблице приведено число токенов до и после сокращения запроса.</p>'
        f'<details><summary>Параметры запуска и версии библиотек</summary>{_dump(metadata)}</details></section>'
        + "".join(_section(group, i) for i, group in groups.items() if group)
        + "</body></html>"
    )
    path.write_text(content, encoding="utf-8")
