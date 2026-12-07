"""Read-only presentation of durable recording history."""
from datetime import datetime

STATUS_LABELS = {
    'completed': 'Завершено', 'partial': 'Сохранено частично',
    'processing_error': 'Ошибка обработки', 'interrupted': 'Прервано закрытием приложения',
    'recording': 'Запись', 'paused': 'Пауза', 'connecting': 'Подключение',
    'reconnecting': 'Переподключение', 'retrying': 'Восстановление',
    'finalizing': 'Завершение файла', 'history_error': 'Ошибка истории',
}
EVENT_LABELS = {
    'started': 'Начало записи', 'connection_state': 'Состояние потока',
    'stalled': 'Поток перестал продвигаться', 'part_started': 'Начало новой части',
    'part_finished': 'Часть сохранена и проверена', 'retry_scheduled': 'Повтор запланирован',
    'paused': 'Пауза: эфир пропускается', 'resumed': 'Продолжение после паузы',
    'stop_requested': 'Запрошена остановка', 'shutdown': 'Выход из приложения',
    'completed': 'Запись завершена', 'interrupted': 'Аварийное завершение',
    'parts_merge_started': 'Автоматическая сборка итогового файла',
    'parts_merge_failed': 'Не удалось автоматически объединить части',
    'parts_merged': 'Части объединены', 'file_recovered': 'Файл восстановлен после аварии',
}


def seconds(value):
    return f'{value:.1f} с' if value is not None else 'неизвестно'


def date_label(value):
    try:
        return datetime.fromisoformat(value).strftime('%d.%m.%Y %H:%M:%S')
    except (ValueError, TypeError):
        return '—'


def format_record(record):
    session = record['session']
    lines = [session.get('name', 'Запись'),
             'Статус: '+STATUS_LABELS.get(session.get('state'), session.get('state', '—')),
             'Начало: '+date_label(session.get('started_at')),
             'Завершение: '+date_label(session.get('finished_at')),
             'Ожидалось: '+seconds(session.get('expected_seconds')),
             'Сохранено: '+seconds(session.get('actual_seconds')),
             'Недобор (оценка): '+seconds(session.get('missing_seconds')),
             f"Повторы: {session.get('retries', 0)}; паузы: {session.get('pauses', 0)}"]
    if session.get('scheduled_start'):
        lines.insert(2, 'По расписанию: '+date_label(session['scheduled_start'])
                     +' — '+date_label(session.get('scheduled_end')))
    if session.get('last_media_at'):
        lines.insert(5 if session.get('scheduled_start') else 4,
                     'Последний медиапрогресс: '+date_label(session['last_media_at']))
    if session.get('error'):
        lines.extend(['', 'Причина: '+session['error']])
    for i, part in enumerate(session.get('parts', []), 1):
        lines.extend(['', f'Часть {i}: '+part.get('path', '—'),
                      'Статус: '+STATUS_LABELS.get(part.get('status'), part.get('status', '—')),
                      'Длительность: '+seconds(part.get('duration')),
                      'Ожидалось: '+seconds(part.get('expected_duration')),
                      'Недобор: '+seconds(part.get('missing_seconds')),
                      'Видео: '+('есть' if part.get('has_video') else 'нет')+
                      '; звук: '+('есть' if part.get('has_audio') else 'нет')])
        if part.get('error'):
            lines.append('Причина: '+part['error'])
    if session.get('merged_path'):
        lines.extend(['', 'Объединённый файл: '+session['merged_path']])
    lines.extend(['', 'События:'])
    for event in record.get('events', []):
        detail = event.get('detail', {})
        label = EVENT_LABELS.get(event['type'], event['type'])
        if event['type'] == 'connection_state':
            label += ': '+STATUS_LABELS.get(detail.get('state'), detail.get('state', '—'))
        if event['type'] == 'retry_scheduled':
            label += f" (попытка {detail.get('attempt')}, через {detail.get('delay')} с)"
        lines.append(date_label(event.get('at'))+' — '+label)
    return '\n'.join(lines)


def diagnostic_sections(record):
    import json

    session = record['session']
    events = record.get('events', [])
    current = session.get('process') or {}
    parts = session.get('parts', [])
    system = session.get('diagnostic_system') or {}
    source = session.get('endpoint') or {}
    counts = session.get('counts') or {}
    moment = datetime.now().astimezone()
    summary = format_record({'session': {**session, 'parts': []}, 'events': []}).rsplit('\nСобытия:', 1)[0]
    summary += '\n'.join([
        '', f"Сессия: {session.get('task_id', '—')} · Канал: {session.get('channel_id') or '—'}",
        f"TV Recorder {system.get('app_version', '—')} · macOS {system.get('macos', '—')} "
        f"({system.get('macos_build', '—')}) · {system.get('architecture', '—')}",
        f"Источник: {source.get('type', '—')} · {source.get('domain', '—')}",
        f"Сформировано: {moment.isoformat(timespec='milliseconds')} · {moment.tzname()}",
        f"Создание: {session.get('created_at', '—')}",
        'Прошло: '+seconds(session.get('wall_seconds')),
        'Без пауз: '+seconds(session.get('active_seconds')),
        'Текущая часть: '+seconds(session.get('current_media_seconds')),
        f"Частей на диске: {len(parts)} · Повторы FFmpeg: {counts.get('ffmpeg_reconnects', 0)} "
        f"· Ошибки FFmpeg: {counts.get('errors', 0)}",
        f"Последний рост выходного файла: {session.get('last_output_growth') or '—'}",
        'Последнее получение данных от источника: Не определено',
        'Превью в мониторе: '+('активно' if session.get('preview_active') else 'не активно'),
    ])
    dump = lambda value: json.dumps(value, ensure_ascii=False, indent=2)
    build = next((e['detail'] for e in reversed(events)
                  if e['type'] == 'ffmpeg_build' and e.get('part_id') == current.get('part_id')), {})
    process = {**build, **current}
    if session.get('current_media_seconds') is not None:
        process.update(metrics=session.get('media_metrics'), output_bytes=session.get('current_bytes'),
                       media_seconds=session.get('current_media_seconds'))
    return {
        'Сводка': summary,
        'Части': dump(parts),
        'События': '\n'.join(f"{e['at']} [{e.get('level', 'INFO')}] {EVENT_LABELS.get(e['type'], e['type'])}"
                             f" · {e.get('task_id') or session.get('task_id')} / {e.get('part_id') or '—'}"
                             f" · PID {e.get('pid') or '—'}\n{dump(e.get('detail') or {})}" for e in events),
        'FFmpeg': dump(process),
        'Сеть': dump([e['detail'] for e in events if e['type'] in {
            'network_sample', 'dns_error', 'tcp_error', 'tls_error', 'http_error',
            'hls_segment_error', 'hls_playlist_error', 'ffmpeg_reconnect'}]),
    }


def open_diagnostics(parent, recorder, task_id):
    """Refresh each window independently. The recorder always resolves its UUID."""
    import json
    import threading
    from pathlib import Path
    from queue import Empty, Queue
    from tkinter import filedialog

    import customtkinter as ctk
    from core.recording_diagnostics import redact, sanitize
    from utils.config import Config

    colors = Config.COLORS
    window = ctk.CTkToplevel(parent, fg_color=colors['bg_primary'])
    window.title(f'Диагностика записи · {task_id[:8]}')
    window.geometry('790x565')
    toolbar = ctk.CTkFrame(window, fg_color=colors['bg_secondary'])
    toolbar.pack(fill='x', padx=12, pady=(12, 4))
    mode = ctk.CTkSegmentedButton(toolbar, values=['Сводка', 'Части', 'События', 'FFmpeg', 'Сеть', 'Полная'])
    mode.set('Сводка')
    mode.pack(fill='x', padx=8, pady=8)
    actions = ctk.CTkFrame(window, fg_color='transparent')
    actions.pack(fill='x', side='bottom', padx=12, pady=8)
    status = ctk.CTkLabel(actions, text='', text_color=colors['text_secondary'])
    status.pack(side='left')
    box = ctk.CTkTextbox(window, fg_color=colors['bg_secondary'], wrap='word')
    box.pack(fill='both', expand=True, padx=12, pady=5)
    box.configure(state='disabled')
    results = Queue()
    sections = {}
    pending = False
    displayed = ''
    refresh_after = None
    next_refresh = None
    closed = False

    def render(_=None):
        nonlocal displayed
        choice = mode.get()
        text = full(sections) if choice == 'Полная' else sections.get(choice, '')
        if text != displayed and not box._textbox.tag_ranges('sel'):
            displayed = text
            position = box.yview()[0]
            box.configure(state='normal')
            box.delete('1.0', 'end')
            box.insert('1.0', text)
            box.configure(state='disabled')
            box.yview_moveto(position)

    def full(data):
        return '\n\n'.join(f'=== {title} ===\n{body}' for title, body in data.items())

    def request(action='refresh', path=None):
        def read():
            try:
                record = recorder.diagnostic_record(task_id)
                if not record:
                    raise ValueError('Диагностика этой записи недоступна.')
                record = sanitize(record)
                data = diagnostic_sections(record)
                if action == 'save':
                    content = full(data)
                    if path.suffix.lower() == '.json':
                        content = json.dumps({'session': record['session'], 'events': record['events'],
                                              'report': data}, ensure_ascii=False, indent=2)
                    path.write_text(content, encoding='utf-8')
                results.put((action, data, None))
            except Exception as error:
                results.put((action, None, redact(error)))
        threading.Thread(target=read, daemon=True, name='RecordingDiagnosticsRead').start()

    def save():
        path = filedialog.asksaveasfilename(parent=window, title='Сохранить журнал',
                                            initialfile=f'recording-{task_id[:8]}.txt',
                                            defaultextension='.txt', filetypes=[('Текст', '*.txt'), ('JSON', '*.json')])
        if path:
            request('save', Path(path))

    def poll():
        nonlocal sections, pending, refresh_after
        if closed:
            return
        try:
            while True:
                action, data, error = results.get_nowait()
                if action == 'refresh':
                    pending = False
                if error:
                    status.configure(text=error)
                elif action == 'copy':
                    window.clipboard_clear()
                    window.clipboard_append(full(data))
                    status.configure(text='Диагностика скопирована')
                elif action == 'save':
                    status.configure(text='Журнал сохранён')
                else:
                    sections = data
                    render()
        except Empty:
            pass
        refresh_after = window.after(250, poll)

    def refresh():
        nonlocal pending, next_refresh
        if closed:
            return
        if not pending and not recorder._closing:
            pending = True
            request()
        next_refresh = window.after(1200, refresh)

    def close():
        nonlocal closed
        closed = True
        if refresh_after:
            window.after_cancel(refresh_after)
        if next_refresh:
            window.after_cancel(next_refresh)
        window.destroy()

    mode.configure(command=render)
    for label, callback in (('Сохранить журнал', save), ('Копировать диагностику', lambda: request('copy'))):
        ctk.CTkButton(actions, text=label, command=callback).pack(side='right', padx=(6, 0))
    window.protocol('WM_DELETE_WINDOW', close)
    refresh()
    poll()
    return window
