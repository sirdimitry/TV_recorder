"""QA integration against real synthetic MPEG-TS, never user recordings."""
import http.server, json, os, subprocess, tempfile, threading, time, unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
from core.recorder import Recorder
from core.media_probe import probe_media
from utils.config import Config

class SegmentRecorderQA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(); cls.root=Path(cls.tmp.name)
        subprocess.run(['ffmpeg','-hide_banner','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=25','-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t','40','-c:v','libx264','-preset','ultrafast','-g','25','-sc_threshold','0','-c:a','aac','-f','hls','-hls_time','1','-hls_list_size','0','-hls_segment_filename',str(cls.root/'seg%03d.ts'),str(cls.root/'all.m3u8')],check=True,timeout=45)
    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()
    def start_fixture(self, fault=False, permanent=False):
        root=self.root; begin=time.monotonic(); calls={}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                elapsed=time.monotonic()-begin; calls[self.path]=calls.get(self.path,0)+1
                if self.path=='/live.m3u8':
                    if fault and 1.0<elapsed<2.8:self.send_error(503);return
                    n=min(40,3+int(elapsed)); start=max(0,n-8)
                    body=('#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:'+str(start)+'\n'+''.join(f'#EXTINF:1.0,\nseg{i:03d}.ts\n' for i in range(start,n))+('#EXT-X-ENDLIST\n' if n==40 else '')).encode()
                else:
                    if fault and self.path=='/seg001.ts' and (permanent or elapsed<4.0): self.send_error(503);return
                    f=root/self.path.removeprefix('/')
                    if not f.is_file():self.send_error(404);return
                    body=f.read_bytes()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers()
                if fault and self.path=='/seg004.ts' and calls[self.path]==1:body=body[:len(body)//2]
                try:self.wfile.write(body)
                except BrokenPipeError:pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}/live.m3u8'
    def recorder(self):
        r=Recorder(auto_join=False,qa_segment_fixture=True,live_segment_mode=True)
        self.addCleanup(r.stop_all);return r
    def wait_done(self,t,seconds=35):
        until=time.monotonic()+seconds
        while time.monotonic()<until:
            if t.finished_at and not t.recovering and not t.is_recording:return
            time.sleep(.15)
        self.fail(f'task did not finish: {t.phase}')
    def wait_media(self,t,seconds,timeout=20):
        until=time.monotonic()+timeout
        while t.media_seconds<seconds and time.monotonic()<until:time.sleep(.1)
        self.assertGreaterEqual(t.media_seconds,seconds)
    def check_packets(self,p,expected):
        for stream in ('v:0','a:0'):
            raw=subprocess.check_output(['ffprobe','-v','error','-select_streams',stream,'-show_entries','packet=pts_time','-of','csv=p=0',str(p)],text=True)
            pts=sorted(float(x.split(',')[0]) for x in raw.splitlines() if x and x.split(',')[0]!='N/A')
            self.assertTrue(pts);self.assertLess(max(b-a for a,b in zip(pts,pts[1:])),.15)
            self.assertGreater(pts[-1]-pts[0],expected-.2)
            if stream=='v:0':self.assertEqual(len(pts),expected*25)
    def test_scheduled_fault_recovery(self):
        url=self.start_fixture(fault=True);r=self.recorder(); p=self.root/'schedule.mp4'
        tid=r.start_recording('QA synthetic',url,str(p),source='schedule',is_live_channel=True,prepared_stream_url=url,scheduled_start=datetime.now(),start_deadline_timestamp=time.time()+16,expected_duration_seconds=12,duration_limit_seconds=12,expect_audio=True)
        self.assertTrue(tid);t=r.tasks[tid];self.assertTrue(t.segment_mode);self.wait_done(t)
        self.assertEqual(t.result_status,'completed',t.error_message);self.assertEqual(t.retry_count,0)
        self.assertAlmostEqual(probe_media(p).video_duration,12,delta=.1);self.check_packets(p,12)
        receipt=t.segment_bridge.report;self.assertTrue(receipt['complete']);self.assertGreater(receipt['retry_counts']['segment'],0)
        self.assertEqual(list(t.segment_bridge.spool.glob('*.ts')), [])
    def test_permanent_gap_never_marked_complete(self):
        url=self.start_fixture(fault=True,permanent=True);r=self.recorder();p=self.root/'missing.mp4'
        tid=r.start_recording('QA synthetic',url,str(p),source='schedule',is_live_channel=True,prepared_stream_url=url,scheduled_start=datetime.now(),start_deadline_timestamp=time.time()+9,expected_duration_seconds=8,duration_limit_seconds=8,expect_audio=True)
        self.assertTrue(tid);t=r.tasks[tid];self.wait_done(t,30)
        self.assertNotEqual(t.result_status,'completed',t.error_message)
    def test_manual_stop(self):
        url=self.start_fixture();r=self.recorder();p=self.root/'manual.mp4'; tid=r.start_recording('QA synthetic',url,str(p),is_live_channel=True,expect_audio=True)
        self.assertTrue(tid);t=r.tasks[tid];self.wait_media(t,4);r.stop_recording(tid);self.wait_done(t)
        self.assertTrue(probe_media(p).has_audio);self.assertGreater(probe_media(p).video_duration,3)
        self.assertEqual(t.result_status,'completed',t.error_message)
    def test_pause_resume_stop(self):
        url=self.start_fixture();r=self.recorder();p=self.root/'pause.mp4';tid=r.start_recording('QA synthetic',url,str(p),is_live_channel=True,expect_audio=True)
        self.assertTrue(tid);t=r.tasks[tid];self.wait_media(t,4);r.pause_recording(tid)
        until=time.monotonic()+12
        while not t.parts and time.monotonic()<until:time.sleep(.1)
        self.assertTrue(t.parts);self.assertTrue(t.is_paused)
        r.pause_recording(tid);until=time.monotonic()+12
        while t.part_number<2 and time.monotonic()<until:time.sleep(.1)
        self.assertEqual(t.part_number,2);self.wait_media(t,3);r.stop_recording(tid);self.wait_done(t)
        self.assertEqual(t.pause_count,1);self.assertEqual(len(t.parts),2);self.assertEqual(t.result_status,'partial')
        self.assertTrue(all(probe_media(x['path']).has_video for x in t.parts))
if __name__=='__main__':unittest.main()
