"""Paid clipping campaigns (Whop "Content Rewards" and similar): a streamer or brand pays per 1,000
views for clips of their content that follow their rules.

You add a campaign once: who it's for, the submission link, the pay rate, the clip rules (length,
required hashtags / @mentions / text) and when it ends. From then on every clip of that streamer is
tagged with the campaign, made to its rules, and when it is posted you get a Discord ping with the
link to submit it (campaigns usually only count clips submitted within ~30 minutes of posting).
The Campaigns page shows clips made, submitted, views and estimated earnings. Submitting on the
campaign site itself stays manual: it needs your own sign-in there.
"""
import json
import time

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT, streamer TEXT, link TEXT, source_url TEXT, rate REAL, min_len INTEGER, max_len INTEGER,
    tags TEXT, rules TEXT, ends_at REAL, active INTEGER DEFAULT 1, created_at REAL
);
"""
db.script(SCHEMA)


def active_for(channel, at=None):
    at = at or time.time()
    ch = (channel or "").strip().lower()
    if not ch:
        return None
    for c in db.q("SELECT * FROM campaigns WHERE active=1 ORDER BY id DESC"):
        names = [n.strip().lower() for n in (c["streamer"] or "").split(",") if n.strip()]
        if ch in names and (not c["ends_at"] or c["ends_at"] > at):
            return c
    return None


def overrides(camp):
    """Settings a campaign's rules change for its clips."""
    o = {}
    if camp.get("min_len"):
        o["vod_min_len"] = int(camp["min_len"])
    if camp.get("max_len"):
        o["vod_max_len"] = int(camp["max_len"])
        o["max_clip_len"] = int(camp["max_len"])
    return o


def tags_for(clip):
    if not clip.get("campaign_id"):
        return ""
    c = db.q("SELECT tags FROM campaigns WHERE id=?", (clip["campaign_id"],), one=True)
    return (c or {}).get("tags") or ""


def views_of(clip_id):
    total = 0
    for p in db.q("SELECT stats FROM posts WHERE clip_id=? AND status='posted' AND stats IS NOT NULL", (clip_id,)):
        try:
            total += int((json.loads(p["stats"]) or {}).get("views") or 0)
        except (ValueError, TypeError):
            pass
    return total


def summary():
    out = []
    for c in db.q("SELECT * FROM campaigns ORDER BY active DESC, id DESC"):
        clips = db.q("SELECT id, title, status, submitted, created_at FROM clips WHERE campaign_id=? "
                     "ORDER BY id DESC", (c["id"],))
        views = 0
        for cl in clips:
            cl["views"] = views_of(cl["id"])
            views += cl["views"] if cl["submitted"] else 0
            posts = db.q("SELECT platform, remote_id, created_at FROM posts WHERE clip_id=? AND status='posted'",
                         (cl["id"],))
            cl["posted"] = [{"platform": p["platform"], "url": post_url(p["platform"], p["remote_id"]),
                             "at": p["created_at"]} for p in posts]
        c["clips"] = clips[:60]
        c["made"] = len(clips)
        c["submitted_n"] = sum(1 for cl in clips if cl["submitted"])
        c["views"] = views
        c["earned"] = round(views / 1000.0 * float(c["rate"] or 0), 2)
        out.append(c)
    return out


def post_url(platform, rid):
    if not rid:
        return ""
    if platform == "youtube":
        return f"https://www.youtube.com/shorts/{rid}"
    if platform == "x":
        return f"https://x.com/i/status/{rid}"
    return ""
