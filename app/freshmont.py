"""Fresh montage: "IShowSpeed, last 3 days" -> Zippet goes online, finds that streamer's new streams
and uploads (YouTube, Twitch, Kick), clips them with the long-video clipper, then makes the montage
from the best of those new clips (plus any clips of them you already have from that time).

It runs in the background; the Montages page shows each step. Videos Zippet already clipped are not
downloaded again: their clips are reused.
"""
import json
import re
import threading
import time
import traceback
from datetime import datetime, timezone

from . import autopilot, db, montage, vod

MAX_VIDEOS = 8                 # per request, so one click never queues a week of downloads
MAX_PER_CHANNEL = 5

db.ex("""CREATE TABLE IF NOT EXISTS fresh (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    params TEXT, status TEXT, step TEXT, job_ids TEXT DEFAULT '[]', montage_id INTEGER,
    error TEXT, created_at REAL, finished_at REAL
)""")


# ---------------------------------------------------------------- which channel
def resolve(who):
    """'ishowspeed', '@IShowSpeed', 'kick.com/x' or a saved Autopilot streamer -> [(site, base_url, name)]."""
    who = (who or "").strip()
    if not who:
        raise ValueError("Type a streamer or paste their channel link")
    if "/" in who or "." in who:
        return [autopilot.parse_channel(who if who.startswith("http") else "https://" + who)]
    key = who.lstrip("@").lower()
    saved = [w for w in db.q("SELECT site, url, name FROM watch")
             if (w["name"] or "").lower().lstrip("@") == key or w["url"].lower().rstrip("/").endswith("/" + key)
             or w["url"].lower().endswith("/@" + key)]
    if saved:                                        # every platform you saved them on
        return [(w["site"], w["url"], w["name"]) for w in saved]
    if not re.fullmatch(r"[\w.\-]{2,40}", key):
        raise ValueError("Type the streamer's handle (like ishowspeed) or paste their channel link")
    return [("youtube", f"https://www.youtube.com/@{key}", key)]


# ---------------------------------------------------------------- what's new
def _ts(e):
    for k in ("timestamp", "release_timestamp"):
        if e.get(k):
            return float(e[k])
    d = e.get("upload_date")
    if d and re.fullmatch(r"\d{8}", str(d)):
        return datetime.strptime(str(d), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()
    return None


def recent_videos(site, base, days, limit=MAX_PER_CHANNEL):
    """[(url, title, when)] newest first, finished streams and long uploads from the last `days`."""
    cutoff = time.time() - float(days) * 86400 - 6 * 3600     # a little slack for time zones
    out = []
    if site == "kick":
        from curl_cffi import requests as creq
        slug = base.rsplit("/", 1)[-1]
        r = creq.get(f"https://kick.com/api/v2/channels/{slug}/videos", impersonate="chrome", timeout=30)
        r.raise_for_status()
        for v in r.json() or []:
            if v.get("is_live"):
                continue
            when = None
            raw = v.get("start_time") or v.get("created_at")
            if raw:
                try:
                    when = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace(" ", "T"))
                    when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
                except ValueError:
                    when = None
            if when and when < cutoff:
                continue
            uuid = (v.get("video") or {}).get("uuid") or v.get("uuid")
            if uuid:
                out.append((f"https://kick.com/{slug}/videos/{uuid}", v.get("session_title") or "", when))
        return out[:limit]
    pages = [base + "/streams", base + "/videos"] if site == "youtube" else [base + "/videos?filter=archives&sort=time"]
    seen = set()
    for page in pages:
        try:
            info = autopilot._ytdlp_json(["--flat-playlist", "--playlist-end", "12", page], site, timeout=150)
        except RuntimeError:
            continue
        for e in info.get("entries") or []:
            vid = e.get("id")
            if not vid or vid in seen or e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            if e.get("duration") is not None and float(e["duration"]) < 60:
                continue                                   # Shorts: nothing to clip
            url = e.get("url") or ""
            if site == "youtube" or not url.startswith("http"):
                url = (f"https://www.youtube.com/watch?v={vid}" if site == "youtube"
                       else f"https://www.twitch.tv/videos/{vid.lstrip('v')}")
            when = _ts(e)
            if when is None:                               # flat lists often have no date: ask for it
                try:
                    full = autopilot._ytdlp_json([url], site, timeout=120)
                    when = _ts(full)
                    if full.get("duration") and float(full["duration"]) < 60:
                        continue
                except RuntimeError:
                    continue
            if when is not None and when < cutoff:
                break                                      # lists are newest first: the rest is older
            seen.add(vid)
            out.append((url, e.get("title") or "", when))
            if len(out) >= limit:
                break
    out.sort(key=lambda v: -(v[2] or 0))
    return out[:limit]


# ---------------------------------------------------------------- the job
def _set(fid, **kw):
    cols = ", ".join(f"{k}=?" for k in kw)
    db.ex(f"UPDATE fresh SET {cols} WHERE id=?", (*kw.values(), fid))


def start(params):
    """params: who, days, clips_per_video, plus the montage options (topic, style, format, count...)."""
    chans = resolve(params.get("who"))
    fid = db.ex("INSERT INTO fresh (params, status, step, created_at) VALUES (?, 'finding', ?, ?)",
                (json.dumps({**params, "_chans": chans}), "Looking for new videos", time.time()))
    threading.Thread(target=_run, args=(fid,), daemon=True).start()
    return fid


def _run(fid):
    row = db.q("SELECT * FROM fresh WHERE id=?", (fid,), one=True)
    p = json.loads(row["params"])
    try:
        days = max(1, min(14, float(p.get("days") or 3)))
        vids = []
        for site, base, name in p["_chans"]:
            _set(fid, step=f"Looking for {name}'s videos from the last {int(days)} day(s) on {site.title()}")
            try:
                vids += [(site, *v) for v in recent_videos(site, base, days)]
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                _set(fid, step=f"Couldn't read {name} on {site.title()}: {str(e)[:120]}")
        vids.sort(key=lambda v: -(v[3] or 0))
        vids = vids[:MAX_VIDEOS]
        if not vids:
            raise RuntimeError(f"No new streams or videos found from the last {int(days)} day(s)")
        # clip each video (reuse ones Zippet already did)
        job_ids = []
        per = max(3, min(30, int(p.get("clips_per_video") or 6)))
        for site, url, _title, _when in vids:
            old = db.q("SELECT id, status FROM jobs WHERE url=? AND status IN ('done','queued','analyzing','clipping') "
                       "ORDER BY id DESC", (url,), one=True)
            job_ids.append(old["id"] if old else vod.submit(url, per, site=site))
        _set(fid, status="clipping", job_ids=json.dumps(job_ids),
             step=f"Clipping {len(job_ids)} video(s), this can take a while")
        while True:                                    # wait for the long-video clipper
            jobs = db.q(f"SELECT id, status, step, title FROM jobs WHERE id IN ({','.join('?' * len(job_ids))})",
                        tuple(job_ids))
            busy = [j for j in jobs if j["status"] in ("queued", "analyzing", "clipping")]
            done = len(jobs) - len(busy)
            if not busy:
                break
            cur = next((j for j in busy if j["status"] != "queued"), busy[0])
            _set(fid, step=f"Clipping video {done + 1} of {len(jobs)}: {(cur['title'] or '')[:60]} "
                           f"({cur['step'] or 'waiting'})")
            if db.q("SELECT status FROM fresh WHERE id=?", (fid,), one=True)["status"] == "cancelled":
                for j in busy:
                    vod.cancel(j["id"])
                return
            time.sleep(15)
        # the montage, from these new clips (+ clips you already have of them from this time)
        names = {n.lower().lstrip("@") for _s, _b, n in p["_chans"]}
        new_ids = [c["id"] for c in db.q(
            f"SELECT id FROM clips WHERE job_id IN ({','.join('?' * len(job_ids))})", tuple(job_ids))]
        since = time.time() - days * 86400
        chans_of_new = {(c["channel"] or "").lower() for c in db.q(
            f"SELECT channel FROM clips WHERE id IN ({','.join('?' * len(new_ids))})", tuple(new_ids))} if new_ids else set()
        old_ids = [c["id"] for c in db.q("SELECT id, channel FROM clips WHERE created_at>?", (since,))
                   if (c["channel"] or "").lower() in chans_of_new | names]
        pool = sorted(set(new_ids) | set(old_ids))
        if len(pool) < 2:
            raise RuntimeError("The videos gave fewer than 2 good clips, so there's nothing to rank")
        _set(fid, status="montage", step=f"Making the montage from {len(pool)} clips")
        mp = {k: v for k, v in p.items() if not k.startswith("_") and k not in ("who", "clips_per_video")}
        mp["pool"] = pool
        mp["days"] = 90
        mid = montage.build(mp)
        _set(fid, montage_id=mid, step="Building the montage")
        while True:
            c = db.q("SELECT status, note FROM clips WHERE id=?", (mid,), one=True)
            if not c or c["status"] != "rendering":
                break
            _set(fid, step=c["note"] or "Building the montage")
            time.sleep(10)
        ok = c and c["status"] != "failed"
        _set(fid, status="done" if ok else "failed", finished_at=time.time(),
             step="Montage ready in Clips" if ok else "Montage failed", error=None if ok else (c or {}).get("note"))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _set(fid, status="failed", error=str(e)[:400], step="Stopped", finished_at=time.time())


def cancel(fid):
    _set(fid, status="cancelled", step="Cancelled", finished_at=time.time())


def recent(n=8):
    rows = db.q("SELECT * FROM fresh ORDER BY id DESC LIMIT ?", (n,))
    out = []
    for r in rows:
        p = json.loads(r["params"] or "{}")
        out.append({"id": r["id"], "who": p.get("who"), "days": p.get("days"), "topic": p.get("topic"),
                    "status": r["status"], "step": r["step"], "error": r["error"], "montage_id": r["montage_id"],
                    "created_at": r["created_at"]})
    return out


def startup():
    db.ex("UPDATE fresh SET status='failed', error='App restarted - start it again' "
          "WHERE status IN ('finding','clipping','montage')")
