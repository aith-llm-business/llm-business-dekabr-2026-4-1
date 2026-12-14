"""Исполнитель доступных агенту действий. Решения подтверждаются только локально."""
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path
from .catalog import BY_NAME, CATEGORIES, GROUPS, check, manifest
from .documents import SafeError, clean, read_files

DEMO_FACTS = {
    'services':'Разрабатываем веб-приложения и личные кабинеты.',
    'stack':'Разрабатываем серверную часть на Python.',
    'experience':'Два исполненных договора на личные кабинеты с обоими подписанными актами.',
    'license':'Лицензии Л-7 у компании нет.',
    'region':'Работаем удалённо из Москвы.',
    'payment':'Принимаем оплату в течение 10 рабочих дней после приёмки.'}
DEMO_WATCH = {'query':'личный кабинет','min_price':2000000,'max_price':5000000,
              'min_hours':72,'region':'Москва','days':7}


class Memory:
    def __init__(self, mode, path=None):
        self.mode = mode
        if not path:
            folder = Path.home()/'.tender-chat'
            folder.mkdir(mode=0o700,parents=True,exist_ok=True)
            path = folder / 'memory.sqlite3'
        self.db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS kv (src TEXT, k TEXT, value TEXT, PRIMARY KEY(src,k))')
        if self.get('facts') is None:
            self.set('facts', DEMO_FACTS if mode=='demo' else {})
            self.set('watch', DEMO_WATCH if mode=='demo' else {})
        self.db.commit()

    def get(self, key, default=None):
        row = self.db.execute('SELECT value FROM kv WHERE src=? AND k=?',(self.mode,key)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO kv VALUES (?,?,?)',
                        (self.mode,key,json.dumps(value,ensure_ascii=False)))

    def propose(self, kind, data):
        key = secrets.token_hex(4).upper()
        with self.db:
            expired = [k for k, v in self.db.execute(
                "SELECT k,value FROM kv WHERE src=? AND k LIKE 'draft/%'", (self.mode,))
                       if json.loads(v)['expires'] < time.time()]
            self.db.executemany('DELETE FROM kv WHERE src=? AND k=?', [(self.mode,k) for k in expired])
            self.set('draft/'+key, dict(action=kind,data=data,revision=self.get('rev',0),
                                        expires=time.time()+1800))
        return {'draft_id':key,'action':kind,'data':data,'applied':False,
                'next':'Проверьте текст. Подтверждение возможно только владельцем в локальном режиме.'}

    def confirm(self, key):
        key = key.strip().upper()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            draft = self.get('draft/'+key)
            if not draft or time.time()>draft['expires']:
                raise SafeError('Черновик не найден или срок действия истёк.')
            if draft['revision']!=self.get('rev',0):
                raise SafeError('Условия изменились. Подготовьте новый черновик.')
            action,d = draft['action'],draft['data']
            if action=='decision':
                self.set('decision/'+d['tender_id'],d)
            elif action=='fact':
                self.set('facts',self.get('facts') | {d['key']:d['value']})
            elif action=='watch':
                self.set('watch',d)
            elif action=='rule':
                rules = self.get('rules',{})
                if d not in rules.values():
                    self.set('rules',rules | {f'R{len(rules)+1}':d})
            else:
                raise SafeError('Неизвестный тип изменения.')
            self.set('rev',draft['revision']+1)
            self.set('history/'+str(draft['revision']+1),dict(action=action,data=d,time=time.time()))
            self.db.execute('DELETE FROM kv WHERE src=? AND k=?',(self.mode,'draft/'+key))
        return {'saved':action,'data':d,'revision':draft['revision']+1}

    def cancel(self, key):
        with self.db:
            row = self.db.execute('DELETE FROM kv WHERE src=? AND k=?',
                                  (self.mode, 'draft/' + key.strip().upper()))
        if row.rowcount != 1:
            raise SafeError('Черновик уже отменён или подтверждён.')

    def decisions(self):
        rows = self.db.execute("SELECT value FROM kv WHERE src=? AND k LIKE 'decision/%' "
                               "ORDER BY rowid DESC", (self.mode,))
        return [json.loads(row[0]) for row in rows]

    def close(self):
        self.db.close()


def validate_filter(f):
    if f.get('min_price',0)>f.get('max_price',10**13):
        raise SafeError('Нижняя цена выше верхней. Уточните диапазон.')


def classify(card, f):
    stop, gaps = [], []
    if card.get('status') in ('cancelled','closed'):
        stop.append('Процедура отменена или завершена.')
    elif card.get('status')!='open':
        gaps.append('Статус приёма заявок не подтверждён.')
    if card.get('hours') is None:
        gaps.append('Срок подачи или часовой пояс не определён.')
    elif card['hours'] < f.get('min_hours',0):
        stop.append('Недостаточно времени на подачу.')
    if 'min_price' in f or 'max_price' in f:
        if card.get('currency') not in ('RUB','RUR','₽') or card.get('price') is None:
            gaps.append('Сумму и валюту нужно проверить.')
        elif not f.get('min_price',0)<=card['price']<=f.get('max_price',10**13):
            stop.append('Цена вне согласованного диапазона.')
    if f.get('region'):
        if not card.get('region'):
            gaps.append('Место выполнения работ не подтверждено.')
        elif card['region'].casefold()!=f['region'].casefold():
            stop.append('Другой регион.')
    if card.get('multiple_lots'):
        gaps.append('В процедуре несколько лотов. Сверьте каждый отдельно.')
    if card.get('changed'):
        gaps.append('В подробной карточке отличаются цена или срок. Сверьте версии.')
    return stop, gaps


class AgentTools:
    def __init__(self, source, memory, trace=False):
        self.source, self.mem, self.trace = source, memory, trace
        self.enabled = {'base'}
        self.cards, self.files, self.cache, self.seen, self.scores = {}, {}, {}, {}, {}
        self.filters = {}
        self.calls = []
        self.new_drafts = []
        self.read_only = False
        self.last = memory.get('last',[])
        self.focus = None

    def schemas(self):
        return manifest(self.enabled)

    def invoke(self, name, args):
        entry = BY_NAME.get(name)
        if not entry or entry['group'] not in self.enabled:
            raise SafeError('Инструмент не подключён. Посмотрите context и вызовите load_tools.')
        check(args,entry['function']['parameters'])
        self.calls.append(name)
        if len(self.calls) > 512:
            self.calls = self.calls[-256:]
        if self.trace:
            import sys
            print('  · '+name, file=sys.stderr)
        if name.startswith('propose_'):
            return self.propose(name[8:], args)
        return getattr(self,name)(**args)

    def auto(self,name,**args):
        group = BY_NAME[name]['group']
        if group not in self.enabled:
            self.invoke('load_tools',{'group':group})
        return self.invoke(name,args)

    def context(self):
        return {'source':self.source.mode,'profile':self.mem.get('facts'),
                'rules':self.mem.get('rules',{}),'watch':self.mem.get('watch',{}),
                'last_ids':self.last,'focus':self.focus,
                'decisions':[self.mem.get('decision/'+k) for k in self.last
                             if self.mem.get('decision/'+k)],
                'groups':GROUPS,'enabled':sorted(self.enabled),'revision':self.mem.get('rev',0)}

    def load_tools(self,group):
        self.enabled.add(group)
        return {'loaded':group,'names':[t['function']['name'] for t in manifest({group})]}

    def source_limits(self):
        return self.source.limits()

    def remember(self, card):
        tid = card['id']
        with self.mem.db:
            self.mem.set('known/'+tid, {'id':tid,'title':card['title'],'version':card.get('version')})
        self.cards[tid] = card
        for collection in (self.files,self.cache,self.seen,self.scores):
            collection.pop(tid,None)

    def search_tenders(self,**params):
        filters = params or self.mem.get('watch',{})
        if not filters.get('query'):
            raise SafeError('Какой предмет закупки искать? Можно указать только ключевые слова.')
        validate_filter(filters)
        if clean(filters['query'])!=filters['query'].strip() or re.search(r'(?i)sk-|bearer |api[_-]?key',filters['query']):
            raise SafeError('Используйте только обезличенные ключевые слова предмета закупки.')
        rows, issues = self.source.search(filters['query'],filters.get('days',7),filters.get('region',''))
        candidates, excluded = {}, {}
        rules = self.mem.get('rules',{})
        exclude_demo_1c = self.source.mode=='demo' and any(
            rule['kind']=='exclude' and 'основную разработку на 1с' in rule['value'].casefold()
            for rule in rules.values())
        for card in rows:
            tid = card['id']
            self.remember(card)
            self.filters[tid] = filters
            stop, gaps = classify(card,filters)
            if exclude_demo_1c and 'основная разработка на 1с' in card['title'].casefold():
                stop.append('Подтверждённое исключение по 1С.')
            if stop:
                excluded[tid] = stop
                continue
            candidates[tid] = card | {'check':gaps, 'owner':self.mem.get('decision/'+tid)}
        self.last = list(candidates)[:10]
        self.focus = None
        with self.mem.db:
            self.mem.set('last',self.last)
            self.mem.set('last_filters',filters)
        if len(candidates)>10:
            issues.append('В чат переданы первые 10 результатов. Сузьте период или запрос.')
        return {'source':self.source.mode,'filters':filters,'scope_days':filters.get('days',7),
                'candidates':[candidates[x] for x in self.last], 'matched':len(candidates),
                'excluded':dict(list(excluded.items())[:10]),'excluded_count':len(excluded),
                'incomplete':bool(issues),'issues':issues,'semantic_rules':rules}

    def get_tender(self,tender_id):
        previous = self.cards.get(tender_id)
        if tender_id in self.last and tender_id not in self.filters:
            self.filters[tender_id] = self.mem.get('last_filters',{})
        card, files = self.source.detail(tender_id,previous)
        self.remember(card)
        self.files[tender_id] = files
        self.focus = tender_id
        stop, gaps = classify(card,self.filters.get(tender_id,{}))
        return {'source':self.source.mode,'card':card,'stop':stop,'check':gaps,
                'owner':self.mem.get('decision/'+tender_id),
                'files':[clean(f.get('file') or f.get('FileName') or 'имя скрыто')
                         for f in files[:20] if isinstance(f,dict)]}

    def bundle(self,tid):
        if tid not in self.files:
            self.get_tender(tid)
        self.focus = tid
        if tid not in self.cache:
            self.cache[tid] = read_files(self.files[tid],self.source.mode=='demo')
            self.seen[tid] = set()
        return self.cache[tid]

    def read_documents(self,tender_id,offset=0):
        fragments, issues = self.bundle(tender_id)
        part = fragments[offset:offset+10]
        self.seen[tender_id].update(x['id'] for x in part)
        return {'tender_id':tender_id,'source':self.source.mode,'fragments':part,
                'issues':issues,'total':len(fragments),
                'next_offset':offset+len(part) if offset+len(part)<len(fragments) else None}

    def find_evidence(self,tender_id,term):
        fragments, issues = self.bundle(tender_id)
        hits = [x for x in fragments if term.casefold() in x['text'].casefold()]
        self.seen[tender_id].update(x['id'] for x in hits[:6])
        return {'tender_id':tender_id,'snippets':hits[:6],'found':len(hits),'issues':issues,
                'warning':'Отсутствие совпадений по строке не доказывает отсутствие требования.'}

    def assess_tender(self,tender_id,findings,non_conditions=None):
        if tender_id not in self.cache:
            raise SafeError('Сначала прочитайте документы по этому Id.')
        snippets, issues = self.cache[tender_id]
        texts = {x['id']:x for x in snippets}
        context = self.context()
        facts = context['profile'] | {k:v['value'] for k,v in context['rules'].items()}
        stop,gaps = classify(self.cards[tender_id],self.filters.get(tender_id,{}))
        verified, unknown, blockers, covered, seen = [], [], [], set(), set()
        for row in findings:
            ref, quote = row['fragment'],row['quote']
            if ref not in self.seen[tender_id] or quote not in texts[ref]['text']:
                raise SafeError('Цитата не найдена в прочитанном фрагменте этого тендера.')
            if (ref,quote) in seen:
                raise SafeError('Повторная оценка одной выдержки.')
            seen.add((ref,quote))
            basis = row.get('basis')
            if basis and basis not in facts:
                raise SafeError('В профиле или правилах нет такого основания.')
            if row['verdict']=='unknown':
                if not row.get('question'):
                    raise SafeError('Для неопределённости укажите вопрос.')
                unknown.append(row['question'])
            elif not basis or row['level']=='unclear':
                raise SafeError('Для оценки требуется факт профиля и ясное условие.')
            source = texts[ref]
            item = row | {'file':source['file'],'location':source['location'],'fact':facts.get(basis)}
            if row['level']=='must' and row['verdict']=='no':
                blockers.append(item)
            if basis:
                covered.add(basis)
            verified.append(item)
        pending = [v['value'] for k,v in context['rules'].items()
                   if v['kind'] in ('must','exclude') and k not in covered]
        if pending:
            gaps.append('Остались непроверенные правила собственника.')
        accounted = {x['fragment'] for x in verified}
        for other in non_conditions or []:
            ref = other['fragment']
            if ref not in self.seen[tender_id] or ref in accounted:
                raise SafeError('Уточните ссылку на фрагмент без требований.')
            accounted.add(ref)
        remaining = sorted(set(texts)-accounted)
        if remaining:
            gaps.append('Не разобраны фрагменты '+', '.join(remaining[:15])+'.')
        incomplete = bool(issues or remaining) or not snippets or self.seen[tender_id] != set(texts)
        needs_check = bool(incomplete or unknown or gaps or not verified)
        label = ('Есть обязательное препятствие' if blockers or stop else
                 'Нужна проверка' if needs_check else 'Рассмотреть участие')
        score = None if needs_check or stop else round(100*sum(x['verdict']=='yes' for x in verified)/len(verified),1)
        result = dict(id=tender_id, recommendation=label, score=score,
                      blockers=blockers, formal_stop=stop, incomplete=incomplete,
                      issues=issues, questions=unknown, check=gaps, unchecked_rules=pending,
                      findings=verified, uncovered=[c for c in CATEGORIES if c not in {x['category'] for x in verified}],
                      owner=self.mem.get('decision/'+tender_id), revision=context['revision'])
        self.scores[tender_id] = result
        return result

    def compare_tenders(self,ids):
        if len(set(ids))!=len(ids):
            raise SafeError('Для сравнения нужны разные тендеры.')
        rows = []
        for tid in ids:
            score = self.scores.get(tid)
            if not score or score['revision']!=self.mem.get('rev',0):
                raise SafeError('Нужно заново проверить документы и основания по '+tid+'.')
            rows.append({k:score[k] for k in ('id','recommendation','score','blockers','formal_stop',
                                             'questions','issues','incomplete','check')} |
                        {'card':self.cards[tid]})
        order = ['Рассмотреть участие','Нужна проверка','Есть обязательное препятствие']
        rows.sort(key=lambda x:(order.index(x['recommendation']),
                                -(x['score'] if x['score'] is not None else -1)))
        return {'comparison':rows}

    def propose(self,kind,data):
        if self.read_only:
            raise SafeError('Мониторинг допускает только чтение.')
        if kind=='decision' and self.mem.get('known/'+data['tender_id']) is None:
            raise SafeError('Сначала откройте нужную закупку.')
        if kind=='watch':
            validate_filter(data)
        if kind=='fact' and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,39}',data['key']):
            raise SafeError('Ключ факта должен начинаться с латинской буквы.')
        if len(self.new_drafts):
            raise SafeError('Обсудите и подтвердите предыдущий черновик отдельно.')
        draft = self.mem.propose(kind,data)
        self.new_drafts.append(draft)
        return draft
