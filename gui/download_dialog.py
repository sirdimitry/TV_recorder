from gui.inline_messages import messagebox
# gui/download_dialog.py
"""Диалог "Добавить загрузку" — отдельным файлом, а не ещё одним методом
gui/app_window.py (тот и так уже больше тысячи строк). Копирует проверенный
UX диалога добавления ссылки в "Мои ссылки" (gui/app_window.py:
_add_link_dialog): поле URL с debounce-автоопределением названия/превью/
хронометража через resolve_link(), только добавляет выбор разрешения и
папки сохранения — это разовое скачивание, а не отслеживаемая ссылка."""
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from core.link_resolver import list_available_heights, resolve_link
from utils.config import Config
from utils.tk_helpers import bind_cyrillic_layout_shortcuts
from utils.timecode import parse_clip_time

DEFAULT_DOWNLOAD_HEIGHT = 1080


def show_add_download_dialog(parent, colors, storage, downloader, on_added=None):
    c = colors
    page = parent.winfo_toplevel()._page_host.open('Добавить загрузку')
    dialog = page.body

    body = ctk.CTkFrame(dialog, fg_color='transparent')
    body.pack(fill='both', expand=True, padx=20, pady=20)
    body.columnconfigure(1, weight=1)

    ctk.CTkLabel(body, text="Ссылка:", text_color=c['text_secondary']).grid(
        row=0, column=0, padx=(0, 12), pady=8, sticky='w')
    url_var = tk.StringVar()
    url_entry = ctk.CTkEntry(body, textvariable=url_var, height=32, corner_radius=Config.RADIUS_SM,
                              placeholder_text="https://…", fg_color=c['bg_primary'],
                              border_color=c['border'], text_color=c['text_primary'])
    url_entry.grid(row=0, column=1, pady=8, sticky='ew')
    bind_cyrillic_layout_shortcuts(url_entry)

    hint = ctk.CTkLabel(body, text="", font=ctk.CTkFont(size=10), text_color=c['text_muted'],
                         justify='left', wraplength=430)
    hint.grid(row=1, column=0, columnspan=2, sticky='w', pady=(4, 0))

    ctk.CTkLabel(body, text="Разрешение:", text_color=c['text_secondary']).grid(
        row=2, column=0, padx=(0, 12), pady=8, sticky='w')
    resolution_var = tk.StringVar(value='—')
    resolution_menu = ctk.CTkOptionMenu(
        body, values=[], variable=resolution_var, height=32, state='disabled',
        corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
        button_color=c['bg_tertiary'], button_hover_color=c['bg_hover'],
        text_color=c['text_primary'])
    resolution_menu.grid(row=2, column=1, pady=8, sticky='w')

    quality_hint = ctk.CTkLabel(body, text="", font=ctk.CTkFont(size=10), text_color=c['text_muted'],
                                 justify='left', wraplength=430)
    quality_hint.grid(row=3, column=0, columnspan=2, sticky='w', pady=(0, 0))

    ctk.CTkLabel(body, text="Папка:", text_color=c['text_secondary']).grid(
        row=4, column=0, padx=(0, 12), pady=8, sticky='w')
    folder_frame = ctk.CTkFrame(body, fg_color='transparent')
    folder_frame.grid(row=4, column=1, pady=8, sticky='ew')
    folder_frame.columnconfigure(0, weight=1)
    folder_var = tk.StringVar(value=str(Config.get_downloads_dir()))
    folder_entry = ctk.CTkEntry(folder_frame, textvariable=folder_var, height=32,
                                 corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
                                 border_color=c['border'], text_color=c['text_primary'], state='readonly')
    folder_entry.grid(row=0, column=0, sticky='ew', padx=(0, 6))

    def choose_folder():
        selected = filedialog.askdirectory(parent=dialog, initialdir=folder_var.get())
        if selected:
            folder_var.set(selected)

    ctk.CTkButton(folder_frame, text="Изменить", command=choose_folder, height=32, width=90,
                  corner_radius=Config.RADIUS_SM, fg_color=c['bg_tertiary'], hover_color=c['bg_hover'],
                  text_color=c['text_primary']).grid(row=0, column=1)

    detect_generation = 0
    detection_timer = None
    checked_url = None
    deferred_url = None

    def on_url_change(*_):
        nonlocal detect_generation, detection_timer, checked_url, deferred_url
        detect_generation += 1
        checked_url = deferred_url = None
        if detection_timer is not None:
            dialog._inline_page.after_cancel(detection_timer)
            detection_timer = None
        url = url_var.get().strip()
        resolution_menu.configure(values=[], state='disabled')
        resolution_var.set('Проверяем…' if url else '—')
        quality_hint.configure(text='')
        hint.configure(text='Ищем видео на странице…' if url else '')
        download_button.configure(state='disabled', text='Скачать')
        if url:
            detection_timer = dialog._inline_page.after(600, start_detection, url, detect_generation)

    def start_detection(url, generation):
        nonlocal detection_timer
        detection_timer = None

        def resolve_async():
            try:
                info = resolve_link(url, for_download=True)
                heights = list_available_heights(url, info) if info.ok else None
            except Exception:
                dialog._inline_page.after(0, apply, None, None)
                return
            dialog._inline_page.after(0, apply, info, heights)

        def apply(info, heights):
            nonlocal checked_url, deferred_url
            if generation != detect_generation:
                return
            if info is None or not info.ok:
                resolution_var.set('—')
                error = info.error if info else 'ошибка проверки источника'
                hint.configure(text=error if info and info.download_deferred
                               else f'Не удалось проверить ссылку: {error}')
                if info and info.download_deferred:
                    deferred_url = url
                    download_button.configure(state='normal', text='Проверить снова')
                return

            checked_url = url
            minutes = int(info.duration // 60) if info.duration else None
            duration_part = f', ~{minutes} мин' if minutes else ''
            hint.configure(text=f'Найдено: {info.title}{duration_part}')
            if heights:
                options = [f'{height}p' for height in heights]
                resolution_menu.configure(values=options, state='normal' if len(options) > 1 else 'disabled')
                resolution_var.set(options[0])
            else:
                resolution_var.set('Авто')
                quality_hint.configure(text='Источник не сообщил разрешение. Будет использован доступный поток.')
            download_button.configure(state='normal', text='Скачать')

        threading.Thread(target=resolve_async, daemon=True).start()

    def save():
        url = url_var.get().strip()
        if url == deferred_url:
            on_url_change()
            return
        if url != checked_url:
            return
        resolution = resolution_var.get()
        target_height = DEFAULT_DOWNLOAD_HEIGHT if resolution == 'Авто' else int(resolution.removesuffix('p'))
        clip_start, clip_end = 0, None
        if clip_from.get().strip() or clip_to.get().strip():
            try:
                clip_start = parse_clip_time(clip_from.get().strip() or '00:00:00')
                clip_end = parse_clip_time(clip_to.get().strip())
                if clip_start is None or clip_end is None:
                    raise ValueError('Укажите начало и конец фрагмента.')
                if clip_end <= clip_start:
                    raise ValueError('Конец фрагмента должен быть позже начала.')
            except ValueError as error:
                hint.configure(text=f'Проверьте интервал: {error}')
                return
        output_dir = Path(folder_var.get()).expanduser()
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            messagebox.showerror("Ошибка", f"Не удалось использовать папку:\n{error}", parent=dialog)
            return
        Config.set_downloads_dir(output_dir)

        downloader.start_download(url, target_height=target_height, output_dir=output_dir,
                                  clip_start=clip_start, clip_end=clip_end)
        page.destroy()
        if on_added:
            on_added()

    ctk.CTkLabel(body, text='Фрагмент:', text_color=c['text_secondary']).grid(row=5, column=0, sticky='w', pady=8)
    clip_frame = ctk.CTkFrame(body, fg_color='transparent')
    clip_frame.grid(row=5, column=1, sticky='ew', pady=8)
    clip_from, clip_to = tk.StringVar(), tk.StringVar()
    for label, variable in [('С', clip_from), ('До', clip_to)]:
        ctk.CTkLabel(clip_frame, text=label, text_color=c['text_secondary']).pack(side='left', padx=(0, 6))
        entry = ctk.CTkEntry(clip_frame, textvariable=variable, width=112, height=32,
                            placeholder_text='00:00:00', fg_color=c['bg_primary'], border_color=c['border'])
        entry.pack(side='left', padx=(0, 10))
        bind_cyrillic_layout_shortcuts(entry)
    ctk.CTkLabel(body, text='Оставьте интервал пустым, чтобы скачать видео целиком.',
                font=ctk.CTkFont(size=11), text_color=c['text_secondary']).grid(row=6, column=0, columnspan=2, sticky='w')
    download_button = ctk.CTkButton(
        body, text='Скачать', command=save, height=36, state='disabled',
        fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text'])
    download_button.grid(row=7, column=0, columnspan=2, pady=(16, 0), sticky='ew')
    url_var.trace_add('write', on_url_change)
