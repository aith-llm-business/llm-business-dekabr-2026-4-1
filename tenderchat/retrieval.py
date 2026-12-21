"""Два независимых способа поиска в документах одной закупки."""
import re

import bm25s
import Stemmer

from .chunks import build_chunks

DEPTH = 10
TOP = 5
RRF_K = 60


def terms(text):
    return Stemmer.Stemmer("russian").stemWords(re.findall(r"[^\W_]+", text.lower()))


def fuse(*lists):
    scores = {}
    for ranking in lists:
        for rank, key in enumerate(ranking, 1):
            scores[key] = scores.get(key, 0) + 1 / (RRF_K + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


class IncompletePack(ValueError):
    """Поиск откладывается до получения всех документов."""


class Hybrid:
    def __init__(self, pack, entry, tokenizer, vectors):
        self.purchase = pack["purchase"]
        docs = pack["documents"]
        actual = sum(1 + len(d.get("aliases", [])) for d in docs)
        if (entry["id"] != self.purchase or len(docs) != entry["unique_documents"]
                or actual != entry["files"] or not docs):
            raise IncompletePack(f"Закупка {self.purchase}. Ожидаем полный комплект документов.")
        chunks = build_chunks(pack, tokenizer)
        self.chunks = {item["id"]: item for item in chunks}
        if len(chunks) != len(self.chunks) or not chunks:
            raise ValueError("Нет фрагментов или их идентификаторы повторяются.")
        self.keys = list(self.chunks)
        texts = [c["text"] for c in chunks]
        self.lexical = bm25s.BM25(method="lucene", k1=1.5, b=0.75)
        self.lexical.index([terms(s) for s in texts], show_progress=False)
        self.vectors = vectors
        self.matrix = vectors.encode(texts)

    def _best(self, scores, positive=False):
        pairs = [(key, float(s)) for key, s in zip(self.keys, scores, strict=True)
                 if not positive or s > 0]
        return dict(sorted(pairs, key=lambda pair: (-pair[1], pair[0]))[:DEPTH])

    def search(self, query):
        tokens = terms(query)
        words = self._best(self.lexical.get_scores(tokens), positive=True) if tokens else {}
        dense = self._best(self.matrix @ self.vectors.encode([query])[0])
        ranked = fuse(words, dense)
        return ([self.chunks[k] for k in ranked[:TOP]],
                {"bm25": words, "bge_m3": dense, "rrf": ranked})
