"""Frame search controls within the shared Search tab."""
import asyncio
import subprocess
import threading
import tkinter as tk
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from queue import Empty, Queue
from tkinter import filedialog

import customtkinter as ctk
from PIL import Image, ImageOps

from core.frame_search import preview_frame, search
from core.media_probe import probe_media
from core.qr_search import export_clip
from utils.tk_helpers import bind_row_delete
from utils.config import Config
from utils.tk_helpers import bind_cyrillic_layout_shortcuts


def timecode(seconds):
    seconds, ms = divmod(round(seconds * 1000), 1000)
    return f'{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}.{ms:03}'


def parse_timecode(value):
    import re
    match = re.fullmatch(r'(\d+):([0-5]\d):([0-5]\d)(?:[.,](\d{1,3}))?', value.strip())
    if not match:
        raise ValueError('Укажи время в формате ЧЧ:ММ:СС.ммм.')
    hours, minutes, seconds, fraction = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + float('0.' + (fraction or '0'))


class FrameSearchPanel(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, fg_color='transparent')
        self.path = None
        self.samples = []
        self.events = Queue()
        self.stop = threading.Event()
        self.worker = None
        self.selected = None
        self.duration = 0
        self.colors = c = Config.COLORS
        self.seek_id = 0
        self.seek_timer = None
        self.seek_running = False
        self.seek_request = None
        self.position = 0
        self.drag_x = None
        self.timeline_range = (0, 1)

        inputs = ctk.CTkFrame(self, fg_color=c['bg_secondary'])
        inputs.pack(fill='x', pady=(0, 8))
        files = ctk.CTkFrame(inputs, fg_color='transparent')
        files.pack(fill='x', padx=8, pady=6)
        self.button(files, text='Выбрать видео…', command=self.choose_video).pack(side='left')
        self.button(files, text='Добавить изображения…', command=self.choose_samples).pack(side='left', padx=6)
        self.filename = ctk.CTkLabel(files, text='Видео с диска')
        self.filename.pack(side='left', padx=6)
        self.thumbnails = ctk.CTkFrame(inputs, fg_color='transparent')
        self.thumbnails.pack(fill='x', padx=8)
        row = ctk.CTkFrame(self, fg_color='transparent')
        row.pack(fill='x')
        self.find = self.button(row, text='Найти сюжет', command=self.start)
        self.find.pack(side='left')
        self.cancel = self.button(row, text='Остановить', command=self.stop.set, state='disabled')
        self.cancel.pack(side='left', padx=6)
        self.progress = ctk.CTkProgressBar(row, width=120)
        self.progress.set(0)
        self.progress.pack(side='left')
        self.status = ctk.CTkLabel(self, text='Выбери видео и добавь от 1 до 5 образцов.', anchor='w')
        self.status.pack(fill='x', pady=4)
        body = ctk.CTkFrame(self, fg_color=c['bg_secondary'])
        body.pack(fill='both', expand=True)
        self.results = ctk.CTkScrollableFrame(body, fg_color=c['bg_primary'], scrollbar_button_color=c['bg_active'])
        self.results.pack(side='left', fill='both', expand=True)
        detail = ctk.CTkFrame(body, fg_color='transparent')
        detail.pack(side='right', fill='y', padx=8, pady=6)
        self.preview = ctk.CTkLabel(detail, text='Выбери появление', width=290, height=174,
                                   fg_color=c['bg_primary'], corner_radius=8)
        self.preview.pack()
        self.preview_time = ctk.CTkLabel(detail, text='', text_color=c['text_secondary'])
        self.preview_time.pack()
        self.timeline = tk.Canvas(detail, height=28, width=290, bg=c['bg_primary'],
                                  highlightthickness=0, cursor='sb_h_double_arrow')
        self.timeline.pack(fill='x')
        self.timeline.bind('<ButtonPress-1>', self.press_timeline)
        self.timeline.bind('<B1-Motion>', self.drag_timeline)
        self.timeline.bind('<ButtonRelease-1>', self.release_timeline)
        self.bounds = ctk.CTkLabel(detail, text='Границы приблизительные')
        self.bounds.pack()
        entries = ctk.CTkFrame(detail, fg_color='transparent')
        entries.pack()
        controls = []
        for label in ('Вход', 'Выход'):
            column = ctk.CTkFrame(entries, fg_color='transparent')
            column.pack(side='left', padx=3)
            ctk.CTkLabel(column, text=label).pack()
            entry = ctk.CTkEntry(column, width=135, fg_color=c['bg_primary'], border_color=c['border'])
            entry.pack()
            bind_cyrillic_layout_shortcuts(entry)
            for event in ('<KeyRelease>', '<<Paste>>', '<FocusIn>', '<Return>'):
                entry.bind(event, lambda _, e=entry, name=label: self.after_idle(self.preview_entry, e, name),
                           add='+')
            self.button(column, text='Взять с плейхеда', command=lambda e=entry, name=label: self.set_marker(e, name),
                        width=135).pack(pady=(4, 0))
            controls.append(entry)
        self.in_point, self.out_point = controls
        self.save = self.button(detail, text='Вырезать MP4', command=self.export, state='disabled')
        self.save.pack(pady=8)
        self.poll_id = self.after(125, self.poll)

    def button(self, parent, **kwargs):
        return ctk.CTkButton(parent, fg_color=self.colors['bg_tertiary'],
                             hover_color=self.colors['bg_hover'], **kwargs)

    def preview_entry(self, entry, label):
        if not self.selected:
            return
        try:
            time = parse_timecode(entry.get())
        except ValueError:
            return
        if 0 <= time <= self.duration:
            self.move_playhead(time, label)

    def set_marker(self, entry, label):
        if self.selected:
            entry.delete(0, 'end')
            entry.insert(0, timecode(self.position))
            self.move_playhead(self.position, label)

    def draw_timeline(self):
        canvas = self.timeline
        canvas.delete('all')
        width = max(canvas.winfo_width(), 290)
        start, end = self.timeline_range
        def x(time):
            return 8 + (width-16)*min(1, max(0, (time-start)/(end-start)))
        canvas.create_line(8, 14, width-8, 14, fill=self.colors['border'], width=3)
        for entry, color in ((self.in_point, 'green'), (self.out_point, 'yellow')):
            try:
                marker = x(parse_timecode(entry.get()))
            except ValueError:
                continue
            canvas.create_line(marker, 7, marker, 23, fill=self.colors[color], width=2)
        marker = x(self.position)
        canvas.create_line(marker, 3, marker, 25, fill=self.colors['accent'], width=3)

    def press_timeline(self, event):
        if not self.selected:
            return
        self.drag_x = event.x
        self.drag_position = self.position
        start, end = self.timeline_range
        width = max(self.timeline.winfo_width(), 290)-16
        if abs(event.x - (8 + width*(self.position-start)/(end-start))) > 10:
            self.drag_position = start + (event.x-8)/width*(end-start)
        self.move_playhead(self.drag_position, 'Плейхед')

    def drag_timeline(self, event):
        if self.drag_x is None:
            return
        start, end = self.timeline_range
        speed = 2 ** (min(0, event.y-14)/32)
        width = max(self.timeline.winfo_width(), 290)-16
        self.drag_position = min(end, max(start, self.drag_position + (event.x-self.drag_x)
                                          /width*(end-start)*speed))
        self.drag_x = event.x
        self.move_playhead(self.drag_position, 'Плейхед')

    def release_timeline(self, _):
        self.drag_x = None

    def move_playhead(self, time, label):
        self.position = min(self.duration, max(0, time))
        start, end = self.timeline_range
        if not start <= self.position <= end:
            self.timeline_range = (max(0, min(start, self.position-10)),
                                   min(self.duration, max(end, self.position+10)))
        self.preview_time.configure(text=f'{label} · {timecode(self.position)}')
        self.draw_timeline()
        self.seek_id += 1
        self.seek_request = (self.seek_id, self.result_path, min(self.position, max(0, self.duration-.08)))
        if self.seek_timer is None:
            self.seek_timer = self.after(65, self.seek)

    def seek(self):
        self.seek_timer = None
        if self.seek_running or self.seek_request is None:
            return
        identity, path, time = self.seek_request
        self.seek_request = None
        self.seek_running = True

        def read():
            try:
                data = preview_frame(path, time)
            except (OSError, ValueError, subprocess.SubprocessError):
                data = b''
            self.events.put(('preview', (identity, data)))

        threading.Thread(target=read, daemon=True, name='frame-preview').start()

    def show_image(self, data):
        with Image.open(BytesIO(data)) as image:
            preview = ImageOps.contain(image, (290, 174))
        self.preview.configure(image=ctk.CTkImage(light_image=preview, size=preview.size), text='')

    def choose_video(self):
        if self.worker:
            return
        path = filedialog.askopenfilename(parent=self, filetypes=[('Видео', '*.mp4 *.mov *.mkv *.ts *.m4v *.webm'),
                                                                  ('Все файлы', '*')])
        if path:
            self.path = Path(path)
            name = self.path.name
            self.filename.configure(text=name if len(name) < 52 else name[:48] + '…')

    def choose_samples(self):
        if self.worker:
            return
        paths = filedialog.askopenfilenames(parent=self, filetypes=[('Изображения', '*.png *.jpg *.jpeg *.webp')])
        if len(paths) + len(self.samples) > 5:
            self.status.configure(text='Можно добавить до пяти изображений.')
            return
        for path in paths:
            try:
                with Image.open(path) as image:
                    self.samples.append(ImageOps.contain(ImageOps.exif_transpose(image).convert('RGB'), (900, 900)))
            except (OSError, ValueError):
                self.status.configure(text=f'Не удалось открыть: {Path(path).name}')
        self.render_samples()

    def render_samples(self):
        for child in self.thumbnails.winfo_children():
            child.destroy()
        for index, image in enumerate(self.samples):
            cell = ctk.CTkFrame(self.thumbnails, fg_color=self.colors['bg_primary'])
            cell.pack(side='left', padx=(0, 6), pady=(0, 6))
            image = ImageOps.contain(image, (68, 42))
            thumb = ctk.CTkImage(light_image=image, size=image.size)
            ctk.CTkLabel(cell, image=thumb, text='').pack(side='left', padx=3)
            self.button(cell, text=f'{index+1} ×', width=36,
                          command=lambda i=index: self.remove_sample(i)).pack(side='left', padx=3)

            bind_row_delete(cell, lambda i=index: self.remove_sample(i), self.colors['accent'])

    def remove_sample(self, index):
        if not self.worker:
            self.samples.pop(index)
            self.render_samples()

    def start(self):
        if self.worker:
            return
        if not self.path or not self.samples:
            self.status.configure(text='Выбери видео и добавь хотя бы один образец.')
            return
        path, samples = self.path, tuple(self.samples)
        self.result_path = path
        self.selected = None
        self.seek_id += 1
        self.seek_request = None
        self.preview_time.configure(text='')
        self.timeline.delete('all')
        for child in self.results.winfo_children():
            child.destroy()
        self.preview.configure(image='', text='Выбери появление')
        for entry in (self.in_point, self.out_point):
            entry.delete(0, 'end')
        self.progress.set(0)
        self.stop.clear()
        self.cancel.configure(state='normal')
        self.status.configure(text='Читаю видео…')

        async def scan(duration):
            task = asyncio.create_task(search(path, samples, duration, self.events))
            while not task.done():
                await asyncio.wait((task,), timeout=.15)
                if self.stop.is_set() and not task.done():
                    task.cancel()
            return await task

        def work():
            media = probe_media(path)
            if not media.has_video or not media.duration:
                self.events.put(('done', 'Не удалось прочитать видео или определить его длительность.'))
                return
            self.events.put(('duration', media.duration))
            try:
                hits = [] if self.stop.is_set() else asyncio.run(scan(media.duration))
            except asyncio.CancelledError:
                hits = []
            except Exception as error:
                self.events.put(('done', f'Поиск прерван: {error}'))
                return
            self.events.put(('hits', hits))
            self.events.put(('done', 'Поиск остановлен' if self.stop.is_set() else
                             f'Найдено появлений: {len(hits)}' if hits else
                             'Совпадений нет. Попробуй добавить другой кадр.'))

        self.launch(work)

    def launch(self, work):
        self.find.configure(state='disabled')
        self.save.configure(state='disabled')
        self.worker = threading.Thread(target=work)
        self.worker.start()

    def poll(self):
        try:
            for _ in range(250):
                kind, value = self.events.get_nowait()
                if kind == 'duration':
                    self.duration = value
                elif kind == 'progress':
                    fraction = min(1, value / self.duration)
                    self.progress.set(fraction)
                    self.status.configure(text=f'{fraction:.0%} · {timecode(value)}')
                elif kind == 'preview':
                    self.seek_running = False
                    identity, data = value
                    if identity == self.seek_id:
                        if data:
                            self.show_image(data)
                        else:
                            self.preview.configure(image='', text='Кадр недоступен')
                    self.seek()
                elif kind == 'hits':
                    for hit in value:
                        samples = ', '.join(map(str, sorted(hit.samples)))
                        self.button(self.results, text=f'{timecode(hit.time)} · Образцы {samples}',
                                      anchor='w', command=lambda item=hit: self.select(item)).pack(fill='x', pady=2)
                    if value:
                        self.progress.set(1)
                        self.select(value[0])
                elif kind == 'done':
                    self.worker = None
                    self.cancel.configure(state='disabled')
                    self.find.configure(state='normal')
                    self.save.configure(state='normal' if self.selected else 'disabled')
                    self.status.configure(text=value)
        except Empty:
            pass
        self.poll_id = self.after(125, self.poll)

    def select(self, hit):
        self.selected = hit
        self.seek_id += 1
        self.seek_request = None
        self.show_image(hit.image)
        self.position = hit.time
        self.timeline_range = (max(0, hit.start-15), min(self.duration, hit.end+15))
        self.preview_time.configure(text=f'Совпадение · {timecode(hit.time)}')
        for entry, value in ((self.in_point, hit.start), (self.out_point, hit.end)):
            entry.delete(0, 'end')
            entry.insert(0, timecode(value))
        self.draw_timeline()
        if not self.worker:
            self.save.configure(state='normal')

    def export(self):
        if self.worker or not self.selected:
            return
        try:
            start, end = map(parse_timecode, (self.in_point.get(), self.out_point.get()))
            if not 0 <= start < end <= round(self.duration, 3):
                raise ValueError('Конец должен быть позже начала, обе точки — внутри видео.')
        except ValueError as error:
            self.status.configure(text=str(error))
            return
        source = self.result_path
        destination = filedialog.asksaveasfilename(
            parent=self, initialdir=source.parent, defaultextension='.mp4',
            initialfile=f'{source.stem}_{timecode(start).replace(":", "-")}.mp4',
            filetypes=[('Видео MP4', '*.mp4')])
        if not destination:
            return
        self.status.configure(text='Сохраняю фрагмент…')

        def work():
            try:
                export_clip(source, destination, timedelta(seconds=start), timedelta(seconds=min(end, self.duration)),
                            video_filter='scale=w=trunc(iw*sar/2+0.5)*2:h=ceil(ih/2)*2,setsar=1')
            except Exception as error:
                message = str(error) or 'Не удалось сохранить фрагмент.'
            else:
                message = f'Сохранено · {destination}'
            self.events.put(('done', message))

        self.launch(work)

    def begin_shutdown(self):
        self.stop.set()
        self.after_cancel(self.poll_id)
        if self.seek_timer is not None:
            self.after_cancel(self.seek_timer)

    def shutdown(self):
        if self.worker:
            self.worker.join()
