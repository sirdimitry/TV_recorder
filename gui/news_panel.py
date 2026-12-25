"""News guide and persistent recording requests."""
import re
import tkinter as tk
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import customtkinter as ctk

from core.news_recordings import LIVE_STATES, NewsRecordings, mode_for
from core.tv_news import CHANNELS, CHANNEL_NAMES, MSK, channel_names, jobs_at, local_time, make_job, times
from core.archive_catalog import channel_identity, normalized
from core.tv_archive import ArchiveRequest, MAX_ARCHIVE_SECONDS
from utils.config import Config
from utils.tk_helpers import bind_cyrillic_layout_shortcuts

ALL = 'Все каналы'
DAY = '%d.%m.%Y'
STAMP = DAY + ' %H:%M'
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля',
          'августа', 'сентября', 'октября', 'ноября', 'декабря')
CUTOFF = re.compile(r'(?<![а-я])с\s+([01]?\d|2[0-3])(?::([0-5]\d)|\s+(?:утра|дня|вечера|ночи))?(?=$|\s|[,.;])', re.I)


class NewsPanel(ctk.CTkFrame):
    def __init__(self, parent, scheduler, archive, on_archive, on_schedule=None, on_downloads=None):
        super().__init__(parent, fg_color='transparent')
        self.engine = NewsRecordings(scheduler, archive, on_archive)
        self.colors = c = Config.COLORS
        self.day = datetime.now(MSK).date()
        self.last_refresh = None
        self.active = False
        self.grid_canvas = None
        self.grid_day = None
        self.selected_minute = None
        self.playhead_dragging = False
        self.last_grid_minute = None
        self.on_schedule = on_schedule
        self.on_downloads = on_downloads
        bar = ctk.CTkFrame(self, fg_color=c['bg_secondary'])
        bar.pack(fill='x', pady=(0, 6))
        self.day_input = self.entry(bar, 112)
        self.day_input.insert(0, self.day.strftime(DAY))
        self.button(bar, '‹', lambda: self.change_day(-1), 32).pack(side='left', padx=4)
        self.day_input.pack(side='left', padx=4)
        self.day_input.bind('<Return>', lambda _: self.change_day())
        self.button(bar, '›', lambda: self.change_day(1), 32).pack(side='left', padx=4)
        self.channel = tk.StringVar(value=ALL)
        ctk.CTkOptionMenu(bar, values=[ALL, *CHANNEL_NAMES.values()], variable=self.channel,
                         command=lambda _: self.draw(), width=125).pack(side='left', padx=4)
        self.query = self.entry(bar, 195, 'С 10:00 или МИР 10:00, 13:00')
        self.query.pack(side='left', padx=4, fill='x', expand=True)
        self.query.bind('<Return>', lambda _: self.request())
        self.button(bar, 'Найти', self.request, 66).pack(side='left', padx=4)
        self.button(bar, 'Обновить', self.refresh, 82).pack(side='left', padx=4)
        self.guide_status = ctk.CTkLabel(self, text='', anchor='w', text_color=c['text_secondary'])
        self.guide_status.pack(fill='x')
        self.message = ctk.CTkLabel(self, text='', anchor='w', justify='left', wraplength=850)
        self.message.pack(fill='x')
        self.follow_now = self.button(bar, 'Сейчас', self.follow_live, 72)
        self.follow_now.pack(side='left', padx=4)
        self.body = ctk.CTkFrame(self, fg_color=c['bg_primary'])
        self.body.pack(fill='both', expand=True)
        self.poll_id = self.after(500, self.poll)

    def button(self, parent, label, action, width=100):
        return ctk.CTkButton(parent, text=label, command=action, width=width,
                             fg_color=self.colors['bg_tertiary'], hover_color=self.colors['bg_hover'])

    def entry(self, parent, width, placeholder=None):
        field = ctk.CTkEntry(parent, width=width, placeholder_text=placeholder,
                             fg_color=self.colors['bg_primary'], border_color=self.colors['border'])
        bind_cyrillic_layout_shortcuts(field)
        return field

    def activate(self):
        self.active = True
        if not self.last_refresh:
            self.refresh()
        self.draw()

    def refresh(self):
        self.last_refresh = datetime.now(MSK)
        self.engine.refresh()
        self.update_status()

    def close(self):
        self.engine.closed = True
        self.after_cancel(self.poll_id)

    def poll(self):
        try:
            changed = self.engine.tick()
            if self.last_refresh and datetime.now(MSK)-self.last_refresh >= timedelta(minutes=15):
                self.refresh()
            if self.on_schedule:
                self.on_schedule(self.engine.data.jobs)
            if self.on_downloads:
                self.on_downloads(self.engine)
            if self.active:
                if changed:
                    self.draw()
                elif self.grid_canvas:
                    self.update_playhead()
        finally:
            self.poll_id = self.after(750, self.poll)

    def update_status(self):
        data = self.engine.data
        def stamp(value):
            return datetime.fromisoformat(value).strftime(STAMP) if value else '—'
        text = f'EPG.ONE · файл {stamp(data.modified)} · загружено {stamp(data.loaded)} · МСК'
        if self.engine.refreshing:
            text += ' · Обновляется…'
        elif data.error:
            text += ' · ' + ('Показана последняя сетка.' if data.loaded else 'Сетки пока нет.')
            text += ' '+data.error[:150]
        self.guide_status.configure(text=text)

    def change_day(self, delta=0):
        previous = self.day
        try:
            self.day = datetime.strptime(self.day_input.get(), DAY).date() + timedelta(days=delta)
        except ValueError:
            self.message.configure(text='Укажите дату в формате ДД.ММ.ГГГГ.')
            return False
        if previous != self.day:
            self.selected_minute = None
        self.day_input.delete(0, 'end')
        self.day_input.insert(0, self.day.strftime(DAY))
        self.draw()
        return True

    def selected_keys(self):
        selected = self.channel.get()
        return [key for key, name, _ in CHANNELS if selected in (ALL, name)]

    def day_rows(self, key):
        return [row for row in self.engine.data.guide.get(key, ()) if row[0].date() == self.day]

    def draw(self):
        self.update_status()
        scroll = None
        if self.grid_canvas is not None and self.grid_day == self.day:
            scroll = self.grid_canvas.xview()[0], self.grid_canvas.yview()[0]
        self.grid_canvas = None
        for child in self.body.winfo_children():
            child.destroy()
        self.draw_grid(scroll)

    def draw_grid(self, scroll=None):
        c = self.colors
        axis, width, header_height, rate = 58, 155, 44, 2.8
        keys = self.selected_keys()
        whole, height = width * len(keys), 1440 * rate
        self.body.grid_columnconfigure(1, weight=1)
        self.body.grid_rowconfigure(1, weight=1)
        canvas = tk.Canvas(self.body, bg=c['bg_primary'], highlightthickness=0, width=1, height=1)
        header = tk.Canvas(self.body, bg=c['bg_secondary'], highlightthickness=0, width=1, height=header_height)
        clock = tk.Canvas(self.body, bg=c['bg_secondary'], highlightthickness=0, width=axis, height=1)
        corner = tk.Canvas(self.body, bg=c['bg_secondary'], highlightthickness=0, width=axis, height=header_height)
        corner.create_text(axis / 2, header_height / 2, text='МСК', fill=c['text_secondary'])
        xbar = ctk.CTkScrollbar(self.body, orientation='horizontal', command=canvas.xview)
        ybar = ctk.CTkScrollbar(self.body, command=canvas.yview)
        for widget, row, column in ((corner, 0, 0), (header, 0, 1), (clock, 1, 0),
                                    (canvas, 1, 1), (xbar, 2, 1), (ybar, 1, 2)):
            widget.grid(row=row, column=column, sticky='nsew')

        def horizontal(first, last):
            xbar.set(first, last)
            header.xview_moveto(first)

        def vertical(first, last):
            ybar.set(first, last)
            clock.yview_moveto(first)

        canvas.configure(scrollregion=(0, 0, whole, height),
                         xscrollcommand=horizontal, yscrollcommand=vertical)
        header.configure(scrollregion=(0, 0, whole, header_height))
        clock.configure(scrollregion=(0, 0, axis, height))
        for widget in (canvas, header, clock):
            widget.bind('<MouseWheel>', lambda e: canvas.yview_scroll(-max(-4, min(4, e.delta)), 'units'))
            widget.bind('<Shift-MouseWheel>', lambda e: canvas.xview_scroll(-max(-4, min(4, e.delta)), 'units'))
        self.grid_canvas, self.grid_day, self.grid_clock = canvas, self.day, clock
        self.grid_dimensions = axis, 0, rate, whole
        self.grid_header = header
        self.last_grid_minute = None
        self.grid_cards = []
        self.playhead_dragging = False
        clock.bind('<ButtonPress-1>', self.press_playhead)
        clock.bind('<B1-Motion>', self.drag_playhead)
        clock.bind('<ButtonRelease-1>', self.release_playhead)
        midnight = datetime.combine(self.day, datetime.min.time(), MSK)
        for minute in range(0, 1440, 15):
            y = minute * rate
            tick = axis if minute % 60 == 0 else 14 if minute % 30 == 0 else 7
            clock.create_line(axis - tick, y, axis, y, fill=c['text_secondary'], tags='time_tick')
            if minute % 60 == 0:
                canvas.create_line(0, y, whole, y, fill=c['border'])
                clock.create_text(7, y + 5, text=f'{minute // 60:02}:00',
                                  fill=c['text_secondary'], anchor='nw')
        for index, key in enumerate(keys):
            x = index*width
            header.create_rectangle(x, 0, x+width, header_height, fill=c['bg_secondary'], outline=c['border'])
            rows = self.day_rows(key)
            text = CHANNEL_NAMES[key]
            if not rows:
                text += '\nНет сетки'
            elif rows[0][0].hour > 0 or rows[-1][1].date() == self.day:
                text += '\nНеполная сетка'
            header.create_text(x+7, 7, text=text, fill=c['text_primary'], anchor='nw')
            canvas.create_line(x, 0, x, height, fill=c['border'])
            for start, end, title, news in self.engine.data.guide.get(key, ()):
                if not news or not start < midnight+timedelta(days=1) or end <= midnight:
                    continue
                y = max(0, (start-midnight).total_seconds()/60)*rate
                bottom = min(1440, (end-midnight).total_seconds()/60)*rate
                card = canvas.create_rectangle(x+2, y, x+width-3, max(y+15, bottom-1),
                                               fill=c['bg_active'], outline=c['border'])
                caption = canvas.create_text(x+6, y+2, text=f'{start:%H:%M}–{end:%H:%M}  {title}',
                                              anchor='nw', fill=c['text_primary'], width=width-12)
                self.grid_cards.append((card, start, end))
                for tag in (card, caption):
                    canvas.tag_bind(tag, '<Button-1>',
                                    lambda _, k=key, a=start, b=end, t=title:
                                    self.edit(make_job(k,a,b,t)))
        if scroll:
            canvas.xview_moveto(scroll[0])
            canvas.yview_moveto(scroll[1])
        elif self.day == datetime.now(MSK).date():
            self.scroll_to_minute(self.minute_of(datetime.now(MSK)))
        self.update_playhead(force=True)

    @staticmethod
    def minute_of(moment):
        return moment.hour*60 + moment.minute

    def scroll_to_minute(self, minute):
        canvas = self.grid_canvas
        if canvas:
            _, top, rate, _ = self.grid_dimensions
            canvas.yview_moveto(max(0, (top+minute*rate-100)/(top+1440*rate)))

    def follow_live(self):
        now = datetime.now(MSK)
        self.selected_minute = None
        if self.day != now.date():
            self.day_input.delete(0, 'end')
            self.day_input.insert(0, now.strftime(DAY))
            self.change_day()
        self.scroll_to_minute(self.minute_of(now))
        self.update_playhead(force=True)

    def press_playhead(self, event):
        self.playhead_dragging = True
        return self.drag_playhead(event)

    def drag_playhead(self, event):
        if not self.playhead_dragging:
            return
        _, _, rate, _ = self.grid_dimensions
        self.selected_minute = min(1439, max(0, round(self.grid_clock.canvasy(event.y)/rate)))
        self.update_playhead(force=True)
        return 'break'

    def release_playhead(self, _):
        self.playhead_dragging = False

    def update_playhead(self, force=False):
        canvas = self.grid_canvas
        if canvas is None:
            return
        now = datetime.now(MSK)
        current_minute = self.minute_of(now) if now.date() == self.day else None
        minute = self.selected_minute if self.selected_minute is not None else current_minute
        stamp = (now.date(), self.minute_of(now), minute)
        if not force and stamp == self.last_grid_minute:
            return
        self.last_grid_minute = stamp
        canvas.delete('playhead')
        clock = self.grid_clock
        clock.delete('playhead')
        axis, top, rate, whole = self.grid_dimensions
        c = self.colors
        picked = (datetime.combine(self.day, datetime.min.time(), MSK) + timedelta(minutes=minute)
                  if minute is not None else None)
        for card, start, end in self.grid_cards:
            on_air = start <= now < end
            under = picked is not None and start <= picked < end
            canvas.itemconfigure(card, fill='#204238' if on_air else c['bg_active'],
                                 outline=c['accent'] if under else c['green'] if on_air else c['border'],
                                 width=2 if under or on_air else 1)
        if minute is None:
            return
        y = top + minute * rate
        canvas.create_line(0, y, whole, y, fill=c['accent'], width=2, tags='playhead')
        label = f'{minute//60:02}:{minute%60:02}'
        clock.create_rectangle(2, y-10, axis-3, y+10, fill=c['accent'], outline='', tags='playhead')
        clock.create_text(axis/2, y, text=label, fill=c['accent_text'], tags='playhead')

    def request(self):
        if not self.change_day():
            return
        raw = self.query.get().strip()
        match = re.search(r'\b(\d{1,2})\s+('+'|'.join(MONTHS)+r')\b', raw, re.I)
        if 'завтра' in raw.casefold():
            self.day = datetime.now(MSK).date()+timedelta(days=1)
        elif match:
            try:
                self.day = self.day.replace(month=MONTHS.index(match[2].casefold())+1, day=int(match[1]))
            except ValueError:
                self.message.configure(text='Некорректная дата.')
                return
        elif (match := re.search(r'\b\d{2}\.\d{2}\.\d{4}\b', raw)):
            try:
                self.day = datetime.strptime(match[0], DAY).date()
            except ValueError:
                self.message.configure(text='Некорректная дата.')
                return
        self.day_input.delete(0, 'end')
        self.day_input.insert(0, self.day.strftime(DAY))
        keys = self.selected_keys()
        key_text = normalized(raw)
        if re.match(r'^(?:мир\s*24|360\s*новости)(?=$|[, ])', key_text):
            self.message.configure(text='У этого канала отдельная сетка. Выберите МИР или 360ТВ для их выпусков.')
            return
        for key, _, _ in CHANNELS:
            if any(re.match(r'^'+re.escape(name)+r'(?=$|[ ,])', key_text) for name in channel_names(key)):
                keys = [key]
                break
        cutoff = CUTOFF.search(raw)
        if cutoff:
            hour, minute = int(cutoff[1]), int(cutoff[2] or 0)
            if cutoff[2] is None and hour < 12 and re.search(r'вечера|дня', cutoff[0], re.I):
                hour += 12
            threshold = datetime.combine(self.day, datetime.min.time(), MSK).replace(hour=hour, minute=minute)
            subsequent = bool(re.search(r'\bвсе\b', raw, re.I))
            jobs = jobs_at(self.engine.data.guide, keys, threshold, subsequent=subsequent)
            if jobs:
                title = 'Все выпуски с' if subsequent else 'Новости в'
                self.offer(jobs, f'{title} {threshold:%d.%m.%Y %H:%M} МСК')
            else:
                self.message.configure(text='В сетке нет новостей на указанное время.')
            return
        clocks = list(dict.fromkeys(re.findall(r'(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)', raw)))
        start_times = [datetime.combine(self.day, datetime.min.time(), MSK).replace(hour=int(h), minute=int(m))
                       for h,m in clocks]
        jobs, missing = [], []
        if len(start_times) == 1 and len(keys) > 1:
            candidates = jobs_at(self.engine.data.guide, keys, start_times[0])
            if candidates:
                self.offer(candidates, f'Новости в {start_times[0]:%d.%m.%Y %H:%M} МСК')
            else:
                self.message.configure(text='В сетке нет новостей на указанное время.')
            return
        is_interval = len(start_times) == 2 and bool(re.search(r':\d\d\s*[-–—]\s*\d', raw))
        if ':' in raw and not start_times:
            self.message.configure(text='Укажите корректное время ЧЧ:ММ.')
            return
        if is_interval:
            start, end = start_times
            if end < start:
                end += timedelta(days=1)
            jobs = [make_job(key, start, end, manual=True) for key in keys]
        else:
            for start in start_times:
                exact, alternatives = [], []
                for key in keys:
                    rows = [row for row in self.day_rows(key) if row[3]]
                    exact.extend(make_job(key,*row[:3]) for row in rows if row[0]==start)
                    if rows:
                        best = min(rows, key=lambda row: (not row[0]<=start<row[1], abs(row[0]-start)))
                        alternatives.append(make_job(key,*best[:3]))
                if exact:
                    jobs.extend(exact)
                elif len(keys)==1 and start>datetime.now(MSK) and not self.day_rows(keys[0]):
                    jobs.append(make_job(keys[0],start))
                else:
                    missing.append(start.strftime('%H:%M'))
                    if alternatives:
                        self.offer(alternatives, f'Ближайшие выпуски к {start:%H:%M} МСК', automatic=False)
            if not start_times:
                if raw and not re.search(r'все|сегодня|завтра|\d{2}\.\d{2}', raw, re.I) and not any(
                        key_text == name for key in keys for name in channel_names(key)):
                    self.message.configure(text='Укажите время ЧЧ:ММ или выберите канал для всех выпусков.')
                    return
                jobs = [make_job(key,*row[:3]) for key in keys for row in self.day_rows(key) if row[3]]
        if missing:
            self.message.configure(text='Точное начало не найдено · '+', '.join(missing))
        if jobs and len(keys)==1:
            self.offer(jobs, f'Выпуски на {self.day:%d.%m.%Y} · МСК')
        elif jobs:
            self.offer(jobs, f'Выберите выпуски на {self.day:%d.%m.%Y} · МСК', automatic=False)
        elif not missing:
            self.message.configure(text='В выбранный день нет подходящих выпусков.')

    def _open_dialog(self, title, width, height, parent=None):
        parent = parent or self.winfo_toplevel()
        window = ctk.CTkToplevel(parent, fg_color=self.colors['bg_secondary'])
        window.withdraw()
        window.title(title)
        window.transient(parent)
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - width) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - height) // 2)
        window.geometry(f'{width}x{height}+{max(0, x)}+{max(0, y)}')

        def raise_dialog(event):
            if event.widget is window:
                window.unbind('<Map>')
                window.lift()
                window.focus_force()

        window.bind('<Map>', raise_dialog)
        window.after_idle(window.deiconify)
        return window

    def offer(self, jobs, title, automatic=True):
        window = self._open_dialog(title, 690, 420)
        values = []
        counts = {}
        now = datetime.now(MSK)
        for job in jobs:
            mode = mode_for(job, now)
            counts[mode] = counts.get(mode, 0) + 1
        ctk.CTkLabel(window, text=' · '.join(f'{name}: {count}' for name,count in counts.items())).pack(pady=(8,0))
        listing = ctk.CTkScrollableFrame(window)
        listing.pack(fill='both', expand=True, padx=10, pady=10)
        for job in jobs:
            start,end = times(job)
            var = tk.BooleanVar(value=automatic)
            row = ctk.CTkFrame(listing, fg_color=self.colors['bg_secondary'])
            row.pack(fill='x', pady=2)
            text = f'{CHANNEL_NAMES[job["channel"]]} · {start:%d.%m %H:%M} · {job["title"] or "Ожидает расписания"}'
            if end:
                text += f' · до {end:%d.%m %H:%M}'
            ctk.CTkCheckBox(row,text=text, variable=var).pack(side='left', padx=5)
            self.button(row,'Редактировать',lambda j=job: self.edit(j, parent=window),104).pack(side='right')
            values.append((job,var))
        def add():
            count = 0
            try:
                for job, var in values:
                    if var.get():
                        count += self.engine.add(job)
            except ValueError as error:
                self.message.configure(text=str(error))
                return
            window.destroy()
            self.message.configure(text=f'Добавлено заданий: {count}.')
            self.draw()
        self.button(window,'Добавить выбранные',add,160).pack(pady=(0,8))

    def retry(self, job):
        job.update(state='waiting', error='', launch_checked=False, recheck=False, prefix_checked=False,
                   archive_at_end=False, repair_after_end=False, hidden_download=False)
        self.engine.data.save()
        self.engine.tick()
        self.draw()

    def history(self, job):
        window=ctk.CTkToplevel(self)
        window.title('История попыток')
        window.geometry('670x340')
        box=ctk.CTkTextbox(window,wrap='word')
        box.pack(fill='both',expand=True,padx=10,pady=10)
        for attempt in job['attempts']:
            box.insert('end','\n'.join(str(attempt.get(k) or '') for k in ('began','state','reason','path'))
                       +'\n'+'\n'.join(attempt.get('source_errors',[]))+'\n\n')
        box.configure(state='disabled')

    def delete_scheduled(self, job_id):
        if self.engine.remove_scheduled(job_id):
            self.on_schedule(self.engine.data.jobs)

    def open_scheduled(self, job_id):
        job = next((item for item in self.engine.data.jobs if item['id'] == job_id), None)
        if job and job['state'] in {'planned', 'waiting', 'Ошибка', 'Частично'}:
            self.edit(job, replacing=job)

    def edit(self, job, replacing=None, parent=None):
        window = self._open_dialog('Параметры выпуска', 665, 440, parent)
        channel = tk.StringVar(value=CHANNEL_NAMES[job['channel']])
        ctk.CTkOptionMenu(window, variable=channel, values=list(CHANNEL_NAMES.values())).pack(anchor='w', padx=12, pady=8)
        stream_row = ctk.CTkFrame(window, fg_color='transparent')
        stream_row.pack(fill='x', padx=12, pady=(0, 7))
        ctk.CTkLabel(stream_row, text='Поток').pack(side='left', padx=(0, 8))
        automatic = 'Автоматически'
        stream_label = tk.StringVar(value=automatic)
        stream_menu = ctk.CTkOptionMenu(stream_row, variable=stream_label, values=[automatic],
                                       width=385, command=lambda _: preview())
        stream_menu.pack(side='left', padx=(0, 6), fill='x', expand=True)
        stream_ids = {automatic: None}
        probe_generation = 0

        def load_streams(previous=None):
            stream_ids.clear()
            stream_ids[automatic] = None
            for provider, candidate in self.engine.archive_sources(key(), include_shifts=True):
                vendor = 'Забава / Wink' if provider == 'ngenix' else 'Онтайм'
                _, region, _, _ = channel_identity(candidate)
                base = f'{vendor} · {region}'
                label = base
                suffix = 2
                while label in stream_ids:
                    label = f'{base} · {suffix}'
                    suffix += 1
                stream_ids[label] = f'{provider}:{candidate.slug}'
            if previous and previous not in stream_ids.values():
                stream_ids['Ранее выбранный поток отсутствует'] = previous
            stream_menu.configure(values=list(stream_ids))
            stream_label.set(next((label for label, identity in stream_ids.items() if identity == previous), automatic))

        row = ctk.CTkFrame(window, fg_color='transparent')
        row.pack(fill='x', padx=12)
        items = []
        current_zone = job.get('zone','Europe/Moscow')
        for label, value in zip(('Начало · дата и время','Конец · дата и время'),times(job)):
            cell = ctk.CTkFrame(row, fg_color='transparent')
            cell.pack(side='left', padx=(0,10))
            ctk.CTkLabel(cell,text=label).pack(anchor='w')
            field = self.entry(cell,205)
            field.insert(0, value.astimezone(ZoneInfo(current_zone)).strftime(STAMP) if value else '')
            field.pack()
            items.append(field)
        start_field, end_field = items
        zone_row = ctk.CTkFrame(window,fg_color='transparent')
        zone_row.pack(fill='x',padx=12,pady=7)
        ctk.CTkLabel(zone_row, text='Пояс ввода').pack(side='left', padx=(0, 6))
        zone = self.entry(zone_row,155)
        zone.insert(0,current_zone)
        zone.pack(side='left',padx=(0,5))
        zone_mode = tk.StringVar(value='Сохранить момент')
        ctk.CTkOptionMenu(zone_row,variable=zone_mode,values=['Сохранить момент','Сохранить часы']).pack(side='left')
        status = ctk.CTkLabel(window,text='',wraplength=535,justify='left')
        status.pack(fill='x',padx=12)
        from_epg = False

        def values():
            name = zone.get().strip()
            return [local_time(field.get(),name) if field.get().strip() else None for field in items]

        def fill(begin, finish, zone_name):
            for field,value in zip(items,(begin,finish)):
                field.delete(0,'end')
                if value:
                    field.insert(0,value.astimezone(ZoneInfo(zone_name)).strftime(STAMP))

        def change_zone():
            nonlocal current_zone
            try:
                new = zone.get().strip()
                ZoneInfo(new)
                if zone_mode.get()=='Сохранить момент':
                    fill(*(local_time(field.get(),current_zone) if field.get().strip() else None
                           for field in items),new)
                current_zone = new
                preview()
            except (ValueError,ZoneInfoNotFoundError) as error:
                status.configure(text=str(error))

        def key():
            return next(k for k,n in CHANNEL_NAMES.items() if n==channel.get())

        def proposal():
            begin,finish = values()
            if not begin:
                raise ValueError('Укажите начало.')
            original = times(job)
            same = (begin,finish)==original and key()==job['channel']
            title = job['title'] if same or from_epg else None
            if from_epg:
                title = next((t for a,b,t,_ in self.engine.data.guide.get(key(),()) if (a,b)==(begin,finish)),title)
            result=make_job(key(),begin,finish,title,manual=bool(finish and not from_epg and (not same or job['manual'])),
                            zone=zone.get().strip())
            selected_stream = stream_ids.get(stream_label.get())
            if selected_stream:
                result['stream'] = selected_stream
            if same and job.get('epg_start'):
                result.update(epg_start=job['epg_start'], epg_end=job['epg_end'])
            if replacing:
                result.update(id=replacing['id'],attempts=replacing['attempts'])
            return result

        def preview():
            nonlocal probe_generation
            probe_generation += 1
            try:
                result=proposal()
                begin,finish=times(result)
                if finish and finish<=begin:
                    raise ValueError('Конец должен быть позже начала. Для перехода через полночь укажите следующую дату.')
                mode = mode_for(result, datetime.now(MSK))
                action_button.configure(text=actions_by_mode[mode], state='normal')
                live,archives=self.engine.sources(result['channel'], result.get('stream'))
                status.configure(text=f'{begin:{STAMP}} → {finish.strftime(STAMP) if finish else "ожидает EPG"} МСК'
                    f' · {mode_for(result,datetime.now(MSK))}\n'
                    f'В каталогах · эфир: {live[0]["name"] if live else "нет"} · архив: {archives[0].name if archives else "нет"}')
            except (ValueError,ZoneInfoNotFoundError) as error:
                action_button.configure(state='disabled')
                status.configure(text=str(error))

        def check_archive():
            nonlocal probe_generation
            probe_generation += 1
            token = probe_generation
            try:
                result = proposal()
                begin, finish = times(result)
                if not finish or not 0 < (finish-begin).total_seconds() <= MAX_ARCHIVE_SECONDS:
                    raise ValueError('Укажите интервал длительностью до 4 часов.')
                if finish > datetime.now(MSK):
                    raise ValueError('Архив можно проверить после окончания интервала.')
                _, candidates = self.engine.sources(result['channel'], result.get('stream'))
                if not candidates:
                    raise ValueError('Для выбранного канала нет подходящих потоков в каталоге.')
            except (ValueError, ZoneInfoNotFoundError) as error:
                status.configure(text=str(error))
                return

            errors = []

            def attempt(index):
                if token != probe_generation or not window.winfo_exists():
                    return
                if index == len(candidates):
                    status.configure(text='Интервал не подтверждён: ' + ' · '.join(errors[-2:]))
                    return
                candidate = candidates[index]
                status.configure(text=f'Проверяю {candidate.name} · {index+1}/{len(candidates)}…')
                pending = self.engine.archive.check_interval(ArchiveRequest(candidate, begin, finish), timeout=15)
                if pending is None:
                    return

                def poll():
                    if token != probe_generation:
                        pending.cancel()
                        return
                    if not pending.done():
                        window.after(150, poll)
                        return
                    try:
                        pending.result()
                    except Exception as error:
                        errors.append(f'{candidate.name}: {error or "нет ответа"}')
                        attempt(index+1)
                    else:
                        status.configure(text=f'Архив подтверждён · {candidate.name} · {begin:%H:%M}–{finish:%H:%M} МСК')

                window.after(150, poll)

            attempt(0)

        self.button(stream_row,'Проверить архив',check_archive,125).pack(side='right')

        def take_epg():
            nonlocal from_epg
            try:
                begin,_=values()
                rows=[row for row in self.engine.data.guide.get(key(),()) if row[0]==begin and row[3]]
                if len(rows)!=1:
                    raise ValueError('В сетке нет единственного выпуска с таким началом.')
                fill(*rows[0][:2],zone.get().strip())
                from_epg=True
                preview()
            except (ValueError,ZoneInfoNotFoundError) as error:
                status.configure(text=str(error))

        def changed(_=None):
            nonlocal from_epg
            from_epg=False
            preview()

        def move():
            try:
                begin,_=values()
                a,b=times(job)
                if b is None:
                    raise ValueError('Для сдвига нужна исходная длительность.')
                fill(begin,begin+(b-a),zone.get().strip())
                changed()
            except (ValueError,ZoneInfoNotFoundError) as error:
                status.configure(text=str(error))

        actions_by_mode = {
            'Архив': 'Добавить в загрузки',
            'Прямой эфир': 'Записать эфир',
            'Планировщик': 'Добавить в расписание',
        }

        def save():
            try:
                result=proposal()
                if not self.engine.add(result,replacing=replacing,retry=job['state'] not in {'waiting','planned'}):
                    status.configure(text='Такое задание уже существует.')
                    return
            except (ValueError,ZoneInfoNotFoundError) as error:
                status.configure(text=str(error))
                return
            self.engine.tick()
            if self.on_schedule:
                self.on_schedule(self.engine.data.jobs)
            if self.on_downloads:
                self.on_downloads(self.engine)
            saved = replacing if replacing is not None else result
            destination = saved.get('destination')
            message = {'archive': 'Задание добавлено в «Загрузки».',
                       'live': 'Задание добавлено в «Эфир и записи».',
                       'schedule': 'Задание добавлено в расписание.'}
            confirmation = message.get(destination, 'Задание добавлено в расписание.')
            self.message.configure(text=' '.join(filter(None, (confirmation, saved.get('error')))))
            window.destroy()
            self.draw()

        self.button(zone_row,'Применить пояс',change_zone,125).pack(side='left',padx=5)
        actions=ctk.CTkFrame(window,fg_color='transparent')
        actions.pack(fill='x',padx=12,pady=10)
        self.button(actions,'Взять из сетки',take_epg,120).pack(side='left',padx=3)
        self.button(actions,'Сдвинуть с той же длиной',move,185).pack(side='left',padx=3)
        action_button = ctk.CTkButton(actions, text='Добавить в расписание', command=save,
                                      width=170, fg_color=self.colors['accent'],
                                      text_color=self.colors['accent_text'])
        action_button.pack(side='right', padx=3)
        for field in items:
            field.bind('<KeyRelease>',changed)
        def change_channel(*_):
            load_streams()
            changed()

        channel.trace_add('write', change_channel)
        load_streams(job.get('stream'))
        preview()
