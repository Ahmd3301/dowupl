# dowupl-edge: the whole bot inside Cloudflare Workers

The second engine, built alongside the live one and not wired to the live webhook.
`dowupl` (Worker + GitHub Actions + tdlight) keeps running exactly as it was; this is
`dowupl-edge`, deployed under its own name.

Four scripts, one source file (`edge.js`, generated from `edge.tpl.js` + `strings.json`):

| script | role | bindings |
| --- | --- | --- |
| `dowupl-edge` | front door: webhook, extraction, probe, the `Job` Durable Object | KV `DOWUPL_EDGE`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_SECRET`, `JOB` (DO), service bindings `R1..R3` |
| `dowupl-edge-1/2/3` | part runners: measure a part, stream it to the Bot API | KV, `TELEGRAM_BOT_TOKEN` |

`./deploy.sh all` creates the KV namespace, generates the webhook secret once into
`secret.txt`, and uploads all four with the Cloudflare API (`deploy.sh main` re-uploads
just the front door). The scripts are ES modules: the part must be uploaded as
`application/javascript+module`, and the DO migration tag goes in the metadata on the
first upload only.

## Flow

`/tg` (webhook, secret-checked) -> `processing` message -> the `Job` Durable Object
resolves the link and measures every rung -> the message is edited into quality buttons
(or into an episode menu for a series page) -> a `q:` tap starts the job -> the DO plans
parts and drives them through its own alarms -> each part is measured and streamed ->
`done`.

State lives in the Durable Object, not KV. The job needs ordered transitions plus a
clock: one episode is ~40 outbound calls, more than a single invocation's subrequest
budget, so the work has to be sequenced across invocations. KV has no timers and no
compare-and-set, so two taps on the same message could both start the same job.

## Parts, and why they are not 50MB

A part is a contiguous run of **whole HLS segments**, never a remux (Workers cannot run
ffmpeg). On Krmzy the segments are MPEG-TS (`Content-Type: video/MP2T`, first byte 0x47,
h264 + aac inside), so concatenation is a valid MPEG-TS stream with no init segment
needed; verified with ffprobe on a concatenated window (`format_name mpegts`, h264
640x360, aac).

The free plan allows **50 subrequests and 6 simultaneous connections per invocation**.
Each segment costs one fetch, so:

* measure invocation: 1 HEAD per segment (44)
* upload invocation: 1 GET per segment + 1 POST (45)

44 segments per part is the ceiling, which at ~390-520KB per segment is **17-23MB per
part**, not 50MB. Telegram's 50MB cap is never the binding constraint; the subrequest
cap is. `PART_SEG_MAX` and `PART_BYTES_MAX` at the top of `edge.js` set it. On Workers
Paid (1000 subrequests) the same code with `PART_SEG_MAX = 125` gives 49MB parts.

Consequence: a 342MB episode arrives as **20 files** instead of one. That is inherent to
the cloud Bot API (50MB per file) plus this plan, not a bug.

## Streaming, and the Content-Length that never reaches the wire

`multipartStream()` builds the multipart body as a `ReadableStream`: preamble, then each
segment's response body piped straight through (4 segments in flight, ordered), then the
closing boundary. Nothing is buffered; the isolate limit only binds if you buffer.

The exact part length is computed from the segments' own `Content-Length` headers (HEAD,
falling back to `Range: bytes=0-0` + `Content-Range`) and the multipart framing. **The
Workers runtime does not put that length on the wire**: a streaming request body is sent
`Transfer-Encoding: chunked` and the `content-length` header is dropped (confirmed by
echoing the request headers back from httpbin: `Transfer-Encoding: chunked`, no
`Content-Length`). The Bot API accepts the chunked upload, and the measured length is
still what the multipart math and the byte accounting use.

## Numbers from real runs (2026-12-12)

Episode `krmzy.org/episode/...الحلقة-12/`, server Arab HD, 872 segments, 8718s:

* probe: 3 rungs in **8.4s**, sizes **342,043,356 / 537,309,348 / 1,235,749,568** bytes.
  These are raw TS bytes; the Actions path quotes the remuxed MP4 (316,822,101 for the
  same 360p rung) because ffmpeg drops TS overhead. Delivering concatenated TS means
  delivering the bigger number.
* part 0 of 20: 44 segments, **22,880,352 bytes** - identical to an independent HEAD sum.
  measure 1.4s, whole part **36s** wall, i.e. ~0.66 MB/s end to end.
* source throughput through a Worker, same 44 segments: 3.12 MB/s sequential, **9.26 MB/s**
  at 4 in flight, 15.96 MB/s at 6. So the source is not the bottleneck; Telegram's ingest
  is (~0.7 MB/s from a Worker, against 12.6 MB/s the Actions path got through tdlight).
* Telegram accepted the part as a **video**: `sendVideo` returned a `video` object,
  `mime_type video/mp4`, `file_size` equal to the exact bytes sent (no transcode).
  A `.ts` filename is rejected with an empty 400, so the part is named `.mp4`; the bytes
  are untouched.

## What it does not do

Krmzy only (episode and series pages), plus a direct `.m3u8` URL. There is no yt-dlp and
no browser in a Worker, so TopCinema, FaselHD, EgyDead, Majed and the long tail stay on
the Actions engine. TopCinema is already 403 from datacenter IPs on that path.

## Testing without touching a chat

`POST /_selftest` with the `x-telegram-bot-api-secret-token` header takes the runner ops
directly:

* `{"op":"measure","segs":[...],"referer":"..."}` -> exact byte total
* `{"op":"measure_variant","url":"<media playlist>","referer":"..."}` -> segments + estimate
* `{"op":"throughput","segs":[...],"window":4}` -> source MB/s, sends nothing
* `{"op":"echo","segs":[...],"total":N}` -> streams a real part to httpbin and reports the
  declared length and what arrived
* `{"op":"upload","segs":[...],"total":N,"chat_id":<dead id>}` -> the real Telegram path;
  with a chat the bot has never seen, Telegram answers "chat not found" after the body, so
  the transport is exercised without posting anything

Synthetic Telegram updates posted at `/tg` with a `chat_id` the bot cannot reach exercise
the whole webhook -> probe -> tap -> plan -> measure -> upload -> fail/retry path with no
message anywhere. That is how the 20-part job was proven before the one real upload.
