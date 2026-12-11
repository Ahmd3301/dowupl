"""yt-dlp extractor plugin for Majed Koora.

Load it by putting this project on ``PYTHONPATH`` and letting yt-dlp discover the
``yt_dlp_plugins`` package::

    PYTHONPATH=/downloads/dowupl python -m yt_dlp -F "https://majed-koora.site/match/5970222"

The extractor itself lives in ``dowupl.majed`` so it can also be used as a plain
library (that is how the CLI and the tests drive it). This module is only the
yt-dlp adapter: it maps the resolution to an info dict with an HLS format and the
headers the CDN expects.

Two behaviours are deliberate and differ from the Kotlin (see the porting spec):

* the host is resolved at runtime (``dowupl.resolver``) because the hardcoded
  ``majed-koora.live`` (L3360) is now a parked domain;
* a match id that is not in the schedule is an error, not a silent fallback to
  the first stream on the page (the Kotlin's L3508-3510 behaviour).
"""

from __future__ import annotations

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

from dowupl.majed import MajedError, resolve_match


class MajedIE(InfoExtractor):
    IE_NAME = "majed"
    IE_DESC = "Majed Koora live matches (Vplyr port)"
    _VALID_URL = (
        r"https?://(?:www\.)?majed-koora\.(?:site|live|com)/(?:(?:match|watch|live)/)?(?P<id>\d+)"
    )

    def _real_extract(self, url):
        match_id = self._match_id(url)
        self.to_screen(f"[majed] resolving match {match_id}")
        try:
            resolution = resolve_match(match_id)
        except MajedError as exc:
            raise ExtractorError(f"majed: {exc}", expected=True) from exc

        stream = resolution.stream
        match = resolution.match
        home = match.get("home_team") or {}
        away = match.get("away_team") or {}
        title = None
        if isinstance(home, dict) and isinstance(away, dict):
            h = home.get("name") or home.get("short_name")
            a = away.get("name") or away.get("short_name")
            if h and a:
                title = f"{h} v {a}"
        if not title:
            title = stream.channel_name or f"Majed match {match_id}"

        headers = {"User-Agent": stream.user_agent, "Referer": stream.referer}
        return {
            "id": str(match_id),
            "title": title,
            "is_live": True,
            "formats": [
                {
                    "url": stream.url,
                    "format_id": "hls",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "http_headers": headers,
                }
            ],
            "http_headers": headers,
        }
