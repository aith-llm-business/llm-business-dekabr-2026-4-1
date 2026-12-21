"""Проверки поиска и сокращения запроса без загрузки модели."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from tokenizers import Tokenizer, models, pre_tokenizers

from tenderchat import assembly
from tenderchat.planning import Plan, fingerprint, fit_input, plan_input, replay
from tenderchat.retrieval import Hybrid, IncompletePack, fuse, terms

DATA = Path(__file__).resolve().parents[1] / "data" / "checkpoint-2"


def fixture(name):
    return json.loads((DATA / "profile" / f"{name}.json").read_text(encoding="utf-8"))


def pack(key):
    docs = [{"id": f"{key}.{i}", "path": str(i), "revision_sha256": str(i) * 64,
             "paragraphs": [{"p": 1, "text": text}]}
            for i, text in enumerate(["Акт выполненных работ", "Реестр договоров"], 1)]
    return dict(purchase=key, documents=docs), dict(id=key, unique_documents=2, files=2)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tok = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
        tok.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
        self.tok = tok
        self.vectors = Mock()
        self.vectors.encode.side_effect = lambda texts: np.ones((len(texts), 2)) / np.sqrt(2)
        self.schema = fixture("fields")
        self.profile = fixture("profile")
        self.rules = fixture("restrictions")
        self.history = [("Кто подписывает?", "Заказчик."), ("Что именно?", "Акт.")]

    def test_isolation_and_stemming(self):
        self.assertEqual(terms("Акт"), terms("акты"))
        a = Hybrid(*pack("A"), self.tok, self.vectors)
        before = a.search("акты")
        b = Hybrid(*pack("B"), self.tok, self.vectors)
        self.assertNotEqual(before, b.search("акты"))
        self.assertEqual(before, a.search("акты"))
        self.assertEqual(list(before[1]["bm25"]), ["A.1:000001"])
        self.assertEqual(before[0][0]["text"], "Акт выполненных работ")

    def test_missing_attachment_stops_before_chunking(self):
        data, entry = pack("A")
        entry["files"] += 1
        with patch("tenderchat.retrieval.build_chunks") as split:
            with self.assertRaisesRegex(IncompletePack, "полный комплект"):
                Hybrid(data, entry, self.tok, self.vectors)
            split.assert_not_called()
        self.vectors.encode.assert_not_called()

    def test_tied_ranks_and_deduplication(self):
        self.assertEqual(fuse(["c", "a", "b"], ["d", "b", "a"]), ["a", "b", "c", "d"])

    def test_replay_is_bound_to_question_history_and_schema(self):
        data = plan_input("A", "Кто?", self.history, self.schema, self.rules)
        record = {"input_sha256": fingerprint(data),
                  "response": dict(query="Стороны", fields=[], restrictions=[])}
        self.assertEqual(replay(data, record).query, "Стороны")
        for key, changed in [("purchase", "B"), ("history", []), ("question", "?"), ("schema", {})]:
            with self.assertRaises(ValueError):
                replay({**data, key: changed}, record)

    def test_first_call_keeps_newest_pair(self):
        data = plan_input("A", "Кто?", self.history, self.schema, self.rules)
        expected = dict(data, history=self.history[1:])
        budget = len(self.tok.encode(json.dumps(expected, ensure_ascii=False, indent=2),
                                     add_special_tokens=False).ids)
        self.assertEqual(fit_input(data, self.tok, budget), expected)
        self.assertEqual(len(data["history"]), 2)
        with self.assertRaises(ValueError):
            fit_input(data, self.tok, 1)

    def test_invalid_identifiers_excluded(self):
        plan = Plan(query="Акты", fields=["projects", "contracts.technologies", "company.workflow"],
                    restrictions=["unknown"])
        profile, rules, errors = assembly.select(plan, self.schema, self.profile, self.rules)
        self.assertEqual(list(profile["fields"]), ["company.workflow"])
        self.assertEqual(profile["tables"], {})
        self.assertEqual(rules, [])
        self.assertEqual(len(errors), 3)

    def test_empty_list_and_timestamp_survive_history_and_chunk_trimming(self):
        index = Hybrid(*pack("A"), self.tok, self.vectors)
        plan = Plan(query="Какие лицензии?", fields=["licenses.name"], restrictions=[])
        for state in ("Нет данных", "Отсутствуют"):
            flag = {"value": state, "changed_at": "2026-06-01T10:00:00+03:00"}
            self.profile["completeness"]["licenses"] = flag
            # Первый замер, удаление каждой пары, затем последнего фрагмента.
            counter = Mock()
            counter.encode.side_effect = [SimpleNamespace(ids=range(n)) for n in
                                          (7550, 7350, 7260, 7168)]
            ctx = assembly.assemble(index, counter, "А они?", self.history, plan,
                                    self.schema, self.profile, self.rules)
            prompts = [json.loads(c.args[0].split("\n", 1)[1]) for c in counter.encode.call_args_list]
            self.assertEqual([len(p["history"]) for p in prompts], [2, 1, 0, 0])
            self.assertEqual([len(p["sources"]) for p in prompts], [2, 2, 2, 1])
            self.assertEqual(prompts[1]["history"][0], list(self.history[1]))
            self.assertEqual(ctx["chunks"][0]["id"], ctx["ranks"]["rrf"][0])
            self.assertEqual(ctx["profile"]["tables"], {"licenses": []})
            self.assertEqual(ctx["profile"]["completeness"], {"licenses": flag})
            self.assertEqual(ctx["tokens_after"], 7168)
            self.assertFalse(ctx["errors"])

    def test_oversized_current_question_is_never_cut(self):
        index = Hybrid(*pack("A"), self.tok, self.vectors)
        question = "Сроки " * 8000
        plan = Plan(query="Сроки", fields=[], restrictions=[])
        ctx = assembly.assemble(index, self.tok, question, [], plan,
                                self.schema, self.profile, self.rules)
        self.assertTrue(ctx["errors"])
        self.assertEqual(ctx["question"], question)
        self.assertEqual(ctx["chunks"], [])
