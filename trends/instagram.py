"""
instagram.py - post one reel a day to Instagram through the official Graph API.

  python -m trends.instagram          post the oldest video waiting in inbox/ (at most one a day)
  python -m trends.instagram --check  check the token and print the Instagram account it posts to

Videos come from the weekly kit (docs/kit/): you make them in Gemini and upload each one to
inbox/<slug>-<n>/ on GitHub. The folder name picks the caption from data/kit.json.

Instagram fetches the video from a public URL, so it is copied to docs/ideas/<slug>/ and the
website is deployed first. Needs IG_USER_ID and IG_ACCESS_TOKEN (a Page token, which doesn't expire).
"""
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(".env")

from shared.publish import commit_and_push, deploy_site
from trends import site

IST = timezone(timedelta(hours=5, minutes=30))
VERSION = os.getenv("GRAPH_VERSION", "v24.0")
INBOX = Path("inbox")
POSTED_FILE = Path("data/ig_posted.json")
KIT_FILE = Path("data/kit.json")
NEW_TOKEN_FILE = Path(".ig_token")  # a renewed Instagram-login token; the workflow saves it as the secret
VIDEO_TYPES = {".mp4", ".mov", ".m4v"}


def _load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _ig_login() -> bool:
    """Two kinds of token work: a Facebook Page/user token (EAA…, Instagram linked to a Page) or an
    Instagram-login token (IG…, no Page needed, lasts 60 days and is renewed by refresh_token())."""
    return os.getenv("IG_ACCESS_TOKEN", "").startswith("IG")


def _api(method: str, path: str, **params):
    params["access_token"] = os.getenv("IG_ACCESS_TOKEN", "")
    host = "graph.instagram.com" if _ig_login() else "graph.facebook.com"
    try:
        r = requests.request(method, f"https://{host}/{VERSION}/{path}", params=params if method == "GET" else None,
                             data=params if method == "POST" else None, timeout=60)
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        # never let the request URL (it carries the token) reach logs or data/ig_posted.json
        raise RuntimeError(f"{type(e).__name__} calling {path.split('?')[0]}") from None
    if "error" in data:
        err = data["error"]
        codes = ", ".join(f"{k} {err[k]}" for k in ("type", "code", "error_subcode") if err.get(k))
        extra = " - ".join(err[k] for k in ("error_user_title", "error_user_msg") if err.get(k))
        if err.get("fbtrace_id"):  # Meta's reference for this error (for a bug report); not a secret
            extra += f" [fbtrace_id {err['fbtrace_id']}]"
        raise RuntimeError(f"{err.get('message', err)}" + (f" ({codes})" if codes else "") + (f": {extra}" if extra else ""))
    return data


def ig_user_id() -> str:
    """IG_USER_ID may be the Instagram account's ID or its Facebook Page's ID; for a Page, the
    Instagram professional account linked to it. '' if there's none.
    With an Instagram-login token the account is the token's own, so IG_USER_ID isn't needed."""
    if _ig_login():
        return str(_api("GET", "me", fields="user_id,username").get("user_id", ""))
    uid = os.getenv("IG_USER_ID", "")
    try:
        if _api("GET", uid, fields="media_count").get("media_count") is not None:
            return uid
    except RuntimeError:
        pass
    for path in (uid, "me"):  # a Page (by ID, or the Page the token belongs to)
        try:
            ig = _api("GET", path, fields="name,instagram_business_account").get("instagram_business_account")
            if ig:
                return ig["id"]
        except RuntimeError:
            pass
    try:  # a token made for the Instagram account itself (business login): the account it may post to
        info = _api("GET", "debug_token", input_token=os.getenv("IG_ACCESS_TOKEN", ""))["data"]
        for scope in info.get("granular_scopes", []):
            if scope["scope"] in ("instagram_content_publish", "instagram_basic") and scope.get("target_ids"):
                return scope["target_ids"][0]
    except (RuntimeError, KeyError):
        pass
    return ""


def refresh_token():
    """Instagram-login tokens expire 60 days after they're issued or renewed; renew on every run and
    leave the new one in .ig_token for the workflow to store. Facebook Page tokens don't expire."""
    if not _ig_login():
        return
    try:
        r = requests.get(f"https://graph.instagram.com/refresh_access_token",
                         params={"grant_type": "ig_refresh_token", "access_token": os.getenv("IG_ACCESS_TOKEN")},
                         timeout=60).json()
        if r.get("access_token"):
            NEW_TOKEN_FILE.write_text(r["access_token"], encoding="utf-8")
            os.environ["IG_ACCESS_TOKEN"] = r["access_token"]
            print(f"[IG] Token renewed for {int(r.get('expires_in', 0)) // 86400} days.")
        else:
            print(f"[IG] Token not renewed: {r.get('error', r)}")
    except requests.RequestException as e:
        print(f"[IG] Token not renewed: {e}")


def _diagnose():
    """What Facebook says about the token and the Page (IDs shortened; no tokens printed)."""
    def short(v):
        return f"{str(v)[:4]}…({len(str(v))} digits)" if v else v
    tries = [
        ("token owner", "me", {"fields": "id,name"}),
        ("token permissions", "me/permissions", {}),
        ("Pages of the token's user", "me/accounts", {"fields": "name,instagram_business_account,connected_instagram_account"}),
        ("the Page", os.getenv("IG_USER_ID", ""), {"fields": "name,instagram_business_account,connected_instagram_account,"
                                                             "page_backed_instagram_accounts"}),
        ("token debug", "debug_token", {"input_token": os.getenv("IG_ACCESS_TOKEN", "")}),
    ]
    for label, path, params in tries:
        try:
            data = _api("GET", path, **params)
            text = json.dumps(data)
            for k in ("access_token",):
                text = text.replace(os.getenv("IG_ACCESS_TOKEN", "") or "\0", "***")
            text = __import__("re").sub(r'"(\d{9,})"', lambda m: f'"{short(m.group(1))}"', text)
            print(f"[IG] {label}: {text[:700]}")
        except RuntimeError as e:
            print(f"[IG] {label}: error {e}")


def _token_expiry():
    """Say when the token runs out, with a warning in the run a week before (a short-lived token from the
    Graph API Explorer lasts an hour; an extended user token 60 days; a Page token from it never)."""
    if _ig_login():
        return
    try:
        exp = _api("GET", "debug_token", input_token=os.getenv("IG_ACCESS_TOKEN", ""))["data"].get("expires_at", 0)
    except RuntimeError:
        return
    if not exp:
        print("[IG] Token: never expires")
        return
    left = datetime.fromtimestamp(exp, IST) - datetime.now(IST)
    when = datetime.fromtimestamp(exp, IST).strftime("%d %b %Y %H:%M IST")
    print(f"[IG] Token expires {when}")
    if left < timedelta(days=7):
        print(f"::warning::The Instagram token expires {when}. Replace the IG_ACCESS_TOKEN secret with a Page token "
              "that never expires before then, or Instagram posting stops.")


def check() -> int:
    try:
        _api("GET", "me", fields="id")
    except RuntimeError as e:
        if "blocked" in str(e).lower():  # Meta has restricted the app (or its owner's account): no call works
            kind = "Instagram-login (graph.instagram.com)" if _ig_login() else "Facebook (graph.facebook.com)"
            print(f"[IG] Meta's answer: {e}; token kind: {kind}")
            print("::error::Meta has blocked API access for our Facebook app, so nothing can post. Fix it in Meta:\n"
                  "  1. developers.facebook.com > My Apps > our app: look for a red banner (Data Use Checkup, "
                  "app restricted, verification) and complete what it asks\n"
                  "  2. facebook.com: log in as the app's owner and clear any security check\n"
                  "  3. business.facebook.com > Account quality: any restriction on the business or Page\n"
                  "Posting resumes on its own once Meta lifts the block (the token doesn't need changing).")
            return 1
        if "code 190" in str(e) or "expired" in str(e).lower():  # the token ran out or was logged out
            print(f"[IG] Meta's answer: {e}")
            print("::error::The Instagram token has expired, so nothing can post. Make a new one that doesn't run out "
                  "(Graph API Explorer > long-lived user token > the Page's token from me/accounts) and put it in "
                  "the IG_ACCESS_TOKEN secret.")
            return 1
    _token_expiry()
    uid = ig_user_id()
    if not uid:
        print("[IG] Couldn't find an Instagram professional account this token may post to. What Facebook says:")
        _diagnose()
        return 1
    me = _api("GET", "me" if _ig_login() else uid, fields="username,followers_count,media_count")
    print(f"[IG] OK: posting as @{me['username']} ({me.get('followers_count')} followers, {me.get('media_count')} posts)")
    return 0


def caption_for(key: str) -> tuple:
    """(slug, caption) for an inbox folder: the kit's caption, else the theme's reel caption."""
    from trends import video, weekly
    look = weekly.find(key)  # a reel from the weekly kit (inbox/reel-<id>)
    if look:
        return f"looks/{look['id']}", weekly.caption(look)
    found = video.find(key)  # "Today's video" from the control room: the product's own caption
    if found:
        from trends.kit import caption_for as product_caption
        return found[0]["slug"], product_caption(found[0], found[1])
    for c in _load(Path("data/created.json"), []):  # made from the control room's Create panel
        if c.get("inbox_key") == key:
            return f"deals/{c['slug']}", c["caption"]
    kit = _load(KIT_FILE, {})
    if key in kit:
        return kit[key]["slug"], kit[key]["caption"]
    from trends.build import reel_caption  # a folder named after a theme slug, without the -n
    slug = key.rsplit("-", 1)[0] if key not in {t["slug"] for t in _load(Path("data/themes.json"), [])} else key
    for th in _load(Path("data/themes.json"), []):
        if th["slug"] == slug:
            return slug, reel_caption(th)
    return "", f"Trending in India this week ✨\n\nComment LINK and we'll DM you every link 💌\n\n#IndianFashion #MyntraFinds"


def _wait_live(url: str, size: int, minutes: int = 20) -> bool:
    """GitHub Pages takes a few minutes to publish a deploy."""
    end = time.time() + minutes * 60
    while time.time() < end:
        try:
            r = requests.head(url, timeout=30)
            if r.status_code == 200 and int(r.headers.get("Content-Length", 0)) == size:
                return True
        except requests.RequestException:
            pass
        time.sleep(30)
    return False


DISCLOSURE = "🤖 AI-generated creator · #ad: affiliate links, we may earn a small commission"


def disclose(caption: str) -> str:
    """The AI and affiliate disclosure, up front (Instagram's rule for realistic AI people; ASCI's for
    virtual influencers and paid links): right under the caption's first line, not buried in hashtags."""
    if "AI-generated" in caption:
        return caption
    first, _, rest = caption.partition("\n")
    return f"{first}\n{DISCLOSURE}\n{rest}" if rest else f"{first}\n{DISCLOSURE}"


def publish_reel(video_url: str, caption: str) -> str:
    """Instagram's two steps: a media container (Instagram downloads and processes the video), then publish."""
    caption = disclose(caption)
    uid = ig_user_id()
    if not uid:
        raise RuntimeError("no Instagram account is linked to the Facebook Page in IG_USER_ID")
    for attempt in (1, 2):  # Meta's advice for its unexplained errors: try once more with a new container
        step = "upload"
        try:
            container = _api("POST", f"{uid}/media", media_type="REELS", video_url=video_url, caption=caption,
                             share_to_feed="true")["id"]
            step = "processing"
            for _ in range(60):  # up to 10 minutes
                st = _api("GET", container, fields="status_code,status")
                if st.get("status_code") == "FINISHED":
                    break
                if st.get("status_code") in ("ERROR", "EXPIRED"):
                    raise RuntimeError(f"Instagram couldn't process the video ({st.get('status')})")
                time.sleep(10)
            else:
                raise RuntimeError("Instagram took too long to process the video")
            step = "publish"
            time.sleep(5)
            media_id = _api("POST", f"{uid}/media_publish", creation_id=container)["id"]
            return _api("GET", media_id, fields="permalink").get("permalink", media_id)
        except RuntimeError as e:
            print(f"[IG] Reel {step} failed (try {attempt}): {e}")
            if attempt == 2:
                raise RuntimeError(f"{step}: {e}") from None
            time.sleep(60)


def publish_story(image_url: str) -> str:
    """An image story (the API can't add link stickers; the story itself says where the link is)."""
    uid = ig_user_id()
    container = _api("POST", f"{uid}/media", media_type="STORIES", image_url=image_url)["id"]
    for _ in range(30):
        status = _api("GET", container, fields="status_code").get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram couldn't process the story ({status})")
        time.sleep(5)
    media_id = _api("POST", f"{uid}/media_publish", creation_id=container)["id"]
    return _api("GET", media_id, fields="permalink").get("permalink", media_id)


CAROUSEL_SIZE = 5


def post_carousel(posted: list):
    """Tue, Thu and Sat (or a reel day with no video): up to CAROUSEL_SIZE of this week's outfit looks
    as one carousel post, so 3 carousels cover all 14 (5 + 5 + 4). None if fewer than 2 looks are left."""
    from trends.weekly import LOOKS_FILE
    used = {i for p in posted if p.get("ok") and p.get("key", "").startswith("carousel:")
            for i in p["key"][len("carousel:"):].split(",")}
    looks = [lk for lk in _load(LOOKS_FILE, []) if lk["id"] not in used and Path(lk["image"]).exists()][:CAROUSEL_SIZE]
    if len(looks) < 2:
        return None
    urls = [f"{site.SITE_URL}/looks/{lk['id']}/pin.jpg" for lk in looks]
    try:
        if not all(requests.head(u, timeout=30).status_code == 200 for u in urls):
            print("[IG] The look images aren't on the website yet; posting a reel instead.")
            return None
    except requests.RequestException:
        return None
    nums = ", ".join(str(k) for k in range(1, len(looks) + 1))
    names = "\n".join(f"{k}. {lk['name']}" for k, lk in enumerate(looks, 1))
    caption = (f"{len(looks)} outfit ideas trending right now 😍\n\n{names}\n\n"
               f"Kaunsa look sabse best hai? {nums}? Comment karo 👇\n\n"
               f"Links chahiye? Comment 'LINK' likho, hum DM kar denge 💌\n"
               f"Save karo for later ✨\n\n"
               f"#OutfitIdeas #OutfitCombo #IndianFashion #BudgetFashion #OOTD #StyleInspo #AffordableFashion")
    caption = disclose(caption)
    key = "carousel:" + ",".join(lk["id"] for lk in looks)
    entry = {"key": key, "file": "carousel", "at": datetime.now(IST).isoformat(timespec="minutes")}
    try:
        uid = ig_user_id()
        children = [_api("POST", f"{uid}/media", image_url=u, is_carousel_item="true")["id"] for u in urls]
        container = _api("POST", f"{uid}/media", media_type="CAROUSEL", children=",".join(children), caption=caption)["id"]
        for _ in range(30):
            if _api("GET", container, fields="status_code").get("status_code") == "FINISHED":
                break
            time.sleep(5)
        media_id = _api("POST", f"{uid}/media_publish", creation_id=container)["id"]
        link = _api("GET", media_id, fields="permalink").get("permalink", media_id)
        entry.update(ok=True, link=link)
        print(f"[IG] Posted a carousel of {len(looks)} looks: {link}")
    except Exception as e:
        entry.update(ok=False, error=str(e)[:300])
        print(f"[IG] Carousel failed: {e}")
    posted.append(entry)
    POSTED_FILE.write_text(json.dumps(posted, ensure_ascii=False, indent=1), encoding="utf-8")
    commit_and_push(f"Instagram: {key}", [str(POSTED_FILE)])
    return 0 if entry["ok"] else 1


REEL_REFUSED = "2207085"  # Meta's "Generic Internal Error" on publishing a reel from the API


def hand_over(key: str, url: str, caption: str):
    """Instagram won't take the reel from the API: put the finished video and its caption in the run's
    summary so it can be posted by hand from a phone, then marked with the workflow's posted_link."""
    note = (f"## 📱 Post this reel by hand\n\nInstagram is refusing reels from the API (a problem on Meta's side; "
            f"carousels still post). Posting from the Instagram app works.\n\n"
            f"1. **Download the video:** {url}\n2. In Instagram, make a new reel with it: **no music**, and turn on "
            f"**Advanced settings → AI label**\n3. Paste this caption:\n\n```\n{caption}\n```\n\n"
            f"4. Then run **3 · Instagram reel** with **posted_link** = the reel's link, so it's marked as posted "
            f"(and goes to Pinterest as a video pin).\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(note)
    print(f"::warning::Instagram refused the reel from the API; post it by hand. Video: {url} "
          "(steps and caption in this run's summary)")


def mark_posted_by_hand(link: str) -> int:
    """The reel waiting to be posted by hand (the latest one Instagram refused) was posted from the app:
    record it like an API post, take it out of the inbox and queue its Pinterest video pin."""
    if not re.match(r"https://(www\.)?instagram\.com/(reel|p)/[\w-]+", link or ""):
        print("::error::posted_link should be the reel's Instagram link, like https://www.instagram.com/reel/ABC123/")
        return 1
    posted = _load(POSTED_FILE, [])
    done = {p["key"] for p in posted if p.get("ok") and p.get("key", "").startswith("reel-")}
    waiting = [p for p in posted if p.get("by_hand") == "needed" and p["key"] not in done]
    if not waiting:
        print("::error::No reel is waiting to be posted by hand.")
        return 1
    w = waiting[-1]
    key = w["key"]
    folder = INBOX / key
    shots = [f for f in folder.iterdir() if f.suffix.lower() in VIDEO_TYPES] if folder.exists() else []
    dest = Path("docs") / w["video"].split(f"{site.SITE_URL}/", 1)[1]
    from trends import video as tv, weekly
    if not dest.exists() and shots:  # the copy on the site was removed: make it again
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not tv.finish_voice(tv.upload_order(shots), str(dest)):
            shutil.copy2(shots[0], dest)
    posted.append({"key": key, "file": w.get("file", ""), "at": datetime.now(IST).isoformat(timespec="minutes"),
                   "ok": True, "link": link, "video": w["video"], "by_hand": "posted"})
    POSTED_FILE.write_text(json.dumps(posted, ensure_ascii=False, indent=1), encoding="utf-8")
    for f in shots:
        f.unlink(missing_ok=True)
    found, look = tv.find(key), weekly.find(key)
    if dest.exists():
        queue_video_pin(key, dest, found, look)
    if look:
        site.write_looks()
    commit_and_push(f"Instagram: {key} posted by hand", [str(POSTED_FILE), "inbox", "docs", str(VIDEO_PINS_FILE)])
    print(f"[IG] Marked {key} as posted: {link}")
    return 0


def main() -> int:
    if not os.getenv("IG_USER_ID") or not os.getenv("IG_ACCESS_TOKEN"):
        print("[IG] IG_USER_ID / IG_ACCESS_TOKEN not set; nothing posted.")
        return 0
    posted = _load(POSTED_FILE, [])
    now = datetime.now(IST)
    today = now.strftime("%Y-%m-%d")
    force = os.getenv("FORCE") == "1"
    # The evening window: GitHub can start a scheduled run hours late; a run after 11:30 PM must not
    # post (it would count as the next day's reel and push that one out), so it waits for tomorrow.
    if not force and not (18 <= now.hour and (now.hour, now.minute) <= (23, 30)):
        print(f"[IG] Outside the 6 - 11:30 PM IST posting window ({now:%H:%M}); the next evening run will post.")
        return 0
    if not force and any(p["ok"] and p.get("link") and p["at"].startswith(today) for p in posted):
        print("[IG] Already posted a reel today.")
        return 0
    if not force and any(p.get("by_hand") == "needed" and p["at"].startswith(today) for p in posted):
        print("[IG] Instagram refused today's reel from the API; it's waiting to be posted by hand "
              "(see the earlier run's summary). Not trying again today.")
        return 0
    # (a fresh checkout gives every file the same time, so this is effectively kit order: slug-1, slug-2...)
    videos = sorted((p for p in INBOX.glob("*/*") if p.suffix.lower() in VIDEO_TYPES),
                    key=lambda p: (p.stat().st_mtime, str(p))) if INBOX.exists() else []
    # a kit reel without the model's voice (or with it cut off) isn't posted: the owner was told to redo it
    from trends.weekly import reel_ok
    held = [v for v in videos if v.parent.name.startswith("reel-") and not reel_ok(v)]
    if held:
        print(f"[IG] Not posting {len(held)} reel(s) that failed the voice check: {[v.parent.name for v in held]}")
    videos = [v for v in videos if v not in held]
    # The week: carousels of outfit looks on Tue, Thu and Sat, reels on the other days. A day
    # without its kind of content posts the other kind; with neither, nothing goes out.
    if now.weekday() in (1, 3, 5) or not videos:
        r = post_carousel(posted)
        if r is not None:
            return r
    if not videos:  # only our own content goes out (no automatic template reels)
        print("[IG] Nothing to post: no reel uploaded and no outfit looks left for a carousel.",
              f"Make them from the kit: {site.SITE_URL}/dashboard/#content")
        return 0

    video = videos[0]
    key = video.parent.name
    slug, caption = caption_for(key)
    stamp = datetime.now(IST).strftime("%Y%m%d-%H%M")
    folder = (Path("docs") / slug if slug.startswith(("deals/", "looks/"))
              else Path("docs/ideas") / (slug or "videos"))
    dest = folder / f"ai-{key}-{stamp}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    from trends import video as tv, weekly
    found, look = tv.find(key), weekly.find(key)  # a product reel, or a weekly-kit look reel
    shots = [video]
    if found or look:  # a reel's shots (one or more clips in the same folder) are joined in upload order
        shots = tv.upload_order([f for f in video.parent.iterdir() if f.suffix.lower() in VIDEO_TYPES])
    # the clips as they are, joined smoothly, with their own sound (the model talking): no title text,
    # sticker, end card or music
    ok = tv.finish_voice(shots, str(dest))
    if not ok:
        shutil.copy2(video, dest)
    url = f"{site.SITE_URL}/{dest.relative_to('docs').as_posix()}"
    print(f"[IG] {video} -> {url}")

    if not deploy_site(f"Instagram video {key}") or not _wait_live(url, dest.stat().st_size):
        print("[IG] The video isn't on the website yet; will try again next run.")
        dest.unlink(missing_ok=True)
        return 1
    try:
        link = publish_reel(url, caption)
    except Exception as e:
        print(f"[IG] Posting failed: {e}")
        refused = REEL_REFUSED in str(e)  # Meta refuses reels from the API (since Nov 27 2026); by hand works
        posted.append({"key": key, "file": video.name, "at": datetime.now(IST).isoformat(timespec="minutes"),
                       "ok": False, "error": str(e)[:300], **({"by_hand": "needed", "video": url} if refused else {})})
        POSTED_FILE.write_text(json.dumps(posted, ensure_ascii=False, indent=1), encoding="utf-8")
        if refused:
            hand_over(key, url, caption)
        else:
            dest.unlink(missing_ok=True)  # the next try makes a fresh copy; don't leave unused videos on the site
        commit_and_push(f"Instagram: posting {key} failed", [str(POSTED_FILE), "docs"])
        # the reel stays in the inbox for the next run; meanwhile the day still gets a post
        if any(p["ok"] and p.get("link") and p["at"].startswith(today) for p in posted):
            return 1  # something already went out today: no extra carousel
        print("[IG] Posting a carousel instead, so today isn't empty")
        r = post_carousel(posted)
        if r is None:
            print("[IG] No outfit looks left for a carousel (make this week's look images from the kit)")
        return (0 if refused else 1) if r is None else r

    print(f"[IG] Posted: {link}")
    posted.append({"key": key, "file": video.name, "at": datetime.now(IST).isoformat(timespec="minutes"),
                   "ok": True, "link": link, "video": url})
    POSTED_FILE.write_text(json.dumps(posted, ensure_ascii=False, indent=1), encoding="utf-8")
    for f in shots:
        f.unlink(missing_ok=True)
    queue_video_pin(key, dest, found, look)
    if look:  # the look's page on the website shows its reel from the next deploy
        site.write_looks()
    commit_and_push(f"Instagram: posted {key}", [str(POSTED_FILE), "inbox", "docs", str(VIDEO_PINS_FILE)])
    return 0


VIDEO_PINS_FILE = Path("data/video_pins.json")


def queue_video_pin(key: str, video: Path, found, look):
    """A posted reel also goes to Pinterest as a video pin (trends/post.py posts it the next day it can)."""
    if look:
        g = "men" if look["gender"] == "men" else "women"
        pin = {"title": f"{look['name']} | Outfit idea for {g}"[:100],
               "description": (f"{look['name']}: the full look in motion, and every piece to shop. "
                               + ", ".join(f"{p['search'].rsplit(' ', 1)[0]} outfit {g}" for p in look["pieces"][:3])
                               + f". #OutfitIdeas #OutfitInspo #{g.title()}Fashion #IndianFashion")[:500],
               "link": f"{site.SITE_URL}/looks/{look['id']}/", "board": look["board"]}
    elif found:
        th, p, _ = found
        from trends.reel import short_label
        pin = {"title": f"{short_label(p['name'], p['brand'])} | {th['title']}"[:100],
               "description": (f"{th['title']}, trending in India: {short_label(p['name'], p['brand'])} on {p['store']}. "
                               f"Tap to see every pick. #IndianFashion #OutfitIdeas")[:500],
               "link": f"{site.SITE_URL}/ideas/{th['slug']}/", "board": th["board"]}
    else:
        return
    pins = _load(VIDEO_PINS_FILE, [])
    pins.append({"key": key, "video": video.as_posix(), "day": datetime.now(IST).strftime("%Y-%m-%d"), **pin})
    VIDEO_PINS_FILE.write_text(json.dumps(pins, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--posted" in sys.argv:
        sys.exit(mark_posted_by_hand(sys.argv[sys.argv.index("--posted") + 1].strip()))
    if "--check" in sys.argv:
        refresh_token()
        sys.exit(check())
    sys.exit(main())
