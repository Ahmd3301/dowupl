"""yt-dlp extractor plugin for Krmzy.

    PYTHONPATH=/downloads/dowupl python -m yt_dlp -F "https://krmzy.org/episode/<slug>/"

Each HLS variant in the master playlist becomes one yt-dlp format, so the bot can
show real quality buttons with a bitrate-derived size estimate. A server can be
chosen with a fragment: ``...#srv=Turk``.

Downloads are expected to run through this project's ffmpeg path
(``dowupl.krmzy.download_hls``) rather than yt-dlp's own HTTP client, because
yt-dlp adds its own ``Accept-Language`` header and the artrk edges bind the m3u8
token to the header set of the request that minted it (Kotlin L3295-3300). The
formats below carry the exact UA and Referer, so ``--downloader ffmpeg`` also
works.
"""

from __future__ import annotations

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError, int_or_none

from dowupl.krmzy import Krmzy, KrmzyError, KrmzySession


class KrmzyIE(InfoExtractor):
    IE_NAME = "krmzy"
    IE_DESC = "Krmzy episodes (Vplyr port)"
    _VALID_URL = r"https?://(?:www\.)?krmzy\.org/(?:episode|series)/[^/?#]+/?(?:#(?P<frag>.+))?"

    def _real_extract(self, url):
        frag = self._match_valid_url(url).group("frag") or ""
        server_label = None
        if frag.startswith("srv="):
            server_label = frag[4:].replace("+", " ")
        clean_url = url.split("#", 1)[0]

        session = KrmzySession()
        try:
            ext = Krmzy(session)
            self.to_screen(f"[krmzy] resolving {clean_url}")
            resolved = ext.resolve(clean_url, label=server_label)
            title = ext.series_name(clean_url)
            duration = None
            if resolved.variants:
                duration = ext.variant_duration(resolved.variants[0].url, resolved.server.referer)
        except KrmzyError as exc:
            raise ExtractorError(f"krmzy: {exc}", expected=True) from exc
        finally:
            session.close()

        headers = {"User-Agent": ext.session.headers()["User-Agent"], "Referer": resolved.server.referer}
        formats = []
        for variant in resolved.variants:
            fid = f"{variant.height}p" if variant.height else f"{int((variant.bandwidth or 0) / 1000)}k"
            fmt = {
                "url": variant.url,
                "format_id": fid,
                "ext": "mp4",
                "protocol": "m3u8_native",
                "http_headers": headers,
            }
            if variant.height:
                fmt["height"] = variant.height
            if variant.width:
                fmt["width"] = variant.width
            if variant.bandwidth:
                fmt["tbr"] = variant.bandwidth / 1000.0
            if variant.codecs:
                fmt["vcodec"] = variant.codecs.split(",")[0]
            formats.append(fmt)

        return {
            "id": clean_url.rstrip("/").rsplit("/", 1)[-1],
            "title": title,
            "formats": formats,
            "duration": duration,
            "is_live": False,
            "http_headers": headers,
            "extractor_key": "Krmzy",
            "webpage_url": clean_url,
            "__post_extractor": None,
            "server": resolved.server.label,
        }
