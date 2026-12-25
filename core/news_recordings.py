"""Route one-off news jobs through TV Recorder's recording and archive engines."""
from datetime import datetime, timedelta
from queue import Queue
from threading import Thread

from core.storage import StorageError
from core.archive_catalog import channel_identity, normalized
from core.tv_archive import ArchiveRequest, MAX_ARCHIVE_SECONDS
from core.tv_news import MSK, NewsData, channel_names, matching_sources, resolve, times
from utils.config import Config

LIVE_STATES = {'archive', 'recording', 'starting', 'checking'}


def mode_for(job, now):
    start, end = times(job)
    if start > now or end is None:
        return 'Планировщик'
    return 'Архив' if end <= now else 'Прямой эфир'


class NewsRecordings:
    def __init__(self, scheduler, archive, on_archive):
        self.scheduler = scheduler
        self.archive = archive
        self.on_archive = on_archive
        self.data = NewsData(Config.DATA_DIR)
        self.events = Queue()
        self.downloads = {}
        self.refreshing = False
        self.closed = False
        for job in self.data.jobs:
            if job['state'] in LIVE_STATES:
                self.finish(job, 'Ошибка', 'Приложение было закрыто до завершения задания.')

    def refresh(self):
        if self.refreshing or self.closed:
            return
        self.refreshing = True

        def work():
            try:
                self.data.refresh()
            finally:
                self.events.put(('guide', None, None))

        Thread(target=work, daemon=True, name='NewsEPG').start()

    def archive_sources(self, key, *, include_shifts=False):
        names = channel_names(key)
        cache = getattr(self.archive, 'cached', {})
        choices = []
        for provider in ('ngenix', 'ontvtime'):
            for channel in self.archive.catalog.get(provider, ()):
                if not getattr(channel, 'supports_archive', True):
                    continue
                name, _, shift, region = channel_identity(channel)
                if normalized(name).removesuffix(' hd').removesuffix(' sd') not in names:
                    continue
                if shift and not include_shifts:
                    continue
                state = cache.get(channel.slug, {}).get('state')
                locality = 0 if normalized(region) == 'москва' else 1 if not region else 2
                choices.append(((bool(shift), locality, {'available': 0, 'live_only': 2,
                                'unavailable': 3}.get(state, 1)), provider, channel))
        return [(provider, channel) for _, provider, channel in sorted(choices, key=lambda x:x[0])]

    def sources(self, key, selection=None):
        options = self.archive_sources(key, include_shifts=bool(selection))
        if selection:
            options = [(provider, channel) for provider, channel in options
                       if f'{provider}:{channel.slug}' == selection]
            live = []
        else:
            live = matching_sources(key, self.scheduler.storage.get_channels(), lambda item: item['name'])
        archive = [channel for _, channel in options]
        if not live:
            live = [{'name': channel.name, 'url': channel.url, 'headers': channel.headers}
                    for channel in archive if getattr(channel, 'url', None)]
        return live, archive

    def add(self, job, *, replacing=None, retry=False):
        start, end = times(job)
        if end is not None and not 0 < (end-start).total_seconds() <= MAX_ARCHIVE_SECONDS:
            raise ValueError('Интервал должен быть больше нуля и не превышать 4 часов.')
        for item in self.data.jobs:
            if item is replacing:
                continue
            if (item['channel'] == job['channel'] and times(item) == (start, end)
                    and item.get('stream') == job.get('stream')
                    and (not retry or item['state'] in LIVE_STATES | {'waiting', 'planned'})):
                return False
        if replacing is not None:
            self.unschedule(replacing)
            replacing.clear()
            replacing.update(job, state='waiting', error='')
        else:
            self.data.jobs.append(job)
        self.data.save()
        return True

    def remove_scheduled(self, job_id):
        job = next((item for item in self.data.jobs if item['id'] == job_id), None)
        if job is None or job['state'] not in {'planned', 'waiting', 'checking', 'Ошибка', 'Частично'}:
            return False
        index = self.data.jobs.index(job)
        self.data.jobs.pop(index)
        try:
            self.data.save()
        except (OSError, StorageError):
            self.data.jobs.insert(index, job)
            raise
        self.unschedule(job)
        return True

    def unschedule(self, job):
        queue = self.scheduler.scheduler
        key = 'news:'+job['id']
        if queue.get_job(key):
            queue.remove_job(key)

    def plan(self, job, start):
        key = 'news:'+job['id']
        existing = self.scheduler.scheduler.get_job(key)
        if existing and getattr(existing, 'next_run_time', None) == start:
            return
        self.scheduler.scheduler.add_job(self.events.put, 'date', run_date=start, id=key,
                                         args=[('due', job['id'], job['start'])],
                                         replace_existing=True, misfire_grace_time=120)

    def finish(self, job, state, reason='', path=None):
        job['state'], job['error'] = state, reason
        if not job['attempts'] or job['attempts'][-1].get('finished'):
            job['attempts'].append({'began': datetime.now(MSK).isoformat()})
        job['attempts'][-1].update(finished=datetime.now(MSK).isoformat(),
                                   state=state, reason=reason, path=str(path) if path else None)
        self.data.save()

    def tick(self):
        if self.closed:
            return
        now = datetime.now(MSK)
        by_id = {job['id']: job for job in self.data.jobs}
        changed = False
        while not self.events.empty():
            kind, key, value = self.events.get_nowait()
            if kind == 'guide':
                self.refreshing = False
                changed = True
                continue
            job = by_id.get(key)
            if job is None:
                continue
            if kind == 'due' and job['start'] == value and job['state'] == 'planned':
                job['state'] = 'waiting'
            elif kind == 'repair_check':
                if job['state'] == 'Частично':
                    job['error'] = ('Часть выпуска пропущена. Полный интервал подтверждён в архиве. Нажмите «Повторить».'
                                    if value else 'Часть выпуска пропущена. Полный архив пока не подтверждён.')
                    self.data.save()
                    changed = True
            elif kind == 'prefix':
                if job['state'] != 'checking':
                    continue
                job.update(state='waiting', prefix_checked=True, archive_at_end=value,
                           error='Начало в архиве. Полный выпуск будет загружен после окончания.' if value else '')
                if value:
                    job['state'] = 'planned'
                self.data.save()
                changed = True
            elif kind == 'started':
                if job['state'] != 'starting':
                    continue
                if value:
                    job['state'] = 'recording'
                    job['recording_id'] = value
                    self.data.save()
                else:
                    self.finish(job, 'Ошибка', 'Не удалось запустить прямую запись.')
                changed = True
            elif kind == 'recorded':
                success, path, status = value
                task = next((item for item in self.scheduler.recorder.get_all_tasks()
                             if item.task_id == job.get('recording_id')), None)
                if task and task.started_at:
                    job['actual_start'] = task.started_at.astimezone(MSK).isoformat()
                    if task.finished_at and success:
                        job['actual_end'] = min(times(job)[1], task.finished_at.astimezone(MSK)).isoformat()
                if status == 'processing_error':
                    self.finish(job, 'Ошибка', 'Ошибка записи. См. диагностику в разделе записей.', path)
                elif job.get('missing_start') or not success:
                    self.finish(job, 'Частично', 'Часть выпуска пропущена. Можно повторить полный экспорт из архива.', path)
                    if times(job)[1] <= now:
                        self.check_repair(job)
                    else:
                        job['repair_after_end'] = True
                        self.data.save()
                else:
                    self.finish(job, 'Готово', path=path)
                changed = True
        for key, (download, remaining) in tuple(self.downloads.items()):
            if download.status not in {'Готово', 'Ошибка', 'Отменено'}:
                continue
            job = by_id[key]
            if download.status == 'Ошибка' and remaining:
                job['attempts'][-1]['source_errors'].append(download.error)
                self.queue_archive(job, remaining)
            else:
                self.downloads.pop(key)
                if download.output:
                    job['actual_start'], job['actual_end'] = job['start'], job['end']
                self.finish(job, download.status, download.error, download.output)
            changed = True
        for job in self.data.jobs:
            if job['state'] == 'Частично' and job.get('repair_after_end') and times(job)[1] <= now:
                self.check_repair(job)
            if job['state'] not in {'waiting', 'planned'}:
                continue
            changed |= self.route(job, now)
        return changed

    def check_repair(self, job):
        job['repair_after_end'] = False
        self.data.save()
        _, options = self.sources(job['channel'], job.get('stream'))
        if options:
            start, end = times(job)
            check = self.archive.check_interval(ArchiveRequest(options[0], start, end))
            if check is not None:
                key = job['id']
                check.add_done_callback(lambda future: self.events.put(
                    ('repair_check', key, not future.cancelled() and future.exception() is None)))

    def route(self, job, now):
        start, end = times(job)
        previous = (job['start'], job['end'])
        if job.get('archive_at_end') and end and now < end:
            self.plan(job, end)
            return False
        if not job['manual'] and (not end or job.get('recheck')):
            resolved, reason = resolve(job, self.data.guide)
            if not reason:
                job.update(resolved)
                start, end = times(job)
            else:
                self.unschedule(job)
                if job.get('error') != reason:
                    job.update(state='waiting', error=reason)
                    self.data.save()
                    return True
                return False
        if end is None:
            return False
        if start > now:
            self.plan(job, start)
            if job['state'] != 'planned' or previous != (job['start'], job['end']):
                job.update(destination='schedule', state='planned', error='', recheck=not job['manual'])
                self.data.save()
                return True
            return False
        # Refresh before a scheduled EPG-based launch when the guide is stale.
        if job.get('recheck') and not job.get('launch_checked'):
            if not self.data.loaded or now-datetime.fromisoformat(self.data.loaded) > timedelta(minutes=2):
                job['launch_checked'] = True
                self.refresh()
        if job.get('launch_checked') and self.refreshing:
            return False
        live, archive = self.sources(job['channel'], job.get('stream'))
        if end > now and live and archive and not job.get('prefix_checked') and now-start > timedelta(seconds=35):
            check = self.archive.check_interval(ArchiveRequest(archive[0], start, now-timedelta(seconds=20)))
            if check is not None:
                key = job['id']
                job.update(state='checking', error='Проверяется начало в архиве…')
                self.data.save()
                check.add_done_callback(lambda future: self.events.put(
                    ('prefix', key, not future.cancelled() and future.exception() is None)))
                return True
        job['attempts'].append({'began': now.isoformat(), 'source_errors': []})
        if end <= now:
            job['destination'] = 'archive'
            if archive:
                self.queue_archive(job, archive)
            else:
                self.finish(job, 'Ошибка', 'Выбранный поток отсутствует в каталоге.' if job.get('stream')
                            else 'В архивном каталоге нет подходящего канала.')
        elif live:
            job.update(destination='live', state='starting', error='', actual_start=now.isoformat(),
                       missing_start=(now-start).total_seconds()>2)
            self.data.save()
            self.start_live(job, live[0], end)
        elif archive:
            job.update(state='planned', archive_at_end=True,
                       error='Эфир недоступен. Архив будет запрошен после окончания.')
            job['attempts'].pop()
            self.plan(job, end)
            self.data.save()
        else:
            job['destination'] = 'schedule'
            self.finish(job, 'Ошибка', 'Подходящего прямого потока и архива нет в каталогах.')
        return True

    def queue_archive(self, job, channels):
        start, end = times(job)
        download = self.archive.download(ArchiveRequest(channels[0], start, end), Config.get_recordings_dir())
        if download is None:
            self.finish(job, 'Ошибка', 'Архивный модуль закрывается.')
            return
        self.downloads[job['id']] = (download, channels[1:])
        job.update(destination='archive', state='archive', error='', source_name=channels[0].name)
        self.data.save()
        self.on_archive(download)

    def start_live(self, job, channel, end):
        recorder = self.scheduler.recorder
        key, start = job['id'], times(job)[0]

        def completed(success, _name, path, _early, status):
            self.events.put(('recorded', key, (success, path, status)))

        def work():
            try:
                task = recorder.start_recording(
                    channel['name'], channel['url'], str(recorder.build_output_path(channel['name'])),
                    source='schedule', on_complete=completed, channel_id=channel.get('id'),
                    audio_url=channel.get('audio_url'), extra_headers=recorder.channel_headers(channel),
                    is_live_channel=True, expect_audio=channel.get('expect_audio', True),
                    scheduled_start=start, start_deadline_timestamp=end.timestamp(),
                    expected_duration_seconds=(end-start).total_seconds())
            except Exception:
                task = None
            self.events.put(('started', key, task))

        Thread(target=work, daemon=True, name='NewsRecording').start()
