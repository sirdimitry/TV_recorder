"""Cancellable media processing for archive downloads."""
import asyncio
import json
import socket
import time
from pathlib import Path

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


async def archive_copy_start(path: Path, offset: float):
    proc = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-show_streams', '-show_packets',
        '-read_intervals', f'%+{offset + 2:.6f}',
        '-show_entries', 'format=start_time:stream=codec_type,codec_name:packet=codec_type,pts_time,dts_time,flags',
        '-of', 'json', str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode:
            raise ValueError('Не удалось найти начало архивного видео.')
        probe = json.loads(out)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()

    video = next(stream for stream in probe['streams'] if stream['codec_type'] == 'video')
    start = float(probe.get('format', {}).get('start_time', 0))
    keyframes = sorted(
        ((float(packet['pts_time']) - start, packet.get('dts_time'))
         for packet in probe['packets'] if packet['codec_type'] == 'video'
         and 'K' in packet.get('flags', '') and packet.get('pts_time') not in (None, 'N/A')),
        key=lambda frame: frame[0],
    )
    if not keyframes:
        raise ValueError('В начале архива нет ключевого кадра.')
    eligible = [frame for frame in keyframes if frame[0] <= offset + .001]
    if not eligible and keyframes[0][0] - offset > .15:
        raise ValueError('В архиве отсутствует начало запрошенного интервала.')
    audio = [stream['codec_name'] for stream in probe['streams'] if stream['codec_type'] == 'audio']
    suffix = '.mp4' if video['codec_name'] in {'h264', 'hevc'} and all(codec == 'aac' for codec in audio) else '.mkv'
    _, decode_time = eligible[-1] if eligible else keyframes[0]
    # FFmpeg's output-side stream-copy trim compares decode timestamps.
    cut = max(0, float(decode_time) - start) if decode_time not in (None, 'N/A') else 0
    return cut, suffix


async def copy_archive_clip(source, output, start, duration, progress):
    flags = ['-movflags', '+faststart'] if output.suffix == '.mp4' else []
    seek = ['-ss', f'{start:.6f}'] if start else []
    await _encode(['ffmpeg', '-nostdin', '-y', '-i', str(source), *seek,
                   '-t', f'{duration:.6f}', '-map', '0:v:0', '-map', '0:a?',
                   '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                   '-progress', 'pipe:1', '-nostats', *flags, str(output)], duration, progress)
    progress.stage = 'Проверка видео'
    proc = await asyncio.create_subprocess_exec(
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(output),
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
