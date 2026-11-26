"""Phone notifications through a Discord webhook: a message (with thumbnail, and the clip itself
when it is small enough) when a clip is ready, and when a post goes out or fails.

Settings -> Connections -> Discord: paste a webhook URL (Server settings -> Integrations ->
Webhooks -> New webhook -> Copy URL). Install Discord on your phone to get the pings.
"""
import json
import os
import threading
import time
import traceback

import requests

from . import config, db

MAX_VIDEO = 9_500_000        # Discord's free upload limit is 10 MB
PNAME = {"youtube": "YouTube", "instagram": "Instagram", "facebook": "Facebook", "tiktok": "TikTok", "x": "X"}


def send(webhook, content, embed=None, files=None):
    payload = {"content": content[:1900], "username": "Zippet", "allowed_mentions": {"parse": []}}
    if embed:
        payload["embeds"] = [embed]
    opened = []
    try:
        multipart = {}
        for i, (name, path, mime) in enumerate(files or []):
            fh = open(path, "rb")
            opened.append(fh)
            multipart[f"files[{i}]"] = (name, fh, mime)
        if multipart:
            r = requests.post(webhook, data={"payload_json": json.dumps(payload)}, files=multipart, timeout=120)
        else:
            r = requests.post(webhook, json=payload, timeout=30)
    finally:
        for fh in opened:
            fh.close()
    if r.status_code == 429:
        time.sleep(float((r.json() or {}).get("retry_after", 2)) + 0.5)
        return send(webhook, content, embed, files)
    if r.status_code >= 400:
        raise RuntimeError(f"Discord HTTP {r.status_code}: {r.text[:200]}")


def clip_ready(c, d):
    reason = c.get("reason") or ""
    embed = {"title": (c.get("title") or "New clip")[:250], "color": 0xFF5A4E,
             "description": f"**{c.get('channel') or ''}** · score {round(c.get('score') or 0, 1)}"
                            + (f"\n{reason[:200]}" if reason else "")
                            + ("\nWaiting for you in Clips." if c["status"] == "review" else "\nQueued for posting."),
             "footer": {"text": "Zippet"}}
    files = []
    if c.get("thumb") and os.path.exists(c["thumb"]):
        files.append(("thumb.jpg", c["thumb"], "image/jpeg"))
        embed["image"] = {"url": "attachment://thumb.jpg"}
    if d.get("send_video", True) and c.get("path") and os.path.exists(c["path"]) \
            and os.path.getsize(c["path"]) <= MAX_VIDEO:
        files.append(("clip.mp4", c["path"], "video/mp4"))
    send(d["webhook"], "\U0001F3AC New clip ready", embed, files)


def post_done(p, c, d):
    name = PNAME.get(p["platform"], p["platform"])
    if p["status"] == "posted":
        msg = f"✅ Posted to {name}: {c.get('title') or ''}"
        if c.get("campaign_id"):
            from . import campaigns
            camp = db.q("SELECT * FROM campaigns WHERE id=?", (c["campaign_id"],), one=True)
            if camp:
                url = campaigns.post_url(p["platform"], p.get("remote_id"))
                msg += (f"\n\U0001F4B0 **{camp['name']}** campaign: submit it now (usually within 30 min)"
                        + (f"\nPost: {url}" if url else "")
                        + (f"\nSubmit here: {camp['link']}" if camp.get("link") else ""))
    else:
        msg = f"⚠️ {name} post failed: {c.get('title') or ''}\n{(p.get('error') or '')[:300]}"
    send(d["webhook"], msg)


def quick_preview(segment_paths, channel, reason, workdir):
    """A rough, low-res look at a live moment ~20 s after it happens; the full clip follows later."""
    import subprocess
    d = (config.get().get("discord") or {})
    if not d.get("webhook") or not d.get("quick_preview", True) or not segment_paths:
        return
    lst = os.path.join(workdir, "preview.txt")
    out = os.path.join(workdir, "preview.mp4")
    with open(lst, "w") as f:
        for pth in segment_paths:
            f.write(f"file '{pth}'\n")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-t", "30", "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "veryfast", "-crf", "31",
                    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out], timeout=180, check=True)
    files = [("preview.mp4", out, "video/mp4")] if os.path.getsize(out) <= MAX_VIDEO else []
    try:
        send(d["webhook"], f"\u26A1 Big moment on **{channel}** right now ({reason}). The full clip is on its way.",
             files=files)
    finally:
        for p_ in (lst, out):
            try:
                os.remove(p_)
            except OSError:
                pass


def test(webhook):
    send(webhook, "\U0001F44B Zippet is connected. You'll get a message here when a clip is ready.")


def _loop():
    started = time.time()
    # don't flood on first run: everything older than now counts as already notified
    db.ex("UPDATE clips SET notified=? WHERE notified IS NULL AND created_at<?", (started, started - 60))
    db.ex("UPDATE posts SET notified=? WHERE notified IS NULL AND created_at<?", (started, started - 60))
    while True:
        time.sleep(20)
        try:
            d = config.get().get("discord") or {}
            if not d.get("webhook"):
                continue
            if d.get("on_ready", True):
                for c in db.q("SELECT * FROM clips WHERE notified IS NULL AND status IN ('review','ready') "
                              "AND path IS NOT NULL ORDER BY id LIMIT 5"):
                    try:
                        clip_ready(c, d)
                    finally:
                        db.ex("UPDATE clips SET notified=? WHERE id=?", (time.time(), c["id"]))
            if d.get("on_posted", True):
                for p in db.q("SELECT * FROM posts WHERE notified IS NULL AND status IN ('posted','failed') "
                              "ORDER BY id LIMIT 10"):
                    c = db.q("SELECT * FROM clips WHERE id=?", (p["clip_id"],), one=True) or {}
                    try:
                        post_done(p, c, d)
                    finally:
                        db.ex("UPDATE posts SET notified=? WHERE id=?", (time.time(), p["id"]))
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def start():
    threading.Thread(target=_loop, daemon=True, name="notify").start()
