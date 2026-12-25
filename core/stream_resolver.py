# core/stream_resolver.py
"""Выбирает конкретный битрейт-вариант HLS вместо того, чтобы отдавать
ffmpeg/ffplay master-плейлист и полагаться на их внутреннюю эвристику.

Запись и превью по-прежнему используют '-c copy'/без перекодирования —
это только выбор, КАКОЙ уже закодированный вариант копировать, чтобы
master-плейлист на 1080p/6+ Мбит не тянулся целиком, когда достаточно
и быстрее стартует более скромный вариант.
"""
import re
import time
from typing import Optional
from urllib.parse import urljoin, urlsplit

import requests

from utils.logger import logger

TARGET_HEIGHT = 720
TARGET_BITRATE_KBPS = 5000


# Без этого ffmpeg молча падает на любом временном обрыве TLS/HTTP-соединения
# посреди потока ("IO error: End of file") вместо того, чтобы просто
# переподключиться — замечено на 1tv.ru (balancer-vod.1tv.ru явно рвёт
# долгие соединения), но актуально для любого HTTP(S)-источника.
#
# Раньше здесь были только -reconnect/-reconnect_streamed/-reconnect_delay_max —
# этого хватает только на явный обрыв TCP-соединения. Пойманный вживую
# случай (плановая запись 'Звезда' оборвалась на середине, судя по логам —
# именно так, без явной ошибки) — это два ДРУГИХ отказа, которые старый
# набор не ловит:
#   -reconnect_on_network_error — обрыв на уровне TCP/TLS при попытке
#     переподключиться (не просто "поток кончился", а сама сеть моргнула);
#   -rw_timeout — соединение осталось открытым, но сервер молчит (не шлёт
#     данные и не закрывает сокет) — без явной ошибки ffmpeg просто ждал бы
#     вечно; тут заставляем его сдаться через 20с тишины, что уже ловится
#     как сетевая ошибка и уходит в reconnect выше.
# -reconnect_delay_max подняли с 5 до 10 (сам по себе — это потолок паузы
# ПЕРЕД одной попыткой, не общий бюджет) и добавили -reconnect_delay_total_max
# 600 — сколько секунд суммарно можно потратить на попытки, прежде чем
# ffmpeg сдастся окончательно; раньше действовал дефолт в 256с, для
# нестабильной сети (а не разового обрыва) этого может не хватить.
#
# -reconnect_at_eof НАРОЧНО убран (был тут при добавлении фикса для 'Звезда'
# выше) — напрямую воспроизвёл на канале 'Доверие' (rt-mos-htlive.cdn.
# ngenix.net): этот сервер закрывает соединение сразу после каждого ответа
# на запрос плейлиста — штатное, ожидаемое поведение HLS-поллинга, а не
# сбой. -reconnect_at_eof трактует это закрытие как ошибку и гонит
# ffmpeg переподключаться заново — плейлист успевает обновиться до нового
# состояния, ffmpeg тут же снова "доходит до EOF" и реконнектится опять,
# до бесконечности, ни разу не добравшись до реальной загрузки сегмента
# ("Recording finished without creating a usable video file"). Без этого
# флага тот же канал пишется мгновенно и чисто. Остальные три флага ниже
# (-reconnect_on_network_error, -reconnect_on_http_error, -rw_timeout)
# ловят настоящие сетевые обрывы/зависания без этого побочного эффекта —
# их одних уже должно быть достаточно и для случая 'Звезда'.
RECONNECT_OPTS = [
    '-reconnect', '1',
    '-reconnect_streamed', '1',
    '-reconnect_on_network_error', '1',
    '-reconnect_on_http_error', '4xx,5xx',
    '-reconnect_delay_max', '10',
    '-reconnect_delay_total_max', '600',
    '-rw_timeout', '20000000',
]


def hls_opts(url: str) -> list:
    """-allowed_extensions — опция HLS-демуксера (снимает ограничение на
    расширения сегментов у капризных CDN); для прямого файла (.mp4 и т.п.,
    не .m3u8) ffmpeg её просто не знает и падает с "Option allowed_extensions
    not found" ещё до открытия потока — замечено на VK/okcdn.ru (прямой
    .mp4-подобный URL без .m3u8). Единая точка для этой проверки — раньше
    была продублирована и разошлась бы снова при следующей правке."""
    if '.m3u8' not in url.lower():
        return []
    # По умолчанию HLS-демультиплексор вообще не повторяет неудачный сегмент
    # (seg_max_retry=0): один короткий 404/503 на CDN способен оборвать
    # многочасовую запись, хотя следующий запрос уже прошёл бы нормально.
    return ['-allowed_extensions', 'ALL', '-seg_max_retry', '10']


def recording_hls_opts(url: str, live: bool) -> list:
    opts = hls_opts(url)
    if not opts or not live:
        return opts
    host = urlsplit(url).hostname or ''
    if host.endswith('.cdn.ngenix.net'):
        # Zabava can drop TLS between HLS requests. Fetch segments on fresh
        # connections and keep one request in flight per input.
        return [*opts, '-http_persistent', '0', '-http_multiple', '0', '-live_start_index', '-2']
    return [*opts, '-live_start_index', '-3']


def resolve_variant_url(url: str, user_agent: str = 'Mozilla/5.0', referer: Optional[str] = None,
                         target_height: int = TARGET_HEIGHT,
                         target_bitrate_kbps: int = TARGET_BITRATE_KBPS,
                         request_headers: Optional[dict] = None,
                         *, fresh_live: bool = False) -> Optional[str]:
    """Возвращает URL наиболее подходящего варианта HLS для мастер-плейлиста,
    либо исходный URL без изменений, если это не мастер-плейлист или
    что-то пошло не так. В режиме fresh_live устаревшие и недоступные
    плейлисты отклоняются, а относительный вариант учитывает редирект."""
    if not url or '.m3u8' not in url:
        return None if fresh_live else url

    headers = {'User-Agent': user_agent}
    if referer:
        headers['Referer'] = referer
    if request_headers:
        headers.update(request_headers)
    if fresh_live:
        headers['Cache-Control'] = 'no-cache'
    text = None
    manifest_url = url
    last_error = None
    for attempt in range(1 if fresh_live else 3):
        try:
            resp = requests.get(url, timeout=5, headers=headers)
            if resp.status_code == 200:
                text = resp.text
                if isinstance(getattr(resp, 'url', None), str) and resp.url:
                    manifest_url = resp.url
                break
            last_error = f'HTTP {resp.status_code}'
            if resp.status_code not in (408, 425, 429) and resp.status_code < 500:
                break
        except Exception as error:
            last_error = error
        if not fresh_live and attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    if text is None:
        logger.debug(f"StreamResolver: не удалось получить плейлист для выбора качества: {last_error}")
        return None if fresh_live else url

    if fresh_live and (not text.lstrip().startswith('#EXTM3U') or '#EXT-X-ENDLIST' in text):
        return None
    if '#EXT-X-STREAM-INF' not in text:
        if fresh_live:
            return manifest_url if '#EXTINF:' in text else None
        return url  # не мастер-плейлист — выбирать не из чего

    lines = [l.strip() for l in text.strip().split('\n')]
    variants = []
    for i, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF'):
            continue
        bw_match = re.search(r'BANDWIDTH=(\d+)', line)
        res_match = re.search(r'RESOLUTION=\d+x(\d+)', line)
        bandwidth = int(bw_match.group(1)) if bw_match else 0
        height = int(res_match.group(1)) if res_match else None
        variant_url = next((l for l in lines[i + 1:] if l and not l.startswith('#')), None)
        if variant_url:
            variants.append((bandwidth, height, variant_url))

    if not variants:
        return None if fresh_live else url

    budget_bps = target_bitrate_kbps * 1000
    # Сначала сузим до вариантов не выше целевой высоты (если она известна).
    within_height = [v for v in variants if v[1] is not None and v[1] <= target_height]
    pool = within_height or variants

    # Внутри отобранных — лучшее качество, укладывающееся в битрейт-бюджет;
    # если совсем ничего не укладывается, берём наименее прожорливый вариант.
    within_budget = [v for v in pool if v[0] <= budget_bps]
    chosen = max(within_budget, key=lambda v: v[0]) if within_budget else min(pool, key=lambda v: v[0])

    chosen_url = urljoin(manifest_url, chosen[2])

    if chosen_url != url:
        logger.info(f"StreamResolver: выбран вариант {chosen[1] or '?'}p / {chosen[0] // 1000} kbps")
    return chosen_url
