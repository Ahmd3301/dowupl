"""Anything that is not one of the ported sites: hand it to yt-dlp.

The five ported extractors exist because those sites need hand-written parsers.
For everything else - YouTube, Vimeo, a direct .m3u8, a .mpd, the long tail -
yt-dlp already does the work, so this module is only the adapter: one probe that
maps yt-dlp's formats into the bot's buttons, and one download that streams the
chosen height with progress.

Sizes come from yt-dlp's own filesize/filesize_approx. For a video-only format
the best audio track's size is added, because the download merges it in.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from .runner import _ffprobe, _scrub


class GenericError(RuntimeError):
    """yt-dlp could not handle this URL, with its own reason named."""


def _run(args: List[str], timeout: int = 300) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-color", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _size_of(fmt: Dict[str, Any]) -> Optional[int]:
    return fmt.get("filesize") or fmt.get("filesize_approx") or None


def _probe_info(url: str) -> Dict[str, Any]:
    proc = _run(["--dump-single-json", "--no-playlist", "--skip-download", url])
    if proc.returncode != 0:
        tail = " | ".join(_scrub(line) for line in (proc.stderr or "").strip().splitlines()[-3:])
        raise GenericError("yt-dlp: " + (tail[:300] or f"exit {proc.returncode}"))
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise GenericError(f"yt-dlp printed no JSON ({exc})") from exc


def _video_formats(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Video formats that carry a height, best size first per height."""
    best: Dict[int, Dict[str, Any]] = {}
    for fmt in info.get("formats") or []:
        height = fmt.get("height")
        if not height or fmt.get("vcodec") in (None, "none"):
            continue
        size = _size_of(fmt) or 0
        current = best.get(height)
        # Prefer the mp4/progressive variant, then the bigger one.
        score = (1 if (fmt.get("ext") == "mp4") else 0, 1 if fmt.get("acodec") != "none" else 0, size)
        if current is None or score > current["_score"]:
            fmt = dict(fmt)
            fmt["_score"] = score
            best[height] = fmt
    return [best[h] for h in sorted(best)]


def _best_audio_size(info: Dict[str, Any]) -> int:
    sizes = [
        _size_of(f) or 0
        for f in info.get("formats") or []
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    return max(sizes) if sizes else 0


def probe(url: str) -> Dict[str, Any]:
    """The same shape the ported platforms return, from yt-dlp's format list."""
    info = _probe_info(url)
    audio_size = _best_audio_size(info)
    duration = info.get("duration")
    formats: List[Dict[str, Any]] = []
    for fmt in _video_formats(info):
        size = _size_of(fmt)
        source = "yt-dlp filesize" if fmt.get("filesize") else (
            "yt-dlp filesize_approx" if fmt.get("filesize_approx") else "unknown"
        )
        if not size and fmt.get("tbr") and duration:
            # An HLS ladder carries no byte count; tbr x duration is what yt-dlp
            # itself calls filesize_approx, so the button shows the same shape.
            size = int(fmt["tbr"] * 1000 / 8 * duration)
            source = "tbr x duration"
        if size and fmt.get("acodec") in (None, "none"):
            size += audio_size
        formats.append(
            {
                "height": fmt.get("height"),
                "width": fmt.get("width"),
                "ext": fmt.get("ext"),
                "format_id": fmt.get("format_id"),
                "tbr": round((fmt.get("tbr") or 0)) or None,
                "size": size,
                "size_source": source,
                "segments": None,
            }
        )
    if not formats:
        # A single direct file (an .mp4 or a bare .m3u8) may carry no height.
        formats = [{
            "height": None,
            "width": None,
            "ext": info.get("ext"),
            "format_id": None,
            "tbr": None,
            "size": info.get("filesize") or info.get("filesize_approx"),
            "size_source": "yt-dlp",
            "segments": None,
        }]
    return {
        "ok": True,
        "platform": "generic",
        "title": info.get("title"),
        "duration_s": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "server": info.get("extractor_key") or "yt-dlp",
        "formats": formats,
    }


def _selector(info: Dict[str, Any], height: Optional[int]) -> str:
    """A yt-dlp -f expression for the height the user pressed."""
    video = _video_formats(info)
    if height:
        exact = [f for f in video if f.get("height") == height]
        if exact:
            chosen = exact[0]
            if chosen.get("acodec") not in (None, "none"):
                return str(chosen["format_id"])
            audio = [
                f for f in info.get("formats") or []
                if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
            ]
            audio.sort(key=lambda f: _size_of(f) or 0, reverse=True)
            if audio:
                return f"{chosen['format_id']}+{audio[0]['format_id']}"
            return str(chosen["format_id"])
    if height:
        return f"bestvideo[height<={int(height)}]+bestaudio/best[height<={int(height)}]/best"
    return "bestvideo+bestaudio/best"


def download(
    url: str,
    height: Optional[int],
    out_path: str,
    ffmpeg: str = "ffmpeg",
    on_progress: Optional[Callable[[float, int, Optional[int], Optional[int]], None]] = None,
    duration: Optional[float] = None,
    interval_s: int = 5,
) -> Dict[str, Any]:
    """Fetch the chosen height and merge it into one MP4, reporting progress."""
    info = _probe_info(url)
    duration = duration or info.get("duration")
    selector = _selector(info, height)
    out_dir = os.path.dirname(out_path) or "."
    os.makedirs(out_dir, exist_ok=True)
    template = "download:%(progress.downloaded_bytes)s %(progress.total_bytes)s %(progress.speed)s %(progress.eta)s"
    cmd = [
        sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-color", "--newline",
        "--progress-template", template,
        "--ffmpeg-location", os.path.dirname(ffmpeg) or ".",
        "-f", selector, "--merge-output-format", "mp4",
        "-o", out_path, url,
    ]
    started = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    last_post = 0.0
    total = 0
    for line in proc.stdout:
        line = line.strip()
        if not line.startswith("download:"):
            continue
        parts = line.split(":", 1)[1].split()
        if len(parts) < 2:
            continue
        try:
            done = int(float(parts[0]))
            whole = int(float(parts[1]))
        except ValueError:
            continue
        if whole:
            total = whole
        now = time.time()
        if on_progress and whole and now - last_post >= interval_s:
            last_post = now
            speed = None
            try:
                speed = int(float(parts[2]))
            except (IndexError, ValueError):
                speed = None
            eta = None
            try:
                eta = int(float(parts[3]))
            except (IndexError, ValueError):
                eta = None
            on_progress(min(100.0, done / whole * 100.0), whole, speed, eta)
    proc.wait(timeout=120)
    elapsed = round(time.time() - started, 1)
    stderr = (proc.stderr.read() or "").strip().splitlines()[-4:]
    if proc.returncode != 0:
        print("yt-dlp: " + _scrub(" | ".join(stderr)), file=sys.stderr)

    produced = out_path if os.path.exists(out_path) else None
    if produced is None:
        stem = os.path.splitext(out_path)[0]
        for candidate in sorted(os.listdir(out_dir)):
            if candidate.startswith(os.path.basename(stem)) and not candidate.endswith(".part"):
                produced = os.path.join(out_dir, candidate)
                break
    size = os.path.getsize(produced) if produced else 0
    return {
        "ok": proc.returncode == 0 and size > 0,
        "path": produced or out_path,
        "bytes": size,
        "elapsed_s": elapsed,
        "ffprobe": _ffprobe(produced, ffmpeg) if produced else {},
        "stderr_tail": [_scrub(line) for line in stderr],
        "selector": selector,
    }
