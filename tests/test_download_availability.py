"""Offline coverage: no broadcast segments or production network requests."""
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.download_availability import (LIVE_MESSAGE, classify_1tv_page, direct_live_page,
                                        media_manifest, probe_hls, provider_status)
from core.downloader import Downloader, DownloadTask, RETRYABLE_DOWNLOAD_STATUSES
from core.link_resolver import LinkInfo, resolve_link

URL = "https://www.1tv.ru/shows/vremya-pokazhet/vypuski/vremya-pokazhet-chast-1-vypusk-ot-24-12-2026"
LIVE = "https://www.1tv.ru/live"
HLS = "https://cdn.example/playlist.m3u8"
NOW = datetime(2026, 12, 24, 16, 20, tzinfo=timezone(timedelta(hours=3)))
OPEN = "#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:4\n#EXTINF:5,\na.ts\n#EXTINF:4.5,\nb.ts\n"
CLOSED = OPEN + "#EXT-X-ENDLIST\n"
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n720.m3u8\n"


def publisher_page(url=URL, start="2026-12-24T16:00:00+03:00", end="2026-12-24T17:00:00+03:00"):
    value = {"@type": "VideoObject", "url": url, "publication": {
        "@type": "BroadcastEvent", "isLiveBroadcast": True,
        "startDate": start, "endDate": end}}
    return '<script type="application/ld+json">' + json.dumps(value) + '</script>'


class MediaMetadataTests(unittest.TestCase):
    def test_closed_media(self):
        self.assertEqual(media_manifest(CLOSED), ("closed", 9.5, None))

    def test_open_media_not_a_claim_of_live(self):
        self.assertEqual(media_manifest(OPEN), ("open_playlist", None, None))

    def test_broken_empty_or_master_not_live(self):
        for body in ("<html>404</html>", "#EXTM3U\n#EXT-X-ENDLIST\n",
                     "#EXTM3U\n#EXTINF:5,\n#EXT-X-ENDLIST", " "):
            self.assertEqual(media_manifest(body)[0], "unknown")
        self.assertEqual(media_manifest(MASTER + "#EXT-X-ENDLIST\n"), ("master", None, "720.m3u8"))

    def test_master_reads_one_child_not_segments_or_keys(self):
        fetch = Mock(side_effect=[MASTER, CLOSED])
        self.assertEqual(probe_hls(HLS, {}, fetch=fetch), ("closed", 9.5))
        self.assertEqual([x.args[0] for x in fetch.call_args_list],
                         [HLS, "https://cdn.example/720.m3u8"])

    def test_open_media_and_stale_vod_are_neutral(self):
        self.assertEqual(probe_hls(HLS, fetch=Mock(return_value=OPEN)),
                         ("open_playlist", None))
        self.assertEqual(provider_status({"is_live": True, "extractor": "generic"}), "unknown")

    def test_network_failure_unknown(self):
        self.assertEqual(probe_hls(HLS, fetch=Mock(return_value=None)), ("unknown", None))
        self.assertEqual(probe_hls(HLS, fetch=Mock(side_effect=[MASTER, None])), ("unknown", None))

    def test_external_variant_not_fetched(self):
        fetch = Mock(return_value=MASTER.replace("720.m3u8", "https://other.example/stream.m3u8"))
        self.assertEqual(probe_hls(HLS, fetch=fetch), ("unknown", None))
        fetch.assert_called_once()

    def test_mp4_does_not_probe_hls(self):
        fetch = Mock()
        self.assertEqual(probe_hls("https://cdn.example/file.mp4", fetch=fetch), ("unknown", None))
        fetch.assert_not_called()

    def test_provider_status_explicit(self):
        for raw, state in (("is_live","live"), ("is_upcoming","upcoming"), ("post_live","processing"),
                           ("was_live","unknown"), ("not_live","unknown")):
            self.assertEqual(provider_status({"live_status": raw}), state)


class FirstChannelTests(unittest.TestCase):
    def test_exact_live_only(self):
        self.assertTrue(direct_live_page(LIVE+"?test=1"))
        self.assertFalse(direct_live_page("https://1tv.ru.example/live"))
        self.assertFalse(direct_live_page(URL))

    def test_episode_matching_broadcast_window(self):
        self.assertEqual(classify_1tv_page(URL, publisher_page(), NOW), "live")
        self.assertEqual(classify_1tv_page(URL, publisher_page(start="2026-12-24T17:00:00+03:00"), NOW), "upcoming")
        self.assertEqual(classify_1tv_page(URL, publisher_page(end="2026-12-24T16:10:00+03:00"), NOW), "unknown")
        self.assertEqual(classify_1tv_page(URL, publisher_page(url=URL+"-other"), NOW), "unknown")

    def test_placeholder_is_unconfirmed_not_live(self):
        page = '<title>Время покажет. Выпуск от 24.12.2026</title><div class="PlayerLayout" data-ready="false"></div><script>WysiwygPlayerRewind</script>'
        self.assertEqual(classify_1tv_page(URL, page, NOW), "unconfirmed")
        self.assertEqual(classify_1tv_page(URL, page, NOW+timedelta(days=1)), "unknown")
        self.assertEqual(classify_1tv_page(URL, page+'<div data-playlist-url="/playlist?video_id=7">', NOW), "unknown")
        self.assertEqual(classify_1tv_page(URL, page.replace("24.12.2026", "23.12.2026"), NOW), "unknown")

    def test_explicit_live_stops_before_network_and_fallback(self):
        with patch("core.link_resolver.requests.get") as get, patch("core.link_resolver._resolve_via_ytdlp") as ytdlp:
            info = resolve_link(LIVE, for_download=True)
        self.assertTrue(info.download_deferred)
        self.assertEqual(info.error, LIVE_MESSAGE)
        get.assert_not_called()
        ytdlp.assert_not_called()

    def test_short_live_redirect_stops_before_fallback(self):
        page = Mock(url=LIVE, text="")
        with patch("core.link_resolver.requests.get", return_value=page) as get, patch("core.link_resolver._resolve_via_ytdlp") as ytdlp:
            info = resolve_link("https://www.1tv.ru/-/abcdef", for_download=True)
        self.assertEqual(info.availability, "live")
        get.assert_called_once()
        ytdlp.assert_not_called()

    def test_short_finished_episode_still_works(self):
        page = Mock(url=URL, text='<div data-playlist-url="/playlist?video_id=7"></div>')
        playlist = Mock()
        playlist.json.return_value = [{"uid": 7, "title": "Время покажет", "duration": 120,
                                     "mbr":[{"name":"hd","src":"//cdn.example/episode.mp4"}]}]
        with patch("core.link_resolver.requests.get", side_effect=[page, playlist]):
            info = resolve_link("https://www.1tv.ru/-/abcdef", for_download=True)
        self.assertTrue(info.ok)
        self.assertEqual(info.video_url, "https://cdn.example/episode.mp4")

    def test_partial_closed_1tv_not_full_episode(self):
        result = LinkInfo(True, duration=3600, video_url=HLS)
        with patch("core.link_resolver._resolve_link", return_value=result), patch("core.link_resolver.probe_hls", return_value=("closed", 90)):
            info = resolve_link(URL, for_download=True)
        self.assertTrue(info.download_deferred)
        self.assertIn("Длительность", info.error)

    def test_inherited_recording_resolver_is_unchanged(self):
        result = LinkInfo(True, is_live=True, video_url=HLS, availability="live")
        with patch("core.link_resolver._resolve_link", return_value=result), patch("core.link_resolver.probe_hls") as probe:
            info = resolve_link(LIVE)
        self.assertIs(info, result)
        probe.assert_not_called()


class DownloadFlowTests(unittest.TestCase):
    def test_provider_live_upcoming_postlive(self):
        for state in ("live", "upcoming", "processing"):
            with patch("core.link_resolver._resolve_link",
                       return_value=LinkInfo(False, availability=state)), patch("core.link_resolver.probe_hls") as probe:
                info = resolve_link("https://provider.example/video", for_download=True)
            self.assertTrue(info.download_deferred)
            self.assertEqual(info.availability, state)
            probe.assert_not_called()

    def test_legacy_is_live_hint_does_not_gate_a_sealed_playlist(self):
        result = LinkInfo(True, is_live=True, video_url=HLS)
        with patch("core.link_resolver._resolve_link", return_value=result), patch("core.link_resolver.probe_hls", return_value=("closed", 90)):
            info = resolve_link("https://provider.example/video", for_download=True)
        self.assertTrue(info.ok)
        self.assertEqual(info.duration, 90)

    def test_unknown_network_does_not_block_working_vod(self):
        result = LinkInfo(True, duration=100, video_url=HLS)
        with patch("core.link_resolver._resolve_link", return_value=result), patch("core.link_resolver.probe_hls", return_value=("unknown", None)):
            info = resolve_link("https://provider.example/video", for_download=True)
        self.assertIs(info, result)

    def test_deferred_download_worker_never_launches_ffmpeg(self):
        with tempfile.TemporaryDirectory() as folder:
            downloader = Downloader()
            task = DownloadTask("test", LIVE, 720, Path(folder))
            with patch.object(downloader, "_check_task_directory", return_value=True), patch("core.downloader.subprocess.Popen") as popen:
                downloader._download_attempt(task, retry_tls=True)
            self.assertEqual(task.status, "waiting_source")
            self.assertIn(task.status, RETRYABLE_DOWNLOAD_STATUSES)
            self.assertEqual(task.error_message, LIVE_MESSAGE)
            self.assertEqual(list(Path(folder).iterdir()), [])
            popen.assert_not_called()

    def test_open_hls_guard_is_neutral(self):
        result = LinkInfo(True, video_url=HLS)
        with patch("core.link_resolver._resolve_link", return_value=result), patch("core.link_resolver.probe_hls", return_value=("open_playlist", None)):
            info = resolve_link("https://provider.example/video", for_download=True)
        self.assertTrue(info.download_deferred)
        self.assertNotEqual(info.error, LIVE_MESSAGE)


if __name__ == "__main__":
    unittest.main()
