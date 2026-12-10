from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import gzip
import unittest
from unittest.mock import Mock, patch

from apscheduler.schedulers.background import BackgroundScheduler

from core.news_recordings import NewsRecordings
from core.tv_news import MSK, NewsData, jobs_at, local_time, make_job, matching_sources, read_guide, resolve, times


class NewsGuideTests(unittest.TestCase):
    def setUp(self):
        chunks = ['<tv>']
        for key, title, intervals in (
            ('726', 'Вмeсте кaждый день', [('0700','0710'), ('1000','1015'), ('1500','1520')]),
            ('334', 'Новости', [('0655','0745')]),
            ('2265', 'Новости 360', [('0700','0705')]),
            ('727', 'Новости', [('0700','0710')]),
        ):
            for start, end in intervals:
                chunks.append(f'<programme channel="{key}" start="20261209{start}00 +0000" '
                              f'stop="20261209{end}00 +0000"><title>{title}</title></programme>')
        chunks.append('<programme channel="726" start="20261209205800 +0000" '
                      'stop="20261209211000 +0000"><title>Новости</title></programme></tv>')
        self.schedule = read_guide(BytesIO(gzip.compress(''.join(chunks).encode())))
        self.moment = datetime(2026, 12, 9, 10, tzinfo=MSK)

    def test_batch_uses_each_channels_epg_end(self):
        jobs = jobs_at(self.schedule, ['726','334','2265'], self.moment)
        self.assertEqual(len(jobs), 3)
        ends = {job['channel']: times(job)[1].strftime('%H:%M') for job in jobs}
        self.assertEqual(ends, {'726':'10:10','334':'10:45','2265':'10:05'})
        self.assertTrue(all(times(job)[0] == self.moment for job in jobs))
        self.assertEqual(jobs[0]['title'], 'Вместе каждый день')
        self.assertNotIn('727', self.schedule)

    def test_all_day_and_midnight(self):
        midnight = self.moment.replace(hour=0)
        jobs = jobs_at(self.schedule, ['726'], midnight, subsequent=True)
        self.assertEqual([times(j)[0].hour for j in jobs], [10,13,18,23])
        self.assertEqual(times(jobs[-1])[1].day, 10)

    def test_moscow_source_and_zone_validation(self):
        options = ['МИР 24','МИР (+2)','МИР','МИР (Москва)']
        self.assertEqual(matching_sources('726', options, str), ['МИР (Москва)','МИР'])
        self.assertEqual(local_time('09.12.2026 07:00','UTC'), self.moment)
        for value in ('29.03.2026 02:30', '25.10.2026 02:30'):
            with self.assertRaises(ValueError):
                local_time(value,'Europe/Berlin')

    def test_shift_open_request_and_manual(self):
        original = make_job('726', self.moment, self.moment+timedelta(minutes=10), 'Вместе каждый день')
        shifted = self.moment+timedelta(minutes=6)
        schedule = {'726': [(shifted, shifted+timedelta(minutes=8), original['title'], True)]}
        job, error = resolve(original,schedule)
        self.assertIsNone(error)
        self.assertEqual(times(job)[0],shifted)
        self.assertEqual(resolve({**original, 'manual':True},schedule)[0],{**original, 'manual':True})
        self.assertEqual(resolve(make_job('726',self.moment),self.schedule)[0]['title'], original['title'])


class NewsRoutingTests(unittest.TestCase):
    def test_regional_archive_is_selectable_without_matching_other_networks(self):
        with TemporaryDirectory() as folder, patch('core.news_recordings.Config.DATA_DIR', Path(folder)):
            kostroma = SimpleNamespace(name='Известия (Кострома)', group='Кострома', slug='kst')
            chita = SimpleNamespace(name='Известия (Чита)', group='Чита', slug='chita')
            unrelated = SimpleNamespace(name='Известия-Воронеж (Воронеж)', group='Воронеж', slug='vrn')
            archive = SimpleNamespace(catalog={'ngenix': [chita, kostroma, unrelated], 'ontvtime': []},
                                      cached={'kst': {'state': 'available'}})
            scheduler = SimpleNamespace(storage=SimpleNamespace(get_channels=lambda: []))
            news = NewsRecordings(scheduler, archive, lambda _: None)
            self.assertEqual(news.sources('2271')[1], [kostroma, chita])
            self.assertEqual(news.sources('2271', 'ngenix:chita')[1], [chita])
            self.assertEqual(news.sources('2271', 'ngenix:vrn')[1], [])

    def test_durable_edit_archive_batch_and_missing_sources(self):
        with TemporaryDirectory() as folder, patch('core.news_recordings.Config.DATA_DIR', Path(folder)):
            queue = BackgroundScheduler()
            queue.start(paused=True)
            self.addCleanup(queue.shutdown, wait=False)
            scheduler = SimpleNamespace(scheduler=queue, storage=Mock(), recorder=Mock())
            scheduler.storage.get_channels.return_value = []
            archive = Mock()
            archive.catalog = {'ngenix':[SimpleNamespace(name='МИР', slug='mir')], 'ontvtime':[]}
            archive.download.side_effect = lambda request, directory: SimpleNamespace(
                status='Готово', output=Path(folder)/'clip.mp4', error='')
            added = Mock()
            clock = datetime.now(MSK)
            first = make_job('726', clock-timedelta(minutes=40), clock-timedelta(minutes=30), manual=True)
            second = make_job('726', clock-timedelta(minutes=20), clock-timedelta(minutes=10), manual=True)
            bad = make_job('2265', *times(first), manual=True)
            news = NewsRecordings(scheduler,archive,added)
            for job in first,second,bad:
                self.assertTrue(news.add(job))
            self.assertFalse(news.add(make_job('726',*times(first),manual=True)))
            news.tick()
            news.tick()
            self.assertEqual(added.call_count,2)
            self.assertEqual(bad['state'],'Ошибка')
            future = make_job('726',clock+timedelta(minutes=30),clock+timedelta(minutes=43),manual=True)
            news.add(future)
            news.tick()
            later = {**future, 'start': (clock+timedelta(minutes=32)).isoformat()}
            news.add(later,replacing=future)
            news.tick()
            self.assertEqual(queue.get_job('news:'+future['id']).next_run_time, times(later)[0])
            reopened = NewsData(Path(folder))
            self.assertEqual(reopened.jobs[-1]['start'],later['start'])
            self.assertEqual(reopened.jobs[0]['attempts'][0]['state'],'Готово')
