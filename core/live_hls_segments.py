"""Loss-aware clear MPEG-TS HLS recorder.

Keeps the playlist poller independent of the segment workers. No browser,
decryption, transcoding, or guessing of missing segment URIs.
"""
from __future__ import annotations
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from urllib.parse import urljoin, urlsplit
import json
import ipaddress
import re
import subprocess
import time
import requests

class UnsupportedPlaylist(ValueError):
    pass

@dataclass(frozen=True)
class Segment:
    sequence: int
    url: str
    duration: float

@dataclass(frozen=True)
class Playlist:
    segments: tuple[Segment, ...]
    target_duration: float
    ended: bool

# Restrict every playlist/segment/redirect to the explicitly selected source's
# origin, or the two known CDN families; never forward credentials cross-origin.
_SHARED_CDNS = ('.cdn.ngenix.net', '.cdnvideo.ru')

def _origin(url):
    q = urlsplit(url)
    return (q.scheme, q.hostname, q.port or (443 if q.scheme == 'https' else 80))

def safe_url(url: str, *, local_fixture: bool = False, origin: str | None = None) -> str:
    try:
        q = urlsplit(url)
        host = q.hostname
        _ = q.port
    except (ValueError, TypeError):
        raise UnsupportedPlaylist('invalid source') from None
    if not host or q.username is not None or q.password is not None or q.scheme not in ('http','https') or '\\' in url or any(c.isspace() for c in url):
        raise UnsupportedPlaylist('invalid source')
    if local_fixture:
        if q.scheme != 'http' or host != '127.0.0.1' or (origin and _origin(url) != _origin(origin)):
            raise UnsupportedPlaylist('fixture must stay on the local test server')
        return url
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if ('.' not in host or host.endswith('.') or host.endswith(('.localhost','.local','.internal','.lan','.home','.invalid')) or not re.fullmatch(r'[a-z0-9.-]+',host) or all(c.isdigit() or c=='.' for c in host)):
            raise UnsupportedPlaylist('not a public source') from None
    else:
        if not address.is_global or address.is_multicast:
            raise UnsupportedPlaylist('not a public source')
    if origin:
        qs = urlsplit(origin)
        if qs.scheme == 'https' and q.scheme != 'https':
            raise UnsupportedPlaylist('HTTPS downgrade')
        if _origin(url) != _origin(origin):
            # Permit HTTPS upgrade at same host or trusted CDN siblings on standard ports.
            standard = q.port in (None, 443 if q.scheme == 'https' else 80) and qs.port in (None, 443 if qs.scheme == 'https' else 80)
            if not standard or not (host == qs.hostname or any(host.endswith(x) and (qs.hostname or '').endswith(x) for x in _SHARED_CDNS)):
                raise UnsupportedPlaylist('cross-origin source outside selected CDN')
    return url

def _request_headers(headers, url, origin):
    if _origin(url) == _origin(origin):
        return dict(headers)
    # The supplied Authorization/Cookie/Referer/Origin or custom tokens must
    # not escape the original host, even between trusted CDN siblings.
    clean = {k:v for k,v in headers.items() if k.lower() in ('user-agent','accept')}
    # Preserve public origin-only Referer/Origin values used by TV channels,
    # but never URLs containing a path, query token, fragment or credentials.
    for key,value in headers.items():
        if key.lower() not in ('referer','origin'):
            continue
        try:
            q=urlsplit(value)
            if q.scheme in ('http','https') and q.hostname and q.path in ('','/') and not (q.query or q.fragment or q.username or q.password):
                clean[key]=value
        except (ValueError,TypeError):
            pass
    return clean

def is_hls_candidate(url):
    return '.m3u8' in url.lower() if isinstance(url,str) else False

def parse_playlist(text: str, base: str, *, local_fixture=False, origin=None) -> Playlist:
    origin = origin or base
    safe_url(base, local_fixture=local_fixture, origin=origin)
    if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        raise UnsupportedPlaylist("not an HLS playlist")
    m = re.search(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)\s*$", text, re.M)
    td = re.search(r"^#EXT-X-TARGETDURATION:(\d+)\s*$", text, re.M)
    if not m or not td or not int(td[1]):
        raise UnsupportedPlaylist("missing media sequence or target duration")
    if re.search(r"^#EXT-X-(?:MAP|BYTERANGE|DISCONTINUITY|STREAM-INF|GAP)(?::|$)", text, re.M):
        raise UnsupportedPlaylist("only continuous clear MPEG-TS variant is supported")
    if any(not re.match(r"^#EXT-X-KEY:METHOD=NONE(?:,|$)", l) for l in text.splitlines() if l.startswith("#EXT-X-KEY:")):
        raise UnsupportedPlaylist("encrypted streams are not supported")
    seq = int(m[1]); duration = None; rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",", 1)[0])
            if not 0 < duration <= 60:
                raise UnsupportedPlaylist("invalid segment duration")
        elif line and not line.startswith("#"):
            if duration is None:
                raise UnsupportedPlaylist("missing segment duration")
            rows.append(Segment(seq, safe_url(urljoin(base, line), local_fixture=local_fixture, origin=origin), duration))
            seq += 1
            duration = None
    if not rows:
        raise UnsupportedPlaylist("empty media playlist")
    return Playlist(tuple(rows), float(td[1]), "#EXT-X-ENDLIST" in text)

def _ts_valid(data: bytes) -> bool:
    return len(data) >= 188 * 3 and len(data) % 188 == 0 and all(
        data[offset] == 0x47 for offset in range(0, len(data), 188))

class _NoImplicitAuth(requests.auth.AuthBase):
    def __call__(self, request):
        return request

def _get(session, url, headers, max_bytes, *, local_fixture=False, origin=None, manifest_only=False):
    origin = origin or url
    session.auth = _NoImplicitAuth()
    for _ in range(4):
        safe_url(url, local_fixture=local_fixture, origin=origin)
        if _origin(url) != _origin(origin):
            session.cookies.clear()
        with session.get(url, headers={**_request_headers(headers,url,origin), "Accept-Encoding": "identity"},
                         timeout=(4, 12 if manifest_only else 10), allow_redirects=False, stream=True) as resp:
            if resp.status_code in (301,302,303,307,308):
                location = resp.headers.get("Location")
                if not location:
                    raise requests.HTTPError("redirect without Location")
                redirect = safe_url(urljoin(url, location), local_fixture=local_fixture, origin=origin)
                if urlsplit(url).scheme == 'https' and urlsplit(redirect).scheme != 'https':
                    raise UnsupportedPlaylist('HTTPS redirect downgrade')
                url = redirect
                continue
            resp.raise_for_status()
            if resp.status_code != 200:
                raise requests.HTTPError("expected HTTP 200")
            body = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                body.extend(chunk)
                if manifest_only and len(body)>=16 and not body.lstrip(b'\xef\xbb\xbf \r\n').startswith(b'#EXTM3U'):
                    raise UnsupportedPlaylist('not a text HLS manifest')
                if len(body) > max_bytes:
                    raise ValueError("response exceeds size limit")
            length = resp.headers.get("Content-Length")
            if length is not None and int(length) != len(body):
                raise ValueError("truncated HTTP response")
            return bytes(body), resp.url
    raise requests.HTTPError("too many redirects")

def _probe_ts_tracks(data, *, expect_audio=True):
    """Use metadata only, on one already-authorized segment in memory."""
    if not _ts_valid(data):
        return False
    try:
        proc=subprocess.run(['ffprobe','-v','error','-f','mpegts','-show_entries','stream=codec_type','-of','json','-i','pipe:0'],
                            input=data,capture_output=True,timeout=8)
        if proc.returncode:
            return False
        kinds={v.get('codec_type') for v in json.loads(proc.stdout).get('streams',[])}
        return 'video' in kinds and (not expect_audio or 'audio' in kinds)
    except (OSError,ValueError,subprocess.TimeoutExpired):
        return False

def supports_clear_playlist(url, headers, *, local_fixture=False, previously_supported=False,
                            verify_tracks=False, expect_audio=True):
    """Select only clear, continuous live media HLS. When recording, inspect
    one TS segment in memory to confirm the required tracks before choosing.
    Metadata-only callers do not request media. Previously verified sources
    retain recovery on transient network failures, never on a format failure.
    """
    if not is_hls_candidate(url):
        return False
    try:
        safe_url(url,local_fixture=local_fixture)
        with requests.Session() as session:
            data,resolved=_get(session,url,dict(headers or {}),2_000_000,local_fixture=local_fixture,origin=url,manifest_only=True)
            playlist=parse_playlist(data.decode('utf-8-sig'),resolved,local_fixture=local_fixture,origin=url)
            if playlist.ended or any(urlsplit(x.url).path.lower().endswith(('.m4s','.mp4','.aac','.mp3','.vtt','.webvtt')) for x in playlist.segments):
                return False
            if verify_tracks and not previously_supported:
                sample,_=_get(session,playlist.segments[-1].url,dict(headers or {}),24*1024*1024,local_fixture=local_fixture,origin=url)
                return _probe_ts_tracks(sample,expect_audio=expect_audio)
            return True
    except requests.RequestException:
        return previously_supported
    except (ValueError,UnicodeError):
        return False

def _atomic_json(target, obj):
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)

def capture(url: str, dest: Path, duration: float, *, headers=None, start_back=3,
            max_wall=None, cancel: Event|None=None, local_fixture=False, progress=None, emit=None):
    """Return receipt and local manifest only on complete sequence coverage.
    Playlist polling is separate from network workers; failed segments are
    requeued with backoff, so four stale URLs cannot starve the later ones.
    """
    from threading import local
    safe_url(url, local_fixture=local_fixture)
    if not 0 < duration <= 86400 or not 1 <= start_back <= 20:
        raise ValueError("invalid duration/start position")
    dest = Path(dest); dest.mkdir(parents=True, exist_ok=False)
    headers = dict(headers or {}); cancel = cancel or Event()
    started=time.monotonic(); stop_at=started+(max_wall or duration+90)
    known={}; pending={}; done={}; terminal={}; requested=[]
    due={}; expires={}; attempts={}
    retry={"segment":0,"playlist":0}
    target=2.; first=None; next_seq=None; planned=0.; ended=False
    fatal=None; next_poll=started; previous=(); local_session=local(); emitted=0
    recorded_threads=[]
    def fetch_once(segment):
        if not hasattr(local_session,"session"):
            local_session.session=requests.Session()
            recorded_threads.append(local_session.session)
        try:
            data,_=_get(local_session.session,segment.url,headers,24*1024*1024,local_fixture=local_fixture,origin=url)
            if not _ts_valid(data):
                raise ValueError("incomplete or invalid MPEG-TS")
            temp=dest/f"{segment.sequence}.part"; final=dest/f"{segment.sequence}.ts"
            temp.write_bytes(data);temp.replace(final)
            return final,None
        except (requests.RequestException,ValueError,OSError) as exc:
            return None,type(exc).__name__
    def poll_once():
        with requests.Session() as ses:
            data,resolved=_get(ses,url,headers,2_000_000,local_fixture=local_fixture,origin=url,manifest_only=True)
            return parse_playlist(data.decode("utf-8-sig"),resolved,local_fixture=local_fixture,origin=url)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool,ThreadPoolExecutor(max_workers=1) as poller:
            polling=None
            while not cancel.is_set() and time.monotonic()<stop_at:
                now=time.monotonic()
                if polling is not None and polling.done():
                    try:
                        pl=polling.result();target=pl.target_duration;ended=pl.ended
                        signature=tuple((s.sequence,s.url) for s in pl.segments)
                        next_poll=now+max(.25,target if signature!=previous else target/2)
                        previous=signature
                        if first is None:
                            first=pl.segments[max(0,len(pl.segments)-start_back)].sequence
                            next_seq=first
                        # Keep exact sequence/URI, including segments which
                        # later slide out of the media playlist.
                        horizon=min(180.,max(10.,2*sum(s.duration for s in pl.segments)+target))
                        for sg in pl.segments:
                            if sg.sequence<first:continue
                            old=known.get(sg.sequence)
                            if old and old!=sg:raise UnsupportedPlaylist("same sequence changed within selected rendition")
                            if old is None:
                                known[sg.sequence]=sg;expires[sg.sequence]=min(stop_at,now+horizon)
                        while planned<duration:
                            sg=known.get(next_seq)
                            if sg is None:
                                if next_seq<pl.segments[0].sequence:
                                    terminal[next_seq]="sequence left playlist before discovery"
                                    requested.append(next_seq);planned+=target;next_seq+=1;continue
                                break
                            requested.append(next_seq);due[next_seq]=now;attempts[next_seq]=0
                            planned+=sg.duration;next_seq+=1
                    except requests.RequestException:
                        retry["playlist"]+=1;next_poll=now+max(.25,target/2)
                    except (UnsupportedPlaylist,ValueError) as exc:
                        fatal=str(exc);cancel.set()
                    finally:polling=None
                if fatal:break
                if polling is None and not ended and planned<duration and now>=next_poll:
                    polling=poller.submit(poll_once)
                for seq,f in list(pending.items()):
                    if not f.done():continue
                    path,error=f.result();del pending[seq]
                    if path:done[seq]=path
                    else:
                        retry["segment"]+=1;attempts[seq]+=1
                        if now>=expires.get(seq,stop_at):terminal[seq]=error or "segment expired"
                        else:due[seq]=now+min(3.,.25*1.6**min(attempts[seq],8))
                for seq in list(due):
                    if now>=expires.get(seq,stop_at):
                        terminal[seq]="segment expired before retry";del due[seq]
                # Prioritize the earliest due job, not an endlessly delayed
                # low sequence. The queue stays fair during a long outage.
                ready=sorted((t,seq) for seq,t in due.items() if t<=now)
                for _,seq in ready[:max(0,4-len(pending))]:
                    del due[seq];pending[seq]=pool.submit(fetch_once,known[seq])
                if emit is not None:
                    while emitted < len(requested) and requested[emitted] in done:
                        emit(done[requested[emitted]])
                        emitted += 1
                    if emitted < len(requested) and requested[emitted] in terminal:
                        fatal="unrecoverable sequence gap"
                        break
                if progress:progress({"requested":len(requested),"received":len(done),"pending":len(pending)+len(due),"retry":dict(retry)})
                if (planned>=duration or ended) and not pending and not due:break
                cancel.wait(.1)
            # Finish only already-active I/O, bounded by the request timeout.
            for seq,f in pending.items():
                path,error=f.result()
                if path:done[seq]=path
                else:terminal[seq]=error
    finally:
        for ses in recorded_threads:ses.close()
    if emit is not None and not cancel.is_set():
        while emitted < len(requested) and requested[emitted] in done:
            emit(done[requested[emitted]])
            emitted += 1
    missing=[seq for seq in requested if seq not in done]
    complete=not fatal and not missing and planned>=duration and first is not None
    result={"complete":complete,"planned_seconds":planned,"duration_seconds":sum(known[n].duration for n in done),
            "requested_sequences":requested,"saved_sequences":sorted(done),"missing_sequences":missing,
            "retry_counts":dict(retry),"terminal_sequences":sorted(terminal),"emitted_sequences":emitted,"reason":fatal or (None if complete else "incomplete interval"),
            "wall_seconds":round(time.monotonic()-started,3)}
    if complete and emit is None:
        manifest=dest/"verified.m3u8"
        manifest.write_text("#EXTM3U\n#EXT-X-VERSION:3\n"
            +f"#EXT-X-TARGETDURATION:{max(1,int(target+.999))}\n#EXT-X-MEDIA-SEQUENCE:{first}\n"
            +"".join(f"#EXTINF:{known[n].duration:.6f},\n{done[n].name}\n" for n in requested)
            +"#EXT-X-ENDLIST\n",encoding="utf-8")
        result["manifest"]=str(manifest)
    _atomic_json(dest/"receipt.json",result)
    return result
