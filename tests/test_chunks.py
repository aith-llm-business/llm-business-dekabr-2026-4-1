"""Проверка разбиения без сети. Синтетический токенизатор считает слова."""
import unittest

from tokenizers import Tokenizer, models, pre_tokenizers

from tenderchat.chunks import build_chunks


def _row(number, *values):
    return {"row": number, "cells": [
        {"address": f"{column}{number}", "value": value}
        for column, value in zip("ABC", values)
    ]}


def _sheet(*rows):
    return {"sheet": "Тест", "sections": [{"first": 3, "last": 20, "header": "A2:B2"}],
            "merged": ["A1:B1"], "rows": [_row(1, "Реестр"), _row(2, "Код", "Срок"), *rows]}


class ChunkTests(unittest.TestCase):
    def setUp(self):
        self.tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
        self.tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()

    def chunks(self, **content):
        doc = {"id": "01.01", "revision_sha256": "a" * 64, "path": "архив / документ", **content}
        pack = {"purchase": "01", "documents": [doc]}
        chunks = build_chunks(pack, self.tokenizer)
        self.assertEqual(chunks, build_chunks(pack, self.tokenizer))
        self.assertEqual(len(chunks), len({chunk["id"] for chunk in chunks}))
        for chunk in chunks:
            self.assertEqual(chunk["purchase"], "01")
            self.assertEqual(chunk["document"], doc["id"])
            self.assertEqual(chunk["revision"], doc["revision_sha256"])
            self.assertEqual(chunk["path"], doc["path"])
            self.assertLessEqual(len(self.tokenizer.encode(chunk["text"],
                                                          add_special_tokens=False).ids), 512)
            for part in chunk["parts"]:
                self.assertIn(part["text"], chunk["text"])
                for header in part["location"].get("headers", []):
                    self.assertIn(header["text"], chunk["text"])
        return chunks

    def test_text_overlap_and_original_coordinates(self):
        text = " ".join(f"слово{i}" for i in range(1100))
        chunks = self.chunks(paragraphs=[{"p": 7, "text": text}])
        self.assertEqual(len(chunks), 3)
        for i, chunk in enumerate(chunks):
            self.assertEqual(chunk["parts"][0]["location"], {"p": 7})
            self.assertEqual(chunk["text"].split(), text.split()[448*i:448*i + 512])

    def test_whole_rows_then_columns_and_repeated_headers(self):
        sheet = _sheet(_row(3, 0, "час " * 280), _row(4, 1, "день " * 280),
                       _row(5, "код " * 290, "год " * 290))
        sheet["rows"][2]["cells"][0]["formula_cached"] = True
        chunks = self.chunks(sheets=[sheet, {"sheet": "Другой", "rows": [_row(1, "Итого")]}])
        self.assertEqual(chunks[0]["parts"][0]["location"]["merged"], "A1:B1")
        self.assertEqual(chunks[-1]["parts"][0]["location"]["sheet"], "Другой")
        groups = [c["parts"] for c in chunks if c["parts"][0]["location"]["headers"]]
        self.assertEqual([[p["location"]["cell"] for p in group] for group in groups],
                         [["A3", "B3"], ["A4", "B4"], ["A5"], ["B5"]])
        self.assertEqual(groups[0][0]["text"], "0")
        self.assertEqual(groups[-1][0]["location"]["headers"], [{"cell": "B2", "text": "Срок"}])

    def test_long_cell_keeps_header_and_overlap(self):
        text = " ".join(str(i) for i in range(1250))
        chunks = self.chunks(sheets=[_sheet(_row(3, text))])
        parts = [p for c in chunks for p in c["parts"] if p["location"]["cell"] == "A3"]
        self.assertEqual(len(parts), 3)
        words = []
        for i, part in enumerate(parts):
            self.assertEqual(part["location"]["headers"], [{"cell": "A2", "text": "Код"}])
            current = part["text"].split()
            if i:
                self.assertEqual(words[-64:], current[:64])
            words.extend(current[64:] if i else current)
        self.assertEqual(words, text.split())

    def test_word_html_and_additional_sources(self):
        tables = [
            {"table": 1, "header_rows": [1], "rows": [
                {"row": 1, "cells": [{"address": "A1", "paragraphs": [{"p": 2, "text": "Условие"}]}]},
                {"row": 2, "cells": [{"address": "A2", "paragraphs": [{"p": 5, "text": "Оплата"}]}]},
            ]},
            {"table": 2, "header_rows": [], "rows": [
                {"row": 1, "cells": [{"address": "A1", "text": "Цена"}]},
            ]},
        ]
        chunks = self.chunks(tables=tables, footnotes=[{"id": "7", "ref_p": [5], "text": "Сноска"}],
                             headers=[{"part": "header.xml", "text": "Колонтитул"}],
                             figures=[{"sheet": "Лист", "anchor": "D3", "text": "x^2"}])
        locations = {p["text"]: p["location"] for c in chunks for p in c["parts"]}
        self.assertEqual(locations["Оплата"], {"table": 1, "p": 5, "cell": "A2",
                                              "headers": [{"cell": "A1", "text": "Условие"}]})
        self.assertEqual(locations["Цена"], {"table": 2, "cell": "A1", "headers": []})
        self.assertEqual(locations["Сноска"], {"footnote": "7", "ref_p": [5]})
        self.assertEqual(locations["Колонтитул"]["header"], "header.xml")
        self.assertEqual(locations["x^2"]["anchor"], "D3")
