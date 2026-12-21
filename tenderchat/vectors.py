"""Локальные эмбеддинги BGE-M3, повторное использование по содержимому текста."""
from hashlib import sha256
from pathlib import Path
import os

import numpy as np
from tokenizers import Tokenizer

MODEL = "BAAI/bge-m3"
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
TOKENIZER_SHA = "21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08"
MODEL_FILES = ["config.json", "modules.json", "1_Pooling/config.json",
               "config_sentence_transformers.json", "sentence_bert_config.json",
               "pytorch_model.bin", "sentencepiece.bpe.model", "special_tokens_map.json",
               "tokenizer.json", "tokenizer_config.json"]


def download(directory):
    from huggingface_hub import snapshot_download
    snapshot_download(MODEL, revision=REVISION, token=False, allow_patterns=MODEL_FILES,
                      local_dir=str(directory), max_workers=4)


def tokenizer(directory):
    path = Path(directory) / "tokenizer.json"
    if sha256(path.read_bytes()).hexdigest() != TOKENIZER_SHA:
        raise ValueError("Файл токенизатора отличается от проверенной версии BGE-M3.")
    result = Tokenizer.from_file(str(path))
    result.no_truncation()
    result.no_padding()
    return result


class Vectors:
    def __init__(self, directory, cache, device="auto"):
        self.directory = directory
        self.cache = Path(cache) / REVISION
        self.cache.mkdir(parents=True, exist_ok=True)
        self.model = None
        self.device = device
        self.computed = 0

    def _load(self):
        import torch
        from sentence_transformers import SentenceTransformer

        if self.device == "auto":
            self.device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.model = SentenceTransformer(str(Path(self.directory).resolve()),
                                         device=self.device, local_files_only=True,
                                         trust_remote_code=False)
        if self.model.max_seq_length < 514:
            raise ValueError("Лимит модели не позволяет обработать фрагмент целиком.")

    def encode(self, texts):
        keys = [sha256(t.encode()).hexdigest() for t in texts]
        unique = dict(zip(keys, texts))
        missing = [k for k in unique if not (self.cache / (k + ".npy")).is_file()]
        if missing and self.model is None:
            self._load()
        missing.sort(key=lambda k: len(unique[k]), reverse=True)
        for start in range(0, len(missing), 32):
            batch = missing[start:start + 32]
            vectors = self.model.encode([unique[k] for k in batch], batch_size=8,
                                        normalize_embeddings=True, show_progress_bar=False,
                                        convert_to_numpy=True)
            for key, vec in zip(batch, vectors, strict=True):
                temp = self.cache / f"{key}.{os.getpid()}.tmp"
                with temp.open("wb") as stream:
                    np.save(stream, vec.astype("float32"), allow_pickle=False)
                temp.replace(self.cache / (key + ".npy"))
            self.computed += len(batch)
        array = np.stack([np.load(self.cache / (k + ".npy"), allow_pickle=False) for k in keys])
        if array.shape != (len(texts), 1024) or not np.isfinite(array).all():
            raise ValueError("Некорректный размер или значения векторов BGE-M3.")
        return array
