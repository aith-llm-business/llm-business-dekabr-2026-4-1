"""TenderChat. Запуск окна, терминального чата и мониторинга."""
import argparse
from importlib.util import find_spec
import os
import sqlite3
import sys
import time

from tenderchat.documents import SafeError
from tenderchat.session import Session, configuration, diagnostics, monitor, show_draft


def options():
    p = argparse.ArgumentParser(description='TenderChat · Поиск и проверка тендеров')
    p.add_argument('--source', choices=['demo','kontur'],default='demo',help='Источник закупок')
    p.add_argument('--llm',action='store_true',help='Подключить настроенную модель')
    p.add_argument('--trace',action='store_true',help='Показать вызовы функций в терминале')
    p.add_argument('--db',help='Файл SQLite или :memory: для временного сеанса')
    actions = p.add_mutually_exclusive_group()
    actions.add_argument('--window',action='store_true',help='Открыть окно чата')
    actions.add_argument('--cli',action='store_true',help='Использовать терминал')
    actions.add_argument('--check',action='store_true',help='Локально проверить зависимости и параметры')
    actions.add_argument('--monitor',action='store_true',help='Разовый поиск по сохранённому сценарию')
    actions.add_argument('--daily',action='store_true',help='Повторять мониторинг через 24 часа до остановки')
    actions.add_argument('--confirm',metavar='CODE',help='Подтвердить изменение')
    actions.add_argument('--cancel',metavar='CODE',help='Отменить черновик')
    actions.add_argument('--show',metavar='CODE',help='Показать черновик')
    return p.parse_args()


def terminal(session):
    print(f'\n  TenderChat    /    {session.label}\n')
    print('  /помощь  ·  /профиль  ·  /решения  ·  /выход\n')
    if session.use_llm:
        print('  Подключена внешняя модель. Используйте обезличенные данные.')
    else:
        print('  Попробуйте «Найди личные кабинеты в Москве», затем «Сравни первые две».')
    while True:
        try:
            line = input('\nВы  ›  ').strip()
        except EOFError:
            break
        if line.lower() in ('/выход','/exit','выход','/quit'):
            break
        if not line:
            continue
        try:
            answer=session.turn(line)
            print('\n'+session.label+'\n'+answer.strip())
        except SafeError as err:
            print('\n'+str(err))
        except (OSError,sqlite3.Error):
            print('\nНе удаётся открыть файл. Проверьте путь и права доступа.')
        for draft in session.tools.new_drafts:
            code=draft['draft_id']
            print('\n'+show_draft(draft))
            print(f'В течение 30 минут введите «Подтверждаю {code}» или «Отменяю {code}».')


def main():
    args = options()
    if args.check:
        print(diagnostics())
        return
    local = args.show or args.confirm or args.cancel
    if not local:
        if args.source=='kontur' and not (args.llm or args.monitor or args.daily):
            raise SafeError('Добавьте --llm для чата с Контур.Закупками или запустите сервер MCP.')
        missing = configuration(args.source,args.llm)
        if missing:
            raise SafeError('Настройте '+', '.join(missing)+'. Инструкция в docs/connect.md.')
    s=Session(args.source,args.llm,args.db,args.trace)
    try:
        if args.show:
            print(show_draft(s.mem.get('draft/'+args.show.upper())))
        elif args.cancel:
            s.mem.cancel(args.cancel)
            print('Черновик отменён.')
        elif args.confirm:
            print(s.confirm(args.confirm))
        elif args.monitor or args.daily:
            if not s.mem.get('watch'):
                raise SafeError('Сначала подтвердите сценарий мониторинга.')
            while True:
                try:
                    print(s.label+'\n'+s.turn('/мониторинг'),flush=True)
                except SafeError as err:
                    if not args.daily:
                        raise
                    print('Мониторинг не завершён. '+str(err),file=sys.stderr,flush=True)
                if not args.daily:
                    return
                time.sleep(86400)
        else:
            display = (sys.platform in ('win32','darwin') or os.getenv('DISPLAY')
                       or os.getenv('WAYLAND_DISPLAY') or os.getenv('QT_QPA_PLATFORM'))
            interactive = not sys.stdin or sys.stdin.isatty()
            if args.window or (display and interactive and not args.cli and not args.trace and find_spec('PyQt5')):
                if not display:
                    raise SafeError('Графический сеанс недоступен. Запустите python3 chat.py --cli.')
                try:
                    from tenderchat.desktop import run
                except ImportError:
                    raise SafeError('Для окна установите PyQt5. Для терминала используйте --cli.') from None
                run(s)
            else:
                terminal(s)
    finally:
        s.mem.close()


if __name__=='__main__':
    try:
        main()
    except SafeError as exc:
        sys.exit(str(exc))
    except (sqlite3.Error,OSError):
        sys.exit('Не удаётся открыть данные. Проверьте доступ к файлам или укажите --db :memory:.')
    except KeyboardInterrupt:
        print('\nДиалог остановлен.')
