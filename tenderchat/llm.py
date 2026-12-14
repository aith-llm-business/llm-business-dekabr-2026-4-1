"""Один диалоговый агент. Модель выбирает следующий инструмент по результату предыдущего."""
import json
import os
import re
from .documents import SafeError, clean
from .sources import ROOT, json_request

PROMPT = (ROOT/'prompts/agent.md').read_text(encoding='utf8')
ROUTES = {'openrouter':('https://openrouter.ai/api/v1/chat/completions','OPENROUTER_API_KEY'),
          'deepseek':('https://api.deepseek.com/chat/completions','DEEPSEEK_API_KEY')}


def provider(messages, tools, transport=json_request):
    route = os.getenv('TENDER_LLM','').lower()
    model = os.getenv('TENDER_MODEL','')
    if route not in ROUTES or not model:
        raise SafeError('Задайте TENDER_LLM и TENDER_MODEL. Сведения о подключении есть в docs/connect.md.')
    url,key_name = ROUTES[route]
    key = os.getenv(key_name,'')
    if not key:
        raise SafeError('Не задан '+key_name+'. Секреты вводятся вне чата.')
    body = dict(model=model, messages=messages, tools=tools, stream=False)
    if route=='openrouter':
        target = os.getenv('OPENROUTER_PROVIDER')
        if not target:
            raise SafeError('Укажите согласованный OPENROUTER_PROVIDER.')
        body['provider'] = {'only':[target],'allow_fallbacks':False,'require_parameters':True}
    else:
        body['thinking'] = {'type':'disabled'}
    raw = transport(url,{'Authorization':'Bearer '+key},body)
    try:
        if 'error' in raw:
            raise ValueError
        choice = raw['choices'][0]
        msg = choice['message']
        if not isinstance(msg,dict) or choice['finish_reason'] not in ('stop','tool_calls'):
            raise ValueError
        if choice['finish_reason']=='tool_calls' and not msg.get('tool_calls'):
            raise ValueError
        return msg
    except (TypeError, KeyError, ValueError, IndexError):
        raise SafeError('Модель не завершила ответ. Не использую непроверенный результат.') from None


def dump(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':'))


class Dialogue:
    def __init__(self, executor, ask=provider):
        self.tools = executor
        self.ask = ask
        self.history = []

    def turn(self, text, search_result=None):
        t = self.tools
        t.new_drafts.clear()
        if len(text)>3500:
            raise SafeError('Сократите запрос. Не отправляйте целые договоры.')
        if re.search(r'(?i)bearer\s+|sk-[\w-]{10,}|api[_-]?key\s*[:=]',text):
            raise SafeError('В сообщении может быть ключ. Уберите его перед отправкой.')
        text = clean(text)
        data = {'message':text,'session':t.context()}
        called, total = set(), 0
        if search_result is not None:
            data['search_result'] = search_result
            called.add('search_tenders')
        messages = [{'role':'system','content':PROMPT}, *self.history[-10:],
                    {'role':'user','content':dump(data)}]
        for step in range(18):
            if len(dump(messages)) > 130000:
                raise SafeError('Достигнут предел размера диалога. Уточните вопрос или конкретный Id.')
            reply = self.ask(messages,t.schemas())
            calls = reply.get('tool_calls') or []
            if not calls:
                answer = reply.get('content')
                if not isinstance(answer,str) or not answer.strip():
                    raise SafeError('Получен пустой ответ. Повторите запрос.')
                claimed_search = re.search(r'(?i)наш[её]л[аи]? |поиск выполнен|найден[оыа]? |поиск не дал',answer)
                if claimed_search and not called.intersection({'search_tenders','find_evidence','read_documents','get_tender'}):
                    if step < 3:
                        messages.append({'role':'user','content':'Сначала получи факты через соответствующий инструмент. Не сообщай о выполненном поиске без результата.'})
                        continue
                    raise SafeError('Нет подтверждения поиска через инструмент.')
                check_evidence = re.search(r'(?i)рассмотреть участие|обязательное препятствие|оценка соответствия',answer)
                if check_evidence and not called.intersection({'assess_tender','compare_tenders'}):
                    if step < 15:
                        messages.append({'role':'user','content':'Для вывода по закупке используй проверку документов и assess_tender. Если это невозможно, обозначь пробел без рекомендации.'})
                        continue
                    raise SafeError('Недостаточно подтверждённых оснований для рекомендации.')
                self.history.extend([{'role':'user','content':text},
                                     {'role':'assistant','content':clean(answer)[:2500]}])
                self.history = self.history[-10:]
                return answer.strip()
            if not isinstance(calls,list) or len(calls)>8 or total+len(calls)>32:
                raise SafeError('Слишком много вызовов. Уточните один или два тендера.')
            total += len(calls)
            prev = {'role':'assistant','content':reply.get('content') or '', 'tool_calls':calls}
            for k in ('reasoning_details','reasoning_content'):
                if k in reply:
                    prev[k] = reply[k]
            messages.append(prev)
            for call in calls:
                if not isinstance(call,dict) or not isinstance(call.get('id'),str):
                    raise SafeError('Неверный формат вызова инструмента.')
                try:
                    spec = call['function']
                    name = spec['name']
                    params = json.loads(spec['arguments'])
                    if not isinstance(name,str):
                        raise TypeError
                    out = t.invoke(name,params)
                    called.add(name)
                except SafeError as err:
                    out = {'error':str(err)}
                except (KeyError,ValueError,TypeError):
                    out = {'error':'Проверьте название, аргументы и JSON функции.'}
                messages.append({'role':'tool','tool_call_id':call['id'],'content':dump(out)})
        raise SafeError('Достигнут предел шагов. Запросите проверку одного тендера.')
