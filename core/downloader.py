# core/downloader.py
"""Раздел "Загрузки": разовое скачивание произвольной ссылки в один
готовый медиафайл. Использует тот же движок поиска потока, что и "Мои
ссылки" (core/link_resolver.py: yt-dlp -> HTML-скрейп -> sniff через
встроенный браузер), и тот же принцип записи — ffmpeg с '-c copy',
без перекодирования (core/recorder.py делает то же самое для эфиров).

Отличие от Recorder — модель здесь одноразовая, а не "включить/выключить":
задача сама доходит до конца потока и завершается, без пауз, без
живых миниатюр, без браузерного screen-capture режима (тот нужен только
записи "живого сейчас", скачивать так уже готовый файл незачем)."""
import subprocess
import threading
import time
import uuid
import shutil
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional

from core.disk_space import DiskGuard, ensure_space
from core.link_resolver import resolve_link
from core.media_probe import COMPLETED, PARTIAL, classify_media, assess_probe
from core.stream_resolver import RECONNECT_OPTS, hls_opts, resolve_variant_url
from utils.video_format import FIT_16_9
from utils.filenames import unique_media_path
from utils.logger import logger


RETRYABLE_DOWNLOAD_STATUSES = frozenset({'error', 'processing_error', 'partial', 'canceled', 'waiting_source'})


class DownloadTask:
    def __init__(self, task_id: str, url: str, target_height: int, output_dir: Path):
        self.task_id = task_id
        self.url = url
        self.target_height = target_height
        self.output_dir = output_dir
        self.name = url
        self.thumbnail = ''
        self.duration: Optional[float] = None
        self.output_path = ''
        self.process: Optional[subprocess.Popen] = None
        # resolving -> downloading -> done | partial | processing_error | error | canceled
        self.status = 'resolving'
        self.error_message = ''
        self.progress: Optional[float] = None  # 0-100, None пока неизвестно (не тот же duration или ещё не начали)
        self.elapsed_seconds: float = 0.0
        self.speed_bps: Optional[float] = None  # байт/сек, сглаженная скорость записи файла
        self.downloaded_bytes: Optional[int] = None  # сколько уже записано — единственный индикатор, когда duration неизвестен
        self.eta_seconds: Optional[float] = None  # оценка по реальному времени, None пока не из чего считать
        self.created_at = datetime.now()
        self.finished_at: Optional[datetime] = None
        self.on_complete: Optional[Callable] = None
        self.clip_start = 0.0
        self.clip_end: Optional[float] = None
        self.actual_duration = None
        self.missing_seconds = None
        self.storage_error = ""
        self.disk_guard = None
        self.last_activity = time.monotonic()
        self.resume_supported = False
        self.work_dir = str(self.output_dir / ('.tv-download-'+task_id))
        self.pause_requested = threading.Event()
        self.worker_active = False
        self.stream_progress = {}
        self.total_bytes = None
        self.total_is_estimate = False

    def to_dict(self) -> Dict:
        """Снимок задачи как есть — используется и для живого обновления
        строки в интерфейсе (там 'downloading' должен доходить как есть,
        не подменяться), и для сохранения в core/storage.py на случай
        перезапуска приложения. За превращение зависшего на 'downloading'
        значения в честную ошибку (задача была прервана закрытием
        приложения, реального процесса за ней уже нет) отвечает
        DownloadList.load_downloads() — она видит эти данные только один
        раз, при самой первой загрузке с диска."""
        return {
            'id': self.task_id,
            'url': self.url,
            'name': self.name,
            'thumbnail': self.thumbnail,
            'duration': self.duration,
            'actual_duration': self.actual_duration,
            'missing_seconds': self.missing_seconds,
            'target_height': self.target_height,
            'output_path': self.output_path,
            'status': self.status,
            'error_message': self.error_message,
            'progress': self.progress,
            'speed_bps': self.speed_bps,
            'downloaded_bytes': self.downloaded_bytes,
            'eta_seconds': self.eta_seconds,
            'clip_start': self.clip_start,
            'clip_end': self.clip_end,
            'resume_supported': self.resume_supported,
            'output_dir': str(self.output_dir),
            'stream_progress': {key: dict(value) for key, value in self.stream_progress.items()},
            'total_bytes': self.total_bytes,
            'total_is_estimate': self.total_is_estimate,
            'worker_active': self.worker_active,
        }


def build_download_path(title: str, output_dir: Path) -> Path:
    """Аналог Recorder.build_output_path, но пишет в указанную (пользователем
    выбранную) папку загрузок, а не в папку записей."""
    return unique_media_path(output_dir, title)


class Downloader:
    def __init__(self):
        self.tasks: Dict[str, DownloadTask] = {}
        self._lock = threading.Lock()
        self._ui_callbacks: list = []
        self._closing = False
        self._storage_callback = None
        self._workers: set[threading.Thread] = set()

    def set_storage_callback(self, callback):
        self._storage_callback = callback

    def _storage_notice(self, message):
        logger.warning(message)
        if self._storage_callback:
            try:
                self._storage_callback(message)
            except Exception:
                logger.exception('Не удалось показать предупреждение о диске')

    def _watch_task_disk(self, task):
        def stop(message):
            with self._lock:
                active = (task.status in ('resolving', 'downloading', 'processing')
                          if task.resume_supported else task.status == 'downloading')
                if not active or task.process is None or task.process.poll() is not None:
                    return
                task.storage_error = message
                task.error_message = message
                process = task.process
            # This is a partial save, not a user cancellation: never delete it.
            if task.resume_supported:
                from core.resumable_download import stop_process
                stop_process(task)
            else:
                process.terminate()
            self._storage_notice(message)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        task.disk_guard = DiskGuard(task.output_dir, on_warning=self._storage_notice, on_stop=stop)
        task.disk_guard.start()

    def set_ui_callback(self, callback: Callable):
        self._ui_callbacks.append(callback)

    def remove_ui_callback(self, callback: Callable):
        if callback in self._ui_callbacks:
            self._ui_callbacks.remove(callback)

    def _notify_ui(self):
        for callback in self._ui_callbacks:
            try:
                callback()
            except Exception as e:
                logger.error(f"Downloader: ошибка UI callback: {e}")

    def get_all_downloads(self) -> list:
        with self._lock:
            return list(self.tasks.values())

    def start_download(self, url: str, target_height: int, output_dir: Path,
                        on_complete: Optional[Callable] = None, *,
                        clip_start: float = 0, clip_end: Optional[float] = None) -> str:
        if clip_start < 0 or (clip_end is not None and clip_end <= clip_start):
            raise ValueError('Конец фрагмента должен быть позже начала.')
        if clip_start and clip_end is None:
            raise ValueError('Укажите время окончания фрагмента.')
        task_id = uuid.uuid4().hex
        task = DownloadTask(task_id, url, target_height, Path(output_dir))
        task.on_complete = on_complete
        task.clip_start = clip_start
        task.clip_end = clip_end
        from core.youtube_transfer import supported
        task.resume_supported = supported(url, clip_end)

        with self._lock:
            if self._closing:
                logger.warning("Downloader: новая загрузка отклонена — приложение закрывается")
                return ""
            self.tasks[task_id] = task
        self._notify_ui()
        logger.info(f"Downloader: добавлена загрузка '{url}' (id: {task_id}, до {target_height}p)")

        worker = threading.Thread(target=self._run_worker, args=(task,), daemon=True)
        with self._lock:
            self._workers.add(worker)
            task.worker_active = True
        worker.start()
        return task_id

    def _run_worker(self, task: DownloadTask):
        try:
            if task.resume_supported:
                from core.resumable_download import run
                run(self, task)
            else:
                self._run(task)
        finally:
            if task.disk_guard:
                task.disk_guard.close()
            with self._lock:
                task.worker_active = False
                self._workers.discard(threading.current_thread())
            if task.status == 'canceled' and task.resume_supported:
                shutil.rmtree(task.work_dir, ignore_errors=True)
            self._notify_ui()

    def pause_download(self, task_id):
        from core.resumable_download import stop_process
        with self._lock:
            task = self.tasks.get(task_id)
            if (not task or not task.resume_supported or
                    task.status not in ('resolving', 'downloading', 'retrying')):
                return False
            task.pause_requested.set()
            task.status = 'pausing'
            task.error_message = 'Загрузка на паузе. Части сохранены.'
        stop_process(task)
        self._notify_ui()
        return True

    def resume_download(self, task_id):
        with self._lock:
            task = self.tasks.get(task_id)
            if (not task or not task.resume_supported or self._closing
                    or task.worker_active or task.status != 'paused'):
                return False
            task.pause_requested.clear()
            task.status, task.error_message = 'resolving', ''
            task.worker_active = True
            worker = threading.Thread(target=self._run_worker, args=(task,), daemon=True)
            self._workers.add(worker)
        worker.start()
        self._notify_ui()
        return True

    def retry_download(self, item):
        """Restart a terminal row, including a descriptor loaded from history."""
        from core.youtube_transfer import supported

        task_id = item.get('id')
        with self._lock:
            previous = self.tasks.get(task_id)
            if previous is not None and previous.worker_active:
                return False
            if previous is not None:
                item = previous.to_dict()
            if (self._closing or item.get('status') not in RETRYABLE_DOWNLOAD_STATUSES
                    or not task_id or not item.get('url') or not item.get('output_dir')):
                return False

            task = DownloadTask(task_id, item['url'], item.get('target_height') or 720,
                                Path(item['output_dir']))
            task.name = item.get('name') or task.url
            task.thumbnail = item.get('thumbnail') or ''
            task.clip_start = item.get('clip_start') or 0
            task.clip_end = item.get('clip_end')
            # Keep any file from the earlier attempt. The worker chooses a new path.
            task.resume_supported = supported(task.url, task.clip_end)
            task.on_complete = previous.on_complete if previous is not None else None
            task.worker_active = True
            self.tasks[task_id] = task
            worker = threading.Thread(target=self._run_worker, args=(task,), daemon=True)
            self._workers.add(worker)
        worker.start()
        self._notify_ui()
        return True

    def restore_download(self, item):
        """Restore resumable descriptors as paused; never start network IO here."""
        from core.youtube_transfer import supported
        import re
        task_id = item.get('id', '')
        if (not item.get('resume_supported') or not re.fullmatch(r'[a-f0-9]{32}', task_id)
                or not supported(item.get('url', ''), item.get('clip_end'))):
            return None
        with self._lock:
            if task_id in self.tasks:
                return self.tasks[task_id]
            if item.get('status') in ('done', 'canceled'):
                return None
            folder = item.get('output_dir')
            if not folder:
                return None
            task = DownloadTask(task_id, item['url'], item.get('target_height', 720), Path(folder))
            for key in ('name', 'thumbnail', 'duration', 'output_path', 'progress', 'downloaded_bytes', 'stream_progress', 'total_bytes', 'total_is_estimate'):
                if key in item:
                    setattr(task, key, item[key])
            task.resume_supported = True
            task.status = 'paused'
            task.error_message = 'Загрузка приостановлена. Нажмите «Продолжить», чтобы докачать сохранённые части.'
            self.tasks[task_id] = task
            return task

    def cancel_download(self, task_id: str):
        with self._lock:
            task = self.tasks.get(task_id)
            if not task:
                return
            if task.status not in ('resolving', 'downloading', 'retrying', 'processing', 'pausing', 'paused'):
                return
            # Статус и ссылка на процесс фиксируются одной атомарной секцией.
            # Иначе worker мог запустить ffmpeg между проверкой process=None
            # и выставлением canceled, после чего процесс оставался без хозяина.
            task.status = 'canceled'
            process = task.process
        if task.resume_supported:
            from core.resumable_download import stop_process
            task.pause_requested.set()
            stop_process(task)
            if not task.worker_active:
                shutil.rmtree(task.work_dir, ignore_errors=True)
        elif process and process.poll() is None:
            process.terminate()
        # Оборванный на середине файл (moov в конце из-за +faststart)
        # всё равно не воспроизведётся — не оставляем мусор в папке загрузок.
        self._cleanup_canceled_file(task)
        self._notify_ui()

    @staticmethod
    def _cleanup_canceled_file(task: DownloadTask):
        if task.resume_supported:
            return
        if task.output_path:
            try:
                Path(task.output_path).unlink(missing_ok=True)
            except OSError as error:
                logger.warning(f"Downloader: не удалось удалить незавершённый файл: {error}")

    def _is_canceled(self, task: DownloadTask) -> bool:
        with self._lock:
            return self._closing or task.status == 'canceled'

    def remove_task(self, task_id: str):
        with self._lock:
            self.tasks.pop(task_id, None)
        self._notify_ui()

    def _check_task_directory(self, task):
        try:
            task.output_dir.mkdir(parents=True, exist_ok=True)
            ensure_space(task.output_dir, reserve=DiskGuard.reserved_bytes(task.output_dir), writable=True)
            return True
        except OSError as error:
            with self._lock:
                if self._closing or task.status == 'canceled':
                    return False
                task.status = 'error'
                task.error_message = str(error)
            self._storage_notice(task.error_message)
            self._notify_ui()
            if task.on_complete:
                task.on_complete(False, task, task.error_message)
            return False

    def _run(self, task: DownloadTask):
        for attempt in range(3):
            if self._is_canceled(task):
                return
            if not self._download_attempt(task, retry_tls=attempt < 2):
                return

    def _download_attempt(self, task: DownloadTask, *, retry_tls: bool):
        if not self._check_task_directory(task):
            return
        info = resolve_link(task.url, target_height=task.target_height, for_download=True)
        if self._is_canceled(task):
            # Отменили, пока резолвили ссылку (ffmpeg ещё не запускался,
            # cancel_download() тут ничего не остановил) — не затираем
            # отмену тем, что резолв в итоге всё-таки успел завершиться.
            return
        if not info.ok:
            with self._lock:
                if self._closing or task.status == 'canceled':
                    return
                waiting = getattr(info, 'download_deferred', False) is True
                task.status = 'waiting_source' if waiting else 'error'
                task.error_message = info.error or 'Не удалось найти поток'
            if waiting:
                logger.info(f"Downloader: источник ещё не готов (id: {task.task_id}): {task.error_message}")
                self._notify_ui()
                return
            logger.warning(f"Downloader: не удалось разобрать '{task.url}' (id: {task.task_id}): {task.error_message}")
            self._notify_ui()
            if task.on_complete:
                task.on_complete(False, task, task.error_message)
            return

        with self._lock:
            if self._closing or task.status == 'canceled':
                return
            task.name = info.title or task.url
            task.thumbnail = info.thumbnail or ''
            task.duration = (task.clip_end - task.clip_start) if task.clip_end is not None else info.duration
            task.status = 'downloading'
        self._notify_ui()

        output_path = build_download_path(task.name, task.output_dir)
        try:
            task.output_dir.mkdir(parents=True, exist_ok=True)
            task.output_path = str(output_path)
        except OSError as error:
            task.status = 'error'
            task.error_message = f'Не удалось подготовить папку загрузки: {error}'
            self._notify_ui()
            return

        if not self._check_task_directory(task):
            return

        headers_dict = info.headers or {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}
        ua = headers_dict.get('User-Agent', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)')
        ref = headers_dict.get('Referer', '')
        headers = ''.join(f"{k}: {v}\r\n" for k, v in headers_dict.items())

        # -progress pipe:1 -nostats: структурированные key=value строки в
        # stdout вместо текстовых "frame=... time=..." в stderr — оттуда и
        # берём прогресс (см. _watch_progress). Настоящие ошибки ffmpeg
        # по-прежнему пишет в stderr, -nostats их не трогает.
        progress_opts = ['-progress', 'pipe:1', '-nostats']

        video_url = info.video_url
        # Seek each input to the same timestamp. With transcoding FFmpeg
        # decodes from the preceding keyframe and discards the preroll.
        seek_opts = ['-ss', str(task.clip_start)] if task.clip_end is not None and task.clip_start else []
        if info.audio_url:
            cmd = [
                'ffmpeg', '-y', *progress_opts,
                *RECONNECT_OPTS, *hls_opts(video_url), '-headers', headers, *seek_opts, '-i', video_url,
                *RECONNECT_OPTS, *hls_opts(info.audio_url), '-headers', headers, *seek_opts, '-i', info.audio_url,
                '-map', '0:v:0', '-map', '1:a:0',
                '-c', 'copy',
                '-err_detect', 'ignore_err',
                '-fflags', '+genpts+discardcorrupt',
                '-avoid_negative_ts', 'make_zero',
                '-movflags', '+faststart',
                str(output_path)
            ]
        else:
            video_url = resolve_variant_url(video_url, user_agent=ua, referer=ref,
                                             target_height=task.target_height)
            cmd = [
                'ffmpeg', '-y', *progress_opts,
                *RECONNECT_OPTS, *hls_opts(video_url),
                '-headers', headers,
                *seek_opts, '-i', video_url,
                '-c', 'copy',
                '-err_detect', 'ignore_err',
                '-fflags', '+genpts+discardcorrupt',
                '-avoid_negative_ts', 'make_zero',
                '-movflags', '+faststart',
                str(output_path)
            ]

        if task.clip_end is not None:
            codec_position = cmd.index('-c')
            cmd[codec_position:codec_position+2] = [
                '-vf', FIT_16_9, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac']
            cmd[-1:-1] = ['-t', str(task.clip_end - task.clip_start)]

        if not self._check_task_directory(task):
            return

        try:
            with self._lock:
                if self._closing or task.status == 'canceled':
                    return
                task.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                 text=True, bufsize=1)
        except Exception as e:
            with self._lock:
                if self._closing or task.status == 'canceled':
                    return
                task.status = 'error'
                task.error_message = f'Не удалось запустить ffmpeg: {e}'
            logger.error(f"Downloader: {task.error_message}")
            self._notify_ui()
            if task.on_complete:
                task.on_complete(False, task, task.error_message)
            return

        self._watch_task_disk(task)
        logger.info(f"Downloader: начато скачивание '{task.name}' → {output_path}")

        # stdout (прогресс) и stderr (диагностика на случай ошибки) нужно
        # читать одновременно отдельными потоками — иначе при заполнении
        # непрочитанного буфера одного из них ffmpeg зависнет намертво.
        stderr_lines = deque(maxlen=300)

        def drain_stderr():
            try:
                for line in task.process.stderr:
                    stderr_lines.append(line)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()
        watch_done = threading.Event()
        task.last_activity = time.monotonic()
        threading.Thread(target=self._watch_stall, args=(task, watch_done), daemon=True).start()
        self._watch_progress(task)

        task.process.wait()
        if task.disk_guard:
            task.disk_guard.stop_monitor()
        watch_done.set()
        stderr_thread.join(timeout=1)
        for pipe in (task.process.stdout, task.process.stderr):
            close = getattr(pipe, 'close', None)
            if callable(close):
                close()
        returncode = task.process.returncode

        if self._is_canceled(task):
            # cancel_download уже почистил файл и выставил статус — ничего
            # поверх этого дописывать не нужно (иначе затрём статус 'error').
            self._cleanup_canceled_file(task)
            return

        process_ok = (returncode == 0 or returncode == 255) and not task.storage_error
        result_status, probe = classify_media(output_path, process_ok, expect_audio=bool(info.audio_url))
        stderr = ''.join(stderr_lines)
        tls_error = 'Unable to negotiate TLS/SSL session' in stderr
        if (tls_error and not probe.readable and returncode != 0
                and not task.storage_error and not task.downloaded_bytes):
            if retry_tls:
                try:
                    output_path.unlink(missing_ok=True)
                except OSError:
                    logger.exception('Downloader: не удалось очистить файл перед повтором')
                else:
                    with self._lock:
                        if self._closing or task.status == 'canceled':
                            return
                        task.status = 'retrying'
                        task.output_path = None
                        task.error_message = ''
                        task.elapsed_seconds = 0
                        task.downloaded_bytes = 0
                        task.progress = None
                        task.speed_bps = task.eta_seconds = None
                    logger.warning('Downloader: ошибка TLS при открытии потока, обновляем ссылку на CDN')
                    self._notify_ui()
                    return True
            task.error_message = 'Не удалось установить защищённое соединение с сервером видео. Повторите загрузку.'

        assessment = assess_probe(probe, process_ok, expect_audio=bool(info.audio_url), expected_duration=task.duration)
        result_status = assessment.status
        task.actual_duration, task.missing_seconds = assessment.actual_duration, assessment.missing_seconds
        if (task.clip_end is not None and result_status == COMPLETED
                and (probe.duration is None or probe.duration + .5 < task.duration)):
            result_status = PARTIAL
        success = result_status == COMPLETED
        task.finished_at = datetime.now()

        with self._lock:
            # Отмена могла прийти, пока ffprobe проверял уже закрытый файл.
            if self._closing or task.status == 'canceled':
                canceled = True
            else:
                canceled = False
                if success:
                    task.status = 'done'
                    task.progress = 100.0
                    task.speed_bps = None
                    task.eta_seconds = None
                    logger.info(f"Downloader: '{task.name}' скачан → {output_path}")
                elif result_status == PARTIAL:
                    task.status = 'partial'
                    reasons = list(assessment.reasons)
                    if not process_ok:
                        reasons.append(f'ffmpeg завершился с кодом {returncode}')
                    if info.audio_url and not probe.has_audio:
                        reasons.append('отсутствует ожидаемая звуковая дорожка')
                    task.error_message = task.error_message or '; '.join(reasons) or 'Файл сохранён не полностью'
                    logger.warning(f"Downloader: частично сохранён '{task.name}': {task.error_message}")
                else:
                    task.status = 'processing_error'
                    err_msg = stderr[-500:]
                    task.error_message = task.error_message or f"{probe.error}. {err_msg}".strip()
                    logger.error(f"Downloader: ошибка обработки '{task.name}' (code {returncode}): {task.error_message}")

        if canceled:
            self._cleanup_canceled_file(task)
            return

        self._notify_ui()
        if task.on_complete:
            task.on_complete(success, task, task.error_message)

    def shutdown(self, timeout: float = 10.0):
        """Запрещает новые загрузки, останавливает процессы и ждёт worker-потоки."""
        with self._lock:
            self._closing = True
            tasks = list(self.tasks.values())
            workers = list(self._workers)
            for task in tasks:
                if task.resume_supported and task.status not in ('done', 'canceled'):
                    task.pause_requested.set()
                    task.status = 'pausing' if task.worker_active else 'paused'
                elif task.status in ('resolving', 'downloading'):
                    task.status = 'canceled'

        for task in tasks:
            if task.process and task.process.poll() is None:
                if task.resume_supported:
                    from core.resumable_download import stop_process
                    stop_process(task)
                else:
                    task.process.terminate()

        deadline = time.monotonic() + timeout
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))

        for task in tasks:
            if task.process and task.process.poll() is None:
                task.process.kill()
                try:
                    task.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            if task.status == 'canceled' and task.output_path and not task.resume_supported:
                try:
                    Path(task.output_path).unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(f"Downloader: не удалось удалить незавершённый файл: {error}")
        self._notify_ui()

    def _watch_stall(self, task, done, timeout=90):
        while not done.wait(1):
            if time.monotonic() - task.last_activity >= timeout:
                task.error_message = 'Источник не передаёт данные 90 секунд. Повторите загрузку.'
                logger.warning('Downloader: поток загрузки остановился без новых данных')
                process = task.process
                if process is not None and process.poll() is None:
                    process.terminate()
                    if not done.wait(2) and process.poll() is None:
                        process.kill()
                return

    def _watch_progress(self, task: DownloadTask):
        """Читает key=value строки из -progress pipe:1: out_time_us даёт
        проценты от известной длительности ролика, total_size — сколько
        байт уже записано в файл (по нему считаем реальную скорость и,
        вместе с процентом, оценку оставшегося времени — не по позиции
        в видео, а по настоящему часам, иначе на -c copy, который обычно
        в разы быстрее реального времени ролика, ETA была бы мимо).
        Уведомления троттлятся — иначе на быстром скачивании (на диске уже
        готовый файл, ffmpeg просто копирует байты) UI-callback звался бы
        на каждую строку, десятки раз в секунду."""
        last_notify = 0.0
        download_started = time.time()
        last_size = 0
        last_size_time = download_started
        try:
            for line in task.process.stdout:
                line = line.strip()
                if line.startswith('out_time_us='):
                    try:
                        elapsed = int(line.split('=', 1)[1]) / 1_000_000
                        if elapsed > task.elapsed_seconds:
                            task.last_activity = time.monotonic()
                        task.elapsed_seconds = elapsed
                    except ValueError:
                        continue
                    if task.duration:
                        task.progress = max(0.0, min(100.0, task.elapsed_seconds / task.duration * 100))
                        if task.progress > 0.5:
                            wall_elapsed = time.time() - download_started
                            estimated_total = wall_elapsed * 100 / task.progress
                            task.eta_seconds = max(0.0, estimated_total - wall_elapsed)
                elif line.startswith('total_size='):
                    try:
                        total_size = int(line.split('=', 1)[1])
                    except ValueError:
                        continue
                    now = time.time()
                    if total_size > last_size:
                        task.last_activity = time.monotonic()
                    dt = now - last_size_time
                    if dt > 0 and total_size >= last_size:
                        instant_speed = (total_size - last_size) / dt
                        # Сглаживаем (EMA) — сырые значения между двумя
                        # соседними -progress тиками слишком дёрганые для
                        # человекочитаемого "сейчас качается со скоростью N".
                        task.speed_bps = (instant_speed if task.speed_bps is None
                                           else 0.6 * task.speed_bps + 0.4 * instant_speed)
                    last_size = total_size
                    last_size_time = now
                    task.downloaded_bytes = total_size
                elif line.startswith('progress='):
                    now = time.time()
                    if now - last_notify >= 0.5 or line.endswith('end'):
                        last_notify = now
                        self._notify_ui()
        except Exception:
            pass
