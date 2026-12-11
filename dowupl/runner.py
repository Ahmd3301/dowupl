"""Download, split and upload for the Action.

No Telegram message logic lives here: action.py owns the conversation and passes
a callback in. Nothing here prints a token, a stream URL or a file path - the
repo is public and every log line is world-readable - so text that could carry
one goes through :func:`_scrub`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

from .krmzy import UA

UPLOAD_CAP = 2000 * 1024 * 1024  # 2 GB, Telegram's per-file cap on a local server


def _scrub(text: str) -> str:
    """Strip anything URL-shaped out of a line before it reaches a public log."""
    return re.sub(r"https?://\S+", "[url]", text or "")


# ---------------------------------------------------------------- download
def download(
    variant_url: str,
    referer: str,
    out_path: str,
    ffmpeg: str = "ffmpeg",
    on_progress: Optional[Callable[[float, int, Optional[int], Optional[int]], None]] = None,
    duration: Optional[float] = None,
    interval_s: int = 5,
    user_agent: str = UA,
    adts: bool = True,
) -> Dict[str, Any]:
    """Remux one HLS variant to a local file, reporting progress as it goes."""
    headers = f"User-Agent: {user_agent}\r\nReferer: {referer}\r\n"
    cmd = [
        ffmpeg, "-y", "-loglevel", "error", "-nostats",
        "-headers", headers, "-i", variant_url,
        "-c", "copy",
    ]
    if adts:
        # TS carries ADTS audio; a progressive MP4 must not be run through it.
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd += ["-movflags", "+faststart", "-progress", "pipe:1", out_path]
    started = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    last_post = 0.0
    total_size = 0
    prev_size = 0
    prev_t = started
    speed_bps = None
    while True:
        line = proc.stdout.readline()
        if not line:
            break
        line = line.strip()
        if line.startswith("total_size="):
            try:
                total_size = int(line.split("=", 1)[1])
            except ValueError:
                pass
        elif line.startswith("out_time_us=") and duration and on_progress:
            try:
                done = int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                continue
            pct = min(100.0, done / duration * 100.0)
            now = time.time()
            if now - last_post >= interval_s:
                last_post = now
                dt = max(1e-6, now - prev_t)
                if total_size and prev_size:
                    speed_bps = int((total_size - prev_size) / dt)
                prev_size, prev_t = total_size or prev_size, now
                eta = int((duration - done) / max(1e-9, (done / max(1e-9, now - started)))) if done else None
                on_progress(pct, total_size, speed_bps, eta)
    proc.wait(timeout=120)
    elapsed = round(time.time() - started, 1)
    err = (proc.stderr.read() or "").strip().splitlines()[-4:] if proc.stderr else []
    if proc.returncode != 0:
        print("ffmpeg: " + _scrub(" | ".join(err)), file=__import__("sys").stderr)

    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    probe = _ffprobe(out_path, ffmpeg)
    return {
        "ok": proc.returncode == 0 and size > 0,
        "path": out_path,
        "bytes": size,
        "elapsed_s": elapsed,
        "ffprobe": probe,
        "stderr_tail": [_scrub(e) for e in err],
    }


def _ffprobe(path: str, ffmpeg: str) -> Dict[str, Any]:
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
    if not os.path.exists(ffprobe):
        ffprobe = "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=120,
        ).stdout
        data = json.loads(out or "{}")
    except Exception:
        return {}
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "duration_s": float(fmt.get("duration") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
        "video": {"codec": video.get("codec_name"), "width": video.get("width"), "height": video.get("height")},
        "audio": {"codec": audio.get("codec_name"), "channels": audio.get("channels")},
    }


# ---------------------------------------------------------------- split
def make_thumb(path: str, duration: float, out_dir: str, ffmpeg: str) -> Optional[str]:
    """A frame at ~10% of the duration, 320px wide, JPEG under 200KB."""
    at = max(1.0, (duration or 0) * 0.10)
    out = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + "-thumb.jpg")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{at:.1f}", "-i", path,
           "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "6", out]
    subprocess.run(cmd, check=False, capture_output=True, text=True)
    if os.path.exists(out) and 0 < os.path.getsize(out) <= 200 * 1024:
        return out
    return None


def _cap() -> int:
    """Telegram's 2GB wall, or a smaller cap for exercising the split path."""
    raw = os.environ.get("SPLIT_CAP_MB")
    if raw:
        try:
            return int(float(raw) * 1024 * 1024)
        except ValueError:
            pass
    return UPLOAD_CAP


def plan_parts(size: int, duration: float) -> List[Dict[str, float]]:
    """Split by time, not bytes: each part must be independently playable."""
    cap = _cap()
    if size <= cap or not duration:
        return [{"index": 1, "start": 0.0, "length": duration or 0.0}]
    count = int(size // cap) + 1
    while count * cap < size:
        count += 1
    seg = duration / count
    return [{"index": i + 1, "start": round(i * seg, 3), "length": round(seg, 3)} for i in range(count)]


def split_file(path: str, parts: List[Dict[str, float]], out_dir: str, ffmpeg: str) -> List[str]:
    if len(parts) == 1:
        return [path]
    made: List[str] = []
    stem = os.path.splitext(os.path.basename(path))[0]
    for part in parts:
        out = os.path.join(out_dir, f"{stem}-part{part['index']:02d}.mp4")
        cmd = [
            ffmpeg, "-y", "-loglevel", "error", "-nostats",
            "-ss", str(part["start"]), "-i", path, "-t", str(part["length"]),
            "-c", "copy", "-movflags", "+faststart", out,
        ]
        subprocess.run(cmd, check=False, capture_output=True, text=True)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            made.append(out)
            probe = _ffprobe(out, ffmpeg)
            print(
                "part {}: {} bytes, {:.1f}s, {} {}x{}".format(
                    part["index"],
                    os.path.getsize(out),
                    probe.get("duration_s") or 0,
                    (probe.get("video") or {}).get("codec"),
                    (probe.get("video") or {}).get("width"),
                    (probe.get("video") or {}).get("height"),
                )
            )
    return made


# ---------------------------------------------------------------- upload
def upload(
    parts: List[str],
    chat_id: str,
    title: str,
    token: str,
    notify: Optional[Callable[[int, int, int], None]] = None,
    base_url: str = "http://127.0.0.1:8081",
    meta: Optional[Dict[str, Any]] = None,
    thumbs: Optional[List[Optional[str]]] = None,
    audio_only: bool = False,
) -> List[Dict[str, Any]]:
    """Stream each part as multipart to the local Bot API server.

    Video goes out as sendVideo with duration, size and a thumbnail so Telegram
    shows the real length and streams it inline. The local server gives no upload
    progress, so the message says "uploading" with the size and the part number
    instead of a bar that would sit at 0%.
    """
    import http.client
    import uuid

    meta = meta or {}
    results: List[Dict[str, Any]] = []
    total = len(parts)
    parsed = urllib.parse.urlparse(base_url)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 8081

    for i, path in enumerate(parts, start=1):
        caption = title if total == 1 else f"{title} — جزء {i} من {total}"
        boundary = "----dowupl" + uuid.uuid4().hex
        size = os.path.getsize(path)
        method = "sendAudio" if audio_only else "sendVideo"
        field = "audio" if audio_only else "video"

        fields = [("chat_id", str(chat_id)), ("caption", caption)]
        if audio_only:
            fields.append(("performer", "DowUpl"))
            if meta.get("duration"):
                fields.append(("duration", str(int(meta["duration"]))))
        else:
            fields.append(("supports_streaming", "true"))
            for key in ("duration", "width", "height"):
                if meta.get(key):
                    fields.append((key, str(int(meta[key]))))

        head = b""
        for name, value in fields:
            head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode()
        head += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="part.mp4"\r\n'
            f"Content-Type: {'audio/mp4' if audio_only else 'video/mp4'}\r\n\r\n"
        ).encode()

        thumb_path = (thumbs or [None] * total)[i - 1] if thumbs else None
        mid = b""
        if thumb_path and os.path.exists(thumb_path):
            mid = (
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="thumb"; filename="thumb.jpg"\r\n'
                f"Content-Type: image/jpeg\r\n\r\n"
            ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()

        segments: List[Any] = [(head, None), (path, os.path.getsize(path))]
        if mid:
            segments.append((mid, None))
            segments.append((thumb_path, os.path.getsize(thumb_path)))
        segments.append((tail, None))
        total_len = sum(len(s) if isinstance(s, bytes) else n for s, n in segments)

        class Body:
            def __init__(self) -> None:
                self.seg = 0
                self.f = None

            def read(self, n: int = 262144) -> bytes:
                while self.seg < len(segments):
                    src, _size = segments[self.seg]
                    if isinstance(src, bytes):
                        self.seg += 1
                        return src
                    if self.f is None:
                        self.f = open(src, "rb")
                    chunk = self.f.read(n)
                    if chunk:
                        return chunk
                    self.f.close()
                    self.f = None
                    self.seg += 1
                return b""

            def close(self) -> None:
                if self.f:
                    self.f.close()

        if notify:
            notify(i, total, size)

        body = Body()
        conn = http.client.HTTPConnection(host, port, timeout=1800)
        status = 0
        raw = ""
        try:
            conn.putrequest("POST", f"/bot{token}/{method}")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(total_len))
            conn.putheader("User-Agent", "dowupl-runner/1.0")
            conn.endheaders()
            while True:
                chunk = body.read()
                if not chunk:
                    break
                conn.send(chunk)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
        except Exception as exc:  # noqa: BLE001
            results.append({"part": i, "ok": False, "error": f"{type(exc).__name__}: {exc}", "bytes": size})
            break
        finally:
            try:
                body.close()
                conn.close()
            except Exception:
                pass

        try:
            res = json.loads(raw or "{}")
        except Exception:
            res = {}
        media = (res.get("result") or {}).get("video") or (res.get("result") or {}).get("audio") or {}
        results.append(
            {
                "part": i,
                "ok": bool(res.get("ok")),
                "http_status": status,
                "tg_duration": media.get("duration"),
                "tg_width": media.get("width"),
                "tg_height": media.get("height"),
                "tg_thumb": bool(media.get("thumbnail") or media.get("thumb")),
                "tg_file_size": media.get("file_size"),
                "message_id": (res.get("result") or {}).get("message_id"),
                "error": res.get("description"),
                "bytes": size,
            }
        )
        if not res.get("ok"):
            break  # report honestly instead of retrying silently
    return results
