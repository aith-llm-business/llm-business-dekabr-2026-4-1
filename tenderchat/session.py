"""Сеанс диалога, общий для окна и терминала."""
from importlib.util import find_spec
from pathlib import Path
import json
import os
import re
import time
from datetime import datetime

from .documents import SafeError, extract, LIMIT
from .llm import Dialogue, ROUTES
from .demo import DemoDialogue, HELP
from .runtime import AgentTools, Memory
from .sources import Demo, Kontur

TITLES = {'fact':'Профиль компании','decision':'Решение','rule':'Правило','watch':'Мониторинг'}
LABELS = {'tender_id':'Закупка','status':'Статус','reason':'Причина','value':'Условие',
          'kind':'Тип','query':'Предмет','min_price':'Минимум, ₽','max_price':'Максимум, ₽',
          'min_hours':'До подачи, ч','region':'Регион','days':'Дней публикации','key':'Поле'}
HUMAN = {'exclude':'исключение','must':'обязательное','prefer':'пожелание',
         'experience':'опыт','license':'лицензия','stack':'стек'}
COMMON = """/профиль    Данные компании и правила
/решения    Сохранённые статусы
/сценарий   Условия мониторинга
/мониторинг Выполнить сохранённый поиск
/последний  Сводка последнего запуска
/проверка   Показать состояние подключений без запросов к сервисам
/инструменты Список подключённых функций
/файл ПУТЬ  Открыть локальный PDF, DOCX, ZIP или TXT
/закрыть    Закрыть локальный документ
/выход      Завершить чат"""


def readable(data):
    def item(k,v):
        if k in ('kind','key'):
            return HUMAN.get(v,v)
        if k in ('min_price','max_price') and isinstance(v,int):
            return f'{v:,}'.replace(',',' ')
        return v
    return '\n'.join(f'{LABELS.get(k,k)} — {item(k,v)}' for k,v in data.items())


def show_draft(draft):
    if not draft:
        raise SafeError('Черновик не найден.')
    return TITLES[draft['action']]+'\n'+readable(draft['data'])


def receipt(result):
    msg = {'decision':'Решение сохранено. Настройки поиска не изменились.',
           'rule':'Правило подтверждено для следующих поисков.',
           'fact':'Профиль обновлён. Теперь можно повторить оценку.',
           'watch':'Сценарий сохранён. Ежедневный запуск включается отдельно.'}
    return msg[result['saved']]


def configuration(source, use_llm):
    missing = []
    if source=='kontur' and not os.getenv('KONTUR_ZAKUPKI_API_KEY','').strip():
        missing.append('KONTUR_ZAKUPKI_API_KEY')
    if use_llm:
        choice = os.getenv('TENDER_LLM','').lower()
        if choice not in ROUTES:
            missing.append('TENDER_LLM (openrouter или deepseek)')
        else:
            field = ROUTES[choice][1]
            if not os.getenv(field,'').strip():
                missing.append(field)
            if choice=='openrouter' and not os.getenv('OPENROUTER_PROVIDER','').strip():
                missing.append('OPENROUTER_PROVIDER')
        if not os.getenv('TENDER_MODEL','').strip():
            missing.append('TENDER_MODEL')
    return missing


def diagnostics():
    rows = ['Локальная проверка без запросов к сервисам']
    for title,package in [('Окно приложения','PyQt5'),('Чтение PDF','pypdf'),('Сервер MCP','mcp')]:
        rows.append(title+' — '+('установлено' if find_spec(package) else 'нужен '+package))
    for title,mode,ai in [('Контур.Закупки','kontur',False),('Языковая модель','demo',True)]:
        missing = configuration(mode,ai)
        rows.append(title+' — '+('задайте '+', '.join(missing) if missing else 'параметры заданы'))
    hosts = [h for h in os.getenv('TENDER_FILE_HOSTS','').split(',') if h.strip()]
    rows.append(f'Разрешённых хостов документов — {len(hosts)}')
    return '\n'.join(rows)


def monitor(t, use_llm=False):
    result = t.auto('search_tenders')
    report = {'time':time.time(),'result':result}
    if use_llm:
        t.read_only = True
        try:
            report['answer'] = Dialogue(t).turn(
                'Мониторинг уже выполнен. Используй search_result, не повторяй поиск. '
                'Проверь документы до трёх подходящих закупок и дай краткую сводку с источниками. '
                'Не создавай черновиков.',search_result=result)
        finally:
            t.read_only = False
    with t.mem.db:
        t.mem.set('last_monitor',report)
    return report.get('answer') or json.dumps(result,ensure_ascii=False,indent=2)


def monitor_text(report):
    if not report:
        return 'Мониторинг ещё не запускался. Для разовой проверки откройте «Мониторинг» и запустите поиск.'
    stamp = datetime.fromtimestamp(report['time']).strftime('%d.%m.%Y, %H:%M')
    rows = ['Мониторинг · '+stamp]
    if report.get('answer'):
        return '\n'.join(rows+[report['answer']])
    raw = report['result']
    rows.append('Отобрано по фильтрам — '+str(raw['matched'])+'. Документы не проверены.')
    for item in raw['candidates']:
        p = item.get('price')
        currency = '₽' if item.get('currency') in ('RUB','RUR') else item.get('currency') or ''
        cost = f'{p:,}'.replace(',',' ')+' '+currency if p is not None else 'цена не указана'
        left = f"  ·  {item['hours']} ч" if item.get('hours') is not None else ''
        rows.append(f"{item['id']}  ·  {item['title']}  ·  {cost}"+left)
        if item.get('check'):
            rows.append(' '.join(item['check']))
    if raw.get('incomplete'):
        rows.append('Поиск неполный. '+' '.join(raw.get('issues',[])))
    return '\n'.join(rows)


class LocalDocument:
    """Изолированный поиск без добавления текста или пути в историю модели."""
    def __init__(self,path):
        file = Path(path).expanduser()
        if not file.is_file():
            raise SafeError('Выберите существующий файл.')
        if file.suffix.lower() not in ('.pdf','.zip','.docx','.txt'):
            raise SafeError('Поддерживаются PDF, DOCX, ZIP и TXT.')
        if file.stat().st_size>LIMIT:
            raise SafeError('Размер файла превышает 8 МБ.')
        self.name=file.name
        data=file.read_bytes()
        if file.suffix.lower()=='.txt':
            try:
                lines = data.decode('utf-8-sig').splitlines()
            except UnicodeDecodeError:
                raise SafeError('Сохраните TXT в кодировке UTF-8.') from None
            self.rows = [(file.name,f'строка {n}',s.strip()) for n,s in enumerate(lines,1) if s.strip()]
            errors = []
        else:
            self.rows,errors = extract(file.name,data)
        self.warnings = [f"{i['file']} — {i['reason']}" for i in errors]
        if not self.rows:
            raise SafeError(' '.join(self.warnings[:2]) or 'В файле нет доступного текста.')
        if len(self.rows)>20000:
            self.rows = self.rows[:20000]
            self.warnings.append('В поиске участвуют первые 20 000 фрагментов.')

    def summary(self):
        message = f'Открыт {self.name} · фрагментов текста — {len(self.rows)}.'
        if self.warnings:
            message += '\nАнализ неполный. '+' '.join(self.warnings[:4])
        return message+'\nВведите слово или фразу для поиска. Данные остаются на устройстве.'

    def search(self, query):
        q=query.strip().strip('«»"')
        if not q:
            raise SafeError('Введите слово или фразу.')
        if len(q)>180:
            raise SafeError('Сократите запрос до 180 символов.')
        norm=lambda s: s.casefold().replace('ё','е')
        hits=[]
        count=0
        for file,loc,line in self.rows:
            start=norm(line).find(norm(q))
            if start<0:
                continue
            count+=1
            if len(hits)>=8:
                continue
            left=max(0,start-85)
            right=min(len(line),start+len(q)+145)
            excerpt=('…' if left else '')+line[left:right]+('…' if right<len(line) else '')
            hits.append(f'{file}, {loc}\n«{excerpt}»')
        if not hits:
            return f'«{q}» не найдено в доступном тексте. Попробуйте часть слова.'
        label=f'Фрагментов с «{q}» — {count}.'
        if count>len(hits):
            label+=' Показаны первые восемь.'
        return label+'\n\n'+'\n\n'.join(hits)


class Session:
    def __init__(self,source='demo',use_llm=False,db=None,trace=False):
        self.db_path=db
        self.trace=trace
        self.mem=Memory(source,db)
        self.tools=AgentTools(Demo() if source=='demo' else Kontur(),self.mem,trace)
        self.use_llm=use_llm
        self.engine=Dialogue(self.tools) if use_llm else DemoDialogue(self.tools)
        self.file=None

    def restart(self, source=None, use_llm=None):
        source=source or self.mem.mode
        if source != self.mem.mode:
            previous=self.mem
            self.mem=Memory(source,self.db_path)
            previous.close()
        if use_llm is not None:
            self.use_llm=use_llm
        self.tools=AgentTools(Demo() if source=='demo' else Kontur(),self.mem,self.trace)
        self.tools.last=[]
        self.engine=Dialogue(self.tools) if self.use_llm else DemoDialogue(self.tools)
        self.file=None

    @property
    def label(self):
        if self.file:
            return 'Локальный файл'
        if self.mem.mode=='kontur':
            return 'Контур.Закупки  ·  '+('ИИ' if self.use_llm else 'Только фильтры')
        return 'Демоданные  ·  '+('ИИ' if self.use_llm else 'Без сети')

    def confirm(self,key):
        result=self.mem.confirm(key)
        self.tools.scores.clear()
        return receipt(result)

    def profile(self):
        ctx=self.tools.context()
        facts = ['• '+s for s in ctx['profile'].values()]
        rules = ['• '+s['value'] for s in ctx['rules'].values()]
        result = ['Профиль компании','\n'.join(facts) or 'Расскажите о специализации, стеке и опыте компании.']
        if rules:
            result.extend(['Правила отбора','\n'.join(rules)])
        return '\n\n'.join(result)

    def decisions(self):
        items=[]
        for d in self.mem.decisions():
            tid=d['tender_id']
            title=self.mem.get('known/'+tid,{}).get('title','')
            items.append(f"{tid}  ·  {d['status']}\n{title}"+('\n'+d['reason'] if d.get('reason') else ''))
        return '\n\n'.join(items) or 'Сохранённых решений пока нет. Откройте закупку и укажите, стоит ли готовить заявку.'

    def turn(self,text):
        self.tools.new_drafts.clear()
        text=text.strip()
        cmd=text.lower()
        if cmd=='/закрыть':
            self.file=None
            return 'Локальный документ закрыт. Можно продолжить диалог по тендерам.'
        if cmd.startswith('/файл '):
            self.file=LocalDocument(text.split(' ',1)[1].strip().strip('"'))
            return self.file.summary()
        if self.file:
            if cmd=='/помощь':
                return 'Поиск по тексту файла. Введите фразу или /закрыть для возврата в чат.'
            return self.file.search(text)
        if cmd in ('/помощь','/help'):
            return (HELP+'\n\n' if not self.use_llm else '')+COMMON
        if cmd=='/профиль':
            return self.profile()
        if cmd=='/решения':
            return self.decisions()
        if cmd=='/последний':
            return monitor_text(self.mem.get('last_monitor'))
        if cmd=='/сценарий':
            return readable(self.mem.get('watch',{})) or 'Нет сохранённого поиска.'
        if cmd=='/инструменты':
            return ', '.join(x['function']['name'] for x in self.tools.schemas())
        if cmd=='/проверка':
            return diagnostics()
        if cmd=='/мониторинг':
            if not self.mem.get('watch',{}):
                raise SafeError('Сначала сохраните сценарий поиска.')
            monitor(self.tools,self.use_llm)
            if not self.use_llm:
                self.engine.last_query = self.mem.get('watch')
            return monitor_text(self.mem.get('last_monitor'))
        match=re.fullmatch(r'(/confirm|подтверждаю|/cancel|отменяю)\s+([a-f0-9]{8})',text,re.I)
        if match:
            if match[1].lower() in ('/cancel','отменяю'):
                self.mem.cancel(match[2])
                return 'Черновик отменён.'
            return self.confirm(match[2])
        if cmd.startswith('/'):
            raise SafeError('Неизвестная команда. Введите /помощь.')
        return self.engine.turn(text)
