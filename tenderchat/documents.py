"""Чтение разрешённых вложений в памяти. Содержимое никогда не запускается."""
import io
import ipaddress
import os
import re
import socket
import zipfile
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

LIMIT = 8_000_000
EXPANDED = 24_000_000
MAX_TEXT = 100_000


class SafeError(Exception):
    """Сообщение без URL, секретов и тела внешнего ответа."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_url(req, timeout=25):
    return build_opener(ProxyHandler({}), NoRedirect).open(req, timeout=timeout)


def download(url):
    allowed = {x.strip().lower() for x in os.getenv("TENDER_FILE_HOSTS", "").split(",") if x.strip()}
    if not isinstance(url, str) or not url:
        raise SafeError("Нет открытой ссылки на файл.")
    try:
        u = urlsplit(url)
        if (u.scheme != 'https' or u.hostname not in allowed or u.port not in (443, None)
                or u.username is not None or u.password is not None):
            raise SafeError("Адрес файла вне списка разрешённых HTTPS-источников.")
        addrs = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
        if not addrs or any(not ipaddress.ip_address(a[4][0]).is_global for a in addrs):
            raise SafeError("Адрес файла недоступен для публичной загрузки.")
        # Отдельный запрос без токена Контура и без автоматического перехода по ссылкам.
        with open_url(Request(url)) as response:
            data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise SafeError("Превышен лимит загрузки.")
        return data
    except SafeError:
        raise
    except Exception:
        raise SafeError("Файл не загрузился. Проверьте доступ и ссылку на площадке.") from None


def clean(text):
    text = re.sub(r'https?://\S+', '[ссылка]', str(text), flags=re.I)
    text = re.sub(r'[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}', '[почта]', text, flags=re.I)
    text = re.sub(r'(?<!\d)(?:\+?[78][\s()-]*)?(?:\d[\s()-]*){10,12}(?!\d)', '[номер] ', text)
    return re.sub(r'\s+', ' ', text).strip()


def inspect_archive(archive):
    items = archive.infolist()
    if len(items) > 160 or sum(f.file_size for f in items) > EXPANDED:
        raise SafeError("Архив превышает лимит распаковки.")
    if len(set(f.filename for f in items)) != len(items):
        raise SafeError("Повтор имён в архиве.")
    for f in items:
        p = PurePosixPath(f.filename.replace('\\', '/'))
        if (p.is_absolute() or '..' in p.parts or ':' in str(p) or f.flag_bits & 1
                or (f.external_attr >> 16) & 0o170000 == 0o120000):
            raise SafeError("Недопустимый путь, ссылка или шифрование архива.")
    return [f for f in items if not f.is_dir()]


def extract(filename, data, depth=0):
    """Возвращает только читаемые фрагменты и независимый список пробелов."""
    rows, issues = [], []
    def issue(reason):
        issues.append({'file': filename, 'reason': reason})
    try:
        if len(data) > LIMIT:
            raise SafeError('Превышен лимит файла.')
        ext = PurePosixPath(filename).suffix.lower()
        if ext == '.zip':
            if depth:
                raise SafeError("Вложенный ZIP нужно проверить вручную.")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                items = inspect_archive(z)
                if len(items) > 20:
                    raise SafeError('Слишком много вложений в ZIP.')
                for item in items:
                    name = filename + '/' + item.filename
                    try:
                        part, errs = extract(name, z.read(item), depth+1)
                        rows.extend(part)
                        issues.extend(errs)
                    except Exception:
                        issues.append({'file': name, 'reason': 'Не удалось извлечь вложение.'})
        elif ext == '.docx':
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                inspect_archive(z)
                doc = z.read('word/document.xml')
            if len(doc) > LIMIT or b'<!DOCTYPE' in doc.upper() or b'<!ENTITY' in doc.upper():
                raise SafeError('Неподдерживаемая структура DOCX.')
            root = ET.fromstring(doc)
            ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
            for num, p in enumerate(root.iter(ns+'p'), 1):
                line = clean(''.join(n.text or '' for n in p.iter(ns+'t')))
                if line:
                    rows.append((filename, f'абз. {num}', line))
        elif ext == '.pdf':
            try:
                from pypdf import PdfReader
            except ImportError:
                raise SafeError('Установите pypdf для чтения PDF.') from None
            pdf = PdfReader(io.BytesIO(data))
            if pdf.is_encrypted or len(pdf.pages) > 120:
                raise SafeError('PDF зашифрован или содержит более 120 страниц.')
            for page_no, page in enumerate(pdf.pages, 1):
                value = clean(page.extract_text() or '')
                if value:
                    rows.append((filename, f'с. {page_no}', value))
                else:
                    issue(f'Нет текстового слоя на с. {page_no}.')
        else:
            raise SafeError('Формат вне поддержки PDF, DOCX и ZIP.')
    except SafeError as err:
        issue(str(err))
    except Exception:
        issue('Ошибка чтения документа.')
    if not rows and not issues:
        issue('Извлекаемый текст отсутствует.')
    return rows, issues


def read_files(docs, demo=False):
    snippets, issues, total = [], [], 0
    if not docs:
        issues.append({'file': None, 'reason': 'Нет доступных документов.'})
    if len(docs) > 10:
        issues.append({'file': None, 'reason': 'Обработаны только первые 10 документов.'})
    for item in docs[:10]:
        if not isinstance(item, dict):
            issues.append({'file': None, 'reason': 'Документ скрыт.'})
            continue
        name = item.get('file' if demo else 'FileName')
        if not isinstance(name, str) or not name.strip():
            issues.append({'file': None, 'reason': 'Нет имени или формата файла.'})
            continue
        name = clean(name)
        if demo:
            if 'error' in item:
                issues.append({'file': name, 'reason': item['error']})
            rows = [(name, loc, text) for loc, text in item.get('rows', [])]
        else:
            try:
                data = download(item.get('Url'))
            except SafeError as err:
                issues.append({'file': name, 'reason': str(err)})
                continue
            rows, errors = extract(name, data)
            issues.extend(errors)
        for file, location, text in rows:
            text = clean(text)
            if not text:
                continue
            for offset in range(0, len(text), 1000):
                chunk = text[offset:offset+1000]
                total += len(chunk)
                if total > MAX_TEXT or len(snippets) >= 300:
                    issues.append({'file': clean(file), 'reason': 'Превышен объём разбора.'})
                    return snippets, issues
                snippets.append(dict(id=f'S{len(snippets)+1}', file=clean(file), location=location, text=chunk))
    return snippets, issues
