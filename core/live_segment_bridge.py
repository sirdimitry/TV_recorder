"""Adapter: ordered verified MPEG-TS segments feed FFmpeg over stdin.

No network reads occur in FFmpeg itself. Producer and pipe writer are separate
so a slow writer cannot prevent polling. Existing Recorder owns publication.
"""
from pathlib import Path
from queue import Queue, Empty
from threading import Event, Thread
from core.live_hls_segments import capture, safe_url, UnsupportedPlaylist

class SegmentBridge:
    def __init__(self, process, url, spool, *, headers, duration, start_back, local_fixture=False, retain_segments=True):
        safe_url(url,local_fixture=local_fixture)
        self.process=process; self.spool=Path(spool); self.cancel=Event()
        self.retain_segments=retain_segments
        self.queue=Queue(); self.report=None; self.error=None; self.local_fixture=local_fixture
        self.producer=Thread(target=self._capture,args=(url,headers,duration,start_back),daemon=True,name='SegmentCapture')
        self.writer=Thread(target=self._write,daemon=True,name='SegmentPipe')
    def start(self):
        self.writer.start(); self.producer.start()
    def _capture(self,url,headers,duration,start_back):
        try:
            self.report=capture(url,self.spool,duration,headers=headers,start_back=start_back,
                                cancel=self.cancel,local_fixture=self.local_fixture,emit=self.queue.put)
            if not self.report['complete'] and (not self.cancel.is_set() or self.report['terminal_sequences'] or self.report['reason'] != 'incomplete interval'):
                self.error=self.report['reason'] or 'incomplete segment sequence'
        except Exception as exc:
            self.error=type(exc).__name__
        finally:
            self.queue.put(None)
    def _write(self):
        try:
            while not self.cancel.is_set():
                try:path=self.queue.get(timeout=.25)
                except Empty:continue
                if path is None:break
                with path.open('rb') as src:
                    while not self.cancel.is_set():
                        chunk=src.read(128*1024)
                        if not chunk:break
                        self.process.stdin.write(chunk)
                self.process.stdin.flush()
                if not self.retain_segments and not self.cancel.is_set():
                    path.unlink(missing_ok=True)
        except (BrokenPipeError,OSError,ValueError):
            # Recorder may have intentionally stopped or reached its -t limit.
            self.cancel.set()
        finally:
            try:self.process.stdin.close()
            except (OSError,ValueError):pass
    def close(self):
        self.cancel.set()
        self.writer.join(timeout=3)
        self.producer.join(timeout=10)
        return self.report
