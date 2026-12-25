"""Repair a scheduled Russia 24 recording from overlapping reserve recordings."""
from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
import subprocess
import uuid

import numpy as np

from core.disk_space import DiskGuard, FINALIZE_MARGIN, ensure_space
from core.media_probe import probe_media

PRIMARY = 'Россия 24 · RUTUBE'
RESERVES = ('Россия 24 · Смотрим', 'Россия 24')
SOURCES = frozenset((PRIMARY, *RESERVES))
RATE = 2000
ANCHOR = 6.0
SEARCH_RADIUS = 180.0
MIN_GAP = 0.08


@dataclass(frozen=True)
class Part:
    path: Path
    wall: float
    duration: float


@dataclass(frozen=True)
class Cut:
    part: Part
    start: float
    end: float


def recorded_parts(rows):
    parts = []
    for row in rows:
        if not (row.get('has_video') and row.get('has_audio') and row.get('started_at')):
            continue
        path = Path(row['path'])
        probe = probe_media(path)
        if probe.video_duration and probe.audio_duration:
            parts.append(Part(path, datetime.fromisoformat(row['started_at']).timestamp(),
                              min(probe.video_duration, probe.audio_duration)))
    return parts


def _audio(path, start, duration):
    result = subprocess.run(
        ['ffmpeg', '-v', 'error', '-nostdin', '-ss', f'{start:.6f}', '-i', str(path),
         '-t', f'{duration:.6f}', '-vn', '-af', 'aresample=async=1:first_pts=0',
         '-ac', '1', '-ar', str(RATE), '-f', 's16le', '-'],
        capture_output=True, check=True, timeout=100)
    return np.frombuffer(result.stdout, dtype='<i2').astype(np.float64)


def match_audio(reference, samples):
    """Return a unique sample offset or reject silence, weak and ambiguous matches."""
    size = len(reference)
    if size < 3 * RATE or len(samples) < size:
        return None
    reference = reference - reference.mean()
    energy = float(reference @ reference)
    if energy < size * 24**2:
        return None

    length = 1 << (len(samples) + size - 2).bit_length()
    product = np.fft.rfft(samples, length) * np.fft.rfft(reference[::-1], length)
    dot = np.fft.irfft(product, length)[size - 1:len(samples)]
    sums = np.r_[0., samples.cumsum()]
    squares = np.r_[0., np.square(samples).cumsum()]
    variance = squares[size:] - squares[:-size] - np.square(sums[size:] - sums[:-size]) / size
    scores = dot / np.sqrt(energy * np.maximum(variance, 1))
    best = int(scores.argmax())
    peak = scores[best]
    if peak < 0.64:
        return None
    exclusion = RATE // 4
    competing = max(scores[:max(best - exclusion, 0)].max(initial=-1),
                    scores[best + exclusion:].max(initial=-1))
    if peak - competing < .12:
        return None

    # Both halves must match at the same offset. A jingle followed by a
    # different insert is insufficient evidence to join these broadcasts.
    for expected, observed in zip(np.array_split(reference, 2),
                                  np.array_split(samples[best:best + size], 2)):
        observed = observed - observed.mean()
        norm = np.linalg.norm(expected) * np.linalg.norm(observed)
        if not norm or expected @ observed / norm < .56:
            return None
    return best


def _locate(part, start, backup, reference):
    offset = part.wall + start - backup.wall
    begin = max(0., offset - SEARCH_RADIUS)
    end = min(backup.duration, offset + SEARCH_RADIUS + ANCHOR)
    if end - begin < len(reference) / RATE:
        return None
    found = match_audio(reference, _audio(backup.path, begin, end - begin))
    return None if found is None else begin + found / RATE


def make_plan(primary, backups, *, tail=0.):
    """Bridge internal gaps with both edges confirmed and a tail with its last edge confirmed."""
    if not primary:
        return (), 0.
    cuts = [Cut(primary[0], 0., primary[0].duration)]
    replaced = 0.
    for left, right in zip(primary, primary[1:]):
        if left.duration < ANCHOR or right.duration < ANCHOR:
            return (), 0.
        left_start = left.duration - ANCHOR
        left_anchor = _audio(left.path, left_start, ANCHOR)
        right_anchor = _audio(right.path, 0., ANCHOR)
        for backup in backups:
            before = _locate(left, left_start, backup, left_anchor)
            if before is None:
                continue
            after = _locate(right, 0., backup, right_anchor)
            if after is None:
                continue
            before += len(left_anchor) / RATE
            gap = after - before
            if gap < -right.duration + MIN_GAP or after > backup.duration:
                continue
            if gap > MIN_GAP:
                cuts.append(Cut(backup, before, after))
                replaced += gap
            cuts.append(Cut(right, max(0., -gap), right.duration))
            break
        else:
            return (), 0.

    last = primary[-1]
    if tail > MIN_GAP and last.duration >= ANCHOR:
        start = last.duration - ANCHOR
        reference = _audio(last.path, start, ANCHOR)
        best = None
        for backup in backups:
            match = _locate(last, start, backup, reference)
            if match is None:
                continue
            begin = match + len(reference) / RATE
            end = min(backup.duration, begin + tail)
            if end - begin > MIN_GAP and (best is None or end - begin > best.end - best.start + .05):
                best = Cut(backup, begin, end)
                if end - begin >= tail - .05:
                    break
        if best:
            cuts.append(best)
            replaced += best.end - best.start
    return tuple(cuts), replaced


def render(cuts, output):
    """Encode an independent output with frame-accurate cuts and continuous audio."""
    output = Path(output)
    if output.exists():
        raise FileExistsError(output)
    ensure_space(output.parent,
                 reserve=sum(c.part.path.stat().st_size * (c.end - c.start) / c.part.duration
                             for c in cuts) + DiskGuard.reserved_bytes(output.parent),
                 minimum=FINALIZE_MARGIN, writable=True)
    temporary = output.with_name(f'.{output.stem}.{uuid.uuid4().hex}.mp4')
    args = ['ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-filter_complex_threads', '2']
    filters = []
    for index, cut in enumerate(cuts):
        duration = cut.end - cut.start
        args += ['-ss', f'{cut.start:.6f}', '-t', f'{duration:.6f}', '-i', str(cut.part.path)]
        filters.extend([
            f'[{index}:v]scale=1920:1080:flags=bicubic,setsar=1,fps=25,setpts=PTS-STARTPTS[v{index}]',
            f'[{index}:a]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{index}]',
        ])
    labels = ''.join(f'[v{i}][a{i}]' for i in range(len(cuts)))
    filters.append(f'{labels}concat=n={len(cuts)}:v=1:a=1[v][a]')
    duration = sum(c.end - c.start for c in cuts)
    try:
        subprocess.run(args + ['-filter_complex', ';'.join(filters), '-map', '[v]', '-map', '[a]',
                               '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '19',
                               '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k',
                               '-movflags', '+faststart', str(temporary)],
                       check=True, capture_output=True, timeout=max(180, math.ceil(duration * 4)))
        probe = probe_media(temporary)
        if not (probe.video_duration and probe.audio_duration
                and abs(probe.video_duration - duration) < .35
                and abs(probe.audio_duration - probe.video_duration) < .25):
            raise ValueError('Не совпала длительность восстановленных видео и звука')
        temporary.rename(output)
        return probe
    finally:
        temporary.unlink(missing_ok=True)
