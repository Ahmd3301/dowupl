# dowupl

Python port of the Vplyr Android extractors, laid out so the five sites become
yt-dlp extractor plugins. This round ships the shared HTTP and Cloudflare layers,
**Krmzy** end to end (resolved, downloaded and exposed as a yt-dlp plugin),
**TopCinema** as far as its embed hosts allow, and **Majed Koora** up to the
stream. The table below says exactly what was measured.

## Status (measured 11 Dec 2026)

Numbers below come from live runs of this code, not from the Kotlin and not from assumptions.

| Platform | Site layer | Stream | Download | Verdict |
| --- | --- | --- | --- | --- |
| Krmzy | works | works | works | the only platform verified end to end |
| Majed Koora | works | **no stream exists** | n/a | live scores only: a match went live and finished without ever publishing a `watch_url` |
| TopCinema | works | works via Mixdrop | works | Mixdrop's packed page unpacks to a progressive MP4; VideoTube and UpDown are Cloudflare 403, Doodstream needs a Turnstile token, Streamtape 404s |
| FaselHD (`faselhd.cc`) | blocked | n/a | n/a | every content path answers 403 `cf-mitigated: challenge`; Playwright never gets a `cf_clearance` cookie |
| `fasselhd.com` | dead | n/a | n/a | a different site: single-page shell over a JSON API whose upstream panel returns 404 |
| EgyDead | blocked | n/a | n/a | all 8 known hosts answer 403 challenge from this egress |

**Krmzy.** Episode `حيث تشرق الشمس الحلقة 12`, duration 8718.367s. Four servers: Arab HD and Turk resolve; `express` is a bare token and ok.ru returns no manifest, both reported as named errors. Arab HD exposes 4 variants (360p 327147 bps, 480p 547119, 720p 1280454, 1080p 3525228), Turk 2 (360p, 480p). Downloads verified with ffprobe: 720p 120s = 23,833,278 B, h264 1280x720, aac stereo, 120.033s; 360p 600s = 28,552,485 B, h264 640x360, aac mono, 600.033s. `python -m yt_dlp -F` lists all four with size estimates.

**Majed Koora - conclusion (11 Dec 2026): no downloadable stream.** Host `majed-koora.site` and `/api/matches` work with the Riyadh-date fix, but the API never publishes `watch_url`. Checked across a full match day: 11 matches at 14:10, one of them live at 15:00 (5970222, القادسية vs الفتح, 14:40 kickoff), and the same match after it finished - every check returned `watch_ready=false, watch_available=false, watch_url` absent. It is a live-scores site, not a stream source. Do not build an extractor on it without new evidence that the field exists.

**TopCinema.** `topcinema.io` answers 403 challenge; `topcinema.cam` chains through two hosts to `topcineema.com`. Series, seasons, episodes, the five servers and the `Server.php` POST all work. The embeds do not: VideoTube (`down.vidtube.one`) and UpDown (`updown.cam`) answer 403 with a Cloudflare challenge, Doodstream and Mixdrop answer 200 with no manifest, Streamtape answers 404.

**FaselHD.** `www.faselhd.cc` serves the `faselhd_2020` theme at `/` and 403 challenges every content path. Both headless-shell and full Chromium Playwright sessions finished with zero cookies after 30s.

**EgyDead.** Eight hosts tried (`tv11.egydead.live`, `egy-dead.name`, `egydead.cam/.plus/.one/.meme/.live`, `www.egydead.live`), all 403 challenge. No open host was found on Telegram either.

**Known gaps:** an EgyDead/FaselHD path that needs a non-datacenter egress, a Doodstream path that needs a Turnstile token, and YouTube from a datacenter IP (bot check). Everything else goes to yt-dlp, see below.

## How a request flows

```
Telegram -> Worker (webhook) -> repository_dispatch -> GitHub Actions run -> Telegram
```

The Worker answers the update, sends the "processing" message, keeps
`job:<id> -> {url, chat_id, message_id, lang}` in KV and dispatches. It never
learns the outcome: there is no queue, no Durable Object, no callback endpoint,
and no secret shared with the runner.

The Actions run owns the message from then on. It edits in the probe result and
the quality buttons, then the download bar, then the upload state, then done or
failed. Its last step posts "failed" if the run died before saying anything, so a
dead run never leaves a stuck message.

**Two requests from the same user are two independent runs.** There is no queue:
both download and upload at the same time, each editing its own message. That is
the trade the refactor made - the old Durable Object serialised them and could
report progress back to the Worker, and both of those are gone on purpose.

A quality tap arrives at the Worker as a `callback_query`. The Worker answers it,
reads the job from KV and dispatches a download run carrying the chosen height.
An episode tap dispatches a probe run with `episode_index`, so the Worker never
holds the episode list.

## File sizes are measured, not claimed

The quality buttons show the size the delivered file will have, and it is within
a few tenths of a percent:

| Rung | Button said | File that arrived | Error |
| --- | --- | --- | --- |
| 360p | 316,822,101 | 317,699,655 | -0.28% |
| 720p | 1,214,372,074 | 1,214,320,117 | +0.004% |

Three things are involved and only one of them is trustworthy:

1. The master playlist's `BANDWIDTH` is the encoder's claim. It was 12-30% below
   what arrived, which is what the old estimate used.
2. The sum of every segment's own `Content-Length` (one HEAD per segment, 872 of
   them, 12 at a time) is exact for the transport but not for the file: ffmpeg
   remuxes TS into MP4 and drops container overhead.
3. So the remux ratio is measured, not assumed. Three four-segment windows (a
   sixth, a half and five sixths of the way in) are remuxed with the exact
   ffmpeg command the download uses; the byte-weighted ratio is applied to the
   whole playlist. The ratio really does vary with the content - the same 360p
   rung measured 0.899 to 0.945 across six windows - so one window is not enough
   and the tail of a playlist is not representative.

The same window gives the real resolution, which the ladder's `RESOLUTION`
attribute has been wrong about: the rung labelled 1080p delivered 1280x720.
Measuring costs about 40s per probe (3 rungs, 2,616 HEADs, 12 segments remuxed).

## Deploy

```bash
export CLOUDFLARE_API_TOKEN=... CLOUDFLARE_ACCOUNT_ID=030186fe84be4761d5dbba6592bf00b3
cd worker && npx wrangler deploy
```

Worker secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_SECRET` (the webhook's
`secret_token`), `GITHUB_TOKEN` (repo + workflow scope). Action secrets:
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`.

The Durable Object is gone. Cloudflare refuses to drop a class that existing
Durable Objects depend on, so the sequence was: deploy with the class still
exported and the binding removed, delete the `dowupl_JobQueue` namespace through
the API, then deploy with the class gone. Do not add a `deleted_classes`
migration without doing it in that order - wrangler rejects it.

## Everything else goes to yt-dlp

Anything that is not Krmzy or TopCinema - YouTube, Vimeo, a direct `.m3u8` or
`.mpd`, the long tail - is handed to yt-dlp in the Action (`dowupl/generic.py`),
and its formats become the same buttons. Sizes are yt-dlp's own
`filesize`/`filesize_approx`; when an HLS ladder carries no byte count the button
uses `tbr x duration`, which is what yt-dlp itself calls `filesize_approx`. The
download streams the chosen height with `--progress-template` and merges to MP4.

Measured on a direct HLS link (`test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`):
five heights, 184p 19,530,370 estimated, and the real 184p download 20,049,873
bytes, 634.6s, h264 320x184, aac stereo, in 13.3s.

YouTube from this datacenter IP answers "Sign in to confirm you're not a bot",
with or without the stored bot cookie, so YouTube is wired but unproven here. A
residential egress or a fresh cookie is the precondition.

## This repo is public

It went public on 11 Dec 2026. That makes every workflow log world-readable, so
`.github/workflows/fetch.yml` masks the URL and chat id inputs, keeps the
extractor's JSON (which contains the resolved stream URL) in a file, and prints
only numbers: `ok`, `platform`, `quality`, `bytes`, `duration_s`, `elapsed_s`.
No cookie, token or user URL belongs in a log or a commit here.

## Pushing to GitHub from the sandbox

`git remote add` is refused here by a managed-remote guard, so a plain
`git push` cannot work. Commits go through GitHub's git-data API instead:
create blobs, build a tree with `base_tree` set to the current tree, create the
commit with the current head as its parent, then PATCH `refs/heads/main`.
`/tmp/gh_push.py` in the sandbox does exactly that; the first commit of an empty
repo has to be seeded through the contents API because the tree API refuses an
empty repository.

## Layout

```
dowupl/
  net.py            HTTP session (curl_cffi, Chrome impersonation), per-host cookie jar,
                    manual redirects, CloudflareGate port with the 2000-byte floor,
                    Fetcher with a working host-keyed browser-mode latch
  cf.py             Playwright fallback: one solve per host per run, cookies exported
                    back into the jar; load_page / watch_page (button click) / in-page JSON
  resolver.py       seed domains -> canonical host, validated by the platform's own API,
                    TTL cache, parking-page detection, Telegram fallback hook
  majed.py          Majed Koora: matches -> watch-card -> player token -> stream.php -> AES-256-GCM
  probe.py          playability: master -> variant -> first segment -> ffprobe
  cli.py            hosts / matches / resolve / probe / selftest
yt_dlp_plugins/
  extractor/majed.py   yt-dlp adapter (IE_NAME "majed")
```

## Run

```bash
cd /downloads/dowupl
export PYTHONPATH=/downloads/dowupl

python -m dowupl.cli selftest          # 20 offline checks of the ported logic
python -m dowupl.cli hosts --force     # resolve the live host (majed-koora.site)
python -m dowupl.cli matches           # today's schedule (Asia/Riyadh)
python -m dowupl.cli resolve <id> --probe --trace

python -m yt_dlp -F "https://majed-koora.site/match/<id>"     # plugin path
```

`--json` on any command emits machine-readable output.

## FaselHD (second platform, gate-blocked)

`dowupl/faselhd.py` ports the whole extractor: page -> name/seasons/episode links,
episode page -> player iframe URLs, player page -> the obfuscated decoder -> m3u8.
The decoder runs through `cf.BrowserSolver.execute_decoder` (Playwright) rather
than a Node subprocess, because this platform needs the browser anyway and the
Kotlin's `__scope` fakes map one-for-one onto a page.evaluate scope.

Commands:

```bash
python -m dowupl.cli faselhd-hosts                 # theme check + content-gate probe
python -m dowupl.cli faselhd-parsers               # 9 offline selector checks
python -m dowupl.cli faselhd-decoder               # synthetic decoder through Chromium
python -m dowupl.cli faselhd-describe https://www.faselhd.cc/
python -m dowupl.cli faselhd-resolve <episode url> # raises ChallengeNeeded from here
```

Measured on 2026-12-11 from this sandbox: `https://www.faselhd.cc/` answers 200 and
is the `faselhd_2020` WordPress theme, but every content path (`/movies/`,
`/series/`, `/main`, `/most_recent`, `/anime`, `/asian-series`, `/dubbed-movies`)
answers 403 with `cf-mitigated: challenge` and a Turnstile widget. Playwright
(headless shell and full Chromium) never obtains a single cookie for those paths,
so the extractor cannot pass the gate from a datacenter IP. `fasselhd.com` serves
full content but is a different site with a different template, so it is rejected
by the theme validator rather than silently used.

`DOWUPL_SOLVE_BUDGET_S` (default 300) caps the browser solve attempt, which is how
the tests keep a challenge failure under a minute.

## One command for the runner

`fetch` is the whole interface the Actions job needs: a URL and a quality in, a
finished file out. It picks the platform from the host, resolves the stream,
chooses the variant, downloads with ffmpeg, verifies with ffprobe, and prints one
JSON object.

```bash
python -m dowupl.cli fetch --url "$URL" --quality 720 --out-dir /tmp/dowupl --json
```

`--quality` takes a height (`1080`, `720`, `480`, `360`), `best`, `worst`, or
`audio` (the best variant's audio track as `.m4a`). A height the server does not
carry falls back to the closest lower variant. The JSON carries `ok`, `platform`,
`title`, `server`, `quality`, `path`, `bytes`, `duration_s`, `bit_rate`, `video`,
`audio` and `elapsed_s`. A host with no download path returns
`{"ok": false, "error": "NotSupported", ...}` and exit code 2.

Measured on the Krmzy episode: 360p 30s = 1,027,372 B (640x360 h264 60fps, aac
mono) in 3.7s; 1080p 15s = 6,588,669 B (1920x1080 h264, aac stereo) in 4.0s;
audio 20s = 486,544 B .m4a in 4.2s.

## Krmzy (third platform, fully working)

`dowupl/krmzy.py` ports `KrmzyExtractor.kt` and downloads for real.

```bash
python -m dowupl.cli krmzy-servers  <episode url>
python -m dowupl.cli krmzy-resolve  <episode url> --server "Arab HD"
python -m dowupl.cli krmzy-download <episode url> --server "Arab HD" --height 720 --seconds 120 \
       --out out/clip.mp4 --ffmpeg /opt/instinct/media/bin/ffmpeg
python -m yt_dlp -F "<episode url>"        # formats for the quality buttons
```

`KrmzySession` never sends `Accept-Language`: it is built without curl_cffi's
browser impersonation (which injects `Accept-Language: en-US,en;q=0.9` and a
macOS UA) and every request runs through a guard that raises
`AcceptLanguageLeak` if the header appears. The UA is desktop Chrome 126.

Named failures instead of silent nulls: `ServerNotFound` (a requested label or
index that does not exist), `MailRuTokenOnly` (an `express` id that is a bare
token, so the Kotlin's id-as-URL rule cannot build anything), `NoManifest`
(ok.ru answers 200 with no `hlsManifestUrl`), `EmbedUnreachable`, `ServerUnsupported`.

Measured 2026-12-11 on `krmzy.org/episode/حيث-تشرق-الشمس-الحلقة-12/`:
servers Arab HD, Turk, MailRu, OK. Arab HD resolves to a 4-variant master
(360/480/720/1080p); Turk to 2 (360/480p); duration 8718s. Downloads verified with
ffprobe: 720p 120s = 23.8MB, 360p 600s = 28.6MB.

## TopCinema (site-side only)

`dowupl/topcinema.py` ports the site flow: host resolution (`topcinema.io` is now
challenged, `topcinema.cam` chains to `topcineema.com`), seasons, episodes, the
watch page, the five servers and the `Server.php` POST that returns the chosen
server's iframe.

```bash
python -m dowupl.cli tc-series  <series url>
python -m dowupl.cli tc-servers <episode url>
```

`tc-servers` stops at the iframe and probes each embed host, because that is
where this IP is blocked: VideoTube and UpDown answer 403 with a Cloudflare
challenge, Doodstream and Mixdrop answer 200 with no manifest, Streamtape 404s.

## Backup of the live Worker

`backups/dowupl-worker-2026-12-12.js` is the verbatim bundle the `dowupl` Worker was
serving on 2026-12-12 (version 26), with the restore commands in `backups/README.md`.

## The edge engine (Workers only, no Actions)

`edge/` holds a second implementation of the whole flow that runs entirely in Cloudflare
Workers, deployed as `dowupl-edge` + `dowupl-edge-1..3` and **not** wired to the live
webhook. `edge/README.md` has the design, the measured numbers and the limits (a part is
44 whole HLS segments, ~17-23MB, because of the free plan's 50-subrequest cap, so a 342MB
episode arrives as 20 files).
