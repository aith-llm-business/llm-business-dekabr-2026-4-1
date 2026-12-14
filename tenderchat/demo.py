"""Локальный режим с демонстрационным каталогом."""
import re
from .runtime import DEMO_FACTS
from .documents import SafeError

HELP = """Поиск и сравнение

  Найди личные кабинеты в Москве от 2 до 5 млн рублей
  Сравни первые две
  Покажи все условия T101
  Что с опытом у первого?
  Почему второй не подходит?
  Какие документы у третьего?

Решения и настройки

  Отбери T101 для участия
  Отклони T102 из-за отсутствия лицензии
  Покажи профиль
  Сохрани этот поиск
  Ищи проекты с 1С
  Исключай основную разработку на 1С, но оставь интеграции"""


def price(card):
    return f"{card['price']:,}".replace(',', ' ')+' ₽'


def finding(frag, category, basis, verdict, reason, question=None, level='must'):
    d = dict(category=category,fragment=frag['id'],quote=frag['text'],level=level,
             verdict=verdict,reason=reason)
    if basis:
        d['basis'] = basis
    if question:
        d['question'] = question
    return d


def demo_finding(frag, facts, rules):
    s = frag['text'].lower()
    if 'основная разработка на 1с' in s:
        for key, rule in rules.items():
            if rule['kind']=='exclude' and '1С' in rule['value']:
                return finding(frag,'Риски и исключения',key,'no','Основная разработка на 1С исключена.')
        return finding(frag,'Стек',None,'unknown','Компетенции 1С не указаны.','Берёте основную разработку на 1С?')
    if 'веб-приложение' in s:
        cat,key = 'Предмет и функции','services'
    elif 'python' in s:
        cat,key = 'Стек','stack'
    elif 'удалённо' in s:
        cat,key = 'География','region'
    elif 'договора' in s:
        cat,key = 'Участник','experience'
    elif 'оплата' in s:
        cat,key = 'Финансовые условия','payment'
    elif 'лиценз' in s:
        cat,key = 'Лицензии','license'
    else:
        return finding(frag,'Риски и исключения',None,'unknown','Нет правила для этого текста.',
                       'Можете проверить это условие вручную?')
    if facts.get(key) != DEMO_FACTS.get(key):
        question = {'experience':'Есть ли подписанные акты по обоим договорам?',
                    'license':'Есть ли действующая лицензия Л-7?'}.get(key,'Подтвердите выполнение условия.')
        return finding(frag,cat,key if key in facts else None,'unknown','Недостаточно данных.',question)
    return finding(frag,cat,key,'no' if key=='license' else 'yes',facts[key])


class DemoDialogue:
    def __init__(self, executor):
        self.t = executor
        self.last_query = None

    def choose(self, s):
        if any('T'+n not in self.t.source.data for n in re.findall(r'(?<!\w)[тt]-?(\d+)\b',s)):
            raise SafeError('Такого номера в демокаталоге нет. Доступны T101–T106.')
        direct = re.findall(r'(?<!\w)[тt]?-?(10[1-6])\b',s)
        if direct:
            return list(dict.fromkeys('T'+v for v in direct))
        ids = self.t.last
        if 'первые д' in s or 'первых дв' in s:
            return ids[:2]
        order = [pos for pos,pattern in enumerate([r'перв|№\s*1\b',r'втор|№\s*2\b',
                                                  r'трет|№\s*3\b',r'четверт|№\s*4\b',r'пят|№\s*5\b',r'шест|№\s*6\b'])
                 if re.search(pattern,s)]
        if order:
            if max(order)>=len(ids):
                raise SafeError('Такого номера в последней подборке нет. Укажите Id.')
            return [ids[n] for n in order]
        return [self.t.focus] if self.t.focus else ids[:1]

    def assess(self, tid):
        t = self.t
        t.auto('get_tender',tender_id=tid)
        res = t.auto('read_documents',tender_id=tid)
        data = t.auto('context')
        rows = [demo_finding(f,data['profile'],data['rules']) for f in res['fragments']]
        for key,rule in data['rules'].items():
            if rule['kind']=='exclude' and '1С' in rule['value']:
                for row in rows:
                    if row['category']=='Предмет и функции' and 'веб-приложение' in row['quote']:
                        row.update(basis=key,reason='Предмет — веб-разработка. Основная разработка на 1С не требуется.')
        return t.auto('assess_tender', tender_id=tid,findings=rows)

    def brief(self, result):
        tid = result['id']
        card = self.t.cards[tid]
        score = '' if result['score'] is None else (' · соответствие '+f"{result['score']:g}".replace('.',',')+'%')
        text = f"{tid} · {price(card)} · до подачи {card['hours']} ч\n{result['recommendation']}{score}."
        if result['blockers']:
            b = result['blockers'][0]
            text += f"\n{b['reason']} {b['file']}, {b['location']} — «{b['quote']}»"
        elif not result['questions'] and not result['issues'] and not result['formal_stop']:
            row = next((x for x in result['findings'] if x['category']=='Участник'),
                       next(iter(result['findings']),None))
            if row:
                text += f"\n{row['reason']} {row['file']}, {row['location']} — «{row['quote']}»"
        if result['incomplete']:
            text += '\nАнализ неполный.'
        for issue in result['issues']:
            text += ' '+(issue['file'] or 'Без имени')+' — '+issue['reason']
        if result['issues']:
            text += ' Проверьте оригинал до решения об участии.'
        for line in result['questions']+result['formal_stop']+result['check']:
            text += '\n'+line
        if result['owner']:
            text += ' Ваш статус — '+result['owner']['status']+'.'
        return text

    def search(self, s):
        f = dict(self.t.mem.get('watch',{}))
        if self.last_query and any(k in s for k in ('а если','теперь','оставь','только','а в ')):
            f = dict(self.last_query)
        if 'повтори поиск' in s and self.last_query:
            f = dict(self.last_query)
        elif '1с' in s:
            f = {'query':'1С'}
        elif 'кабинет' in s or 'веб' in s:
            f['query']='личный кабинет'
        elif 'разработ' in s or 'все закуп' in s:
            f = {'query':'разработка'}
        elif any(x in s for x in ('мебел','строительств','оборудован','поставк','автомобил')):
            return 'В демокаталоге есть только проекты по разработке ПО.'
        elif not self.last_query and not any(x in s for x in ['тендер','поиск','мониторинг','повтор','подборк','найди ещё','поищи ещё']):
            return 'В демокаталоге можно искать веб-проекты и работы с 1С. Введите /помощь для примеров.'
        if 'москв' in s:
            f['region']='Москва'
        elif 'казан' in s:
            f['region']='Казань'
        elif 'все регионы' in s:
            f.pop('region',None)
        money = re.search(r'(?:от\s*)?(\d+(?:[,.]\d+)?)\s*(?:до|[-–—])\s*(\d+(?:[,.]\d+)?)\s*(?:млн|миллион)',s)
        if money:
            f['min_price'],f['max_price'] = [round(float(x.replace(',','.'))*1e6) for x in money.groups()]
        else:
            for term,key in [('от','min_price'),('до','max_price')]:
                m = re.search(term+r'\s*(\d+(?:[,.]\d+)?)\s*(?:млн|миллион)',s)
                if m:
                    f[key] = round(float(m[1].replace(',','.'))*1e6)
        if re.search(r'без (?:лимита|ограничения) (?:бюджета|по цене)',s):
            f.pop('min_price',None)
            f.pop('max_price',None)
        clock = re.search(r'(\d+)\s*(?:час|ч\b|сут|дн|день)',s)
        if clock:
            f['min_hours'] = int(clock[1]) * (1 if 'ч' in clock[0] else 24)
        if 'любым сроком' in s:
            f.pop('min_hours',None)
        result = self.t.auto('search_tenders',**f)
        self.last_query = f
        lines = self.t.last
        if not lines:
            return 'По этим условиям совпадений нет. Попробуйте изменить цену, регион или срок подачи.'
        count = len(lines)
        unit = 'закупка' if count == 1 else 'закупки' if count < 5 else 'закупок'
        intro = f"По запросу «{f['query']}» — {count} {unit}.\n"
        intro += f.get('region','Все регионы')
        if f.get('min_hours'):
            intro += f"  ·  от {f['min_hours']} ч до подачи"
        if f.get('min_price') or f.get('max_price'):
            bounds = []
            if 'min_price' in f:
                bounds.append(f"от {f['min_price']:,}".replace(',', ' '))
            if 'max_price' in f:
                bounds.append(f"до {f['max_price']:,}".replace(',', ' '))
            intro += '  ·  '+' '.join(bounds)+' ₽'
        answer = [intro+'\n']
        for n,tid in enumerate(lines,1):
            c = self.t.cards[tid]
            owner = self.t.mem.get('decision/'+tid)
            answer.append(f"{n}. {tid} · {c['title']} · {c['customer']} · {price(c)} · {c['hours']} ч"+
                          (' · '+owner['status'] if owner else ''))
        answer.append('')
        if result['excluded']:
            answer.append('  '.join(k+' — '+v[0] for k,v in result['excluded'].items()))
        if 'сравн' in s and len(lines) >= 2:
            answer.append(self.compare(lines[:2]))
        elif any(x in s for x in ('проверь','отбери','подбери','подходящ','стоит')):
            answer.extend(self.brief(self.assess(tid)) for tid in lines[:3])
        else:
            answer.append('Документы пока не проверены. '+('Могу сравнить первые две закупки.' if len(lines)>1 else 'Могу проверить условия участия.'))
        return '\n'.join(answer)

    def compare(self, ids):
        for k in ids[:5]:
            self.assess(k)
        ordered = self.t.auto('compare_tenders',ids=ids[:5])['comparison']
        self.t.focus = ordered[0]['id']
        return '\n\n'.join(self.brief(self.t.scores[x['id']]) for x in ordered)

    def conditions(self,tid):
        result = self.assess(tid)
        statuses = {'yes':'Соответствует', 'no':'Не соответствует', 'unknown':'Недостаточно данных'}
        blocks = [tid+' · '+result['recommendation']]
        for item in result['findings']:
            header = item['category']+' · '+statuses[item['verdict']]
            quote = f"{item['file']}, {item['location']} — «{item['quote']}»"
            blocks.append('\n'.join([header,quote,item['reason']]))
        if result['incomplete']:
            blocks.append('Анализ неполный. Проверьте оригиналы.')
        blocks.extend((issue['file'] or 'Без имени')+' — '+issue['reason'] for issue in result['issues'])
        blocks.extend(result['questions']+result['formal_stop']+result['check'])
        return '\n\n'.join(blocks)

    def turn(self,text):
        s = text.lower().replace('ё','е').replace('1c','1с')
        t = self.t
        t.new_drafts.clear()
        if 'помощь' in s or s in ('/help','привет','что ты умеешь?'):
            return HELP
        if 'профил' in s and not 'измени' in s:
            ctx = t.auto('context')
            return '\n'.join([*ctx['profile'].values(),*[r['value'] for r in ctx['rules'].values()]])
        if 'сохрани' in s and ('поиск' in s or 'монитор' in s):
            if not self.last_query:
                return 'Сначала выполните поиск с нужными параметрами.'
            t.auto('propose_watch',**self.last_query)
            return 'Подготовил замену сценария мониторинга.'
        if ('исключ' in s or 'не бер' in s) and '1с' in s and 'отклони' not in s:
            if 'интеграц' not in s or 'основн' not in s:
                return 'Исключать только основную разработку на 1С, сохраняя веб-проекты с интеграцией?'
            t.auto('propose_rule',kind='exclude',value='Исключать только основную разработку на 1С. Сохранять интеграции с 1С.')
            return 'Предлагаю изменить будущий поиск. Веб-проекты с интеграцией останутся.'
        if 'а если' in s and re.search(r'\bакт',s):
            return ('Если одного акта действительно нет, условие по T101 о двух актах не выполнено. '
                    'Если неизвестно, подписан ли он, потребуется проверка. Гипотеза не меняет профиль.')
        if re.search(r'\bакт',s) and any(x in s for x in ('нет свед','не зна','не уверен','не подтвержд','без акт')):
            t.auto('propose_fact',key='experience',value='Два договора, сведения об актах не подтверждены.')
            return 'Предлагаю уточнить опыт компании. Это повлияет на последующие оценки.'
        if 'лиценз' in s and any(x in s for x in ('нет свед','не зна','не уверен')):
            t.auto('propose_fact',key='license',value='Сведения о лицензии не подтверждены.')
            return 'Предлагаю обновить сведения о лицензии.'
        if 'акт' in s and ('оба акта есть' in s or 'оба акта подписаны' in s):
            t.auto('propose_fact',key='experience',value=DEMO_FACTS['experience'])
            return 'Предлагаю подтвердить сведения об обоих актах.'
        if self.last_query and s.startswith(('теперь','оставь','только','а в ','а если')) and any(
                x in s for x in ('казан','москв','млн','час','любым сроком','все регионы')):
            return self.search(s)
        if any(x in s for x in ('найди','поищи','подбер','подбери','ищи','ищем','повтори поиск','мониторинг','покажи тендер','поиск ','найти ','покажи закуп','ищу ')) and not any(
            x in s for x in ('опыт','требован','лиценз','пункт','цитат','в документ')):
            return self.search(s)
        ids = self.choose(s)
        if not ids:
            return 'Какой тендер проверяем? Укажите Id, например T101, или сначала напишите «Найди личные кабинеты».'
        tid = ids[0]
        status = next((name for token,name in [('отклони','Отклонена'),('отбери','Отобрана для участия'),
                      ('на рассмотрение','На рассмотрении'),('отметь заверш','Завершена')]
                      if token in s),None)
        if status:
            if len(ids)>1:
                return 'Подтверждайте решение для одной закупки за раз. Укажите её номер.'
            if not t.mem.get('known/'+tid):
                t.auto('get_tender',tender_id=tid)
            params = dict(tender_id=tid,status=status)
            if 'из-за ' in s:
                params['reason'] = s.split('из-за ',1)[1][:300]
            t.auto('propose_decision',**params)
            return f'Подготовил решение по {tid}. Настройки следующих поисков сохранятся.'
        if 'сравн' in s or 'какой выбрать' in s or 'какой лучше' in s:
            if len(ids)<2:
                ids = t.last[:2]
            if len(ids)<2:
                return 'Назовите два разных Id, например T101 и T102.'
            return self.compare(ids)
        if 'все условия' in s or 'подробн' in s or 'все требован' in s:
            return self.conditions(tid)
        if 'какие документ' in s or 'список файлов' in s or 'покажи документ' in s:
            detail = t.auto('get_tender',tender_id=tid)
            bundle = t.auto('read_documents',tender_id=tid)
            lines = [tid+' · '+detail['card']['title'],*['• '+x for x in detail['files']]]
            lines.extend('Анализ неполный. '+(x['file'] or 'Без имени')+' — '+x['reason'] for x in bundle['issues'])
            return '\n'.join(lines)
        if 'статус' in s:
            row = t.auto('get_tender',tender_id=tid)
            return tid+' — '+(row['owner'] or {'status':'Новая'})['status']+'.'
        for keyword,term in [('опыт','договор'),('акты','акты'),('акта','акты'),('договор','договор'),('лиценз','лиценз'),('оплат','оплат'),('python','Python')]:
            if keyword in s:
                hits = t.auto('find_evidence',tender_id=tid,term=term)
                if hits['snippets']:
                    row = hits['snippets'][0]
                    answer = f"{tid} · {row['file']}, {row['location']} — «{row['text']}»"
                    item = demo_finding(row,t.mem.get('facts'),t.mem.get('rules',{}))
                    return answer+' '+item['reason']+' '+item.get('question','')
                if hits['issues']:
                    return self.brief(self.assess(tid))
                return 'В доступных документах совпадения не найдено. Это не доказывает отсутствие требования.'
        if re.search(r'перв|втор|трет|почему|подход|разбер|проверь|оцени|документ|[тt]10\d',s):
            return self.brief(self.assess(tid))
        return 'Уточните запрос или введите /помощь. Для свободного диалога подключите модель.'
