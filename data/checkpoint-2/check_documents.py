"""Проверка зафиксированного набора документов без сети и внешних зависимостей."""
import hashlib
import json
from pathlib import Path


def check(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    packs = manifest["purchases"]
    paths = {path.relative_to(root).as_posix() for path in (root / "documents").glob("*.json")}
    if len(packs) != 6 or len(paths) != 6 or {p["file"] for p in packs} != paths:
        raise ValueError("Ожидаются ровно шесть файлов из реестра.")
    ids = set()
    for pack in packs:
        name = pack["file"]
        raw = (root / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(raw).hexdigest() != pack["sha256"]:
            raise ValueError(f"{name}. Содержимое отличается от проверенной версии.")
        data = json.loads(raw.decode("utf-8"))
        key = data["purchase"]
        if key in ids or key != pack["id"] or data["sample"] != pack["sample"]:
            raise ValueError(f"{name}. Проверьте номер закупки и назначение набора.")
        ids.add(key)
        docs = data["documents"]
        versions = {d["revision_sha256"] for d in docs}
        files = [a["id"] for d in docs for a in [d, *d.get("aliases", [])]]
        if (len(versions) != len(docs) or len(versions) != pack["unique_documents"]
                or len(files) != len(set(files)) or len(files) != pack["files"]
                or any(not item.startswith(key + ".") for item in files)):
            raise ValueError(f"{name}. Нарушен состав документов.")
        sheets = [s for d in docs for s in d.get("sheets", [])]
        cells = [c for s in sheets for row in s["rows"] for c in row["cells"]]
        counts = {
            "sheets": len(sheets),
            "cells": len(cells),
            "formulas": sum(c.get("formula_cached", False) for c in cells),
            "footnotes": sum(len(d.get("footnotes", [])) for d in docs),
            "tables": sum(len(d.get("tables", [])) for d in docs),
            "figures": sum(len(d.get("figures", [])) for d in docs),
        }
        if any(pack[k] != v for k, v in counts.items()) or any(c["value"] is None for c in cells):
            raise ValueError(f"{name}. Состав извлечённых данных отличается от реестра.")
        print(f"Закупка {key}. Проверено уникальных документов {len(docs)}, листов Excel {len(sheets)}.")
    print("Все шесть комплектов совпадают с локальным реестром.")


if __name__ == "__main__":
    check(Path(__file__).resolve().parent)
