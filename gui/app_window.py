from gui.inline_messages import messagebox
# gui/app_window.py
import tkinter as tk
from tkinter import ttk, filedialog
from typing import Dict, Optional
import time
import threading
import json
import sys
import webbrowser
from queue import Empty, Queue
from datetime import datetime

import customtkinter as ctk

from gui.channel_list import ChannelList
from gui.download_dialog import show_add_download_dialog
from gui.download_list import DownloadList
from gui.link_list import LinkList
from gui.preview_panel import PreviewPanel
from gui.schedule_panel import SchedulePanel, TimeEntry
from gui.status_bar import StatusBar
from gui.recording_panel import RecordingPanel
from gui.tab_strip import TabStrip
from gui.news_panel import NewsPanel
from gui.archive_panel import ArchivePanel
from gui.qr_search_panel import QRSearchPanel
from core.link_resolver import resolve_link, guess_type
from core.storage import Storage, StorageError
from core.scheduler import RecordingScheduler
from core.recorder import Recorder
from core.downloader import Downloader
from core.notifier import Notifier
from utils.config import Config
from utils.icons import get_icon
from utils.vpn_manager import VPNManager
from utils.network_monitor import NetworkMonitor
from utils.tk_helpers import bind_cyrillic_layout_shortcuts
from utils.timecode import format_clip_time, parse_clip_time
from utils.logger import logger

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


def _format_human_duration(total_seconds: float) -> str:
    """Секунды -> "6 мин 13 сек" — для итогового уведомления по завершении
    записи (не путать с format_clip_time — та обозначает позицию в ролике)."""
    total = round(total_seconds)
    minutes, seconds = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} ч")
    if hours or minutes:
        parts.append(f"{minutes} мин")
    parts.append(f"{seconds} сек")
    return " ".join(parts)


class AppWindow:
    def __init__(self):
        self.root = ctk.CTk()
        self.root.title("TV Recorder")
        self.root.geometry("1280x800")
        self.root.minsize(1024, 680)
        self.root.report_callback_exception = self._report_callback_exception

        self.colors = Config.COLORS
        from gui.inline_pages import InlinePageHost
        self.root._page_host = InlinePageHost(self.root)
        try:
            self.storage = Storage()
        except StorageError as error:
            messagebox.showerror("Ошибка данных", str(error), parent=self.root)
            self.root.destroy()
            raise
        from core.recording_history import RecordingHistory
        try:
            history = RecordingHistory(Config.DATA_DIR / 'recording_history')
        except Exception:
            logger.exception('История записей недоступна')
            history = None
            messagebox.showwarning('История записей', 'Не удалось открыть историю. Запись медиа остаётся доступной.', parent=self.root)
        self.recorder = Recorder(history=history, live_segment_mode=True)
        self._starting_channels = set()
        self.recorder.history_error_callback = lambda text: self.root.after(
            0, lambda: not self._closing and messagebox.showwarning('История записей', text, parent=self.root))
        self._capture_permissions = {'full_screen': None, 'without_audio': None}
        self._capture_permission_lock = threading.Lock()
        self._closing = False
        self.recorder.power_error_callback = lambda text: self.root.after(
            0, lambda: not self._closing and messagebox.showwarning('Защита от сна', text, parent=self.root))
        self.recorder.set_screen_capture_callbacks(
            self._confirm_screen_capture_mode, self._show_screen_capture_unavailable)
        self.downloader = Downloader()
        self.scheduler = RecordingScheduler(recorder=self.recorder)
        self.notifier = Notifier()
        self._storage_notices = set()
        self.recorder.set_storage_callback(self._show_storage_notice)
        self.downloader.set_storage_callback(self._show_storage_notice)
        self._network_results = Queue(maxsize=1)
        self._network_monitor_running = False

        self.root.configure(fg_color=self.colors['bg_primary'])

        self._apply_ttk_theme()
        self._setup_ui()
        self.recording_panel.notice_dismiss_callback = self.status_bar.clear_notice
        self.scheduler.set_status_callback(self.schedule_panel.update_run_status)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if sys.platform == 'darwin':
            self.root.createcommand('::tk::mac::ReopenApplication', self._show_main_window)
        self._startup_result = Queue(maxsize=1)
        self.root.after(0, self._start_ui)

    def _show_storage_notice(self, message):
        def show():
            key = message.split(':', 1)[0]
            if self._closing or key in self._storage_notices:
                return
            self._storage_notices.add(key)
            self.recording_panel.show_notice(message)
            self.status_bar.show_notice(message)
        if not self._closing:
            self.root.after(0, show)

    def _show_main_window(self):
        """Dock/Finder reopen must restore the existing recording window."""
        if self._closing:
            return
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        logger.info("Главное окно восстановлено")

    def _report_callback_exception(self, exc_type, exc_value, traceback):
        """Показывает ошибки сохранения, которые возникли в Tk-callback."""
        logger.error("Ошибка обработчика интерфейса", exc_info=(exc_type, exc_value, traceback))
        title = "Ошибка сохранения" if isinstance(exc_value, StorageError) else "Ошибка приложения"
        messagebox.showerror(title, str(exc_value), parent=self.root)

    def _run_dialog_from_worker(self, callback, default=False):
        """Безопасно выполняет модальный Tk-диалог из фонового потока."""
        if threading.current_thread() is threading.main_thread():
            return callback()
        done = threading.Event()
        result = {'value': default}

        def show():
            if not self._closing and self.root.winfo_exists():
                result['value'] = callback()
            done.set()

        try:
            self.root.after(0, show)
        except Exception:
            return default
        while not done.wait(0.1):
            if self._closing:
                return default
        return result['value']

    def _confirm_screen_capture_mode(self, channel_name: str, full_screen: bool,
                                     without_audio: bool) -> bool:
        """Запрашивает каждое разрешение один раз за сеанс приложения."""
        required = []
        if full_screen:
            required.append('full_screen')
        if without_audio:
            required.append('without_audio')

        with self._capture_permission_lock:
            if any(self._capture_permissions[key] is False for key in required):
                return False
            pending = [key for key in required if self._capture_permissions[key] is None]
            if not pending:
                return True

            details = []
            if 'full_screen' in pending:
                details.append(
                    "Не удалось определить границы окна браузера, поэтому в запись попадёт весь экран. "
                    "Другие окна и уведомления тоже могут оказаться в кадре.")
            if 'without_audio' in pending:
                details.append(
                    "Устройство BlackHole не найдено, поэтому запись будет сохранена без звука.")
            text = (f"«{channel_name}»\n\n" + "\n\n".join(details)
                    + "\n\nРазрешить этот режим до закрытия приложения?")
            allowed = self._run_dialog_from_worker(lambda: messagebox.askyesno(
                "Разрешение на захват экрана", text, parent=self.root))
            for key in pending:
                self._capture_permissions[key] = bool(allowed)
            return bool(allowed)

    def _show_screen_capture_unavailable(self, channel_name: str):
        text = (f"Не удалось начать захват экрана для «{channel_name}».\n\n"
                "Разрешите TV Recorder запись экрана в «Системные настройки → "
                "Конфиденциальность и безопасность → Запись экрана», затем перезапустите приложение.")
        self._run_dialog_from_worker(lambda: messagebox.showerror(
            "Захват экрана недоступен", text, parent=self.root))

    def _start_ui(self):
        """Показывает сохранённые данные сразу; сеть обновит их позднее."""
        if self._closing:
            return
        self._refresh_data()
        self.root.after(250, self._offer_recording_recovery)
        self.scheduler.start()
        self._start_background_checks()
        self.root.after(600, self.archive_panel.refresh_channels)
        self.root.after(900, self.news_panel.refresh)
        threading.Thread(target=self._initialize_app, daemon=True).start()
        self.root.after(100, self._finish_initialization)

    def _offer_recording_recovery(self):
        from core.recording_recovery import (dismiss_recording_recoveries,
                                             dismissed_recording_recoveries,
                                             finalize_recording, pending_recordings)
        # Exclude jobs launched by this instance before the dialog appeared.
        active = {task.recovery_marker for task in self.recorder.get_all_tasks()}
        dismissed = dismissed_recording_recoveries()
        markers = [marker for marker in pending_recordings()
                   if marker not in active and marker.name not in dismissed]
        if self._closing or not markers:
            return
        if not messagebox.askyesno(
                "Восстановление записей",
                f"Найдено незавершённых записей: {len(markers)}.\n"
                "Собрать доступные фрагменты в MP4? «Отмена» скрывает это предложение для найденных записей.",
                parent=self.root):
            if not self._closing:
                try:
                    dismiss_recording_recoveries(markers)
                except OSError:
                    logger.exception('Не удалось сохранить отказ от восстановления записей')
            return

        def recover():
            restored, failures = 0, []
            for marker in markers:
                try:
                    metadata = json.loads(marker.read_text(encoding='utf-8'))
                    output = finalize_recording(marker)
                    if self.recorder.history is not None:
                        try:
                            self.recorder.history.record_recovered(metadata['capture'], output)
                        except Exception:
                            logger.exception('Файл восстановлен, но историю обновить не удалось')
                            if not self._closing:
                                try:
                                    self.recorder.history_error_callback('Файл восстановлен, но историю обновить не удалось.')
                                except Exception:
                                    logger.exception('Не удалось показать ошибку истории восстановления')
                    restored += 1
                except Exception as error:
                    logger.exception("Не удалось восстановить запись %s", marker.name)
                    failures.append(str(error))
            def show_result():
                if not self._closing:
                    text = f"Восстановлено записей: {restored}."
                    if failures:
                        text += "\nИсходники оставлены для повторной попытки.\n" + "\n".join(failures[:3])
                    messagebox.showinfo("Восстановление записей", text, parent=self.root)
            if not self._closing:
                self.root.after(0, show_result)
        threading.Thread(target=recover, daemon=False, name='RecordingRecovery').start()

    def _initialize_app(self):
        """Только файловая и сетевая работа: Tk должен оставаться в главном потоке."""
        try:
            Config.init_dirs()
            self._sync_channels()
            self._startup_result.put(None)
        except Exception as error:
            logger.exception("Ошибка фоновой синхронизации каналов")
            self._startup_result.put(error)

    def _finish_initialization(self):
        if self._closing:
            return
        try:
            error = self._startup_result.get_nowait()
        except Empty:
            self.root.after(100, self._finish_initialization)
            return
        if error is None:
            self._refresh_data()
            self.scheduler.reload_schedules()
            logger.info("Синхронизация каналов завершена")

    def _sync_channels(self):
        """Синхронизирует список каналов с живым плейлистом.

        Исправленные пользователем адреса имеют приоритет, пока доступны.
        Живой плейлист обновляет остальные каналы. Локальный
        default_channels.json — это статичный аварийный резерв на случай,
        когда сеть недоступна; он используется только чтобы добавить каналы,
        которых ещё нет, и никогда не перезаписывает уже сохранённые —
        иначе временный сетевой сбой затирал бы рабочие ссылки устаревшими.
        """
        from core.m3u_parser import M3UParser

        parser = M3UParser()
        online_channels = parser.fetch_and_parse()
        is_live = bool(online_channels)

        if not is_live:
            logger.warning("Не удалось загрузить онлайн-плейлист")
            defaults_path = Config.BASE_DIR / "data" / "default_channels.json"
            if defaults_path.exists():
                with open(defaults_path, 'r', encoding='utf-8') as f:
                    online_channels = json.load(f)
                logger.info("Используем локальную базу каналов только для новых каналов")
            else:
                return

        current = self.storage.get_channels()
        current_map = {ch['name']: ch for ch in current}
        from core.checker import StreamChecker, StreamStatus
        checker = StreamChecker()

        added = 0
        updated = 0

        for ch in online_channels:
            if ch['name'] not in current_map:
                self.storage.save_channel(ch)
                added += 1
            elif is_live:
                existing = current_map[ch['name']]
                preferred_url = existing.get('preferred_url')
                if preferred_url:
                    if (preferred_url == ch['url'] and ch.get('user_agent')
                            and not existing.get('user_agent')):
                        existing = {**existing, 'user_agent': ch['user_agent']}
                        self.storage.save_channel(existing)
                        current_map[ch['name']] = existing
                        updated += 1
                    status, message = checker.check({**existing, 'url': preferred_url})
                    if status != StreamStatus.RED:
                        if existing.get('url') != preferred_url:
                            existing = {**existing, 'url': preferred_url, 'audio_url': None}
                            self.storage.save_channel(existing)
                            current_map[ch['name']] = existing
                            updated += 1
                        logger.info(f"Канал '{ch['name']}': пользовательский поток сохранён ({message})")
                        continue
                    logger.warning(f"Канал '{ch['name']}': пользовательский поток недоступен ({message}), "
                                   "временно используем адрес из плейлиста")
                    fallback = {**existing, 'url': ch['url']}
                    if ch.get('audio_url'):
                        fallback['audio_url'] = ch['audio_url']
                    self.storage.save_channel(fallback)
                    current_map[ch['name']] = fallback
                    updated += 1
                    continue
                if (existing.get('url') != ch['url'] or existing.get('logo_url') != ch['logo_url']
                        or existing.get('audio_url') != ch.get('audio_url')):
                    self.storage.save_channel(ch)
                    updated += 1

        # MANUAL_FIXES с audio_url (см. 'Россия 24'/'Россия К' — видео и звук
        # у них раздельные HLS-рендиции) применяем НАПРЯМУЮ к уже сохранённым
        # каналам, а не только через цикл выше — тот зависит от того, попал
        # ли именно этот канал в federal_channels ЭТОГО конкретного онлайн-
        # плейлиста (список из внешнего источника, порядок и состав которого
        # не гарантирован), и на практике 'Россия К' туда не всегда попадает.
        # Без этого прохода однажды пропущенный канал так и остаётся без
        # звука до случайного попадания в подходящий фетч.
        for name, fix in M3UParser.MANUAL_FIXES.items():
            audio_fix = fix.get('audio_url')
            if not audio_fix:
                continue
            existing = current_map.get(name)
            if (existing and existing.get('url') != existing.get('preferred_url')
                    and existing.get('audio_url') != audio_fix):
                existing['audio_url'] = audio_fix
                self.storage.save_channel(existing)
                updated += 1

        # Добираем недостающие логотипы для уже сохранённых каналов из
        # локальной базы (data/default_channels.json) — например, канал
        # добавлен вручную через UI (нет URL логотипа) или добавлен в базу
        # уже после того, как пользователь сохранил его у себя. Работает
        # независимо от того, жив ли сейчас онлайн-плейлист: это отдельная,
        # локальная база "известных" логотипов по имени канала, а не то же
        # самое, что online_channels выше (тот — federal-плейлист, и не
        # каждый сохранённый канал в нём вообще встречается).
        defaults_path = Config.BASE_DIR / "data" / "default_channels.json"
        if defaults_path.exists():
            with open(defaults_path, 'r', encoding='utf-8') as f:
                known_defaults = {ch['name']: ch for ch in json.load(f)}
            for name, existing in current_map.items():
                if existing.get('logo_url'):
                    continue
                default_logo = known_defaults.get(name, {}).get('logo_url')
                if default_logo:
                    existing['logo_url'] = default_logo
                    self.storage.save_channel(existing)
                    updated += 1

        msg = f"✅ Добавлено: {added}, Обновлено: {updated}"
        logger.info(msg)

    def _apply_ttk_theme(self):
        """Стилизует остаточные ttk-виджеты (Treeview, PanedWindow, Scrollbar),
        для которых у CustomTkinter нет собственных аналогов."""
        style = ttk.Style()
        style.theme_use('clam')
        c = self.colors

        style.configure('.', background=c['bg_primary'], foreground=c['text_primary'], font=('Helvetica', 10))
        style.configure('TFrame', background=c['bg_primary'])
        style.configure('TPanedwindow', background=c['bg_primary'])
        style.configure('Sash', background=c['bg_primary'], sashthickness=6, gripcount=0)

        style.configure('Treeview', background=c['bg_secondary'], foreground=c['text_primary'],
                        fieldbackground=c['bg_secondary'], borderwidth=0, rowheight=26)
        style.configure('Treeview.Heading', background=c['bg_tertiary'], foreground=c['text_secondary'],
                        borderwidth=0, relief='flat', font=('Helvetica', 10, 'bold'))
        style.map('Treeview.Heading', background=[('active', c['bg_tertiary'])])
        style.map('Treeview', background=[('selected', c['bg_active'])],
                  foreground=[('selected', c['text_primary'])])
        style.layout('Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])

        style.configure('Vertical.TScrollbar', background=c['bg_tertiary'], troughcolor=c['bg_primary'],
                        borderwidth=0, arrowsize=12)
        style.map('Vertical.TScrollbar', background=[('active', c['bg_hover'])])

        self.root.configure(bg=c['bg_primary'])

    def _setup_ui(self):
        c = self.colors

        # === МЕНЮ БАР ===
        menubar = tk.Menu(self.root)
        app_menu = tk.Menu(menubar, tearoff=0)
        app_menu.add_command(label="Пути…", command=self._show_settings)
        app_menu.add_command(label="О программе", command=self._show_about)
        app_menu.add_separator()
        app_menu.add_command(label="Выйти", command=self._on_close)
        menubar.add_cascade(label="Настройки", menu=app_menu)

        # Меню Edit: без него на macOS `root.config(menu=...)` полностью
        # заменяет системное меню приложения, а вместе с ним — и скрытую
        # в нём стандартную маршрутизацию Cmd+C/V/X/A в текстовые поля.
        # Физическое нажатие Cmd+V без этого меню в принципе не доходит
        # до виджета (хотя обычный ввод текста продолжает работать).
        def edit_action(virtual_event):
            widget = self.root.focus_get()
            if widget is not None:
                widget.event_generate(virtual_event)

        edit_menu = tk.Menu(menubar, tearoff=0)
        edit_menu.add_command(label="Вырезать", accelerator="Cmd+X", command=lambda: edit_action('<<Cut>>'))
        edit_menu.add_command(label="Копировать", accelerator="Cmd+C", command=lambda: edit_action('<<Copy>>'))
        edit_menu.add_command(label="Вставить", accelerator="Cmd+V", command=lambda: edit_action('<<Paste>>'))
        edit_menu.add_separator()
        edit_menu.add_command(label="Выбрать всё", accelerator="Cmd+A", command=lambda: edit_action('<<SelectAll>>'))
        menubar.add_cascade(label="Правка", menu=edit_menu)

        window_menu = tk.Menu(menubar, tearoff=0)
        window_menu.add_command(label="Показать TV Recorder", command=self._show_main_window)
        window_menu.add_separator()
        window_menu.add_command(label="Эфир и записи", accelerator="Cmd+1",
                                command=lambda: self.workspace_tabs.set('live'))
        window_menu.add_command(label="Архив", accelerator="Cmd+2",
                                command=lambda: self.workspace_tabs.set('archive'))
        self.root.bind('<Command-Key-1>', lambda _: self.workspace_tabs.set('live'))
        self.root.bind('<Command-Key-2>', lambda _: self.workspace_tabs.set('archive'))
        self.root.bind('<Command-Key-3>', lambda _: self.workspace_tabs.set('links'))
        self.root.bind('<Command-Key-4>', lambda _: self.workspace_tabs.set('downloads'))
        self.root.bind('<Command-Key-5>', lambda _: self.workspace_tabs.set('qr'))
        menubar.add_cascade(label="Окно", menu=window_menu)

        self.root.config(menu=menubar)

        # === ТУЛБАР ===
        toolbar = ctk.CTkFrame(self.root, fg_color='transparent')
        toolbar.pack(fill='x', padx=20, pady=(18, 12))

        title_frame = ctk.CTkFrame(toolbar, fg_color='transparent')
        title_frame.pack(side='left')
        icon_tile = ctk.CTkFrame(title_frame, width=40, height=40, corner_radius=12,
                                 fg_color=c['bg_tertiary'], border_width=1, border_color=c['border'])
        icon_tile.pack(side='left', padx=(0, 12))
        icon_tile.pack_propagate(False)
        ctk.CTkLabel(icon_tile, image=get_icon('tv', c['accent'], 22), text="").pack(expand=True)
        title_copy = ctk.CTkFrame(title_frame, fg_color='transparent')
        title_copy.pack(side='left')
        ctk.CTkLabel(title_copy, text="TV Recorder", font=ctk.CTkFont(size=19, weight='bold'),
                     text_color=c['text_primary']).pack(anchor='w')
        ctk.CTkLabel(title_copy, text="Просмотр • запись • загрузка",
                     font=ctk.CTkFont(size=10), text_color=c['text_muted']).pack(anchor='w')
        ctk.CTkLabel(toolbar, text=f"v{Config.APP_VERSION}", font=ctk.CTkFont(size=10, weight='bold'),
                     text_color=c['text_secondary'], fg_color=c['bg_tertiary'], corner_radius=8,
                     height=24).pack(side='left', padx=(12, 0), ipadx=8)

        self.btn_toolbar_check = ctk.CTkButton(
            toolbar, text="Проверить доступность", image=get_icon('refresh', c['text_primary'], 16),
            compound='left', width=148, height=38, corner_radius=Config.RADIUS_SM,
            fg_color=c['bg_tertiary'], hover_color=c['bg_hover'], text_color=c['text_primary'],
            command=self._toolbar_check_all)
        self.btn_toolbar_check.pack(side='right', padx=(6, 0))

        self.workspace_tabs = TabStrip(
            self.root, tabs=[('live', 'Эфир и записи', 'tv'), ('archive', 'Архив', 'calendar'),
                             ('links', 'Мои ссылки', 'link'), ('downloads', 'Загрузки', 'download'),
                             ('qr', 'Поиск кадров и QR', 'grid'), ('news', 'Теленовости', 'calendar')],
            command=self._on_workspace_changed, colors=c)
        self.workspace_tabs.pack(fill='x', padx=18, pady=(0, 12))

        # === ОСНОВНАЯ ОБЛАСТЬ: 2 КОЛОНКИ ===
        self.paned = ttk.PanedWindow(self.root, orient='horizontal')
        self.paned.pack(fill='both', expand=True, padx=18, pady=(0, 10))
        paned = self.paned

        left_frame = ctk.CTkFrame(paned, fg_color=c['bg_secondary'], corner_radius=Config.RADIUS,
                                  border_width=1, border_color=c['border'])

        self.preview_panel = PreviewPanel(left_frame, on_close=self._hide_channel_preview)

        self.tab_pages = ctk.CTkFrame(left_frame, fg_color='transparent')
        self.tab_pages.pack(fill='both', expand=True, padx=4, pady=(0, 4))
        self.tab_pages.grid_rowconfigure(0, weight=1)
        self.tab_pages.grid_columnconfigure(0, weight=1)

        self.channel_list = ChannelList(
            self.tab_pages,
            recorder=self.recorder,
            on_select=lambda name: self._on_source_select('channel', name),
            on_edit=self._edit_channel_dialog,
            on_record=self._record_channel_now,
            on_delete=self._delete_channel,
            on_preview=self._show_channel_preview,
            on_add=self._add_channel_dialog,
        )
        self.channel_list.grid(row=0, column=0, sticky='nsew')

        self.link_list = LinkList(
            self.tab_pages,
            recorder=self.recorder,
            on_select=lambda name: self._on_source_select('link', name),
            on_edit=self._edit_link_dialog,
            on_record=self._record_link_now,
            on_delete=self._delete_link,
            on_add=self._add_link_dialog,
            on_preview=self._show_channel_preview,
            on_clear_all=self._delete_all_links,
        )
        self.link_list.grid(row=0, column=0, sticky='nsew')

        self.download_list = DownloadList(
            self.tab_pages,
            downloader=self.downloader,
            storage=self.storage,
            on_add=self._add_download_dialog,
        )
        self.download_list.grid(row=0, column=0, sticky='nsew')

        self._tab_pages = {
            'channels': self.channel_list,
            'links': self.link_list,
            'downloads': self.download_list,
        }
        self.channel_list.tkraise()

        paned.add(left_frame, weight=1)

        self.right_paned = right_paned = ctk.CTkFrame(paned, fg_color=c['bg_secondary'])

        self.schedule_panel = SchedulePanel(
            right_paned, on_schedule_changed=self._on_schedule_changed,
            on_record_now=self._record_from_schedule_item,
            on_clear_recordings=self._clear_completed_recordings,
            on_link_added=lambda: self.link_list.load_links(self.storage.get_links()))
        self.schedule_panel.pack(side='bottom', fill='x', pady=(6, 0))

        self.recording_panel = RecordingPanel(right_paned, self.recorder)
        self.recording_panel.pack(fill='both', expand=True)
        self.recording_panel.on_states_changed = self._update_preview_recording_status

        paned.add(right_paned, weight=1)

        self.status_bar = StatusBar(self.root)
        self.status_bar.pack(fill='x', side='bottom')
        self.archive_panel = ArchivePanel(self.root, self._archive_download_added)
        self.qr_panel = QRSearchPanel(self.root, self.archive_panel.controller, self.storage,
                                      self._open_qr_result)
        self.news_download_rows = {}
        self.news_panel = NewsPanel(self.root, self.scheduler, self.archive_panel.controller,
                                    lambda _: None, self.schedule_panel.set_news_jobs,
                                    self._sync_news_downloads)
        self.schedule_panel.open_news_job = self.news_panel.open_scheduled
        self.schedule_panel.delete_news_job = self.news_panel.delete_scheduled

    def _sync_news_downloads(self, engine):
        from pathlib import Path
        from core.archive_controller import ArchiveDownload
        from core.tv_archive import ArchiveChannel, ArchiveRequest
        from core.tv_news import CHANNEL_NAMES, times

        shown = self.news_download_rows
        for job in engine.data.jobs:
            identity = job['id']
            old = shown.get(identity)
            active = engine.downloads.get(identity)
            start, end = times(job)
            terminal = job['state'] in {'Готово', 'Ошибка', 'Отменено', 'Частично'}
            eligible = (not job.get('hidden_download') and end is not None and
                        (active or terminal and (job.get('destination') == 'archive' or
                         ('destination' not in job and
                          (job.get('source_name') or 'в архивном каталоге' in job.get('error', '').casefold())))))
            if not eligible:
                if old:
                    self.download_list.remove_archive_row(old[1])
                    shown.pop(identity)
                continue
            attempt = job['attempts'][-1] if job['attempts'] else {}
            signature = active[0] if active else (job['state'], job.get('error'), attempt.get('path'))
            if old and (old[0] == signature or not active and old[1].status == job['state']
                        and old[1].error == job.get('error', '')):
                continue
            if old:
                self.download_list.remove_archive_row(old[1])
            if active:
                download = active[0]
            else:
                channel = ArchiveChannel(identity, job.get('source_name') or CHANNEL_NAMES[job['channel']])
                download = ArchiveDownload(ArchiveRequest(channel, start, end), Config.get_recordings_dir(),
                                           status=job['state'], error=job.get('error', ''))
                if attempt.get('path'):
                    download.output = Path(attempt['path'])
                    download.progress.percent = '100%'
            shown[identity] = signature, download

            def hide(item=job):
                item['hidden_download'] = True
                engine.data.save()

            def edit(item=job):
                replace = item if item['state'] in {'Ошибка', 'Отменено', 'Частично'} else None
                self.news_panel.edit(item, replacing=replace)

            self.download_list.add_archive_download(
                download, self._archive_download_count, lambda item=job: self.news_panel.retry(item),
                edit=edit, history=lambda item=job: self.news_panel.history(item), on_delete=hide)
            if active:
                self.workspace_tabs.flash('downloads')

    def _archive_download_added(self, job):
        self.download_list.add_archive_download(
            job, self._archive_download_count,
            lambda: self.archive_panel.controller.download(job.request, job.directory))
        self.workspace_tabs.flash('downloads')

    def _archive_download_count(self, count):
        self.workspace_tabs.set_label('downloads', f'Загрузки · {count}' if count else 'Загрузки')

    def _open_qr_result(self, provider, channel, point):
        self.archive_panel.prepare_playback(provider, channel, point)
        self.workspace_tabs.set('archive')

    def _on_workspace_changed(self, key):
        if key != 'archive':
            self.archive_panel.deactivate()
            self.archive_panel.pack_forget()
        if key != 'qr':
            self.qr_panel.pack_forget()
        if key != 'news':
            self.news_panel.active = False
            self.news_panel.pack_forget()
        if key in {'archive', 'qr', 'news'}:
            self.paned.pack_forget()
            self._hide_channel_preview()
            self.btn_toolbar_check.pack_forget()
            panel = {'archive': self.archive_panel, 'qr': self.qr_panel, 'news': self.news_panel}[key]
            panel.pack(fill='both', expand=True, padx=18, pady=(0, 10), before=self.status_bar)
            if key == 'archive':
                self.archive_panel.activate()
            elif key == 'qr':
                self.qr_panel.refresh_channels()
            else:
                self.news_panel.activate()
        else:
            self.paned.pack(fill='both', expand=True, padx=18, pady=(0, 10), before=self.status_bar)
            self._on_left_tab_changed('channels' if key == 'live' else key)

    def _refresh_data(self):
        self.channel_list.load_channels(self.storage.get_channels())
        self.link_list.load_links(self.storage.get_links())
        self.download_list.load_downloads(self.storage.get_downloads())
        self.schedule_panel.refresh()

    def _add_download_dialog(self):
        show_add_download_dialog(self.root, self.colors, self.storage, self.downloader,
                                  on_added=lambda: self.workspace_tabs.set('downloads'))

    def _check_all_channels(self):
        self.channel_list.check_all()

    def _toolbar_check_all(self):
        key = self.workspace_tabs.get()
        if key == 'links':
            self.link_list.load_links(self.storage.get_links())
        else:
            self.channel_list.check_all()

    def _on_left_tab_changed(self, key: str):
        page = self._tab_pages.get(key)
        if page is not None:
            page.tkraise()
        if key == 'downloads':
            self._hide_channel_preview()
            self.btn_toolbar_check.pack_forget()
        else:
            if not self.btn_toolbar_check.winfo_manager():
                self.btn_toolbar_check.pack(side='right', padx=(6, 0))
            self.btn_toolbar_check.configure(
                text="Обновить статусы ссылок" if key == 'links' else "Проверить доступность")

        # "Загрузки" архитектурно не связаны ни с планировщиком, ни с
        # активными записями (core/downloader.py не пересекается с
        # core/scheduler.py/core/recorder.py) — на этой вкладке правая
        # панель просто отъедала бы ширину у строк загрузок без всякой
        # пользы. На Каналах и Ссылках планировщик реально работает — оба
        # равноправные source_type в core/scheduler.py, панель там уместна
        # и остаётся.
        right_visible = str(self.right_paned) in self.paned.panes()
        if key == 'downloads' and right_visible:
            self.paned.forget(self.right_paned)
        elif key != 'downloads' and not right_visible:
            self.paned.add(self.right_paned, weight=1)

    def _on_source_select(self, source_type: str, name: str):
        # Клик по строке в списке слева (канал или ссылка) синхронизирует
        # форму планировщика справа — остаётся только ввести время (см.
        # SchedulePanel.preselect_source). Раньше клик по списку ничего не
        # делал для планировщика, канал/ссылку приходилось выбирать заново
        # вручную в его собственном выпадающем списке.
        logger.info(f"Выбран {'канал' if source_type == 'channel' else 'ссылка'}: {name}")
        self.schedule_panel.preselect_source(source_type, name)

    def _update_preview_recording_status(self, states):
        self.preview_panel.update_recording_status(states)

    def _hide_channel_preview(self):
        self.preview_panel.clear()
        self.preview_panel.pack_forget()

    def _show_channel_preview(self, name: str, url: str, headers: Optional[Dict] = None,
                               audio_url: Optional[str] = None):
        self.preview_panel.pack(fill='x', padx=4, pady=(4, 0), before=self.tab_pages)
        self.preview_panel.show(name, url, headers, audio_url)
        self._update_preview_recording_status(self.recording_panel.channel_states)

    def _on_schedule_changed(self):
        self.scheduler.reload_schedules()

    def _clear_completed_recordings(self):
        self.recorder.remove_completed_tasks()
        self.recording_panel.refresh()

    def _record_channel_now(self, name: str, channel: Dict, *, r24_window=None):
        """Мгновенная запись выбранного канала по кнопке записи у канала"""
        if name in self._starting_channels or self.recorder.find_active_task_id(name):
            return
        reserves = []
        if name == 'Россия 24 · RUTUBE' and channel.get('live_page') and r24_window is None:
            from core.r24_recovery import RESERVES
            by_name = {item['name']: item for item in self.storage.get_channels()}
            if all(reserve in by_name and reserve not in self._starting_channels
                   and not self.recorder.find_active_task_id(reserve) for reserve in RESERVES):
                r24_window = (datetime.now(), None)
                reserves = [by_name[reserve] for reserve in RESERVES]
        output = str(self.recorder.build_output_path(name))
        self._starting_channels.add(name)
        self.recording_panel.set_channel_connecting(name, True)
        self.channel_list.set_record_starting(name, True)

        def start():
            try:
                page = channel.get('live_page')
                refresh = (lambda: resolve_link(page, timeout=8)) if page else None
                info = refresh() if refresh else None
                if info is not None and (not info.ok or not info.video_url or info.audio_url):
                    if r24_window is None:
                        raise RuntimeError('Не удалось получить прямой поток со страницы эфира')
                    # The group stays active while the public page is temporarily unavailable.
                    info = None
                task_id = self.recorder.start_recording(
                    name, info.video_url if info else channel['url'], output, source="manual", channel_id=channel.get('id'),
                    on_complete=self._on_record_complete,
                    audio_url=channel.get('audio_url'),
                    extra_headers=info.headers if info else self.recorder.channel_headers(channel),
                    refresh_live_source=refresh, r24_window=r24_window,
                    is_live_channel=True, expect_audio=channel.get('expect_audio', True),
                )
                if task_id:
                    logger.info(f"Начата мгновенная запись: {name} (task: {task_id})")
            except Exception:
                logger.exception("Ошибка запуска записи канала %s", name)
                self.root.after(0, lambda: self.recording_panel.show_notice(
                    f'Не удалось запустить запись «{name}». Подробности в журнале.', 'red'))
            finally:
                self.root.after(0, finish_start)

        def finish_start():
            self._starting_channels.discard(name)
            self.recording_panel.set_channel_connecting(name, False)
            self.channel_list.set_record_starting(name, False)

        for reserve in reserves:
            self._record_channel_now(reserve['name'], reserve, r24_window=r24_window)
        threading.Thread(target=start, daemon=True).start()

    def _record_link_now(self, name: str, link: Dict, stop_after: Optional[float] = None,
                          seek_seconds: Optional[float] = None):
        """Мгновенная запись вручную добавленной ссылки: сперва разбираем её
        через yt-dlp/HTML-скрейп/скрытый браузер-снифф (core/link_resolver.py)
        в поисках прямого потока — если находится, копируем его как обычно.
        Если нет (link_resolver уже перепробовал всё автоматическое) —
        последний рубеж: настоящее видимое окно браузера и запись самого
        экрана под ним (core/screen_capture.py), тем же способом, что раньше
        требовал отдельно добавлять ссылку во вкладку "Браузер" — теперь это
        происходит само, без второй ручной попытки.
        stop_after — секунды, через сколько остановить запись самим (длина
        фрагмента из диалога добавления, а не время по часам); None — не
        останавливать, ждать ручной остановки.
        seek_seconds — позиция в САМОМ ролике, с которой начать (поле "С:"),
        а не задержка перед стартом — работает только для прямого потока
        (core/recorder.py передаёт её ffmpeg как -ss перед -i); запись через
        браузер (screen-capture фолбэк) не умеет перематывать открывшуюся
        страницу и просто пишет с того места, с которого сама начнёт
        воспроизведение."""
        page = link.get('url', '').rstrip('/')
        if name == 'Россия 24 · RUTUBE' and page and not (stop_after or seek_seconds):
            channel = next((item for item in self.storage.get_channels()
                            if item.get('name') == name and item.get('live_page', '').rstrip('/') == page), None)
            if channel:
                self._record_channel_now(name, channel)
                return
        output = str(self.recorder.build_output_path(name))
        clip_end_seconds = (seek_seconds or 0) + stop_after if stop_after else None
        clip_range_text = None
        if seek_seconds:
            end_label = format_clip_time(clip_end_seconds) if clip_end_seconds else '…'
            clip_range_text = f"{format_clip_time(seek_seconds)}–{end_label}"

        # Скорость ускоренного воспроизведения для резервной записи экрана
        # (когда не помог ни прямой поток, ни sniff — см. ниже) — реальное
        # экранное время короче содержимого ролика в это же число раз,
        # ffmpeg потом растягивает файл обратно (core/screen_capture.py:
        # build_timestretch_cmd). Смысла ускорять короткие фрагменты нет
        # (запас на открытие окна/старт плеера тот же, а качество только
        # хуже) — включаем только когда реально стоит недёшево прождать:
        # цель — уложиться примерно в 75 секунд экранного времени, но не
        # больше x8 (на такой скорости звук/картинка у части плееров уже
        # разваливаются).
        browser_speed_factor = None
        if stop_after and stop_after > 90:
            browser_speed_factor = min(8, max(1, round(stop_after / 75)))
            if browser_speed_factor <= 1:
                browser_speed_factor = None

        def start():
            record_started = time.time()
            used_browser_fallback = False
            used_speed_factor = None
            # Пока resolve_link() (ниже) ищет прямой поток, строка ссылки
            # молчит — на тяжёлых сайтах (otr-online.ru, tass.ru) это может
            # занять до минуты, и непонятно, работает приложение или зависло.
            # Снимаем индикатор в finally — то есть как только определится
            # итог (прямая запись, браузер или ошибка), а не раньше.
            self.root.after(0, lambda: self.link_list.set_row_resolving(name, True))

            def on_task_complete(success, channel_name, output_path, ended_early=False,
                                 result_status='completed'):
                # Раньше по завершении мгновенной записи ссылки не было
                # вообще никакой видимой пользователю обратной связи (только
                # лог) — планировщик (core/scheduler.py) шлёт уведомления
                # для расписания, а этот, ручной, путь — нет. По просьбе:
                # итог (сколько реально писали, и какой фрагмент ролика,
                # если был seek) должен быть виден, а не только в логе.
                self._on_record_complete(success, channel_name, output_path, ended_early, result_status)
                elapsed = time.time() - record_started
                if result_status == 'partial':
                    self.notifier.send("⚠️ Запись сохранена частично", f"{channel_name}\n{output_path}")
                elif result_status == 'processing_error':
                    self.notifier.send("❌ Ошибка обработки записи", channel_name)
                elif success:
                    body = f"Длительность записи: {_format_human_duration(elapsed)}"
                    if clip_range_text and not used_browser_fallback:
                        body = f"Фрагмент {clip_range_text}\n{body}"
                    if used_speed_factor:
                        body += f"\nЗапись экрана x{used_speed_factor:.0f} (резервный способ)"
                    self.notifier.send("✅ Запись завершена", f"{channel_name}\n{body}")
                else:
                    self.notifier.send("❌ Ошибка записи", channel_name)

            try:
                page = link.get('url', '')
                info = resolve_link(page)
                if info.ok:
                    refresh = (lambda: resolve_link(page, timeout=8)) if info.is_live and not info.audio_url else None
                    task_id = self.recorder.start_recording(
                        name, info.video_url, output, source="manual",
                        on_complete=on_task_complete, audio_url=info.audio_url,
                        extra_headers=info.headers, seek_seconds=seek_seconds,
                        clip_end_seconds=clip_end_seconds, duration_limit_seconds=stop_after,
                        is_live_channel=refresh is not None, refresh_live_source=refresh,
                        expected_duration_seconds=(stop_after if stop_after is not None else
                            max(0, info.duration-(seek_seconds or 0)) if info.duration is not None else None),
                    )
                    if task_id:
                        logger.info(f"Начата мгновенная запись ссылки: {name} (task: {task_id})")
                elif info.skip_browser_fallback:
                    # Источник заведомо не отдаст ничего полезного и через
                    # screen-capture (например tass.ru — тот же антибот
                    # экран, что и на прямом запросе, см.
                    # core/link_resolver.py:_resolve_tass) — показываем
                    # причину как есть, вместо того чтобы тратить время на
                    # открытие браузерного окна ради заведомо пустой записи.
                    logger.warning(f"'{name}': {info.error}")
                    self.root.after(0, lambda: messagebox.showerror(
                        "Не удалось записать", f"«{name}»:\n\n{info.error}", parent=self.root))
                    return
                else:
                    logger.warning(f"Прямой поток для '{name}' не найден ({info.error}) — пробуем через браузер")
                    used_browser_fallback = True
                    if seek_seconds:
                        logger.warning(f"Позиция С:{seek_seconds:.0f}с для '{name}' не будет учтена — "
                                        f"запись через браузер не умеет перематывать ролик")
                    open_url = info.player_url or link.get('player_url') or link.get('url', '')
                    task_id = self.recorder.start_browser_recording(
                        name, open_url, output, source="manual",
                        on_complete=on_task_complete, speed_factor=browser_speed_factor,
                    )
                    if task_id:
                        # start_browser_recording уже дождался (синхронно)
                        # подтверждения от страницы, что ускорение реально
                        # применилось (см. core/recorder.py:
                        # _wait_for_speed_confirmation) — если видео не
                        # нашлось (например, чужой iframe), task.speed_factor
                        # там уже сброшен в None. Берём АКТУАЛЬНОЕ значение
                        # оттуда, а не свою исходную заявку browser_speed_factor —
                        # иначе таймер остановки ниже посчитал бы неправильную
                        # (заниженную в browser_speed_factor раз) паузу для
                        # записи, которая на самом деле идёт в обычном темпе.
                        confirmed_task = self.recorder.tasks.get(task_id)
                        used_speed_factor = confirmed_task.speed_factor if confirmed_task else None
                        logger.info(f"Начата запись экрана (браузер) для ссылки: {name} (task: {task_id})"
                                    + (f", ускорено x{used_speed_factor:.0f}" if used_speed_factor else ""))
                        if seek_seconds:
                            self.root.after(0, lambda: messagebox.showwarning(
                                "Внимание",
                                f"Прямую ссылку на поток для «{name}» получить не удалось — запись пошла через "
                                f"окно браузера.\nПеремотка на {format_clip_time(seek_seconds)} в этом режиме не "
                                f"поддерживается — пишется с той позиции, с которой сама начнёт воспроизведение "
                                f"страница.", parent=self.root))
                    else:
                        self.root.after(0, lambda: messagebox.showerror(
                            "Ошибка", f"Не удалось начать запись «{name}» ни напрямую, ни через браузер.\nПроверьте лог."))
                        return
                if task_id and stop_after:
                    # На ускоренном воспроизведении экранное время короче
                    # содержимого в browser_speed_factor раз — ждать полный
                    # stop_after по часам означало бы записать в
                    # browser_speed_factor раз БОЛЬШЕ содержимого, чем просили.
                    wall_clock_stop = stop_after / used_speed_factor if used_speed_factor else stop_after
                    self.recorder.schedule_stop(task_id, wall_clock_stop)
            finally:
                self.root.after(0, lambda: self.link_list.set_row_resolving(name, False))

        threading.Thread(target=start, daemon=True).start()

    def _record_from_schedule_item(self, source_type: str, name: str, target: Dict):
        """Кнопка "Сейчас" в планировщике — запись выбранной строки не по
        времени, а сразу, вручную."""
        if source_type == 'link':
            self._record_link_now(name, target)
        else:
            self._record_channel_now(name, target)

    def _on_record_complete(self, success: bool, channel_name: str, output_path: str,
                            ended_early: bool = False, result_status: str = 'completed'):
        if result_status == 'partial':
            logger.warning(f"Запись сохранена частично: {channel_name} → {output_path}")
        elif result_status == 'processing_error':
            logger.error(f"Ошибка обработки записи: {channel_name} → {output_path}")
        elif success and ended_early:
            logger.warning(f"Запись завершена раньше срока (источник закончился сам): {channel_name} → {output_path}")
        elif success:
            logger.info(f"Запись завершена: {channel_name} → {output_path}")
        else:
            logger.error(f"Ошибка записи: {channel_name}")

    def _delete_channel(self, name: str):
        if messagebox.askyesno("Удалить канал", f"Удалить канал «{name}» из списка?\nЭто не затронет уже сделанные записи.",
                                parent=self.root):
            self.storage.delete_channel(name)
            self._refresh_data()

    def _delete_link(self, name: str):
        if messagebox.askyesno("Удалить ссылку", f"Удалить «{name}» из списка?\nЭто не затронет уже сделанные записи.",
                                parent=self.root):
            self.storage.delete_link(name)
            self._refresh_data()

    def _delete_all_links(self):
        links = self.storage.get_links()
        if not links:
            return
        if messagebox.askyesno(
                "Очистить ссылки",
                "Удалить все ссылки из списка?\nЭто не затронет уже сделанные записи и загрузки.",
                parent=self.root):
            self.storage.delete_all_links()
            self._refresh_data()

    def _create_dialog(self, title: str, geo: str):
        # geo retained for callers; pages use the existing window's dimensions.
        page = self.root._page_host.open(title)
        return page.body

    def _add_channel_dialog(self):
        c = self.colors
        dialog = self._create_dialog("Добавить канал", "460x400")
        fields = {}

        body = ctk.CTkFrame(dialog, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=20, pady=20)
        body.columnconfigure(1, weight=1)

        labels = ["Название:", "URL потока:", "Логотип (URL):", "Тип:"]
        keys = ['name', 'url', 'logo', 'type']
        types = ['entry', 'entry', 'entry', 'option']
        values = ['', '', '', 'iptv']
        options = [None, None, None, ['iptv', 'youtube', 'vk', 'rutube', 'rtmp']]

        for i, (label, key, t, val, opts) in enumerate(zip(labels, keys, types, values, options)):
            ctk.CTkLabel(body, text=label, text_color=c['text_secondary']).grid(
                row=i, column=0, padx=(0, 12), pady=8, sticky='w')
            if t == 'entry':
                fields[key] = ctk.CTkEntry(body, height=32, corner_radius=Config.RADIUS_SM,
                                            fg_color=c['bg_primary'], border_color=c['border'],
                                            text_color=c['text_primary'])
                fields[key].grid(row=i, column=1, pady=8, sticky='ew')
                bind_cyrillic_layout_shortcuts(fields[key])
            elif t == 'option':
                var = tk.StringVar(value=val)
                fields[key] = var
                ctk.CTkOptionMenu(body, values=opts, variable=var, height=32,
                                  corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
                                  button_color=c['bg_tertiary'], button_hover_color=c['bg_hover'],
                                  text_color=c['text_primary']).grid(row=i, column=1, pady=8, sticky='ew')

        def save():
            channel = {
                'name': fields['name'].get().strip(),
                'url': fields['url'].get().strip(),
                'logo_url': fields['logo'].get().strip(),
                'type': fields['type'].get(),
                'alt_urls': []
            }
            if channel['name'] and channel['url']:
                self.storage.save_channel(channel)
                self._refresh_data()
                dialog._inline_page.destroy()
            else:
                messagebox.showwarning("Внимание", "Заполните название и URL", parent=dialog)

        ctk.CTkButton(body, text="Сохранить", command=save, height=36, corner_radius=Config.RADIUS_SM,
                      fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text']
                      ).grid(row=len(labels), column=0, columnspan=2, pady=(16, 0), sticky='ew')

    def _edit_channel_dialog(self, name: str, channel: Dict):
        c = self.colors
        dialog = self._create_dialog(f"Редактировать: {name}", "460x340")
        fields = {}

        body = ctk.CTkFrame(dialog, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=20, pady=20)
        body.columnconfigure(1, weight=1)

        labels = ["Название:", "URL потока:", "Логотип (URL):", "Тип:"]
        keys = ['name', 'url', 'logo', 'type']
        vals = [channel.get('name', ''), channel.get('url', ''), channel.get('logo_url', ''), channel.get('type', 'iptv')]

        for i, (label, key, val) in enumerate(zip(labels, keys, vals)):
            ctk.CTkLabel(body, text=label, text_color=c['text_secondary']).grid(
                row=i, column=0, padx=(0, 12), pady=8, sticky='w')
            if key == 'type':
                var = tk.StringVar(value=val)
                fields[key] = var
                ctk.CTkOptionMenu(body, values=['iptv', 'youtube', 'vk', 'rutube', 'rtmp'], variable=var,
                                  height=32, corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
                                  button_color=c['bg_tertiary'], button_hover_color=c['bg_hover'],
                                  text_color=c['text_primary']).grid(row=i, column=1, pady=8, sticky='ew')
            else:
                fields[key] = ctk.CTkEntry(body, height=32, corner_radius=Config.RADIUS_SM,
                                            fg_color=c['bg_primary'], border_color=c['border'],
                                            text_color=c['text_primary'])
                fields[key].insert(0, val)
                fields[key].grid(row=i, column=1, pady=8, sticky='ew')
                bind_cyrillic_layout_shortcuts(fields[key])

        def save():
            updated = {**channel,
                'name': fields['name'].get().strip(),
                'url': fields['url'].get().strip(),
                'logo_url': fields['logo'].get().strip(),
                'type': fields['type'].get(),
            }
            if updated['name'] and updated['url']:
                if updated['url'] != channel.get('url'):
                    updated['preferred_url'] = updated['url']
                    updated['audio_url'] = None
                self.storage.save_channel(updated)
                self._refresh_data()
                dialog._inline_page.destroy()
            else:
                messagebox.showwarning("Внимание", "Заполните название и URL", parent=dialog)

        ctk.CTkButton(body, text="Сохранить", command=save, height=36, corner_radius=Config.RADIUS_SM,
                      fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text']
                      ).grid(row=len(labels), column=0, columnspan=2, pady=(16, 0), sticky='ew')

    LINK_TYPE_OPTIONS = ['Авто', 'youtube', 'vk', 'rutube', 'twitch', '1tv', 'other']

    def _add_link_dialog(self):
        c = self.colors
        dialog = self._create_dialog("Добавить ссылку", "480x430")
        fields = {}

        body = ctk.CTkFrame(dialog, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=20, pady=20)
        body.columnconfigure(1, weight=1)

        ctk.CTkLabel(body, text="Ссылка:", text_color=c['text_secondary']).grid(
            row=0, column=0, padx=(0, 12), pady=8, sticky='w')
        url_var = tk.StringVar()
        fields['url'] = ctk.CTkEntry(body, textvariable=url_var, height=32, corner_radius=Config.RADIUS_SM,
                                      placeholder_text="https://www.youtube.com/watch?v=…",
                                      fg_color=c['bg_primary'], border_color=c['border'],
                                      text_color=c['text_primary'])
        fields['url'].grid(row=0, column=1, pady=8, sticky='ew')
        bind_cyrillic_layout_shortcuts(fields['url'])

        ctk.CTkLabel(body, text="Название:", text_color=c['text_secondary']).grid(
            row=1, column=0, padx=(0, 12), pady=8, sticky='w')
        name_var = tk.StringVar()
        fields['name'] = ctk.CTkEntry(body, textvariable=name_var, height=32, corner_radius=Config.RADIUS_SM,
                                       placeholder_text="Определится по ссылке автоматически",
                                       fg_color=c['bg_primary'], border_color=c['border'],
                                       text_color=c['text_primary'])
        fields['name'].grid(row=1, column=1, pady=8, sticky='ew')
        bind_cyrillic_layout_shortcuts(fields['name'])

        ctk.CTkLabel(body, text="Тип:", text_color=c['text_secondary']).grid(
            row=2, column=0, padx=(0, 12), pady=8, sticky='w')
        type_var = tk.StringVar(value='Авто')
        ctk.CTkOptionMenu(body, values=self.LINK_TYPE_OPTIONS, variable=type_var, height=32,
                          corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
                          button_color=c['bg_tertiary'], button_hover_color=c['bg_hover'],
                          text_color=c['text_primary']).grid(row=2, column=1, pady=8, sticky='ew')

        hint_frame = ctk.CTkFrame(body, fg_color='transparent')
        hint_frame.grid(row=3, column=0, columnspan=2, sticky='w', pady=(4, 0))
        hint = ctk.CTkLabel(hint_frame, text="", font=ctk.CTkFont(size=10), text_color=c['text_muted'],
                             justify='left', wraplength=430)
        hint.pack(anchor='w')
        # Прямую ссылку на поток получить не всегда возможно (видео
        # рисуется JS-ом на странице, сайт отдаёт стаб анти-бот системе и
        # т.п.) — тут ничего не "доразвить", HTTP-запросом такое в
        # принципе не пройти. Единственный рабочий вариант для таких
        # сайтов — режим "Браузер" (открывается настоящий движок и
        # пишется экран), поэтому вместо тихого "недоступно" сразу
        # предлагаем переключиться, не заставляя вбивать ссылку заново.
        # --- Запись сразу по хронометражу ролика: это не расписание по
        # часам (ссылка не привязана к календарной дате/времени эфира) —
        # "С:"/"До:" здесь означают положение в САМОМ ролике в формате
        # чч:мм:сс (00:00:00 — его начало), а не время на часах. "С:" — реальный
        # seek (ffmpeg -ss, см. core/recorder.py), не просто вычитается для
        # длины записи. По умолчанию — весь ролик целиком (0:00 до его
        # настоящей длительности, как только она определится); можно
        # указать вручную и "С:", и более короткое "До:", чтобы вырезать
        # конкретный фрагмент. При включении запись стартует сразу же, без
        # ожидания какого-либо расписания.
        schedule_var = tk.BooleanVar(value=True)
        schedule_check = ctk.CTkCheckBox(body, text="Начать запись сразу же", variable=schedule_var,
                                          fg_color=c['accent'], hover_color=c['accent_hover'],
                                          text_color=c['text_primary'], border_color=c['border'],
                                          command=lambda: toggle_schedule_fields())
        schedule_check.grid(row=4, column=0, columnspan=2, sticky='w', pady=(10, 4))

        time_frame = ctk.CTkFrame(body, fg_color='transparent')
        time_frame.grid(row=5, column=0, columnspan=2, sticky='w', pady=4)
        ctk.CTkLabel(time_frame, text="С:", text_color=c['text_secondary']).pack(side='left')
        start_entry = TimeEntry(time_frame, width=94, height=30, corner_radius=Config.RADIUS_SM,
                                 fg_color=c['bg_primary'], border_color=c['border'], text_color=c['text_primary'])
        start_entry.pack(side='left', padx=6)
        ctk.CTkLabel(time_frame, text="До:", text_color=c['text_secondary']).pack(side='left', padx=(10, 0))
        end_entry = TimeEntry(time_frame, width=94, height=30, corner_radius=Config.RADIUS_SM,
                               fg_color=c['bg_primary'], border_color=c['border'], text_color=c['text_primary'])
        end_entry.pack(side='left', padx=6)
        ctk.CTkLabel(time_frame, text="чч:мм:сс — позиция в ролике", font=ctk.CTkFont(size=10),
                     text_color=c['text_muted']).pack(side='left', padx=(10, 0))
        start_entry.set_time('00:00:00')
        end_entry.set_time('')

        def toggle_schedule_fields():
            state = 'normal' if schedule_var.get() else 'disabled'
            start_entry.configure(state=state)
            end_entry.configure(state=state)

        # Название вводили руками — не перетирать его автоопределением,
        # даже если оно ещё выполняется в фоне и придёт позже.
        name_touched = {'value': False}
        fields['name'].bind('<Key>', lambda e: name_touched.__setitem__('value', True))

        # TimeEntry показывает "До:" только с точностью до секунды, а
        # реальная длительность может быть, например, 83.968 сек — если по
        # округлённому до минуты значению ставить таймер остановки, запись
        # обрежется на десятки секунд раньше конца ролика. Поэтому точную
        # длительность храним отдельно и используем её при сохранении, если
        # пользователь сам не трогал поле "До:".
        end_touched = {'value': False}
        end_entry.bind('<Key>', lambda e: end_touched.__setitem__('value', True))
        resolved_duration = {'value': None}

        detect_generation = {'id': 0}
        debounce = {'after_id': None}

        def on_url_change(*_):
            if debounce['after_id']:
                dialog._inline_page.after_cancel(debounce['after_id'])
            # Не дёргаем yt-dlp на каждое нажатие при ручном наборе ссылки —
            # ждём короткую паузу после последнего изменения поля.
            debounce['after_id'] = dialog._inline_page.after(600, start_detection)

        def start_detection():
            url = url_var.get().strip()
            if not url:
                hint.configure(text="")
                return
            # Тип — сразу и без сети, просто по домену.
            guessed = guess_type(url)
            if guessed != 'other':
                type_var.set(guessed)

            detect_generation['id'] += 1
            my_generation = detect_generation['id']
            hint.configure(text="Определяем название, тип и длительность…")

            def resolve_async():
                info = resolve_link(url)

                def apply():
                    # Пока резолвили — ссылку могли уже поменять на другую.
                    if my_generation != detect_generation['id']:
                        return
                    if not info.ok:
                        # Прямую ссылку получить не удалось — обычно потому,
                        # что видео рисуется JS-ом или сайт отдаёт анти-бот
                        # заглушку, а это HTTP-запросом принципиально не
                        # обойти. Ссылка всё равно сохранится и запись всё
                        # равно сработает — просто вместо копирования потока
                        # автоматически откроется настоящее окно браузера и
                        # запишется сам экран под ним (см. _record_link_now).
                        if not name_touched['value'] and info.title:
                            name_var.set(info.title)
                        resolved_duration['value'] = None
                        if not end_touched['value']:
                            end_entry.set_time('')
                        hint.configure(text=f"Не удалось получить прямую ссылку: {info.error}\n"
                                             f"Запись всё равно сработает — автоматически через окно браузера.")
                        return
                    if not name_touched['value'] and info.title:
                        name_var.set(info.title)

                    # "До:" — фактическая длительность самого ролика (не
                    # время на часах): по умолчанию пишем его целиком. Для
                    # эфира без известной длительности оставляем поле
                    # пустым — пусть человек сам решит, сколько писать,
                    # а не гадаем случайным числом.
                    if info.duration:
                        resolved_duration['value'] = info.duration
                        if not end_touched['value']:
                            end_entry.set_time(format_clip_time(info.duration))
                        minutes = int(info.duration // 60)
                        hint.configure(text=f"Определено: длительность ролика ~{minutes} мин")
                    else:
                        resolved_duration['value'] = None
                        if not end_touched['value']:
                            end_entry.set_time('')
                        hint.configure(text="Определено: прямой эфир (длительность неизвестна — "
                                             "укажите «До:» сами, либо оставьте пустым, чтобы писать "
                                             "до ручной остановки)")

                dialog._inline_page.after(0, apply)

            threading.Thread(target=resolve_async, daemon=True).start()

        url_var.trace_add('write', on_url_change)

        def save():
            url = url_var.get().strip()
            name = name_var.get().strip()
            if not url:
                messagebox.showwarning("Внимание", "Вставьте ссылку", parent=dialog)
                return
            link_type = type_var.get()
            if link_type == 'Авто':
                link_type = guess_type(url)

            do_schedule = schedule_var.get()
            start = start_entry.get().strip()
            end = end_entry.get().strip()

            start_seconds = parse_clip_time(start)
            if do_schedule and start_seconds is None:
                messagebox.showwarning(
                    "Внимание", "«С:» должно быть в формате ЧЧ:ММ:СС", parent=dialog)
                return
            start_seconds = start_seconds or 0
            # Реальный seek в сам ролик (ffmpeg -ss перед -i, см.
            # core/recorder.py) — раньше "С:" только вычиталось из "До:" для
            # длины записи, а сама запись всегда стартовала с начала ролика.
            seek_seconds = float(start_seconds) if do_schedule and start_seconds > 0 else None

            duration_seconds = None
            if do_schedule and end:
                # Поле "До:" — если пользователь его не трогал, используем
                # точную длительность ролика (секунды) как верхнюю границу
                # таймера остановки; сама запись всё равно завершится раньше
                # по концу потока, если seek_seconds > 0.
                if not end_touched['value'] and resolved_duration['value']:
                    duration_seconds = resolved_duration['value']
                else:
                    end_seconds = parse_clip_time(end)
                    if end_seconds is None:
                        messagebox.showwarning(
                            "Внимание", "«До:» должно быть в формате ЧЧ:ММ:СС (позиция в ролике), "
                                         "либо оставьте поле пустым, чтобы писать до ручной остановки", parent=dialog)
                        return
                    duration_seconds = end_seconds - start_seconds
                    if duration_seconds <= 0:
                        messagebox.showwarning(
                            "Внимание", "«До:» должно быть позже «С:»", parent=dialog)
                        return

            def finish(display_name: str):
                # Сохраняем в "Мои ссылки" независимо от того, удалось ли
                # получить прямой поток — неудачные просто помечаются как
                # идущие через браузер в списке (см. LinkList._resolve_row);
                # запись сама разберётся с этим при старте (см. _record_link_now).
                link = {'name': display_name, 'url': url, 'type': link_type}
                self.storage.save_link(link)
                self.root.after(0, self._refresh_data)
                if do_schedule:
                    # Не расписание по часам — ссылка стартует записью
                    # сразу же, "До:" (если задано) лишь ограничивает её
                    # длительность, "С:" — позиция начала в самом ролике.
                    self.root.after(0, lambda: self._record_link_now(
                        display_name, link, stop_after=duration_seconds, seek_seconds=seek_seconds))

            # Сохраняем СРАЗУ, даже если название ещё не определилось (тогда
            # временно используем саму ссылку как имя) — раньше при пустом
            # названии диалог закрывался мгновенно, а сама запись в "Мои
            # ссылки" появлялась только после ОТДЕЛЬНОГО повторного
            # resolve_link в фоне, который для некоторых сайтов (например
            # otr-online.ru) может идти почти минуту — с точки зрения
            # пользователя ссылка будто "пропадала в никуда" без всякой
            # обратной связи. Теперь строка появляется в списке мгновенно,
            # а название уточняется на месте (переименованием), когда
            # (и если) домоется настоящее — так же, как уже устроено в
            # "Загрузки" (строка сразу же в статусе "resolving").
            initial_name = name or url
            finish(initial_name)
            dialog._inline_page.destroy()

            if not name:
                def resolve_and_rename():
                    info = resolve_link(url, allow_tass_browser=False, allow_browser_sniff=False)
                    if info.ok and info.title and info.title != initial_name:
                        current = next((item for item in self.storage.get_links()
                                        if item.get('name') == initial_name and item.get('url') == url), None)
                        if current:
                            self.storage.save_link({**current, 'name': info.title})
                        self.root.after(0, self._refresh_data)

                threading.Thread(target=resolve_and_rename, daemon=True).start()

        ctk.CTkButton(body, text="Сохранить", command=save, height=36, corner_radius=Config.RADIUS_SM,
                      fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text']
                      ).grid(row=6, column=0, columnspan=2, pady=(16, 0), sticky='ew')

    def _edit_link_dialog(self, name: str, link: Dict):
        c = self.colors
        dialog = self._create_dialog(f"Редактировать: {name}", "480x260")
        fields = {}

        body = ctk.CTkFrame(dialog, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=20, pady=20)
        body.columnconfigure(1, weight=1)

        ctk.CTkLabel(body, text="Название:", text_color=c['text_secondary']).grid(
            row=0, column=0, padx=(0, 12), pady=8, sticky='w')
        fields['name'] = ctk.CTkEntry(body, height=32, corner_radius=Config.RADIUS_SM,
                                       fg_color=c['bg_primary'], border_color=c['border'],
                                       text_color=c['text_primary'])
        fields['name'].insert(0, link.get('name', ''))
        fields['name'].grid(row=0, column=1, pady=8, sticky='ew')
        bind_cyrillic_layout_shortcuts(fields['name'])

        ctk.CTkLabel(body, text="Ссылка:", text_color=c['text_secondary']).grid(
            row=1, column=0, padx=(0, 12), pady=8, sticky='w')
        fields['url'] = ctk.CTkEntry(body, height=32, corner_radius=Config.RADIUS_SM,
                                      fg_color=c['bg_primary'], border_color=c['border'],
                                      text_color=c['text_primary'])
        fields['url'].insert(0, link.get('url', ''))
        fields['url'].grid(row=1, column=1, pady=8, sticky='ew')
        bind_cyrillic_layout_shortcuts(fields['url'])

        ctk.CTkLabel(body, text="Тип:", text_color=c['text_secondary']).grid(
            row=2, column=0, padx=(0, 12), pady=8, sticky='w')
        type_var = tk.StringVar(value=link.get('type', 'other'))
        ctk.CTkOptionMenu(body, values=self.LINK_TYPE_OPTIONS[1:], variable=type_var, height=32,
                          corner_radius=Config.RADIUS_SM, fg_color=c['bg_primary'],
                          button_color=c['bg_tertiary'], button_hover_color=c['bg_hover'],
                          text_color=c['text_primary']).grid(row=2, column=1, pady=8, sticky='ew')

        def save():
            updated = {**link,
                'name': fields['name'].get().strip(),
                'url': fields['url'].get().strip(),
                'type': type_var.get(),
            }
            if updated['name'] and updated['url']:
                self.storage.save_link(updated)
                self._refresh_data()
                dialog._inline_page.destroy()
            else:
                messagebox.showwarning("Внимание", "Заполните название и ссылку", parent=dialog)

        ctk.CTkButton(body, text="Сохранить", command=save, height=36, corner_radius=Config.RADIUS_SM,
                      fg_color=c['accent'], hover_color=c['accent_hover'], text_color=c['accent_text']
                      ).grid(row=3, column=0, columnspan=2, pady=(16, 0), sticky='ew')

    def _show_settings(self):
        c = self.colors
        dialog = self._create_dialog("Пути", "620x320")
        recordings_dir = tk.StringVar(value=str(Config.get_recordings_dir()))
        downloads_dir = tk.StringVar(value=str(Config.get_downloads_dir()))

        body = ctk.CTkFrame(dialog, fg_color='transparent')
        body.pack(fill='both', expand=True, padx=20, pady=20)
        body.columnconfigure(0, weight=1)

        def folder_row(label_text: str, variable: tk.StringVar):
            ctk.CTkLabel(body, text=label_text, text_color=c['text_secondary']).pack(anchor='w')
            entry = ctk.CTkEntry(body, textvariable=variable, height=32, corner_radius=Config.RADIUS_SM,
                                  fg_color=c['bg_primary'], border_color=c['border'],
                                  text_color=c['text_primary'], state='readonly')
            entry.pack(fill='x', pady=(8, 4))

            def choose_folder():
                selected = filedialog.askdirectory(parent=dialog, initialdir=variable.get())
                if selected:
                    variable.set(selected)

            ctk.CTkButton(body, text="Выбрать…", command=choose_folder, height=32, width=110,
                          corner_radius=Config.RADIUS_SM, fg_color=c['bg_tertiary'], hover_color=c['bg_hover'],
                          text_color=c['text_primary']).pack(anchor='w', pady=(0, 16))

        folder_row("Папка для записей:", recordings_dir)
        folder_row("Папка для загрузок:", downloads_dir)

        def save():
            try:
                Config.set_recordings_dir(recordings_dir.get())
                Config.set_downloads_dir(downloads_dir.get())
                logger.info(f"Recording folder changed to: {Config.get_recordings_dir()}")
                logger.info(f"Downloads folder changed to: {Config.get_downloads_dir()}")
                dialog._inline_page.destroy()
            except OSError as error:
                messagebox.showerror("Пути", f"Не удалось использовать папку:\n{error}", parent=dialog)

        ctk.CTkButton(body, text="Сохранить", command=save, height=32, width=90,
                      corner_radius=Config.RADIUS_SM, fg_color=c['accent'], hover_color=c['accent_hover'],
                      text_color=c['accent_text']).pack(anchor='e')

    def _show_about(self):
        c = self.colors
        dialog = self._create_dialog("TV Recorder — About / О программе", "660x560")

        shell = ctk.CTkFrame(dialog, fg_color='transparent')
        shell.pack(fill='both', expand=True, padx=28, pady=24)

        hero = ctk.CTkFrame(shell, fg_color=c['bg_primary'], corner_radius=18,
                            border_width=1, border_color=c['border'])
        hero.pack(fill='x')
        icon_tile = ctk.CTkFrame(hero, width=72, height=72, corner_radius=18,
                                 fg_color=c['bg_tertiary'])
        icon_tile.pack(side='left', padx=20, pady=20)
        icon_tile.pack_propagate(False)
        ctk.CTkLabel(icon_tile, text="", image=get_icon('tv', c['accent'], 38)).pack(expand=True)

        hero_copy = ctk.CTkFrame(hero, fg_color='transparent')
        hero_copy.pack(side='left', fill='x', expand=True, pady=20)
        ctk.CTkLabel(hero_copy, text="TV Recorder", font=ctk.CTkFont(size=24, weight='bold'),
                     text_color=c['text_primary']).pack(anchor='w')
        ctk.CTkLabel(hero_copy, text=f"Version {Config.APP_VERSION}  •  macOS",
                     font=ctk.CTkFont(size=11), text_color=c['text_secondary']).pack(anchor='w', pady=(3, 0))
        ctk.CTkLabel(hero_copy, text="Watch  •  Record  •  Download",
                     font=ctk.CTkFont(size=10, weight='bold'), text_color=c['accent']).pack(anchor='w', pady=(8, 0))

        language = ctk.CTkSegmentedButton(
            shell, values=['English', 'Русский'], height=34,
            fg_color=c['bg_primary'], selected_color=c['accent'], selected_hover_color=c['accent_hover'],
            unselected_color=c['bg_primary'], unselected_hover_color=c['bg_hover'],
            text_color=c['text_primary'])
        language.pack(fill='x', pady=(18, 12))

        copy = ctk.CTkTextbox(shell, height=250, corner_radius=14, fg_color=c['bg_primary'],
                              border_width=1, border_color=c['border'], text_color=c['text_primary'],
                              font=ctk.CTkFont(size=12), wrap='word', activate_scrollbars=True)
        copy.pack(fill='both', expand=True)

        texts = {
            'English': (
                "A desktop app for watching, recording and downloading TV and web streams.\n\n"
                "RELIABLE RECORDING\n"
                "Automatic reconnects, HLS segment retries and FFprobe validation help preserve recordings "
                "when a source becomes unstable.\n\n"
                "SOURCES & CREDITS\n"
                "Channel discovery may use the IPTVru playlist. FFmpeg powers playback and recording; "
                "yt-dlp helps resolve supported web video. Some logos come from source playlists and "
                "Wikimedia Commons.\n\n"
                "TV Recorder is an independent open-source project and is not affiliated with broadcasters "
                "or content providers."
            ),
            'Русский': (
                "Приложение для просмотра, записи и скачивания телевизионных и веб-потоков.\n\n"
                "НАДЁЖНАЯ ЗАПИСЬ\n"
                "Автопереподключение, повторы HLS-сегментов и проверка через FFprobe помогают сохранить "
                "запись при нестабильном источнике.\n\n"
                "ИСТОЧНИКИ И БЛАГОДАРНОСТИ\n"
                "Для поиска каналов может использоваться плейлист IPTVru. FFmpeg обеспечивает просмотр и "
                "запись, а yt-dlp помогает находить веб-видео. Часть логотипов получена из плейлистов и "
                "Wikimedia Commons.\n\n"
                "TV Recorder — независимый проект с открытым исходным кодом, не связанный с телеканалами "
                "или поставщиками контента."
            ),
        }

        def show_language(selected):
            copy.configure(state='normal')
            copy.delete('1.0', 'end')
            copy.insert('1.0', texts[selected])
            copy.configure(state='disabled')

        language.configure(command=show_language)
        language.set('English')
        show_language('English')

        actions = ctk.CTkFrame(shell, fg_color='transparent')
        actions.pack(fill='x', pady=(14, 0))
        ctk.CTkButton(actions, text="GitHub", image=get_icon('globe', c['text_primary'], 15),
                      command=lambda: webbrowser.open('https://github.com/sirdimitry/TV_recorder'),
                      height=36, width=120, corner_radius=Config.RADIUS_SM,
                      fg_color=c['bg_tertiary'], hover_color=c['bg_hover'],
                      text_color=c['text_primary']).pack(side='left')
        ctk.CTkButton(actions, text="Close / Закрыть", command=dialog._inline_page.destroy, height=36, width=150,
                      corner_radius=Config.RADIUS_SM, fg_color=c['accent'], hover_color=c['accent_hover'],
                      text_color=c['accent_text']).pack(side='right')

    def _start_background_checks(self):
        """Обновляет статус сети каждые пять секунд, не замедляя окно."""
        if self._network_monitor_running:
            return
        self._network_monitor_running = True

        def monitor():
            while self._network_monitor_running:
                result = (VPNManager.is_vpn_active(), NetworkMonitor.is_internet_available())
                while not self._network_results.empty():
                    try:
                        self._network_results.get_nowait()
                    except Empty:
                        break
                self._network_results.put(result)
                time.sleep(5)

        def refresh_status_bar():
            try:
                vpn_active, internet_available = self._network_results.get_nowait()
                self.recorder.network_status = {
                    'internet_available': internet_available, 'vpn_indicator': vpn_active,
                    'checked_at': datetime.now().astimezone().isoformat(timespec='milliseconds')}
                self.status_bar.update_vpn_status(vpn_active)
                now = time.monotonic()
                receiving_download = any(
                    task.status == 'downloading' and task.downloaded_bytes
                    and now - task.last_activity < 10
                    for task in self.downloader.get_all_downloads())
                self.status_bar.update_net_status(internet_available, receiving_download=receiving_download)
            except Empty:
                pass
            if self._network_monitor_running:
                self.root.after(500, refresh_status_bar)

        threading.Thread(target=monitor, daemon=True).start()
        self.root.after(0, refresh_status_bar)

    def _on_close(self):
        from gui.mini_player import MiniPlayer
        from gui.recording_monitor import RecordingMonitorWindow

        if self._closing:
            return
        self._closing = True
        self._network_monitor_running = False
        messagebox.cancel(self.root)
        self.root._page_host.close()
        self.root.title("TV Recorder — завершение…")
        RecordingMonitorWindow.close_if_open()
        self.news_panel.close()
        self.qr_panel.begin_shutdown()
        self.archive_panel.begin_shutdown()
        self.preview_panel.stop()
        self.scheduler.stop()
        self.download_list.begin_shutdown()

        finished = threading.Event()

        def shutdown():
            try:
                self.qr_panel.shutdown()
                self.archive_panel.controller.shutdown()
            except Exception:
                logger.exception('Ошибка при закрытии архива')
            try:
                MiniPlayer.stop_all()
                self.downloader.shutdown()
                self.recorder.stop_all()
                self.download_list.wait_for_persistence()
                self.storage.save_downloads([task.to_dict() for task in self.downloader.get_all_downloads()])
            except Exception:
                logger.exception("Ошибка при завершении приложения")
            finally:
                finished.set()

        threading.Thread(target=shutdown, daemon=True).start()

        def finish_when_ready():
            if finished.is_set():
                self.root.destroy()
            else:
                self.root.after(100, finish_when_ready)

        self.root.after(100, finish_when_ready)

    def run(self):
        logger.info("Приложение запущено")
        self.root.mainloop()
