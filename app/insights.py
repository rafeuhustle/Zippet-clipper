"""Learning from your own results. Once clips are posted, Zippet already fetches their views. This
works out what does well on YOUR channel (mood, streamer, length, platform, posting hour, hashtags) and
uses it to rank new clips: the ones most like your winners get posted first, and the title writer gets
your best hashtags.
"""
import json
import math
import os
import threading
import time

from . import db

_cache = {"t": 0.0, "data": None}
_lock = threading.Lock()
MIN_N = 3


def _len_bucket(sec):
    if sec is None:
        return None
    return "under 20 s" if sec < 20 else "20-40 s" if sec < 40 else "40-60 s" if sec < 60 else "over 60 s"


def _duration(c):
    try:
        with open(os.path.join(os.path.dirname(c["path"]), "words.json"), encoding="utf-8") as f:
            return float(json.load(f).get("duration") or 0) or None
    except (OSError, ValueError, TypeError):
        return None


def compute(force=False):
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["t"] < 3600:
            return _cache["data"]
        rows = db.q("SELECT p.platform, p.stats, p.created_at AS posted_at, c.* FROM posts p JOIN clips c "
                    "ON c.id=p.clip_id WHERE p.status='posted' AND p.stats IS NOT NULL")
        samples = []
        for r in rows:
            try:
                v = int((json.loads(r["stats"]) or {}).get("views") or 0)
            except (ValueError, TypeError):
                continue
            if time.time() - (r["posted_at"] or 0) < 36 * 3600:
                continue                      # too fresh: views are still coming in
            samples.append({"y": math.log10(1 + v), "views": v, "vibe": r.get("vibe"), "channel": r.get("channel"),
                            "length": _len_bucket(_duration(r)) if r.get("path") else None,
                            "platform": r["platform"],
                            "hour": time.strftime("%H:00", time.localtime(r["posted_at"])) if r["posted_at"] else None,
                            "tags": [t.lower().lstrip("#") for t in (r.get("hashtags") or "").split() if t]})
        data = {"posts": len(samples), "factors": {}, "tags": [], "updated": time.time()}
        if len(samples) >= MIN_N:
            mean = sum(x["y"] for x in samples) / len(samples)
            data["median_views"] = sorted(x["views"] for x in samples)[len(samples) // 2]
            for key in ("vibe", "channel", "length", "platform", "hour"):
                groups = {}
                for x in samples:
                    if x[key]:
                        groups.setdefault(x[key], []).append(x)
                out = {}
                for g, xs in groups.items():
                    if len(xs) >= MIN_N:
                        d = sum(x["y"] for x in xs) / len(xs) - mean
                        out[g] = {"n": len(xs), "mult": round(max(0.7, min(1.4, math.exp(d * 0.8))), 2),
                                  "avg_views": int(sum(x["views"] for x in xs) / len(xs))}
                if out:
                    data["factors"][key] = out
            tags = {}
            for x in samples:
                for t in set(x["tags"]):
                    tags.setdefault(t, []).append(x["y"])
            ranked = [(t, sum(v) / len(v) - mean, len(v)) for t, v in tags.items() if len(v) >= 2]
            data["tags"] = [t for t, d, _n in sorted(ranked, key=lambda r: -r[1]) if d > 0][:10]
        _cache.update(t=time.time(), data=data)
        return data


def multiplier(c, data=None):
    data = data or compute()
    f = data.get("factors") or {}
    m = 1.0
    for key, val in (("vibe", c.get("vibe")), ("channel", c.get("channel"))):
        if val and key in f and val in f[key]:
            m *= f[key][val]["mult"]
    if "length" in f and c.get("path"):
        lb = _len_bucket(_duration(c))
        if lb in f["length"]:
            m *= f["length"][lb]["mult"]
    return m


def predicted(c, data=None):
    base = float(c.get("viral") or 0) or min(99.0, float(c.get("score") or 0) * 10)
    return base * multiplier(c, data)


def best_tags():
    try:
        return compute().get("tags") or []
    except Exception:  # noqa: BLE001
        return []
