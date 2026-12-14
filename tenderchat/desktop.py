"""Окно TenderChat. Использует тот же сеанс, что и терминальный клиент."""
import os
from html import escape
import re
import sqlite3

from PyQt5.QtCore import Qt, QSize, QRectF, QPointF, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QFontDatabase, QColor, QIcon, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QWidget, QMainWindow, QFrame, QHBoxLayout, QVBoxLayout, QLabel,
    QLineEdit, QPushButton, QScrollArea, QDialog, QFileDialog, QComboBox,
    QFormLayout, QSizePolicy, QLayout,
)
from .documents import SafeError
from .session import show_draft

INK, MUTED, GREEN, NAV, PAPER = '#152F31', '#546D6D', '#087966', '#102F31', '#F6F8F7'
FONT = 'Sans Serif'


def icon(name,color=GREEN,size=20):
    """Монохромные значки в координатах 24 × 24."""
    pix=QPixmap(size*2,size*2)
    pix.fill(Qt.transparent)
    p=QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size/12,size/12)
    p.setPen(QPen(QColor(color),1.85,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
    def stroke(*points):
        for a,b in zip(points,points[1:]):
            p.drawLine(QPointF(*a),QPointF(*b))
    def box(x,y,w,h,r=2):
        p.drawRoundedRect(QRectF(x,y,w,h),r,r)
    if name in ('logo','search'):
        if name=='logo':
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            box(0,0,24,24,7)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(NAV if color!='#087966' else 'white'),1.8,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
            p.drawEllipse(QRectF(4.7,4.7,12.1,12.1))
            stroke((15.3,15.3),(19.4,19.4))
            stroke((8.2,10.8),(10.1,12.6),(13.6,8.9))
        else:
            p.drawEllipse(QRectF(3,3,14,14))
            stroke((15.2,15.2),(21,21))
    elif name=='plus':
        stroke((5,12),(19,12))
        stroke((12,5),(12,19))
    elif name=='book':
        box(5,3,14,18)
        stroke((9,8),(15,8))
        stroke((9,12),(15,12))
        stroke((9,16),(12,16))
    elif name=='tick':
        box(3,3,18,18,5)
        stroke((7.5,12),(10.5,15),(16.5,9))
    elif name=='clock':
        p.drawEllipse(QRectF(3,3,18,18))
        stroke((12,7),(12,12),(16,14))
    elif name=='doc':
        stroke((5,3),(14,3),(19,8),(19,21),(5,21),(5,3))
        stroke((14,3),(14,8),(19,8))
        stroke((9,12),(15,12))
        stroke((9,16),(13,16))
    elif name=='settings':
        for y,x in ((6,8),(12,15),(18,10)):
            stroke((3,y),(x-2,y))
            stroke((x+2,y),(21,y))
            p.drawEllipse(QPointF(x,y),2,2)
    elif name=='compare':
        box(3,4,7,16)
        box(14,4,7,16)
    elif name=='up':
        stroke((5,12),(12,5),(19,12))
        stroke((12,5),(12,20))
    elif name=='next':
        stroke((9,6),(15,12),(9,18))
    p.end()
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


def stack(parent=None, horizontal=False, margins=(0,0,0,0), gap=0):
    layout=(QHBoxLayout if horizontal else QVBoxLayout)(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(gap)
    return layout


def label(text, size=14, color=INK, bold=False, wrap=False):
    w=QLabel()
    w.setTextFormat(Qt.PlainText)
    w.setText(text)
    w.setWordWrap(wrap)
    w.setStyleSheet(f'color:{color};font-size:{size}px;font-weight:{600 if bold else 400};background:transparent;border:0;')
    return w


def panel(color='white',border='transparent',radius=14):
    w=QFrame()
    w.setObjectName('panel')
    w.setStyleSheet(f'QFrame#panel{{background:{color};border:1px solid {border};border-radius:{radius}px;}}')
    return w


def button(text, cb, kind='light', glyph=None):
    styles={'light':('white',INK,'#D6E3DE','#EBF6F1'),
            'nav':('transparent','#DAEAE6','transparent','#20474A'),
            'mint':('#AAEED2',NAV,'#AAEED2','#C5F5E0'),
            'main':(GREEN,'#FFFFFF',GREEN,'#056452'),
            'side':('#204547','#E1F7EE','#31575A','#2B5556')}
    bg,fg,edge,hover=styles[kind]
    b=QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setMinimumHeight(38 if kind!='nav' else 42)
    pos='left' if kind in ('nav','side') else 'center'
    b.setStyleSheet(f'''QPushButton{{background:{bg};color:{fg};font-size:14px;font-weight:500;
                     padding:0px 12px;border:1px solid {edge};border-radius:10px;text-align:{pos};}}
                     QPushButton:hover{{background:{hover};}}
                     QPushButton:focus{{border:1px solid #35B995;}}
                     QPushButton:disabled{{color:#8BA7A2;}}''')
    if glyph:
        b.setIcon(icon(glyph,fg,18))
        b.setIconSize(QSize(18,18))
    b.clicked.connect(lambda: cb())
    return b


class Connect(QDialog):
    def __init__(self,parent):
        super().__init__(parent)
        self.setWindowTitle('Подключения · TenderChat')
        self.setMinimumWidth(550)
        s=parent.session
        layout=stack(self,margins=(27,24,27,24),gap=16)
        layout.addWidget(label('Подключения',22,INK,True))
        layout.addWidget(label('Ключи используются до закрытия приложения. Смена режима начнёт новый диалог.',14,MUTED,wrap=True))
        self.setStyleSheet('QDialog{background:white;} QLineEdit,QComboBox{background:white; color:#152F31; padding:7px; border:1px solid #CADBD5; border-radius:6px; min-height:20px;} QComboBox QAbstractItemView{background:white;color:#152F31;selection-background-color:#D7F2E6;}')
        form=QFormLayout()
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(15)
        layout.addLayout(form)
        self.source=QComboBox()
        self.source.addItems(['Демокаталог','Контур.Закупки'])
        self.source.setCurrentIndex(int(s.mem.mode=='kontur'))
        self.route=QComboBox()
        self.route.addItems(['Без внешней модели','DeepSeek','OpenRouter'])
        if s.use_llm:
            self.route.setCurrentIndex(1 if os.getenv('TENDER_LLM')=='deepseek' else 2)
        form.addRow(label('Источник'),self.source)
        form.addRow(label('Модель'),self.route)
        self.fields={}
        for key,title,hint in [
            ('KONTUR_ZAKUPKI_API_KEY','Ключ Контура','API Контур.Закупок'),
            ('TENDER_FILE_HOSTS','Хосты файлов','Имена хостов через запятую'),
            ('TENDER_MODEL','ID модели','Модель с поддержкой инструментов'),
            ('OPENROUTER_PROVIDER','Поставщик','Идентификатор поставщика'),
            ('OPENROUTER_API_KEY','Ключ OpenRouter','API OpenRouter'),
            ('DEEPSEEK_API_KEY','Ключ DeepSeek','API DeepSeek')]:
            w=QLineEdit()
            w.setPlaceholderText(hint)
            if 'KEY' in key:
                w.setEchoMode(QLineEdit.Password)
            w.setText(os.getenv(key,''))
            title_w=label(title)
            form.addRow(title_w,w)
            self.fields[key]=(title_w,w)
        self.note=label('',13,MUTED,wrap=True)
        layout.addWidget(self.note)
        self.err=label('',13,'#B34436',True,True)
        layout.addWidget(self.err)
        bar=stack(horizontal=True,gap=10)
        bar.addStretch()
        bar.addWidget(button('Отмена',self.reject))
        bar.addWidget(button('Применить',self.save,'main'))
        layout.addLayout(bar)
        self.source.currentIndexChanged.connect(self.refresh)
        self.route.currentIndexChanged.connect(self.refresh)
        self.refresh()

    def refresh(self):
        real=self.source.currentIndex()==1
        ai=self.route.currentIndex()
        for key,(title,w) in self.fields.items():
            visible=(real if key in ('KONTUR_ZAKUPKI_API_KEY','TENDER_FILE_HOSTS') else
                     ai==2 if key.startswith('OPENROUTER') else ai==1 if key.startswith('DEEPSEEK') else bool(ai))
            w.setVisible(visible)
            title.setVisible(visible)
        self.err.hide()
        self.note.setText('Профиль, сообщения и фрагменты закупок будут переданы выбранной модели. Возможны расходы по тарифу.' if ai else
                          'Для поиска в Контур.Закупках выберите модель.' if real else
                          'Локальный режим работает на шести примерах без сетевых запросов.')
        QTimer.singleShot(0,self.adjustSize)

    def save(self):
        route=['','deepseek','openrouter'][self.route.currentIndex()]
        mode=['demo','kontur'][self.source.currentIndex()]
        error=''
        if mode=='kontur' and not route:
            error='Выберите модель для диалога по закупкам Контура.'
        values={k:w.text().strip() for k,(_,w) in self.fields.items() if not w.isHidden()}
        for k,v in values.items():
            if not v and k!='TENDER_FILE_HOSTS' and not error:
                error='Заполните поле «'+self.fields[k][0].text()+'».'
        if error:
            self.err.setText(error)
            self.err.show()
            self.adjustSize()
            return
        self.options=(mode,bool(route),values | {'TENDER_LLM':route})
        self.accept()


class Reply(QThread):
    finished_text=pyqtSignal(str,bool)

    def __init__(self,session,text):
        super().__init__()
        self.session=session
        self.text=text

    def run(self):
        try:
            self.finished_text.emit(self.session.turn(self.text),False)
        except SafeError as err:
            self.finished_text.emit(str(err),True)
        except (OSError,sqlite3.Error):
            self.finished_text.emit('Не удалось прочитать файл. Проверьте путь и права доступа.',True)
        except Exception:
            self.finished_text.emit('Не удалось обработать запрос. Уточните данные или проверьте подключение.',True)


def clear(layout):
    while layout.count():
        item=layout.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()


def tile(name, title, detail, action):
    w=QPushButton()
    w.setAccessibleName(title)
    w.setMinimumHeight(78)
    w.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Minimum)
    w.setCursor(Qt.PointingHandCursor)
    w.setStyleSheet('''QPushButton{background:white;border:1px solid #DDE7E3;border-radius:14px;}
        QPushButton:focus,QPushButton:hover{border-color:#67BFA3;background:#FCFFFD;}''')
    row=stack(w,True,(18,13,20,13),15)
    badge=label('')
    badge.setPixmap(icon(name,GREEN,22).pixmap(22,22))
    badge.setFixedSize(44,44)
    badge.setAlignment(Qt.AlignCenter)
    badge.setStyleSheet('background:#E4F6EE;border-radius:12px;')
    row.addWidget(badge)
    captions=stack(gap=5)
    captions.addWidget(label(title,16,INK,True))
    captions.addWidget(label(detail,14,MUTED,wrap=True))
    row.addLayout(captions,1)
    arrow=label('')
    arrow.setPixmap(icon('next','#63827D',18).pixmap(18,18))
    row.addWidget(arrow)
    for child in w.findChildren(QLabel):
        child.setAttribute(Qt.WA_TransparentForMouseEvents)
    w.clicked.connect(lambda: action())
    return w


EXAMPLE = 'Найди личные кабинеты в Москве от 2 до 5 млн рублей, на подачу от 72 часов'


class Window(QMainWindow):
    def __init__(self,session):
        super().__init__()
        self.session=session
        self.job=None
        self.is_start=True
        self.setWindowTitle('TenderChat')
        self.setWindowIcon(icon('logo',GREEN,64))
        self.resize(1100,780)
        self.setMinimumSize(900,620)
        root=QWidget()
        root.setObjectName('root')
        root.setStyleSheet('QWidget#root{background:'+PAPER+';}')
        self.setCentralWidget(root)
        columns=stack(root,True)
        self.nav=panel(NAV,radius=0)
        self.nav.setFixedWidth(242)
        columns.addWidget(self.nav)
        side=stack(self.nav,margins=(17,29,17,20),gap=4)
        brand=stack(horizontal=True,margins=(9,0,0,0),gap=10)
        mark=label('')
        mark.setPixmap(icon('logo','#AAEED2',34).pixmap(34,34))
        brand.addWidget(mark)
        brand.addWidget(label('TenderChat',21,'#F7FFFD',True),1)
        side.addLayout(brand)
        side.addSpacing(25)
        new=button(' Новый диалог',self.reset,'mint','plus')
        new.setMinimumHeight(43)
        side.addWidget(new)
        side.addSpacing(25)
        self.section(side,'РАБОЧАЯ ОБЛАСТЬ')
        self.actions=[]
        for title,cmd,glyph in [('Профиль компании','/профиль','book'),
                                ('Мои решения','/решения','tick'),
                                ('Мониторинг','/сценарий','clock')]:
            b=button(' '+title,lambda c=cmd,t=title:self.send(c,t),'nav',glyph)
            self.actions.append(b)
            side.addWidget(b)
        side.addWidget(button(' Поиск в файле',self.pick_file,'nav','doc'))
        side.addSpacing(16)
        self.selection=stack(gap=6)
        side.addLayout(self.selection)
        side.addStretch(1)
        side.addWidget(button(' Помощь',lambda:self.send('/помощь','Помощь'),'nav','book'))
        side.addWidget(button(' Подключения',self.connect_dialog,'side','settings'))

        main=stack()
        columns.addLayout(main,1)
        bar=panel('white',radius=0)
        bar.setFixedHeight(72)
        header=stack(bar,True,(32,0,32,0),14)
        self.title=label('Поиск тендеров',18,INK,True)
        header.addWidget(self.title)
        header.addStretch()
        self.status=label('')
        self.status.setFixedHeight(31)
        self.status.setStyleSheet('background:#E5F5EC;color:#17624F;padding:6px 12px;font-size:13px;border-radius:12px;')
        header.addWidget(self.status)
        self.closefile=button('Закрыть файл',lambda:self.send('/закрыть','Закрыть файл'))
        header.addWidget(self.closefile)
        main.addWidget(bar)

        self.scroll=QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet('QScrollArea{background:transparent;} QScrollBar:vertical{background:transparent;width:8px;} QScrollBar::handle:vertical{background:#B2C7C1;min-height:20px;border-radius:4px;} QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}')
        self.page=QWidget()
        self.page.setObjectName('chat')
        self.page.setStyleSheet('QWidget#chat{background:'+PAPER+';}')
        self.feed=stack(self.page,margins=(40,25,40,15),gap=16)
        self.feed.setSizeConstraint(QLayout.SetNoConstraint)
        self.scroll.setWidget(self.page)
        main.addWidget(self.scroll,1)

        base=stack(margins=(40,6,40,25),gap=12)
        self.busy=label('Проверяю данные…',13,GREEN,True)
        self.busy.hide()
        base.addWidget(self.busy)
        self.shortcuts=stack(horizontal=True,gap=8)
        base.addLayout(self.shortcuts)
        self.composer=panel('white','#BBD4CB',16)
        write=stack(self.composer,True,(10,10,10,10),10)
        add=button('',self.pick_file,'light','doc')
        add.setToolTip('Открыть файл для локального поиска')
        add.setAccessibleName('Открыть файл')
        add.setFixedSize(40,40)
        write.addWidget(add)
        self.input=QLineEdit()
        self.input.setMaxLength(4000)
        self.input.setStyleSheet('border:0;background:white;color:#152F31;font-size:15px;selection-background-color:#A6E5CB;selection-color:#152F31;')
        self.input.returnPressed.connect(self.submit)
        write.addWidget(self.input,1)
        send=button('',self.submit,'main','up')
        send.setFixedSize(42,42)
        send.setAccessibleName('Отправить')
        send.setToolTip('Отправить  ·  Enter')
        write.addWidget(send)
        base.addWidget(self.composer)
        self.hint=label('',12,MUTED,wrap=True)
        self.hint.setAlignment(Qt.AlignCenter)
        base.addWidget(self.hint)
        main.addLayout(base)
        self.welcome()

    def section(self,where,name):
        text=label(name,11,'#94B9B2',True)
        text.setContentsMargins(11,1,0,6)
        where.addWidget(text)

    def sync(self):
        s=self.session
        self.status.setText(s.label)
        self.closefile.setVisible(bool(s.file))
        for b in self.actions:
            b.setEnabled(not s.file)
        for b in self.page.findChildren(QPushButton,'draftAction'):
            b.setVisible(not s.file)
        self.title.setText('Поиск в документе' if s.file else 'Поиск тендеров')
        self.input.setPlaceholderText('Введите слово или фразу' if s.file else 'Задайте вопрос о закупках…')
        if s.file:
            msg='Локальный поиск по тексту. Файл остаётся на устройстве.'
        elif s.use_llm:
            msg='Сообщения и данные о закупках передаются внешней модели. Проверьте выводы по оригиналам.'
        else:
            msg='В каталоге 6 примеров. Для свободного диалога с ИИ откройте «Подключения».'
        self.hint.setText(msg)
        clear(self.selection)
        if s.file:
            self.section(self.selection,'ОТКРЫТЫЙ ФАЙЛ')
            self.selection.addWidget(label(s.file.name,13,'#D6EEE4',wrap=True))
        elif s.tools.last and not self.is_start:
            self.section(self.selection,'ПОСЛЕДНЯЯ ПОДБОРКА')
            for tid in s.tools.last[:3]:
                card=s.tools.cards.get(tid) or s.mem.get('known/'+tid,{})
                amount=card.get('price')
                short=tid if len(tid)<15 else tid[:12]+'…'
                if isinstance(amount,(int,float)) and card.get('currency') in ('RUB','₽',None) and len(short)<10:
                    short+='   ·   '+f'{amount/1e6:.2f}'.rstrip('0').rstrip('.').replace('.',',')+' млн ₽'
                b=button(short,lambda t=tid:self.send('Проверь '+t),'side')
                b.setToolTip(str(card.get('title',''))+'  ·  '+tid)
                self.selection.addWidget(b)
        elif s.mem.get('watch'):
            watch=s.mem.get('watch')
            self.section(self.selection,'СОХРАНЁННЫЙ ПОИСК')
            parts=[str(watch.get('query',''))]
            if watch.get('region'):
                parts.append(str(watch['region']))
            if watch.get('min_hours'):
                parts.append('До подачи от '+str(watch['min_hours'])+' ч')
            info=label('\n'.join(parts)[:105],14,'#DBF0E9',wrap=True)
            info.setContentsMargins(11,0,10,0)
            self.selection.addWidget(info)

    def welcome(self):
        clear(self.feed)
        clear(self.shortcuts)
        self.is_start=True
        self.input.clear()
        self.sync()
        self.feed.setAlignment(Qt.AlignVCenter)
        home=QWidget()
        lay=stack(home,margins=(6,5,6,8),gap=12)
        lay.addWidget(label('Какие тендеры ищем?',29,INK,True))
        lay.addWidget(label('Опишите задачу, укажите регион и бюджет или выберите действие.',15,MUTED,wrap=True))
        lay.addSpacing(10)
        demo=self.session.mem.mode=='demo'
        lay.addWidget(tile('search','Найти закупки','Личные кабинеты  ·  Москва  ·  2–5 млн ₽  ·  от 72 ч до подачи',
                           lambda:self.send(EXAMPLE)))
        if demo:
            lay.addWidget(tile('compare','Сравнить условия участия','Проверить опыт и лицензии по документам T101 и T102',
                               lambda:self.send('Сравни T101 и T102')))
        else:
            lay.addWidget(tile('book','Проверить профиль компании','Посмотреть подтверждённые возможности и критерии отбора',
                               lambda:self.send('/профиль','Профиль компании')))
        lay.addWidget(tile('doc','Найти в своём документе','Открыть PDF, DOCX, ZIP или TXT для поиска на устройстве',self.pick_file))
        self.feed.addWidget(home)
        self.input.setFocus()

    def reset(self):
        self.session.restart()
        self.welcome()

    def connect_dialog(self):
        dialog=Connect(self)
        if dialog.exec_():
            source,ai,values=dialog.options
            os.environ.update(values)
            self.session.restart(source,ai)
            self.welcome()
        dialog.deleteLater()

    def pick_file(self):
        path,_=QFileDialog.getOpenFileName(self,'Открыть документ','','Документы (*.docx *.pdf *.zip *.txt)')
        if path:
            self.send('/файл '+path,'Открыть '+os.path.basename(path))

    def submit(self):
        text=self.input.text().strip()
        if not text or self.job:
            return
        self.input.clear()
        self.send(text)

    def bubble(self,text,mine=False,error=False,draft=None):
        outer=QWidget()
        row=stack(outer,True)
        if mine:
            row.addStretch()
        box=panel('#DAF2E6' if mine else '#FFF3EF' if error else 'white',
                  '#D6EBDF' if mine else '#F4D6CF' if error else '#DFE9E5')
        body=stack(box,margins=(18,14,18,14),gap=9)
        if not mine:
            head='Проверьте изменение' if draft else 'Уточнение' if error else 'TenderChat'
            body.addWidget(label(head,13,'#A14635' if error else GREEN,True))
        content=label(text.strip(),15,INK,wrap=True)
        content.setTextInteractionFlags(Qt.TextSelectableByMouse|Qt.TextSelectableByKeyboard)
        if mine:
            content.ensurePolished()
            width=content.fontMetrics().horizontalAdvance(text.strip())+5
            content.setFixedWidth(min(width,465))
        else:
            safe=escape(text.strip())
            if not self.session.file:
                safe=re.sub(r'(?m)^((?:\d+\. )?T10[1-6])(?= ·)',r'<b style="color:#087966">\1</b>',safe)
                for phrase in ('Рассмотреть участие','Есть обязательное препятствие','Анализ неполный','Нужна проверка'):
                    safe=safe.replace(phrase,'<b>'+phrase+'</b>')
            content.setTextFormat(Qt.RichText)
            content.setText('<div style="line-height:120%">'+safe.replace('\n','<br>')+'</div>')
            content.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        body.addWidget(content)
        if draft:
            body.addWidget(label('Черновик действует 30 минут.',12,MUTED))
            buttons=stack(horizontal=True,gap=10)
            def apply(yes):
                ok.setDisabled(True)
                cancel.setDisabled(True)
                self.send(('Подтверждаю ' if yes else 'Отменяю ')+draft['draft_id'],
                          'Подтверждаю изменение' if yes else 'Отменяю изменение')
            ok=button('Подтвердить',lambda:apply(True),'main','tick')
            cancel=button('Отменить',lambda:apply(False))
            ok.setObjectName('draftAction')
            cancel.setObjectName('draftAction')
            buttons.addWidget(ok)
            buttons.addWidget(cancel)
            buttons.addStretch()
            body.addLayout(buttons)
        row.addWidget(box,0 if mine else 1)
        if not mine:
            row.addSpacing(15)
        self.feed.addWidget(outer)
        QTimer.singleShot(0,self.scroll_down)

    def scroll_down(self):
        bar=self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def send(self,text,shown=None):
        if self.job or not text.strip():
            return
        if not self.session.file and text.lower() in ('/выход','/exit','/quit'):
            self.close()
            return
        if text.lower()=='/закрыть' or text.lower().startswith('/файл '):
            self.input.clear()
        if self.is_start:
            clear(self.feed)
            self.feed.setAlignment(Qt.AlignTop)
            self.is_start=False
        clear(self.shortcuts)
        if not shown and text.lower().startswith('/файл '):
            shown='Открыть '+os.path.basename(text.split(' ',1)[1])
        self.bubble(shown or text,mine=True)
        self.pending=text
        self.busy.show()
        self.toggle(False)
        self.busy.setText('Проверяю данные…')
        self.job=Reply(self.session,text)
        self.job.finished_text.connect(self.result)
        self.job.start()

    def toggle(self,enabled):
        for w in (self.composer,self.nav,self.closefile,self.page):
            w.setEnabled(enabled)

    def result(self,text,error):
        self.job.wait()
        self.job.deleteLater()
        self.job=None
        self.busy.hide()
        self.toggle(True)
        self.sync()
        self.bubble(text or 'Ответ пуст. Повторите запрос.',error=error)
        for draft in self.session.tools.new_drafts:
            self.bubble(show_draft(draft),draft=draft)
        if not self.session.tools.new_drafts:
            self.suggest()
        self.input.setFocus()
        QTimer.singleShot(30,self.scroll_down)

    def suggest(self):
        t=self.session.tools
        if self.session.file:
            items=[('Опыт','опыт'),('Акты','акт'),('Лицензии','лиценз'),('Оплата','оплат')]
        elif self.pending in ('/сценарий','/последний'):
            items=[('Последний отчёт','/последний')]
            if self.session.mem.get('watch'):
                items.insert(0,('Запустить поиск','/мониторинг'))
        elif self.pending.startswith(('Подтверждаю','Отменяю','/решения')):
            items=[('Мои решения','/решения'),('Мониторинг','/сценарий')]
        elif t.focus:
            tid=t.focus
            suffix=' '+tid if len(tid)<=6 else ''
            items=[('Документы','Покажи документы '+tid),
                   ('Все условия','Покажи все условия '+tid),
                   ('Отобрать'+suffix,'Отбери '+tid+' для участия'),('Отклонить'+suffix,'Отклони '+tid)]
            if tid not in t.scores:
                items[0]=('Проверить','Проверь '+tid)
        elif t.last:
            items=[('Проверить первую','Проверь '+t.last[0]),('Сохранить поиск','Сохрани этот поиск')]
            if len(t.last)>1:
                items.insert(0,('Сравнить две','Сравни первые две'))
        else:
            items=[('Найти закупки',EXAMPLE),('Профиль','/профиль')]
        for title,cmd in items:
            b=button(title,lambda c=cmd,n=title:self.send(c,n if c.startswith('/') else None))
            b.setToolTip(cmd)
            self.shortcuts.addWidget(b)
        self.shortcuts.addStretch()

    def closeEvent(self,event):
        if self.job:
            self.busy.setText('Дождитесь завершения текущего запроса перед выходом.')
            event.ignore()
        else:
            event.accept()


def application():
    global FONT
    app=QApplication.instance() or QApplication(['TenderChat'])
    app.setStyle('Fusion')
    fonts=QFontDatabase().families()
    FONT=next((x for x in ('Inter','Segoe UI','SF Pro Text','Noto Sans','DejaVu Sans') if x in fonts),FONT)
    app.setFont(QFont(FONT,10))
    return app


def run(session):
    app=application()
    window=Window(session)
    window.show()
    return app.exec_()
