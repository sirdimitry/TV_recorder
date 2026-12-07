"""Sample archive or live video in memory and group repeated QR detections."""
import asyncio
import math
import threading
from concurrent.futures import ThreadPoolExecutor
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO

import cv2
import httpx
import numpy as np
from PIL import Image

from core.archive_controller import session_for
from core.tv_archive import ArchiveRequest, BASE_URL, DEFAULT_UA, MOSCOW
from core.media_probe import probe_media
from utils.video_format import FIT_16_9
from utils.logger import logger

LOCAL_QR_WORKERS = 4

SAMPLE_RATE = 2
WIDTH, HEIGHT = 960, 540
ARCHIVE_WINDOW = timedelta(minutes=5)
SAMPLE_STEP = timedelta(seconds=1 / SAMPLE_RATE)


@dataclass
class QRMatch:
    text: str
    start: datetime | timedelta
    end: datetime | timedelta
    image: bytes


def clip_bounds(match, duration):
    padding = timedelta(seconds=10)
    return max(timedelta(), match.start - padding), min(duration, match.end + padding)


def export_clip(source, destination, start, end, *, video_filter=FIT_16_9):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination or (destination.exists() and source.samefile(destination)):
        raise ValueError('Выбери другое имя для фрагмента.')
    with TemporaryDirectory(prefix='.qr-', dir=destination.parent) as folder:
        temporary = Path(folder) / 'clip.mp4'
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(start.total_seconds()), '-i', str(source),
             '-t', str((end-start).total_seconds()), '-map', '0:v:0', '-map', '0:a?',
             '-vf', video_filter, '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-movflags', '+faststart', str(temporary)],
            capture_output=True, text=True, timeout=max(120, (end-start).total_seconds()*5))
        if result.returncode or not probe_media(temporary).has_video:
            logger.warning('Поиск QR: ошибка экспорта: %s', result.stderr.strip()[-500:])
            raise RuntimeError('Не удалось сохранить фрагмент MP4.')
        temporary.replace(destination)


def region_box(index, width, height):
    row, col = divmod(index, 3)
    # Overlap adjacent zones so a code at the edge can still be read.
    return (round(max(0, col / 3 - .10) * width),
            round(max(0, row / 3 - .10) * height),
            round(min(1, (col + 1) / 3 + .10) * width),
            round(min(1, (row + 1) / 3 + .10) * height))


class QRDecoder:
    def __init__(self):
        self.detector = cv2.QRCodeDetector()

    def read(self, image, regions):
        pixels = np.asarray(image)
        crops = [pixels]
        if regions and len(regions) < 9:
            boxes = (region_box(index, *image.size) for index in regions)
            crops = (pixels[top:bottom, left:right] for left, top, right, bottom in boxes)
        values = set()
        for crop in crops:
            found, messages, _, _ = self.detector.detectAndDecodeMulti(crop)
            if found:
                values.update(filter(None, messages))
        return values


async def frames(url, headers, *, offset=0, duration=None, live=False, hardware=False):
    """Read fixed-size luma frames. No media file is written."""
    network = url.startswith(('http://', 'https://'))
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror']
    if network:
        cmd += ['-rw_timeout', '15000000']
        if headers:
            cmd += ['-headers', ''.join(f'{key}: {value}\r\n' for key, value in headers.items())]
    if network and not live and '.m3u8' in url:
        cmd += ['-live_start_index', '0']
    if live:
        cmd += ['-re']
    if duration is not None:
        cmd += ['-t', str(offset + duration + .25)]
    if hardware:
        cmd += ['-hwaccel', 'videotoolbox', '-hwaccel_output_format', 'videotoolbox_vld']
    cmd += ['-i', url, '-map', '0:v:0', '-an', '-sn', '-dn']
    filters = []
    if duration is not None:
        filters += [f'trim=start={offset}:end={offset + duration}', 'setpts=PTS-STARTPTS']
        cmd += ['-frames:v', str(math.ceil(duration * SAMPLE_RATE))]
    filters += [f'fps={SAMPLE_RATE}:start_time=0']
    if hardware:
        filters += ['hwdownload', 'format=nv12']
    filters += [f'scale={WIDTH}:{HEIGHT}', 'format=gray']
    cmd += ['-vf', ','.join(filters), '-threads', '1', '-f', 'rawvideo', 'pipe:1']
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        try:
            while True:
                pixels = await asyncio.wait_for(proc.stdout.readexactly(WIDTH * HEIGHT), 25)
                yield Image.frombytes('L', (WIDTH, HEIGHT), pixels)
        except asyncio.IncompleteReadError as error:
            if error.partial:
                raise RuntimeError('Видеопоток оборвался посреди кадра.') from None
        except TimeoutError:
            raise RuntimeError('Поток перестал передавать кадры.') from None
        if await asyncio.wait_for(proc.wait(), 5):
            raise RuntimeError('FFmpeg не смог прочитать видеопоток.')
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain stdout after killing. A paused asyncio pipe can otherwise
            # keep wait() pending while the user is stopping a search.
            await proc.communicate()


async def local_frames(path, duration, hardware):
    emitted = 0
    if hardware:
        try:
            async with aclosing(frames(path, {}, duration=duration, hardware=True)) as stream:
                async for image in stream:
                    emitted += 1
                    yield image
            if emitted >= max(1, math.ceil(duration * SAMPLE_RATE) - 1):
                return
        except RuntimeError as error:
            logger.info('Поиск QR: VideoToolbox недоступен для файла, переход на CPU: %s', error)
    async with aclosing(frames(path, {}, duration=duration)) as stream:
        index = 0
        async for image in stream:
            if index >= emitted:
                yield image
            index += 1


class QRScanner:
    def __init__(self, regions, target, events):
        self.regions = regions
        self.target = target
        self.events = events
        self.decoder = QRDecoder()
        self.active = {}

    def detect(self, image, moment, limit):
        codes = self.decoder.read(image, self.regions)
        self._record_detections(image, moment, limit, codes)

    def _record_detections(self, image, moment, limit, codes):
        if self.target:
            codes.intersection_update({self.target})
        for text, match in tuple(self.active.items()):
            if moment - match.end > SAMPLE_STEP:
                del self.active[text]
        for text in sorted(codes):
            end = min(moment + SAMPLE_STEP, limit) if limit else moment + SAMPLE_STEP
            old = self.active.get(text)
            if old:
                match = QRMatch(text, old.start, end, old.image)
            else:
                thumbnail = image.resize((384, 216), Image.Resampling.BILINEAR)
                stream = BytesIO()
                thumbnail.save(stream, format='JPEG', quality=82)
                match = QRMatch(text, moment, end, stream.getvalue())
            self.active[text] = match
            self.events.put(('match', match))

    async def scan(self, url, headers, *, start=None, end=None, offset=0, progress=lambda _: None):
        live = start is None
        duration = None if live else (end - start).total_seconds()
        count = 0
        async with aclosing(frames(url, headers, offset=offset, duration=duration, live=live)) as stream:
            async for image in stream:
                if start is None:
                    start = datetime.now(MOSCOW)
                moment = start + count * SAMPLE_STEP
                self.detect(image, moment, end)
                if count % (SAMPLE_RATE * 2) == 0:
                    progress(moment)
                count += 1
        if live:
            raise RuntimeError('Прямой эфир закончился или соединение прервалось.')
        if count < math.ceil(duration * SAMPLE_RATE) - 1 or not count:
            raise RuntimeError('Поток оборвался до конца интервала.')

    async def local_file(self, path, *, hardware=False, workers=LOCAL_QR_WORKERS):
        probe = await asyncio.to_thread(probe_media, path)
        duration = probe.video_duration or probe.duration
        if not probe.has_video or not duration:
            raise RuntimeError(probe.error or 'Не удалось определить длительность видео.')
        end = timedelta(seconds=duration)
        self.events.put(('file_duration', end))
        thread_state = threading.local()

        def decode(image):
            if not hasattr(thread_state, 'decoder'):
                thread_state.decoder = QRDecoder()
            return thread_state.decoder.read(image, self.regions)

        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='qr-decode')
        pending = []
        count = 0

        async def collect():
            nonlocal count
            for image, future in pending:
                codes = await future
                moment = count * SAMPLE_STEP
                self._record_detections(image, moment, end, codes)
                if count % (SAMPLE_RATE * 2) == 0:
                    self.events.put(('progress', (moment.total_seconds() / duration, moment)))
                count += 1
            pending.clear()

        try:
            async with aclosing(local_frames(str(path), duration, hardware)) as stream:
                async for image in stream:
                    pending.append((image, loop.run_in_executor(pool, decode, image)))
                    if len(pending) >= workers:
                        await collect()
            await collect()
        finally:
            for _, future in pending:
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        if count < max(1, math.ceil(duration * SAMPLE_RATE) - 1):
            raise RuntimeError('Поток оборвался до конца интервала.')
        self.events.put(('progress', (1, end)))

    async def _probe_archive(self, request):
        for attempt in range(2):
            try:
                async with asyncio.timeout(45), session_for(request.channel) as session:
                    return await session.probe(request)
            except Exception as error:
                transient = isinstance(error, TimeoutError) or isinstance(
                    error.__cause__, (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError))
                if attempt or not transient:
                    raise
                self.events.put(('status', f'Повтор подключения · {request.start:%d.%m.%Y %H:%M:%S}'))
                await asyncio.sleep(.8)

    async def archive(self, channel, start, end):
        total = (end - start).total_seconds()
        cursor = start
        while cursor < end:
            midnight = (cursor + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            stop = min(end, cursor + ARCHIVE_WINDOW, midnight)
            self.events.put(('status', f'Подключение к архиву · {cursor:%d.%m.%Y %H:%M:%S}'))
            try:
                plan = await self._probe_archive(ArchiveRequest(channel, cursor, stop))
                headers = getattr(plan, 'headers', {'User-Agent': DEFAULT_UA, 'Referer': plan.page_url,
                                                    'Origin': BASE_URL})
                await self.scan(plan.manifest_url, headers, start=cursor, end=stop, offset=plan.offset,
                                progress=lambda moment: self.events.put(
                                    ('progress', ((moment - start).total_seconds() / total, moment))))
            except TimeoutError:
                self.skip(cursor, stop, 'Архив не ответил вовремя.')
            except Exception as error:
                if isinstance(error, FileNotFoundError):
                    raise RuntimeError('FFmpeg не найден.') from error
                logger.warning('Поиск QR: интервал %s — %s: %s', cursor, stop, type(error).__name__)
                self.skip(cursor, stop, str(error) or 'Архив недоступен.')
            cursor = stop
        self.events.put(('progress', (1, end)))

    def skip(self, start, end, reason):
        self.active.clear()
        self.events.put(('gap', (start, end, reason)))
