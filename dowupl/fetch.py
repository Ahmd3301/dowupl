"""One command that turns a URL plus a quality into a finished file.

This is the whole interface the Actions runner needs. The job body is one line:

    python -m dowupl.cli fetch --url "$URL" --quality 720 --out-dir /tmp/dowupl --json

It picks the platform from the URL, resolves the stream, chooses a variant for
the requested quality, downloads it with ffmpeg, verifies the result with
ffprobe, and prints one JSON object the bot can turn into a caption and a
progress line.

Quality accepts a height ("1080", "720p", "480"), "best", "worst", or "audio"
for the audio track of the best variant on its own.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from .krmzy import Krmzy, KrmzyError, KrmzySession, Variant, download_hls
from .sizes import measure_variants


class FetchError(RuntimeError):
    """A fetch that cannot be completed, with the reason named."""


class NotSupported(FetchError):
    """The URL belongs to a platform whose extractor is not wired up yet."""


# ---------------------------------------------------------------- platform
def platform_for(url: str) -> str:
    """Name the platform a URL belongs to, or raise NotSupported."""
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        raise FetchError(f"{url!r} is not an http(s) URL")
    if "krmzy" in host:
        return "krmzy"
    if "majed-koora" in host:
        return "majed"
    if "topcinem" in host:
        return "topcinema"
    if "faselhd" in host:
        return "faselhd"
    if "egydead" in host:
        return "egydead"
    raise NotSupported(f"no extractor for host {host!r}")


# ---------------------------------------------------------------- quality
def pick_variant(variants: List[Variant], quality: str) -> Variant:
    """Choose the variant a quality string asks for.

    A height that exists is used exactly. Otherwise the closest lower variant
    is used, and if there is none, the lowest. That is what a person pressing
    "720p" expects when the server only carries 480p.
    """
    if not variants:
        raise FetchError("the master playlist listed no variants")
    q = (quality or "best").strip().lower()
    if q in ("", "best", "max"):
        return max(variants, key=lambda v: v.height or 0)
    if q in ("worst", "min"):
        return min(variants, key=lambda v: v.height or 0)
    m = re.match(r"^(\d{3,4})p?$", q)
    if not m:
        raise FetchError(
            f"quality {quality!r} is not a height (720), best, worst or audio"
        )
    want = int(m.group(1))
    for v in variants:
        if v.height == want:
            return v
    lower = [v for v in variants if (v.height or 0) <= want]
    if lower:
        return max(lower, key=lambda v: v.height or 0)
    return min(variants, key=lambda v: v.height or 0)


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^\w\u0600-\u06FF.\-]+", "-", name, flags=re.UNICODE).strip("-.")
    return stem[:80] or "download"


# ---------------------------------------------------------------- fetch
def fetch(
    url: str,
    quality: str = "best",
    out_dir: str = ".",
    name: Optional[str] = None,
    ffmpeg: str = "ffmpeg",
    seconds: Optional[float] = None,
    timeout_s: int = 3600,
) -> Dict[str, Any]:
    """Resolve, download and verify one URL. Returns the result dict."""
    platform = platform_for(url)
    if platform != "krmzy":
        raise NotSupported(
            f"{platform}: the site layer is ported but no download path is wired up "
            f"yet (see README status)"
        )

    audio_only = (quality or "").strip().lower() == "audio"
    session = KrmzySession()
    try:
        ext = Krmzy(session)
        resolved = ext.resolve(url)
        # "audio" picks the best video variant and keeps only its audio track
        chosen = pick_variant(resolved.variants, "best" if audio_only else quality)

        title = None
        try:
            title = ext.series_name(url)
        except Exception:  # a missing title must not fail a download
            title = None

        stem = _safe_stem(name or f"{platform}-{chosen.height or 'best'}p")
        ext_name = ".m4a" if audio_only else ".mp4"
        out_path = os.path.join(out_dir, stem + ext_name)

        result = download_hls(
            chosen.url,
            out_path,
            referer=resolved.server.referer,
            seconds=seconds,
            ffmpeg=ffmpeg,
            timeout_s=timeout_s,
            audio_only=audio_only,
        )
    except KrmzyError as exc:
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        session.close()

    probe = result.get("ffprobe") or {}
    video = probe.get("video") or {}
    audio = probe.get("audio") or {}
    ok = bool(result.get("bytes")) and result.get("returncode") == 0

    return {
        "ok": ok,
        "platform": platform,
        "title": title,
        "server": resolved.server.label,
        "quality": "audio" if audio_only else f"{chosen.height}p",
        "variant": {
            "height": chosen.height,
            "bandwidth": chosen.bandwidth,
            "url": chosen.url,
        },
        "path": result.get("path"),
        "bytes": result.get("bytes", 0),
        "elapsed_s": result.get("elapsed_s"),
        "duration_s": probe.get("duration_s"),
        "bit_rate": probe.get("bit_rate"),
        "video": {"codec": video.get("codec"), "width": video.get("width"),
                  "height": video.get("height"), "fps": video.get("fps")} if not audio_only else None,
        "audio": {"codec": audio.get("codec"), "sample_rate": audio.get("sample_rate"),
                  "channels": audio.get("channels")},
        "stderr_tail": result.get("stderr_tail"),
    }




# ---------------------------------------------------------------- probe
def _og_image(html: str) -> Optional[str]:
    for pat in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image',
        r'<img[^>]+class=["\'][^"\']*poster[^"\']*["\'][^>]+src=["\']([^"\']+)',
    ):
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1)
    return None


def probe(url: str, ffmpeg: str = "ffmpeg") -> Dict[str, Any]:
    """What the bot needs to render the quality buttons: title, duration, poster, formats.

    Each format carries the size the delivered file will have, summed from the
    segments' own Content-Length and corrected for the remux (see sizes.py), not
    the master playlist's claimed bandwidth.
    """
    platform = platform_for(url)
    if platform != "krmzy":
        raise NotSupported(
            f"{platform}: no probe path is wired up yet (see README status)"
        )

    session = KrmzySession()
    try:
        ext = Krmzy(session)
        resolved = ext.resolve(url)
        variants = resolved.variants
        if not variants:
            raise FetchError("the master playlist listed no variants")

        title = None
        thumb = None
        try:
            title = ext.series_name(url)
            code, html = session.get(url, referer="https://krmzy.org/")
            if code == 200:
                thumb = _og_image(html)
        except Exception:
            pass

        measured = measure_variants(session, resolved, ffmpeg)
        duration = resolved.duration or next(
            (m["duration_s"] for m in measured if m.get("duration_s")), None
        )
        formats = []
        for m in measured:
            formats.append(
                {
                    "height": m["height"],
                    "width": m["width"],
                    "ext": "mp4",
                    "tbr": round((m["bandwidth"] or 0) / 1000) or None,
                    "size": m["bytes"],
                    "size_source": m["size_source"],
                    "segments": m["segments"],
                }
            )
    except KrmzyError as exc:
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        session.close()

    return {
        "ok": True,
        "platform": platform,
        "title": title,
        "duration_s": duration,
        "thumbnail": thumb,
        "server": resolved.server.label,
        "formats": formats,
    }
