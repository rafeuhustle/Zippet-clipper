"""Autopilot: watch channels and clip them without anyone pasting links.

For each watched channel:
  * live clipping  - when the channel goes live, start live clipping (checked every 3 minutes)
  * new videos     - when a new upload or finished stream appears, run it through Long videos
                     (checked every 15 minutes). Videos that existed when you added the channel are skipped.
Supports YouTube, Kick and Twitch channel links.
"""
import json
import re
import subprocess
import threading
import time
import traceback

from . import db, vod

LIVE_EVERY = 180
VOD_EVERY = 900

db.ex("""CREATE TABLE IF NOT EXISTS watch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT, site TEXT, name TEXT,
    auto_live INTEGER DEFAULT 1, auto_vod INTEGER DEFAULT 1, clips INTEGER DEFAULT 6,
    seen TEXT DEFAULT '[]', primed INTEGER DEFAULT 0,
    live_checked REAL DEFAULT 0, vod_checked REAL DEFAULT 0,
    is_live INTEGER DEFAULT 0, last_error TEXT, created_at REAL
)""")

_start_live = None          # set by main: function(url) -> stream id or raises


def parse_channel(url):
    """Normalise a channel link. Returns (site, base_url, name) or raises ValueError."""
    u = url.strip()
    m = re.search(r"youtube\.com/(@[\w.\-]+|channel/[\w\-]+|c/[\w.\-]+|user/[\w.\-]+)", u)
    if m:
        handle = m.group(1)
        return "youtube", f"https://www.youtube.com/{handle}", handle.split("/")[-1].lstrip("@")
    m = re.search(r"kick\.com/([\w\-]+)", u)
    if m and m.group(1).lower() not in ("video", "videos"):
        return "kick", f"https://kick.com/{m.group(1).lower()}", m.group(1)
    m = re.search(r"twitch\.tv/([\w]+)", u)
    if m and m.group(1).lower() not in ("videos", "directory"):
        return "twitch", f"https://www.twitch.tv/{m.group(1).lower()}", m.group(1)
    raise ValueError("Paste a channel link, e.g. youtube.com/@name, kick.com/name or twitch.tv/name")


def _ytdlp_json(args, site, timeout=120):
    cmd = ["yt-dlp", "--no-warnings", "-J", "--skip-download", "--ignore-no-formats-error"]
    if site == "kick":
        cmd += ["--impersonate", "chrome"]
    p = subprocess.run(cmd + args, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError((p.stderr.strip().splitlines() or ["yt-dlp failed"])[-1][:200])
    return json.loads(p.stdout)


def check_live(w):
    """Return the live link to clip if the channel is live now, else None."""
    site, base = w["site"], w["url"]
    if site == "kick":
        from curl_cffi import requests as creq
        r = creq.get(f"https://kick.com/api/v2/channels/{base.rsplit('/', 1)[-1]}", impersonate="chrome", timeout=20)
        r.raise_for_status()
        return base if (r.json() or {}).get("livestream") else None
    target = base + "/live" if site == "youtube" else base
    try:
        info = _ytdlp_json([target], site, timeout=90)
    except RuntimeError as e:
        low = str(e).lower()
        if any(k in low for k in ("not currently live", "offline", "will begin", "premieres", "does not exist",
                                  "no video formats", "is not live")):
            return None
        raise
    if info.get("live_status") == "is_live" or info.get("is_live"):
        if site == "youtube" and info.get("id"):
            return f"https://www.youtube.com/watch?v={info['id']}"
        return base
    return None


def latest_videos(w, n=4):
    """[(id, url, title)] newest first: finished streams and uploads."""
    site, base = w["site"], w["url"]
    out = []
    if site == "kick":
        from curl_cffi import requests as creq
        slug = base.rsplit("/", 1)[-1]
        r = creq.get(f"https://kick.com/api/v2/channels/{slug}/videos", impersonate="chrome", timeout=20)
        r.raise_for_status()
        for v in (r.json() or [])[:n]:
            if v.get("is_live"):
                continue
            uuid = (v.get("video") or {}).get("uuid") or v.get("uuid")
            if uuid:
                out.append((uuid, f"https://kick.com/{slug}/videos/{uuid}", v.get("session_title") or ""))
        return out
    pages = [base + "/streams", base + "/videos"] if site == "youtube" else [base + "/videos?filter=archives&sort=time"]
    for page in pages:
        try:
            info = _ytdlp_json(["--flat-playlist", "--playlist-end", str(n), page], site, timeout=120)
        except RuntimeError:
            continue
        for e in (info.get("entries") or [])[:n]:
            vid = e.get("id")
            if not vid or e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            if e.get("duration") is not None and float(e["duration"]) < 60:
                continue                                    # Shorts and trailers: nothing to clip
            url = e.get("url") or ""
            if site == "youtube" or not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={vid}" if site == "youtube" else f"https://www.twitch.tv/videos/{vid.lstrip('v')}"
            out.append((vid, url, e.get("title") or ""))
    return out


def _tick():
    now = time.time()
    for w in db.q("SELECT * FROM watch"):
        try:
            if w["auto_live"] and now - (w["live_checked"] or 0) >= LIVE_EVERY:
                db.ex("UPDATE watch SET live_checked=? WHERE id=?", (now, w["id"]))
                link = check_live(w)
                db.ex("UPDATE watch SET is_live=?, last_error=NULL WHERE id=?", (1 if link else 0, w["id"]))
                if link and _start_live:
                    _start_live(link, w)
            if w["auto_vod"] and now - (w["vod_checked"] or 0) >= VOD_EVERY:
                db.ex("UPDATE watch SET vod_checked=? WHERE id=?", (now, w["id"]))
                vids = latest_videos(w)
                seen = set(json.loads(w["seen"] or "[]"))
                if not w["primed"]:
                    seen |= {v[0] for v in vids}            # don't clip the back catalogue
                    db.ex("UPDATE watch SET primed=1 WHERE id=?", (w["id"],))
                else:
                    for vid, url, _title in reversed(vids):
                        if vid not in seen:
                            vod.submit(url, int(w["clips"] or 6))
                            seen.add(vid)
                db.ex("UPDATE watch SET seen=?, last_error=NULL WHERE id=?",
                      (json.dumps(sorted(seen)[-200:]), w["id"]))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            db.ex("UPDATE watch SET last_error=? WHERE id=?", (str(e)[:300], w["id"]))


def _loop():
    while True:
        try:
            _tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(30)


def start(start_live_fn):
    global _start_live
    _start_live = start_live_fn
    threading.Thread(target=_loop, daemon=True).start()


def add(url, auto_live=True, auto_vod=True, clips=6):
    site, base, name = parse_channel(url)
    if db.q("SELECT id FROM watch WHERE url=?", (base,), one=True):
        raise ValueError("This channel is already on Autopilot")
    return db.ex("INSERT INTO watch (url, site, name, auto_live, auto_vod, clips, created_at) VALUES (?,?,?,?,?,?,?)",
                 (base, site, name, int(auto_live), int(auto_vod), int(clips), time.time()))
