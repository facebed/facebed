# facebed
A Facebook embed provider for Discord and other messaging apps.

[![2IrN8Ux.png](https://iili.io/2IrN8Ux.png)](https://freeimage.host/)


## For users:
Replace `www.facebook.com` in your Facebook URL to `facebed.com`.

Public post and group comment permalinks are supported: copy the comment's
timestamp link, keeping `comment_id` and (for a reply) `reply_comment_id` in the
URL. The embed shows the comment author, body, available attachment, timestamp,
reactions and reply count. Facebook must expose the comment to logged-out
requests; unavailable comments use the existing Facebook fallback card.
<details>
<summary>Vencord settings</summary>

Using regex:
- Find: `https://(www.)?facebook.com/(.*)`
- Replace: `https://facebed.com/$2`

</details>

# For developers and maintainers

## Deployment

1. Install `python>=3.12` and clone this repository
2. Create a virtual environment and install the dependencies:
   ```
   python -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
3. Start the server: `.venv/bin/python facebed.py`

To change the defaults, pass a YAML file with `-c config.yaml`. All keys are optional:

```yaml
host: 0.0.0.0
port: 9812
timezone: 7            # UTC offset used for post dates
banned_users: []       # author IDs to refuse
notifier_webhook: ''   # Discord webhook for failure reports
```

`GET /healthz` reports uptime and request and error counts. The `Dockerfile` builds a ready-to-run image.

The server runs on waitress with 16 threads, and each log line shows how long the request took. All Facebook fetches for one request share an 8.5 second limit. A successful embed is kept in memory for 15 minutes, so a deleted or newly private post can still be served for that long; restarting empties the cache.

No Facebook account is used. When Facebook redirects a request to its login page, facebed asks once more with the anonymous `datr` browser cookie from that reply, and keeps no cookie afterwards. Login walls still happen and depend on the server's network.
