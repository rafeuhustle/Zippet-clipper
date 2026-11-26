"""Zippet Clipper web app (FastAPI)."""
import json
import re
import os
import threading
import time
import traceback

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import (autopilot, campaigns, clipper, config, db, dub, extras, freshmont, gameevents, insights, llm, montage, notify,
               platforms, publisher, study, vod)
from .config import PLATFORMS
from .stream_worker import StreamWorker, detect_site

app = FastAPI(title="Zippet Clipper")
STATIC = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

WORKERS = {}
MAX_STREAMS = 3
ACTIVE = ("starting", "recording")


def _start_worker(row):
    w = StreamWorker(row["id"], row["url"], row["site"], clipper.enqueue)
    WORKERS[row["id"]] = w
    w.start()


def _active_workers():
    return [w for w in WORKERS.values() if w.metrics["status"] in ACTIVE and not w.stop_evt.is_set()]


def _autopilot_live(link, watch):
    """Autopilot found a watched channel live: start clipping it unless it's already running."""
    name = (watch.get("name") or "").lower()
    for w in _active_workers():
        if w.url == link or (w.channel and w.channel.lower() == name):
            return
    if len(_active_workers()) >= MAX_STREAMS:
        db.ex("UPDATE watch SET last_error=? WHERE id=?",
              (f"Live now, but {MAX_STREAMS} streams are already being clipped", watch["id"]))
        return
    site = detect_site(link)
    if not site:
        return
    sid = db.ex("INSERT INTO streams (url, site, status, created_at) VALUES (?,?, 'starting', ?)",
                (link, site, time.time()))
    _start_worker(db.q("SELECT * FROM streams WHERE id=?", (sid,), one=True))


@app.on_event("startup")
def startup():
    clipper.start()
    vod.start()
    autopilot.start(_autopilot_live)
    publisher.start()
    notify.start()
    montage.start()
    freshmont.startup()
    # clips that were mid-render when the app stopped can't be finished
    db.ex("UPDATE clips SET status='failed', note='app restarted during render' "
          "WHERE status IN ('pending','rendering')")
    db.ex("UPDATE posts SET status='failed', error='app restarted during upload' WHERE status='uploading'")
    # resume streams that were running when the app stopped
    for row in db.q("SELECT * FROM streams WHERE status IN ('starting','recording')"):
        db.ex("UPDATE streams SET status='starting' WHERE id=?", (row["id"],))
        _start_worker(row)


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
        return f.read()


# ---------------- state ----------------
_DUR = {}


def _duration_cached(path):
    """Clip length for the card (probed once per file version)."""
    if not path:
        return None
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return None
    if key not in _DUR:
        try:
            from .reframe import probe
            _DUR[key] = round(probe(path)[3], 1)
        except Exception:  # noqa: BLE001
            _DUR[key] = None
    return _DUR[key]


@app.get("/api/state")
def state():
    s = config.get()
    streams = db.q("SELECT s.*, (SELECT COUNT(*) FROM clips c WHERE c.stream_id=s.id AND "
                   "COALESCE(c.source,'live')='live' AND c.path IS NOT NULL) AS clips_made "
                   "FROM streams s ORDER BY s.id DESC LIMIT 60")
    for st in streams:
        w = WORKERS.get(st["id"])
        st["metrics"] = dict(w.metrics) if w and st["status"] in ACTIVE else None
        if st["metrics"]:
            st["metrics"].pop("window_texts", None)
    clips = db.q("SELECT id, stream_id, channel, site, created_at, score, title, hook, caption, hashtags, "
                 "substr(transcript, 1, 400) AS transcript, speech_ratio, status, note, path, source, job_id, "
                 "reason, start_at, end_at, vibe, aspect, viral, viral_parts, campaign_id, submitted "
                 "FROM clips ORDER BY id DESC LIMIT 250")
    posts = db.q("SELECT * FROM posts WHERE clip_id IN (SELECT id FROM clips ORDER BY id DESC LIMIT 250)")
    by_clip = {}
    for p in posts:
        by_clip.setdefault(p["clip_id"], {})[p["platform"]] = {
            "status": p["status"], "error": p["error"], "remote_id": p["remote_id"], "id": p["id"],
            "at": p.get("scheduled_at"), "created": p.get("created_at"),
            "stats": json.loads(p["stats"]) if p.get("stats") else None}
    for c in clips:
        c["posts"] = by_clip.get(c["id"], {})
        try:
            extra, tags = llm.caption_parts(c, s)
            c["desc_extra"] = "\n\n".join(extra)
            c["tag_line"] = " ".join(tags)
        except Exception:  # noqa: BLE001
            c["desc_extra"], c["tag_line"] = "", ""
        path = c.pop("path")
        c["dur"] = _duration_cached(path)
        c["has_video"] = bool(path)
        try:
            c["v"] = int(os.path.getmtime(path)) if path else 0      # cache-buster after an edit
        except OSError:
            c["v"] = 0
    today = {p: {"posted": publisher.posted_last_24h(p), "cap": publisher.daily_cap(p, s),
                 "mode": s["platforms"][p]["mode"], "enabled": s["platforms"][p]["enabled"],
                 "connected": platforms.is_connected(p, s)}
             for p in PLATFORMS}
    jobs = db.q("SELECT * FROM jobs ORDER BY id DESC LIMIT 60")
    for j in jobs:
        j["clips_made"] = db.q("SELECT COUNT(*) AS n FROM clips WHERE job_id=? AND path IS NOT NULL",
                               (j["id"],), one=True)["n"]
    watch = db.q("SELECT id, url, site, name, auto_live, auto_vod, clips, is_live, live_checked, vod_checked, "
                 "last_error, created_at FROM watch ORDER BY id")
    return {"paused": s["paused"], "threshold": s["threshold"], "streams": streams, "clips": clips,
            "jobs": jobs, "watch": watch, "today": today, "now": time.time()}


# ---------------- autopilot ----------------
@app.post("/api/watch")
def watch_add(payload: dict = Body(...)):
    try:
        wid = autopilot.add(payload.get("url", ""), payload.get("auto_live", True), payload.get("auto_vod", True),
                            max(1, min(50, int(payload.get("clips") or 6))))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": wid}


@app.patch("/api/watch/{wid}")
def watch_edit(wid: int, payload: dict = Body(...)):
    for k in ("auto_live", "auto_vod"):
        if k in payload:
            db.ex(f"UPDATE watch SET {k}=?, {'live' if k == 'auto_live' else 'vod'}_checked=0 WHERE id=?",
                  (1 if payload[k] else 0, wid))
    if "clips" in payload:
        db.ex("UPDATE watch SET clips=? WHERE id=?", (max(1, min(50, int(payload["clips"]))), wid))
    return {"ok": True}


@app.delete("/api/watch/{wid}")
def watch_remove(wid: int):
    db.ex("DELETE FROM watch WHERE id=?", (wid,))
    return {"ok": True}


# ---------------- long videos ----------------
@app.post("/api/jobs")
def add_job(payload: dict = Body(...)):
    url = (payload.get("url") or "").strip()
    if not url.startswith("http"):
        raise HTTPException(400, "Paste a video link (YouTube, Kick, Twitch...)")
    n = int(payload.get("clips") or config.get()["vod_clips"])
    q = (payload.get("query") or "").strip()[:200] or None
    return {"id": vod.submit(url, max(1, min(50, n)), query=q)}


@app.post("/api/streams/{sid}/clip")
def clip_now(sid: int, payload: dict = Body(default={})):
    w = WORKERS.get(sid)
    if not w or w.stop_evt.is_set():
        raise HTTPException(404, "That stream isn't being recorded right now")
    try:
        w.manual_clip(int(payload.get("seconds") or 60))
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@app.delete("/api/history/stream/{sid}")
def forget_stream(sid: int):
    row = db.q("SELECT status FROM streams WHERE id=?", (sid,), one=True)
    if row and row["status"] in ACTIVE:
        raise HTTPException(400, "Stop the stream first")
    db.ex("DELETE FROM streams WHERE id=?", (sid,))
    WORKERS.pop(sid, None)
    return {"ok": True}


@app.delete("/api/history/job/{jid}")
def forget_job(jid: int):
    row = db.q("SELECT status FROM jobs WHERE id=?", (jid,), one=True)
    if row and row["status"] in ("queued", "analyzing", "clipping"):
        raise HTTPException(400, "Cancel the video first")
    db.ex("DELETE FROM jobs WHERE id=?", (jid,))
    return {"ok": True}


@app.post("/api/history/clear")
def clear_history():
    db.ex("DELETE FROM streams WHERE status NOT IN ('starting','recording')")
    db.ex("DELETE FROM jobs WHERE status NOT IN ('queued','analyzing','clipping')")
    for sid in [k for k, w in WORKERS.items() if w.stop_evt.is_set()]:
        WORKERS.pop(sid, None)
    return {"ok": True}


@app.post("/api/jobs/upload")
async def upload_job(file: UploadFile = File(...), clips: int = Form(8), query: str = Form("")):
    import re as _re
    import uuid
    name = os.path.basename(file.filename or "video.mp4")
    ext = os.path.splitext(name)[1].lower() or ".mp4"
    if ext not in (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts"):
        raise HTTPException(400, "Upload a video file (mp4, mov, mkv, webm...)")
    os.makedirs(vod.UPLOAD_DIR, exist_ok=True)
    dest = os.path.join(vod.UPLOAD_DIR, uuid.uuid4().hex[:12] + ext)
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(8 * 1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    title = _re.sub(r"[_\-]+", " ", os.path.splitext(name)[0]).strip()[:120] or "Uploaded video"
    return {"id": vod.submit("file://" + dest, max(1, min(50, int(clips))), title=title,
                             query=query.strip()[:200] or None)}


@app.delete("/api/jobs/{jid}")
def cancel_job(jid: int):
    vod.cancel(jid)
    return {"ok": True}


# ---------------- streams ----------------
@app.post("/api/streams")
def add_stream(payload: dict = Body(...)):
    url = (payload.get("url") or "").strip()
    site = detect_site(url)
    if not site:
        raise HTTPException(400, "Paste a YouTube, Kick or Twitch live link")
    if len(_active_workers()) >= MAX_STREAMS:
        raise HTTPException(400, f"Already watching {MAX_STREAMS} streams. Stop one first.")
    sid = db.ex("INSERT INTO streams (url, site, status, created_at) VALUES (?,?, 'starting', ?)",
                (url, site, time.time()))
    _start_worker(db.q("SELECT * FROM streams WHERE id=?", (sid,), one=True))
    return {"id": sid}


@app.delete("/api/streams/{sid}")
def stop_stream(sid: int):
    w = WORKERS.get(sid)
    if w:
        w.stop("stopped")
    else:
        db.ex("UPDATE streams SET status='stopped' WHERE id=?", (sid,))
    return {"ok": True}


# ---------------- clips ----------------
def _clip(cid):
    c = db.q("SELECT * FROM clips WHERE id=?", (cid,), one=True)
    if not c:
        raise HTTPException(404, "Clip not found")
    return c


FORMATS = ["9:16", "4:5", "1:1", "16:9"]
_render_locks = {}


def _clip_file(c, res, fmt="9:16"):
    """The 9:16 clip is rendered with every clip (at the Settings quality). Smaller 9:16 sizes are scaled
    from it; anything else is rendered once, on the first download, from the raw footage, then kept."""
    from .reframe import probe
    if c.get("source") == "montage":                 # a montage is one finished video: same file for every option
        return c["path"]
    base_h = probe(c["path"])[0]                    # width of final.mp4: 1080 or 1440
    if fmt == "9:16" and res == base_h:
        return c["path"]
    work = os.path.dirname(c["path"])
    if fmt == "9:16" and res < base_h:
        out = c["path"].replace("final.mp4", f"final_{res}.mp4")
        if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(c["path"]):
            clipper.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", c["path"],
                         "-vf", f"scale={res}:{res * 16 // 9}:flags=lanczos", "-c:v", "libx264", "-preset", "medium",
                         "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", out],
                        timeout=900)
        return out
    out = os.path.join(work, f"final_{fmt.replace(':', 'x')}_{res}.mp4")
    lock = _render_locks.setdefault((c["id"], fmt, res), threading.Lock())
    with lock:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(c["path"]):
            return out
        if not os.path.exists(os.path.join(work, "raw.mp4")):
            raise HTTPException(410, "The original footage for this clip was deleted, so only 9:16 is available")
        wpath = os.path.join(work, "words.json")
        wj = {"words": [], "duration": 0}
        if os.path.exists(wpath):
            with open(wpath, encoding="utf-8") as f:
                wj = json.load(f)
        if not wj.get("duration"):
            from .reframe import probe
            wj["duration"] = probe(os.path.join(work, "raw.mp4"))[3]
        wj["hook"] = c.get("hook") or ""           # use the hook as edited in the dashboard
        with open(wpath, "w", encoding="utf-8") as f:
            json.dump(wj, f, ensure_ascii=False)
        clipper.render_format(work, fmt, res, config.get())
    return out


@app.get("/media/clip/{cid}.mp4")
def clip_video(cid: int, download: int = 0, res: int = 1080, fmt: str = "9:16"):
    c = _clip(cid)
    if not c["path"] or not os.path.exists(c["path"]):
        raise HTTPException(404)
    if download:
        import re as _re
        fmt = fmt if fmt in FORMATS else "9:16"
        res = res if res in (720, 1080, 1440) else 1080
        name = _re.sub(r"[^A-Za-z0-9]+", "-", c["title"] or "clip").strip("-")[:60] or "clip"
        path = _clip_file(c, res, fmt)
        return FileResponse(path, media_type="video/mp4",
                            filename=f"{cid}-{name}-{fmt.replace(':', 'x')}-{res}p.mp4")
    return FileResponse(c["path"], media_type="video/mp4")


@app.get("/media/thumb/{cid}.jpg")
def clip_thumb(cid: int):
    c = _clip(cid)
    if not c["thumb"] or not os.path.exists(c["thumb"]):
        raise HTTPException(404)
    return FileResponse(c["thumb"], media_type="image/jpeg")


@app.patch("/api/clips/{cid}")
def edit_clip(cid: int, payload: dict = Body(...)):
    _clip(cid)
    for k in ("title", "caption", "hashtags", "hook"):
        if k in payload:
            db.ex(f"UPDATE clips SET {k}=? WHERE id=?", (str(payload[k])[:2000], cid))
    return {"ok": True}


def _words_json(c):
    work = os.path.dirname(c["path"] or "")
    path = os.path.join(work, "words.json")
    if not c["path"] or not os.path.exists(path):
        raise HTTPException(400, "This clip was made before the editor existed")
    with open(path, encoding="utf-8") as f:
        wj = json.load(f)
    wj.setdefault("in", 0.0)
    wj.setdefault("out", wj.get("duration", 0))
    if not wj.get("raw_duration"):
        from .reframe import probe
        wj["raw_duration"] = probe(os.path.join(work, "raw.mp4"))[3] or wj["out"]
    return wj, path


@app.get("/api/clips/{cid}/editor")
def editor_data(cid: int):
    c = _clip(cid)
    wj, _ = _words_json(c)
    s = config.get()
    return {"id": cid, "words": wj["words"], "in": wj["in"], "out": wj["out"], "raw_duration": wj["raw_duration"],
            "hook": c.get("hook") or wj.get("hook", ""), "title": c.get("title") or "", "caption": c.get("caption") or "",
            "hashtags": c.get("hashtags") or "", "style": wj.get("style") or s.get("caption_style", "bold"),
            "layout": wj.get("layout") or s.get("layout", "auto"), "punch_in": wj.get("punch_in", True),
            "tighten": wj.get("tighten", True),
            **{k: wj.get(k, s.get(k, d)) for k, d in CLIP_TOGGLES.items()},
            "edit_log": _edit_log(c),
            "status": c["status"]}


@app.post("/api/clips/{cid}/edit")
def edit_save(cid: int, payload: dict = Body(...)):
    c = _clip(cid)
    if c["status"] == "rendering":
        raise HTTPException(400, "This clip is still rendering")
    wj, path = _words_json(c)
    cin = max(0.0, float(payload.get("in", wj["in"])))
    cout = min(float(wj["raw_duration"]), float(payload.get("out", wj["out"])))
    if cout - cin < 3:
        raise HTTPException(400, "A clip must be at least 3 seconds long")
    if cout - cin > 180:
        raise HTTPException(400, "A clip can be at most 3 minutes long")
    if isinstance(payload.get("words"), list):
        clean = []
        for w in payload["words"]:
            try:
                st, en, tx = float(w[0]), float(w[1]), str(w[2]).strip()
            except (TypeError, ValueError, IndexError):
                continue
            if tx:
                clean.append([st, en, tx[:60]])
        wj["words"] = clean
    wj.update({"in": cin, "out": cout, "duration": cout - cin, "hook": str(payload.get("hook", wj.get("hook", "")))[:80],
               "style": payload.get("style") or wj.get("style"), "layout": payload.get("layout") or wj.get("layout"),
               "punch_in": bool(payload.get("punch_in", wj.get("punch_in", True))),
               "tighten": bool(payload.get("tighten", wj.get("tighten", True)))})
    cur = config.get()
    for k, d in CLIP_TOGGLES.items():          # store only per-clip differences from Settings
        if k in payload:
            if bool(payload[k]) == bool(cur.get(k, d)):
                wj.pop(k, None)
            else:
                wj[k] = bool(payload[k])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(wj, f, ensure_ascii=False)
    for k in ("title", "caption", "hashtags"):
        if k in payload:
            db.ex(f"UPDATE clips SET {k}=? WHERE id=?", (str(payload[k])[:2000], cid))
    db.ex("UPDATE clips SET hook=? WHERE id=?", (wj["hook"], cid))
    threading.Thread(target=clipper.rerender, args=(cid,), daemon=True).start()
    return {"ok": True}


CLIP_TOGGLES = {"remove_fillers": True, "emoji": True, "broll": False, "clean_voice": False, "sfx": True,
                "music": False, "brand_logo": True, "memes": True,
                "censor_captions": False, "speaker_colors": True, "spoken_hook": False}


def _edit_log(c):
    try:
        with open(os.path.join(os.path.dirname(c["path"]), "edit_log.json"), encoding="utf-8") as f:
            return json.load(f).get("log", [])
    except (OSError, ValueError, TypeError):
        return []


@app.post("/api/clips/{cid}/instruct")
def ai_edit(cid: int, payload: dict = Body(...)):
    """AI editor: plain-language request -> concrete edit -> re-render."""
    c = _clip(cid)
    text = str(payload.get("text", "")).strip()[:500]
    if not text:
        raise HTTPException(400, "Tell the AI what to change.")
    if c["status"] == "rendering":
        raise HTTPException(400, "This clip is still rendering")
    wj, path = _words_json(c)
    try:
        changes, explain = extras.instruct(text, wj, c, config.get())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"The AI editor could not answer (is Ollama running?): {str(e)[:150]}") from e
    if not changes:
        return {"ok": True, "changed": False, "explain": explain or "Nothing to change for that request."}
    title = changes.pop("title", None)
    if "in" in changes:
        changes["duration"] = changes["out"] - changes["in"]
    wj.update(changes)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(wj, f, ensure_ascii=False)
    if title:
        db.ex("UPDATE clips SET title=? WHERE id=?", (title, cid))
    if "hook" in changes:
        db.ex("UPDATE clips SET hook=? WHERE id=?", (changes["hook"], cid))
    threading.Thread(target=clipper.rerender, args=(cid,), daemon=True).start()
    return {"ok": True, "changed": True, "explain": explain,
            "changes": {**changes, **({"title": title} if title else {})}}


@app.get("/media/clip/{cid}/premiere.zip")
def premiere_zip(cid: int):
    c = _clip(cid)
    if not c.get("path"):
        raise HTTPException(404, "Clip not rendered yet")
    data, name = extras.premiere_pack(os.path.dirname(c["path"]), c.get("title"))
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="zippet-{cid}-premiere.zip"'})


@app.post("/api/clips/combine")
def combine_clips(payload: dict = Body(...)):
    ids = [int(i) for i in payload.get("ids") or []][:8]
    try:
        cid = extras.combine(ids, (payload.get("title") or "").strip() or None)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "id": cid}


@app.get("/api/presets")
def presets_list():
    return {"presets": config.get().get("style_presets") or {}, "keys": extras.PRESET_KEYS}


@app.post("/api/presets")
def presets_save(payload: dict = Body(...)):
    """Save the current style settings as a named preset (or overwrite one)."""
    name = str(payload.get("name") or "").strip()[:40]
    if not name:
        raise HTTPException(400, "Give the preset a name.")
    s = config.get()
    presets = dict(s.get("style_presets") or {})
    old = presets.get(name) or {}
    presets[name] = {"values": {k: s.get(k) for k in extras.PRESET_KEYS},
                     "channels": payload.get("channels", old.get("channels", []))}
    config.set_key("style_presets", presets)
    return {"ok": True}


@app.patch("/api/presets/{name}")
def presets_channels(name: str, payload: dict = Body(...)):
    presets = dict(config.get().get("style_presets") or {})
    if name not in presets:
        raise HTTPException(404, "No such preset")
    chans = payload.get("channels") or []
    if isinstance(chans, str):
        chans = chans.split(",")
    presets[name]["channels"] = [c.strip() for c in chans if c.strip()][:30]
    config.set_key("style_presets", presets)
    return {"ok": True}


@app.delete("/api/presets/{name}")
def presets_delete(name: str):
    presets = dict(config.get().get("style_presets") or {})
    presets.pop(name, None)
    config.set_key("style_presets", presets)
    return {"ok": True}


@app.get("/api/clips/export.zip")
def clips_export(ids: str = ""):
    import tempfile
    try:
        wanted = [int(x) for x in ids.split(",") if x.strip()][:200]
    except ValueError as e:
        raise HTTPException(400, "Bad clip list") from e
    if not wanted:
        raise HTTPException(400, "No clips chosen")
    qm = ",".join("?" * len(wanted))
    rows = db.q(f"SELECT * FROM clips WHERE id IN ({qm}) ORDER BY id", tuple(wanted))
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False, dir=os.path.join(config.DATA_DIR))
    tmp.close()
    n = extras.export_zip(rows, tmp.name)
    if not n:
        os.remove(tmp.name)
        raise HTTPException(404, "None of those clips has a finished video yet")
    from starlette.background import BackgroundTask
    return FileResponse(tmp.name, media_type="application/zip", filename=f"zippet-{len(wanted)}-clips.zip",
                        background=BackgroundTask(lambda: os.remove(tmp.name)))


# ---------------- montages ----------------
def _montage_params(payload):
    p = {k: payload.get(k) for k in ("format", "count", "days", "channel", "vibe", "order", "title", "intro",
                                     "outro", "transitions", "badges", "name_tags", "style", "topic") if payload.get(k) is not None}
    if p.get("topic"):
        p["topic"] = str(p["topic"]).strip()[:120] or None
    if payload.get("ids"):
        p["ids"] = [int(i) for i in payload["ids"]][:30]
    p["format"] = "16:9" if p.get("format") == "16:9" else "9:16"
    p["count"] = max(2, min(30, int(p.get("count") or 5)))
    p["style"] = "ranking" if p.get("style") == "ranking" else "classic"
    if p["style"] == "ranking":
        p["count"] = min(p["count"], 10)
    p["days"] = max(1, min(90, float(p.get("days") or 7)))
    return p


@app.post("/api/montage/fresh")
def montage_fresh(payload: dict = Body(...)):
    """Go online: find a streamer's new videos, clip them, then make the montage."""
    p = _montage_params(payload)
    p.pop("channel", None)
    p["who"] = (payload.get("who") or "").strip()[:120]
    p["days"] = max(1, min(14, float(payload.get("days") or 3)))
    p["clips_per_video"] = max(3, min(30, int(payload.get("clips_per_video") or 6)))
    try:
        return {"id": freshmont.start(p)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/montage/fresh")
def montage_fresh_list():
    return {"items": freshmont.recent()}


@app.delete("/api/montage/fresh/{fid}")
def montage_fresh_cancel(fid: int):
    freshmont.cancel(fid)
    return {"ok": True}


@app.post("/api/montage/preview")
def montage_preview(payload: dict = Body(...)):
    picks, total = montage.plan(_montage_params(payload))
    return {"total": round(total, 1), "clips": [{"id": c["id"], "title": c["title"], "channel": c["channel"],
                                                  "rank": c["rank"], "duration": round(c["duration"], 1),
                                                  "vibe": c.get("vibe"), "thumb": bool(c.get("thumb")),
                                                  "fit": c.get("fit")}
                                                 for c in picks]}


@app.post("/api/montage")
def montage_make(payload: dict = Body(...)):
    try:
        cid = montage.build(_montage_params(payload))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "id": cid}


@app.get("/api/montage/channels")
def montage_channels():
    rows = db.q("SELECT channel, COUNT(*) AS n FROM clips WHERE status NOT IN ('rejected','failed') "
                "AND COALESCE(source,'live')!='montage' AND channel IS NOT NULL GROUP BY channel ORDER BY n DESC")
    vibes = db.q("SELECT vibe, COUNT(*) AS n FROM clips WHERE vibe IS NOT NULL GROUP BY vibe ORDER BY n DESC")
    return {"channels": rows, "vibes": vibes, "auto": config.get().get("montage_auto") or {}}


# ---------------- campaigns ----------------
@app.get("/api/campaigns")
def campaigns_list():
    return {"campaigns": campaigns.summary()}


@app.post("/api/campaigns")
def campaigns_add(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()[:80]
    streamer = str(payload.get("streamer") or "").strip()[:200]
    if not name or not streamer:
        raise HTTPException(400, "Give the campaign a name and the streamer it's for.")
    ends = None
    if payload.get("ends"):
        try:
            ends = time.mktime(time.strptime(str(payload["ends"])[:10], "%Y-%m-%d")) + 86399
        except ValueError as e:
            raise HTTPException(400, "End date must look like 2026-12-31") from e
    num = lambda k: float(payload[k]) if payload.get(k) not in (None, "") else None  # noqa: E731
    cid = db.ex("INSERT INTO campaigns (name, streamer, link, source_url, rate, min_len, max_len, tags, rules, "
                "ends_at, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,1,?)",
                (name, streamer, str(payload.get("link") or "").strip()[:500],
                 str(payload.get("source_url") or "").strip()[:500], num("rate"),
                 int(num("min_len")) if num("min_len") else None, int(num("max_len")) if num("max_len") else None,
                 str(payload.get("tags") or "").strip()[:300], str(payload.get("rules") or "").strip()[:1000],
                 ends, time.time()))
    note = ""
    src = str(payload.get("source_url") or "").strip()
    if src:
        try:
            autopilot.add(src)
            note = "Their channel is now on Autopilot, so new streams and videos are clipped automatically."
        except ValueError as e:
            note = str(e)
        except Exception as e:  # noqa: BLE001
            note = f"Couldn't add the channel to Autopilot: {str(e)[:120]}"
    return {"ok": True, "id": cid, "note": note}


@app.patch("/api/campaigns/{cid}")
def campaigns_edit(cid: int, payload: dict = Body(...)):
    if "active" in payload:
        db.ex("UPDATE campaigns SET active=? WHERE id=?", (1 if payload["active"] else 0, cid))
    return {"ok": True}


@app.delete("/api/campaigns/{cid}")
def campaigns_delete(cid: int):
    db.ex("UPDATE clips SET campaign_id=NULL WHERE campaign_id=?", (cid,))
    db.ex("DELETE FROM campaigns WHERE id=?", (cid,))
    return {"ok": True}


@app.get("/api/youtube/accounts")
def yt_accounts():
    return {"accounts": platforms.yt_accounts()}


@app.patch("/api/youtube/accounts/{name}")
def yt_account_edit(name: str, payload: dict = Body(...)):
    accs = dict(config.get().get("youtube_accounts") or {})
    chans = payload.get("streamers") or []
    if isinstance(chans, str):
        chans = chans.split(",")
    accs[name] = {**accs.get(name, {}), "streamers": [c.strip() for c in chans if c.strip()][:30]}
    config.set_key("youtube_accounts", accs)
    return {"ok": True}


@app.delete("/api/youtube/accounts/{name}")
def yt_account_delete(name: str):
    if name == "main":
        raise HTTPException(400, "The main channel can't be removed here; disconnect it in Google instead.")
    accs = dict(config.get().get("youtube_accounts") or {})
    accs.pop(name, None)
    config.set_key("youtube_accounts", accs)
    try:
        os.remove(platforms.yt_token_path(name))
    except OSError:
        pass
    return {"ok": True}


@app.get("/api/sub-langs")
def sub_langs():
    return {"langs": dub.SUB_LANGS}


@app.post("/api/clips/{cid}/translate")
def clip_translate(cid: int, payload: dict = Body(...)):
    lang = str(payload.get("lang") or "")
    if lang not in dub.SUB_LANGS:
        raise HTTPException(400, "Pick a language")
    c = _clip(cid)
    if not c.get("path") or not os.path.exists(os.path.join(os.path.dirname(c["path"]), "words.json")):
        raise HTTPException(400, "This clip can't be translated (no captions).")
    threading.Thread(target=lambda: _safe(dub.subtitle_clip, cid, lang), daemon=True).start()
    return {"ok": True}


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:  # noqa: BLE001
        traceback.print_exc()


@app.post("/api/clips/{cid}/submitted")
def clip_submitted(cid: int, payload: dict = Body(default={})):
    db.ex("UPDATE clips SET submitted=? WHERE id=?", (time.time() if payload.get("submitted", True) else None, cid))
    return {"ok": True}


@app.get("/api/insights")
def insights_get():
    return insights.compute(force=True)


@app.post("/api/discord/test")
def discord_test(payload: dict = Body(default={})):
    typed = (payload.get("webhook") or "").strip()
    hook = config.get()["discord"].get("webhook", "") if (not typed or typed.startswith(config.MASK)) else typed
    if not hook.startswith("https://discord.com/api/webhooks/") and \
            not hook.startswith("https://discordapp.com/api/webhooks/"):
        raise HTTPException(400, "Paste a Discord webhook URL (it starts with https://discord.com/api/webhooks/).")
    try:
        notify.test(hook)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)[:200]) from e
    return {"ok": True}


@app.get("/api/game-events")
def game_events_list():
    return {"events": gameevents.list_events()}


@app.post("/api/game-events")
async def game_events_teach(name: str = Form(...), file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 15_000_000:
        raise HTTPException(400, "Screenshot must be under 15 MB.")
    try:
        slug = gameevents.teach(name, data)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "slug": slug}


@app.delete("/api/game-events/{slug}")
def game_events_forget(slug: str):
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        raise HTTPException(400, "Bad name")
    gameevents.forget(slug)
    return {"ok": True}


@app.get("/media/game-events/{name}")
def game_event_image(name: str):
    if not re.fullmatch(r"[a-z0-9-]+_\d+\.jpg", name):
        raise HTTPException(404)
    p = os.path.join(gameevents.EV_DIR, name)
    if not os.path.exists(p):
        raise HTTPException(404)
    return FileResponse(p)


@app.post("/api/brand/logo")
async def brand_logo(file: UploadFile = File(...)):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".png", ".webp", ".jpg", ".jpeg"):
        raise HTTPException(400, "Use a PNG (transparent background looks best), WebP or JPG.")
    data = await file.read()
    if len(data) > 5_000_000:
        raise HTTPException(400, "Logo must be under 5 MB.")
    for old in ("logo.png", "logo.webp", "logo.jpg"):
        try:
            os.remove(os.path.join(extras.BRAND_DIR, old))
        except OSError:
            pass
    with open(os.path.join(extras.BRAND_DIR, "logo" + (".jpg" if ext == ".jpeg" else ext)), "wb") as f:
        f.write(data)
    return {"ok": True}


@app.delete("/api/brand/logo")
def brand_logo_delete():
    for old in ("logo.png", "logo.webp", "logo.jpg"):
        try:
            os.remove(os.path.join(extras.BRAND_DIR, old))
        except OSError:
            pass
    return {"ok": True}


@app.get("/media/brand/logo")
def brand_logo_get():
    p = extras.logo_path()
    if not p:
        raise HTTPException(404, "No logo")
    return FileResponse(p, headers={"Cache-Control": "no-store"})


@app.post("/api/clips/{cid}/titles")
def title_options(cid: int):
    c = _clip(cid)
    from . import llm
    return {"titles": llm.title_options(c["channel"], c.get("transcript") or "", c.get("title") or "", config.get())}


@app.post("/api/clips/{cid}/schedule")
def schedule_clip(cid: int, payload: dict = Body(...)):
    c = _clip(cid)
    if not c["path"]:
        raise HTTPException(400, "Clip is not rendered yet")
    at = float(payload.get("at") or 0)
    if at < time.time() - 60:
        raise HTTPException(400, "Pick a time in the future")
    plats = [p for p in payload.get("platforms") or [] if p in PLATFORMS]
    if not plats:
        raise HTTPException(400, "Pick at least one platform")
    done = [p for p in plats if publisher.schedule(cid, p, at)]
    if c["status"] == "review":
        db.ex("UPDATE clips SET status='ready' WHERE id=?", (cid,))
    return {"scheduled": done}


@app.delete("/api/posts/{pid}")
def cancel_post(pid: int):
    db.ex("DELETE FROM posts WHERE id=? AND status IN ('scheduled','failed')", (pid,))
    return {"ok": True}


@app.post("/api/stats/refresh")
def stats_refresh():
    return {"checked": publisher.refresh_stats()}


@app.post("/api/schedule/plan")
def plan_week(payload: dict = Body(...)):
    """Spread the best unposted clips over the given time slots (epoch seconds, from the browser)."""
    slots = sorted(float(x) for x in payload.get("slots") or [] if float(x) > time.time())
    plats = [p for p in payload.get("platforms") or [] if p in PLATFORMS]
    if not slots or not plats:
        raise HTTPException(400, "Pick at least one future time and one platform")
    statuses = ("ready", "review") if payload.get("include_review") else ("ready",)
    clips = db.q(f"SELECT * FROM clips WHERE path IS NOT NULL AND status IN ({','.join('?' * len(statuses))}) "
                 "ORDER BY score DESC, created_at DESC", statuses)
    used = 0
    plan = []
    for c in clips:
        if used >= len(slots):
            break
        if all(publisher._already(c["id"], p) for p in plats):
            continue
        at = slots[used]
        for p in plats:
            publisher.schedule(c["id"], p, at)
        if c["status"] == "review":
            db.ex("UPDATE clips SET status='ready' WHERE id=?", (c["id"],))
        plan.append({"clip": c["id"], "title": c["title"], "at": at})
        used += 1
    return {"planned": plan, "slots": len(slots)}


@app.post("/api/clips/{cid}/dub")
def dub_start(cid: int, payload: dict = Body(...)):
    lang = str(payload.get("lang") or "")
    if lang not in dub.LANGS:
        raise HTTPException(400, "Pick a language")
    try:
        dub.preflight(cid)
    except dub.DubError as e:
        raise HTTPException(400, str(e))
    dub.start_dub(cid, lang)
    return {"ok": True}


@app.get("/api/dub/check")
def dub_check():
    try:
        return dub.check()
    except dub.DubError as e:
        raise HTTPException(400, str(e))


@app.post("/api/clips/{cid}/approve")
def approve(cid: int):
    c = _clip(cid)
    if c["path"]:
        db.ex("UPDATE clips SET status='ready', note='' WHERE id=?", (cid,))
    return {"ok": True}


@app.post("/api/clips/{cid}/reject")
def reject(cid: int):
    _clip(cid)
    db.ex("UPDATE clips SET status='rejected' WHERE id=?", (cid,))
    return {"ok": True}


@app.post("/api/clips/{cid}/post/{platform}")
def post_now(cid: int, platform: str):
    if platform not in PLATFORMS:
        raise HTTPException(400, "Unknown platform")
    c = _clip(cid)
    if not c["path"]:
        raise HTTPException(400, "Clip is not rendered yet")
    db.ex("DELETE FROM posts WHERE clip_id=? AND platform=? AND status='failed'", (cid, platform))
    threading.Thread(target=publisher.post_one, args=(cid, platform, True), daemon=True).start()
    return {"ok": True}


# ---------------- settings & connections ----------------
@app.get("/api/settings")
def get_settings():
    s = config.public()
    s["youtube"]["client_saved"] = os.path.exists(platforms.YT_CLIENT)
    return s


@app.post("/api/settings")
def save_settings(payload: dict = Body(...)):
    payload.pop("youtube_client_saved", None)
    if isinstance(payload.get("youtube"), dict):
        payload["youtube"].pop("client_saved", None)
        payload["youtube"].pop("connected", None)
    config.update(payload)
    return get_settings()


@app.get("/api/study")
def study_state():
    st = study.state()
    st["recommend"] = study.recommend(st.get("profile"))
    st["recommend"].pop("study_profile", None)
    return st


@app.post("/api/study")
def study_start(payload: dict = Body(...)):
    urls = payload.get("urls") or []
    if isinstance(urls, str):
        urls = urls.split()
    urls = [u.strip() for u in urls if u.strip()][:40]
    if not urls:
        raise HTTPException(400, "Paste at least one Shorts or channel link.")
    try:
        study.start(urls, int(payload.get("per_channel") or 12))
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/study/apply")
def study_apply():
    try:
        return {"ok": True, "applied": {k: v for k, v in study.apply().items() if k != "study_profile"}}
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from e


SAMPLE_SEGS = [
    (0.0, 6.5, "Chat, chat, we're at the awards right now, they're about to announce Streamer of the Year."),
    (6.5, 14.0, "Bro my heart is beating so fast, I'm not even gonna lie, I don't think I'm winning this one."),
    (14.0, 22.0, "Everybody's nominated, Kai's here, Kai Cenat's right there, shout out Kai."),
    (22.0, 31.0, "Okay okay okay it's happening, they're opening it, chat be quiet, be quiet."),
    (31.0, 35.0, "And the winner is..."),
    (35.0, 41.0, "NO WAY! NO WAY BRO! I WON! I WON STREAMER OF THE YEAR!"),
    (41.0, 52.0, "Let's go! Mom I did it! I'm walking up, I'm walking up, I'm shaking bro."),
    (52.0, 63.0, "Thank you chat, thank you to everybody, I love y'all for real, this is crazy."),
    (63.0, 75.0, "Alright alright, we going to the after party now, chat what should I eat later?"),
]


@app.get("/api/llm/models")
def llm_models():
    import requests as rq
    s = config.get()
    try:
        r = rq.get(s["ollama_url"].rstrip("/") + "/api/tags", timeout=10)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Can't reach Ollama at {s['ollama_url']}: {str(e)[:120]}") from e
    return {"current": s["ollama_model"],
            "models": [{"name": m["name"], "gb": round(m.get("size", 0) / 1e9, 1),
                        "params": (m.get("details") or {}).get("parameter_size", "")}
                       for m in r.json().get("models", [])]}


@app.post("/api/llm/test")
def llm_test(payload: dict = Body(...)):
    """Run the same real tasks Zippet gives the AI (rate + cut a moment, write a title) on each model."""
    from . import llm
    base = config.get()
    out = []
    for model in [str(m) for m in (payload.get("models") or [base["ollama_model"]])][:3]:
        s = {**base, "ollama_model": model}
        res = {"model": model}
        try:
            t0 = time.time()
            r = llm.ollama_post('Return JSON {"ok": true, "word": "one fun word"}', s, 0.2).json()
            res["load_s"] = round(r.get("load_duration", 0) / 1e9, 1)
            ev, ed = r.get("eval_count", 0), r.get("eval_duration", 0)
            res["tokens_per_s"] = round(ev / (ed / 1e9), 1) if ed else None
            t1 = time.time()
            score, st, en, reason, meta = vod.judge("IShowSpeed", "Streamer of the Year awards", SAMPLE_SEGS,
                                                    ["NO WAY", "W SPEED", "HE WON", "LETS GOOO"], 75.0, 35.0, s,
                                                    react_rel=52.0)
            res["judge_s"] = round(time.time() - t1, 1)
            res["ok"] = reason != "Loud / busy moment"
            res.update({"score": score, "start": round(st, 1), "end": round(en, 1), "title": meta.get("title"),
                        "hook": meta.get("hook"), "reason": reason,
                        "keeps_payoff": st <= 31.0 and en >= 50.0})
            res["total_s"] = round(time.time() - t0, 1)
        except Exception as e:  # noqa: BLE001
            res["error"] = str(e)[:200]
        out.append(res)
    return {"results": out}


@app.post("/api/pause")
def pause(payload: dict = Body(...)):
    config.update({"paused": bool(payload.get("paused"))})
    return {"paused": config.get()["paused"]}


@app.post("/api/meta/connect")
def meta_connect(payload: dict = Body(...)):
    try:
        s = config.get()["meta"]
        secret = payload.get("app_secret") or ""
        if secret.startswith(config.MASK):
            secret = s["app_secret"]
        return platforms.meta_connect(payload["app_id"].strip(), secret.strip(),
                                      payload["user_token"].strip(), payload.get("page", "").strip())
    except platforms.PostError as e:
        raise HTTPException(400, str(e))
    except KeyError as e:
        raise HTTPException(400, f"Missing {e}")


@app.post("/api/youtube/client")
def youtube_client(payload: dict = Body(...)):
    try:
        data = json.loads(payload.get("json", ""))
        if "web" not in data and "installed" not in data:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "That doesn't look like a Google OAuth client JSON file")
    with open(platforms.YT_CLIENT, "w") as f:
        json.dump(data, f)
    return {"ok": True}


@app.get("/auth/youtube/start")
def youtube_start(request: Request, account: str = "main"):
    redirect = str(request.base_url).rstrip("/") + "/auth/youtube/callback"
    account = re.sub(r"[^\w\- ]", "", account).strip()[:30] or "main"
    try:
        return RedirectResponse(platforms.youtube_auth_url(redirect, account))
    except platforms.PostError as e:
        return HTMLResponse(f"<p>{e}</p><p><a href='/'>Back</a></p>", status_code=400)


@app.get("/auth/youtube/callback")
def youtube_callback(request: Request, state: str = ""):
    try:
        platforms.youtube_finish(state, str(request.url))
    except Exception as e:  # noqa: BLE001
        return HTMLResponse(f"<p>YouTube connection failed: {e}</p><p><a href='/'>Back</a></p>", status_code=400)
    return RedirectResponse("/#settings")
