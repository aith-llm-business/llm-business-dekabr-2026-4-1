"""Проверка разметки чекпоинта 2 без запуска поиска и языковой модели."""
import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Text = Annotated[str, StringConstraints(pattern=r"\S")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
BLOCKED = {"other_purchase", "superseded_revision", "outside_snapshot"}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Origin(Record):
    documents: Digest
    profile_version: Text
    profile: Digest
    fields: Digest
    restrictions: Digest
    source_commit: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
    authorship: Text


class Turn(Record):
    id: Text
    question: Text


class Fragment(Record):
    location: dict[str, int | str | list[dict[str, str]]]
    quote: Text


class DocumentSource(Fragment):
    document: Text
    revision: Digest
    also: list[Fragment] = Field(default_factory=list)


class Document(DocumentSource):
    kind: Literal["document"]
    alternatives: list[DocumentSource] = Field(default_factory=list)

    def sources(self):
        return (self, *self.alternatives)

    def matches(self, contains):
        """Для зачёта одного факта нужны все части хотя бы одного основания."""
        return any(
            all(contains(source.document, source.revision, part.location, part.quote)
                for part in (source, *source.also))
            for source in self.sources()
        )


class Value(Record):
    value: Text
    changed_at: Text


class Profile(Record):
    kind: Literal["profile"]
    row: Text | None
    values: dict[Text, Value] = Field(min_length=1)


class Restriction(Record):
    kind: Literal["restriction"]
    rule_id: Text
    changed_at: Text
    text: Text


Evidence = Annotated[Document | Profile | Restriction, Field(discriminator="kind")]


class Gap(Record):
    check: Literal["null_value", "evidence", "full_cell"]
    source: Text
    detail: Text
    changed_at: Text | None = None


class Expected(Record):
    case_type: Literal["типичный", "сложный", "пограничный"]
    summary: Text
    required: list[Text] = Field(min_length=1)
    allowed_profile: list[Text]
    completeness: dict[Text, Value]
    gaps: list[Gap]
    forbidden_sources: list[Text]


class Case(Record):
    purchase: Text
    sample: Literal[1, 2]
    dialog: Literal["Смена темы", "Три связанных вопроса"]
    review_status: Literal["draft", "approved"]
    provenance: Origin
    turns: list[Turn]
    history_answers: dict[Text, Text]
    evidence: dict[Text, Evidence]
    expected: dict[Text, Expected]

    def dialogue_input(self, index):
        """Только текущий вопрос и завершённые пары реплик из этой закупки."""
        require(0 <= index < len(self.turns), "Нет вопроса с таким индексом.")
        history = [(t.question, self.history_answers[t.id]) for t in self.turns[:index]]
        return self.turns[index].question, history


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), "Повторяется ключ JSON.")
    return data


def read(path, digest=None):
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if digest:
        require(hashlib.sha256(raw).hexdigest() == digest, f"Изменился источник {path.name}.")
    return json.loads(raw, object_pairs_hook=read_unique)


def single(items, field, value):
    matches = [item for item in items if item[field] == value]
    require(len(matches) == 1, f"Нужен один источник с {field} = {value}.")
    return matches[0]


def check_fragment(doc, fragment):
    """Проверяем полную координату, включая заголовки строк таблицы и объединения Excel."""
    loc = fragment.location
    if "sheet" in loc:
        sheet = single(doc["sheets"], "sheet", loc["sheet"])
        cells = {c["address"]: str(c["value"]) for r in sheet["rows"] for c in r["cells"]}
        cell = loc["cell"]
        text = cells[cell]
        column = cell.rstrip("0123456789")
        number = int(cell[len(column):])
        headers = []
        for section in sheet["sections"]:
            if section["first"] <= number <= section["last"]:
                start, end = map(int, re.findall(r"\d+", section["header"]))
                for i in range(start, end + 1):
                    address = f"{column}{i}"
                    headers.append({"cell": address, "text": cells[address]})
        expected = {"sheet": sheet["sheet"], "cell": cell, "headers": headers}
        for merged in sheet["merged"]:
            if merged.split(":")[0] == cell:
                expected["merged"] = merged
    else:
        expected = {"p": loc["p"]}
        source = doc
        if "table" in loc:
            table = single(doc["tables"], "table", loc["table"])
            cells = [c for r in table["rows"] for c in r["cells"]]
            source = single(cells, "address", loc["cell"])
            column = loc["cell"].rstrip("0123456789")
            headers = []
            for number in table["header_rows"]:
                address = f"{column}{number}"
                header = single(cells, "address", address)
                headers.append({"cell": address, "text": " ".join(
                    p["text"] for p in header["paragraphs"])})
            expected.update(table=table["table"], cell=loc["cell"], headers=headers)
        text = single(source["paragraphs"], "p", loc["p"])["text"]
    require(expected == loc and fragment.quote in text, f"Проверьте координаты и цитату {loc}.")


def profile_row(profile, table, row):
    rows = [r for r in profile["tables"][table] if r[table + ".id"]["value"] == row]
    require(len(rows) == 1, f"Проверьте строку {row} в таблице {table}.")
    return rows[0]


def check_item(item, docs, profile, rules):
    if isinstance(item, Document):
        seen = set()
        for source in item.sources():
            doc = single(docs, "id", source.document)
            require(doc["revision_sha256"] == source.revision,
                    f"Другая редакция {source.document}.")
            parts = (source, *source.also)
            addresses = frozenset(json.dumps(p.location, sort_keys=True) for p in parts)
            key = (source.document, addresses)
            require(key not in seen, "Повторяется источник одного факта.")
            seen.add(key)
            for part in parts:
                check_fragment(doc, part)
    elif isinstance(item, Profile):
        source = {**profile["fields"], **profile["characteristics"]}
        if item.row is not None:
            table = next(iter(item.values)).split(".")[0]
            source = profile_row(profile, table, item.row)
        for key, value in item.values.items():
            require(source[key] == value.model_dump(), f"Проверьте поле {key} профиля.")
    else:
        rule = single(rules, "id", item.rule_id)
        require((item.text, item.changed_at) == (rule["text"], rule["changed_at"]),
                f"Изменилось ограничение {item.rule_id}.")


def check_expected(question, result, evidence, profile, fields):
    for keys in (result.required, result.allowed_profile, result.forbidden_sources):
        require(len(keys) == len(set(keys)), f"{question}. Повторяются идентификаторы.")
    require(set(result.forbidden_sources) == BLOCKED, f"{question}. Проверьте запреты.")
    tables = fields["tables"]
    known = set(fields["fields"]) | set(fields["characteristics"])
    for table in tables.values():
        known.update(table["columns"])
    allowed = set(result.allowed_profile)
    used = {key for name in result.required if isinstance(evidence[name], Profile)
            for key in evidence[name].values}
    groups = {key.split(".")[0] for key in allowed} & tables.keys()
    groups = {"experience" if g in {"contracts", "projects", "customers"} else g for g in groups}
    require({k: v.model_dump() for k, v in result.completeness.items()}
            == {g: profile["completeness"][g] for g in groups},
            f"{question}. Проверьте полноту списков и даты.")
    doc_sources = set()
    for name in result.required:
        item = evidence[name]
        if isinstance(item, Document):
            for source in item.sources():
                for fragment in (source, *source.also):
                    loc = fragment.location
                    if "cell" in loc:
                        area = loc["sheet"] if "sheet" in loc else f"таблица {loc['table']}"
                        doc_sources.add(f"{source.document}/{area}/{loc['cell']}")
    for gap in result.gaps:
        match = re.fullmatch(r"(\w+)\[(\w+)]\.(\w+)", gap.source)
        require(bool(match) == (gap.check == "null_value"),
                f"{question}. Неверный способ проверки пропуска.")
        if gap.check == "null_value":
            table, row, field = match.groups()
            key = f"{table}.{field}"
            used.add(key)
            actual = profile_row(profile, table, row)[key]
            require(actual == {"value": None, "changed_at": gap.changed_at},
                    f"{question}. Пропуск {gap.source} расходится с профилем.")
        else:
            require(gap.changed_at is None, f"{question}. Лишняя дата пустого значения.")
            sources = set(gap.source.split(" + "))
            if gap.check == "full_cell":
                require(gap.source in doc_sources, f"{question}. Укажите полную ячейку.")
            else:
                require(sources <= (doc_sources | used),
                        f"{question}. Источник пояснения отсутствует в эталоне.")
    require(used == allowed and allowed <= known, f"{question}. Проверьте разрешённые поля.")


def check_case(root, case):
    key, origin = case.purchase, case.provenance
    pack = read(root / "documents" / f"{key}.json", origin.documents)
    require((key, case.sample, case.dialog) == (pack["purchase"], pack["sample"], pack["dialog"]),
            f"{key}. Неверный номер закупки, набор или формат диалога.")
    profile = read(root / "profile/profile.json", origin.profile)
    fields = read(root / "profile/fields.json", origin.fields)
    rules = read(root / "profile/restrictions.json", origin.restrictions)["rules"]
    require(profile["version"] == origin.profile_version, f"{key}. Другая версия профиля.")
    ids = [f"{key}.{i}" for i in range(1, 4)]
    require([t.id for t in case.turns] == ids and set(case.expected) == set(ids)
            and set(case.history_answers) == set(ids[:2]),
            f"{key}. Нужны три вопроса с эталонами и ответы только на первые два.")
    require({name for r in case.expected.values() for name in r.required} == set(case.evidence),
            f"{key}. Есть лишние или недостающие основания.")
    for name, item in case.evidence.items():
        try:
            check_item(item, pack["documents"], profile, rules)
        except (KeyError, ValueError, TypeError) as error:
            raise ValueError(f"{key}, {name}. {error}") from error
    for question, result in case.expected.items():
        check_expected(question, result, case.evidence, profile, fields)


def check(root, require_approved=False):
    registry = read(root / "manifest.json")["purchases"]
    paths = {p.stem: p for p in (root / "cases").glob("*.json")}
    require(len(registry) == len(paths) == 6 and paths.keys() == {r["id"] for r in registry},
            "Нужны шесть диалогов по закупкам из реестра.")
    formats, drafts, questions = Counter(), [], set()
    for entry in registry:
        key = entry["id"]
        case = Case.model_validate(read(paths[key]))
        require((key, entry["sample"], entry["sha256"]) ==
                (case.purchase, case.sample, case.provenance.documents),
                f"{key}. Эталон расходится с реестром.")
        check_case(root, case)
        questions.update(turn.question.strip() for turn in case.turns)
        formats[case.sample, case.dialog] += 1
        if case.review_status != "approved":
            drafts.append(key)
    require(len(questions) == 18 and all(formats[n, mode] == n for n in (1, 2)
            for mode in ("Смена темы", "Три связанных вопроса")), "Проверьте состав наборов.")
    print("Состав и ссылки проверены. В наборе 18 вопросов с эталонами и 12 промежуточных ответов.")
    if drafts:
        message = "Ожидают ручной проверки диалоги по закупкам " + ", ".join(drafts) + "."
        require(not require_approved, message)
        print(message)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-approved", action="store_true", help="Отклонить черновики.")
    try:
        check(Path(__file__).resolve().parent, parser.parse_args().require_approved)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(f"Проверка не пройдена. {error}") from error
