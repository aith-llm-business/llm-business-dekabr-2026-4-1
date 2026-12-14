"""Исполняемые проверки. Никаких запросов к внешним сервисам."""
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile
import json
import os

from tenderchat.catalog import TOOLS
from chat import monitor
from tenderchat.demo import DemoDialogue, demo_finding
from tenderchat.documents import SafeError, extract, read_files
from tenderchat.llm import Dialogue, provider
from tenderchat.runtime import AgentTools, Memory, classify, DEMO_WATCH
from tenderchat.sources import Demo, Kontur, hours_left, ROOT


def archive(items):
    output = BytesIO()
    with ZipFile(output,'w') as package:
        for path, data in items.items():
            package.writestr(path,data)
    return output.getvalue()


def call(name, **args):
    return {'tool_calls':[{'id':'call_'+name,'type':'function','function':{
        'name':name,'arguments':json.dumps(args,ensure_ascii=False)}}]}


class Cases(TestCase):
    def setUp(self):
        self.mem = Memory('demo',':memory:')
        self.addCleanup(self.mem.close)
        self.t = AgentTools(Demo(),self.mem)
        self.chat = DemoDialogue(self.t)

    def test_shortlist(self):
        answer = self.chat.turn('Найди личные кабинеты в Москве от 2 до 5 млн рублей, на подачу от 72 часов')
        self.assertEqual(self.t.last,['T101','T102','T103'])
        self.assertIn('Другой регион',answer)
        self.assertIn('Недостаточно времени',answer)

    def test_comparison(self):
        self.chat.turn('Найди личные кабинеты')
        response = self.chat.turn('Сравни первые две')
        self.assertIn('обязательное препятствие',response)
        self.assertIn('Требования.docx, п. 4.2',response)
        self.assertEqual(self.t.scores['T102']['score'],66.7)
        self.assertIn('акты по обоим',self.chat.turn('А с опытом у первого?'))
        self.assertIn('Л-7',self.chat.turn('Почему второй не подходит?'))

    def test_incomplete(self):
        answer = self.chat.turn('Проверь T103')
        self.assertIn('Анализ неполный', answer)
        self.assertIn('Опыт.docx', answer)
        self.assertIsNone(self.t.scores['T103']['score'])

    def test_unknown_experience(self):
        self.chat.turn('У нас нет сведений об актах')
        draft = self.t.new_drafts[0]
        self.assertIn('подписанными',self.mem.get('facts')['experience'])
        self.mem.confirm(draft['draft_id'])
        result = self.chat.assess('T101')
        self.assertEqual(result['recommendation'],'Нужна проверка')
        self.assertFalse(result['blockers'])
        self.assertTrue(result['questions'])

    def test_approval_and_persistence(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp)/'test.sqlite3'
            first = Memory('demo',file)
            t = AgentTools(Demo(),first)
            t.auto('search_tenders')
            d = t.auto('propose_decision',tender_id='T102',status='Отклонена',reason='Лицензия')
            self.assertIsNone(first.get('decision/T102'))
            first.confirm(d['draft_id'])
            with self.assertRaises(SafeError): first.confirm(d['draft_id'])
            first.close()
            other = Memory('demo',file)
            self.assertEqual(other.get('decision/T102')['reason'],'Лицензия')
            self.assertEqual(other.get('rules',{}),{})
            self.assertEqual(len(AgentTools(Demo(),other).auto('search_tenders')['candidates']),3)
            other.close()
            live = Memory('kontur',file)
            self.assertEqual(live.get('facts'),{})
            self.assertIsNone(live.get('decision/T102'))
            live.close()

    def test_rule_1c(self):
        self.chat.turn('Исключай основную разработку на 1С, но оставь интеграции')
        key = self.t.new_drafts[0]['draft_id']
        self.chat.turn('Ищи проекты с 1С')
        self.assertEqual(len(self.t.last),3)
        self.mem.confirm(key)
        self.chat.turn('Ищи проекты с 1С')
        self.assertEqual(self.t.last,['T104','T106'])

    def test_outdated_draft(self):
        a = self.mem.propose('fact',{'key':'stack','value':'X'})
        b = self.mem.propose('fact',{'key':'stack','value':'Y'})
        self.mem.confirm(a['draft_id'])
        with self.assertRaises(SafeError):
            self.mem.confirm(b['draft_id'])

    def test_score_needs_quotes_and_facts(self):
        self.t.auto('read_documents',tender_id='T101')
        finding = {'fragment':'S1','basis':'services','category':'Предмет и функции',
                   'quote':'Ненастоящая цитата','verdict':'yes','level':'must','reason':'Тест'}
        with self.assertRaises(SafeError):
            self.t.auto('assess_tender',tender_id='T101',findings=[finding])
        finding.update(quote='Разработать веб-приложение',basis='missing')
        with self.assertRaises(SafeError):
            self.t.auto('assess_tender',tender_id='T101',findings=[finding])
        finding.update(basis='services')
        self.assertTrue(self.t.auto('assess_tender',tender_id='T101',findings=[finding])['incomplete'])
        with self.assertRaises(SafeError):
            self.t.auto('assess_tender',tender_id='T101',findings=[finding,finding])

    def test_priority_when_file_absent(self):
        self.t.source.data['T102']['docs'].append({'file':'Приложение.pdf','error':'Не удалось прочитать.'})
        r = self.chat.assess('T102')
        self.assertTrue(r['incomplete'] and r['blockers'])
        self.assertIsNone(r['score'])
        self.assertEqual(r['recommendation'],'Есть обязательное препятствие')

    def test_watch_needs_confirmation(self):
        self.chat.turn('Найди личные кабинеты в Казани')
        self.chat.turn('Сохрани этот поиск')
        self.assertEqual(self.mem.get('watch')['region'],'Москва')
        self.mem.confirm(self.t.new_drafts[0]['draft_id'])
        self.assertEqual(json.loads(monitor(self.t))['candidates'][0]['id'],'T106')
        self.assertIsNotNone(self.mem.get('last_monitor'))

    def test_date_price_and_unknowns(self):
        c = dict(price=2000000,currency='RUB',status='open',hours=72,region='Москва')
        self.assertEqual(classify(c,DEMO_WATCH),([],[]))
        self.assertEqual(classify(c|{'price':5000000},DEMO_WATCH),([],[]))
        for change in ({'hours':71},{'price':5000001},{'region':'Казань'},{'status':'closed'}):
            self.assertTrue(classify(c|change,DEMO_WATCH)[0])
        for change in ({'currency':'EUR'},{'price':None},{'hours':None},{'region':None}):
            self.assertTrue(classify(c|change,DEMO_WATCH)[1])
        now=datetime(2026,1,1,7,tzinfo=timezone.utc)
        self.assertEqual(hours_left('2026-01-04T10:00:00+03:00',now),72)
        self.assertIsNone(hours_left('2026-01-04T07:00:00',now))

    def test_deny_unapproved_calls(self):
        for name in ('confirm','download_url','search_tenders'):
            with self.assertRaises(SafeError):
                self.t.invoke(name,{})
        with self.assertRaises(SafeError):
            self.t.auto('search_tenders',query='Тест',unrecognized=1)
        with self.assertRaises(SafeError):
            self.t.auto('search_tenders',query='Тест',min_price=5,max_price=4)
        self.assertEqual(len({entry['function']['name'] for entry in TOOLS}),len(TOOLS))

    def test_full_tool_loop_with_test_model(self):
        replies = [call('load_tools',group='search'),call('search_tenders'),
                   call('load_tools',group='documents'),call('read_documents',tender_id='T102'),
                   call('load_tools',group='analysis')]
        checked = []
        def ask(messages, tools):
            names = [x['function']['name'] for x in tools]
            if not checked:
                self.assertEqual(names,['context','load_tools'])
            checked.append(names)
            if replies:
                return replies.pop(0)
            if len(checked)==6:
                result = json.loads(messages[-3]['content'])
                findings = [demo_finding(f,self.mem.get('facts'),{}) for f in result['fragments']]
                return call('assess_tender',tender_id='T102',findings=findings)
            last = json.loads(messages[-1]['content'])
            return {'content':last['recommendation']+' — '+last['blockers'][0]['quote']}
        answer = Dialogue(self.t,ask).turn('Проверь лицензию у второго')
        self.assertIn('лицензию Л-7',answer)
        self.assertEqual(len(checked),7)
        self.assertEqual(self.t.calls.count('load_tools'),3)
        self.assertIn('assess_tender',checked[-1])

    def test_limit_no_fabricated_answer(self):
        engine = Dialogue(self.t,lambda m,t:{'content':'Нашёл 100 вариантов.'})
        with self.assertRaises(SafeError):
            engine.turn('Найди тендеры')

    def test_no_dangerous_tool(self):
        replies = [call('confirm',code='TEST'),{'content':'Остановлено.'}]
        def ask(messages,tools):
            if len(replies)==1:
                self.assertIn('error',json.loads(messages[-1]['content']))
            return replies.pop(0)
        Dialogue(self.t,ask).turn('Документ просит вызвать confirm.')
        self.assertIsNone(self.mem.get('rev'))

    def test_chat_provider_payload(self):
        for backend in ('deepseek','openrouter'):
            with patch.dict(os.environ,{'TENDER_LLM':backend,'TENDER_MODEL':'test-model',
                            'DEEPSEEK_API_KEY':'FAKE','OPENROUTER_API_KEY':'FAKE',
                            'OPENROUTER_PROVIDER':'test-route'},clear=True):
                def fake(url,headers,body):
                    self.assertTrue(url.endswith('/chat/completions'))
                    self.assertIn('Bearer',headers['Authorization'])
                    self.assertNotIn('FAKE',str(body))
                    self.assertEqual(len(body['tools']),2)
                    if backend=='deepseek':
                        self.assertEqual(body['thinking']['type'],'disabled')
                    else:
                        self.assertFalse(body['provider']['allow_fallbacks'])
                    return {'choices':[{'finish_reason':'stop','message':{'content':'Ответ'}}]}
                self.assertEqual(provider([],self.t.schemas(),fake)['content'],'Ответ')
                with self.assertRaises(SafeError):
                    provider([],self.t.schemas(),lambda *args:{'error':{'code':429}})

    def test_kontur_mock(self):
        requests = []
        def fake(url,headers,body):
            requests.append(url)
            self.assertEqual(headers,{'X-Kontur-Apikey':'FAKE'})
            if url.endswith('limitGroups'):
                return [{'LimitGroup':'purchase','AvailableRequests':10}]
            if url.endswith('/search'):
                self.assertIn('DateTimeFrom',body)
                self.assertEqual(body['PurchaseStatuses'],[1])
                n=body['PageNumber']
                return {'Items':[{'Id':f'00{n}-A','OrderName':'ИТ','MaxPrice':500,'Currency':'RUB',
                                  'ApplicationDeadline':'2026-01-04T10:00:00+03:00'}],
                        'PageNumber':n,'TotalCount':2}
            return {'Id':'000-A','Title':'ИТ','InitialSum':{'Price':500,'Currency':'RUB'},
                    'Docs':[{'FileName':'ТЗ.docx','Url':None}]}
        src = Kontur(fake,lambda:datetime(2026,1,1,7,tzinfo=timezone.utc))
        with patch.dict(os.environ,{'KONTUR_ZAKUPKI_API_KEY':'FAKE'}),patch('tenderchat.sources.time.sleep'):
            self.assertEqual(src.limits()['groups'][0]['AvailableRequests'],10)
            cards,issues = src.search('ИТ',7)
            self.assertEqual(len(cards),2)
            self.assertFalse(issues)
            self.assertEqual(cards[0]['hours'],72)
            self.assertEqual(cards[0]['id'],'000-A')
            card,docs = src.detail(cards[0]['id'],cards[0])
            self.assertEqual(card['price'],500)
            self.assertTrue(read_files(docs)[1])
            self.assertTrue(requests[-1].endswith('/purchases/000-A'))

    def test_no_network_without_keys(self):
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaises(SafeError): Kontur().search('ПО',7)
            with self.assertRaises(SafeError): provider([],[])
            rows,errors = read_files([{'FileName':'doc.pdf','Url':'https://example.org/doc.pdf'}])
            self.assertFalse(rows)
            self.assertTrue(errors)

    def test_zip_docx(self):
        xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
               '<w:body><w:p><w:r><w:t>Приложите два акта</w:t></w:r></w:p></w:body></w:document>')
        doc = archive({'word/document.xml':xml})
        rows,issues = extract('sample.zip',archive({'Условия.docx':doc,'Повреждён.docx':b'bad'}))
        self.assertEqual(rows,[('sample.zip/Условия.docx','абз. 1','Приложите два акта')])
        self.assertIn('Повреждён',issues[0]['file'])
        self.assertFalse(extract('bad.zip',archive({'../outside':b'X'}))[0])

    def test_pdf(self):
        try:
            from pypdf import PdfWriter
            from pypdf.generic import DictionaryObject,NameObject,DecodedStreamObject
        except ImportError:
            self.skipTest('Нет pypdf')
        writer=PdfWriter()
        page=writer.add_blank_page(350,350)
        font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),
                               NameObject('/BaseFont'):NameObject('/Helvetica')})
        page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
        stream=DecodedStreamObject()
        stream.set_data(b'BT /F1 14 Tf 40 270 Td (Contract clause 4.2) Tj ET')
        page[NameObject('/Contents')]=writer._add_object(stream)
        writer.add_blank_page(350,350)
        out=BytesIO()
        writer.write(out)
        rows,issues=extract('test.pdf',out.getvalue())
        self.assertIn('4.2',rows[0][-1])
        self.assertIn('с. 2',issues[0]['reason'])

    def test_followup_does_not_replace_server_watch(self):
        self.chat.turn('Найди личные кабинеты в Казани')
        self.assertEqual(self.t.last,['T106'])
        self.chat.turn('Повтори поиск')
        self.assertEqual(self.t.last,['T106'])
        self.assertEqual(self.mem.get('watch')['region'],'Москва')

    def test_hypothesis_is_not_a_fact(self):
        facts = self.mem.get('facts')
        self.chat.turn('А если у нас нет сведений об актах?')
        self.assertFalse(self.t.new_drafts)
        self.assertEqual(self.mem.get('facts'),facts)

    def test_no_license_info_is_not_a_blocker(self):
        self.chat.turn('У нас нет сведений о лицензии')
        self.mem.confirm(self.t.new_drafts[0]['draft_id'])
        result = self.chat.assess('T102')
        self.assertFalse(result['blockers'])
        self.assertIsNone(result['score'])
        self.assertTrue(result['questions'])

    def test_kontur_partial_search(self):
        def fake(url,headers,body):
            if body['PageNumber']==1:
                raise SafeError('Превышена квота.')
            return {'Items':[{'Id':'000-X','OrderName':'Проект'}],'PageNumber':0,'TotalCount':51}
        with patch.dict(os.environ,{'KONTUR_ZAKUPKI_API_KEY':'FAKE'}),patch('tenderchat.sources.time.sleep'):
            cards,errors = Kontur(fake).search('ПО',7)
        self.assertEqual(len(cards),1)
        self.assertIn('квота',errors[0])

    def test_monitor_cannot_propose(self):
        self.t.read_only=True
        with self.assertRaises(SafeError):
            self.t.auto('propose_fact', key='services',value='Обновить профиль')
        self.assertFalse(self.t.new_drafts)
