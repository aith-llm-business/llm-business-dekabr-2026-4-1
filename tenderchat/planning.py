"""Подготовка входа для первого вызова и проверка сохранённых запросов."""
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field

PROMPT = (
    "Сформулируй самостоятельный запрос к документам выбранной закупки на русском языке. "
    "Разреши ссылки на предыдущие реплики, сохрани точные названия, числа и различия условий. "
    "Не переноси прежнюю тему в новый самостоятельный вопрос. Не отвечай на вопрос. "
    "Выбери минимально необходимые идентификаторы полей и столбцов компании из схемы. "
    "Учитывай связи таблиц по кодам и вид подтверждающего документа. "
    "Если профиль не нужен, верни пустой список. Отдельно выбери применимые ограничения "
    "по их названиям. Не придумывай факты и идентификаторы. "
    'Верни JSON с ключами query (строка), fields и restrictions (массивы строк).'
)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(pattern=r"\S")
    fields: list[str]
    restrictions: list[str]


def plan_input(purchase, question, history, schema, rules):
    return {"instruction": PROMPT, "purchase": purchase, "question": question,
            "history": history, "schema": schema,
            "restriction_names": {r["id"]: r["name"] for r in rules["rules"]}}


def fit_input(data, tokenizer, budget):
    """Сокращаем только завершённые пары, не меняя сохранённый диалог."""
    payload = dict(data, history=list(data["history"]))
    while True:
        prompt = json.dumps(payload, ensure_ascii=False, indent=2)
        size = len(tokenizer.encode(prompt, add_special_tokens=False).ids)
        if size <= budget:
            return payload
        if not payload["history"]:
            raise ValueError("Исходный вопрос и схема не помещаются в запрос.")
        payload["history"].pop(0)


def fingerprint(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def replay(data, record):
    if fingerprint(data) != record["input_sha256"]:
        raise ValueError("Вход первого вызова изменился. Повтор с сохранённым запросом невозможен.")
    return Plan.model_validate(record["response"])
