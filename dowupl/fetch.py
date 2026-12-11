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

import json
import os
import re
import subprocess
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import generic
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
    if "topcin" in host:
        return "topcinema"
    # Everything else goes to yt-dlp: YouTube, Vimeo, a direct .m3u8 or .mpd,
    # and the long tail. The ported sites exist only because they need parsers.
    return "generic"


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
    if platform == "topcinema":
        return _fetch_topcinema(url, out_dir, name, ffmpeg, timeout_s)
    if platform == "generic":
        return _fetch_generic(url, quality, out_dir, name, ffmpeg)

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


# ---------------------------------------------------------------- topcinema
def topcinema_media(url: str) -> Dict[str, Any]:
    """A TopCinema watch page -> the one embed that actually serves a file.

    Returns the media, the title, and every server's attempt so a failure can
    name which embeds are gated instead of saying "not supported".
    """
    from .net import Fetcher, Session
    from .topcinema import TopCinema, nav_headers, resolve_media

    session = Session()
    try:
        tc = TopCinema(Fetcher(session), base=TopCinema.resolve_base(session)["base"])
        watch = tc.watch_url(url)
        media, attempts = resolve_media(tc, watch)
        title = None
        try:
            title = tc.parse_name(tc.fetcher.get(watch, nav_headers(watch)))
        except Exception:  # noqa: BLE001 - a missing title must not fail the probe
            title = None
    finally:
        session.close()
    return {
        "watch": watch,
        "title": title,
        "media": media,
        "attempts": [a.as_dict() for a in attempts],
    }


def _ffprobe_remote(url: str, referer: str, ffmpeg: str = "ffmpeg") -> Dict[str, Any]:
    """Read the real resolution and duration straight off a remote media file."""
    from .topcinema import UA

    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
    if not os.path.exists(ffprobe):
        ffprobe = "ffprobe"
    headers = "User-Agent: %s\r\nReferer: %s\r\n" % (UA, referer)
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
             "-headers", headers, "-i", url],
            capture_output=True, text=True, timeout=120,
        )
        data = json.loads(proc.stdout or "{}")
    except Exception:  # noqa: BLE001
        return {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    fmt = data.get("format") or {}
    return {
        "width": video.get("width"),
        "height": video.get("height"),
        "duration_s": float(fmt.get("duration") or 0) or None,
        "bit_rate": int(fmt.get("bit_rate") or 0) or None,
    }


def _probe_topcinema(url: str, ffmpeg: str) -> Dict[str, Any]:
    found = topcinema_media(url)
    media = found["media"]
    if media is None:
        detail = "; ".join("%s: %s" % (a["server"], a["reason"]) for a in found["attempts"]) or "no servers"
        raise FetchError("no embed served a file (%s)" % detail)
    meta = _ffprobe_remote(media.url, media.referer, ffmpeg)
    return {
        "ok": True,
        "platform": "topcinema",
        "title": found["title"],
        "duration_s": meta.get("duration_s"),
        "thumbnail": None,
        "server": media.server,
        "formats": [
            {
                "height": meta.get("height"),
                "width": meta.get("width"),
                "ext": "mp4",
                "tbr": round(meta["bit_rate"] / 1000) if meta.get("bit_rate") else None,
                "size": media.size,
                "size_source": "content-range",
                "segments": 1,
            }
        ],
        "attempts": found["attempts"],
    }


def _fetch_topcinema(url: str, out_dir: str, name: Optional[str], ffmpeg: str, timeout_s: int) -> Dict[str, Any]:
    from .runner import download

    found = topcinema_media(url)
    media = found["media"]
    if media is None:
        detail = "; ".join("%s: %s" % (a["server"], a["reason"]) for a in found["attempts"]) or "no servers"
        raise FetchError("no embed served a file (%s)" % detail)
    meta = _ffprobe_remote(media.url, media.referer, ffmpeg)
    stem = _safe_stem(name or "topcinema-%sp" % (meta.get("height") or "best"))
    out_path = os.path.join(out_dir, stem + ".mp4")
    result = download(
        media.url, media.referer, out_path, ffmpeg=ffmpeg,
        duration=meta.get("duration_s"), adts=False,
    )
    if not result.get("bytes"):
        raise FetchError("the download produced no file")
    probe_meta = result.get("ffprobe") or {}
    video = probe_meta.get("video") or {}
    audio = probe_meta.get("audio") or {}
    return {
        "ok": result.get("returncode") == 0,
        "platform": "topcinema",
        "title": found["title"],
        "server": media.server,
        "quality": "%sp" % (video.get("height") or meta.get("height")),
        "path": result.get("path"),
        "bytes": result.get("bytes", 0),
        "elapsed_s": result.get("elapsed_s"),
        "duration_s": probe_meta.get("duration_s") or meta.get("duration_s"),
        "bit_rate": probe_meta.get("bit_rate"),
        "video": {"codec": video.get("codec"), "width": video.get("width"), "height": video.get("height")},
        "audio": {"codec": audio.get("codec"), "channels": audio.get("channels")},
        "stderr_tail": result.get("stderr_tail"),
        "attempts": found["attempts"],
    }


def _height_from_quality(quality: str, formats: List[Dict[str, Any]]) -> Optional[int]:
    """A quality string -> the height to ask yt-dlp for (None means best)."""
    heights = sorted({f["height"] for f in formats if f.get("height")})
    if not heights:
        return None
    q = (quality or "best").strip().lower()
    if q in ("", "best", "max"):
        return max(heights)
    if q in ("worst", "min"):
        return min(heights)
    m = re.match(r"^(\d{3,4})p?$", q)
    if not m:
        return max(heights)
    want = int(m.group(1))
    if want in heights:
        return want
    lower = [h for h in heights if h <= want]
    return max(lower) if lower else min(heights)


def _fetch_generic(url: str, quality: str, out_dir: str, name: Optional[str], ffmpeg: str) -> Dict[str, Any]:
    info = generic.probe(url)
    height = _height_from_quality(quality, info.get("formats") or [])
    stem = _safe_stem(name or "ytdlp-%sp" % (height or "best"))
    out_path = os.path.join(out_dir, stem + ".mp4")
    result = generic.download(url, height, out_path, ffmpeg=ffmpeg, duration=info.get("duration_s"))
    if not result.get("bytes"):
        raise FetchError("yt-dlp produced no file")
    probe_meta = result.get("ffprobe") or {}
    video = probe_meta.get("video") or {}
    audio = probe_meta.get("audio") or {}
    return {
        "ok": result.get("ok"),
        "platform": "generic",
        "title": info.get("title"),
        "server": info.get("server"),
        "quality": "%sp" % (video.get("height") or height or "best"),
        "path": result.get("path"),
        "bytes": result.get("bytes", 0),
        "elapsed_s": result.get("elapsed_s"),
        "duration_s": probe_meta.get("duration_s") or info.get("duration_s"),
        "bit_rate": probe_meta.get("bit_rate"),
        "video": {"codec": video.get("codec"), "width": video.get("width"), "height": video.get("height")},
        "audio": {"codec": audio.get("codec"), "channels": audio.get("channels")},
        "stderr_tail": result.get("stderr_tail"),
    }


def probe(url: str, ffmpeg: str = "ffmpeg") -> Dict[str, Any]:
    """What the bot needs to render the quality buttons: title, duration, poster, formats.

    Each format carries the size the delivered file will have, summed from the
    segments' own Content-Length and corrected for the remux (see sizes.py), not
    the master playlist's claimed bandwidth.
    """
    platform = platform_for(url)
    if platform == "topcinema":
        return _probe_topcinema(url, ffmpeg)
    if platform == "generic":
        return generic.probe(url)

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
