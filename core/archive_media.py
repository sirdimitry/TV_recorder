"""Desktop cancellation and exact-video encoding for the OnTVTime port."""
import asyncio
import json
import socket
import time
from pathlib import Path

from utils.video_format import FIT_16_9


class ArchiveCanceled(Exception):
    pass


class ArchiveProgress:
    def __init__(self):
        self.percent = '0%'
        self.stage = 'Проверка интервала'
        self.stop_requested = False
        self.stalled = False


def resolve_public(host, port):
    # The archive transport separately permits only OnTVTime's own hosts.
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


async def _probe_duration(path: Path):
    proc = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode:
            raise ValueError('Не удалось проверить видео через ffprobe')
        return float(json.loads(out)['format']['duration'])
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def _encode(cmd, duration, progress):
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    async def drain():
        tail = bytearray()
        while chunk := await proc.stderr.read(4096):
            tail.extend(chunk)
            del tail[:-4096]
        return bytes(tail)
    async def track():
        while line := await proc.stdout.readline():
            if line.startswith(b'out_time_us='):
                try:
                    value = float(line.split(b'=')[1]) / 1_000_000
                    progress.percent = f'{min(99, value / duration * 100):.0f}%'
                except ValueError:
                    pass
    stderr = asyncio.create_task(drain())
    reader = asyncio.create_task(track())
    started = time.monotonic()
    try:
        while proc.returncode is None:
            if progress.stop_requested:
                raise ArchiveCanceled('Загрузка отменена')
            if time.monotonic() - started > max(180, duration * 3):
                raise RuntimeError('Обработка видео заняла слишком много времени')
            await asyncio.sleep(.15)
        error = await stderr
        await reader
        if proc.returncode:
            raise RuntimeError(error.decode(errors='replace')[-500:])
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await asyncio.gather(stderr, reader, return_exceptions=True)


async def _run_auto_video(inputs, outputs, *, duration, progress):
    # A successful VideoToolbox exit can still leave undecodable H.264
    # packets in the MP4. Encode archive exports with software H.264.
    await _encode([*inputs, '-progress', 'pipe:1', '-nostats', '-vf', FIT_16_9,
                   '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18',
                   '-pix_fmt', 'yuv420p', *outputs], duration, progress)
    progress.stage = 'Проверка MP4'
    proc = await asyncio.create_subprocess_exec(
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(outputs[-1]),
        '-map', '0:v:0', '-frames:v', '12', '-f', 'null', '-',
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, error = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode:
            raise RuntimeError('Не удалось декодировать сохранённое видео: '
                               + error.decode(errors='replace')[-350:])
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
