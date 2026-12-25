# core/link_resolver.py
"""Резолвит произвольную ссылку (YouTube/VK/RuTube/Twitch/страница с медиа)
в прямой(ые) URL для ffmpeg через yt-dlp.

Без скачивания и без перекодирования: yt-dlp только узнаёт, ГДЕ лежит
уже закодированный поток (и есть ли отдельно audio-only дорожка — так
устроено у YouTube на большинстве разрешений), а копирует байты в файл
уже наш ffmpeg через '-c copy', как и для обычных IPTV-каналов.

У многих сайтов российских телеканалов (программные страницы вроде
otr-online.ru) нет отдельного экстрактора в yt-dlp, но сама прямая
ссылка на HLS/DASH прямо лежит открытым текстом в HTML/JS страницы —
так устроено у большинства встраиваемых плееров (webcaster.pro и т.п.).
Поэтому если yt-dlp не справился, вторым шагом просто ищем .m3u8/.mpd
в исходнике страницы.

Известное ограничение: некоторые CDN (например cdnvideo.ru — плеер
"Aloha", встречается на otr-online.ru) отдают 403 на найденную ссылку
независимо от User-Agent/Referer/Origin — похоже, доступ подписывается
токеном, который генерирует JS самого плеера, а не проверяется по
заголовкам. Обойти это без разбора конкретного JS нельзя, а разбирать
JS каждого такого сайта — не масштабируется. В таких случаях резолвер
просто вернёт ok=False с понятной причиной ("HTTP 403…" от ffmpeg/
проверки потока выше по стеку), а не будет тихо ломаться.
"""
import concurrent.futures
import html
import json
import re
import select
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import requests

try:
    import yt_dlp
    YTDLP_AVAILABLE = True
except ImportError:
    YTDLP_AVAILABLE = False

from core.download_availability import (MESSAGES as DOWNLOAD_MESSAGES, classify_1tv_page,
                                        direct_live_page, one_tv_host, probe_hls, provider_status)
from core.video_page_url import normalize_mail_url, yandex_preview_id, extract_yandex_source
from utils.config import Config
from utils.logger import logger

# Голое "Mozilla/5.0" читается частью сайтов (замечено на tass.ru) как явный
# признак бота и получает HTTP 403 — полноценная строка настоящего браузера
# проходит без вопросов.
_DEFAULT_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 '
               '(KHTML, like Gecko) Version/17.0 Safari/605.1.15')

TARGET_HEIGHT = 720


def _format_selector(target_height: int = TARGET_HEIGHT) -> str:
    """h264+aac в приоритете (максимальная совместимость плеера/Finder),
    иначе — лучшее, что есть в пределах target_height, иначе — вообще
    лучшее. Параметризовано (не модульная константа) — раздел "Загрузки"
    просит конкретное разрешение от пользователя, а не всегда 720p."""
    return (
        f'bv*[height<={target_height}][vcodec^=avc1]+ba[acodec^=mp4a]/'
        f'bv*[height<={target_height}]+ba/'
        f'b[height<={target_height}]/best'
    )

# Жадный '+' (не '+?'), несмотря на риск "слишком длинного" совпадения:
# у ряда CDN (tvzvezda.ru — Wowza-подобный путь "…video.mp4/index.m3u8")
# .mp4 — это часть ПУТИ к настоящему плейлисту, а не сама ссылка; с
# нежадным квантификатором regex останавливался на первом попавшемся
# ".mp4" и обрубал ссылку до "/index.m3u8", которая как раз и отвечает.
# Жадный вариант сам находит самое дальнее (то есть самое полное)
# расширение внутри одного URL-токена — а токен всё равно ограничен
# символами кавычек/пробелов из класса ниже, так что перехватить лишнее
# (кусок соседнего URL) он не может.
_STREAM_URL_TAIL = r'(?:https?:)?\\?/\\?/[^\s"\'<>\\]+\.(?:m3u8|mpd|mp4)'
# Большинство встраиваемых плееров кладут ссылку на поток под ключом
# source (JS-объект, JSON-конфиг или query-параметр вида ...&source=//..)
# — ищем именно так в первую очередь, иначе жадный общий поиск слишком
# легко подхватывает URL самого плеера-обёртки, а не то, что внутри него.
_SOURCE_KEY_RE = re.compile(r'source["\']?\s*[:=]\s*["\']?(' + _STREAM_URL_TAIL + r')', re.IGNORECASE)
_STREAM_URL_RE = re.compile(_STREAM_URL_TAIL, re.IGNORECASE)
_TITLE_RE = re.compile(r'<title[^>]*>([^<]+)</title>', re.IGNORECASE)
_OG_IMAGE_RE = re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', re.IGNORECASE)
# У некоторых сайтов сама страница рендерит видео через JS-компонент,
# который в нашем встроенном браузере (WKWebView) не хочет отрисовываться
# (замечено на otr-online.ru: обычные новостные статьи, в отличие от
# программных страниц, кладут плеер в Vue-компонент, который просто не
# гидрируется в WKWebView) — а вот прямая ссылка на сам плеер-фрейм,
# которую сайты для того и публикуют в og:video (чтобы соцсети могли
# встроить видео у себя), открывается и работает нормально.
_OG_VIDEO_RE = re.compile(r'<meta[^>]+property=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']', re.IGNORECASE)
# webcaster.pro (используется на otr-online.ru и, вероятно, других
# российских телеканалах) не кладёт .m3u8 прямо в HTML страницы —
# сама страница плеера лишь ссылается на XML-конфиг ("data-config"),
# тот в ответ даёт ещё один XML с адресом "media/start", а уже ОН,
# при обращении, отдаёт финальный редирект-XML со списком .m3u8-дорожек.
# Проверено вручную на конкретном примере — см. _resolve_webcaster_player.
_WEBCASTER_CONFIG_RE = re.compile(r'data-config=["\'][^"\']*config=([^"\'&]+)', re.IGNORECASE)
_XML_VIDEO_RE = re.compile(r'<video><!\[CDATA\[([^\]]+)]]></video>', re.IGNORECASE)
_XML_TRACK_RE = re.compile(r'<track[^>]*><!\[CDATA\[([^\]]+\.m3u8[^\]]*)]]></track>', re.IGNORECASE)
# "vipler" — общий видеоплеер сети сайтов (iz.ru, ren.tv, 5-tv.ru,
# sport-express.ru — виден общий словарь тем в его собственном JS,
# window.config...themes={"ren.tv":...,"iz.ru":...,"5-tv.ru":...}).
# Статья вставляет видео как <iframe class="igi-player" src="/video/embed/<id>">
# прямо в статический HTML (не через JS-гидратацию) — а сама embed-страница
# в свою очередь публикует ссылку на поток открытым текстом в
# window.config = {...,"sources":[{"hls":"...","reserve":{"mp4":"..."}}]};
# — ни yt-dlp, ни общий _STREAM_URL_RE её не видят (тег iframe, а не
# прямая ссылка в самой статье), но и браузер не нужен: одного HTTP-запроса
# к embed-странице достаточно.
_VIPLER_IFRAME_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']*/video/embed/\d+[^"\']*)["\']', re.IGNORECASE)
_VIPLER_HLS_RE = re.compile(r'"hls"\s*:\s*"([^"]+)"')
_VIPLER_MP4_RE = re.compile(r'"reserve"\s*:\s*\{\s*"mp4"\s*:\s*"([^"]+)"')
_VIPLER_DURATION_RE = re.compile(r'property=["\']video:duration["\'][^>]+content=["\']([\d.]+)["\']', re.IGNORECASE)
# Многие новостные сайты (don24.ru и т.п.) вставляют видео как VK-плеер
# в "embed"-формате — <iframe src="https://vkvideo.ru/video_ext.php?oid=X&id=Y">
# — а не как обычную ссылку на страницу видео (vk.com/video-X_Y или
# vkvideo.ru/video-X_Y), которую понимает штатный VK-экстрактор yt-dlp.
# oid/id из embed-URL и есть та же пара, что и в "video{oid}_{id}" — не
# нужно ничего разбирать глубже, просто собираем каноническую ссылку и
# отдаём её тому же yt-dlp.
_VK_EMBED_RE = re.compile(r'vk(?:video)?\.(?:ru|com)/video_ext\.php\?oid=(-?\d+)&(?:amp;)?id=(\d+)', re.IGNORECASE)
_VK_LIVE_RE = re.compile(
    r'^(https?://(?:(?:m|new|vksport)\.)?vk(?:video)?\.(?:ru|com)/)live(-\d+_\d+.*)$',
    re.IGNORECASE)
_NEXTCLOUD_SHARE_RE = re.compile(r'^(https?://[^/]+/s/[A-Za-z0-9]+)')
_SMOTRIM_RE = re.compile(r'^https?://(?:www\.)?smotrim\.ru/', re.IGNORECASE)
_SMOTRIM_VIDEO_ID_RE = re.compile(r'(?:/video/(?:id/)?|playing_video=)(\d+)')
_TVZVEZDA_RE = re.compile(r'^https?://(?:www\.)?tvzvezda\.ru/', re.IGNORECASE)
_TVZVEZDA_STATE_RE = re.compile(r'<script id=["\']tvzvezda-state["\'][^>]*>(.*?)</script>', re.DOTALL)
_TV1_PLAYLIST_RE = re.compile(r'data-playlist-url=["\']([^"\']+)["\']', re.IGNORECASE)
_REN_CDN_RE = re.compile(r'"([^"<>\s]*\.cdnvideo\.ru[^"<>\s]*\.mp4)"', re.IGNORECASE)


def _find_tvzvezda_video(node, path: str):
    if isinstance(node, dict):
        media = node.get('media')
        if node.get('url') == path and isinstance(media, dict):
            video = media.get('video')
            if isinstance(video, dict) and video.get('url'):
                return video['url'], node.get('title') or ''
        for value in node.values():
            found = _find_tvzvezda_video(value, path)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_tvzvezda_video(value, path)
            if found:
                return found
    return None


def _resolve_known_site(url: str, timeout: int, *, for_download: bool = False) -> Optional['LinkInfo']:
    """Проверенные прямые пути из srch-dwnld для сайтов со сломанным generic yt-dlp."""
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': url}
    if '1tv.ru/' in url.lower():
        if for_download and direct_live_page(url):
            return _download_deferred("live")
        onetv = _resolve_1tv(url, timeout, for_download=for_download)
        if onetv is not None:
            return onetv
        onetv = _resolve_1tv_playlist(url, timeout, for_download=for_download)
        if onetv is not None:
            return onetv

    if urlparse(url).hostname in ('ren.tv', 'www.ren.tv'):
        ren = _resolve_ren_platformcraft(url, timeout)
        if ren is not None:
            return ren

    nextcloud = _NEXTCLOUD_SHARE_RE.match(url)
    if nextcloud:
        share_url = nextcloud.group(1).rstrip('/')
        title = 'media'
        try:
            page = requests.get(share_url, headers=headers, timeout=timeout).text
            title_match = re.search(r'<meta property=["\']og:title["\'] content=["\']([^"\']+)',
                                    page, re.IGNORECASE)
            if title_match:
                title = re.sub(r'\.[A-Za-z0-9]{2,5}$', '', html.unescape(title_match.group(1)))
        except requests.RequestException:
            pass
        return LinkInfo(ok=True, title=title, video_url=f'{share_url}/download', headers=headers)

    if _SMOTRIM_RE.match(url):
        video_id = _SMOTRIM_VIDEO_ID_RE.search(url)
        if video_id:
            try:
                response = requests.get(f'https://player-api.smotrim.ru/api/v1/video/{video_id.group(1)}',
                                        headers=headers, timeout=timeout)
                payload = (response.json().get('data') or {})
                stream_url = (payload.get('streams') or {}).get('m3u8')
                if stream_url:
                    title = ((payload.get('fragment') or {}).get('title')
                             or (payload.get('episode') or {}).get('title')
                             or (payload.get('brand') or {}).get('title') or url)
                    return LinkInfo(ok=True, title=title, video_url=stream_url, headers=headers)
            except (requests.RequestException, ValueError):
                pass

    if _TVZVEZDA_RE.match(url):
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
            state_match = _TVZVEZDA_STATE_RE.search(response.text)
            if state_match:
                state = json.loads(html.unescape(state_match.group(1)))
                found = _find_tvzvezda_video(state, urlparse(url).path.removesuffix('/player'))
                if found:
                    stream_url, title = found
                    return LinkInfo(ok=True, title=title or url, video_url=stream_url, headers=headers)
        except (requests.RequestException, ValueError, TypeError):
            pass
    return None


@dataclass
class LinkInfo:
    ok: bool
    title: str = ''
    thumbnail: str = ''
    is_live: bool = False
    duration: Optional[float] = None  # секунды; None для эфира или если источник её не сообщает
    video_url: Optional[str] = None
    audio_url: Optional[str] = None  # None, если поток уже единый (video_url содержит и звук)
    headers: Optional[dict] = None  # заголовки (в первую очередь User-Agent), нужные именно ДЛЯ ЭТОЙ ссылки
    player_url: Optional[str] = None  # og:video страницы — для режима браузера открываем его вместо самой страницы
    error: str = ''
    # True только для источников, где даже screen-capture фолбэк заведомо
    # бесполезен (см. _resolve_tass: сайт отдаёт страницу антибот-защиты,
    # и запись экрана такой страницы результата не даст) — тогда вызывающая
    # сторона (gui/app_window.py) должна показать error как есть, а не
    # тратить время на открытие браузерного окна.
    skip_browser_fallback: bool = False
    available_heights: tuple[int, ...] = ()
    # Authoritative source status, not the legacy duration-based recording hint.
    availability: str = "unknown"
    download_deferred: bool = False


def _download_deferred(state, info=None):
    return LinkInfo(ok=False, title=info.title if info else "",
                    thumbnail=info.thumbnail if info else "",
                    error=DOWNLOAD_MESSAGES[state], availability=state,
                    download_deferred=True, skip_browser_fallback=True)


def resolve_link(url: str, timeout: int = 15, target_height: int = TARGET_HEIGHT,
                 allow_tass_browser: bool = True, allow_browser_sniff: bool = True,
                 *, for_download: bool = False) -> LinkInfo:
    """Preserve the recording resolver; only the full-download path is gated."""
    if for_download and isinstance(url, str) and urlparse(url).path.lower().endswith(".m3u8"):
        state, _ = probe_hls(url, {"User-Agent": _DEFAULT_UA}, timeout)
        if state == "open_playlist":
            return _download_deferred(state)
    info = _resolve_link(url, timeout, target_height, allow_tass_browser, allow_browser_sniff,
                         for_download=for_download)
    if not for_download or info.download_deferred:
        return info
    if info.availability in DOWNLOAD_MESSAGES:
        return _download_deferred(info.availability, info)
    if info.ok and info.video_url:
        headers = info.headers or {"User-Agent": _DEFAULT_UA, "Referer": url}
        state, duration = probe_hls(info.video_url, headers, timeout)
        if state == "open_playlist":
            return _download_deferred(state, info)
        if state == "closed" and duration:
            # First Channel may expose an already-closed fragment rather than
            # the full episode. Compare real playlist duration against its
            # video_materials metadata; do not silently return a partial file.
            if (one_tv_host(url) and isinstance(info.duration, (float, int))
                    and info.duration - duration > max(60, info.duration * .1)):
                deferred = _download_deferred("unconfirmed", info)
                deferred.error = "Длительность плейлиста меньше заявленной. Полная запись выпуска не подтверждена."
                return deferred
            if not info.duration:
                info.duration = duration
    return info


def _resolve_link(url: str, timeout: int = 15, target_height: int = TARGET_HEIGHT,
                  allow_tass_browser: bool = True, allow_browser_sniff: bool = True,
                  *, for_download: bool = False) -> LinkInfo:
    """Разбирает страницу/ссылку: сперва через yt-dlp, а если для этого
    сайта у него нет экстрактора — пробует найти прямую ссылку на поток
    прямо в HTML страницы, а если и там пусто (сайт рисует плеер через
    JS) — последним рубежом открывает её в настоящем браузерном движке
    и слушает его собственные сетевые запросы (см. _resolve_via_browser_sniff).
    Ничего не скачивает.

    target_height влияет только на выбор варианта у yt-dlp (там реально
    есть из чего выбирать) — у HTML-скрейпа и sniff-пути отдаётся то, что
    нашлось; если это HLS-мастер-плейлист, конкретный битрейт под
    target_height выбирается позже, при сборке команды ffmpeg
    (см. core/stream_resolver.py: resolve_variant_url).

    allow_tass_browser=False пропускает _resolve_tass — та по-настоящему
    открывает ВИДИМОЕ окно Chrome (антибот TASS блокирует headless, см.
    core/tass_provider.py), это оправдано только когда пользователь сам
    сейчас явно запросил именно эту ссылку (клик записи/добавление),
    а не для фоновых непрошеных проверок вроде статус-опроса списка ссылок
    при старте приложения — там нельзя молча выскакивать браузерным окном."""
    if not url:
        return LinkInfo(ok=False, error="Пустая ссылка")

    url = normalize_mail_url(url.strip())
    if yandex_preview_id(url):
        try:
            response = requests.get(url, headers={'User-Agent': _DEFAULT_UA}, timeout=timeout)
            response.raise_for_status()
            url = extract_yandex_source(response.text, url)
        except (requests.RequestException, ValueError) as error:
            logger.info(f"LinkResolver: новое правило Яндекса не подошло, пробуем прежний обработчик: {error}")

    known_site = (_resolve_known_site(url, timeout, for_download=True) if for_download
                  else _resolve_known_site(url, timeout))
    if known_site is not None:
        logger.info(f"LinkResolver: использован прямой резолвер для '{url}'")
        return known_site

    # yt-dlp понимает VK video-ID, но не равнозначный URL трансляции /live-ID.
    url = _VK_LIVE_RE.sub(r'\1video\2', url)

    ytdlp_result = None
    if YTDLP_AVAILABLE:
        ytdlp_result = (_resolve_via_ytdlp(url, timeout, target_height, for_download=True)
                        if for_download else _resolve_via_ytdlp(url, timeout, target_height))
        if ytdlp_result.ok or (for_download and ytdlp_result.availability in DOWNLOAD_MESSAGES):
            return ytdlp_result

    fallback = _resolve_via_html_scrape(url, timeout, target_height)
    if fallback.ok:
        if ytdlp_result is not None:
            logger.info(f"LinkResolver: yt-dlp не знает '{url}', нашли поток напрямую в HTML")
        return fallback

    from core.expanded_resolver import resolve_expanded
    expanded = resolve_expanded(url, timeout, target_height, allow_browser=allow_browser_sniff)
    if expanded is not None and expanded.ok:
        logger.info('LinkResolver: сработал дополнительный обработчик srch-dwnld')
        return expanded

    # tass.ru отдаёт открытую страницу антибот-защиты (ServicePipe) даже
    # настоящему WebKit-движку (проверено вручную) — ни yt-dlp, ни HTML-
    # скрейп, ни sniff ниже до статьи не доберутся, так что не тратим на
    # sniff ещё ~80с впустую. См. core/tass_provider.py про то, как читаем
    # поток из уже открытого пользователем Chrome вместо обхода защиты.
    if 'tass.ru' in url.lower():
        if not allow_tass_browser:
            return LinkInfo(ok=False, skip_browser_fallback=True,
                             error="TASS: статус не проверялся автоматически (антибот требует "
                                   "видимого окна браузера) — нажмите на ссылку, чтобы проверить")
        tass_result = _resolve_tass(url)
        if tass_result is not None:
            return tass_result

    # 1tv.ru рисует плеер через JS (iframe на static.1tv.ru появляется уже
    # после гидратации React) — ни у yt-dlp, ни в сыром HTML ссылки нет.
    # Но сам JS-плеер внутри просто дёргает свой собственный публичный
    # JSON-эндпоинт по числовому id из URL — тот же вызов можно сделать
    # напрямую, без браузера вообще (см. _resolve_1tv).
    onetv = _resolve_1tv(url, timeout)
    if onetv is not None:
        return onetv

    if not allow_browser_sniff:
        return fallback if fallback.title else (ytdlp_result or fallback)

    # Ни у yt-dlp, ни в сыром HTML ничего не нашлось — если у страницы
    # есть своя embed-страница (og:video), сначала пробуем прогнать через
    # браузер именно её (там меньше постороннего шума в сетевых запросах,
    # чем на всей статье), иначе — саму страницу.
    sniff_target = fallback.player_url or url
    sniffed = _resolve_via_browser_sniff(sniff_target, url, timeout)
    if not sniffed:
        # На практике этот шаг реально нестабилен (прямые замеры на
        # smotrim.ru: около трети попыток срываются без явной причины —
        # окно браузера просто не успевает поймать нужный сетевой запрос
        # с первого раза), а это последний рубеж распознавания — если он
        # не сработал, ссылка целиком уходит в "недоступно". Одна повторная
        # попытка почти всегда решает дело и стоит времени только в уже и
        # так самом медленном/редком случае — на быстрый успешный путь
        # никак не влияет.
        logger.info(f"LinkResolver: sniff-браузер не нашёл поток с первой попытки для '{url}', пробуем ещё раз")
        sniffed = _resolve_via_browser_sniff(sniff_target, url, timeout)
    if sniffed:
        stream_url, body = sniffed
        if stream_url.split('?', 1)[0].lower().endswith('.mp4'):
            duration = _probe_mp4_duration(stream_url, url, timeout)
        else:
            duration = _detect_duration(body, stream_url, url, timeout) if body else None
        logger.info(f"LinkResolver: нашли поток для '{url}' через встроенный браузер")
        return LinkInfo(ok=True, title=fallback.title or url, thumbnail=fallback.thumbnail,
                         is_live=duration is None, duration=duration,
                         video_url=stream_url, player_url=fallback.player_url,
                         headers={'User-Agent': _DEFAULT_UA, 'Referer': url})

    if ytdlp_result is not None:
        # Если запасной путь дошёл до конкретной причины (нашли ссылку на
        # поток, но источник её не отдаёт) — это полезнее, чем общее
        # "нет экстрактора" от yt-dlp.
        if fallback.title:
            return fallback
        return ytdlp_result  # иначе исходная ошибка yt-dlp обычно информативнее
    return fallback


_TASS_BROWSER_TIMEOUT = 90.0


def _resolve_tass(url: str) -> Optional[LinkInfo]:
    """См. core/tass_provider.py — отдельный, изолированный от остального
    резолвера путь для tass.ru: сайт отдаёт открытую антибот-страницу
    (ServicePipe) обычному HTTP-запросу, поэтому вместо попытки её обойти
    запускаем настоящий браузерный движок (Playwright + его собственный
    Chromium — не системный Chrome, работает даже если Chrome вообще не
    установлен) и читаем то, что он сам находит на странице. Возвращает
    None только если сама попытка не удалась технически (Playwright/
    Chromium не установлены) — иначе (видео не нашлось) возвращает
    ok=False с понятной причиной, а не молча проваливается дальше по
    цепочке (skip_browser_fallback=True — наш screen-capture фолбэк той же
    антибот-страницы всё равно ничего полезного не запишет)."""
    from core.tass_provider import TassProvider

    logger.info(f"[TASS] URL detected: {url}")
    logger.info("[TASS] Trying HTTP extraction")
    try:
        resp = requests.get(url, headers={'User-Agent': _DEFAULT_UA}, timeout=8)
        logger.info(f"[TASS] HTTP status: {resp.status_code}")
    except Exception as e:
        logger.info(f"[TASS] HTTP extraction failed: {e}")
    logger.info("[TASS] Browser fallback")

    provider = TassProvider()
    if not provider.is_available():
        # Реально должно случаться только в dev-окружении без `pip install
        # playwright` — в собранном приложении пакет всегда есть, а сам
        # браузер (Chrome или Chromium) provider.resolve() при необходимости
        # находит/скачивает сам, без участия пользователя (см.
        # core/tass_provider.py:_launch_browser).
        logger.warning("[TASS] Пакет playwright не установлен в этой среде")
        return LinkInfo(
            ok=False, skip_browser_fallback=True,
            error="Не удалось запустить встроенный браузер для скачивания с TASS "
                  "(модуль playwright не установлен). В терминале проекта: pip install playwright",
        )

    result = provider.resolve(url, timeout=_TASS_BROWSER_TIMEOUT)
    if not result:
        return LinkInfo(
            ok=False, skip_browser_fallback=True,
            error=(
                "TASS блокирует автоматический доступ (антибот ServicePipe), а видео на странице "
                "не нашлось даже через встроенный браузер за отведённое время. Подробности — в логе "
                "(строки [TASS])."
            ),
        )
    return LinkInfo(ok=True, title=result.get('title') or url, video_url=result['video_url'],
                     headers=result['headers'], is_live=False)


def _resolve_via_browser_sniff(sniff_url: str, referer: str, timeout: int) -> Optional[tuple]:
    """Открывает sniff_url в настоящем WKWebView (gui/browser_capture.py
    --sniff, отдельным процессом — pywebview не может делить run loop с
    остальным приложением, тот же приём, что и в core/recorder.py для
    записи браузером) и слушает её собственные fetch/XHR/<video src> —
    почти любой JS-плеер (hls.js и т.п.) всё равно тянет .m3u8/.mpd/.mp4
    одним из этих способов, просто в сыром HTML этого не видно. Возвращает
    (url, тело-или-пустая-строка) первой найденной и отвечающей ссылки,
    либо None, если ничего не нашлось или окно не поднялось за таймаут.

    Если плеер живёт в чужом origin (<iframe>, вставленный уже после
    гидратации — до него не дотянуться скриптом сниффера), browser_capture.py
    вместо STREAM: печатает IFRAME:<url его src> — тут пробуем довести ЕГО
    до потока через уже готовую цепочку webcaster.pro, тот же путь, что и
    для og:video-ссылок, найденных прямо в статическом HTML."""
    try:
        proc = subprocess.Popen(
            Config.browser_capture_command(sniff_url, '--sniff'),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    except Exception as e:
        logger.warning(f"LinkResolver: не удалось запустить sniff-браузер: {e}")
        return None

    # Независимо от timeout самого HTTP-резолва — sniff нужен свой запас:
    # окну надо подняться, странице догрузиться и плееру начать тянуть
    # поток. Некоторые сайты (otr-online.ru — уже задокументировано выше
    # по коду) реально грузятся 15-20с — при более коротком таймауте
    # evaluate_js успевал привязаться, но сканеру не хватало времени найти
    # то, что появилось буквально в последнюю секунду перед закрытием окна.
    # gui/browser_capture.py сам закрывается по своему сторожевому таймеру
    # (40с), тут просто небольшой запас поверх него.
    stream_url = None
    iframe_url = None
    deadline = time.time() + 46.0
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            except Exception:
                ready = [proc.stdout]
            if not ready:
                continue
            line = proc.stdout.readline()
            if not line:
                continue
            line = line.strip()
            if line.startswith('STREAM:'):
                stream_url = line[len('STREAM:'):]
                break
            if line.startswith('IFRAME:'):
                iframe_url = line[len('IFRAME:'):]
                break
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

    if iframe_url and 'webcaster.pro' in iframe_url:
        # min(...) — _resolve_webcaster_player гоняет попытки параллельно
        # (см. _webcaster_get), так что общее время ближе к ОДНОЙ попытке,
        # а не к их сумме — можно позволить каждой попытке чуть больше
        # времени, не растягивая при этом весь бюджет sniff'а.
        webcaster_stream = _resolve_webcaster_player(iframe_url, referer, min(timeout, 7))
        if webcaster_stream:
            logger.info(f"LinkResolver: довели iframe '{iframe_url}' (найден браузером) до потока через webcaster.pro")
            stream_url = webcaster_stream

    if not stream_url:
        return None

    body = _probe_stream(stream_url, referer, timeout)
    if body is None:
        logger.warning(f"LinkResolver: sniff-браузер нашёл поток '{stream_url}', но он недоступен")
        return None
    return stream_url, body


def _resolve_via_ytdlp(url: str, timeout: int, target_height: int = TARGET_HEIGHT, referer: str = '',
                       *, for_download: bool = False) -> LinkInfo:
    opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'format': _format_selector(target_height),
        'socket_timeout': timeout,
        # Upcoming and processing events may have no formats yet. Keep their
        # explicit status instead of forcing an ordinary extraction error.
        **({'ignore_no_formats_error': True} if for_download else {}),
        **({'http_headers': {'User-Agent': _DEFAULT_UA, 'Referer': referer}} if referer else {}),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            from core.yt_dlp_compat import VKIE, OdnoklassnikiIE
            ydl.add_info_extractor(VKIE(ydl))
            ydl.add_info_extractor(OdnoklassnikiIE(ydl))
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        logger.warning(f"LinkResolver: yt-dlp не смог разобрать '{url}': {e}")
        return LinkInfo(ok=False, error=str(e)[:200])

    if info is None:
        return LinkInfo(ok=False, error="Пустой ответ от источника")

    title = info.get('title') or url
    thumbnail = info.get('thumbnail') or ''
    availability = provider_status(info)
    if for_download and availability in DOWNLOAD_MESSAGES:
        return _download_deferred(availability, LinkInfo(False, title=title, thumbnail=thumbnail))
    is_live = bool(info.get('is_live'))
    duration = info.get('duration') if not is_live else None

    requested = info.get('requested_formats')
    if requested and len(requested) >= 2:
        video_url = requested[0].get('url')
        audio_url = requested[1].get('url')
        headers = requested[0].get('http_headers') or info.get('http_headers')
    else:
        video_url = (requested[0].get('url') if requested else None) or info.get('url')
        audio_url = None
        headers = (requested[0].get('http_headers') if requested else None) or info.get('http_headers')

    if not video_url:
        return LinkInfo(ok=False, title=title, thumbnail=thumbnail,
                         error="Не удалось получить прямую ссылку на поток",
                         availability=availability)

    # yt-dlp's generic 'html5'-экстрактор просто берёт первый <audio>/<video>
    # тег со страницы — если настоящее видео рендерится через JS (как часто
    # бывает у российских новостных сайтов), а на странице ЕЩЁ и есть, скажем,
    # радио-плеер (обычный <audio>), он уверенно вернёт этот radio-поток как
    # "видео" (vcodec: none) — на выходе шум вместо кадра при живом звуке.
    vcodec = (requested[0].get('vcodec') if requested else None) or info.get('vcodec')
    if vcodec == 'none':
        logger.warning(f"LinkResolver: yt-dlp ({info.get('extractor')}) нашёл только аудио-поток "
                        f"для '{url}' — это не видео, игнорируем")
        return LinkInfo(ok=False, title=title, thumbnail=thumbnail,
                         error="Найден только звук без видео (похоже, реальное видео на JS)")

    # Некоторые источники (например VK: vkvd*.okcdn.ru) выдают подписанные
    # ссылки, привязанные к User-Agent, с которым их запросил yt-dlp — с
    # любым другим значением CDN отвечает HTTP 400, даже если сама ссылка
    # верна. Поэтому дальше используем именно эти заголовки, а не свой
    # дефолтный User-Agent.
    return LinkInfo(ok=True, title=title, thumbnail=thumbnail, is_live=is_live, duration=duration,
                     video_url=video_url, audio_url=audio_url, headers=headers,
                     available_heights=_video_heights(info), availability=availability)


_ONETV_NEWS_ID_RE = re.compile(
    r'1tv\.ru/(?:n/|news/\d{4}-\d{2}-\d{2}/)(\d+)(?:[-/?#]|$)',
    re.IGNORECASE)


def _resolve_1tv(url: str, timeout: int, *, for_download: bool = False) -> Optional[LinkInfo]:
    """Короткие /n/<id> и полные /news/<date>/<id>-<slug> ссылки 1tv.ru
    указывают на один материал. Статьи рисуют плеер JS-ом (EUMP, static.1tv.ru) —
    в сыром HTML ссылки нет. Но сам плеер после гидратации просто дёргает
    свой публичный JSON: https://www.1tv.ru/video_materials.json?news_id=<id>
    (тип запроса "11" = news_id — виден в query-параметре встраиваемого
    iframe, static.1tv.ru/eump/embeds/public_vod.html?v=<id>:11, разобранном
    вручную из initializers/public_vod.js). Тот же вызов делаем напрямую —
    без браузера вообще, быстрее и надёжнее sniff-а. Возвращает None, если
    URL не похож на /n/<id> или запрос не удался — тогда resolve_link()
    просто идёт дальше по обычной цепочке."""
    match = _ONETV_NEWS_ID_RE.search(url)
    if not match:
        return None
    news_id = match.group(1)
    api_url = f"https://www.1tv.ru/video_materials.json?news_id={news_id}&single=true"
    try:
        resp = requests.get(api_url, headers={'User-Agent': _DEFAULT_UA, 'Referer': url}, timeout=timeout)
        if resp.status_code != 200:
            logger.debug(f"LinkResolver/1tv: '{api_url}' ответил HTTP {resp.status_code}")
            return None
        items = resp.json()
        if not items:
            return None
        item = items[0]
    except Exception as e:
        logger.debug(f"LinkResolver/1tv: не удалось разобрать '{url}': {e}")
        return None

    if for_download and provider_status(item) in DOWNLOAD_MESSAGES:
        return _download_deferred(provider_status(item))
    sources = item.get('sources') or []
    stream_url = next((s['src'] for s in sources if s.get('type') == 'application/x-mpegURL'), None)
    if not stream_url:
        stream_url = next((s['src'] for s in sources if s.get('src')), None)
    if not stream_url:
        # Актуальный API также отдаёт готовые MP4 в mbr (hd/sd/ld).
        # Это запасной путь, если поле sources снова изменится на стороне 1tv.
        variants = {source.get('name'): source.get('src')
                    for source in (item.get('mbr') or []) if source.get('src')}
        stream_url = next((variants.get(quality) for quality in ('hd', 'sd', 'ld')
                           if variants.get(quality)), None)
    if not stream_url:
        return None
    if stream_url.startswith('//'):
        stream_url = 'https:' + stream_url

    logger.info(f"LinkResolver/1tv: нашли поток для '{url}' через video_materials.json")
    return LinkInfo(ok=True, title=item.get('title', url), thumbnail=item.get('poster', ''),
                     is_live=False, duration=item.get('duration'), video_url=stream_url,
                     availability=provider_status(item), headers={'User-Agent': _DEFAULT_UA, 'Referer': url})


def _resolve_1tv_playlist(url: str, timeout: int, *, for_download: bool = False) -> Optional[LinkInfo]:
    """Выпуски /shows/ и короткие /-/ ссылки содержат URL плейлиста плеера."""
    try:
        page = requests.get(url, headers={'User-Agent': _DEFAULT_UA}, timeout=timeout)
        page.raise_for_status()
        if for_download:
            availability = classify_1tv_page(page.url, page.text)
            if availability in DOWNLOAD_MESSAGES:
                return _download_deferred(availability)
        match = _TV1_PLAYLIST_RE.search(page.text)
        if not match:
            return None
        playlist_url = urljoin(page.url, html.unescape(match.group(1)))
        playlist = requests.get(playlist_url, headers={'User-Agent': _DEFAULT_UA, 'Referer': page.url},
                                timeout=timeout)
        playlist.raise_for_status()
        items = playlist.json()
        if not isinstance(items, list) or not items:
            return None
        video_id = re.search(r'[?&]video_id=(\d+)', playlist_url)
        item = next((entry for entry in items if isinstance(entry, dict)
                     and str(entry.get('uid')) == video_id.group(1)), None) if video_id else None
        if item is None:
            if for_download and video_id:
                return None
            item = items[0]
        if for_download and provider_status(item) in DOWNLOAD_MESSAGES:
            return _download_deferred(provider_status(item))
        variants = {entry.get('name'): entry.get('src') for entry in item.get('mbr', [])
                    if isinstance(entry, dict) and entry.get('src')}
        stream_url = next((entry.get('src') for entry in item.get('sources', [])
                           if isinstance(entry, dict) and entry.get('type') == 'application/x-mpegURL'
                           and entry.get('src')), None)
        if not stream_url:
            stream_url = next((variants.get(quality) for quality in ('hd', 'sd', 'ld')
                               if variants.get(quality)), None)
        if not stream_url:
            return None
        if stream_url.startswith('//'):
            stream_url = 'https:' + stream_url
        logger.info("LinkResolver/1tv: нашли поток выпуска через плейлист %s", playlist_url)
        return LinkInfo(ok=True, title=item.get('title') or url, thumbnail=item.get('poster', ''),
                        duration=item.get('duration'), video_url=stream_url, is_live=False,
                        availability=provider_status(item), headers={'User-Agent': _DEFAULT_UA, 'Referer': page.url})
    except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError) as exc:
        logger.debug("LinkResolver/1tv: плейлист выпуска недоступен для %s: %s", url, exc)
        return None


def _resolve_ren_platformcraft(url: str, timeout: int) -> Optional[LinkInfo]:
    """Новые страницы РЕН отдают MP4 CDN в серверных данных platformcraft."""
    try:
        page = requests.get(url, headers={'User-Agent': _DEFAULT_UA}, timeout=timeout)
        page.raise_for_status()
        match = _REN_CDN_RE.search(page.text)
        if not match:
            return None
        cdn_url = json.loads('"' + match.group(1) + '"')
        parsed = urlparse('http://' + cdn_url)
        if not parsed.hostname or not parsed.hostname.endswith('.cdnvideo.ru') or not parsed.path.endswith('.mp4'):
            return None
        stream_url = parsed.geturl()
        if _probe_stream(stream_url, page.url, timeout) is None:
            return None
        title_match = _TITLE_RE.search(page.text)
        duration_match = _VIPLER_DURATION_RE.search(page.text)
        duration = float(duration_match.group(1)) if duration_match else None
        title = html.unescape(title_match.group(1)).strip() if title_match else url
        logger.info("LinkResolver/ren: нашли MP4 через platformcraft для %s", url)
        return LinkInfo(ok=True, title=title, is_live=False, duration=duration,
                        video_url=stream_url,
                        headers={'User-Agent': _DEFAULT_UA, 'Referer': page.url})
    except (requests.RequestException, ValueError, TypeError) as exc:
        logger.debug("LinkResolver/ren: platformcraft недоступен для %s: %s", url, exc)
        return None


# Общий пул для гонки параллельных попыток в _webcaster_get — так все
# запросы одного шага стартуют одновременно, а не ждут по очереди, пока
# предыдущий провалится по своему таймауту (см. докстринг ниже).
_webcaster_pool = concurrent.futures.ThreadPoolExecutor(max_workers=24, thread_name_prefix='webcaster-get')


def _webcaster_get(url: str, headers: dict, timeout: int, attempts: int = 8) -> Optional[requests.Response]:
    """otr.webcaster.pro/bl.webcaster.pro регулярно молча не отвечают —
    проверено вручную: 2 из 3 запросов подряд к ОДНОМУ И ТОМУ ЖЕ URL висят
    до истечения таймаута, а третий отвечает меньше чем за секунду. Не
    перегрузка (была бы медленной, но стабильной), а будто соединение
    иногда просто роняется. Раз так, N параллельных попыток надёжнее и
    БЫСТРЕЕ, чем N последовательных: если сервер отвечает хоть на одну
    почти мгновенно (обычная картина), не приходится сначала высидеть
    полный таймаут на каждой из предыдущих проваленных попыток — берём
    первый пришедший 200, остальные попытки просто дожидаются своего
    таймаута в фоне и тихо игнорируются."""
    def attempt():
        try:
            return requests.get(url, headers=headers, timeout=timeout)
        except requests.exceptions.RequestException:
            return None

    futures = [_webcaster_pool.submit(attempt) for _ in range(attempts)]
    best = None
    try:
        for future in concurrent.futures.as_completed(futures, timeout=timeout + 3):
            result = future.result()
            if result is None:
                continue
            if result.status_code == 200:
                return result
            if best is None:
                best = result
    except concurrent.futures.TimeoutError:
        pass
    return best


def _resolve_webcaster_player(player_url: str, referer: str, timeout: int) -> Optional[str]:
    """Проходит трёхшаговую цепочку webcaster.pro и возвращает первый
    найденный .m3u8 или None, если что-то на пути пошло не так. Каждый шаг
    отдельно логируется — этот путь специфичен для одного вендора и
    заведомо более хрупкий, чем обычный HTML-поиск, полезно видеть, на
    каком именно шаге он подвёл. Каждый запрос — через _webcaster_get
    (см. её докстринг про то, почему тут повторы, а не длинный таймаут)."""
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': referer}
    try:
        r1 = _webcaster_get(player_url, headers, timeout)
        if r1 is None or r1.status_code != 200:
            logger.debug(f"LinkResolver/webcaster: страница плеера '{player_url}' "
                         f"{'не ответила' if r1 is None else f'ответила HTTP {r1.status_code}'}")
            return None
        m = _WEBCASTER_CONFIG_RE.search(r1.text)
        if not m:
            logger.debug(f"LinkResolver/webcaster: не нашли data-config на '{player_url}'")
            return None
        # Значение атрибута само являет собой процент-закодированный URL
        # (вложенный внутрь HTML-атрибута) — без unquote получаем на выходе
        # буквальные %3D/%26 вместо =/& и запрос уходит по битому адресу.
        config_url = unquote(m.group(1).replace('&amp;', '&').replace('\\/', '/'))

        r2 = _webcaster_get(config_url, headers, timeout)
        if r2 is None or r2.status_code != 200:
            logger.debug(f"LinkResolver/webcaster: config '{config_url}' "
                         f"{'не ответил' if r2 is None else f'ответил HTTP {r2.status_code}'}")
            return None
        vm = _XML_VIDEO_RE.search(r2.text)
        if not vm:
            logger.debug(f"LinkResolver/webcaster: не нашли <video> в ответе config")
            return None
        media_url = vm.group(1).replace('&amp;', '&')

        r3 = _webcaster_get(media_url, headers, timeout)
        if r3 is None or r3.status_code != 200:
            logger.debug(f"LinkResolver/webcaster: media/start '{media_url}' "
                         f"{'не ответил' if r3 is None else f'ответил HTTP {r3.status_code}'}")
            return None
        tm = _XML_TRACK_RE.search(r3.text)
        if not tm:
            logger.debug(f"LinkResolver/webcaster: не нашли <track> с .m3u8 в ответе media/start")
            return None
        return tm.group(1).replace('&amp;', '&').strip()
    except Exception as e:
        logger.debug(f"LinkResolver/webcaster: цепочка для '{player_url}' оборвалась: {e}")
        return None


def _resolve_vipler_embed(html: str, base_url: str, timeout: int) -> Optional[LinkInfo]:
    """См. докстринг у _VIPLER_IFRAME_RE. Возвращает None, если на странице
    нет такого iframe или его embed-страница не отдала рабочую ссылку —
    тогда _resolve_via_html_scrape просто идёт дальше по обычной цепочке."""
    iframe_match = _VIPLER_IFRAME_RE.search(html)
    if not iframe_match:
        return None
    embed_url = urljoin(base_url, iframe_match.group(1).replace('&amp;', '&')).split('#', 1)[0]
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': base_url}
    try:
        resp = requests.get(embed_url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            logger.debug(f"LinkResolver/vipler: embed '{embed_url}' ответил HTTP {resp.status_code}")
            return None
        embed_html = resp.text
    except Exception as e:
        logger.debug(f"LinkResolver/vipler: embed '{embed_url}' недоступен: {e}")
        return None

    candidates = []
    hls_match = _VIPLER_HLS_RE.search(embed_html)
    if hls_match:
        candidates.append(hls_match.group(1).replace('\\/', '/'))
    mp4_match = _VIPLER_MP4_RE.search(embed_html)
    if mp4_match:
        candidates.append(mp4_match.group(1).replace('\\/', '/'))
    if not candidates:
        logger.debug(f"LinkResolver/vipler: не нашли sources в конфиге '{embed_url}'")
        return None

    title_match = _TITLE_RE.search(embed_html)
    title = title_match.group(1).strip() if title_match else base_url
    thumb_match = _OG_IMAGE_RE.search(embed_html)
    thumbnail = thumb_match.group(1) if thumb_match else ''
    duration_match = _VIPLER_DURATION_RE.search(embed_html)
    meta_duration = float(duration_match.group(1)) if duration_match else None

    for stream_url in candidates:
        body = _probe_stream(stream_url, base_url, timeout)
        if body is None:
            continue
        if stream_url.split('?', 1)[0].lower().endswith('.mp4'):
            duration = _probe_mp4_duration(stream_url, base_url, timeout) or meta_duration
        else:
            duration = _detect_duration(body, stream_url, base_url, timeout) or meta_duration
        logger.info(f"LinkResolver/vipler: нашли поток для '{base_url}' через embed-страницу {embed_url}")
        return LinkInfo(ok=True, title=title, thumbnail=thumbnail, is_live=False,
                         duration=duration, video_url=stream_url, headers=headers)

    logger.debug(f"LinkResolver/vipler: ссылки из конфига '{embed_url}' недоступны")
    return None


def _resolve_vk_embed(html: str, timeout: int, target_height: int) -> Optional[LinkInfo]:
    """См. докстринг у _VK_EMBED_RE. Возвращает None, если на странице нет
    такого iframe — тогда _resolve_via_html_scrape идёт дальше как обычно."""
    m = _VK_EMBED_RE.search(html)
    if not m:
        return None
    oid, video_id = m.group(1), m.group(2)
    canonical_url = f"https://vkvideo.ru/video{oid}_{video_id}"
    result = _resolve_via_ytdlp(canonical_url, timeout, target_height)
    if result.ok:
        logger.info(f"LinkResolver/vk: embed-iframe (oid={oid}, id={video_id}) сведён к '{canonical_url}'")
        return result
    logger.debug(f"LinkResolver/vk: '{canonical_url}' (из embed-iframe) не разобрался: {result.error}")
    return None


def _resolve_via_html_scrape(url: str, timeout: int, target_height: int = TARGET_HEIGHT) -> LinkInfo:
    """Запасной путь для сайтов без экстрактора в yt-dlp: тянем страницу и
    ищем прямую ссылку на .m3u8/.mpd прямо в её HTML/JS (в т.ч. заэкранированную
    внутри JSON — вида `\\/\\/host\\/path.m3u8`)."""
    try:
        resp = requests.get(url, timeout=timeout, headers={'User-Agent': _DEFAULT_UA})
    except Exception as e:
        logger.warning(f"LinkResolver: страница '{url}' недоступна: {e}")
        return LinkInfo(ok=False, error=f"Страница недоступна: {e}"[:200])

    if resp.status_code != 200:
        logger.warning(f"LinkResolver: страница '{url}' ответила HTTP {resp.status_code}")
        return LinkInfo(ok=False, error=f"HTTP {resp.status_code} при загрузке страницы")

    html = resp.text
    # Заголовок/картинку/og:video достаём сразу — если ссылки на поток не
    # найдётся, они всё равно пригодятся: пусть об этом узнает пользователь,
    # а не только "yt-dlp не знает такой сайт".
    title_match = _TITLE_RE.search(html)
    title = title_match.group(1).strip() if title_match else url
    thumb_match = _OG_IMAGE_RE.search(html)
    thumbnail = thumb_match.group(1) if thumb_match else ''
    video_match = _OG_VIDEO_RE.search(html)
    player_url = video_match.group(1).replace('&amp;', '&') if video_match else None

    vipler = _resolve_vipler_embed(html, url, timeout)
    if vipler:
        return vipler

    vk_embed = _resolve_vk_embed(html, timeout, target_height)
    if vk_embed:
        return vk_embed

    source_match = _SOURCE_KEY_RE.search(html)
    stream_url = None
    if source_match:
        stream_url = source_match.group(1)
    else:
        generic_match = _STREAM_URL_RE.search(html)
        if generic_match:
            stream_url = generic_match.group(0)

    if stream_url:
        stream_url = stream_url.replace('\\/', '/')
        if stream_url.startswith('//'):
            stream_url = 'https:' + stream_url
        elif not stream_url.startswith('http'):
            stream_url = urljoin(url, stream_url)

        # Ссылка на поток нашлась в HTML, но некоторые CDN (см. модульный
        # докстринг про cdnvideo.ru/Aloha) всё равно отдают 403 независимо
        # от заголовков — без этой проверки пользователь узнал бы об этом
        # только когда реальная запись уже провалилась. Проверяем сразу.
        body = _probe_stream(stream_url, url, timeout)
        if body is not None:
            # #EXT-X-ENDLIST в плейлисте — значит это уже готовый ролик с
            # известной длительностью, а не прямой эфир (раньше здесь всегда
            # стояло is_live=True, из-за чего у роликов с реальным
            # хронометражем всё равно подставлялся запасной час). У готового
            # .mp4 тела нет (см. _probe_stream) — длительность через ffprobe.
            if stream_url.split('?', 1)[0].lower().endswith('.mp4'):
                duration = _probe_mp4_duration(stream_url, url, timeout)
            else:
                duration = _detect_duration(body, stream_url, url, timeout)
            return LinkInfo(ok=True, title=title, thumbnail=thumbnail,
                             is_live=duration is None, duration=duration,
                             video_url=stream_url, player_url=player_url)
        logger.warning(f"LinkResolver: нашли поток '{stream_url}' на странице '{url}', но он недоступен")

    # Прямого потока в HTML не нашлось (или он не отвечает) — если страница
    # ссылается на webcaster.pro (og:video), пробуем дойти до .m3u8 через
    # его собственную XML-цепочку конфигов, вместо того чтобы сразу сдаться.
    if player_url and 'webcaster.pro' in player_url:
        # У этой цепочки бывают реальные сетевые подвисания на стороне
        # webcaster.pro (замечены TLS-таймауты) — устойчивость к ним
        # обеспечивают параллельные попытки внутри _resolve_webcaster_player
        # (см. _webcaster_get), а не длинный таймаут одной попытки; раз они
        # гоняются одновременно, а не по очереди, можно позволить себе
        # чуть больше времени на попытку без риска раздуть общий бюджет.
        webcaster_timeout = min(timeout, 6)
        webcaster_stream = _resolve_webcaster_player(player_url, url, webcaster_timeout)
        webcaster_body = _probe_stream(webcaster_stream, url, webcaster_timeout) if webcaster_stream else None
        if webcaster_body is not None:
            logger.info(f"LinkResolver: дошли до потока через цепочку webcaster.pro для '{url}'")
            duration = _detect_duration(webcaster_body, webcaster_stream, url, webcaster_timeout)
            return LinkInfo(ok=True, title=title, thumbnail=thumbnail,
                             is_live=duration is None, duration=duration,
                             video_url=webcaster_stream, player_url=player_url,
                             headers={'User-Agent': _DEFAULT_UA, 'Referer': url})

    logger.warning(f"LinkResolver: на странице '{url}' не нашли рабочую ссылку на поток")
    return LinkInfo(ok=False, title=title, thumbnail=thumbnail, player_url=player_url,
                     error="Не нашли прямую ссылку на поток на странице")


def _probe_stream(stream_url: str, referer: str, timeout: int) -> Optional[str]:
    """Возвращает тело ответа, если поток отвечает 200, иначе None. Тело
    заодно используется для определения хронометража (см. _detect_duration)
    у m3u8/mpd-плейлистов — они текстовые и небольшие. Для готового .mp4
    тело не нужно (и качать его целиком ради проверки доступности не
    нужно тем более — это может быть гигабайт видео) — там достаточно
    HEAD, а длительность отдельно достаёт ffprobe (см. _probe_mp4_duration)."""
    headers = {'User-Agent': _DEFAULT_UA, 'Referer': referer}
    try:
        if stream_url.split('?', 1)[0].lower().endswith('.mp4'):
            check = requests.head(stream_url, timeout=timeout, headers=headers, allow_redirects=True)
            return '' if check.status_code == 200 else None
        check = requests.get(stream_url, timeout=timeout, headers=headers)
        return check.text if check.status_code == 200 else None
    except Exception:
        return None


def _probe_mp4_duration(stream_url: str, referer: str, timeout: int) -> Optional[float]:
    """Длительность готового .mp4 — через ffprobe, а не requests: он читает
    по HTTP только moov-атом (обычно первые/последние килобайты), а не
    качает файл целиком."""
    if not shutil.which('ffprobe'):
        return None
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-headers', f'User-Agent: {_DEFAULT_UA}\r\nReferer: {referer}\r\n',
             '-show_entries', 'format=duration', '-of', 'csv=p=0', stream_url],
            capture_output=True, text=True, timeout=timeout)
        return float(result.stdout.strip())
    except Exception:
        return None


_EXTINF_RE = re.compile(r'#EXTINF:([\d.]+)')
_VARIANT_RE = re.compile(r'^(?!#)(\S+\.m3u8\S*)$', re.MULTILINE)


def _detect_duration(m3u8_body: str, base_url: str, referer: str, timeout: int, depth: int = 0) -> Optional[float]:
    """HLS-плейлист сам говорит, конечный он или нет: #EXT-X-ENDLIST есть
    только у уже отснятого ролика (VOD) — сумма #EXTINF и даёт его реальную
    длительность. У живого эфира этого тега нет и не будет — тогда None
    (дальше используется запасной час, как и раньше). Мастер-плейлист
    (список битрейт-вариантов, без самих сегментов) не содержит эту
    информацию напрямую — заходим в первый вариант на один уровень глубже."""
    if '#EXT-X-ENDLIST' in m3u8_body:
        durations = _EXTINF_RE.findall(m3u8_body)
        if durations:
            return sum(float(d) for d in durations)
        return None

    if depth == 0 and '#EXT-X-STREAM-INF' in m3u8_body:
        variant_match = _VARIANT_RE.search(m3u8_body)
        if variant_match:
            variant_url = urljoin(base_url, variant_match.group(1).strip())
            body = _probe_stream(variant_url, referer, timeout)
            if body:
                return _detect_duration(body, variant_url, referer, timeout, depth=1)

    return None


def _video_heights(info: dict) -> tuple[int, ...]:
    formats = info.get('formats') or [info]
    heights = {fmt.get('height') for fmt in formats
               if fmt.get('height') and fmt.get('vcodec') != 'none'}
    return tuple(sorted(heights, reverse=True))


def list_available_heights(url: str, info: LinkInfo, timeout: int = 10) -> Optional[list]:
    """Reported source resolutions, or None if they cannot be determined."""
    if info.available_heights:
        return list(info.available_heights)
    if YTDLP_AVAILABLE:
        try:
            url = normalize_mail_url(url.strip())
            if yandex_preview_id(url):
                try:
                    response = requests.get(url, headers={'User-Agent': _DEFAULT_UA}, timeout=timeout)
                    response.raise_for_status()
                    url = extract_yandex_source(response.text, url)
                except (requests.RequestException, ValueError):
                    pass  # Старую разметку по-прежнему может понимать yt-dlp.
            opts = {'quiet': True, 'no_warnings': True, 'noplaylist': True, 'socket_timeout': timeout}
            with yt_dlp.YoutubeDL(opts) as ydl:
                from core.yt_dlp_compat import VKIE, OdnoklassnikiIE
                ydl.add_info_extractor(VKIE(ydl))
                ydl.add_info_extractor(OdnoklassnikiIE(ydl))
                yt_info = ydl.extract_info(url, download=False)
            if yt_info:
                heights = _video_heights(yt_info)
                if heights:
                    return list(heights)
        except Exception:
            pass

    # yt-dlp либо не знает сайт, либо не сообщил высоту у форматов — если
    # найденный поток сам оказался HLS-мастер-плейлистом (webcaster.pro,
    # 1tv.ru, часть vipler-сайтов), у него самого может быть список
    # битрейт-вариантов с разрешением, тот же список, из которого потом
    # выбирает resolve_variant_url при скачивании.
    if not info.ok or not info.video_url or '.m3u8' not in info.video_url.lower():
        return None
    try:
        headers = {'User-Agent': _DEFAULT_UA}
        if info.headers:
            headers.update(info.headers)
        resp = requests.get(info.video_url, timeout=timeout, headers=headers)
        if resp.status_code != 200:
            return None
        heights = {int(m.group(1)) for m in re.finditer(r'RESOLUTION=\d+x(\d+)', resp.text)}
        return sorted(heights, reverse=True) if heights else None
    except Exception:
        return None


def guess_type(url: str) -> str:
    """Грубое определение платформы по домену — только для бейджа в UI."""
    u = url.lower()
    if 'youtube.com' in u or 'youtu.be' in u:
        return 'youtube'
    if 'vk.com' in u or 'vkvideo.ru' in u:
        return 'vk'
    if 'rutube.ru' in u:
        return 'rutube'
    if 'twitch.tv' in u:
        return 'twitch'
    if '1tv.ru' in u:
        return '1tv'
    return 'other'
