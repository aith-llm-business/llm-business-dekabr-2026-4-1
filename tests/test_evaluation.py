"""Контрольные контексты без индекса, модели и обращения к сети."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from tenderchat.evaluation import evaluate, report
from tenderchat.planning import fingerprint

DATA = Path(__file__).resolve().parents[1] / "data" / "checkpoint-2"
if not DATA.exists():
    DATA = Path.cwd() / "data" / "checkpoint-2"
sys.path.insert(0, str(DATA))
from check_cases import Case, read


def fixture(turn_id):
    """Составляем заведомо полный контекст для проверки расчёта метрики."""
    key, n = turn_id.split(".")
    case = Case.model_validate(read(DATA / "cases" / f"{key}.json"))
    pack = read(DATA / "documents" / f"{key}.json")
    profile = read(DATA / "profile/profile.json")
    rules = read(DATA / "profile/restrictions.json")
    question, history = case.dialogue_input(int(n) - 1)
    expected = case.expected[turn_id]
    allowed = expected.allowed_profile
    fields = {**profile["fields"], **profile["characteristics"]}
    tables = {
        table: [{k: v for k, v in row.items() if k in allowed} for row in rows]
        for table, rows in profile["tables"].items()
        if any(k.startswith(table + ".") for k in allowed)
    }
    ctx = dict(
        purchase=key, question=question, query=question, history=history, chunks=[],
        profile=dict(fields={k: fields[k] for k in allowed if k in fields},
                     tables=tables, completeness={k: profile["completeness"][k]
                                                 for k in expected.completeness}),
        restrictions=[], errors=[], tokens_before=2000, tokens_after=2000,
    )
    chunks = {}
    for name in expected.required:
        item = case.evidence[name]
        if item.kind == "restriction":
            ctx["restrictions"].extend(r for r in rules["rules"] if r["id"] == item.rule_id)
        if item.kind != "document":
            continue
        doc = next(d for d in pack["documents"] if d["id"] == item.document)
        chunk = chunks.setdefault(item.document, dict(
            id=item.document, purchase=key, document=item.document,
            revision=item.revision, path=doc["path"], text="", parts=[]))
        for part in (item, *item.also):
            loc = part.location.copy()
            text = part.quote
            if "sheet" in loc:
                sheet = next(s for s in doc["sheets"] if s["sheet"] == loc["sheet"])
                text = next(str(c["value"]) for r in sheet["rows"] for c in r["cells"]
                            if c["address"] == loc["cell"])
            if "table" in loc:
                table = next(t for t in doc["tables"] if t["table"] == loc["table"])
                cell = next(c for r in table["rows"] for c in r["cells"] if c["address"] == loc["cell"])
                text = next(p["text"] for p in cell["paragraphs"] if p["p"] == loc["p"])
                if any(g.check == "full_cell" and g.source.endswith("/" + loc["cell"])
                       for g in expected.gaps):
                    for p in cell["paragraphs"]:
                        chunk["parts"].append(dict(location=dict(loc, p=p["p"]), text=p["text"]))
                        chunk["text"] += p["text"] + "\n"
            chunk["parts"].append(dict(location=loc, text=text))
            chunk["text"] += "\n".join(h["text"] for h in loc.get("headers", [])) + "\n" + text + "\n"
    ctx["chunks"] = list(chunks.values())
    return case, turn_id, ctx, pack, profile, rules


class EvaluationTests(unittest.TestCase):
    def test_all_questions(self):
        for f in (DATA / "cases").glob("*.json"):
            for turn_id in read(f)["expected"]:
                with self.subTest(turn=turn_id):
                    result = evaluate(*fixture(turn_id))
                    self.assertTrue(result["passed"], (result["errors"], result["missing"]))
                    self.assertEqual(result["recall"], 1)

    def test_alternatives_and_overlap(self):
        args = fixture("15.2")
        chunk = args[2]["chunks"][0]
        alternative = args[0].evidence["pipeline"].alternatives[0]
        chunk["parts"][0] = dict(location=alternative.location, text=alternative.quote)
        chunk["text"] += alternative.quote
        self.assertEqual(evaluate(*args)["found"], 2)
        chunk["parts"].pop()
        chunk["parts"] *= 2
        self.assertEqual(evaluate(*args)["found"], 1)

    def test_one_missing_cell_in_group(self):
        args = fixture("15.3")
        chunk = args[2]["chunks"][0]
        chunk["parts"] = [p for p in chunk["parts"] if p["location"]["cell"] != "A9"]
        self.assertEqual(evaluate(*args)["missing"], ["product"])

    def test_history_and_matching_text_in_another_row_do_not_count(self):
        args = fixture("38.3")
        part = args[2]["chunks"][0]["parts"][0]
        part["location"].update(p=116, cell="A4")
        self.assertEqual(evaluate(*args)["missing"], ["proof"])
        self.assertEqual(evaluate(*args)["found"], 5)

    def test_null_is_not_a_missing_field(self):
        args = fixture("03.3")
        del args[2]["profile"]["tables"]["contracts"][1]["contracts.acceptance_copy"]
        row = evaluate(*args)
        self.assertEqual(row["recall"], 1)
        self.assertFalse(row["passed"])
        self.assertIn("D02", str(row["errors"]))

    def test_incomplete_cell_and_overlap(self):
        args = fixture("31.1")
        chunk = args[2]["chunks"][0]
        a, b = chunk["parts"]
        original = a["text"]
        a["text"] = original[:105]
        b["text"] = original[88:]
        self.assertTrue(evaluate(*args)["passed"])
        a["text"] = a["text"][2:]
        row = evaluate(*args)
        self.assertEqual(row["recall"], 1)
        self.assertFalse(row["passed"])

    def test_wrong_purchase_revision_and_path(self):
        for field in ("purchase", "revision", "path"):
            with self.subTest(field=field):
                args = fixture("29.1")
                args[2]["chunks"][0][field] = "?"
                row = evaluate(*args)
                self.assertEqual(row["recall"], 0)
                self.assertTrue(row["errors"])

    def test_extra_field_or_wrong_completeness(self):
        args = fixture("38.3")
        actual = args[2]["profile"]
        actual["fields"]["company.workflow"] = args[4]["characteristics"]["company.workflow"]
        row = evaluate(*args)
        self.assertFalse(row["passed"])
        self.assertEqual(row["recall"], 1)
        self.assertIn("company.workflow", str(row["errors"]))
        actual["fields"].clear()
        actual["completeness"].clear()
        self.assertFalse(evaluate(*args)["passed"])

    def test_changed_chunk_text_and_unrequested_restriction(self):
        args = fixture("12.1")
        original = {c["id"]: fingerprint(c) for c in args[2]["chunks"]}
        args[2]["chunks"][0]["text"] += " Недостоверное условие."
        row = evaluate(*args, originals=original)
        self.assertFalse(row["passed"])
        self.assertTrue(row["missing"])
        args = fixture("12.1")
        args[2]["restrictions"].append(args[5]["rules"][0])
        row = evaluate(*args)
        self.assertFalse(row["passed"])
        self.assertEqual(row["recall"], 1)

    def test_report_uses_only_second_set_and_escapes_text(self):
        rows = [evaluate(*fixture(i)) for i in ("12.1", "15.1", "29.1")]
        rows[1].update(recall=1 / 3, found=1, passed=False)
        path = Mock()
        report(rows, {"comment": "<script>alert(1)</script>"}, path)
        html = path.write_text.call_args.args[0]
        self.assertIn("66,7 %", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
