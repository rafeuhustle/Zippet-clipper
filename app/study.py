"""Study the Shorts you want to beat, then tune Zippet to beat them.

Give it Shorts links and/or a channel (e.g. https://www.youtube.com/@deagzzzshorts). For each Short it
measures: length, cuts per 10 s (pacing), how much dead air is left, loudness, title length,
emoji use and views. It builds a style profile, compares it with your own Zippet clips, and
"Apply" copies the winning numbers into your settings (clip length, jump-cut strength, and their
real titles as style examples for the title writer). Files are kept in data/study/.
"""
import json
import os
import re
import statistics
import subprocess
import threading
import time
import traceback

import numpy as np

from . import config, db, reframe
from .config import DATA_DIR

STUDY_DIR = os.path.join(DATA_DIR, "study")
STATE_PATH = os.path.join(DATA_DIR, "study.json")
os.makedirs(STUDY_DIR, exist_ok=True)
_lock = threading.Lock()
_thread = None
EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF❤❣]")
SHORT_ID = re.compile(r"(?:shorts/|v=|youtu\.be/)([A-Za-z0-9_-]{11})")


def state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"status": "idle", "items": [], "profile": {}, "ours": {}}


def _save(st):
    with _lock:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)


def _ytdlp(args, timeout=600):
    p = subprocess.run(["yt-dlp", "--no-warnings", "--no-progress", *args], capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        lines = [ln for ln in (p.stderr or "").splitlines() if ln.strip()]
        raise RuntimeError(" | ".join(lines[-2:])[-300:] or "yt-dlp failed")
    return p.stdout


def _channel_shorts(url, limit):
    base = re.sub(r"/(shorts|videos|featured|streams)/?$", "", url.rstrip("/"))
    data = json.loads(_ytdlp(["--flat-playlist", "-J", "--playlist-end", "60", base + "/shorts"]))
    entries = [e for e in data.get("entries") or [] if e.get("id")]
    entries.sort(key=lambda e: -(e.get("view_count") or 0))
    return [e["id"] for e in entries[:limit]], data.get("channel") or data.get("title") or base


def _expand(urls, per_channel):
    ids, channels = [], []
    for u in urls:
        u = u.strip()
        if not u:
            continue
        m = SHORT_ID.search(u)
        if m:
            ids.append(m.group(1))
        elif "youtube.com/" in u and ("/@" in u or "/channel/" in u or "/c/" in u):
            got, name = _channel_shorts(u, per_channel)
            channels.append(name)
            ids += got
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out, channels


def _db_track(path, step=0.1):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                       capture_output=True, timeout=300)
    a = np.frombuffer(p.stdout, np.int16).astype(np.float32)
    n = int(8000 * step)
    k = len(a) // n
    if k < 5:
        return np.zeros(0)
    rms = np.sqrt(np.mean(a[:k * n].reshape(k, n) ** 2, axis=1)) + 1e-6
    return 20 * np.log10(rms / 32768.0)


def measure(path):
    """Pacing and sound numbers for one video file."""
    w, h, fps, dur = reframe.probe(path)
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-an", "-vf",
                        "scale=320:-2,select='gt(scene,0.28)',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=600)
    cuts = [float(m) for m in re.findall(r"pts_time:([\d.]+)", p.stderr)]
    db_ = _db_track(path)
    quiet = float(np.mean(db_ < -42)) if len(db_) else 0.0
    loud = float(np.percentile(db_, 90)) if len(db_) else -60.0
    # longest stretch without a cut = the slowest part of the edit
    marks = [0.0] + cuts + [dur]
    longest = max((b - a for a, b in zip(marks, marks[1:])), default=dur)
    return {"duration": round(dur, 1), "width": w, "height": h, "cuts": len(cuts),
            "cuts_per_10s": round(len(cuts) / max(dur, 1) * 10, 2), "longest_shot": round(longest, 1),
            "dead_air": round(quiet, 3), "loud_db": round(loud, 1)}


def title_stats(title):
    t = title or ""
    clean = EMOJI.sub("", re.sub(r"#\w+", "", t)).strip()
    words = [x for x in clean.split() if x]
    return {"title_words": len(words), "title_chars": len(clean), "emojis": EMOJI.findall(t),
            "hashtags_in_title": len(re.findall(r"#\w+", t)),
            "caps_words": sum(1 for x in words if len(x) > 1 and x.isupper())}


def _profile(items):
    ok = [i for i in items if i.get("duration")]
    if not ok:
        return {}
    durs = sorted(i["duration"] for i in ok)

    def med(k):
        return round(statistics.median(i[k] for i in ok), 2)

    emo = {}
    for i in ok:
        for e in i.get("emojis", []):
            emo[e] = emo.get(e, 0) + 1
    q = statistics.quantiles(durs, n=4) if len(durs) >= 4 else [durs[0], statistics.median(durs), durs[-1]]
    best = sorted(ok, key=lambda i: -(i.get("views") or 0))
    return {
        "count": len(ok),
        "duration_median": round(statistics.median(durs), 1),
        "duration_p25": round(q[0], 1), "duration_p75": round(q[-1], 1),
        "cuts_per_10s": med("cuts_per_10s"), "longest_shot": med("longest_shot"),
        "dead_air": med("dead_air"), "title_words": med("title_words"),
        "emoji_share": round(sum(1 for i in ok if i.get("emojis")) / len(ok), 2),
        "top_emojis": [e for e, _ in sorted(emo.items(), key=lambda kv: -kv[1])[:6]],
        "caps_share": round(sum(1 for i in ok if i.get("caps_words")) / len(ok), 2),
        "examples": [i["title"] for i in best if i.get("title")][:8],
        "views_median": int(statistics.median(i.get("views") or 0 for i in ok)),
    }


def ours(limit=15):
    """The same numbers for your latest finished Zippet clips (cached per clip)."""
    rows = db.q("SELECT id, path, title FROM clips WHERE path IS NOT NULL AND path != '' "
                "AND status NOT IN ('rendering','failed') ORDER BY id DESC LIMIT ?", (limit,))
    items = []
    for r in rows:
        path = r["path"]
        if not path or not os.path.exists(path):
            continue
        cache = os.path.join(os.path.dirname(path), "metrics.json")
        try:
            with open(cache) as f:
                m = json.load(f)
            if m.get("mtime") != os.path.getmtime(path):
                raise ValueError
        except (OSError, ValueError):
            m = measure(path)
            m["mtime"] = os.path.getmtime(path)
            with open(cache, "w") as f:
                json.dump(m, f)
        items.append({**m, **title_stats(r["title"]), "title": r["title"], "clip_id": r["id"]})
    return {"items": items, "profile": _profile(items)}


def _run(urls, per_channel):
    st = {"status": "running", "step": "Finding Shorts", "started": time.time(), "urls": urls,
          "items": [], "profile": {}, "ours": {}, "error": ""}
    _save(st)
    try:
        ids, channels = _expand(urls, per_channel)
        st["channels"] = channels
        if not ids:
            raise RuntimeError("No YouTube Shorts found in those links.")
        for n, vid in enumerate(ids, 1):
            st["step"] = f"Studying Short {n} of {len(ids)}"
            _save(st)
            url = f"https://www.youtube.com/shorts/{vid}"
            item = {"id": vid, "url": url}
            try:
                info = json.loads(_ytdlp(["-j", "--no-playlist", url]))
                item.update({"title": info.get("title", ""), "channel": info.get("channel") or info.get("uploader"),
                             "views": info.get("view_count") or 0, "likes": info.get("like_count") or 0,
                             "uploaded": info.get("upload_date"), "tags": (info.get("tags") or [])[:10]})
                path = os.path.join(STUDY_DIR, vid + ".mp4")
                if not os.path.exists(path):
                    _ytdlp(["-f", "b[height<=720][ext=mp4]/bv*[height<=720]+ba/b", "--merge-output-format", "mp4",
                            "-o", path, "--no-playlist", url], timeout=900)
                item.update(measure(path))
                item.update(title_stats(item["title"]))
                item["like_rate"] = round(item["likes"] / item["views"], 4) if item["views"] else 0
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                item["error"] = str(e)[:200]
            st["items"].append(item)
            _save(st)
        st["profile"] = _profile(st["items"])
        st["step"] = "Comparing with your clips"
        _save(st)
        try:
            st["ours"] = ours()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        st["status"], st["step"] = "done", ""
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        st["status"], st["error"] = "failed", str(e)[:300]
    st["finished"] = time.time()
    _save(st)


def start(urls, per_channel=12):
    global _thread
    if _thread and _thread.is_alive():
        raise RuntimeError("A study is already running.")
    _thread = threading.Thread(target=_run, args=(list(urls), int(per_channel)), daemon=True)
    _thread.start()


def recommend(profile):
    """Settings that match (and tighten past) the studied channel."""
    if not profile:
        return {}
    lo = max(8, int(round(profile["duration_p25"])))
    hi = max(lo + 8, int(round(profile["duration_p75"] * 1.1)))
    tight = profile.get("dead_air", 0.1) < 0.06 or profile.get("cuts_per_10s", 0) >= 1.5
    return {"vod_min_len": lo, "vod_max_len": min(hi, 90), "tighten": True,
            "tighten_gap": 0.45 if tight else 0.6, "title_style": "remix",
            "title_examples": profile.get("examples", [])[:8], "sfx": True, "progress_bar": True,
            "punch_in": True, "study_profile": profile}


def apply():
    rec = recommend(state().get("profile"))
    if not rec:
        raise RuntimeError("Run a study first.")
    config.update(rec)
    return rec
