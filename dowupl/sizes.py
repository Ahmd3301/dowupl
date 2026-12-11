"""How big the file the user receives will be.

Three numbers are involved, and only one of them is trustworthy:

* The master playlist's BANDWIDTH is the encoder's claim. Measured on the Krmzy
  episode it was 12-30% below what actually arrived, so it is not used unless
  nothing else works.
* The sum of every segment's own length (a HEAD per segment, Content-Length) is
  exact for the transport. But the delivered file is not the transport: ffmpeg
  remuxes the TS segments into MP4 and drops container overhead. Measured on the
  same episode, the remux came out at 0.9250 of the segment sum on the 360p rung
  and 0.9747 on the 720p rung.
* The remuxed size is what arrives. So the ratio is measured per variant: a short
  window of segments is remuxed with the exact ffmpeg command the download uses,
  and that ratio is applied to the whole playlist.

The same window also reports the real resolution, which the master's RESOLUTION
attribute has been wrong about (a "1080p" rung that delivered 1280x720).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

CALIB_SEGMENTS = 4
# The remux ratio is a property of the content, not a constant: on the Krmzy 360p
# rung, six-segment windows measured 0.899, 0.917, 0.919, 0.925, 0.935 and 0.945
# depending on where they sat. Averaging three windows spread across the file
# landed at 0.923 against a full-file 0.9255, so that is what this does.
CALIB_WINDOWS = (1.0 / 6, 0.5, 5.0 / 6)
HEAD_WORKERS = 12


@dataclass
class VariantSize:
    bytes: Optional[int]
    ts_bytes: int
    ratio: Optional[float]
    segments: int
    measured: int
    source: str
    duration: Optional[float]
    width: Optional[int]
    height: Optional[int]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "bytes": self.bytes,
            "ts_bytes": self.ts_bytes,
            "ratio": round(self.ratio, 4) if self.ratio else None,
            "segments": self.segments,
            "measured": self.measured,
            "source": self.source,
            "duration": self.duration,
            "width": self.width,
            "height": self.height,
        }


# ---------------------------------------------------------------- playlist
def playlist(session, url: str, referer: str) -> Tuple[List[str], Optional[float]]:
    """Segment URLs and total duration from a media playlist."""
    code, body = session.get(url, referer=referer)
    if code != 200 or not body.lstrip().startswith("#EXTM3U"):
        return [], None
    segs: List[str] = []
    total = 0.0
    pending: Optional[float] = None
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            try:
                pending = float(line.split(":", 1)[1].split(",")[0])
            except (IndexError, ValueError):
                pending = None
        elif line and not line.startswith("#"):
            segs.append(urljoin(url, line))
            total += pending or 0.0
            pending = None
    return segs, (total or None)


# ---------------------------------------------------------------- measuring
def segment_lengths(session, segs: List[str], referer: str, workers: int = HEAD_WORKERS) -> List[Optional[int]]:
    def one(url: str) -> Optional[int]:
        return session.head(url, referer=referer)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, segs))


def _ffprobe_size(path: str, ffmpeg: str) -> Tuple[Optional[int], Optional[int]]:
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
    if not os.path.exists(ffprobe):
        ffprobe = "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        parts = out.split(",")
        return int(parts[0]), int(parts[1])
    except Exception:
        return None, None


def remux_ratio(
    session,
    segs: List[str],
    referer: str,
    ffmpeg: str = "ffmpeg",
    expected: Optional[List[Optional[int]]] = None,
    count: int = CALIB_SEGMENTS,
) -> Tuple[Optional[float], Optional[int], Optional[int]]:
    """Remux short windows and return (output/input bytes, width, height).

    Windows sit at a sixth, a half and five sixths of the playlist: the first and
    last segments of a VOD playlist behave differently (the tail window measured
    0.78 and 0.94 on rungs whose middle windows measured 0.925 and 0.975), and a
    single window can be 2% off on its own. The returned ratio is byte-weighted
    over every window that remuxed cleanly.
    """
    if not ffmpeg or len(segs) < count * 2:
        return None, None, None

    total_in = 0
    total_out = 0
    width: Optional[int] = None
    height: Optional[int] = None
    for fraction in CALIB_WINDOWS:
        start = max(0, min(len(segs) - count, int(len(segs) * fraction)))
        window = segs[start:start + count]
        window_expected = (expected[start:start + count] if expected else None)
        ratio, in_bytes, out_bytes, w, h = _remux_window(session, window, referer, ffmpeg, window_expected)
        if ratio is None:
            continue
        total_in += in_bytes
        total_out += out_bytes
        width = width or w
        height = height or h
    if not total_in:
        return None, None, None
    return total_out / total_in, width, height


def _remux_window(
    session,
    window: List[str],
    referer: str,
    ffmpeg: str,
    expected: Optional[List[Optional[int]]] = None,
) -> Tuple[Optional[float], int, int, Optional[int], Optional[int]]:
    if len(window) < 2:
        return None, 0, 0, None, None
    tmp = tempfile.mkdtemp(prefix="dowupl-size-")
    try:
        lines = [
            "#EXTM3U",
            "#EXT-X-TARGETDURATION:10",
            "#EXT-X-VERSION:3",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-MEDIA-SEQUENCE:0",
        ]
        in_bytes = 0
        for i, seg in enumerate(window):
            resp = session.request("GET", seg, referer=referer)
            if resp is None or resp.status_code != 200 or not resp.content:
                return None, 0, 0, None, None
            body = resp.content
            want = expected[i] if expected and i < len(expected) else None
            if want and abs(len(body) - want) > want * 0.01:
                # A short read would make the ratio wrong in the direction that
                # overstates the file. Try once more, then give up on the window.
                resp = session.request("GET", seg, referer=referer)
                body = resp.content if resp is not None and resp.status_code == 200 else b""
                if not body or abs(len(body) - want) > want * 0.01:
                    return None, 0, 0, None, None
            path = os.path.join(tmp, "s%02d.ts" % i)
            with open(path, "wb") as fh:
                fh.write(body)
            in_bytes += len(body)
            lines += ["#EXTINF:10.000,", path]
        lines.append("#EXT-X-ENDLIST")
        pl = os.path.join(tmp, "p.m3u8")
        with open(pl, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        out = os.path.join(tmp, "out.mp4")
        # The same command runner.download() uses, so the ratio is the ratio the
        # user's file will actually have.
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", pl, "-c", "copy",
             "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out],
            capture_output=True, text=True, timeout=300,
        )
        if not os.path.exists(out) or not in_bytes:
            return None, 0, 0, None, None
        out_bytes = os.path.getsize(out)
        width, height = _ffprobe_size(out, ffmpeg)
        return out_bytes / in_bytes, in_bytes, out_bytes, width, height
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def measure_variant(session, variant, referer: str, ffmpeg: str = "ffmpeg") -> Optional[VariantSize]:
    """Exact byte count for one variant, cached for the session."""
    cache = getattr(session, "size_cache", None)
    if cache is not None and variant.url in cache:
        return cache[variant.url]

    segs, duration = playlist(session, variant.url, referer)
    if not segs:
        return None
    lengths = segment_lengths(session, segs, referer)
    known = [n for n in lengths if n]
    ratio, width, height = remux_ratio(session, segs, referer, ffmpeg, expected=lengths)

    ts_bytes = sum(known)
    source = "segments+remux"
    if not known:
        source = "bandwidth"
        if variant.bandwidth and duration:
            ts_bytes = int(variant.bandwidth / 8 * duration)
        size: Optional[int] = ts_bytes or None
    else:
        if len(known) < len(segs):
            # Extrapolate from the segments that answered, so a CDN that refuses
            # a few HEADs still gives a usable number.
            ts_bytes = int(ts_bytes * len(segs) / len(known))
            source = "segments-partial"
        size = int(ts_bytes * ratio) if ratio else ts_bytes
        if not ratio:
            source = "segments-partial" if source == "segments-partial" else "segments"

    result = VariantSize(
        bytes=size,
        ts_bytes=ts_bytes,
        ratio=ratio,
        segments=len(segs),
        measured=len(known),
        source=source,
        duration=duration,
        width=width or variant.width,
        height=height or variant.height,
    )
    if cache is not None:
        cache[variant.url] = result
    return result


def measure_variants(session, resolved, ffmpeg: str = "ffmpeg") -> List[Dict[str, Any]]:
    """Every variant of a resolved stream, measured, de-duplicated by real height.

    A ladder can carry the same encode twice under two labels (the episode's
    "1080p" rung served 1280x720), so the highest bandwidth wins each height and
    the button shows the resolution that actually arrives.
    """
    out: List[Dict[str, Any]] = []
    best: Dict[int, Dict[str, Any]] = {}
    for variant in resolved.variants:
        measured = measure_variant(session, variant, resolved.server.referer, ffmpeg)
        if measured is None:
            continue
        row = {
            "height": measured.height or variant.height,
            "width": measured.width or variant.width,
            "bandwidth": variant.bandwidth,
            "bytes": measured.bytes,
            "size_source": measured.source,
            "segments": measured.segments,
            "duration_s": measured.duration,
            "url": variant.url,
        }
        height = row["height"] or 0
        if height in best:
            if (row["bandwidth"] or 0) <= (best[height]["bandwidth"] or 0):
                continue
        best[height] = row
    for height in sorted(best):
        out.append(best[height])
    return out
