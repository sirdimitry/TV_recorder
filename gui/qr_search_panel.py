"""One workspace for selecting a channel, scanning video and reviewing QR hits."""
import asyncio
import threading
import tkinter as tk
from datetime import datetime, timedelta
from io import BytesIO
from queue import Empty, Queue
from tkinter import ttk
from urllib.parse import urlsplit

import customtkinter as ctk
from PIL import Image

from core.archive_catalog import normalized
from core.archive_controller import parse_archive_interval
from core.qr_search import QRScanner
from core.recorder import Recorder
from core.tv_archive import MOSCOW
from gui.archive_panel import PROVIDERS, STAMP
from utils.config import Config
from utils.tk_helpers import bind_cyrillic_layout_shortcuts

LIVE = 'Прямой эфир'
ZONE_NAMES = ('Верх слева', 'Верх по центру', 'Верх справа', 'Слева', 'Центр', 'Справа',
              'Низ слева', 'Низ по центру', 'Низ справа')


class QRSearchPanel(ctk.CTkFrame):
    def __init__(self, parent, archive_controller, storage, open_archive):
        super().__init__(parent, fg_color='transparent')
        self.colors = Config.COLORS
        self.archive_controller = archive_controller
        self.storage = storage
        self.open_archive = open_archive
        self.events = Queue()
        self.stopped = threading.Event()
        self.worker = None
        self.regions = set()
        self.results = {}
        self.rows = {}
        self.gaps = 0
        self.scanned_channel = None
        self.scanned_provider = None
        self._build()
        self.poll_id = self.after(150, self._poll)

    def _label(self, parent, title, **kwargs):
        return ctk.CTkLabel(parent, text=title, text_color=self.colors['text_primary'], **kwargs)

    def _button(self, parent, title, action, **kwargs):
        return ctk.CTkButton(parent, text=title, command=action, height=32,
                             fg_color=self.colors['bg_tertiary'], hover_color=self.colors['bg_hover'],
                             text_color=self.colors['text_primary'], **kwargs)

    def _entry(self, parent, variable=None, **kwargs):
        entry = ctk.CTkEntry(parent, textvariable=variable, height=32,
                            fg_color=self.colors['bg_primary'], border_color=self.colors['border'], **kwargs)
        bind_cyrillic_layout_shortcuts(entry)
        return entry

    def _build(self):
        c = self.colors
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        form = ctk.CTkFrame(self, fg_color=c['bg_secondary'])
        form.grid(row=0, column=0, sticky='ew', pady=(0, 8))
        form.columnconfigure(0, weight=1)
        inputs = ctk.CTkFrame(form, fg_color='transparent')
        inputs.grid(row=0, column=0, sticky='ew', padx=12, pady=10)
        inputs.columnconfigure(1, weight=1)
        self.source = tk.StringVar(value=next(iter(PROVIDERS)))
        self.channel = tk.StringVar()
        now = datetime.now(MOSCOW).replace(second=0, microsecond=0) - timedelta(minutes=2)
        self.start = tk.StringVar(value=(now - timedelta(hours=1)).strftime(STAMP))
        self.end = tk.StringVar(value=now.strftime(STAMP))
        self._label(inputs, 'Источник').grid(row=0, column=0, sticky='w', padx=(0, 12))
        ctk.CTkOptionMenu(inputs, variable=self.source, values=[*PROVIDERS, LIVE],
                         command=self._source_changed).grid(row=0, column=1, sticky='w')
        self._label(inputs, 'Канал').grid(row=1, column=0, sticky='w', padx=(0, 12))
        channel_row = ctk.CTkFrame(inputs, fg_color='transparent')
        channel_row.grid(row=1, column=1, sticky='ew', pady=4)
        self.channel_filter = self._entry(channel_row, width=145, placeholder_text='Найти канал')
        self.channel_filter.pack(side='left', padx=(0, 6))
        self.channel_filter.bind('<KeyRelease>', lambda _: self.refresh_channels(), add='+')
        self.channel_menu = ctk.CTkComboBox(channel_row, variable=self.channel, values=[''],
                                           state='readonly', height=32)
        self.channel_menu.pack(fill='x', side='left', expand=True)

        self.dates = ctk.CTkFrame(inputs, fg_color='transparent')
        self.dates.grid(row=2, column=0, columnspan=2, sticky='w', pady=(2, 4))
        for title, variable in (('С · МСК', self.start), ('По', self.end)):
            self._label(self.dates, title).pack(side='left', padx=(0, 8))
            self._entry(self.dates, variable, width=154).pack(side='left', padx=(0, 10))
        self.date_hint = self._label(inputs, 'ДД.ММ.ГГГГ ЧЧ:ММ[:СС]', font=ctk.CTkFont(size=11))
        self.date_hint.grid(row=3, column=0, columnspan=2, sticky='w')
        self._label(inputs, 'Текст QR').grid(row=4, column=0, sticky='w', padx=(0, 12))
        self.target = self._entry(inputs, placeholder_text='Оставь пустым для поиска всех QR')
        self.target.grid(row=4, column=1, sticky='ew')

        zones = ctk.CTkFrame(form, fg_color=c['bg_primary'])
        zones.grid(row=0, column=1, sticky='nsew', padx=(0, 12), pady=10)
        self._label(zones, 'Область экрана').grid(row=0, column=0, columnspan=3, pady=(4, 0))
        self.zone_buttons = []
        for index, title in enumerate(ZONE_NAMES):
            row, col = divmod(index, 3)
            button = self._button(zones, title, lambda i=index: self._toggle_region(i), width=95)
            button.grid(row=row + 1, column=col, padx=2, pady=2, sticky='ew')
            self.zone_buttons.append(button)
        self.full_button = self._button(zones, 'Весь кадр', lambda: self._toggle_region(None))
        self.full_button.grid(row=4, column=0, columnspan=3, sticky='ew', padx=2, pady=2)
        self._toggle_region(None)

        actions = ctk.CTkFrame(self, fg_color='transparent')
        actions.grid(row=1, column=0, sticky='ew', pady=(0, 8))
        self.start_button = ctk.CTkButton(actions, text='Найти QR', command=self._start, width=96,
                                          fg_color=c['accent'], text_color=c['accent_text'])
        self.start_button.pack(side='left')
        self.stop_button = self._button(actions, 'Остановить', self._stop, width=95, state='disabled')
        self.stop_button.pack(side='left', padx=6)
        self.progress = ctk.CTkProgressBar(actions, width=145, progress_color=c['accent'])
        self.progress.set(0)
        self.progress.pack(side='left', padx=6)
        self.status = self._label(actions, 'Выбери канал и интервал', anchor='w',
                                  justify='left', wraplength=500)
        self.status.pack(side='left', padx=6, fill='x', expand=True)

        report = ctk.CTkFrame(self, fg_color=c['bg_secondary'])
        report.grid(row=2, column=0, sticky='nsew')
        report.columnconfigure(0, weight=1)
        report.rowconfigure(0, weight=1)
        style = ttk.Style()
        style.configure('QR.Treeview', background=c['bg_primary'], fieldbackground=c['bg_primary'],
                        foreground=c['text_primary'], rowheight=27, borderwidth=0)
        style.map('QR.Treeview', background=[('selected', c['bg_active'])])
        self.table = ttk.Treeview(report, columns=('start', 'end', 'text'), show='headings',
                                  selectmode='browse', style='QR.Treeview')
        for col, title, width in (('start', 'Начало · МСК', 145), ('end', 'Конец · МСК', 145),
                                  ('text', 'Содержимое QR', 230)):
            self.table.heading(col, text=title, anchor='w')
            self.table.column(col, width=width, minwidth=95, stretch=col == 'text')
        self.table.tag_configure('gap', foreground=c['yellow'])
        self.table.grid(row=0, column=0, sticky='nsew', padx=(8, 0), pady=8)
        scroll = ttk.Scrollbar(report, orient='vertical', command=self.table.yview)
        scroll.grid(row=0, column=1, sticky='ns', pady=8)
        self.table.configure(yscrollcommand=scroll.set)
        self.table.bind('<<TreeviewSelect>>', self._select_result)
        self.table.bind('<Double-1>', lambda _: self._show_archive())
        detail = ctk.CTkFrame(report, fg_color='transparent', width=307)
        detail.grid(row=0, column=2, sticky='nsew', padx=8, pady=8)
        self.image = self._label(detail, 'Выбери строку для просмотра кадра', width=300)
        self.image.pack(pady=(0, 4))
        self.detail_text = self._label(detail, '', width=300, wraplength=300, justify='left')
        self.detail_text.pack()
        buttons = ctk.CTkFrame(detail, fg_color='transparent')
        buttons.pack(pady=5)
        self.open_button = self._button(buttons, 'Открыть в архиве', self._show_archive,
                                         width=143, state='disabled')
        self.open_button.pack(side='left', padx=3)
        self.copy_button = self._button(buttons, 'Копировать QR', self._copy, width=130, state='disabled')
        self.copy_button.pack(side='left', padx=3)
        self.refresh_channels()

    def _source_changed(self, _):
        live = self.source.get() == LIVE
        for widget in (self.dates, self.date_hint):
            if live:
                widget.grid_remove()
            else:
                widget.grid()
        self.refresh_channels()

    def refresh_channels(self):
        source = self.source.get()
        if source == LIVE:
            channels = (channel for channel in self.storage.get_channels()
                        if urlsplit(channel.get('url', '')).scheme in {'http', 'https'}
                        and channel.get('type') != 'browser')
            entries = [(ch['name'], ch) for ch in channels]
        else:
            entries = [(ch.name, ch) for ch in self.archive_controller.catalog[PROVIDERS[source]]]
        query = normalized(self.channel_filter.get())
        self.channels = {}
        for name, channel in sorted(entries, key=lambda pair: pair[0].casefold()):
            if query not in normalized(name):
                continue
            region = getattr(channel, 'group', '')
            base = f'{name} — {region}' if name in self.channels and region else name
            label = base
            variant = 1
            while label in self.channels:
                variant += 1
                label = f'{base} ({variant})'
            self.channels[label] = channel
        values = list(self.channels)
        self.channel_menu.configure(values=values or [''])
        if self.channel.get() not in self.channels:
            self.channel.set(next((name for name in values if normalized(name) == 'россия 24'), '')
                             or next(iter(values), ''))

    def _toggle_region(self, index):
        if index is None:
            self.regions.clear()
        else:
            self.regions.symmetric_difference_update({index})
        for i, button in enumerate(self.zone_buttons):
            self._highlight(button, i in self.regions)
        self._highlight(self.full_button, not self.regions)

    def _highlight(self, button, selected):
        c = self.colors
        button.configure(fg_color=c['accent' if selected else 'bg_tertiary'],
                         hover_color=c['accent_hover' if selected else 'bg_hover'],
                         text_color=c['accent_text' if selected else 'text_primary'])

    def _start(self):
        if self.worker is not None:
            return
        channel = self.channels.get(self.channel.get())
        if channel is None:
            self.status.configure(text='Выбери канал.')
            return
        live = self.source.get() == LIVE
        start = end = None
        if not live:
            try:
                start, end = parse_archive_interval(self.start.get(), self.end.get())
            except ValueError as error:
                self.status.configure(text=str(error))
                return
        regions, target = tuple(sorted(self.regions)), self.target.get().strip()
        self.scanned_channel = channel
        self.scanned_provider = PROVIDERS.get(self.source.get())
        self.results.clear()
        self.rows.clear()
        self.table.delete(*self.table.get_children())
        self._select_result()
        self.gaps = 0
        self.stopped.clear()
        self.progress.set(0)
        self.status.configure(text='Подключение к потоку…')
        self.table.heading('start', text='Обнаружено · МСК' if live else 'Начало · МСК')
        self.table.heading('end', text='До · МСК' if live else 'Конец · МСК')
        self.start_button.configure(state='disabled')
        self.stop_button.configure(state='normal')

        async def scan():
            scanner = QRScanner(regions, target, self.events)
            if live:
                await scanner.scan(channel['url'], Recorder.channel_headers(channel),
                                   progress=lambda moment: self.events.put(
                                       ('status', f'Эфир · {moment:%H:%M:%S} · МСК')))
            else:
                await scanner.archive(channel, start, end)

        async def run():
            task = asyncio.create_task(scan())
            while not task.done():
                await asyncio.wait((task,), timeout=.2)
                if self.stopped.is_set() and not task.done():
                    task.cancel()
                    break
            await task

        def work():
            try:
                asyncio.run(run())
            except asyncio.CancelledError:
                self.events.put(('done', 'Поиск остановлен'))
            except Exception as error:
                self.events.put(('done', str(error) or 'Поиск прерван'))
            else:
                self.events.put(('done', 'Поиск завершён'))

        self.worker = threading.Thread(target=work, daemon=True, name='qr-search')
        self.worker.start()

    def _stop(self):
        self.stopped.set()
        self.stop_button.configure(state='disabled')
        self.status.configure(text='Останавливаю поиск…')

    def _poll(self):
        try:
            for _ in range(250):
                kind, value = self.events.get_nowait()
                if kind == 'match':
                    self._match(value)
                elif kind == 'gap':
                    self.gaps += 1
                    start, end, reason = value
                    row = self.table.insert('', 'end', values=(start.strftime(STAMP), end.strftime(STAMP),
                                                                'Не проверено · ' + reason), tags=('gap',))
                    self.results[row] = reason
                elif kind == 'done':
                    self.worker = None
                    self.start_button.configure(state='normal')
                    self.stop_button.configure(state='disabled')
                    self.status.configure(text=f'{value} · Появлений: {len(self.rows)}'
                                               + (f' · Пропусков: {self.gaps}' if self.gaps else ''))
                elif not self.stopped.is_set():
                    if kind == 'progress':
                        fraction, moment = value
                        self.progress.set(fraction)
                        value = f'{fraction:.0%} · {moment:%d.%m.%Y %H:%M:%S} · МСК'
                    self.status.configure(text=value)
        except Empty:
            pass
        self.poll_id = self.after(150, self._poll)

    def _match(self, match):
        key = (match.text, match.start)
        values = (match.start.strftime(STAMP), match.end.strftime(STAMP), match.text)
        if key in self.rows:
            row = self.rows[key]
            self.table.item(row, values=values)
        else:
            row = self.table.insert('', 'end', values=values)
            self.rows[key] = row
        self.results[row] = match

    def _selected(self):
        rows = self.table.selection()
        return self.results.get(rows[0]) if rows else None

    def _select_result(self, _=None):
        match = self._selected()
        if match is None or isinstance(match, str):
            self.image.configure(image=None, text='Выбери строку для просмотра кадра' if match is None
                                 else 'Интервал не проверен')
            self.detail_text.configure(text=match or '')
            self.copy_button.configure(state='disabled')
            self.open_button.configure(state='disabled')
            return
        with Image.open(BytesIO(match.image)) as image:
            preview = ctk.CTkImage(light_image=image.copy(), size=(300, 169))
        self.image.configure(image=preview, text='')
        self.detail_text.configure(text=match.text[:220])
        self.copy_button.configure(state='normal')
        self.open_button.configure(state='normal' if self.scanned_provider else 'disabled')

    def _copy(self):
        match = self._selected()
        if match is not None and not isinstance(match, str):
            self.clipboard_clear()
            self.clipboard_append(match.text)

    def _show_archive(self):
        match = self._selected()
        if match is None or isinstance(match, str) or not self.scanned_provider:
            return
        self.open_archive(self.scanned_provider, self.scanned_channel, match.start)

    def begin_shutdown(self):
        self.stopped.set()
        self.after_cancel(self.poll_id)

    def shutdown(self):
        if self.worker is not None:
            self.worker.join(timeout=5)
