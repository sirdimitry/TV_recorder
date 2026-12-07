import json
from datetime import datetime
from pathlib import Path
import tempfile
import time
import unittest

from core.recording_diagnostics import arguments, classify
from core.recording_history import RecordingHistory
from core.recording_task import RecordingTask
from core.recorder import Recorder
from gui.recording_history import diagnostic_sections


class RecordingDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.history = RecordingHistory(self.directory)
        self.addCleanup(self.history.close)
        self.recorder = Recorder(history=self.history)

    def test_same_name_has_independent_live_and_durable_snapshots(self):
        first = RecordingTask('first', 'Телеканал', 'https://example.test/one', '/tmp/one.mp4')
        second = RecordingTask('second', 'Телеканал', 'https://example.test/two', '/tmp/two.mp4')
        first.result_status = 'completed'
        first.actual_seconds = 22
        first.started_at = datetime.fromtimestamp(1)
        second.is_recording = True
        second.start_time = time.time()
        self.recorder.tasks.update(first=first, second=second)
        self.recorder._history_event(first, 'completed', state='completed')
        self.recorder._history_event(second, 'started', state='connecting')
        second.media_seconds = 6
        second.phase = 'recording'
        active = self.recorder.diagnostic_record(second.task_id)
        self.assertEqual(active['session']['current_media_seconds'], 6)
        self.assertIsNone(active['session']['missing_seconds'])
        self.assertEqual(active['session']['state'], 'recording')
        self.assertEqual(active['session']['output_path'], '/tmp/two.mp4')
        self.assertEqual(self.recorder.diagnostic_record(first.task_id)['session']['actual_seconds'], 22)
        self.assertNotEqual(first.part_id, second.part_id)
        self.assertNotIn('/tmp/one.mp4', diagnostic_sections(active)['Сводка'])
        self.assertEqual([e['task_id'] for e in active['events']], ['second'])
        self.history.close()
        reopened = RecordingHistory(self.directory)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.read('first')['session']['state'], 'completed')

    def test_delayed_events_keep_original_part_identity_and_do_not_replace_snapshot(self):
        task = RecordingTask('session', 'name', 'https://example.test/live.m3u8', '/tmp/out.mp4')
        first = {'part_id': task.part_id, 'pid': 12}
        self.recorder._history_event(task, 'started', state='connecting')
        task.part_id = 'next'
        task.diagnostic_process = {'part_id': 'next', 'pid': 34}
        self.recorder._history_event(task, 'part_started', state='recording')
        self.history.release(task.task_id)
        self.history.append_event(task.task_id, 'tls_error', {'level': 'ERROR'},
                                  {'task_id': task.task_id, 'process': first})
        record = self.history.read(task.task_id)
        self.assertEqual(record['session']['process']['pid'], 34)
        self.assertEqual(record['events'][-1]['part_id'], first['part_id'])
        self.assertEqual(record['events'][-1]['pid'], 12)

    def test_redact_credentials_before_persisting_network_and_ffmpeg_details(self):
        cmd = arguments(['ffmpeg', '-headers', 'Authorization: private-value\r\nCookie: another',
                         '-i', 'https://login:password@example.test/private.m3u8?sig=secret'])
        snap = dict(task_id='session', state='completed', parts=[], process={'arguments': cmd})
        self.history.save(snap, 'tls_error', {
            'headers': {'Authorization': 'hidden-value'},
            'message': 'Unable to negotiate TLS/SSL session: -9806 https://example.test/key?token=forbidden'})
        raw = json.dumps(self.history.read('session'), ensure_ascii=False)
        for secret in ('private-value', 'another', 'login', 'password', 'private.m3u8',
                       'sig=secret', 'hidden-value', 'forbidden'):
            self.assertNotIn(secret, raw)
        self.assertIn('example.test', raw)
        self.assertIn('-9806', raw)
        self.assertEqual(classify('Unable to negotiate TLS/SSL session: -9806'), ('ERROR', 'tls_error'))
        self.assertEqual(classify('Will reconnect at 0 in 3 second(s).'), ('WARNING', 'ffmpeg_reconnect'))
