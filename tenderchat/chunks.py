"""Разбиение подготовленных документов с сохранением исходных координат."""
import re
from itertools import groupby

LIMIT = 512
OVERLAP = 64


def _part(location, text):
    return {"location": location, "text": text}


def _windows(parts, encode, prefix=""):
    """Режем исходную строку по смещениям токенов, без декодирования и потери пробелов."""
    text = "\n".join(p["text"] for p in parts)
    offsets = encode(text).offsets
    if not offsets:
        return
    budget = LIMIT - len(encode(prefix).ids)
    if budget <= OVERLAP:
        raise ValueError("Заголовок не оставляет места для текста и перекрытия.")
    spans = []
    pos = 0
    for part in parts:
        end = pos + len(part["text"])
        spans.append((pos, end, part))
        pos = end + 1
    i = cursor = 0
    while i < len(offsets):
        start = offsets[i][0] if i else 0
        j = min(i + budget, len(offsets))
        # Начало фрагмента внутри слова иногда меняет число токенов.
        while True:
            stop = len(text) if j == len(offsets) else offsets[j][0]
            block = prefix + text[start:stop]
            if len(encode(block).ids) <= LIMIT:
                break
            j -= 1
            if j <= i + OVERLAP:
                raise ValueError("Недостаточно места для фрагмента.")
        while cursor < len(spans) and spans[cursor][1] <= start:
            cursor += 1
        clipped = []
        for n in range(cursor, len(spans)):
            a, b, part = spans[n]
            if a >= stop:
                break
            piece = text[max(a, start):min(b, stop)]
            if piece:
                clipped.append({**part, "text": piece})
        if clipped:
            yield block, clipped
        if j == len(offsets):
            break
        i = j - OVERLAP


def _column(address):
    return address.rstrip("0123456789")


def _number(column):
    n = 0
    for c in column:
        n = n * 26 + ord(c) - ord("A") + 1
    return n


def _cell_text(cell):
    if "value" in cell:
        return "" if cell["value"] is None else str(cell["value"])
    return cell.get("text", " ".join(p["text"] for p in cell.get("paragraphs", [])))


def _rows(table):
    excel = "sheet" in table
    base = {"sheet": table["sheet"]} if excel else {"table": table["table"]}
    merged = {m.split(":")[0]: m for m in table.get("merged", [])}
    sections = []
    for section in table.get("sections", []):
        first, last = map(int, re.findall(r"\d+", section["header"]))
        sections.append((section["first"], section["last"], tuple(range(first, last + 1))))
    standard = tuple(table.get("header_rows", []))
    all_headers = set(standard)
    for _, _, rows in sections:
        all_headers.update(rows)
    lookup = {}
    for row in table["rows"]:
        if row["row"] not in all_headers:
            continue
        for c in row["cells"]:
            address = c["address"]
            col = _number(_column(address))
            span = c.get("colspan", 1)
            if address in merged:
                span = _number(_column(merged[address].split(":")[1])) - col + 1
            value = _cell_text(c)
            if value:
                for n in range(col, col + span):
                    lookup[row["row"], n] = {"cell": address, "text": value}
    for row in table["rows"]:
        index = row["row"]
        headers = () if index in all_headers else next(
            (h for a, b, h in sections if a <= index <= b), standard)
        cells = []
        for c in row["cells"]:
            addr = c["address"]
            col = _number(_column(addr))
            loc = dict(base, cell=addr, headers=[lookup[h, col] for h in headers
                                                 if (h, col) in lookup])
            if addr in merged:
                loc["merged"] = merged[addr]
            if "paragraphs" in c:
                parts = [_part(dict(loc, p=p["p"]), p["text"])
                         for p in c["paragraphs"] if p["text"]]
            else:
                value = _cell_text(c)
                parts = [_part(loc, value)] if value else []
            if parts:
                cells.append(parts)
        if cells:
            yield headers, cells


def _render(rows):
    parts = [p for row in rows for cell in row for p in cell]
    headers = {h["cell"]: h["text"] for p in parts for h in p["location"]["headers"]}
    prefix = " | ".join(headers.values()) + "\n" if headers else ""
    text = "\n".join(" | ".join("\n".join(p["text"] for p in cell) for cell in row)
                     for row in rows)
    return prefix + text, parts


def _table_chunks(table, encode):
    """В пределах раздела группируем сначала строки, затем ячейки длинной строки."""
    def fits(rows):
        return len(encode(_render(rows)[0]).ids) <= LIMIT

    for _, section in groupby(_rows(table), key=lambda row: row[0]):
        group = []
        for _, row in section:
            if fits(group + [row]):
                group.append(row)
                continue
            if group:
                yield _render(group)
                group = []
            if fits([row]):
                group.append(row)
                continue
            cells = []
            for cell in row:
                if fits([cells + [cell]]):
                    cells.append(cell)
                    continue
                if cells:
                    yield _render([cells])
                    cells = []
                if fits([[cell]]):
                    cells.append(cell)
                else:
                    heads = cell[0]["location"]["headers"]
                    prefix = " | ".join(h["text"] for h in heads) + "\n" if heads else ""
                    yield from _windows(cell, encode, prefix)
            if cells:
                yield _render([cells])
        if group:
            yield _render(group)


def _document(doc, encode):
    paragraphs = [_part({"p": p["p"]}, p["text"]) for p in doc.get("paragraphs", [])
                  if p["text"]]
    if paragraphs:
        yield from _windows(paragraphs, encode)
    for table in [*doc.get("tables", []), *doc.get("sheets", [])]:
        yield from _table_chunks(table, encode)
    for note in doc.get("footnotes", []):
        loc = {"footnote": note["id"], "ref_p": note["ref_p"]}
        yield from _windows([_part(loc, note["text"])], encode)
    for header in doc.get("headers", []):
        yield from _windows([_part({"header": header["part"]}, header["text"])], encode)
    for i, figure in enumerate(doc.get("figures", []), 1):
        loc = {"figure": i, **{k: v for k, v in figure.items() if k != "text"}}
        yield from _windows([_part(loc, figure["text"])], encode)


def build_chunks(pack: dict, tokenizer) -> list[dict]:
    """Возвращает фрагменты применимых документов одной закупки в стабильном порядке."""
    if tokenizer.truncation is not None or tokenizer.padding is not None:
        raise ValueError("Отключите автоматическое сокращение и дополнение токенов.")

    def encode(text):
        return tokenizer.encode(text, add_special_tokens=False)

    chunks = []
    for doc in pack["documents"]:
        for i, (text, parts) in enumerate(_document(doc, encode), 1):
            chunks.append({"id": f"{doc['id']}:{i:06d}", "purchase": pack["purchase"],
                           "document": doc["id"], "revision": doc["revision_sha256"],
                           "path": doc["path"], "text": text, "parts": parts})
    return chunks
