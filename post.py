"""Publish due rows from posts.csv to the brand's Instagram account and Facebook Page.

Env: IG_TOKEN      Instagram token (IG... = Instagram login, EAA... = Facebook login).
     IG_USER_ID    optional; looked up from the token.
     FB_PAGE_TOKEN Facebook Page token. If empty and IG_TOKEN is a Facebook-login token,
                   the Page token is fetched with it (needs pages_manage_posts).
     PAGE_ID       optional; looked up from the Page token.
     CROSSPOST_FACEBOOK  "true" = every row also goes to Facebook, whatever `platforms` says.
     FACEBOOK      "off" = Instagram only; Facebook is never tried.
CSV columns: time (ISO 8601 with offset), type (IMAGE|REEL), media_url, caption, platforms, status.
Due rows get published to each wanted platform not yet in status; status records "platform:id"
per success, or "platform:ERROR <msg>" on failure (retried on the next run).
A platform is never started more than MAX_LATE_HOURS after the row's time, so turning on
Facebook later does not re-post old rows.
"""
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone


def clean(raw):
    # Tolerate stray quotes, spaces, newlines or words pasted around a token.
    m = re.search(r"[A-Za-z0-9_\-]{60,}", raw or "")
    return m.group(0) if m else (raw or "").strip()


TOKEN = clean(os.environ.get("IG_TOKEN"))
# Instagram-login tokens (IG...) use graph.instagram.com; Facebook-login tokens (EA...) use graph.facebook.com.
HOST = os.environ.get("IG_API_HOST") or ("graph.instagram.com" if TOKEN.startswith("IG") else "graph.facebook.com")
API = f"https://{HOST}/v23.0"
FB_API = "https://graph.facebook.com/v23.0"
CSV_PATH = "posts.csv"
USER = os.environ.get("IG_USER_ID", "")
CROSSPOST = os.environ.get("CROSSPOST_FACEBOOK", "").lower() == "true"
FACEBOOK_OFF = os.environ.get("FACEBOOK", "").lower() == "off"  # brand has no Facebook Page
MAX_LATE = timedelta(hours=float(os.environ.get("MAX_LATE_HOURS") or 24))
_page = None  # (page_id, page_token), resolved once
# Private repo: raw.githubusercontent links don't work for Instagram, so local media files are uploaded to
# private Supabase storage and posted with a short-lived signed link (see media-link edge function).
MEDIA_FN = os.environ.get("MEDIA_FN", "")
RAW = f"https://raw.githubusercontent.com/{os.environ.get('GITHUB_REPOSITORY', '')}/main/"
_links = {}


def media_url(url):
    if not (MEDIA_FN and url.startswith(RAW)):
        return url
    if url not in _links:
        req = urllib.request.Request(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=autopost-media",
                                     headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
        with urllib.request.urlopen(req) as r:
            oidc = json.load(r)["value"]
        path = url[len(RAW):]
        kind = "video/mp4" if path.endswith(".mp4") else "image/png" if path.endswith(".png") else "image/jpeg"
        with open(path, "rb") as f:
            req = urllib.request.Request(f"{MEDIA_FN}?name={urllib.parse.quote(path.replace('/', '__'))}", data=f.read(),
                                         method="POST", headers={"Authorization": f"Bearer {oidc}", "Content-Type": kind})
        try:
            with urllib.request.urlopen(req) as r:
                _links[url] = json.load(r)["url"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"media upload failed: {e.code} {e.read()[:200]!r}")
    return _links[url]


def call(method, path, token=None, api=None, **params):
    params["access_token"] = token or TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{api or API}/{path}"
    if method == "GET":
        url, data = f"{url}?{data.decode()}", None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method)) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(json.load(e).get("error", {}).get("message", str(e)))


def page():
    """Return (page_id, page_token), or None when no Page token can be had."""
    global _page
    if _page is None:
        pid = os.environ.get("PAGE_ID", "").strip()
        pt = clean(os.environ.get("FB_PAGE_TOKEN"))
        if not pt and TOKEN.startswith("EA"):
            # Facebook-login token: find the Page linked to this Instagram account (or PAGE_ID).
            try:
                pages = call("GET", "me/accounts", TOKEN, FB_API,
                             fields="id,access_token,instagram_business_account")["data"]
                ig = USER or os.environ.get("IG_USER_ID", "")
                hit = next((p for p in pages if p["id"] == pid
                            or (not pid and p.get("instagram_business_account", {}).get("id") == ig)), None)
                if hit:
                    pid, pt = hit["id"], hit.get("access_token", "")
                else:
                    print(f"facebook: IG_TOKEN sees {len(pages)} Page(s), none linked to this account", file=sys.stderr)
            except RuntimeError as e:
                print(f"facebook: no Page token from IG_TOKEN ({e})", file=sys.stderr)
        kind = call("GET", "debug_token", pt, FB_API, input_token=pt)["data"].get("type", "") if pt else ""
        if pt and kind == "PAGE":
            pid = pid or call("GET", "me", pt, FB_API, fields="id")["id"]
        elif pt:
            # FB_PAGE_TOKEN holds a user token: use it to find the Page (PAGE_ID, or the one linked to Instagram).
            pages = call("GET", "me/accounts", pt, FB_API,
                         fields="id,name,access_token,instagram_business_account")["data"]
            ig = USER or os.environ.get("IG_USER_ID", "")
            hit = next((p for p in pages if p["id"] == pid
                        or (not pid and p.get("instagram_business_account", {}).get("id") == ig)), None)
            names = ", ".join(p.get("name", "?") for p in pages) or "none"
            print(f"facebook: FB_PAGE_TOKEN is a {kind or 'non-Page'} token; Pages it manages: {names}; "
                  + (f"using '{hit['name']}'" if hit
                     else "none matches PAGE_ID or is linked to this Instagram account, so Facebook is skipped"), file=sys.stderr)
            pid, pt = (hit["id"], hit.get("access_token", "")) if hit else ("", "")
        _page = (pid, pt) if pt and pid else False
    return _page or None


def publish_facebook(row):
    pid, pt = page()
    if row["type"].upper() == "REEL":
        # Facebook Reels API: needs only pages_manage_posts (the /videos edge also needs publish_video).
        start = call("POST", f"{pid}/video_reels", pt, FB_API, upload_phase="start")
        req = urllib.request.Request(start["upload_url"], method="POST",
                                     headers={"Authorization": f"OAuth {pt}", "file_url": row["media_url"]})
        try:
            with urllib.request.urlopen(req) as r:
                json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"reel upload failed: {e.read()[:200]!r}")
        call("POST", f"{pid}/video_reels", pt, FB_API, upload_phase="finish", video_id=start["video_id"],
             video_state="PUBLISHED", description=row["caption"])
        return start["video_id"]
    return call("POST", f"{pid}/photos", pt, FB_API, url=row["media_url"], message=row["caption"])["id"]


def publish_instagram(row):
    if row["type"].upper() == "REEL":
        c = call("POST", f"{USER}/media", media_type="REELS", video_url=row["media_url"], caption=row["caption"])
    else:
        c = call("POST", f"{USER}/media", image_url=row["media_url"], caption=row["caption"])
    # Media needs processing before publish; images too, or publish fails with "Media ID is not available".
    for _ in range(60):
        status = call("GET", c["id"], fields="status_code")["status_code"]
        if status == "FINISHED":
            break
        if status == "ERROR":
            raise RuntimeError("media processing failed")
        time.sleep(10)
    else:
        raise RuntimeError("media processing timed out")
    return call("POST", f"{USER}/media_publish", creation_id=c["id"])["id"]


def find_user():
    global USER
    if USER:
        return
    if HOST == "graph.instagram.com":
        USER = call("GET", "me", fields="user_id")["user_id"]
    else:
        pages = call("GET", "me/accounts", fields="instagram_business_account")["data"]
        USER = next((p["instagram_business_account"]["id"] for p in pages if "instagram_business_account" in p), "")
        if not USER:
            sys.exit("No Instagram account found for this token; set the IG_USER_ID secret.")


def check():
    """Print which Instagram account and Facebook Page the tokens reach; publishes nothing."""
    if not TOKEN:
        sys.exit("IG_TOKEN secret is missing.")
    print(f"token: {len(TOKEN)} chars, starts {TOKEN[:3]}..., host {HOST}")
    find_user()
    info = call("GET", USER, fields="username,media_count")
    print(f"OK: token reaches @{info.get('username')} (id {USER}, {info.get('media_count')} posts) via {HOST}")
    if MEDIA_FN:
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            first = next((r["media_url"] for r in csv.DictReader(f) if r["media_url"].startswith(RAW)), None)
        if first:
            with urllib.request.urlopen(media_url(first)) as r:
                print(f"OK: private media link works ({r.status}, {first[len(RAW):]})")
    p = None if FACEBOOK_OFF else page()
    if FACEBOOK_OFF:
        print("facebook: off (Instagram only)")
    elif p:
        name = call("GET", p[0], p[1], FB_API, fields="name").get("name")
        print(f"OK: Facebook Page '{name}' (id {p[0]}) ready")
        try:
            info = call("GET", "debug_token", p[1], FB_API, input_token=p[1])["data"]
            exp = info.get("expires_at", 0)
            print("facebook token scopes: " + ",".join(info.get("scopes", [])))
            print("facebook token: never expires" if not exp else
                  f"facebook token: EXPIRES {datetime.fromtimestamp(exp, timezone.utc):%Y-%m-%d %H:%M} UTC")
        except RuntimeError as e:
            print(f"facebook token: expiry unknown ({e})")
    else:
        print("facebook: no Page token yet, Facebook posts are skipped (set FB_PAGE_TOKEN)")


def main():
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)

    if "platforms" not in fields:
        fields.insert(fields.index("status"), "platforms")
    now = datetime.now(timezone.utc)
    publishers = {"instagram": publish_instagram, "facebook": publish_facebook}
    failed = False
    for row in rows:
        due = datetime.fromisoformat(row["time"])
        if due > now:
            continue
        wanted = [p.strip() for p in (row.get("platforms") or "instagram,facebook").split(",") if p.strip()]
        if CROSSPOST and "facebook" not in wanted:
            wanted.append("facebook")
        done = [s for s in (row["status"] or "").split()
                if s.split(":")[0] in publishers and not s.endswith(":ERROR")]
        tried = {s.split(":")[0] for s in (row["status"] or "").split() if ":" in s}
        todo = [p for p in wanted if not any(s.startswith(p + ":") for s in done)]
        # Too late to start a platform that was never tried (e.g. Facebook switched on later).
        todo = [p for p in todo if p in tried or now - due <= MAX_LATE]
        if "facebook" in todo and (FACEBOOK_OFF or not page()):
            todo.remove("facebook")  # Facebook waits until a Page token is available
        if not todo:
            continue
        if not TOKEN:
            sys.exit("IG_TOKEN secret is missing; add it in repo Settings > Secrets.")
        if "instagram" in todo:
            find_user()
        errors = []
        for platform in todo:
            try:
                post_id = publishers[platform]({**row, "media_url": media_url(row["media_url"])})
                done.append(f"{platform}:{post_id}")
                print(f"posted {row['time']} {platform} -> {post_id}")
            except Exception as e:
                errors.append(f"{platform}:ERROR {e}")
                print(f"failed {row['time']} {platform}: {e}", file=sys.stderr)
                failed = True
        row["status"] = " ".join(done + errors)

    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    check() if os.environ.get("CHECK_ONLY") == "true" else main()
