"""Uploaders: Instagram Reels, Facebook Page Reels, YouTube Shorts, TikTok, and file export."""
import json
import os
import re
import shutil
import time

import requests

from . import config, llm
from .config import DATA_DIR

YT_TOKEN = os.path.join(DATA_DIR, "youtube_token.json")
YT_CLIENT = os.path.join(DATA_DIR, "youtube_client_secret.json")
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]


class PostError(Exception):
    pass


def _graph(s):
    return f"https://graph.facebook.com/{s['meta']['graph_version']}"


def _check(r):
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:300]}
    if r.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
        err = data.get("error") if isinstance(data, dict) else data
        if isinstance(err, dict):
            err = err.get("message") or json.dumps(err)
        raise PostError(f"HTTP {r.status_code}: {err}")
    return data


# ---------------- Meta (Instagram + Facebook) ----------------
def _pages_from_granular_scopes(g, app_id, app_secret, user_token):
    """Pages shared through Facebook Login for Business / business portfolios may not appear in
    /me/accounts. The token's granular scopes still list their IDs, so fetch each Page directly."""
    try:
        r = requests.get(f"{g}/debug_token", params={
            "input_token": user_token, "access_token": f"{app_id}|{app_secret}"}, timeout=30)
        scopes = _check(r).get("data", {}).get("granular_scopes", [])
    except PostError:
        return []
    ids = []
    for sc in scopes:
        if sc.get("scope", "").startswith("pages_"):
            for t in sc.get("target_ids") or []:
                if t not in ids:
                    ids.append(t)
    pages = []
    for pid in ids:
        try:
            r = requests.get(f"{g}/{pid}", params={
                "fields": "id,name,access_token,instagram_business_account{id,username}",
                "access_token": user_token}, timeout=30)
            p = _check(r)
            if p.get("access_token"):
                pages.append(p)
        except PostError:
            continue
    return pages


def meta_connect(app_id, app_secret, user_token, page_hint=""):
    """Exchange a short-lived user token for a long-lived one, then find the Page + IG account."""
    s = config.get()
    g = _graph(s)
    r = requests.get(f"{g}/oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": app_id, "client_secret": app_secret,
        "fb_exchange_token": user_token}, timeout=30)
    long_user = _check(r)["access_token"]
    r = requests.get(f"{g}/me/accounts", params={
        "fields": "id,name,access_token,instagram_business_account{id,username}",
        "access_token": long_user, "limit": 100}, timeout=30)
    pages = _check(r).get("data", [])
    if not pages:
        pages = _pages_from_granular_scopes(g, app_id, app_secret, long_user)
    if not pages:
        raise PostError("No Facebook Pages found for this login. In Graph API Explorer click Generate Access "
                        "Token again, choose 'Edit previous settings', tick your Page AND your Instagram "
                        "account, and make sure pages_show_list is in the permissions.")
    page = pages[0]
    if page_hint:
        for p in pages:
            if page_hint.lower() in (p["name"].lower(), p["id"]):
                page = p
    ig = page.get("instagram_business_account") or {}
    config.update({"meta": {"app_id": app_id, "app_secret": app_secret, "page_id": page["id"],
                            "page_name": page["name"], "page_token": page["access_token"],
                            "ig_user_id": ig.get("id", ""), "ig_username": ig.get("username", "")}})
    return {"page": page["name"], "instagram": ig.get("username") or "(no Instagram linked to this Page)",
            "pages_found": [p["name"] for p in pages]}


def post_instagram(clip, s):
    m = s["meta"]
    if not (m["ig_user_id"] and m["page_token"]):
        raise PostError("Instagram not connected (Settings → Connections)")
    g, tok = _graph(s), m["page_token"]
    size = os.path.getsize(clip["path"])
    r = requests.post(f"{g}/{m['ig_user_id']}/media", data={
        "media_type": "REELS", "upload_type": "resumable", "share_to_feed": "true",
        "caption": llm.build_caption(clip, s, "instagram"), "access_token": tok}, timeout=60)
    res = _check(r)
    cid = res["id"]
    up_url = res.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{m['graph_version']}/{cid}"
    with open(clip["path"], "rb") as f:
        r = requests.post(up_url,
                          headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)},
                          data=f, timeout=600)
    _check(r)
    for _ in range(90):                         # wait up to ~7.5 min for processing
        time.sleep(5)
        st = _check(requests.get(f"{g}/{cid}", params={"fields": "status_code,status",
                                                       "access_token": tok}, timeout=30))
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise PostError(f"Instagram processing failed: {st.get('status')}")
    else:
        raise PostError("Instagram processing timed out")
    r = requests.post(f"{g}/{m['ig_user_id']}/media_publish",
                      data={"creation_id": cid, "access_token": tok}, timeout=60)
    return _check(r)["id"]


def post_facebook(clip, s):
    m = s["meta"]
    if not (m["page_id"] and m["page_token"]):
        raise PostError("Facebook Page not connected (Settings → Connections)")
    g, tok = _graph(s), m["page_token"]
    size = os.path.getsize(clip["path"])
    start = _check(requests.post(f"{g}/{m['page_id']}/video_reels",
                                 data={"upload_phase": "start", "access_token": tok}, timeout=60))
    vid = start["video_id"]
    url = start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{m['graph_version']}/{vid}"
    with open(clip["path"], "rb") as f:
        _check(requests.post(url, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                           "file_size": str(size)}, data=f, timeout=600))
    _check(requests.post(f"{g}/{m['page_id']}/video_reels", data={
        "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
        "description": llm.build_caption(clip, s, "facebook"), "access_token": tok}, timeout=60))
    return vid


# ---------------- YouTube ----------------
_flows = {}


def yt_token_path(account="main"):
    """One OAuth token per YouTube channel. 'main' is the original single-account file."""
    slug = re.sub(r"[^a-z0-9]+", "-", (account or "main").lower()).strip("-") or "main"
    return YT_TOKEN if slug == "main" else os.path.join(DATA_DIR, f"youtube_token_{slug}.json")


def yt_accounts(s=None):
    """[{name, streamers, title, connected}] - 'main' first."""
    s = s or config.get()
    meta = dict(s.get("youtube_accounts") or {})
    meta.setdefault("main", {"streamers": [], "title": ""})
    out = []
    for name, m in sorted(meta.items(), key=lambda kv: (kv[0] != "main", kv[0])):
        out.append({"name": name, "streamers": m.get("streamers") or [], "title": m.get("title") or "",
                    "connected": os.path.exists(yt_token_path(name))})
    return out


def yt_account_for(clip, s):
    """Which YouTube channel a clip goes to: the one that lists its streamer, else main, else any."""
    ch = (clip.get("channel") or "").strip().lower()
    accs = [a for a in yt_accounts(s) if a["connected"]]
    for a in accs:
        if ch and ch in [x.strip().lower() for x in a["streamers"]]:
            return a["name"]
    for a in accs:
        if a["name"] == "main" or not a["streamers"]:
            return a["name"]
    return accs[0]["name"] if accs else "main"


def youtube_auth_url(redirect_uri, account="main"):
    from google_auth_oauthlib.flow import Flow
    if not os.path.exists(YT_CLIENT):
        raise PostError("Paste your Google OAuth client JSON first")
    flow = Flow.from_client_secrets_file(YT_CLIENT, scopes=YT_SCOPES, redirect_uri=redirect_uri)
    url, state = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="true")
    _flows[state] = (flow, account or "main")
    return url


def youtube_finish(state, full_url):
    got = _flows.pop(state, None)
    if not got:
        raise PostError("Login session expired, click Connect YouTube again")
    flow, account = got
    flow.fetch_token(authorization_response=full_url)
    with open(yt_token_path(account), "w") as f:
        f.write(flow.credentials.to_json())
    title = ""
    try:
        from googleapiclient.discovery import build
        yt = build("youtube", "v3", credentials=flow.credentials, cache_discovery=False)
        items = yt.channels().list(part="snippet", mine=True).execute().get("items") or []
        title = items[0]["snippet"]["title"] if items else ""
    except Exception:  # noqa: BLE001
        pass
    accs = dict(config.get().get("youtube_accounts") or {})
    accs[account] = {**accs.get(account, {"streamers": []}), "title": title}
    config.set_key("youtube_accounts", accs)
    config.update({"youtube": {"connected": True}})


def _yt_creds(account):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    path = yt_token_path(account)
    if not os.path.exists(path):
        raise PostError("YouTube not connected (Settings → Connections)")
    creds = Credentials.from_authorized_user_file(path)      # keep the scopes it was granted
    if not creds.valid:
        creds.refresh(Request())
        with open(path, "w") as f:
            f.write(creds.to_json())
    return creds


def post_youtube(clip, s):
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    creds = _yt_creds(yt_account_for(clip, s))
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    title = (clip["title"] or "Stream moment")
    if clip.get("aspect") == "16:9":             # a montage video, not a Short
        title = title.replace("#shorts", "").replace("#Shorts", "").strip()[:100]
    else:
        title = (title[:90] + " #shorts") if "#shorts" not in title.lower() else title[:100]
    tags = [t for t in (clip.get("hashtags") or "").split() if t][:10]
    body = {"snippet": {"title": title, "description": llm.build_caption(clip, s, "youtube"),
                        "tags": tags, "categoryId": s["youtube"]["category_id"]},
            "status": {"privacyStatus": s["youtube"]["privacy"], "selfDeclaredMadeForKids": False}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(clip["path"], mimetype="video/mp4",
                                                        chunksize=8 * 1024 * 1024, resumable=True))
    resp = None
    while resp is None:
        _status, resp = req.next_chunk()
    return resp["id"]


# ---------------- TikTok ----------------
def _tiktok_json(r):
    """TikTok always returns an 'error' object; code 'ok' means success."""
    try:
        d = r.json()
    except ValueError:
        raise PostError(f"TikTok HTTP {r.status_code}: {r.text[:200]}")
    err = d.get("error") or {}
    if r.status_code >= 400 or (isinstance(err, dict) and err.get("code") not in (None, "", "ok")):
        raise PostError(f"TikTok: {err.get('code')} {err.get('message', '')}" if isinstance(err, dict) else str(d))
    return d


def _tiktok_token(s):
    t = s["tiktok"]
    if not t["access_token"]:
        raise PostError("TikTok not connected (Settings → Connections)")
    if t["refresh_token"] and t["expires_at"] and time.time() > t["expires_at"] - 300:
        r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", data={
            "client_key": t["client_key"], "client_secret": t["client_secret"],
            "grant_type": "refresh_token", "refresh_token": t["refresh_token"]}, timeout=30)
        d = r.json()
        if "access_token" not in d:
            raise PostError(f"TikTok token refresh failed: {d}")
        config.update({"tiktok": {"access_token": d["access_token"],
                                  "refresh_token": d.get("refresh_token", t["refresh_token"]),
                                  "expires_at": time.time() + int(d.get("expires_in", 86400))}})
        return d["access_token"]
    return t["access_token"]


def post_tiktok(clip, s):
    tok = _tiktok_token(s)
    size = os.path.getsize(clip["path"])
    r = requests.post("https://open.tiktokapis.com/v2/post/publish/video/init/",
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"},
                      json={"post_info": {"title": llm.build_caption(clip, s, "tiktok")[:2000],
                                          "privacy_level": s["tiktok"]["privacy_level"],
                                          "disable_comment": False, "disable_duet": False, "disable_stitch": False},
                            "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                            "chunk_size": size, "total_chunk_count": 1}}, timeout=60)
    d = _tiktok_json(r)
    data = d["data"]
    with open(clip["path"], "rb") as f:
        up = requests.put(data["upload_url"], data=f, timeout=600, headers={
            "Content-Type": "video/mp4", "Content-Length": str(size),
            "Content-Range": f"bytes 0-{size - 1}/{size}"})
    if up.status_code >= 400:
        raise PostError(f"TikTok upload HTTP {up.status_code}: {up.text[:200]}")
    return data["publish_id"]


# ---------------- X (Twitter) ----------------
X_API = "https://api.x.com"


def _oauth1(method, url, s, params=None):
    """OAuth 1.0a user-context header (keys from your own X developer app)."""
    import base64
    import hashlib
    import hmac
    import secrets
    from urllib.parse import quote
    k = s["x"]
    oauth = {"oauth_consumer_key": k["api_key"], "oauth_nonce": secrets.token_hex(16),
             "oauth_signature_method": "HMAC-SHA1", "oauth_timestamp": str(int(time.time())),
             "oauth_token": k["access_token"], "oauth_version": "1.0"}
    allp = {**(params or {}), **oauth}
    enc = lambda v: quote(str(v), safe="~")  # noqa: E731
    base = "&".join([method.upper(), enc(url), enc("&".join(f"{enc(a)}={enc(b)}" for a, b in sorted(allp.items())))])
    key = f"{enc(k['api_secret'])}&{enc(k['access_secret'])}".encode()
    oauth["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{enc(a)}="{enc(b)}"' for a, b in sorted(oauth.items()))


def _x(method, path, s, **kw):
    url = X_API + path
    r = requests.request(method, url, headers={"Authorization": _oauth1(method, url, s, kw.pop("sign", None)),
                                               **kw.pop("headers", {})}, timeout=kw.pop("timeout", 120), **kw)
    if r.status_code >= 400:
        raise PostError(f"X HTTP {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else {}


def post_x(clip, s):
    """Chunked v2 media upload (initialize / append / finalize / status), then the post."""
    size = os.path.getsize(clip["path"])
    init = _x("POST", "/2/media/upload/initialize", s,
              json={"media_type": "video/mp4", "total_bytes": size, "media_category": "tweet_video"})
    mid = (init.get("data") or {}).get("id")
    if not mid:
        raise PostError(f"X did not start the upload: {str(init)[:200]}")
    with open(clip["path"], "rb") as f:
        i = 0
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            _x("POST", f"/2/media/upload/{mid}/append", s, files={"media": ("clip.mp4", chunk, "video/mp4")},
               data={"segment_index": str(i)}, timeout=300)
            i += 1
    fin = (_x("POST", f"/2/media/upload/{mid}/finalize", s).get("data") or {})
    info = fin.get("processing_info")
    for _ in range(60):
        if not info or info.get("state") in ("succeeded", None):
            break
        if info.get("state") == "failed":
            raise PostError(f"X could not process the video: {info.get('error', {})}")
        time.sleep(max(2, int(info.get("check_after_secs", 5))))
        st = _x("GET", "/2/media/upload", s, params={"command": "STATUS", "media_id": mid},
                sign={"command": "STATUS", "media_id": mid})
        info = (st.get("data") or {}).get("processing_info")
    tags = [t if t.startswith("#") else "#" + t for t in (s["hashtags"].split() + (clip.get("hashtags") or "").split())]
    seen, short = set(), []
    for t in tags:
        if t.lower() not in seen:
            seen.add(t.lower())
            short.append(t)
    credit = f"\n\n\U0001F3A5 {clip.get('channel')}" if s.get("credit_streamer", True) and clip.get("channel") else ""
    body = (clip.get("title") or clip.get("caption") or "")[:200] + credit
    fit = []
    for t in short[:4]:
        if len(body) + len(" ".join(fit + [t])) + 1 <= 275:
            fit.append(t)
    if fit:
        body += "\n" + " ".join(fit)
    out = _x("POST", "/2/tweets", s, json={"text": body, "media": {"media_ids": [mid]}})
    return (out.get("data") or {}).get("id")


# ---------------- Export (manual posting) ----------------
def export(clip, s, platform):
    """Manual posting: nothing is copied any more. You download the clip from its card and post it
    yourself; this only records that the clip is yours to post on that platform."""
    return "downloaded"


def export_files(clip, s, platform):
    """Old behaviour (copy the mp4 + a caption .txt into data/exports/<platform>), kept for reference."""
    folder = os.path.join(DATA_DIR, "exports", platform)
    os.makedirs(folder, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", clip["title"] or "clip").strip("-")[:50]
    base = os.path.join(folder, f"{time.strftime('%Y%m%d-%H%M')}_{clip['id']}_{slug}")
    shutil.copy2(clip["path"], base + ".mp4")
    title = clip["title"] or ""
    if platform == "youtube" and "#shorts" not in title.lower() and clip.get("aspect") != "16:9":
        title = title[:90] + " #shorts"
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write(f"TITLE:\n{title}\n\nDESCRIPTION / CAPTION:\n{llm.build_caption(clip, s, platform)}\n")
    return base + ".mp4"


def fetch_stats(platform, remote_id, s):
    """Views/likes/comments for a published post. Returns a dict or None (best effort)."""
    try:
        if platform == "instagram":
            m = s["meta"]
            d = _check(requests.get(f"{_graph(s)}/{remote_id}", params={
                "fields": "like_count,comments_count,permalink", "access_token": m["page_token"]}, timeout=20))
            out = {"likes": d.get("like_count"), "comments": d.get("comments_count"), "url": d.get("permalink")}
            try:
                ins = _check(requests.get(f"{_graph(s)}/{remote_id}/insights", params={
                    "metric": "views", "access_token": m["page_token"]}, timeout=20))
                out["views"] = ins["data"][0]["values"][0]["value"]
            except Exception:  # noqa: BLE001  (needs the instagram_manage_insights permission)
                pass
            return out
        if platform == "facebook":
            m = s["meta"]
            d = _check(requests.get(f"{_graph(s)}/{remote_id}", params={
                "fields": "permalink_url,likes.summary(true),comments.summary(true)",
                "access_token": m["page_token"]}, timeout=20))
            return {"likes": ((d.get("likes") or {}).get("summary") or {}).get("total_count"),
                    "comments": ((d.get("comments") or {}).get("summary") or {}).get("total_count"),
                    "url": ("https://www.facebook.com" + d["permalink_url"]) if str(d.get("permalink_url", "")).startswith("/")
                    else d.get("permalink_url")}
        accs = [a["name"] for a in yt_accounts(s) if a["connected"]] if platform == "youtube" else []
        if platform == "youtube" and accs:
            from googleapiclient.discovery import build
            creds = _yt_creds(accs[0])                # view counts are public: any connected channel works
            yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
            items = yt.videos().list(part="statistics", id=remote_id).execute().get("items") or []
            if items:
                st = items[0]["statistics"]
                return {"views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                        "comments": int(st.get("commentCount", 0)), "url": f"https://youtube.com/shorts/{remote_id}"}
    except Exception:  # noqa: BLE001
        return None
    return None


def is_connected(platform, s):
    if platform == "instagram":
        return bool(s["meta"]["ig_user_id"] and s["meta"]["page_token"])
    if platform == "facebook":
        return bool(s["meta"]["page_id"] and s["meta"]["page_token"])
    if platform == "youtube":
        return any(a["connected"] for a in yt_accounts(s))
    if platform == "tiktok":
        return bool(s["tiktok"]["access_token"])
    if platform == "x":
        return all((s.get("x") or {}).get(k) for k in ("api_key", "api_secret", "access_token", "access_secret"))
    return False


UPLOADERS = {"instagram": post_instagram, "facebook": post_facebook,
             "youtube": post_youtube, "tiktok": post_tiktok, "x": post_x}
