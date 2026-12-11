"""The Action body: after the first "processing" message this owns Telegram.

One run is one job. The Worker dispatched it and forgot it, so every edit from
here goes straight to api.telegram.org with the bot token the run already has;
nothing is reported back to the Worker.

Two entry points, chosen by the payload:

* ``dowupl_job``      - a link, or a tap on an episode: resolve it, then edit the
                        message into the quality buttons (or into the episode
                        menu when the link is a series page).
* ``dowupl_download`` - a tap on a quality: download, split over 2GB, upload
                        through the local tdlight server, then say done or failed.

A run that dies must not leave a stuck message, so every path that ends writes a
terminal marker and the workflow's last step posts "failed" when the marker is
missing.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from .fetch import FetchError, NotSupported, pick_variant, platform_for, probe
from .krmzy import Krmzy, KrmzyError, KrmzySession
from .runner import _scrub, download, make_thumb, plan_parts, split_file, upload
from .strings import t

TERMINAL_FILE = os.environ.get("DOWUPL_TERMINAL_FILE", "/tmp/dowupl/terminal")


# ---------------------------------------------------------------- formatting
def fmt_bytes(n: Optional[int]) -> str:
    if not n:
        return ""
    if n >= 1073741824:
        return "%.2fGB" % (n / 1073741824)
    if n >= 1048576:
        return "%dMB" % round(n / 1048576)
    if n >= 1024:
        return "%dKB" % round(n / 1024)
    return "%dB" % n


def fmt_speed(bps: Optional[int]) -> str:
    if not bps:
        return ""
    if bps >= 1048576:
        return "%.1fMB/s" % (bps / 1048576)
    if bps >= 1024:
        return "%dKB/s" % round(bps / 1024)
    return "%dB/s" % bps


def fmt_eta(seconds: Optional[int]) -> str:
    if seconds is None:
        return ""
    minutes, sec = int(seconds) // 60, max(0, int(seconds) % 60)
    return "%02d:%02d" % (minutes, sec)


def fmt_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return ""
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, sec = divmod(rest, 60)
    if hours:
        return "%dh%02dm" % (hours, minutes)
    return "%dm%02ds" % (minutes, sec)


def bar(pct: float) -> str:
    filled = max(0, min(10, round((pct / 100.0) * 10)))
    return "\u2593" * filled + "\u2591" * (10 - filled)


# ---------------------------------------------------------------- telegram
class Bot:
    """Edits one message. Never raises: a failed edit must not kill a job."""

    def __init__(self, token: str, chat_id: str, message_id: Optional[int], lang: str) -> None:
        self.token = token
        self.chat_id = chat_id
        self.message_id = message_id
        self.lang = lang
        self.last_text: Optional[str] = None
        self.last_pct = -1

    def _call(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "content-type": "application/json",
                # Cloudflare in front of the Bot API blocks the default
                # Python-urllib agent (error 1010).
                "user-agent": "dowupl-action/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            if "message is not modified" in body:
                return {"ok": True, "not_modified": True}
            print(f"telegram {method} failed: HTTP {exc.code} {_scrub(body)}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"telegram {method} failed: {type(exc).__name__}", file=sys.stderr)
        return {"ok": False}

    def edit(self, text: str, keyboard: Optional[List[List[Dict[str, str]]]] = None) -> bool:
        """Replace the message text and its buttons (an empty list clears them)."""
        if not self.message_id:
            return False
        if text == self.last_text:
            return True
        payload: Dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "text": text,
            "reply_markup": {"inline_keyboard": keyboard or []},
        }
        res = self._call("editMessageText", payload)
        if res.get("ok"):
            self.last_text = text
        return bool(res.get("ok"))

    def progress(self, head: str, pct: float, size: Optional[int], speed: Optional[int], eta: Optional[int]) -> None:
        whole = int(pct)
        if whole == self.last_pct:
            return
        self.last_pct = whole
        bits = " · ".join(b for b in (fmt_bytes(size), fmt_speed(speed), (fmt_eta(eta) + " left") if eta else "") if b)
        text = f"{head}\n{bar(pct)} {whole}%" + (f"\n{bits}" if bits else "")
        self.edit(text)


# ---------------------------------------------------------------- job
@dataclass
class Job:
    id: str
    url: str
    chat_id: str
    message_id: Optional[int]
    lang: str
    quality: Optional[str]
    episode: Optional[int]
    token: str
    out_dir: str
    ffmpeg: str
    td: str


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def job_from_env(args: Any) -> Job:
    job_id = _env("JOB_ID")
    url = _env("URL")
    chat_id = _env("CHAT_ID")
    token = _env("TELEGRAM_BOT_TOKEN")
    if not (job_id and url and chat_id and token):
        raise SystemExit("action-job needs JOB_ID, URL, CHAT_ID and TELEGRAM_BOT_TOKEN")
    raw_message = _env("MESSAGE_ID")
    raw_episode = _env("EPISODE")
    return Job(
        id=job_id,
        url=url,
        chat_id=chat_id,
        message_id=int(raw_message) if raw_message.isdigit() else None,
        lang=_env("LANG", "ar") or "ar",
        quality=_env("QUALITY") or None,
        episode=int(raw_episode) if raw_episode.lstrip("-").isdigit() else None,
        token=token,
        out_dir=getattr(args, "out_dir", "/tmp/dowupl"),
        ffmpeg=getattr(args, "ffmpeg", "ffmpeg"),
        td=getattr(args, "td", "http://127.0.0.1:8081"),
    )


def is_series(url: str) -> bool:
    try:
        return "/series/" in (urlparse(url).path or "")
    except ValueError:
        return False


def _mark_terminal() -> None:
    try:
        os.makedirs(os.path.dirname(TERMINAL_FILE) or ".", exist_ok=True)
        with open(TERMINAL_FILE, "w") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        pass


def _series_slug(series_url: str) -> str:
    """The last path segment of a series URL, unquoted: the series' own name."""
    try:
        path = urlparse(series_url).path.rstrip("/")
        return unquote(path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


def _own_episodes(ext: Any, series_url: str) -> List[str]:
    """Only the episodes that belong to this series.

    A series page also links episodes of other series (sidebars, "latest"), and
    those used to be in the list. Every candidate has to carry this series' slug
    in its own URL, which is how the site builds an episode link.
    """
    from .krmzy import episode_number

    slug = _series_slug(series_url)
    urls = ext.episodes(series_url)
    own = [u for u in urls if slug and slug in unquote(u)]
    if not own:
        raise KrmzyError("no episode of this series on its page")
    return sorted(own, key=episode_number)


def _episode_rows(job: Job, urls: List[str]) -> List[List[Dict[str, str]]]:
    from .krmzy import episode_number

    buttons: List[Dict[str, str]] = []
    for i, u in enumerate(urls):
        number = episode_number(u)
        if not number:
            continue
        buttons.append({"text": f"الحلقة {number}", "callback_data": f"e:{job.id}:{number}"})
    return [buttons[i:i + 4] for i in range(0, len(buttons), 4)]


def _episode_by_number(ext: Any, series_url: str, number: int) -> str:
    """The exact episode the user pressed, or a named refusal."""
    from .krmzy import episode_number

    for url in _own_episodes(ext, series_url):
        if episode_number(url) == number:
            return url
    raise KrmzyError(f"episode {number} is not on this series page any more")


# ---------------------------------------------------------------- probe
def _probe(job: Job, bot: Bot) -> int:
    platform = platform_for(job.url)
    if platform not in ("krmzy", "topcinema", "generic"):
        raise NotSupported(f"{platform}: no probe path is wired up yet")

    target = job.url
    if platform == "krmzy" and is_series(job.url):
        session = KrmzySession()
        try:
            ext = Krmzy(session)
            urls = _own_episodes(ext, job.url)
            if job.episode is None:
                title = ext.series_name(job.url) or ""
                bot.edit(f"{title}\n\n{t(job.lang, 'choose_episode')}", _episode_rows(job, urls))
                print(json.dumps({"probe_ok": True, "menu": "episodes", "episodes": len(urls)}))
                _mark_terminal()
                return 0
            target = _episode_by_number(ext, job.url, job.episode)
        finally:
            session.close()

    data = probe(target, job.ffmpeg)
    formats = data.get("formats") or []
    if not formats:
        raise FetchError("no variant could be measured")

    head = "  ·  ".join(
        part for part in (data.get("title"), fmt_duration(data.get("duration_s"))) if part
    )
    suffix = "" if job.episode is None else f":{job.episode}"
    row = []
    for f in formats:
        height = f.get("height") or 0
        size = fmt_bytes(f.get("size"))
        text = f"{height}p" if height else (f.get("ext") or "file")
        if size:
            text += f" · {size}"
        row.append({"text": text, "callback_data": f"q:{job.id}:{height}{suffix}"})
    if not row:
        raise FetchError("the probe listed no format")
    bot.edit(f"{head}\n\n{t(job.lang, 'choose_quality')}", [row])
    print(json.dumps({
        "probe_ok": True,
        "formats": len(row),
        "sizes": [f["size"] for f in formats],
        "sources": [f["size_source"] for f in formats],
        "duration_s": round(data.get("duration_s") or 0),
    }))
    _mark_terminal()
    return 0


# ---------------------------------------------------------------- download
def _resolve_krmzy(job: Job):
    """(media url, referer, duration, title, label, adts) for a Krmzy link."""
    session = KrmzySession()
    try:
        ext = Krmzy(session)
        target = job.url
        if is_series(job.url) and job.episode is not None:
            target = _episode_by_number(ext, job.url, job.episode)
        resolved = ext.resolve(target)
        chosen = pick_variant(resolved.variants, job.quality or "best")
        duration = resolved.duration
        if not duration:
            try:
                duration = ext.variant_duration(chosen.url, resolved.server.referer)
            except Exception:  # noqa: BLE001 - a missing duration only costs the bar
                duration = None
        try:
            title = ext.series_name(target)
        except Exception:  # noqa: BLE001
            title = "DowUpl"
        label = f"{chosen.height}p" if chosen.height else str(job.quality)
        return chosen.url, resolved.server.referer, duration, title, label, True
    finally:
        session.close()


def _resolve_topcinema(job: Job):
    """(media url, referer, duration, title, label, adts) for a TopCinema link."""
    from .fetch import _ffprobe_remote, topcinema_media

    found = topcinema_media(job.url)
    media = found["media"]
    if media is None:
        detail = "; ".join("%s: %s" % (a["server"], a["reason"]) for a in found["attempts"])
        raise FetchError(f"no embed served a file ({detail})")
    meta = _ffprobe_remote(media.url, media.referer, job.ffmpeg)
    height = meta.get("height")
    label = f"{height}p" if height else (job.quality or "mp4")
    # A progressive MP4, not TS: no ADTS bitstream filter.
    return media.url, media.referer, meta.get("duration_s"), found.get("title") or "DowUpl", label, False


def _finish(
    job: Job,
    bot: Bot,
    label: str,
    result: Dict[str, Any],
    duration: Optional[float],
    title: str,
    out_path: str,
) -> int:
    """Split if it is over the wall, upload through tdlight, say done."""
    if not result["ok"]:
        raise RuntimeError("the download produced no file")

    probe_meta = result.get("ffprobe") or {}
    total_bytes = result["bytes"]
    total_duration = probe_meta.get("duration_s") or duration or 0
    parts = plan_parts(total_bytes, total_duration)
    if len(parts) > 1:
        files = split_file(out_path, parts, job.out_dir, job.ffmpeg)
        if not files:
            raise RuntimeError("the split produced no parts")
    else:
        files = [out_path]

    meta = {
        "duration": total_duration,
        "width": (probe_meta.get("video") or {}).get("width"),
        "height": (probe_meta.get("video") or {}).get("height"),
    }
    thumbs = [make_thumb(f, total_duration, job.out_dir, job.ffmpeg) for f in files]

    def uploading(index: int, count: int, size: int) -> None:
        bits = " · ".join(b for b in (fmt_bytes(size), f"{index}/{count}" if count > 1 else "") if b)
        bot.edit(t(job.lang, "uploading") + (f"\n{bits}" if bits else ""))

    started = time.time()
    results = upload(
        files,
        job.chat_id,
        title,
        job.token,
        notify=uploading,
        base_url=job.td,
        meta=meta,
        thumbs=thumbs,
        audio_only=(job.quality or "").lower() == "audio",
    )
    upload_seconds = time.time() - started
    sent_bytes = sum(r["bytes"] for r in results if r.get("ok"))
    print(json.dumps({
        "upload_seconds": round(upload_seconds, 1),
        "upload_mb_s": round(sent_bytes / upload_seconds / 1048576, 2) if upload_seconds else None,
        "parts": len(results),
        "bytes": total_bytes,
        "download_seconds": result["elapsed_s"],
    }))
    failed = [r for r in results if not r.get("ok")]
    if failed:
        raise RuntimeError("upload failed: " + _scrub(str(failed[0].get("error")))[:160])

    bot.edit(t(job.lang, "done", quality=label, size=fmt_bytes(total_bytes)))
    _mark_terminal()
    return 0




def _download_generic(job: Job, bot: Bot) -> int:
    """Any other URL: yt-dlp picks the format and merges it, then the same tail."""
    from . import generic
    from .fetch import _height_from_quality

    info = generic.probe(job.url)
    height = _height_from_quality(job.quality or "best", info.get("formats") or [])
    label = f"{height}p" if height else (info.get("server") or "file")
    title = info.get("title") or "DowUpl"
    duration = info.get("duration_s")
    os.makedirs(job.out_dir, exist_ok=True)
    out_path = os.path.join(job.out_dir, f"{job.id}.mp4")
    head = t(job.lang, "downloading", quality=label)
    bot.edit(head)
    result = generic.download(
        job.url,
        height,
        out_path,
        ffmpeg=job.ffmpeg,
        on_progress=lambda pct, size, speed, eta: bot.progress(head, pct, size, speed, eta),
        duration=duration,
    )
    return _finish(job, bot, label, result, duration, title, out_path)


def _download(job: Job, bot: Bot) -> int:
    platform = platform_for(job.url)
    if platform == "krmzy":
        media_url, referer, duration, title, label, adts = _resolve_krmzy(job)
    elif platform == "topcinema":
        media_url, referer, duration, title, label, adts = _resolve_topcinema(job)
    elif platform == "generic":
        return _download_generic(job, bot)
    else:
        raise NotSupported(f"{platform}: no download path is wired up yet")

    os.makedirs(job.out_dir, exist_ok=True)
    out_path = os.path.join(job.out_dir, f"{job.id}.mp4")
    head = t(job.lang, "downloading", quality=label)
    bot.edit(head)
    result = download(
        media_url,
        referer,
        out_path,
        ffmpeg=job.ffmpeg,
        on_progress=lambda pct, size, speed, eta: bot.progress(head, pct, size, speed, eta),
        duration=duration,
        adts=adts,
    )

    return _finish(job, bot, label, result, duration, title, out_path)


# ---------------------------------------------------------------- entry
def run(args: Any) -> int:
    job = job_from_env(args)
    bot = Bot(job.token, job.chat_id, job.message_id, job.lang)
    print(json.dumps({
        "job": job.id,
        "kind": "download" if job.quality else "probe",
        "episode": job.episode,
    }))
    try:
        return _download(job, bot) if job.quality else _probe(job, bot)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the user
        print(f"job failed: {type(exc).__name__}: {_scrub(str(exc))}", file=sys.stderr)
        bot.edit(t(job.lang, "failed"))
        _mark_terminal()
        return 2


def fail_if_unfinished(args: Any) -> int:
    """The workflow's last word: a run that died still says something.

    Called from an ``if: always()`` step. If the job already posted a terminal
    state the marker file exists and this does nothing.
    """
    if os.path.exists(TERMINAL_FILE):
        print("terminal state already posted")
        return 0
    try:
        job = job_from_env(args)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 0
    Bot(job.token, job.chat_id, job.message_id, job.lang).edit(t(job.lang, "failed"))
    _mark_terminal()
    print("posted failed: the run ended without a terminal state")
    return 0
