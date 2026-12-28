# Чек-лист развёртывания Qwen3-32B-FP8 и серверного benchmark

**Назначение:** выполнить на выбранном Linux-сервере полный локальный прогон TenderChat, измерить длительность и электроэнергию, затем перенести фактические значения в `server.json`.

**Границы:** внешние LLM API не вызываются и платных списаний быть не должно. Загрузка открытых весов и документации не является платным LLM-вызовом. Этот документ — инструкция, а не отчёт: все значения измерений появятся только после работы на сервере.

Основа команд — официальные [карточка Qwen3-32B-FP8](https://huggingface.co/Qwen/Qwen3-32B-FP8), [параметры `vllm serve`](https://docs.vllm.ai/en/latest/cli/serve.html) и [описание reasoning output](https://docs.vllm.ai/en/latest/features/reasoning_outputs/).

## 0. Проверить безопасность локального runner

Отдельный `--allow-local-run` реализован и проверен offline-тестами:

- [x] Локальный и платный флаги взаимоисключающие; `--allow-paid-run` не авторизует loopback endpoint.
- [x] Разрешены только literal loopback IPv4/IPv6 в `base_url`, например `http://127.0.0.1:8000/v1` или `http://[::1]:8000/v1`. `localhost`, внешние URL, credentials, query и fragment отклоняются до создания клиента.
- [x] Основной API-журнал `runs.jsonl` и идентификатор `open-weight:*` для локального запуска запрещены.
- [x] Существующий локальный журнал проверяется на смешивание `model_id`.
- [x] Offline-тесты подтверждают разрешение loopback и отказ внешних URL без сети.
- [x] В stdout выводятся JSON-маркеры `measurement_start` после индексации и `measurement_end` после записи последней строки; конечный маркер содержит `elapsed_seconds`, `completed_runs` и `status=complete|incomplete`.

Для команд TenderChat из разделов 5–6 использовать только `--allow-local-run` и отдельные файлы `server-smoke.jsonl` / `server-runs.jsonl`. Без одного из двух флагов runner по-прежнему останавливается до создания клиента.

## 1. Подготовить сервер и зафиксировать окружение

Работать в отдельной копии репозитория на сервере с одной RTX 6000 Ada 48 ГБ. Не запускать другие GPU-задачи во время измерений.

- [ ] Установить совместимые Linux, NVIDIA driver и CUDA stack; проверить, что GPU видна и свободна.
- [ ] Проверить свободное место для примерно 33 ГБ весов, кэшей и журналов с запасом.
- [ ] Подготовить отдельный Python 3.12 environment. Qwen указывает `vllm>=0.8.5`; фактически установленную версию зафиксировать после проверки совместимости, а не считать нижнюю границу воспроизводимым pin.
- [ ] Загрузить зависимости TenderChat и BGE-M3.

Команды выполняются из корня репозитория на сервере:

```sh
git checkout checkpoint_3
mkdir -p .cache/tenderchat/checkpoint-3/server-evidence

nvidia-smi
df -h .
free -h

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install 'vllm>=0.8.5'
python -m tenderchat --download
```

После установки сохранить воспроизводимое описание среды без переменных окружения и ключей:

```sh
{
  date --iso-8601=seconds
  git rev-parse HEAD
  git status --short
  python --version
  python -m pip show vllm torch transformers openai
  nvidia-smi
} > .cache/tenderchat/checkpoint-3/server-evidence/environment.txt
python -m pip freeze > .cache/tenderchat/checkpoint-3/server-evidence/requirements-freeze.txt
```

- [ ] Повторить offline-тесты проекта после установки vLLM: зависимости не должны быть незаметно сломаны.
- [ ] Не менять версии драйвера, vLLM, PyTorch, модели и параметры генерации между smoke и основным замером.

## 2. Загрузить и закрепить ревизию весов

Следующий скрипт получает текущий commit модели, загружает именно его в локальный каталог и сохраняет SHA. Для итогового воспроизведения нужен этот SHA, а не подвижное имя `main`.

```sh
export HF_HOME="$PWD/.cache/huggingface"
python - <<'PY'
from pathlib import Path
from huggingface_hub import HfApi, snapshot_download

repo = "Qwen/Qwen3-32B-FP8"
revision = HfApi().model_info(repo).sha
path = snapshot_download(
    repo_id=repo,
    revision=revision,
    local_dir=".cache/qwen3-32b-fp8",
)
Path(".cache/tenderchat/checkpoint-3/server-evidence/qwen-revision.txt").write_text(
    revision + "\n", encoding="utf-8"
)
print(path)
print(revision)
PY
```

- [ ] Проверить, что загрузка завершилась без недостающих файлов и каталог `.cache/qwen3-32b-fp8` доступен локально.
- [ ] Сохранить `qwen-revision.txt`; не скачивать другую ревизию перед основным прогоном.
- [ ] BGE-M3 уже закреплён проектом по revision и hash токенизатора; для прогона использовать `--device cpu`, чтобы он не занимал VRAM.

## 3. Запустить vLLM только на loopback

Добавить в серверный локальный `.env` отдельное значение `LOCAL_LLM_API_KEY`. Это ключ только для локального HTTP endpoint, не OpenRouter. Файл `.env` не копировать в evidence и не коммитить.

```sh
set -a
source .env
set +a

vllm serve .cache/qwen3-32b-fp8 \
  --served-model-name qwen3-32b-fp8 \
  --host 127.0.0.1 \
  --port 8000 \
  --api-key "$LOCAL_LLM_API_KEY" \
  --max-model-len 8192 \
  --enable-reasoning \
  --reasoning-parser deepseek_r1
```

Не выставлять порт наружу через `0.0.0.0`, проброс портов или публичный reverse proxy. Локальный ключ является дополнительной защитой, но не заменяет ограничение loopback.

- [ ] Дождаться готовности сервера и проверить, что загрузилась ревизия из локального каталога.
- [ ] Записать максимум `memory.used`; сравнить с плановым расчётом 36,547380 GiB, но не заменять фактическое значение плановым.
- [ ] Если модель не помещается или возникает OOM, остановиться: не снижать контекст, не включать offload и не менять квантование внутри уже начатого сценария. Такое изменение требует нового отдельно описанного сценария и повторного smoke.

Проверка списка моделей:

```sh
curl --fail --silent --show-error http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer $LOCAL_LLM_API_KEY"
```

Прямая smoke-проверка без внешнего LLM API — с отключённым thinking, JSON mode и `usage`:

```sh
curl --fail --silent --show-error http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $LOCAL_LLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -o .cache/tenderchat/checkpoint-3/server-evidence/http-smoke.json \
  -d '{
    "model": "qwen3-32b-fp8",
    "messages": [{"role": "user", "content": "Верни JSON {\"status\":\"ok\"} и ничего больше."}],
    "temperature": 0,
    "max_tokens": 128,
    "response_format": {"type": "json_object"},
    "chat_template_kwargs": {"enable_thinking": false}
  }'
```

- [ ] `content` является одним корректным JSON-объектом.
- [ ] Ответ не содержит `<think>` и непустого `reasoning_content`.
- [ ] Присутствуют `usage.prompt_tokens` и `usage.completion_tokens`.
- [ ] Нет пустого ответа, HTTP 4xx/5xx и сетевых обращений к OpenRouter.

## 4. Создать отдельную локальную конфигурацию

Сохранить как `.cache/tenderchat/checkpoint-3/server-local.json`:

```json
{
  "currency": "RUB",
  "expected_monthly_solved": 100,
  "models": [
    {
      "id": "server-local",
      "label": "Qwen3-32B-FP8, локальный vLLM",
      "provider": "local vLLM",
      "model": "qwen3-32b-fp8",
      "base_url": "http://127.0.0.1:8000/v1",
      "api_key_env": "LOCAL_LLM_API_KEY",
      "timeout_seconds": 120,
      "max_attempts": 1,
      "retry_backoff_seconds": 1,
      "plan_json_mode": true,
      "parameters": {
        "temperature": 0,
        "max_tokens": 1024,
        "extra_body": {
          "chat_template_kwargs": {
            "enable_thinking": false
          }
        }
      },
      "currency": "RUB",
      "pricing": {
        "input_per_million": 0,
        "cached_input_per_million": 0,
        "output_per_million": 0
      },
      "fixed_monthly_cost": 0,
      "external_cost_per_run": 0
    }
  ]
}
```

Нулевые token-тарифы означают только отсутствие внешнего API-счёта. Они **не означают нулевую стоимость владения сервером**: амортизация и энергия рассчитываются отдельно через `server.json`.

- [ ] Не копировать из OpenRouter-конфигурации `provider`, `service_tier` или `reasoning`: они относятся к OpenRouter и могут быть отклонены vLLM.
- [ ] Для Qwen использовать именно `extra_body.chat_template_kwargs.enable_thinking=false`, как в примере выше.
- [ ] Проверить конфигурацию без сети:

```sh
python -m tenderchat.checkpoint3 validate \
  --config .cache/tenderchat/checkpoint-3/server-local.json
```

## 5. Прогреть систему и проверить один полный вопрос

Прогрев и smoke не входят в итоговые 18 строк и статистику. Используют безопасный `--allow-local-run`:

```sh
python -m tenderchat.checkpoint3 run \
  --config .cache/tenderchat/checkpoint-3/server-local.json \
  --models server-local \
  --cases 15.1 \
  --device cpu \
  --output .cache/tenderchat/checkpoint-3/server-smoke.jsonl \
  --allow-local-run
```

- [ ] В журнале ровно один `run_id=server-local:15.1`.
- [ ] Выполнены стадии `plan` и `answer`; JSON плана прошёл Pydantic-валидацию.
- [ ] Проверены источники контекста, непустой ответ, `usage`, `duration_ms` и `call_count`.
- [ ] Нет thinking-текста, повторных попыток, ошибок инфраструктуры и обращений к внешним API.
- [ ] Поисковый кэш прогрет в тех же условиях, которые будут у основного набора. Smoke-строку не переносить в `server-runs.jsonl`.

Если smoke выявил ошибку конфигурации или оборудования, исправить причину и использовать новый smoke-файл. Не начинать измерение энергии на нестабильной конфигурации.

## 6. Измерить полный набор из 18 вопросов

Полный запуск включает два LLM-вызова (`plan`, `answer`), локальный поиск и сборку контекста. Индексация выполняется до вопросов и не входит в `duration_ms`; это допущение сохраняется в методике.

При `--allow-local-run` runner выводит в stdout JSON с `record_type="measurement_marker"`:

- `measurement_start` — после построения индексов, но до создания LLM-клиента и первого вопроса;
- `measurement_end` — после записи последней строки или при неожиданном прерывании цикла;
- конечный маркер содержит `elapsed_seconds`, `planned_runs`, `completed_runs` и `status`. Полный набор должен иметь `status="complete"` и `completed_runs=18`.

Подключить ваттметр ко **всему входу питания станции**, а не только к GPU. Если сервер работает через ИБП, зафиксировать точку подключения и состав потребителей; охлаждение помещения отдельно не приписывать станции.

- [ ] На время замера остановить посторонние вычисления и не изменять power management.
- [ ] Зафиксировать модель ваттметра, разрешение, показания и время начала/конца.
- [ ] На `measurement_start` зафиксировать начальные показания ваттметра, на `measurement_end` — конечные. Одноразовая индексация остаётся за пределами окна. Если показания снимаются вручную, указать ограничение точности синхронизации; маркеры не заменяют автоматическое управление прибором.
- [ ] Дополнительно сохранять GPU-телеметрию, но не использовать `power.draw` как мощность всей станции:

```sh
nvidia-smi \
  --query-gpu=timestamp,power.draw,memory.used,temperature.gpu \
  --format=csv --loop-ms=1000 \
  > .cache/tenderchat/checkpoint-3/server-evidence/nvidia-smi.csv
```

Основной последовательный прогон — один worker, BGE-M3 на CPU:

```sh
set -o pipefail
python -m tenderchat.checkpoint3 run \
  --config .cache/tenderchat/checkpoint-3/server-local.json \
  --models server-local \
  --device cpu \
  --output .cache/tenderchat/checkpoint-3/server-runs.jsonl \
  --allow-local-run \
  2>&1 | tee .cache/tenderchat/checkpoint-3/server-evidence/measurement.log
```

После завершения остановить мониторинг `nvidia-smi` и записать конечные показания ваттметра.

- [ ] Получено ровно 18 уникальных `run_id=server-local:*`; smoke и старые запуски не смешаны с набором.
- [ ] В `measurement.log` есть обе границы; конечный маркер имеет `status="complete"`, `planned_runs=18` и `completed_runs=18`.
- [ ] Сохранены все строки, включая ошибки модели; плохие ответы не перезапускаются выборочно ради улучшения времени.
- [ ] При `status="incomplete"`, сбое сервера, питания или runner весь замер признан недействительным; после исправления используется новый файл, а не склейка частей.
- [ ] Зафиксированы `ΔE_kWh` по ваттметру, `T_window_s=measurement_end.elapsed_seconds`, максимум VRAM и команды запуска.
- [ ] Журнал, `measurement.log` и evidence не содержат `.env`, локальный ключ или неразрешённые данные.

`vllm bench serve` можно использовать отдельно для диагностики TTFT, TPOT и throughput, но он не заменяет этот полный benchmark. Повторяющиеся prompts и prefix caching могут завышать inference-throughput относительно реального набора.

## 7. Рассчитать показатели без сети

Обозначения: `N=18`, `d_i` — `duration_ms` каждой строки, `ΔE_kWh` — расход между показаниями ваттметра на маркерах, `T_window_s` — значение `elapsed_seconds` из конечного `measurement_end`.

1. Длительность полного запуска для основного сценария — среднее по **всем** 18 попыткам, включая ошибки:

   `seconds_per_full_run = sum(d_i) / (18 × 1000)` секунд.

2. Отдельно сохранить `mean`, `p50`, `p90`, `p95` по `duration_ms`; квантили считать `numpy.percentile(method="linear")`. При 18 наблюдениях p95 показывать только с предупреждением о низкой надёжности. p95 можно использовать для консервативной чувствительности, но не подменять им основное среднее без пометки.

3. Средняя мощность станции в измеренном окне:

   `average_power_kw = ΔE_kWh / (T_window_s / 3600)`.

4. Средняя энергия одной попытки:

   `energy_per_attempt_Wh = 1000 × ΔE_kWh / 18`.

5. Проверить согласованность:

   `energy_per_attempt_Wh ≈ average_power_kw × seconds_per_full_run × 1000 / 3600`.

   Если расхождение нельзя объяснить разрешением прибора и границами окна, не переносить значения: сначала исправить синхронизацию окна и набор попыток.

6. Тариф взять из фактического договора офиса или ЦОД. Московский бытовой proxy 8,90 RUB/кВт·ч не выдавать за коммерческий тариф.

Сохранить рядом с evidence небольшой расчёт с исходными показаниями, формулами, числом строк и hash файлов. Сам `server-runs.jsonl` не редактировать вручную.

## 8. Перенести только фактические значения в `server.json`

После успешного полного замера:

- [ ] `seconds_per_full_run` — среднее по всем 18 полным попыткам.
- [ ] `average_power_kw` — средняя мощность всей станции по ваттметру.
- [ ] `electricity_price_per_kwh` — фактическая ставка с датой и источником.
- [ ] `parallel_workers=1`; доступные часы и целевая загрузка остаются явными сценарными допущениями, если их не подтверждала эксплуатация.
- [ ] Обновить `memory_assumption`, `power_assumption`, `capacity_assumption` и `conditional_economics`: убрать старые 60 секунд и 0,6 кВт из формул, пересчитать энергию и предел попыток по измеренным значениям.
- [ ] Установить `benchmark_status="measured"` только при полном комплекте evidence.
- [ ] Добавить `benchmark_evidence_path` с относительным путем к обезличенному локальному evidence-файлу, дату и краткое описание протокола.
- [ ] Оставить `benchmark_source_url=null`, если публичного HTTPS-источника нет. Не выдумывать URL для локального журнала.

После редактирования повторить offline-проверку формул и тесты.

**Ограничение итоговой экономики:** `server.json` использует `source_model="open-weight"`. Поэтому локальный benchmark даёт время и энергию, но сам по себе не разблокирует итоговый `analyze`: для него по-прежнему нужны фактический API-журнал `runs.jsonl` и ручная разметка `open-weight`. Не подставлять `success_rate` из synthetic-проверки, smoke или предположения и не создавать финальные `summary.json`, `report.md`, `costs.png` до выполнения этих условий.