from gui.inline_messages import messagebox
# gui/schedule_panel.py
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable, Dict, List, Optional
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import customtkinter as ctk

from core.link_resolver import resolve_link
from core.storage import Storage
from utils.config import Config
from utils.icons import get_icon
from utils.logger import logger
from utils.tk_helpers import bind_cyrillic_layout_shortcuts, bind_delete_key
from utils.timecode import format_clock_time, parse_clock_time


class TimeEntry(ctk.CTkEntry):
    """Поле ЧЧ:ММ:СС: двоеточия добавляются при вводе цифр."""

    def __init__(self, parent, **kwargs):
        self.value = tk.StringVar()
        self._format_after_id = None
        super().__init__(parent, textvariable=self.value, **kwargs)
        bind_cyrillic_layout_shortcuts(self)
        self.value.trace_add('write', self._queue_format)

    def _queue_format(self, *_):
        # Tk completes its edit and updates INSERT after notifying the variable trace.
        if self._format_after_id is None:
            self._format_after_id = self.after_idle(self._format_value)

    def _format_value(self):
        raw_value = self.value.get()
        try:
            cursor_position = self.index(tk.INSERT)
        except tk.TclError:
            cursor_position = len(raw_value)
        digits_before_cursor = sum(char.isdigit() for char in raw_value[:cursor_position])
        # Вставленные значения с двоеточиями сохраняем как есть: старый
        # формат ММ:СС для фрагментов (включая 200:44) остаётся доступен.
        segments = raw_value.split(':')
        if len(segments) in (2, 3) and all(part.isdigit() for part in segments) and \
                len(segments[-1]) <= 2 and (len(segments) == 2 or len(segments[1]) <= 2):
            self._format_after_id = None
            return
        digits = ''.join(char for char in raw_value if char.isdigit())[:6]
        if len(digits) <= 2:
            formatted = digits
        elif len(digits) <= 4:
            formatted = f"{digits[:2]}:{digits[2:]}"
        else:
            formatted = f"{digits[:2]}:{digits[2:4]}:{digits[4:]}"
        if formatted != raw_value:
            self.value.set(formatted)
            new_cursor_position = digits_before_cursor + (digits_before_cursor > 2) + (digits_before_cursor > 4)
            self.icursor(min(new_cursor_position, len(formatted)))
        self._format_after_id = None

    def destroy(self):
        if self._format_after_id is not None:
            self.after_cancel(self._format_after_id)
        super().destroy()

    def set_time(self, value: str):
        self.value.set(value)


class SchedulePanel(ctk.CTkFrame):
    """Панель управления расписанием записей"""

    ACTIVE_COLUMN = '#5'

    def __init__(self, parent, on_schedule_changed: Optional[Callable] = None,
                 on_record_now: Optional[Callable] = None,
                 on_clear_recordings: Optional[Callable] = None,
                 on_link_added: Optional[Callable] = None):
        super().__init__(parent, fg_color='transparent')
        self.colors = Config.COLORS
        self.storage = Storage()
        self.on_schedule_changed = on_schedule_changed
        self.news_rows = {}
        self.removable_news_rows = set()
        self.open_news_job = None
        self.delete_news_job = None
        self.on_record_now = on_record_now
        self.on_clear_recordings = on_clear_recordings
        self.on_link_added = on_link_added
        self._channel_names: List[str] = []
        self._link_names: List[str] = []
        self._duration_detect_generation = 0
        self._clearing_form = False
        self.run_status: Dict[int, str] = {}

        self._setup_ui()
        self.channel_var.trace_add('write', self._source_text_changed)
        self._apply_time_defaults()
        self.refresh()

    def _setup_ui(self):
        c = self.colors

        header = ctk.CTkFrame(self, fg_color='transparent')
        header.pack(fill='x', padx=12, pady=(4, 4))
        ctk.CTkLabel(header, text='РАСПИСАНИЕ', font=ctk.CTkFont(size=12, weight='bold'),
                     text_color=c['text_secondary']).pack(side='left')
        self.form_toggle = ctk.CTkButton(header, text='Новая запись', width=112, height=28,
                                         command=self._toggle_form)
        self.form_toggle.pack(side='right')
        self.delete_selected = ctk.CTkButton(header, text='Удалить', width=82, height=28,
                                            fg_color=c['bg_tertiary'], state='disabled',
                                            command=self._delete_from_form)
        self.delete_selected.pack(side='right', padx=(0, 6))

        form_frame = self.form_frame = ctk.CTkFrame(
            self, fg_color=c['bg_tertiary'], corner_radius=Config.RADIUS_SM)

        # Источник: канал из списка IPTV или своя ссылка
        source_frame = ctk.CTkFrame(form_frame, fg_color='transparent')
        source_frame.pack(fill='x', padx=12, pady=(4, 0))
        ctk.CTkLabel(source_frame, text="Источник:", text_color=c['text_secondary'], width=50, anchor='w').pack(side='left')

        self.source_type_var = tk.StringVar(value='channel')
        self.source_segmented = ctk.CTkSegmentedButton(
            source_frame, values=['Канал', 'Ссылка'],
            command=self._on_source_type_changed,
            fg_color=c['bg_secondary'], selected_color=c['accent'], selected_hover_color=c['accent_hover'],
            unselected_color=c['bg_secondary'], unselected_hover_color=c['bg_hover'],
            text_color=c['text_primary'], text_color_disabled=c['text_muted'], height=28)
        self.source_segmented.set('Канал')
        self.source_segmented.pack(side='left', padx=6, fill='x', expand=True)

        # Канал / ссылка
        channel_frame = ctk.CTkFrame(form_frame, fg_color='transparent')
        channel_frame.pack(fill='x', padx=12, pady=4)
        self.channel_label = ctk.CTkLabel(channel_frame, text="Канал:", text_color=c['text_secondary'], width=50, anchor='w')
        self.channel_label.pack(side='left')

        self.channel_var = tk.StringVar(value='')
        self.channel_combo = ctk.CTkOptionMenu(channel_frame, values=[''], variable=self.channel_var,
                                                height=30, corner_radius=Config.RADIUS_SM,
                                                fg_color=c['bg_secondary'], button_color=c['bg_secondary'],
                                                button_hover_color=c['bg_hover'], text_color=c['text_primary'],
                                                command=lambda _v: self._on_source_changed())
        self.channel_combo.pack(side='left', padx=6, fill='x', expand=True)
        self.channel_combo.bind('<MouseWheel>', self._scroll_channel_selection)
        self.channel_combo.bind('<Button-4>', lambda event: self._scroll_channel_selection(event, -1))
        self.channel_combo.bind('<Button-5>', lambda event: self._scroll_channel_selection(event, 1))

        self.link_combo = ctk.CTkComboBox(
            channel_frame, values=[], variable=self.channel_var, height=30,
            corner_radius=Config.RADIUS_SM, fg_color=c['bg_secondary'],
            border_color=c['border'], button_color=c['bg_tertiary'],
            text_color=c['text_primary'], command=lambda _: self._on_source_changed())
        bind_cyrillic_layout_shortcuts(self.link_combo)
        self.link_combo.bind('<Return>', lambda _: self._on_source_changed())

        # Время
        time_frame = ctk.CTkFrame(form_frame, fg_color='transparent')
        time_frame.pack(fill='x', padx=12, pady=4)

        ctk.CTkLabel(time_frame, text="С:", text_color=c['text_secondary']).pack(side='left')
        self.start_time = TimeEntry(time_frame, width=96, height=30, corner_radius=Config.RADIUS_SM,
                                     fg_color=c['bg_secondary'], border_color=c['border'],
                                     text_color=c['text_primary'])
        self.start_time.pack(side='left', padx=6)

        ctk.CTkLabel(time_frame, text="До:", text_color=c['text_secondary']).pack(side='left', padx=(10, 0))
        self.end_time = TimeEntry(time_frame, width=96, height=30, corner_radius=Config.RADIUS_SM,
                                   fg_color=c['bg_secondary'], border_color=c['border'],
                                   text_color=c['text_primary'])
        self.end_time.pack(side='left', padx=6)

        self.date_label = ctk.CTkLabel(time_frame, text="", font=ctk.CTkFont(size=10), text_color=c['text_muted'])
        self.date_label.pack(side='left', padx=(12, 0))

        # Для ссылки/браузера — статус автоопределения хронометража
        # (скрыт для канала, там это не нужно).
        self.duration_hint = ctk.CTkLabel(form_frame, text="", font=ctk.CTkFont(size=10),
                                           text_color=c['text_muted'], anchor='w', justify='left')
        self.duration_hint.pack(fill='x', padx=12, pady=(0, 2))

        # Дни недели — только для каналов (у ссылки/браузера нет еженедельного
        # эфира, это разовая запись по хронометражу; скрывается в _on_source_type_changed)
        self.days_frame = ctk.CTkFrame(form_frame, fg_color='transparent')
        self.days_frame.pack(fill='x', padx=12, pady=6)
        ctk.CTkLabel(self.days_frame, text="Дни:", text_color=c['text_secondary'], width=50, anchor='w').pack(side='left')

        self.day_vars = {}
        day_names = [('Пн', 0), ('Вт', 1), ('Ср', 2), ('Чт', 3), ('Пт', 4), ('Сб', 5), ('Вс', 6)]
        for name, idx in day_names:
            var = tk.BooleanVar()
            self.day_vars[idx] = var
            ctk.CTkCheckBox(self.days_frame, text=name, variable=var, width=20, checkbox_width=18, checkbox_height=18,
                             font=ctk.CTkFont(size=11), fg_color=c['accent'], hover_color=c['accent_hover'],
                             text_color=c['text_primary'], border_color=c['border']).pack(side='left', padx=3)

        # Кнопки формы
        btn_frame = ctk.CTkFrame(form_frame, fg_color='transparent')
        btn_frame.pack(fill='x', padx=12, pady=(6, 12))

        self.btn_add = ctk.CTkButton(btn_frame, width=88, text="Добавить", image=get_icon('plus', c['accent_text'], 12),
                                      compound='left', height=30, corner_radius=Config.RADIUS_SM,
                                      fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text'],
                                      command=self._add_schedule)
        self.btn_add.pack(side='left', padx=(0, 4))

        self.btn_update = ctk.CTkButton(btn_frame, width=88, text="Обновить", image=get_icon('refresh', c['text_primary'], 12),
                                         compound='left', height=30, corner_radius=Config.RADIUS_SM,
                                         fg_color=c['bg_secondary'], hover_color=c['bg_hover'],
                                         text_color=c['text_primary'], state='disabled',
                                         command=self._update_schedule)


        self.btn_delete_form = ctk.CTkButton(btn_frame, width=88, text="Удалить", image=get_icon('trash', c['text_primary'], 12),
                                              compound='left', height=30, corner_radius=Config.RADIUS_SM,
                                              fg_color=c['bg_secondary'], hover_color=c['bg_hover'],
                                              text_color=c['text_primary'], state='disabled',
                                              command=self._delete_from_form)


        # Записать выбранную строку прямо сейчас, не дожидаясь её времени в
        # расписании.
        self.btn_record_now = ctk.CTkButton(btn_frame, width=88, text="Сейчас", image=get_icon('record', c['red'], 12),
                                             compound='left', height=30, corner_radius=Config.RADIUS_SM,
                                             fg_color=c['bg_secondary'], hover_color=c['bg_hover'],
                                             text_color=c['text_primary'], state='disabled',
                                             command=self._record_selected_now)
        self.btn_record_now.pack(side='left', padx=4)

        self.btn_clear_form = ctk.CTkButton(btn_frame, width=88, text="Очистить", height=30, corner_radius=Config.RADIUS_SM,
                                             fg_color='transparent', hover_color=c['bg_hover'],
                                             text_color=c['text_secondary'], command=self._clear_lists)
        self.btn_clear_form.pack(side='right')

        # Таблица расписания
        table_frame = ctk.CTkFrame(self, fg_color='transparent')
        table_frame.pack(fill='both', expand=True, padx=10, pady=(0, 8))

        columns = ('channel', 'source', 'time', 'days', 'active', 'status')
        self.table_frame = table_frame
        self.tree = ttk.Treeview(table_frame, columns=columns, show='headings', height=3, selectmode='browse')

        self.tree.heading('channel', text='Канал / ссылка')
        self.tree.heading('source', text='Тип')
        self.tree.heading('time', text='Время')
        self.tree.heading('days', text='Дни')
        self.tree.heading('active', text='Активно')
        self.tree.heading('status', text='Статус')

        self.tree.column('channel', width=140)
        self.tree.column('source', width=70, anchor='center')
        self.tree.column('time', width=180)
        self.tree.column('days', width=90)
        self.tree.column('active', width=70, anchor='center')
        self.tree.column('status', width=100, anchor='center')

        scrollbar = ttk.Scrollbar(table_frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')

        self.tree.bind('<<TreeviewSelect>>', self._on_tree_select)
        self.tree.bind('<Button-1>', self._on_tree_click, add='+')
        self.tree.bind('<Double-1>', self._open_news_row, add='+')
        bind_delete_key(self.tree, self._delete_from_form)

    def _toggle_form(self):
        if self.form_frame.winfo_manager():
            self._hide_form()
        else:
            if self.tree.selection():
                self._clear_form()
            if not self.start_time.get() or not self.end_time.get():
                self._apply_time_defaults()
            self._show_form()

    def _show_form(self):
        self.form_frame.pack(fill='x', padx=10, pady=(0, 6), before=self.table_frame)
        self.form_toggle.configure(text='Свернуть')

    def _hide_form(self):
        self.form_frame.pack_forget()
        self.form_toggle.configure(text='Новая запись')

    LABEL_TO_TYPE = {'Канал': 'channel', 'Ссылка': 'link'}
    TYPE_TO_LABEL = {'channel': 'Канал', 'link': 'Ссылка'}

    def _names_for(self, source_type: str) -> List[str]:
        if source_type == 'link':
            return self._link_names
        return self._channel_names

    def _on_source_type_changed(self, label: str):
        source_type = self.LABEL_TO_TYPE.get(label, 'channel')
        self.source_type_var.set(source_type)
        self.channel_label.configure(text="Канал:" if source_type == 'channel' else "Ссылка:")
        self._refresh_source_dropdown()
        self._apply_time_defaults()
        self._maybe_detect_link_duration()
        self._update_record_now_button()

    def _on_source_changed(self):
        self._maybe_detect_link_duration()
        self._update_record_now_button()

    def _source_text_changed(self, *_):
        self._duration_detect_generation += 1
        self.duration_hint.configure(text='')
        self._update_record_now_button()

    @staticmethod
    def _is_link_url(value):
        try:
            url = urlsplit(value)
            return url.scheme in ('http', 'https') and bool(url.hostname) and not any(
                char.isspace() for char in value)
        except ValueError:
            return False

    def _update_record_now_button(self):
        name = self.channel_var.get().strip()
        source_type = self.source_type_var.get()
        available = name in self._names_for(source_type) or (
            source_type == 'link' and self._is_link_url(name))
        self.btn_record_now.configure(state='normal' if self.on_record_now and available else 'disabled')

    def _refresh_source_dropdown(self):
        source_type = self.source_type_var.get()
        names = self._names_for(source_type)
        current = self.channel_var.get().strip()
        if source_type == 'link':
            self.channel_combo.pack_forget()
            self.link_combo.configure(values=names)
            self.link_combo.pack(side='left', padx=6, fill='x', expand=True)
            if current and current not in names and not self._is_link_url(current):
                self.channel_var.set('')
        else:
            self.link_combo.pack_forget()
            self.channel_combo.pack(side='left', padx=6, fill='x', expand=True)
            self.channel_combo.configure(values=names or [''])
            if current not in names:
                self.channel_var.set(names[0] if names else '')

    def refresh(self):
        """Обновляет таблицу и списки источников"""
        self._channel_names = [ch['name'] for ch in self.storage.get_channels()]
        self._link_names = [l['name'] for l in self.storage.get_links()]
        self._refresh_source_dropdown()
        self._update_record_now_button()

        for item in self.tree.get_children():
            self.tree.delete(item)

        schedule = self.storage.get_schedule()
        day_names_short = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']

        for i, item in enumerate(schedule):
            raw_days = item.get('days', [])
            safe_days = []
            for d in raw_days:
                try:
                    val = int(d)
                    if 0 <= val < 7:
                        safe_days.append(val)
                except (ValueError, TypeError):
                    continue

            days_str = ', '.join([day_names_short[d] for d in safe_days])
            if item.get('recording_date'):
                days_str = datetime.strptime(item['recording_date'], '%Y-%m-%d').strftime('%d.%m.%Y')
            active_str = "✓" if item.get('enabled', True) else "—"
            source_str = self.TYPE_TO_LABEL.get(item.get('source_type', 'channel'), 'Канал')

            self.tree.insert('', 'end', iid=i, values=(
                item.get('channel_name', ''),
                source_str,
                f"{item.get('start_time', '')} — {item.get('end_time', '')}",
                days_str,
                active_str,
                self._format_status(self.run_status.get(i))
            ))

        self._render_news_rows()

    def set_news_jobs(self, jobs):
        from core.tv_news import CHANNEL_NAMES, times
        rows = {}
        removable = set()
        for job in jobs:
            scheduled = job['state'] in {'planned', 'waiting'}
            needs_attention = job['state'] in {'Ошибка', 'Частично'} and job.get('destination') in {'live', 'schedule'}
            live_status = {'checking': 'Проверка начала…', 'starting': 'Подключение…',
                           'recording': 'Запись'}.get(job['state'])
            if not (scheduled or live_status or needs_attention):
                continue
            start, end = times(job)
            label = f"{CHANNEL_NAMES[job['channel']]} · {job['title'] or 'Теленовости'}"
            stop = end.strftime('%H:%M') if end else '—'
            if end and end.date() != start.date():
                stop = end.strftime('%d.%m %H:%M')
            row = 'news:'+job['id']
            if scheduled or needs_attention or job['state'] == 'checking':
                removable.add(row)
            rows[row] = (label, 'Новости', f'{start:%H:%M} — {stop} МСК',
                                      start.strftime('%d.%m.%Y'), '✓' if scheduled or live_status else '—',
                                      job.get('error') or live_status or 'Ожидает запуска')
        if rows != self.news_rows:
            for row in self.news_rows.keys()-rows.keys():
                if self.tree.exists(row):
                    self.tree.delete(row)
            self.news_rows = rows
            self._render_news_rows()
        self.removable_news_rows = removable
        self._update_delete_button()

    def _render_news_rows(self):
        for row, values in self.news_rows.items():
            if self.tree.exists(row):
                self.tree.item(row, values=values)
            else:
                self.tree.insert('', 'end', iid=row, values=values)

    def _open_news_row(self, event):
        row = self.tree.identify_row(event.y)
        if row.startswith('news:') and self.open_news_job:
            self.open_news_job(row.split(':', 1)[1])
            return 'break'

    @staticmethod
    def _format_status(status: Optional[str]) -> str:
        return {
            'checking': '… проверка',
            'recording': '● запущено',
            'completed': '✓ готово',
            'partial': '⚠ частично',
            'ended_early': '⚠ раньше',
            'processing_error': '✕ обработка',
            'failed': '✕ ошибка',
        }.get(status, '—')

    def update_run_status(self, index: int, status: str):
        """Вызывается планировщиком (в т.ч. из фонового потока APScheduler)
        при смене статуса конкретной строки: 'checking' / 'recording' /
        'completed' / 'failed'. Обновляет только одну ячейку, не всю таблицу."""
        self.after(0, lambda: self._apply_run_status(index, status))

    def _apply_run_status(self, index: int, status: str):
        self.run_status[index] = status
        item_id = str(index)
        if self.tree.exists(item_id):
            values = list(self.tree.item(item_id, 'values'))
            if len(values) >= 6:
                values[5] = self._format_status(status)
                self.tree.item(item_id, values=values)

    def _reindex_run_status_after_delete(self, deleted_index: int):
        """Сдвигает сохранённые статусы после удаления строки по индексу."""
        shifted: Dict[int, str] = {}
        for idx, status in self.run_status.items():
            if idx < deleted_index:
                shifted[idx] = status
            elif idx > deleted_index:
                shifted[idx - 1] = status
        self.run_status = shifted

    def _apply_time_defaults(self):
        """Каналу — текущее время и день недели (это эфир, идёт сейчас).
        Ссылке/браузеру — нет: это не эфир по расписанию, а разовая запись
        с чётким хронометражем, привязывать её к времени на компьютере
        только сбивает с толку. Время начала — 00:00:00, конец пользователь
        вводит сам исходя из длительности записи. День недели скрыт —
        internally берётся сегодняшний, раз запись разовая."""
        now = datetime.now()
        day_names = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']

        if self.source_type_var.get() == 'channel':
            self.days_frame.pack(fill='x', padx=12, pady=6)
            self.start_time.set_time(now.strftime("%H:%M:%S"))
            self.end_time.set_time((now + timedelta(minutes=30)).strftime("%H:%M:%S"))
            self.date_label.configure(text=f"Сегодня: {day_names[now.weekday()]}, {now:%d.%m.%Y}")
            today_idx = now.weekday()
            for idx, var in self.day_vars.items():
                var.set(idx == today_idx)
        else:
            self.days_frame.pack_forget()
            self.start_time.set_time("00:00:00")
            self.end_time.set_time("")
            self.date_label.configure(text=f"Сегодня: {day_names[now.weekday()]}, {now:%d.%m.%Y}")
            for var in self.day_vars.values():
                var.set(False)

    def _show_today(self):
        now = datetime.now()
        day_names = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']
        self.date_label.configure(text=f"Сегодня: {day_names[now.weekday()]}, {now:%d.%m.%Y}")

    def _scroll_channel_selection(self, event, direction=None):
        """Меняет канал/ссылку колёсиком мыши или жестом двумя пальцами."""
        names = self._names_for(self.source_type_var.get())
        if not names:
            return 'break'
        if direction is None:
            direction = -1 if event.delta > 0 else 1
        current = self.channel_var.get()
        try:
            idx = names.index(current)
        except ValueError:
            idx = 0 if direction > 0 else len(names) - 1
        else:
            idx = max(0, min(len(names) - 1, idx + direction))
        self.channel_var.set(names[idx])
        self._maybe_detect_link_duration()
        self._update_record_now_button()
        return 'break'

    def _maybe_detect_link_duration(self):
        """Выбрана ссылка (не браузер, там нет резолвящегося потока) —
        подтягиваем её фактическую длительность через link_resolver и сами
        подставляем время окончания, вместо того чтобы пользователь гадал."""
        if self.source_type_var.get() != 'link':
            self.duration_hint.configure(text="")
            return
        name = self.channel_var.get()
        if not name:
            self.duration_hint.configure(text="")
            return
        link = next((l for l in self.storage.get_links() if l.get('name') == name), None)
        url = link.get('url') if link else name.strip()
        if not url or not self._is_link_url(url):
            self.duration_hint.configure(text='')
            return

        self._duration_detect_generation += 1
        my_generation = self._duration_detect_generation
        self.duration_hint.configure(text="Определяем длительность…")

        def worker():
            info = resolve_link(url)

            def apply():
                # Пока резолвили — выбор в форме мог уже поменяться.
                if my_generation != self._duration_detect_generation:
                    return
                if not info.ok:
                    self.duration_hint.configure(text=f"Не удалось определить длительность: {info.error}")
                    return
                try:
                    start_dt = datetime.strptime(
                        format_clock_time(self.start_time.get().strip()), '%H:%M:%S')
                except (ValueError, TypeError):
                    start_dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                if info.duration:
                    end_dt = start_dt + timedelta(seconds=info.duration)
                    minutes = int(info.duration // 60)
                    self.duration_hint.configure(text=f"Определено: длительность ~{minutes} мин")
                else:
                    end_dt = start_dt + timedelta(minutes=60)
                    self.duration_hint.configure(
                        text="Прямой эфир (длительность неизвестна — окно +60 мин, поправьте при необходимости)")
                self.end_time.set_time(end_dt.strftime('%H:%M:%S'))

            self.after(0, apply)

        threading.Thread(target=worker, daemon=True).start()

    def _days_for_save(self) -> List[int]:
        """Для канала — что отмечено галочками. Для ссылки/браузера дни
        скрыты (разовая запись, не еженедельный эфир) — подставляем
        сегодняшний, как и в диалогах добавления ссылки."""
        if self.source_type_var.get() != 'channel':
            return [datetime.now().weekday()]
        return [idx for idx, var in self.day_vars.items() if var.get()]

    def _add_schedule(self):
        channel_name = self.channel_var.get()
        start = self.start_time.get().strip()
        end = self.end_time.get().strip()

        if not self._valid_form(channel_name, start, end):
            return
        start, end = format_clock_time(start), format_clock_time(end)

        days = self._days_for_save()
        if not days:
            messagebox.showwarning("Внимание", "Выберите хотя бы один день")
            return

        source = self._selected_source()
        if source is None:
            return
        channel_name = source['name']
        item = {
            'channel_name': channel_name,
            'source_id': source.get('id'),
            'source_type': self.source_type_var.get(),
            'start_time': start,
            'end_time': end,
            'days': days,
            'enabled': True
        }

        self.storage.add_schedule_item(item)
        self.refresh()
        self._clear_form()
        self._hide_form()

        if self.on_schedule_changed:
            self.on_schedule_changed()

        logger.info(f"Расписание добавлено: {channel_name} {start}-{end}")

    def _update_schedule(self):
        selected = self.tree.selection()
        if not selected:
            return

        if selected[0].startswith('news:'):
            self._clear_form_buttons()
            return

        index = int(selected[0])
        channel_name = self.channel_var.get()
        start = self.start_time.get().strip()
        end = self.end_time.get().strip()

        if not self._valid_form(channel_name, start, end):
            return
        start, end = format_clock_time(start), format_clock_time(end)

        days = self._days_for_save()

        source = self._selected_source()
        if source is None:
            return
        channel_name = source['name']
        item = {
            'channel_name': channel_name,
            'source_id': source.get('id'),
            'source_type': self.source_type_var.get(),
            'start_time': start,
            'end_time': end,
            'days': days,
            'enabled': True
        }

        self.run_status.pop(index, None)
        existing = self.storage.get_schedule()[index]
        if existing.get('recording_date'):
            item['recording_date'] = existing['recording_date']
        self.storage.update_schedule_item(index, item)
        self.refresh()
        self._clear_form()
        self._hide_form()

        if self.on_schedule_changed:
            self.on_schedule_changed()

        logger.info(f"Расписание обновлено: индекс {index}")

    def _can_delete_row(self, row):
        return not row.startswith('news:') or (self.delete_news_job and row in self.removable_news_rows)

    def _update_delete_button(self):
        selected = self.tree.selection()
        allowed = selected and self._can_delete_row(selected[0])
        self.delete_selected.configure(state='normal' if allowed else 'disabled')

    def _delete_from_form(self):
        selected = self.tree.selection()
        if not selected or not self._can_delete_row(selected[0]):
            return
        row = selected[0]
        if not messagebox.askyesno('Удалить задание',
                                   f'Удалить «{self.tree.set(row, "channel")}» из расписания?',
                                   parent=self.winfo_toplevel()):
            return
        if row.startswith('news:'):
            self.delete_news_job(row.split(':', 1)[1])
            return

        index = int(row)
        self.storage.delete_schedule_item(index)
        self._reindex_run_status_after_delete(index)
        self.refresh()
        self._clear_form()

        if self.on_schedule_changed:
            self.on_schedule_changed()

        logger.info(f"Расписание удалено: индекс {index}")

    def _on_tree_click(self, event):
        """Клик по колонке 'Активно' переключает запись без входа в режим редактирования."""
        region = self.tree.identify('region', event.x, event.y)
        if region != 'cell':
            return
        col = self.tree.identify_column(event.x)
        row = self.tree.identify_row(event.y)
        if row.startswith('news:'):
            return
        if col == self.ACTIVE_COLUMN and row:
            index = int(row)
            self.storage.toggle_schedule_item(index)
            self.refresh()
            if self.on_schedule_changed:
                self.on_schedule_changed()
            logger.info(f"Расписание переключено: индекс {index}")
            return 'break'

    def _on_tree_select(self, event):
        self._update_delete_button()
        if self._clearing_form:
            return
        selected = self.tree.selection()
        if not selected:
            self._clear_form_buttons()
            return

        if selected[0].startswith('news:'):
            self._clear_form_buttons()
            return

        index = int(selected[0])
        schedule = self.storage.get_schedule()
        if index >= len(schedule):
            return

        item = schedule[index]

        source_type = item.get('source_type', 'channel')
        self.source_segmented.set(self.TYPE_TO_LABEL.get(source_type, 'Канал'))
        self.source_type_var.set(source_type)
        self.channel_label.configure(text="Канал:" if source_type == 'channel' else "Ссылка:")
        self._refresh_source_dropdown()
        if source_type == 'channel':
            self.days_frame.pack(fill='x', padx=12, pady=6)
        else:
            self.days_frame.pack_forget()

        self.channel_var.set(item.get('channel_name', ''))
        self.start_time.set_time(format_clock_time(item.get('start_time', '')) or '')
        self.end_time.set_time(format_clock_time(item.get('end_time', '')) or '')
        self._show_today()

        for idx, var in self.day_vars.items():
            try:
                val = int(idx) if isinstance(idx, str) else idx
                var.set(val in [int(d) for d in item.get('days', [])])
            except (ValueError, TypeError):
                var.set(False)

        self._show_form()
        self.btn_add.pack_forget()
        self.btn_update.configure(state='normal')
        self.btn_delete_form.configure(state='normal')
        self.btn_update.pack(side='left', padx=(0, 4), before=self.btn_record_now)
        self.btn_delete_form.pack(side='left', padx=4, before=self.btn_record_now)
        self._update_record_now_button()

    @staticmethod
    def _is_valid_time(value: str) -> bool:
        return parse_clock_time(value) is not None

    def _valid_form(self, channel_name: str, start: str, end: str) -> bool:
        if not channel_name or not start or not end:
            messagebox.showwarning("Внимание", "Заполните все поля")
            return False
        if not self._is_valid_time(start) or not self._is_valid_time(end):
            messagebox.showwarning("Внимание", "Введите время в формате ЧЧ:ММ:СС, например 09:30:15")
            return False
        if parse_clock_time(start) == parse_clock_time(end):
            messagebox.showwarning(
                "Внимание",
                "Измените время окончания: одинаковое время означало бы запись на 24 часа."
            )
            return False
        return True

    def _clear_form(self):
        """Действительно очищает форму и снимает режим редактирования."""
        # Treeview отправляет <<TreeviewSelect>> асинхронно. Без защиты уже
        # поставленное в очередь событие могло сразу снова заполнить форму
        # только что снятой строкой — визуально кнопка ничего не делала.
        self._clearing_form = True
        self._duration_detect_generation += 1
        selected = self.tree.selection()
        if selected:
            self.tree.selection_remove(*selected)
        self.channel_var.set('')
        self.start_time.set_time('')
        self.end_time.set_time('')
        for var in self.day_vars.values():
            var.set(False)
        self.duration_hint.configure(text='')
        self._show_today()
        self._clear_form_buttons()
        self.after_idle(self._finish_clear_form)

    def _finish_clear_form(self):
        self._clearing_form = False

    def _clear_lists(self):
        """Очищает расписание и завершённые строки, сохраняя поля формы."""
        has_schedule = bool(self.storage.get_schedule())
        if not has_schedule and not self.on_clear_recordings:
            return
        if not messagebox.askyesno(
                "Очистить списки",
                "Очистить расписание и список завершённых записей?\n"
                "Активные записи и сохранённые видеофайлы останутся.",
                parent=self.winfo_toplevel()):
            return

        if has_schedule:
            self.storage.delete_all_schedule_items()
            self.run_status.clear()
            self.refresh()
        if self.on_clear_recordings:
            self.on_clear_recordings()
        self._clear_form_buttons()
        if self.on_schedule_changed:
            self.on_schedule_changed()

    def _clear_form_buttons(self):
        self.btn_update.pack_forget()
        self.btn_delete_form.pack_forget()
        self.btn_add.pack(side='left', padx=(0, 4), before=self.btn_record_now)
        self._update_record_now_button()

    def preselect_source(self, source_type: str, name: str):
        """Клик по каналу/ссылке слева (gui/app_window.py:_on_source_select) —
        синхронизирует форму планировщика так, чтобы оставалось только ввести
        время: раньше приходилось ЕЩЁ РАЗ выбирать тот же канал вручную в
        выпадающем списке справа, хотя он уже выбран в списке слева.

        Если в расписании была выделена строка (режим редактирования) — снимаем
        выделение, иначе форма осталась бы в режиме "Обновить" существующей
        записи, а не создания новой под этот клик."""
        names = self._names_for(source_type)
        if name not in names:
            return  # список планировщика ещё не обновился под свежие данные — не портим форму

        if self.tree.selection():
            self.tree.selection_remove(*self.tree.selection())

        self.source_segmented.set(self.TYPE_TO_LABEL.get(source_type, 'Канал'))
        self.source_type_var.set(source_type)
        self.channel_label.configure(text="Канал:" if source_type == 'channel' else "Ссылка:")
        self._refresh_source_dropdown()
        self.channel_var.set(name)

        self._clear_form_buttons()
        self._apply_time_defaults()
        self._maybe_detect_link_duration()

    def _record_selected_now(self):
        """Записывает источник, показанный в верхней форме, без выбора строки."""
        if not self.on_record_now:
            return
        source_type = self.source_type_var.get()
        target = self._selected_source()
        if target:
            self.on_record_now(source_type, target['name'], target)

    def _selected_source(self):
        source_type = self.source_type_var.get()
        name = self.channel_var.get().strip()
        sources = self.storage.get_links() if source_type == 'link' else self.storage.get_channels()
        source = next((item for item in sources if item.get('name') == name), None)
        if source:
            return source
        if source_type == 'link' and self._is_link_url(name):
            source = next((item for item in sources if item.get('url') == name), None)
            if source:
                return source
            source = self.storage.save_link({'name': name, 'url': name, 'type': 'auto'})
            self._link_names.append(source['name'])
            self.link_combo.configure(values=self._link_names)
            if self.on_link_added:
                self.on_link_added()
            return source
        message = ('Вставьте URL, начинающийся с https:// или http://, либо выберите сохранённую ссылку.'
                   if source_type == 'link' else 'Выберите канал из списка.')
        messagebox.showwarning('Внимание', message)
        return None
