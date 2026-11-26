"""Decides what gets posted where and when: daily caps, gradual ramp-up, spacing, best clips first."""
import threading
import time
import traceback

from . import config, db, platforms
from .config import PLATFORMS

_busy = set()
_busy_lock = threading.Lock()


def daily_cap(platform, s):
    r = s["ramp"]
    if not r["enabled"]:
        return int(r["max"])
    first = db.q("SELECT MIN(created_at) AS t FROM posts WHERE platform=? AND status='posted'",
                 (platform,), one=True)
    days = (time.time() - first["t"]) / 86400 if first and first["t"] else 0
    return int(min(r["max"], r["start"] + int(days // 7) * r["step"]))


def posted_last_24h(platform):
    row = db.q("SELECT COUNT(*) AS n FROM posts WHERE platform=? AND status='posted' AND created_at>?",
               (platform, time.time() - 86400), one=True)
    return row["n"]


def _already(clip_id, platform):
    return db.q("SELECT id FROM posts WHERE clip_id=? AND platform=? AND status IN "
                "('posted','exported','uploading','scheduled')", (clip_id, platform), one=True) is not None


def post_one(clip_id, platform, manual=False, scheduled_pid=None):
    key = (clip_id, platform)
    with _busy_lock:
        if key in _busy:
            return
        _busy.add(key)
    try:
        s = config.get()
        clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
        if not clip or not clip["path"]:
            return
        if scheduled_pid:
            pid = scheduled_pid
            db.ex("UPDATE posts SET status='uploading', created_at=? WHERE id=?", (time.time(), pid))
        else:
            if _already(clip_id, platform):
                return
            pid = db.ex("INSERT INTO posts (clip_id, platform, status, created_at) VALUES (?,?,?,?)",
                        (clip_id, platform, "uploading", time.time()))
        mode = s["platforms"][platform]["mode"]
        try:
            if mode == "export":
                ref = platforms.export(clip, s, platform)
                db.ex("UPDATE posts SET status='exported', remote_id=? WHERE id=?", (ref, pid))
            else:
                rid = platforms.UPLOADERS[platform](clip, s)
                db.ex("UPDATE posts SET status='posted', remote_id=? WHERE id=?", (str(rid), pid))
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, platforms.PostError):
                traceback.print_exc()
            db.ex("UPDATE posts SET status='failed', error=? WHERE id=?", (str(e)[:500], pid))
    finally:
        with _busy_lock:
            _busy.discard(key)


def _candidates(platform, s):
    rows = db.q("SELECT * FROM clips WHERE status='ready' AND created_at>? ORDER BY score DESC, created_at DESC",
                (time.time() - s["max_clip_age_hours"] * 3600,))
    out = []
    for c in rows:
        if _already(c["id"], platform):
            continue
        failed = db.q("SELECT COUNT(*) AS n FROM posts WHERE clip_id=? AND platform=? AND status='failed'",
                      (c["id"], platform), one=True)["n"]
        if failed >= 2:          # give up after two failed tries; "Post now" button can retry
            continue
        if c.get("aspect") == "16:9" and platform != "youtube":
            continue             # a widescreen montage is a YouTube video, not a Short/Reel/TikTok
        out.append(c)
    try:                         # best first: viral score x what has worked on your channel
        from . import insights
        data = insights.compute()
        out.sort(key=lambda c: -insights.predicted(c, data))
    except Exception:  # noqa: BLE001
        pass
    return out


def run_scheduled():
    """Send out posts whose scheduled time has come (paused posting holds them)."""
    for p in db.q("SELECT * FROM posts WHERE status='scheduled' AND scheduled_at<=?", (time.time(),)):
        threading.Thread(target=post_one, args=(p["clip_id"], p["platform"], True, p["id"]), daemon=True).start()


def schedule(clip_id, platform, at):
    db.ex("DELETE FROM posts WHERE clip_id=? AND platform=? AND status IN ('scheduled','failed')", (clip_id, platform))
    if _already(clip_id, platform):
        return False
    db.ex("INSERT INTO posts (clip_id, platform, status, created_at, scheduled_at) VALUES (?,?, 'scheduled', ?, ?)",
          (clip_id, platform, time.time(), float(at)))
    return True


def tick():
    s = config.get()
    if s["paused"]:
        return
    run_scheduled()
    for p in PLATFORMS:
        ps = s["platforms"][p]
        if not ps["enabled"]:
            continue
        cands = _candidates(p, s)
        if not cands:
            continue
        if ps["mode"] == "export":
            continue                              # you post these yourself: nothing to do automatically
        if not platforms.is_connected(p, s):      # wait until the account is connected
            continue
        if posted_last_24h(p) >= daily_cap(p, s):
            continue
        last = db.q("SELECT MAX(created_at) AS t FROM posts WHERE platform=? AND status IN ('posted','uploading')",
                    (p,), one=True)
        if last and last["t"] and time.time() - last["t"] < s["gap_minutes"] * 60:
            continue
        threading.Thread(target=post_one, args=(cands[0]["id"], p), daemon=True).start()


def refresh_stats(max_age_days=14):
    """Pull views/likes/comments for recent posts (Instagram, Facebook, YouTube)."""
    s = config.get()
    rows = db.q("SELECT * FROM posts WHERE status='posted' AND remote_id IS NOT NULL AND created_at>? "
                "AND platform IN ('instagram','facebook','youtube')", (time.time() - max_age_days * 86400,))
    for p in rows:
        st = platforms.fetch_stats(p["platform"], p["remote_id"], s)
        if st:
            import json as _json
            db.ex("UPDATE posts SET stats=?, stats_at=? WHERE id=?", (_json.dumps(st), time.time(), p["id"]))
    return len(rows)


def _loop():
    last_stats = 0.0
    while True:
        try:
            tick()
            if time.time() - last_stats > 3600:
                last_stats = time.time()
                refresh_stats()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(20)


def start():
    threading.Thread(target=_loop, daemon=True).start()
