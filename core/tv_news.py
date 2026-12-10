"""XMLTV news guide and one-off recording requests."""
import gzip
import re
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.request import urlopen
from zoneinfo import ZoneInfo
from uuid import uuid4

import truststore

from core.archive_catalog import normalized
from utils.logger import logger
from core.storage import Storage

MSK = ZoneInfo("Europe/Moscow")
SOURCE = "https://cdn.epg.one/ru.xml.gz"
REFRESH_SECONDS = 900
# Точные названия и допустимые варианты по каждому каналу XMLTV.
NEWS = r"(?:[\w-]+ )?новости(?: дня)?"
CHANNELS = (
    ("711", "Россия 1", r"вести(?: в \d{1,2}(?::\d\d)?)?|вести недели|вести в субботу|местное время\. вести(?:-москва)?|вести-москва"),
    ("1683", "Россия 24", r"вести(?: в \d{1,2}(?::\d\d)?| с .+| недели| в субботу)?|вести\. дежурная часть|вести\.net|факты|экономика|международное обозрение"),
    ("146", "Первый канал", r"новости|утренние новости|дневные новости|вечерние новости|время|воскресное время"),
    ("427", "Пятый канал", r"известия(?:\. итоговый выпуск)?"),
    ("18", "РЕН ТВ", r"новости|инфопрограмма 112|добровэфире"),
    ("2271", "Известия", r"новости(?: из рук в руки)?|итоги биржевого дня"),
    ("1000", "ОТР", r"новости|отрожение(?: \(итоги\)|\. итоги)?|отражение(?: \(итоги\)|\. итоги)?"),
    ("162", "НТВ", r"сегодня|сегодня\. итоговая программа|итоги недели(?: с ирадой зейналовой)?|центральное телевидение"),
    ("649", "ТВ Центр", r"события(?:\. 25 час)?|город новостей"),
    ("405", "Звезда", r"новости дня|военные новости|главное(?: с ольгой беловой)?|сегодня утром"),
    ("726", "МИР", r"новости|вместе(?: каждый день)?"),
    ("2265", "360ТВ", r"новости 360|новости московской области|главные события дня"),
    ("334", "Москва 24", r"новости|мегаполис с дмитрием щугоревым|московский патруль"),
    ("743", "РБК", r"главные новости|чэз|день\. главное|таманцев\. итоги|рынки(?:\. сейчас)?"),
    ("187", "Россия К", r"новости культуры|новости\. подробно"),
    ("2398", "Вместе-РФ", r"сенатинформ|парламентские новости"),
)
PATTERNS = {key: re.compile(rf"(?:{pattern}|{NEWS})(?=$|\s*\()", re.I)
            for key, _, pattern in CHANNELS}
LOOKALIKES = str.maketrans("aceopxyk", "асеорхук")


def title_key(title):
    title = re.sub(r"[a-z]+", lambda match: match[0].translate(LOOKALIKES)
                   if len(match[0]) == 1 and
                   ((match.start() and re.match("[а-яё]", title[match.start() - 1], re.I))
                    or re.match("[а-яё]", title[match.end():], re.I))
                   else match[0], title.lower())
    return " ".join(title.replace("ё", "е").split()).strip("«»\"")


def xml_time(raw):
    parts = raw.split()
    stamp = datetime.strptime(parts[0], "%Y%m%d%H%M%S")
    offset = datetime.strptime(parts[1], "%z").tzinfo if len(parts) > 1 else timezone.utc
    return stamp.replace(tzinfo=offset).astimezone(MSK)


def read_guide(stream):
    schedule = {key: [] for key in PATTERNS}
    with gzip.GzipFile(fileobj=stream) as xml:
        parser = ET.iterparse(xml, events=("start", "end"))
        _, root = next(parser)
        for event, element in parser:
            if event != "end" or element.tag not in ("channel", "programme"):
                continue
            key = element.get("channel")
            if element.tag == "programme" and key in schedule:
                title = element.findtext("title", "").strip()
                try:
                    start = xml_time(element.get("start", ""))
                    end = xml_time(element.get("stop", ""))
                except (ValueError, IndexError):
                    end = start = None
                if title and start is not None and end > start:
                    normalized = title_key(title)
                    if normalized == "вместе каждый день":
                        title = "Вместе каждый день"
                    schedule[key].append((start, end, title, bool(PATTERNS[key].match(normalized))))
            root.remove(element)
    if not any(schedule.values()):
        raise ValueError("В источнике отсутствует расписание выбранных каналов.")
    return {key: sorted(set(items)) for key, items in schedule.items()}


CHANNEL_NAMES = {key: name for key, name, _ in CHANNELS}
ALIASES = {'1683': ('россия 24', 'россия24'), '649': ('тв центр', 'твц'),
           '2265': ('360тв', '360 тв', '360°', '360'), '711': ('россия 1',),
           '146': ('первый канал', 'первый'), '427': ('пятый канал', 'пятый')}


def channel_names(key):
    return ALIASES.get(key, (normalized(CHANNEL_NAMES[key]),))


def matching_sources(key, sources, name):
    """Prefer explicitly Moscow feeds, with exact national names as fallback."""
    names = channel_names(key)
    choices = []
    for source in sources:
        label = re.sub(r' (?:hd|sd)$', '', normalized(name(source)))
        if label in {f'{base} (москва)' for base in names}:
            choices.append((0, source))
        elif label in names:
            choices.append((1, source))
    return [source for _, source in sorted(choices, key=lambda match: match[0])]


def local_time(value, zone):
    naive = datetime.strptime(value.strip(), '%d.%m.%Y %H:%M')
    tz = ZoneInfo(zone)
    candidates = set()
    for fold in (0, 1):
        instant = naive.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc)
        if instant.astimezone(tz).replace(tzinfo=None) == naive:
            candidates.add(instant)
    if len(candidates) != 1:
        raise ValueError('Местное время неоднозначно или отсутствует. Уточните интервал или часовой пояс.')
    return candidates.pop().astimezone(MSK)


def programme(start, end, title=None):
    return {'start': start.isoformat(), 'end': end.isoformat() if end else None, 'title': title}


def make_job(key, start, end=None, title=None, *, manual=False, zone='Europe/Moscow'):
    return {'id': uuid4().hex, 'channel': key, **programme(start, end, title), 'manual': manual,
            'zone': zone, 'state': 'waiting', 'attempts': [], 'reference': start.isoformat()}


def times(job):
    return tuple(datetime.fromisoformat(job[key]).astimezone(MSK) if job.get(key) else None
                 for key in ('start', 'end'))


def resolve(job, schedule):
    """Return a new proposal or a status. Compare shifts to the original slot."""
    if job['manual']:
        return job, None
    start, end = times(job)
    entries = [item for item in schedule.get(job['channel'], ()) if item[3]]
    if not end:
        exact = [item for item in entries if item[0] == start]
        if len(exact) == 1:
            return {**job, **programme(*exact[0][:3])}, None
        return job, 'Уточните выпуск' if exact else 'Ожидает расписания'
    if (start, end, job['title'], True) in entries:
        return job, None
    anchor = datetime.fromisoformat(job['reference'])
    similar = [item for item in entries if title_key(item[2]) == title_key(job['title'] or '')
               and abs(item[0]-anchor) <= timedelta(minutes=45)]
    if len(similar) == 1:
        return {**job, **programme(*similar[0][:3]), 'shifted_from': start.isoformat()}, None
    return job, 'Уточните выпуск по обновлённой сетке'


def jobs_at(schedule, keys, moment, *, subsequent=False):
    """Select each channel's own EPG end, optionally including later bulletins."""
    jobs = []
    for key in keys:
        for start, end, title, news in schedule.get(key, ()):
            if not news:
                continue
            if start <= moment < end:
                job = make_job(key, max(start, moment), end, title, manual=start < moment)
                job.update(epg_start=start.isoformat(), epg_end=end.isoformat())
                jobs.append(job)
            elif subsequent and start > moment and start.date() == moment.date():
                jobs.append(make_job(key, start, end, title))
    return sorted(jobs, key=lambda job: job['start'])


def fetch_guide():
    """Use macOS's HTTP client first and retain the Python transport as fallback."""
    if Path('/usr/bin/curl').is_file():
        with TemporaryDirectory(prefix='tvrec-epg-') as folder:
            payload = Path(folder) / 'guide.gz'
            headers = Path(folder) / 'headers'
            try:
                subprocess.run(['/usr/bin/curl', '--fail', '--silent', '--show-error', '--location',
                                '--connect-timeout', '8', '--max-time', '35',
                                '--max-filesize', '104857600', '-D', str(headers),
                                '-o', str(payload), SOURCE], check=True, capture_output=True, timeout=40)
                modified = re.findall(r'^last-modified:\s*(.+)$', headers.read_text(errors='replace'), re.I | re.M)
                with payload.open('rb') as stream:
                    return read_guide(stream), modified[-1].strip() if modified else None
            except (OSError, EOFError, ValueError, ET.ParseError, subprocess.SubprocessError) as error:
                logger.warning('Теленовости: системная загрузка EPG.ONE не удалась: %s', error)
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with urlopen(SOURCE, timeout=30, context=context) as stream:
        return read_guide(stream), stream.headers.get('Last-Modified')


class NewsData:
    def __init__(self, directory):
        self.storage = object.__new__(Storage)
        self.job_path = directory / 'news_jobs.json'
        self.cache_path = directory / 'news_epg.json'
        from core.storage import StorageError
        self.jobs = self.storage._load_json(self.job_path)
        self.lock = threading.RLock()
        self.guide = {}
        self.loaded = self.modified = None
        self.error = ''
        try:
            cached = self.storage._load_json(self.cache_path)
            if cached:
                data = cached[0]
                self.guide = {k: [(datetime.fromisoformat(a), datetime.fromisoformat(b), title, news)
                                  for a, b, title, news in rows] for k, rows in data['guide'].items()}
                self.loaded, self.modified = data['loaded'], data['modified']
        except (StorageError, ValueError, KeyError, TypeError):
            self.error = 'Сохранённая сетка недоступна.'

    def save(self):
        self.storage._save_json(self.job_path, self.jobs)

    def refresh(self):
        try:
            schedule, header = fetch_guide()
            modified = parsedate_to_datetime(header).astimezone(MSK).isoformat() if header else None
            stamp = datetime.now(MSK).isoformat(timespec='seconds')
            self.storage._save_json(self.cache_path, [{
                'loaded': stamp, 'modified': modified,
                'guide': {k: [(a.isoformat(), b.isoformat(), title, news) for a,b,title,news in rows]
                          for k, rows in schedule.items()}}])
            with self.lock:
                self.guide, self.loaded, self.modified, self.error = schedule, stamp, modified, ''
            logger.info('Теленовости: EPG.ONE загружен, каналов: %s', sum(bool(rows) for rows in schedule.values()))
        except (OSError, EOFError, ValueError, ET.ParseError) as error:
            logger.warning('Теленовости: ошибка загрузки EPG.ONE: %s', error)
            with self.lock:
                self.error = str(error)
