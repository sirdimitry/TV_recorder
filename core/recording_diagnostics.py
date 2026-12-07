"""Local diagnostics for one recording session."""
import platform
import re
import shutil
import socket
import subprocess
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from urllib.parse import urlsplit

POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='RecordingNetwork')
URL = re.compile(r'(?i)\b(?:https?|rtsp|rtmp|srt|ftp|udp|tcp)://[^\s"<>\x27]+')
SECRET = re.compile(r'(?im)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|password|passwd|token|api[_-]?key|signature|secret)\s*[:=]\s*[^\r\n]+')
OPTIONS = {'-headers', '-cookies', '-http_proxy', '-authorization', '-auth_type', '-user_agent'}


def endpoint(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        scheme = parts.scheme.lower()
        port = parts.port
    except ValueError:
        return '', '', None
    return scheme, host, port


def redact(value):
    def public(match):
        scheme, host, port = endpoint(match[0])
        return f'{scheme}://{host}{f":{port}" if port else ""}/[…] ' if host else '[адрес скрыт]'
    value = URL.sub(public, str(value or ''))
    value = SECRET.sub(r'\1: [скрыто]', value)
    return re.sub(r'(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._+/=-]+', '[авторизация скрыта]', value)


def sanitize(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: '[скрыто]' if re.fullmatch(
                    r'(?i)authorization|proxy[-_]authorization|cookie[s]?|set[-_]cookie|headers|'
                    r'password|passwd|token|api[-_]?key|x[-_]api[-_]key|signature|secret', str(key))
                else sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    return value


def arguments(command):
    return ['[скрыто]' if i and command[i-1] in OPTIONS else redact(value)
            for i, value in enumerate(command)]


def source_info(url):
    scheme, host, _ = endpoint(url)
    path = url.split('?', 1)[0].lower()
    kind = 'HLS' if '.m3u8' in path else 'DASH' if '.mpd' in path else scheme.upper()
    return {'protocol': scheme, 'type': kind or 'Другой', 'domain': host}


def run_local(command, timeout=2):
    try:
        run = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        return run.stdout.strip() if run.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


@lru_cache(maxsize=8)
def ffmpeg_build(path):
    if not path:
        return {}
    lines = run_local([path, '-version']).splitlines()
    config = next((line for line in lines if line.startswith('configuration:')), '')
    tls = next((name for flag, name in (
        ('--enable-securetransport', 'SecureTransport'), ('--enable-openssl', 'OpenSSL'),
        ('--enable-gnutls', 'GnuTLS'), ('--enable-mbedtls', 'Mbed TLS'),
        ('--enable-libtls', 'LibreSSL libtls')) if flag in config), 'Не определено')
    return {'path': path, 'version': redact(lines[0]) if lines else None,
            'configuration': redact(config), 'tls': tls}


@lru_cache(maxsize=1)
def system_info():
    from utils.config import Config
    return {'app_version': Config.APP_VERSION,
            'macos': platform.mac_ver()[0], 'macos_build': run_local(['/usr/bin/sw_vers', '-buildVersion']),
            'architecture': platform.machine()}


def classify(line):
    checks = (
        ('WARNING', 'ffmpeg_reconnect', r'Will reconnect'),
        ('ERROR', 'tls_error', r'TLS|SSL|certificate verify'),
        ('ERROR', 'dns_error', r'could not resolve|name or service not known|getaddrinfo'),
        ('ERROR', 'http_error', r'HTTP error|server returned|HTTP/\d(?:\.\d)? [45][0-9]{2}'),
        ('ERROR', 'hls_segment_error', r'(?:error|failed).{0,80}segment|segment.{0,80}(?:error|failed)'),
        ('ERROR', 'hls_playlist_error', r'(?:error|failed).{0,80}(?:playlist|m3u8)'),
        ('ERROR', 'tcp_error', r'connection refused|connection timed out|connection reset|network is unreachable'),
    )
    for level, kind, pattern in checks:
        if re.search(pattern, line, re.I):
            return level, kind
    return 'ERROR', 'ffmpeg_error'


def network_sample(host, port):
    result = {'process_route': 'Не определено', 'incy': 'Не определено',
              'tailscale': 'Не определено', 'domain': host}
    if platform.system() == 'Darwin':
        interfaces = run_local(['/sbin/ifconfig']).splitlines()
        active = []
        current = ''
        for line in interfaces:
            if line and not line[0].isspace():
                current = line.split(':', 1)[0]
                if re.match(r'(utun|tun|tap|ppp|ipsec)\d+', current) and '<UP,' in line:
                    active.append(current)
            elif 'status: active' in line and current.startswith('en'):
                result.setdefault('active_physical_interfaces', []).append(current)
        result['vpn_interfaces'] = active
        hardware = run_local(['/usr/sbin/networksetup', '-listallhardwareports'])
        result['interface_types'] = {
            device: label for label, device in re.findall(r'Hardware Port: (.+)\nDevice: (en\d+)', hardware)
            if device in result.get('active_physical_interfaces', [])}
        proxy = run_local(['/usr/sbin/scutil', '--proxy'])
        result['system_proxy'] = (bool(re.search(r'(?:HTTPSEnable|HTTPEnable|SOCKSEnable|ProxyAutoConfigEnable)\s*:\s*1', proxy))
                                  if proxy else None)
        route = run_local(['/sbin/route', '-n', 'get', 'default'])
        gateway = re.search(r'gateway:\s*(\S+)', route)
        if gateway:
            result['gateway'] = gateway[1]
            ping = shutil.which('ping')
            if ping and re.fullmatch(r'\d+(?:\.\d+){3}', gateway[1]):
                result['gateway_icmp_reply'] = bool(run_local([ping, '-n', '-c', '1', '-W', '500', gateway[1]]))
    result['internet'] = 'Не определено; проверялся только источник'
    if not host or not port:
        return result
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        return {**result, 'dns_error': redact(error)}
    result['addresses_type'] = 'Не определено (ответ системного DNS)'
    result['dns_addresses'] = list(dict.fromkeys(item[4][0] for item in addresses))
    family, kind, protocol, _, address = addresses[0]
    if platform.system() == 'Darwin':
        route = run_local(['/sbin/route', '-n', 'get', *(['-inet6'] if family == socket.AF_INET6 else []), address[0]])
        interface = re.search(r'interface:\s*(\S+)', route)
        result['system_route_interface'] = interface[1] if interface else 'Не определено'
    started = monotonic()
    try:
        with socket.socket(family, kind, protocol) as connection:
            connection.settimeout(1.5)
            connection.connect(address)
        result['tcp_ms'] = round((monotonic()-started)*1000)
    except OSError as error:
        result['tcp_error'] = redact(error)
    return result
