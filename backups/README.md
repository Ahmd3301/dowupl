# Worker backups

`dowupl-worker-2026-12-12.js` is the **verbatim bundle** Cloudflare was serving for the
`dowupl` Worker on 2026-12-12, fetched from the Cloudflare API (not rebuilt from this
repo). It is what the live Telegram webhook runs today.

| field | value |
| --- | --- |
| worker | `dowupl` (account `030186fe84be4761d5dbba6592bf00b3`) |
| version | 26, `8944cd0b-7053-4aca-9482-1c0c3923d1b2` |
| script etag | `0e747b214d8f75fa9435b726b145261b9a30b413dbff1ba416a679eb9980e6ce` |
| compatibility_date | 2026-11-01 |
| bindings | `DOWUPL_KV` (kv `857d8e5acdb441deadd29b508aaf594d`), `GITHUB_REPO` (plain), `GITHUB_TOKEN` / `TELEGRAM_BOT_TOKEN` / `TELEGRAM_SECRET` (secrets) |
| webhook URL | `https://dowupl.ahmedbin3301.workers.dev/tg` |
| webhook secret | vault item "DowUplBot webhook secret (TELEGRAM_SECRET)" |
| fetched | 2026-12-12 01:50 EET, md5 `ed9ca1140782396557114b4ff1aca248`, 11706 bytes |

The bundle is the deployed artifact (esbuild output with `worker/strings.json` inlined), so
it is not byte-identical to `worker/index.js`; it is what runs.

## Restore

Instant, exact rollback to the version that was live (code + bindings), one command:

```bash
curl -X POST "https://api.cloudflare.com/client/v4/accounts/030186fe84be4761d5dbba6592bf00b3/workers/scripts/dowupl/deployments" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H 'content-type: application/json' \
  -d '{"strategy":"percentage","versions":[{"version_id":"8944cd0b-7053-4aca-9482-1c0c3923d1b2","percentage":100}]}'
```

Upload this file instead, if the version list has been pruned:

```bash
curl -X PUT "https://api.cloudflare.com/client/v4/accounts/030186fe84be4761d5dbba6592bf00b3/workers/scripts/dowupl" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
  -F 'metadata={"main_module":"index.js","compatibility_date":"2026-11-01","keep_bindings":["plain_text","secret_text"],"bindings":[{"type":"kv_namespace","name":"DOWUPL_KV","namespace_id":"857d8e5acdb441deadd29b508aaf594d"}]};type=application/json' \
  -F 'index.js=@backups/dowupl-worker-2026-12-12.js;type=application/javascript'
```

The GitHub Actions side is unchanged by any of this: `.github/workflows/fetch.yml` on `main`.
To restore it to this same moment: `git checkout 9eb9a5d -- .github dowupl pyproject.toml`.
