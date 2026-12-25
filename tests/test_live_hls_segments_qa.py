import tempfile,unittest,sys,threading,time
from pathlib import Path
from unittest.mock import patch
import http.server,requests
from core.live_hls_segments import parse_playlist,capture,UnsupportedPlaylist,safe_url,supports_clear_playlist,_request_headers
from core.recorder import Recorder
BASE="http://127.0.0.1:8000/live.m3u8"
def playlist(start, count, ended=False):
    return "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:"+str(start)+"\n"+"".join(f"#EXTINF:1.0,\ns{i}.ts\n" for i in range(start,start+count))+("#EXT-X-ENDLIST\n" if ended else "")
DATA=bytes([0x47])+bytes(187)
DATA*=20
class SegmentTests(unittest.TestCase):
    def test_parser(self):
        p=parse_playlist(playlist(10,3),BASE,local_fixture=True)
        self.assertEqual([s.sequence for s in p.segments],[10,11,12])
    def test_reject_unsupported(self):
        for tag in ["#EXT-X-KEY:METHOD=AES-128,URI=\"secret\"","#EXT-X-BYTERANGE:2000@0","#EXT-X-DISCONTINUITY","#EXT-X-MAP:URI=\"init.mp4\""]:
            with self.subTest(tag=tag),self.assertRaises(UnsupportedPlaylist):
                parse_playlist(playlist(10,3).replace("#EXT-X-TARGETDURATION",tag+"\n#EXT-X-TARGETDURATION"),BASE,local_fixture=True)
    def test_reject_non_authorized_domain(self):
        with self.assertRaises(UnsupportedPlaylist):
            parse_playlist(playlist(10,1).replace("s10.ts","https://example.org/s.ts"),BASE)
    def test_generic_public_sources(self):
        for source in ('https://stream.smotrim.ru/live/index.m3u8','http://hls.mirtv.cdnvideo.ru/live/index.m3u8','http://185.37.150.46:8000/live/index.m3u8','https://river-1.rutube.ru/live/index.m3u8'):
            with self.subTest(source=source):
                self.assertEqual(len(parse_playlist(playlist(10,3),source).segments),3)
    def test_reject_unsafe_origin_and_downgrade(self):
        for source in ('http://127.0.0.1/x.m3u8','http://10.1.2.3/x.m3u8','http://169.254.169.254/x.m3u8','http://[::1]/x.m3u8','http://user:pw@example.org/x.m3u8','http://printer.local/x.m3u8','file:///tmp/x.m3u8','http://2130706433/x.m3u8'):
            with self.subTest(source=source),self.assertRaises(UnsupportedPlaylist):safe_url(source)
        origin='https://a.cdn.ngenix.net/live.m3u8'
        self.assertEqual(safe_url('https://b.cdn.ngenix.net/s.ts',origin=origin),'https://b.cdn.ngenix.net/s.ts')
        for target in ('http://a.cdn.ngenix.net/s.ts','https://private.example.org/s.ts','https://a.cdn.ngenix.net:8080/s.ts','https://127.0.0.1/s.ts'):
            with self.subTest(target=target),self.assertRaises(UnsupportedPlaylist):safe_url(target,origin=origin)
    def test_cross_origin_headers(self):
        hd={'User-Agent':'TV','Cookie':'secret','Authorization':'secret','X-Token':'secret','Referer':'private'}
        origin='https://a.cdn.ngenix.net/live.m3u8'
        self.assertEqual(_request_headers(hd,'https://a.cdn.ngenix.net/s.ts',origin),hd)
        self.assertEqual(_request_headers(hd,'https://b.cdn.ngenix.net/s.ts',origin),{'User-Agent':'TV'})
        self.assertEqual(_request_headers({'Origin':'https://smotrim.ru','Referer':'https://smotrim.ru/private?token=secret'},'https://b.cdn.ngenix.net/s.ts',origin),{'Origin':'https://smotrim.ru'})
    def test_capability_gate_not_channel_name(self):
        r=Recorder.__new__(Recorder);r._live_segment_mode=True;r._qa_segment_mode=False;r._qa_segment_fixture=False
        source='https://example.org/live/index.m3u8'
        with patch('core.live_hls_segments._get',return_value=(playlist(10,3).encode(),source)), patch('core.live_hls_segments._probe_ts_tracks',return_value=True):
            self.assertTrue(r._select_segment_mode(source,True,None,None,{}))
            self.assertFalse(r._select_segment_mode(source,True,None,None,{},origin='https://unrelated.example.net/master.m3u8'))
            self.assertFalse(r._select_segment_mode(source,False,None,None,{}))
            self.assertFalse(r._select_segment_mode(source,True,'separate-audio',None,{}))
            self.assertFalse(r._select_segment_mode(source,True,None,10,{}))
            self.assertFalse(r._select_segment_mode('https://example.org/stream.mp4',True,None,None,{}))
        for manifest in (playlist(10,3,True),playlist(10,3).replace('s10.ts','s10.m4s'),playlist(10,3).replace('#EXT-X-TARGETDURATION','#EXT-X-MAP:URI="init.mp4"\n#EXT-X-TARGETDURATION'),playlist(10,3).replace('#EXT-X-TARGETDURATION','#EXT-X-KEY:METHOD=AES-128,URI="secret"\n#EXT-X-TARGETDURATION'),playlist(10,3).replace('s10.ts','https://unrelated.example.net/s.ts')):
            with patch('core.live_hls_segments._get',return_value=(manifest.encode(),source)):
                self.assertFalse(r._select_segment_mode(source,True,None,None,{}))
        with patch('core.live_hls_segments._get',return_value=(playlist(10,3).encode(),source)), patch('core.live_hls_segments._probe_ts_tracks',return_value=False):
            self.assertFalse(r._select_segment_mode(source,True,None,None,{}))
        with patch('core.live_hls_segments._get',side_effect=requests.Timeout):
            self.assertFalse(r._select_segment_mode(source,True,None,None,{}))
            self.assertTrue(r._select_segment_mode(source,True,None,None,{},previous=True))
    def run_fixture(self,permanent=False):
        begin=time.monotonic(); asks={}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                asks[self.path]=asks.get(self.path,0)+1
                elapsed=time.monotonic()-begin
                if self.path=="/live.m3u8":
                    if 1.0<elapsed<2.0:self.send_error(503);return
                    n=min(8,3+int(elapsed))
                    p=max(0,n-4); body=playlist(p,n-p,n==8).encode()
                else:
                    if self.path=="/s1.ts" and (permanent or elapsed<2.0):
                        self.send_error(503);return
                    body=DATA
                self.send_response(200);self.send_header("Content-Length",str(len(body)));self.end_headers()
                if self.path=="/s4.ts" and asks[self.path]==1:
                    self.wfile.write(body[:len(body)//2]);return
                self.wfile.write(body)
        server=http.server.ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d:
                dest=Path(d)/"spool"
                r=capture(f"http://127.0.0.1:{server.server_port}/live.m3u8",dest,8,start_back=3,max_wall=11,local_fixture=True)
                self.assertEqual(r["requested_sequences"],list(range(8)))
                if permanent:
                    self.assertFalse(r["complete"]); self.assertIn(1,r["missing_sequences"])
                    self.assertFalse((dest/"verified.m3u8").exists())
                else:
                    self.assertTrue(r["complete"],r); self.assertEqual(r["saved_sequences"],list(range(8)))
                    self.assertTrue((dest/"verified.m3u8").exists());self.assertGreater(r["retry_counts"]["segment"],0)
                    self.assertGreater(r["retry_counts"]["playlist"],0)
        finally:server.shutdown();server.server_close()
    def test_recovers(self):self.run_fixture()
    def test_missing_is_not_success(self):self.run_fixture(permanent=True)
if __name__=="__main__": unittest.main()
