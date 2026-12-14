"""Подключение групп доверенных инструментов. Исполняемый код извне не загружается."""
import json
from .documents import SafeError

def text(maximum=250):
    return {'type':'string', 'minLength':1, 'maxLength':maximum}

def enum(*choices):
    return {'type':'string', 'enum':list(choices)}

def integer(low, high):
    return {'type':'integer', 'minimum':low, 'maximum':high}

def array(schema, low=1, high=5):
    return {'type':'array','items':schema,'minItems':low,'maxItems':high}

def obj(props=None, required=()):
    return {'type':'object','properties':props or {},'additionalProperties':False,
            'required':list(required)}

def check(value, schema):
    kind = schema['type']
    if type(value) != {'object':dict,'array':list,'integer':int,'string':str}[kind]:
        raise SafeError('Неверный тип аргумента инструмента.')
    if 'enum' in schema and value not in schema['enum']:
        raise SafeError('Значение вне допустимого списка.')
    if kind == 'object':
        if set(value)-set(schema['properties']) or set(schema['required'])-set(value):
            raise SafeError('Неизвестные или отсутствующие аргументы инструмента.')
        for name, child in value.items():
            check(child, schema['properties'][name])
    if kind == 'array':
        if not schema['minItems'] <= len(value) <= schema['maxItems']:
            raise SafeError('Неверное количество элементов.')
        for child in value:
            check(child, schema['items'])
    if kind == 'integer' and not schema['minimum'] <= value <= schema['maximum']:
        raise SafeError('Число вне разрешённого диапазона.')
    if kind == 'string' and (not value.strip() or len(value)>schema.get('maxLength',2000)):
        raise SafeError('Пустой или слишком длинный текст.')

CATEGORIES = ['Предмет и функции','Стек','Участник','Команда','Лицензии','Сроки',
              'География','Финансовые условия','Риски и исключения']
STATUSES = ['На рассмотрении','Отобрана для участия','Отклонена','Завершена']
GROUPS = {
    'search':'Поиск закупок, сведения по Id, квота источника.',
    'documents':'Загрузка документации и поиск точных фрагментов.',
    'analysis':'Проверка оснований и сравнение оценённых закупок.',
    'memory':'Черновики изменения профиля, правил, мониторинга и решений.'}
FILTERS = {'query':text(120),'region':text(80),'min_price':integer(0,10**13),
           'max_price':integer(0,10**13),'min_hours':integer(0,8760),'days':integer(1,90)}
TID = {'tender_id':text(140)}
FINDING = obj({'category':enum(*CATEGORIES),'fragment':text(10),'quote':text(1000),
               'basis':text(80),'level':enum('must','prefer','unclear'),
               'verdict':enum('yes','no','unknown'),'reason':text(420),'question':text(300)},
              ('category','fragment','quote','level','verdict','reason'))
def tool(group, name, description, schema):
    return {'group':group,'type':'function','function':dict(name=name,description=description,
                                                              parameters=schema)}

TOOLS = [
    tool('base','context','Получить источник, профиль, правила, мониторинг, последние Id, решения и каталог групп.',obj()),
    tool('base','load_tools','Подключить одну группу разрешённых инструментов на текущий диалог.',obj({'group':enum(*GROUPS)},['group'])),
    tool('search','source_limits','Проверить доступные квоты API.',obj()),
    tool('search','search_tenders','Поиск по предмету. min_price и max_price в рублях, min_hours до подачи, days — окно публикации. Пустой набор использует сохранённый мониторинг.',obj(FILTERS)),
    tool('search','get_tender','Получить актуальную карточку и список файлов по строковому Id.',obj(TID,['tender_id'])),
    tool('documents','read_documents','Прочитать очередную страницу фрагментов. offset начинается с 0. Продолжить с next_offset пока он не пуст.',obj(TID | {'offset':integer(0,300)},['tender_id'])),
    tool('documents','find_evidence','Найти в документах тендера точные выдержки по одному слову или корню, например акт или лиценз.',obj(TID | {'term':text(80)},['tender_id','term'])),
    tool('analysis','assess_tender','Зарегистрировать оценки уникальных требований. fragment — Id прочитанного фрагмента, quote — точная цитата, basis — ключ факта или правила. Для unknown нужен question. Код проверит источники и приоритет препятствий.',obj(TID | {'findings':array(FINDING,0,40),'non_conditions':array(
        obj({'fragment':text(10),'reason':text(250)},['fragment','reason']),0,80)},['tender_id','findings'])),
    tool('analysis','compare_tenders','Сравнить ранее проверенные тендеры. Для неразобранных вернуть просьбу о проверке.',obj({'ids':array(text(140),2,5)},['ids'])),
    tool('memory','propose_fact','Предложить один факт профиля. key — существующий или новый короткий ключ. Без подтверждения не сохраняется в профиле.',obj({'key':text(40),'value':text(350)},['key','value'])),
    tool('memory','propose_rule','Предложить одно смысловое правило с явными оговорками для будущих поисков.',obj({'kind':enum('must','prefer','exclude'),'value':text(350)},['kind','value'])),
    tool('memory','propose_watch','Предложить заменить единственный сценарий мониторинга заданными фильтрами.',obj(FILTERS,['query'])),
    tool('memory','propose_decision','Подготовить решение собственника по известной закупке. Не меняет критерии.',obj(TID | {'status':enum(*STATUSES),'reason':text(300)},['tender_id','status'])),
]
BY_NAME = {t['function']['name']:t for t in TOOLS}

def manifest(groups):
    return [{k:v for k,v in spec.items() if k != 'group'}
            for spec in TOOLS if spec['group'] in groups]

if __name__ == '__main__':
    print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
