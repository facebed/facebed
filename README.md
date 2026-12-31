<div align="center">

# facebed

**Facebook link embeds for Discord and other chat apps.**

[![Build](https://github.com/facebed/facebed/actions/workflows/docker-build.yml/badge.svg)](https://github.com/facebed/facebed/actions/workflows/docker-build.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Usage](#usage) · [Self-hosting](#self-hosting) · [Configuration](#configuration) · [Monitoring](#monitoring)

<img src="https://iili.io/2IrN8Ux.png" alt="A Facebook post embedded by facebed" width="600">

</div>

## Usage

In a Facebook link, replace `www.facebook.com` with `facebed.com`:

```diff
- https://www.facebook.com/reel/1234567890
+ https://facebed.com/reel/1234567890
```

Chat apps get an embed. People who open the link in a browser are sent to the original post.

| Supported | Not supported |
|---|---|
| Public posts and group posts | Private groups and friends-only posts |
| Photos, videos, reels and watch links | Age-restricted (18+) content |
| Share links | Profiles and albums |
| Comments | Marketplace listings |

**Comments:** copy the link from the comment's timestamp and keep `comment_id` (and `reply_comment_id` for a reply).

**Broken embed?** Facebook sometimes shows the server a login page for a public post, so try again later. To report a link, add `/dump` to the end and post it again. If the server has a webhook set up, its operators receive the page Facebook returned.

<details>
<summary><b>Rewrite links automatically with Vencord</b></summary>

Add a regex rule:

- Find: `https://(www\.)?facebook\.com/(.*)`
- Replace: `https://facebed.com/$2`

</details>

## Self-hosting

### Docker

```sh
docker run -d -p 9812:9812 ghcr.io/facebed/facebed:main
```

### From source

Requires Python 3.12 or newer.

```sh
git clone https://github.com/facebed/facebed.git
cd facebed
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python facebed.py
```

The server listens on port 9812.

## Configuration

Settings come from a YAML file passed with `-c config.yaml`. Every key is optional.

| Key | Default | Description |
|---|---|---|
| `host` | `0.0.0.0` | Address to listen on |
| `port` | `9812` | Port to listen on |
| `timezone` | `7` | UTC offset for post dates |
| `banned_users` | `[]` | Author IDs whose posts are refused |
| `notifier_webhook` | `''` | Discord webhook URL for failure reports |

An unknown key or a wrong type stops the server at startup.

With Docker, mount your file over the built-in one:

```sh
docker run -d -p 9812:9812 -v "$PWD/config.yaml:/facebed/config.yaml:ro" ghcr.io/facebed/facebed:main
```

## Monitoring

`GET /healthz` returns counters since startup and a 15-minute window:

```json
{
  "status": "ok",
  "uptime_secs": 3600,
  "requests": 1200,
  "errors": 96,
  "cache_hits": 210,
  "failures": { "no_data": 51, "login_wall": 45 },
  "recent": {
    "window_secs": 900,
    "requests": 300,
    "success_rate": 0.92,
    "failures": { "login_wall": 14, "no_data": 10 },
    "median_ms": 940,
    "p95_ms": 2900
  },
  "reports_dropped": 0,
  "cache_entries": 640,
  "reports_queued": 0
}
```

`status` turns `degraded` when fewer than half of at least 20 recent requests succeed, usually because Facebook is showing the server login pages. The response stays HTTP 200, so a health check won't restart the server for something a restart can't fix.

## How it behaves

- No Facebook account is used. If Facebook redirects a request to its login page, facebed retries once with the anonymous `datr` cookie from that reply and doesn't keep it.
- Discord shows a [component embed](https://docs.discord.com/developers/link-previews/component-embeds). It is limited to 3,000 bytes, so long text is cut to make room for the media. Other apps use the Open Graph tags.
- Successful embeds are cached in memory for 15 minutes, so a deleted post can still show for that long. Restart to clear the cache.
- Facebook fetches for one request are limited to 8.5 seconds in total.
- Failure reports are dropped if they arrive faster than Discord accepts them.

## License

[MIT](LICENSE)
