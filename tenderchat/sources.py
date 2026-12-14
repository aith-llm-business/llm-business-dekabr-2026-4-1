"""Исполнители поиска. Демонстрационные данные изолированы от Контур.Закупок."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import os
import re
import time
from urllib.request import Request
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

from .documents import SafeError, clean, open_url

ROOT = Path(__file__).resolve().parent.parent
API = 'https://api-zakupki.kontur.ru/external/v1/'


def utc():
    return datetime.now(timezone.utc)


def json_request(url, headers, payload=None):
    raw = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = Request(url, data=raw, headers={'Content-Type': 'application/json', **headers})
    try:
        with open_url(req, timeout=75) as response:
            data = response.read(6_000_001)
        if len(data) > 6_000_000:
            raise SafeError('Слишком большой ответ API.')
        return json.loads(data)
    except HTTPError as exc:
        advice = {401: 'Проверьте ключ.', 403: 'Проверьте права на метод.',
                  402: 'Проверьте средства на счёте.', 404: 'Объект не найден.',
                  429: 'Квота или частота запросов превышена. Повторите позже.'}
        raise SafeError(f'HTTP {exc.code}. ' + advice.get(exc.code, 'Запрос не выполнен.')) from None
    except SafeError:
        raise
    except Exception:
        raise SafeError('API недоступен или вернул некорректный JSON.') from None


def words(value):
    tokens = re.findall(r'[а-яa-z0-9]+', value.lower().replace('ё','е').replace('1c','1с'))
    return {t[:4] for t in tokens if len(t) > 2 or t == '1с'}


def hours_left(deadline, now):
    if not isinstance(deadline, str):
        return None
    try:
        end = datetime.fromisoformat(deadline.replace('Z','+00:00'))
        if end.tzinfo is None:
            return None
        return int((end - now).total_seconds() // 3600)
    except (ValueError, TypeError):
        return None


def public_url(url):
    if not isinstance(url, str):
        return None
    try:
        u = urlsplit(url)
        if (u.scheme == 'https' and u.hostname and not u.username and not u.password
                and not u.query and not u.fragment):
            return url
    except ValueError:
        pass
    return None


class Demo:
    mode = 'demo'

    def __init__(self):
        sample = json.loads((ROOT/'tenderchat/sample.json').read_text(encoding='utf8'))
        self.data = {x['id']: x for x in sample}

    def limits(self):
        return {'source': 'demo', 'message': 'Демокаталог. Запросы к Контуру не выполняются.'}

    def card(self, item):
        return {k:v for k,v in item.items() if k != 'docs'} | {
            'currency':'RUB', 'deadline': None, 'link': None, 'version':'demo-1'}

    def search(self, query, days, region=''):
        terms = words(query)
        records = [self.card(x) for x in self.data.values()
                   if not terms or terms.issubset(words(x['title']))]
        return records, []

    def detail(self, tender_id, previous):
        item = self.data.get(tender_id)
        if not item:
            raise SafeError('Этого номера нет в демокаталоге.')
        return self.card(item), item['docs']


class Kontur:
    mode = 'kontur'

    def __init__(self, transport=json_request, clock=utc):
        self.transport, self.clock = transport, clock
        self.last = 0

    def request(self, route, payload=None):
        key = os.getenv('KONTUR_ZAKUPKI_API_KEY')
        if not key:
            raise SafeError('Для Контур.Закупок не задан KONTUR_ZAKUPKI_API_KEY.')
        time.sleep(max(0, self.last + .23 - time.monotonic()))
        self.last = time.monotonic()
        return self.transport(API+route, {'X-Kontur-Apikey':key}, payload)

    def limits(self):
        response = self.request('limitGroups')
        if not isinstance(response, list):
            raise SafeError('Не удалось проверить группы методов.')
        return {'groups': [{k: g.get(k) for k in ('LimitGroup','AvailableRequests','TotalLimit',
                                                 'IsPeriodic','SubscriptionEnd')}
                           for g in response if isinstance(g,dict)]}

    def card(self, row, region=None, from_search=False):
        if not isinstance(row, dict) or not isinstance(row.get('Id'), str) or not row['Id'].strip():
            raise SafeError('Сервис не вернул строковый Id закупки.')
        initial = row.get('InitialSum')
        initial = initial if isinstance(initial,dict) else {}
        price = initial.get('Price', row.get('MaxPrice'))
        currency = initial.get('Currency', row.get('Currency'))
        limit = row.get('ApplicationDeadline')
        customers = row.get('Customers')
        names = [c.get('Name') for c in (customers if isinstance(customers,list) else [])
                 if isinstance(c, dict) and isinstance(c.get('Name'), str)]
        title = row.get('Title') or row.get('OrderName')
        link = next((public_url(row.get(f)) for f in ('EtpLink','EisLink','Link')
                     if public_url(row.get(f))), None)
        left = hours_left(limit, self.clock())
        status = 'open' if from_search else 'unknown'
        if row.get('IsCancelled') is True or row.get('IsCanceled') is True:
            status = 'cancelled'
        elif left is not None and left < 0:
            status = 'closed'
        return dict(id=row['Id'], title=clean(title) if isinstance(title, str) else '',
                    price=price if type(price) in (float,int) else None,
                    currency=currency if isinstance(currency,str) else None,
                    hours=left, deadline=limit if isinstance(limit,str) else None,
                    customer=clean(', '.join(names)) or None, region=region, status=status,
                    link=link, version=str(row.get('UpdatedDatetime') or '')[:50],
                    multiple_lots=isinstance(row.get('Lots'),list) and len(row['Lots'])>1)

    def search(self, query, days, region=''):
        now = self.clock()
        body = {'DateTimeFrom': (now-timedelta(days=days)).isoformat(),
                'DateTimeTo': now.isoformat(), 'PurchaseStatuses': [1], 'Text': [query]}
        try:
            mapping = json.loads(os.getenv('TENDER_REGIONS_JSON','{}'))
            if not isinstance(mapping,dict):
                raise ValueError
        except ValueError:
            raise SafeError('Проверьте TENDER_REGIONS_JSON.') from None
        resolved = mapping.get(region) if region else None
        if resolved:
            body['RegionIds'] = [resolved]
        records, issues, received = {}, [], 0
        for n in range(3):
            try:
                page = self.request('search', body | {'PageNumber': n})
            except SafeError as err:
                if n == 0:
                    raise
                issues.append(str(err))
                break
            if (not isinstance(page,dict) or page.get('PageNumber') != n
                    or type(page.get('TotalCount')) is not int or page['TotalCount'] < 0):
                raise SafeError('Неожиданный формат страницы Контур.Закупок.')
            items = page.get('Items')
            if items is None and page['TotalCount']==0:
                items = []
            if not isinstance(items,list):
                raise SafeError('Не получен список закупок.')
            if not items and received < page['TotalCount']:
                issues.append('Не все страницы доступны.')
                break
            for item in items:
                card = self.card(item, region if resolved else None, True)
                records[card['id']] = card
            received += len(items)
            if received >= page['TotalCount']:
                if len(records) != page['TotalCount']:
                    issues.append('Число уникальных процедур расходится с TotalCount.')
                break
        else:
            issues.append('Достигнут лимит в три страницы. Уточните период или запрос.')
        return list(records.values()), issues

    def detail(self, tender_id, previous):
        if not re.fullmatch(r'[\w-]{1,140}',tender_id):
            raise SafeError('Недопустимый формат Id.')
        row = self.request('purchases/'+quote(tender_id, safe=''))
        card = self.card(row)
        if card['id'] != tender_id:
            raise SafeError('Неверный Id в ответе карточки.')
        if previous:
            for field in ('customer','title','region','link'):
                card[field] = card[field] or previous.get(field)
            if card['status']=='unknown' and previous.get('status')=='open':
                card['status']='open'
            for field in ('price','currency','deadline'):
                if (card[field] is not None and previous.get(field) is not None
                        and card[field]!=previous[field]):
                    card['changed']=True
        docs = row.get('Docs')
        return card, docs if isinstance(docs,list) else []
