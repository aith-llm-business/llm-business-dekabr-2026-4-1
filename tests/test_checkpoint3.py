"""Offline-проверки полного запуска и экономики без обращения к API."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tokenizers import Tokenizer, models, pre_tokenizers

from tenderchat.checkpoint3.analysis import (
    analyze,
    recalculate_rows,
    summarize_server,
    write_analysis,
)
from tenderchat.checkpoint3.llm import (
    Completion,
    OpenAIClient,
    calculate_cost,
    convert_provider_cost,
)
from tenderchat.checkpoint3.runner import (
    DEFAULT_API_JOURNAL,
    authorize_run,
    invoke,
    is_loopback_base_url,
    run_benchmark,
    run_case,
    validate_config,
    validate_local_journal,
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "checkpoint-2"


def fixture(name):
    return json.loads((DATA / "profile" / f"{name}.json").read_text(encoding="utf-8"))


def model_config(**changes):
    result = {
        "id": "test-model",
        "label": "Тестовая модель",
        "provider": "offline",
        "model": "exact-test-version",
        "base_url": "https://api.example.com/v1",
        "api_key_env": "TEST_KEY_THAT_IS_NOT_USED",
        "currency": "RUB",
        "pricing": {
            "input_per_million": 10,
            "cached_input_per_million": 2,
            "output_per_million": 20,
        },
        "max_attempts": 1,
        "fixed_monthly_cost": 0,
        "external_cost_per_run": 0,
    }
    result.update(changes)
    return result


def local_run_args(directory):
    directory = Path(directory)
    config = {
        "currency": "RUB",
        "expected_monthly_solved": 10,
        "models": [model_config(
            id="server-local",
            base_url="http://127.0.0.1:8000/v1",
        )],
    }
    path = directory / "server-local.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return SimpleNamespace(
        config=path,
        output=directory / "server-runs.jsonl",
        models=None,
        cases=["15.1"],
        model=directory / "bge-m3",
        cache=directory / "vectors",
        device="cpu",
        allow_paid_run=False,
        allow_local_run=True,
    )


class FakeClient:
    def __init__(self, items):
        self.items = iter(items)
        self.calls = []

    def complete(self, prompt, stage):
        self.calls.append((stage, prompt))
        item = next(self.items)
        if isinstance(item, Exception):
            raise item
        return item


def completion(text, input_tokens=100, output_tokens=20, cached=0, cost=None):
    return Completion(
        text=text,
        usage={
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "output_tokens": output_tokens,
        },
        provider_cost=cost,
        request_id="offline-request",
    )


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
        self.tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        self.schema = fixture("fields")
        self.profile = fixture("profile")
        self.rules = fixture("restrictions")
        import sys
        sys.path.insert(0, str(DATA))
        from check_cases import Case, read
        self.case = Case.model_validate(read(DATA / "cases" / "15.json"))
        self.index = Mock()
        self.index.purchase = "15"
        self.index.search.return_value = ([], {"bm25": {}, "bge_m3": {}, "rrf": []})

    def test_full_run_has_two_calls_and_aggregates_usage(self):
        client = FakeClient([
            completion('{"query":"точность","fields":[],"restrictions":[]}'),
            completion("Ответ с источниками.", input_tokens=200, output_tokens=50),
        ])
        row = run_case(self.case, 0, self.index, self.tokenizer, self.schema, self.profile,
                       self.rules, client, model_config())
        self.assertEqual(row["status"], "ok")
        self.assertEqual([stage for stage, _ in client.calls], ["plan", "answer"])
        self.assertEqual(row["call_count"], 2)
        self.assertEqual(row["input_tokens"], 300)
        self.assertEqual(row["output_tokens"], 70)
        self.assertEqual(row["total_tokens"], 370)
        self.assertAlmostEqual(row["cost"], 0.0044)
        self.assertTrue(row["usage_complete"])
        self.assertTrue(row["cost_complete"])
        self.assertNotIn("expected_summary", client.calls[0][1])
        self.assertNotIn("expected_summary", client.calls[1][1])

    def test_empty_answer_keeps_both_successful_api_usage_records(self):
        client = FakeClient([
            completion('{"query":"точность","fields":[],"restrictions":[]}'),
            completion("", input_tokens=200, output_tokens=0),
        ])
        row = run_case(self.case, 0, self.index, self.tokenizer, self.schema, self.profile,
                       self.rules, client, model_config())
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"]["stage"], "answer")
        self.assertEqual(row["output_tokens"], 20)
        self.assertTrue(row["usage_complete"])
        self.assertTrue(row["cost_complete"])

    def test_retry_is_logged_and_backoff_is_controlled_by_runner(self):
        client = FakeClient([RuntimeError("temporary"), completion("ok")])
        delays = []
        result, calls = invoke(client, model_config(max_attempts=2), "answer", "prompt",
                               sleep=delays.append)
        self.assertEqual(result.text, "ok")
        self.assertEqual([call["status"] for call in calls], ["error", "ok"])
        self.assertEqual(delays, [1])
        self.assertIsNone(calls[0]["cost"])

    def test_pricing_error_never_repeats_successful_api_call(self):
        model = model_config(max_attempts=3)
        model["pricing"]["cached_input_per_million"] = None
        client = FakeClient([completion("ok", cached=10)])
        _, calls = invoke(client, model, "answer", "prompt")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(calls[0]["status"], "ok")
        self.assertIsNone(calls[0]["cost"])
        self.assertIn("cost_error", calls[0])

    def test_provider_cost_in_other_currency_is_not_used_as_rubles(self):
        response = completion("ok", cost=5)
        response.provider_cost_currency = "USD"
        client = FakeClient([response])
        _, calls = invoke(client, model_config(), "answer", "prompt")
        self.assertAlmostEqual(calls[0]["cost"], 0.0014)
        self.assertEqual(calls[0]["cost_source"], "tariff")
        self.assertEqual(calls[0]["provider_reported_cost"], 5)
        self.assertEqual(calls[0]["provider_reported_currency"], "USD")

    def test_provider_cost_currency_conversion(self):
        self.assertEqual(convert_provider_cost(5, "RUB", "RUB"), 5)
        self.assertAlmostEqual(convert_provider_cost(5, "USD", "RUB", 82.0458), 410.229)
        for source, rate in ((None, 82.0458), ("USD", None), ("USD", 0), ("USD", -1)):
            with self.subTest(source=source, rate=rate):
                self.assertIsNone(convert_provider_cost(5, source, "RUB", rate))

    def test_invoke_converts_provider_cost_with_configured_rate(self):
        response = completion("ok", cost=5)
        response.provider_cost_currency = "USD"
        client = FakeClient([response])
        model = model_config(provider_cost_conversion_rate=82.0458)
        _, calls = invoke(client, model, "answer", "prompt")
        self.assertAlmostEqual(calls[0]["cost"], 410.229)
        self.assertEqual(calls[0]["cost_source"], "provider")
        self.assertNotIn("cost_error", calls[0])

    def test_paid_run_requires_explicit_flag(self):
        config = {"currency": "RUB", "expected_monthly_solved": 10,
                  "models": [model_config()]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            args = SimpleNamespace(config=path, allow_paid_run=False)
            with self.assertRaisesRegex(ValueError, "--allow-paid-run"):
                run_benchmark(args)

    def test_default_model_path_matches_checkpoint2_download(self):
        from tenderchat.checkpoint3.__main__ import parser

        args = parser().parse_args(["run"])
        self.assertEqual(args.model, ROOT / ".cache" / "tenderchat" / "bge-m3")

    def test_plan_uses_custom_response_format(self):
        custom = {"type": "json_schema", "json_schema": {"name": "test", "schema": {}}}
        client = OpenAIClient.__new__(OpenAIClient)
        extra_body = {"thinking": {"type": "disabled"}}
        client.model = model_config(plan_response_format=custom, extra_body=extra_body)
        client.client = Mock()
        client.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
            usage={"prompt_tokens": 10, "completion_tokens": 2, "cost": None},
            id="offline",
        )

        result = client.complete("prompt", "plan")

        self.assertEqual(
            client.client.chat.completions.create.call_args.kwargs["response_format"],
            custom,
        )
        self.assertEqual(
            client.client.chat.completions.create.call_args.kwargs["extra_body"],
            extra_body,
        )
        self.assertEqual(result.usage["input_tokens"], 10)
        self.assertEqual(result.usage["output_tokens"], 2)

    def test_local_run_accepts_literal_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "server-runs.jsonl"
            for url in ("http://127.0.0.1:8000/v1", "https://[::1]:8443/v1"):
                with self.subTest(url=url):
                    model = model_config(id="server-local", base_url=url)
                    self.assertEqual(
                        authorize_run([model], output, allow_local_run=True), "local"
                    )

    def test_local_run_rejects_non_literal_and_non_loopback_urls(self):
        urls = [
            "http://localhost:8000/v1",
            "http://0.0.0.0:8000/v1",
            "http://127.0.0.1.example.com/v1",
            "http://2130706433:8000/v1",
            "https://api.example.com/v1",
            "http://user@127.0.0.1:8000/v1",
            "http://127.0.0.1:8000/v1?target=external",
            "file:///tmp/model",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(is_loopback_base_url(url))

    def test_local_run_rejects_external_url_before_creating_client(self):
        config = {"currency": "RUB", "expected_monthly_solved": 10,
                  "models": [model_config(id="server-local")]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            args = SimpleNamespace(
                config=path,
                output=Path(directory) / "server-runs.jsonl",
                models=None,
                allow_paid_run=False,
                allow_local_run=True,
            )
            with patch("tenderchat.checkpoint3.runner.OpenAIClient") as client:
                with self.assertRaisesRegex(ValueError, "loopback"):
                    run_benchmark(args)
                client.assert_not_called()

    def test_local_run_still_requires_local_flag(self):
        model = model_config(id="server-local", base_url="http://127.0.0.1:8000/v1")
        with self.assertRaisesRegex(ValueError, "--allow-local-run"):
            authorize_run([model], Path("server-runs.jsonl"))

    def test_local_and_paid_flags_are_mutually_exclusive(self):
        with self.assertRaisesRegex(ValueError, "несовместимы"):
            authorize_run([], Path("server-runs.jsonl"), True, True)

    def test_paid_flag_does_not_authorize_loopback(self):
        model = model_config(id="server-local", base_url="http://127.0.0.1:8000/v1")
        with self.assertRaisesRegex(ValueError, "--allow-local-run"):
            authorize_run([model], Path("server-runs.jsonl"), allow_paid_run=True)

    def test_local_run_requires_separate_journal(self):
        model = model_config(id="server-local", base_url="http://127.0.0.1:8000/v1")
        with self.assertRaisesRegex(ValueError, "отдельный журнал"):
            authorize_run([model], DEFAULT_API_JOURNAL, allow_local_run=True)

    def test_local_run_rejects_api_open_weight_run_id(self):
        model = model_config(id="open-weight", base_url="http://127.0.0.1:8000/v1")
        with self.assertRaisesRegex(ValueError, "open-weight"):
            authorize_run([model], Path("server-runs.jsonl"), allow_local_run=True)

    def test_local_journal_rejects_other_model_ids(self):
        models = [model_config(id="server-local")]
        rows = [{"model_id": "open-weight", "run_id": "open-weight:15.1"}]
        with self.assertRaisesRegex(ValueError, "другие model_id"):
            validate_local_journal(rows, models)
        self.assertIsNone(validate_local_journal([], models))

    def test_local_benchmark_marks_complete_window_after_indexing(self):
        client = FakeClient([
            completion('{"query":"точность","fields":[],"restrictions":[]}'),
            completion("Ответ с источниками."),
        ])
        output = io.StringIO()

        def build_index(*args):
            print("INDEX_READY")
            return self.index

        def create_client(*args):
            print("CLIENT_CREATED")
            return client

        with tempfile.TemporaryDirectory() as directory:
            args = local_run_args(directory)
            with (
                patch("tenderchat.vectors.tokenizer", return_value=self.tokenizer),
                patch("tenderchat.vectors.Vectors"),
                patch("tenderchat.retrieval.Hybrid", side_effect=build_index),
                patch("tenderchat.checkpoint3.runner.OpenAIClient", side_effect=create_client),
                redirect_stdout(output),
            ):
                run_benchmark(args)
            rows = [json.loads(line) for line in args.output.read_text().splitlines()]
            self.assertEqual(len(rows), 1)

        lines = output.getvalue().splitlines()
        marker_lines = [line for line in lines if line.startswith('{"record_type":')]
        self.assertEqual(len(marker_lines), 2)
        start_line, end_line = marker_lines
        self.assertLess(lines.index("INDEX_READY"), lines.index(start_line))
        self.assertLess(lines.index(start_line), lines.index("CLIENT_CREATED"))
        start = json.loads(start_line)
        self.assertEqual(start["event"], "measurement_start")
        self.assertEqual(start["planned_runs"], 1)
        row_line = next(line for line in lines if line.startswith("server-local:15.1:"))
        self.assertLess(lines.index("CLIENT_CREATED"), lines.index(row_line))
        self.assertLess(lines.index(row_line), lines.index(end_line))
        end = json.loads(end_line)
        self.assertEqual(end["event"], "measurement_end")
        self.assertEqual(end["status"], "complete")
        self.assertEqual(end["completed_runs"], 1)
        self.assertGreaterEqual(end["elapsed_seconds"], 0)

    def test_local_benchmark_marks_unexpected_failure_incomplete(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            args = local_run_args(directory)
            with (
                patch("tenderchat.vectors.tokenizer", return_value=self.tokenizer),
                patch("tenderchat.vectors.Vectors"),
                patch("tenderchat.retrieval.Hybrid", return_value=self.index),
                patch(
                    "tenderchat.checkpoint3.runner.OpenAIClient",
                    side_effect=RuntimeError("constructor failed"),
                ),
                redirect_stdout(output),
            ):
                with self.assertRaisesRegex(RuntimeError, "constructor failed"):
                    run_benchmark(args)
            self.assertFalse(args.output.exists())

        lines = output.getvalue().splitlines()
        marker_lines = [line for line in lines if line.startswith('{"record_type":')]
        self.assertEqual(len(marker_lines), 2)
        self.assertEqual(json.loads(marker_lines[0])["event"], "measurement_start")
        end = json.loads(marker_lines[-1])
        self.assertEqual(end["event"], "measurement_end")
        self.assertEqual(end["status"], "incomplete")
        self.assertEqual(end["completed_runs"], 0)
        self.assertEqual(end["planned_runs"], 1)

    def test_cached_tokens_are_not_double_counted(self):
        usage = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 500}
        self.assertAlmostEqual(calculate_cost(usage, model_config()["pricing"]), 0.0168)

    def test_zero_cache_does_not_require_cached_token_tariff(self):
        usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20}
        pricing = model_config()["pricing"]
        pricing["cached_input_per_million"] = None
        self.assertAlmostEqual(calculate_cost(usage, pricing), 0.0014)

    def test_template_cannot_start_paid_run(self):
        config = {"template": True, "currency": "RUB", "expected_monthly_solved": 10,
                  "models": [model_config()]}
        with self.assertRaisesRegex(ValueError, "шаблон"):
            validate_config(config)


def journal_row(run_id, duration, input_tokens, output_tokens, provider_cost, status="ok"):
    return {
        "run_id": run_id,
        "case_id": run_id.split(":", 1)[1],
        "model_id": "test-model",
        "status": status,
        "duration_ms": duration,
        "error": {"stage": "answer", "message": "test"} if status != "ok" else None,
        "calls": [{
            "stage": "answer",
            "attempt": 1,
            "status": "ok",
            "input_tokens": input_tokens,
            "cached_input_tokens": 0,
            "output_tokens": output_tokens,
            "cost": provider_cost,
            "cost_source": "provider",
        }],
    }


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            journal_row("test-model:01.1", 10_000, 100, 20, 10),
            journal_row("test-model:01.2", 20_000, 200, 40, 10),
            journal_row("test-model:01.3", 30_000, 300, 60, 10, status="error"),
        ]
        self.reviews = {
            row["run_id"]: {"solved": row["case_id"] == "01.1"}
            for row in self.rows
        }
        self.config = {
            "currency": "RUB",
            "expected_monthly_solved": 10,
            "models": [model_config(fixed_monthly_cost=100)],
        }

    def test_quantiles_and_cost_include_unsuccessful_run(self):
        summary = analyze(self.rows, self.reviews, self.config)
        model = summary["models"]["test-model"]
        self.assertEqual(model["runs"], 3)
        self.assertEqual(model["solved"], 1)
        self.assertEqual(model["errors"], 1)
        self.assertEqual(model["metrics"]["duration_ms"]["p50"], 20_000)
        self.assertEqual(model["metrics"]["duration_ms"]["p90"], 28_000)
        self.assertEqual(model["metrics"]["duration_ms"]["p95"], 29_000)
        self.assertEqual(model["metrics"]["total_tokens"]["p50"], 240)
        self.assertEqual(model["total_cost"], 30)
        self.assertEqual(model["variable_cost_per_solved"], 30)
        self.assertEqual(model["monthly_budget"], 400)
        self.assertEqual(len(summary["issues"]), 1)

    def test_server_capacity_cost_and_intersection(self):
        summary = analyze(self.rows, self.reviews, self.config)
        server = {
            "source_model": "test-model",
            "purchase_cost": 36_000,
            "service_life_months": 36,
            "average_power_kw": 0.5,
            "electricity_price_per_kwh": 10,
            "hours_available_per_month": 720,
            "parallel_workers": 1,
            "target_utilization": 1,
            "seconds_per_full_run": 60,
            "remaining_external_cost_per_solved": 0,
        }
        result = summarize_server(server, summary["models"], self.config)
        self.assertEqual(result["capacity_solved_per_month"], 14_400)
        self.assertEqual(result["fixed_monthly_cost"], 1000)
        self.assertAlmostEqual(result["energy_variable_cost_per_solved"], 0.25)
        self.assertAlmostEqual(result["monthly_budget_at_expected_load"], 1002.5)
        self.assertAlmostEqual(result["full_monthly_cost_per_solved_at_expected_load"], 100.25)
        self.assertEqual(len(result["intersections"]), 1)
        self.assertAlmostEqual(result["intersections"][0]["solved_tasks_per_month"], 900 / 29.75)

    def test_recalculation_uses_current_tariff_not_stale_logged_cost(self):
        rows = self.rows[:1]
        rows[0]["calls"][0]["cost_source"] = "tariff"
        reviews = {rows[0]["run_id"]: {"solved": True}}
        summary = analyze(rows, reviews, self.config)
        # 100 входных × 10 + 20 выходных × 20, делённые на миллион.
        self.assertAlmostEqual(summary["models"]["test-model"]["total_cost"], 0.0014)

    def test_recalculation_prefers_provider_cost_over_unknown_cache_tariff(self):
        rows = self.rows[:1]
        call = rows[0]["calls"][0]
        call.update(
            cached_input_tokens=50,
            provider_reported_cost=0.01,
            provider_reported_currency="USD",
            cost_source="tariff",
        )
        config = {
            "currency": "RUB",
            "models": [model_config(
                provider_cost_currency="USD",
                provider_cost_conversion_rate=82.0458,
            )],
        }
        config["models"][0]["pricing"]["cached_input_per_million"] = None

        recalculated = recalculate_rows(rows, config)

        call = recalculated[0]["calls"][0]
        self.assertAlmostEqual(call["cost"], 0.820458)
        self.assertEqual(call["cost_source"], "provider")
        self.assertTrue(recalculated[0]["cost_complete"])
        self.assertNotIn("cost_error", call)

    def test_disputa_provider_cost_matches_full_open_weight_journal(self):
        directory = ROOT / "experiment" / "checkpoint-3"
        config = json.loads((directory / "config.disputa.json").read_text(encoding="utf-8"))
        rows = [
            json.loads(line)
            for line in (directory / "disputa-runs.jsonl").read_text(encoding="utf-8").splitlines()
            if line and json.loads(line)["model_id"] == "open-weight"
        ]
        recalculated = recalculate_rows(rows, config)
        reported = sum(
            call["provider_reported_cost"]
            for row in recalculated
            for call in row["calls"]
        )
        self.assertEqual(len(recalculated), 18)
        self.assertAlmostEqual(reported, 0.02522635, places=14)
        self.assertAlmostEqual(sum(row["cost"] for row in recalculated), 2.06971606683)
        self.assertTrue(all(row["cost_complete"] for row in recalculated))

    def test_tariff_cost_example_and_assumptions_are_in_report(self):
        rows = self.rows[:1]
        rows[0]["calls"][0]["cost_source"] = "tariff"
        reviews = {rows[0]["run_id"]: {"solved": True}}
        self.config["load_assumption"] = "Тестовое допущение о нагрузке."
        self.config["pricing_methodology"] = {
            "scope": "Тестовая методика тарифов.",
            "formula": "RUB = USD × 80.",
            "usd_rub_rate": 80,
            "rate_date": "2026-12-28",
            "rate_source_url": "https://example.com/rate",
        }
        summary = analyze(rows, reviews, self.config)
        self.assertEqual(summary["cost_example"]["run_id"], "test-model:01.1")
        self.assertAlmostEqual(summary["cost_example"]["total_cost"], 0.0014)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            write_analysis(summary, output)
            report = (output / "report.md").read_text(encoding="utf-8")
            self.assertIn("Пример расчёта одного запуска", report)
            self.assertIn("100 × 10", report)
            self.assertIn("0.001400000000 RUB", report)
            self.assertIn("Тестовое допущение о нагрузке.", report)
            self.assertIn("Тестовая методика тарифов.", report)

    def test_report_and_graph_are_generated_offline(self):
        summary = analyze(self.rows, self.reviews, self.config)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            write_analysis(summary, output)
            self.assertTrue((output / "summary.json").is_file())
            self.assertIn("Ошибки и пропуски", (output / "report.md").read_text(encoding="utf-8"))
            self.assertEqual((output / "costs.png").read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()