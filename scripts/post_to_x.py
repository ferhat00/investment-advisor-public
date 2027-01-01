"""Post a rendered thesis thread to X (Twitter).

Dry run by default: it renders, runs the privacy guards and prints what WOULD
be sent. Transmitting requires --post AND all four credentials in the
environment. Nothing is posted without both.

AUTH -- OAuth 1.0a user context, signed here with hmac/hashlib from the stdlib.
Four static secrets that never expire:
  X_API_KEY  X_API_SECRET  X_ACCESS_TOKEN  X_ACCESS_TOKEN_SECRET
Deliberately NOT OAuth 2.0 PKCE: its access tokens expire in ~2h and the
refresh token rotates on every use, which in CI means writing a fresh secret
back into GitHub Secrets on every run. Static OAuth 1.0a credentials avoid
that entirely.

No third-party dependency: the repo has neither requests nor httpx by design
(see requirements.txt), so transport is urllib.request like tools/common.py.

MEDIA is best-effort. X deprecated the v1.1 media/upload endpoint in June 2025;
this uses POST /2/media/upload. If the upload fails for any reason the thread
still goes out as text -- a missing card must never cost you the post.

COST NOTE: X moved to pay-per-use in Feb 2026 (no free tier for new
developers). Confirmed rates: Post: Create $0.015 per request; Content: Create
with URL $0.200 per request. This tool never emits links -- 13x cheaper, and
the private repo has no public permalinks anyway. Media upload has no line item
and was not billed on the first live thread. Posts are packed by default so a
short section does not buy its own request.

Usage:
  python scripts/post_to_x.py --run theses/2099-01-02-XMPL            # dry run
  python scripts/post_to_x.py --run theses/2099-01-02-XMPL --post     # live
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from common import main_guard  # noqa: E402  (needs the path above)
from x_post import GuardError, build  # noqa: E402

TWEETS_URL = "https://api.x.com/2/tweets"
MEDIA_URL = "https://api.x.com/2/media/upload"
CRED_VARS = ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET")


def credentials():
    """Four env vars, or None if any is missing."""
    vals = {k: os.environ.get(k) for k in CRED_VARS}
    return None if not all(vals.values()) else vals


# --- OAuth 1.0a ------------------------------------------------------------
def _quote(s):
    return urllib.parse.quote(str(s), safe="~")


def oauth_header(method, url, creds, params=None):
    """RFC 5849 HMAC-SHA1 Authorization header.

    Only query/form params take part in the signature base string; a JSON body
    does not, which is what the v2 endpoints expect.
    """
    oauth = {
        "oauth_consumer_key": creds["X_API_KEY"],
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": creds["X_ACCESS_TOKEN"],
        "oauth_version": "1.0",
    }
    signing = dict(oauth)
    signing.update(params or {})
    norm = "&".join(f"{_quote(k)}={_quote(signing[k])}" for k in sorted(signing))
    base = "&".join([method.upper(), _quote(url), _quote(norm)])
    key = f'{_quote(creds["X_API_SECRET"])}&{_quote(creds["X_ACCESS_TOKEN_SECRET"])}'
    oauth["oauth_signature"] = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_quote(k)}="{_quote(v)}"' for k, v in sorted(oauth.items()))


def _post_json(url, payload, creds, timeout=30):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", oauth_header("POST", url, creds))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def upload_card(path, creds):
    """POST /2/media/upload, JSON + base64. Returns a media id, or None."""
    with open(path, "rb") as f:
        blob = base64.b64encode(f.read()).decode()
    payload = {"media": blob, "media_category": "tweet_image", "media_type": "image/png"}
    out = _post_json(MEDIA_URL, payload, creds)
    data = out.get("data", out)
    return data.get("id") or data.get("media_id_string") or data.get("media_key")


def post_thread(posts, creds, media_id=None):
    """Create the thread, chaining each post as a reply to the previous one."""
    ids, parent = [], None
    for i, text in enumerate(posts):
        payload = {"text": text}
        if parent:
            payload["reply"] = {"in_reply_to_tweet_id": parent}
        if media_id and i == 0:
            payload["media"] = {"media_ids": [media_id]}
        out = _post_json(TWEETS_URL, payload, creds)
        parent = out.get("data", {}).get("id")
        if not parent:
            raise RuntimeError(f"no tweet id in response: {out}")
        ids.append(parent)
    return ids


def main():
    # 50 of the 107 rendered threads contain characters cp1252 cannot encode.
    # A real console is fine, but `... > out.txt` on Windows is not.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", help="Run folder, e.g. theses/2099-01-02-XMPL")
    g.add_argument("--dec", help="Decision id, e.g. DEC-798")
    g.add_argument("--latest", action="store_true", help="Newest decision entry")
    ap.add_argument("--post", action="store_true",
                    help="Actually transmit. Omit for a dry run.")
    ap.add_argument("--muted", action="store_true", help="Drop price levels")
    ap.add_argument("--no-card", action="store_true", help="Text-only thread")
    ap.add_argument("--no-pack", action="store_true",
                    help="One section per post (costlier: X bills per post)")
    ap.add_argument("--out", default=os.path.join(ROOT, ".x-preview"),
                    help="Directory for thread.txt and card.png")
    args = ap.parse_args()

    try:
        built = build(run=args.run, dec=args.dec, muted=args.muted, out=args.out,
                      card=not args.no_card, pack_posts=not args.no_pack)
    except (GuardError, FileNotFoundError) as e:
        print(f"ABORT: refusing to publish -- {e}", file=sys.stderr)
        sys.exit(1)

    posts, card = built["posts"], built.get("card")
    creds = credentials()

    if not args.post:
        print(f"DRY RUN -- {len(posts)} post(s), card={'yes' if card else 'no'}, "
              f"credentials={'present' if creds else 'MISSING'}")
        for i, (p, n) in enumerate(zip(posts, built["chars"]), 1):
            print(f"\n[{i}] ({n} chars)\n{p}")
        print(f"\nPreview written to {args.out}. Pass --post to transmit.")
        return

    if not creds:
        missing = [k for k in CRED_VARS if not os.environ.get(k)]
        print(f"ABORT: --post given but credentials missing: {', '.join(missing)}",
              file=sys.stderr)
        sys.exit(1)

    media_id = None
    if card:
        try:
            media_id = upload_card(card, creds)
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            # Non-fatal by design: losing the card must not lose the thread.
            print(f"WARN: media upload failed ({type(e).__name__}: {e}); posting text only")

    ids = post_thread(posts, creds, media_id=media_id)
    print(json.dumps({"posted": ids, "media_id": media_id,
                      "url": f"https://x.com/i/web/status/{ids[0]}" if ids else None}, indent=2))


if __name__ == "__main__":
    main_guard(main)
