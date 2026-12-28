"""OpenAI-совместимые вызовы LLM и учёт токенов без скрытых повторов."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any


@dataclass
class Completion:
    text: str
    usage: dict[str, int | None]
    provider_cost: float | None = None
    provider_cost_currency: str | None = None
    request_id: str | None = None


def _get(value: Any, name: str, default=None):
    if value is None:
        return default
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def normalize_usage(usage) -> dict[str, int | None]:
    """Приводит Chat Completions и Responses к одной схеме."""
    input_tokens = _get(usage, "prompt_tokens")
    if input_tokens is None:
        input_tokens = _get(usage, "input_tokens")
    output_tokens = _get(usage, "completion_tokens")
    if output_tokens is None:
        output_tokens = _get(usage, "output_tokens")
    details = _get(usage, "prompt_tokens_details") or _get(usage, "input_tokens_details")
    cached = _get(details, "cached_tokens", 0) or 0
    return {
        "input_tokens": int(input_tokens) if input_tokens is not None else None,
        "cached_input_tokens": int(cached),
        "output_tokens": int(output_tokens) if output_tokens is not None else None,
    }


def calculate_cost(usage: dict, pricing: dict) -> float | None:
    """Кэшированные токены входят во входные и тарифицируются только один раз."""
    if usage.get("input_tokens") is None or usage.get("output_tokens") is None:
        return None
    input_tokens = usage["input_tokens"]
    cached = usage.get("cached_input_tokens") or 0
    if not 0 <= cached <= input_tokens:
        raise ValueError("Число кэшированных токенов не помещается во входных токенах.")
    if cached and pricing.get("cached_input_per_million") is None:
        return None
    regular = input_tokens - cached
    cached_cost = cached * pricing["cached_input_per_million"] if cached else 0
    return (
        regular * pricing["input_per_million"]
        + cached_cost
        + usage["output_tokens"] * pricing["output_per_million"]
    ) / 1_000_000


def convert_provider_cost(cost, source_currency, target_currency, conversion_rate=None):
    """Использует фактическое списание только при известной валюте и курсе."""
    if cost is None or not source_currency:
        return None
    if source_currency == target_currency:
        return float(cost)
    if conversion_rate is None or conversion_rate <= 0:
        return None
    return float(cost) * conversion_rate


def _text(response) -> str:
    content = response.choices[0].message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_get(part, "text", "") for part in content)
    return ""


class OpenAIClient:
    """Один клиент на модель; автоматические повторы библиотеки отключены."""

    def __init__(self, model: dict):
        from openai import OpenAI

        key_name = model["api_key_env"]
        api_key = os.environ.get(key_name)
        if not api_key:
            raise RuntimeError(f"Не задана переменная окружения {key_name}.")
        self.model = model
        self.client = OpenAI(
            api_key=api_key,
            base_url=model["base_url"],
            timeout=model.get("timeout_seconds", 120),
            max_retries=0,
        )

    def complete(self, prompt: str, stage: str) -> Completion:
        parameters = dict(self.model.get("parameters", {}))
        if stage == "plan":
            custom_format = self.model.get("plan_response_format")
            if custom_format is not None:
                parameters["response_format"] = custom_format
            elif self.model.get("plan_json_mode", True):
                parameters["response_format"] = {"type": "json_object"}
        extra_body = self.model.get("extra_body")
        if extra_body is not None:
            parameters["extra_body"] = extra_body
        response = self.client.chat.completions.create(
            model=self.model["model"],
            messages=[{"role": "user", "content": prompt}],
            **parameters,
        )
        usage = normalize_usage(response.usage)
        provider_cost = _get(response.usage, "cost")
        if provider_cost is None:
            provider_cost = _get(response, "cost")
        return Completion(
            text=_text(response),
            usage=usage,
            provider_cost=float(provider_cost) if provider_cost is not None else None,
            provider_cost_currency=self.model.get("provider_cost_currency"),
            request_id=getattr(response, "id", None),
        )