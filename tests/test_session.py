"""Пользовательские сценарии для обоих интерфейсов."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from tenderchat.documents import SafeError
from tenderchat.session import Session, diagnostics


class SessionTests(TestCase):
    def setUp(self):
        self.chat = Session(db=':memory:')
        self.addCleanup(lambda: self.chat.mem.close())

    def test_readme(self):
        ask = self.chat.turn
        ask('Найди личные кабинеты в Москве от 2 до 5 млн рублей, на подачу от 72 часов')
        self.assertEqual(self.chat.tools.last, ['T101', 'T102', 'T103'])
        comparison = ask('Сравни первые две')
        self.assertIn('Рассмотреть участие', comparison)
        self.assertIn('Л-7', comparison)
        details = ask('Покажи все условия T101')
        self.assertEqual(details.count('· Соответствует'), 5)
        self.assertIn('Требования.docx, п. 4.2', details)
        self.assertIn('Анализ неполный', ask('Что с третьим?'))
        ask('Отбери T101 для участия')
        code = self.chat.tools.new_drafts[0]['draft_id']
        self.assertFalse(self.chat.mem.decisions())
        ask('Подтверждаю '+code)
        self.chat.restart()
        self.assertFalse(self.chat.tools.last)
        self.assertIn('Отобрана для участия', ask('/решения'))

    def test_cancel_is_final(self):
        self.chat.turn('Отклони T102 из-за отсутствия лицензии')
        code = self.chat.tools.new_drafts[0]['draft_id']
        self.chat.turn('Отменяю '+code)
        self.assertFalse(self.chat.mem.decisions())
        with self.assertRaises(SafeError):
            self.chat.turn('Подтверждаю '+code)

    def test_file_stays_local_with_model_enabled(self):
        self.chat.restart(use_llm=True)
        model = Mock(return_value={'content':'Продолжим диалог.'})
        self.chat.engine.ask = model
        with TemporaryDirectory() as root:
            doc = Path(root)/'Данные компании.txt'
            doc.write_text('Раздел 1\nДоговор № 654321. Приёмка по акту.\n', encoding='utf-8')
            self.chat.turn(f'/файл "{doc}"')
            result = self.chat.turn('приемка')
            self.assertIn('строка 2', result)
            self.assertIn('654321', result)
            self.assertIn('не найдено', self.chat.turn('Лицензия'))
            self.chat.turn('/закрыть')
        model.assert_not_called()
        self.assertEqual(self.chat.engine.history, [])
        self.chat.turn('Привет')
        model.assert_called_once()
        self.assertNotIn('654321', str(model.call_args))
        self.assertNotIn(doc.name, str(model.call_args))

    def test_file_failures(self):
        with TemporaryDirectory() as root:
            path = Path(root)/'Ошибка.txt'
            path.write_bytes(b'\xff')
            with self.assertRaisesRegex(SafeError,'UTF-8'):
                self.chat.turn('/файл '+str(path))
            self.assertIsNone(self.chat.file)
            with self.assertRaisesRegex(SafeError,'существующий файл'):
                self.chat.turn('/файл '+str(path.with_suffix('.pdf')))

    def test_unavailable_id(self):
        with self.assertRaises(SafeError):
            self.chat.turn('Сравни T101 и T999')
        self.assertFalse(self.chat.tools.scores)

    def test_confirmed_exclusion_applies_to_monitor(self):
        ask = self.chat.turn
        ask('Ищи проекты с 1С')
        ask('Сохрани этот поиск')
        ask('Подтверждаю '+self.chat.tools.new_drafts[0]['draft_id'])
        self.assertIn('T105', ask('/мониторинг'))
        ask('Исключай основную разработку на 1С, но оставь интеграции')
        ask('Подтверждаю '+self.chat.tools.new_drafts[0]['draft_id'])
        report = ask('/мониторинг')
        self.assertNotIn('T105', report)
        self.assertIn('T104', report)
        self.assertIn('T106', report)
        self.assertEqual(ask('/последний'), report)

    def test_no_secrets_in_diagnostics(self):
        with patch.dict('os.environ',{'TENDER_LLM':'deepseek', 'TENDER_MODEL':'model',
                                     'DEEPSEEK_API_KEY':'private-value',
                                     'KONTUR_ZAKUPKI_API_KEY':'private-value'}, clear=True):
            result = diagnostics()
        self.assertEqual(result.count('параметры заданы'), 2)
        self.assertNotIn('private-value', result)
