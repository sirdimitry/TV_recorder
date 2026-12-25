"""Metadata-only classification for the *download* flow.

Do not use this as a recording gate: a live source remains recordable.
A missing ENDLIST alone never proves that the broadcaster is on air.
"""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import re
import time
from urllib.parse import urljoin, urlsplit

import requests

LIVE_MESSAGE = "Сейчас идёт прямой эфир. Скачать выпуск целиком можно после его окончания и публикации записи."
MESSAGES = {
    "live": LIVE_MESSAGE,
    "upcoming": "Эфир ещё не начался. Скачать выпуск можно после его окончания и публикации записи.",
    "processing": "Эфир завершён, запись ещё готовится. Повторите проверку позже.",
    "unconfirmed": "Готовая запись выпуска пока не подтверждена. Повторите проверку позже.",
    "open_playlist": "Плейлист выпуска ещё не закрыт; окончание эфира не подтверждено. Повторите проверку позже.",
}
_UNKNOWN = "unknown"
_MAX_MANIFEST = 1024 * 1024
_FIRST_CHANNEL = {"1tv.ru", "www.1tv.ru"}
_MOSCOW = timezone(timedelta(hours=3))


def one_tv_host(url):
    try:
        parts = urlsplit(url)
        return parts.scheme in ("https", "http") and parts.hostname in _FIRST_CHANNEL and not parts.username and not parts.password
    except ValueError:
        return False


def direct_live_page(url):
    return one_tv_host(url) and urlsplit(url).path.rstrip("/") == "/live"


def provider_status(info):
    """yt-dlp's authoritative status (separate from inferred duration)."""
    status = info.get("live_status")
    if status == "is_upcoming":
        return "upcoming"
    if status == "post_live":
        return "processing"
    if status == "is_live" or info.get("is_live") is True:
        if str(info.get("extractor", "")).lower() in ("generic", "html5"):
            return _UNKNOWN
        return "live"
    return _UNKNOWN


class _PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts = []
        self._jsonld = False
        self.title = ""
        self._title = False
        self.has_vod = False

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        if tag == "script" and str(info.get("type", "")).lower() == "application/ld+json":
            self._jsonld = True
            self.scripts.append("")
        if tag == "title":
            self._title = True
        if "data-playlist-url" in info or (tag == "meta" and info.get("property") == "ya:ovs:content_id"):
            self.has_vod = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._jsonld = False
        if tag == "title":
            self._title = False

    def handle_data(self, data):
        if self._jsonld:
            self.scripts[-1] += data
        elif self._title:
            self.title += data


def _types(node):
    types = node.get("@type", [])
    return [types] if isinstance(types, str) else types if isinstance(types, list) else []


def _nodes(value):
    # Only root schema objects and @graph entries; no related/recommended videos.
    if isinstance(value, list):
        for item in value:
            yield from _nodes(item)
    elif isinstance(value, dict):
        yield value
        if "@graph" in value:
            yield from _nodes(value["@graph"])


def _same_page(candidate, url):
    if not isinstance(candidate, str):
        return False
    candidate = urljoin(url, candidate)
    return (one_tv_host(candidate)
            and urlsplit(candidate).path.rstrip("/") == urlsplit(url).path.rstrip("/"))


def _moment(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # No guessing of a timezone for provider timestamps without offsets.
        return dt if dt.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def classify_1tv_page(url, page, now=None):
    """Only strong, episode-specific metadata may assert live/upcoming.

    A dated, current episode showing the rewind placeholder without any
    archive selector is a neutral 'unconfirmed' outcome, not proof of live.
    """
    if direct_live_page(url):
        return "live"
    if not one_tv_host(url) or "/vypuski/" not in urlsplit(url).path:
        return _UNKNOWN
    now = now or datetime.now(_MOSCOW)
    parsed = _PageMetadata()
    try:
        parsed.feed(page)
    except (TypeError, ValueError):
        return _UNKNOWN
    for script in parsed.scripts:
        try:
            nodes = list(_nodes(json.loads(script)))
        except (ValueError, TypeError, RecursionError):
            continue
        videos = [n for n in nodes if "VideoObject" in _types(n)
                  and any(_same_page(n.get(k), url) for k in ("url", "@id", "mainEntityOfPage"))]
        for video in videos:
            event = video.get("publication")
            for item in event if isinstance(event, list) else [event]:
                if not isinstance(item, dict) or "BroadcastEvent" not in _types(item) or item.get("isLiveBroadcast") is not True:
                    continue
                start, end = _moment(item.get("startDate")), _moment(item.get("endDate"))
                if start and now < start:
                    return "upcoming"
                if start and end and start <= now < end:
                    return "live"
                # An ended event may already have a VOD. Let normal resolution
                # establish it; do not claim processing just from the clock.
    if parsed.has_vod:
        return _UNKNOWN
    match = re.search(r"-(\d{2})-(\d{2})-(\d{4})/?$", urlsplit(url).path)
    if match:
        try:
            day = datetime(int(match.group(3)), int(match.group(2)), int(match.group(1)), tzinfo=_MOSCOW).date()
        except ValueError:
            return _UNKNOWN
        # The placeholder is observed on current-day episode pages. Match the
        # displayed date too; a generic template or an old archive is not enough.
        title_date = ".".join(match.groups())
        if (day >= now.astimezone(_MOSCOW).date() and title_date in parsed.title
                and "WysiwygPlayerRewind" in page and "PlayerLayout" in page
                and re.search(r'data-ready=["\']false["\']', page)
                and not re.search(r'\.(?:m3u8|mp4)(?:[#?"\'\s])', page, re.I)):
            return "unconfirmed"
    return _UNKNOWN


def media_manifest(body):
    """Return (state, duration, first_variant); never interpret a master as live."""
    lines = [line.strip() for line in body.lstrip("\ufeff").splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        return _UNKNOWN, None, None
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                return "master", None, lines[i + 1]
            return "master", None, None
    segments = []
    remaining_segment = False
    for line in lines:
        if line.startswith("#EXTINF:"):
            if remaining_segment:
                return _UNKNOWN, None, None
            remaining_segment = True
            try:
                duration = float(line.split(":", 1)[1].split(",", 1)[0])
                if not 0 < duration < 86400:
                    return _UNKNOWN, None, None
                segments.append(duration)
            except ValueError:
                return _UNKNOWN, None, None
        elif remaining_segment and not line.startswith("#"):
            remaining_segment = False
    if not segments or remaining_segment:
        return _UNKNOWN, None, None
    if "#EXT-X-ENDLIST" in lines:
        return "closed", sum(segments), None
    # Some VOD playlists are stale/malformed. The marker is inconclusive,
    # even with segments, while still not safe to treat as a completed file.
    return "open_playlist", None, None


def _get_manifest(url, headers, timeout):
    """Bounded text-only request, with no segment, key or audio retrieval."""
    try:
        start = time.monotonic()
        # A CDN redirect is inconclusive here; the existing resolver retains its
        # established redirect behavior. Never follow an arbitrary child URL.
        with requests.get(url, headers=headers or {}, timeout=timeout, stream=True,
                          allow_redirects=False) as response:
            if response.status_code != 200:
                return None
            content_type = response.headers.get("Content-Type", "").lower()
            if content_type.startswith(("video/", "audio/", "image/")) and "mpegurl" not in content_type:
                return None
            pieces = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                pieces.extend(chunk)
                if len(pieces) > _MAX_MANIFEST or time.monotonic() - start > timeout:
                    return None
                if len(pieces) >= 16 and not pieces.lstrip(b"\xef\xbb\xbf").startswith(b"#EXTM3U"):
                    return None
            return pieces.decode("utf-8-sig")
    except (requests.RequestException, UnicodeError, ValueError):
        return None


def probe_hls(url, headers=None, timeout=5, fetch=None):
    """At most one master and one media playlist. A timeout is not live."""
    if not isinstance(url, str):
        return _UNKNOWN, None
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or not parsed.path.lower().endswith(".m3u8"):
        return _UNKNOWN, None
    fetch = fetch or _get_manifest
    timeout = min(float(timeout), 5)
    body = fetch(url, headers, timeout)
    if not body:
        return _UNKNOWN, None
    state, duration, variant = media_manifest(body)
    if state == "master" and variant:
        child = urljoin(url, variant)
        child_parts = urlsplit(child)
        # Restrict the extra metadata request to the same origin; other CDN
        # variants remain unknown rather than introducing a new network route.
        if (child_parts.scheme, child_parts.netloc) != (parsed.scheme, parsed.netloc):
            return _UNKNOWN, None
        child_body = fetch(child, headers, timeout / 2)
        if child_body:
            child_state, child_duration, _ = media_manifest(child_body)
            if child_state in ("closed", "open_playlist"):
                return child_state, child_duration
        return _UNKNOWN, None
    return (state, duration) if state in ("closed", "open_playlist") else (_UNKNOWN, None)
