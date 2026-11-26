"""Game-event detection: Zippet watches the gameplay, not just chat and audio.

Generic signals that work in any game (2 frames per second at 320x180, cheap on CPU):
  flash    - sudden bright flash (explosion, hit, muzzle flash spam)
  drained  - colour suddenly drains from the screen (death / "WASTED"-style slow-mo grey screens)
  chaos    - burst of motion far above the stream's normal (crash, chase, fight, ragdoll)
  banner   - big text suddenly fills the middle of the screen (WASTED, BUSTED, MISSION PASSED,
             VICTORY, ELIMINATED, LEVEL UP...)
Taught events: upload one or more screenshots of a game's event screen (e.g. GTA 6 "WASTED") in
Settings -> Game events. Zippet then recognises that exact screen and treats it as a big moment.

Also: detect_hud() finds screen-locked HUD pieces (minimap, kill feed, wanted level) so the
cam + gameplay layout can keep them in view instead of cropping them away.
"""
import collections
import glob
import json
import os
import re
import subprocess

import numpy as np

from .config import DATA_DIR

FW, FH = 320, 180
FPS = 2
EV_DIR = os.path.join(DATA_DIR, "game_events")
os.makedirs(EV_DIR, exist_ok=True)
# where big event text appears: middle 80% x middle 44% of the screen
CB = (int(FW * 0.10), int(FH * 0.28), int(FW * 0.90), int(FH * 0.72))
LABELS = {"flash": "flash on screen", "drained": "screen went grey", "chaos": "chaos on screen",
          "banner": "big text on screen"}


def _cv2():
    import cv2  # comes with mediapipe (opencv-contrib)
    return cv2


def iter_frames(path, fps=FPS, ss=None, duration=None, size=None):
    """(t, rgb uint8 [FH, FW, 3]) frames, streamed so long videos never fill memory."""
    fw_, fh_ = size or (FW, FH)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if ss:
        cmd += ["-ss", f"{ss:.3f}"]
    cmd += ["-i", path]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-an", "-vf", f"fps={fps},scale={fw_}:{fh_}:flags=area", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    nbytes, i = fw_ * fh_ * 3, 0
    try:
        while True:
            buf = p.stdout.read(nbytes)
            if len(buf) < nbytes:
                break
            yield (ss or 0.0) + i / fps, np.frombuffer(buf, np.uint8).reshape(fh_, fw_, 3)
            i += 1
    finally:
        p.stdout.close()
        p.kill()
        p.wait()


# ---------------------------------------------------------------- taught event screens


def _edges(gray):
    cv2 = _cv2()
    e = cv2.Canny(gray, 80, 180)
    return cv2.GaussianBlur(e.astype(np.float32), (5, 5), 0)


def _center(gray):
    x0, y0, x1, y1 = CB
    return gray[y0:y1, x0:x1]


def list_events():
    out = []
    for meta in sorted(glob.glob(os.path.join(EV_DIR, "*.json"))):
        try:
            with open(meta, encoding="utf-8") as f:
                m = json.load(f)
            m["samples"] = len(glob.glob(os.path.join(EV_DIR, m["slug"] + "_*.npy")))
            out.append(m)
        except (OSError, ValueError, KeyError):
            continue
    return out


def teach(name, image_bytes, weight=4.0):
    """Store one screenshot of an event screen as a template (several per event is better)."""
    cv2 = _cv2()
    img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("That file is not an image.")
    gray = cv2.cvtColor(cv2.resize(img, (FW, FH), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    tpl = _edges(_center(gray))
    if float(tpl.mean()) < 1.0:
        raise ValueError("No clear text or shapes in the middle of that screenshot.")
    name = name.strip()[:40] or "Event"
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "event"
    meta_p = os.path.join(EV_DIR, slug + ".json")
    with open(meta_p, "w", encoding="utf-8") as f:
        json.dump({"slug": slug, "name": name, "weight": float(weight)}, f)
    k = len(glob.glob(os.path.join(EV_DIR, slug + "_*.npy")))
    np.save(os.path.join(EV_DIR, f"{slug}_{k}.npy"), tpl)
    cv2.imwrite(os.path.join(EV_DIR, f"{slug}_{k}.jpg"), cv2.resize(img, (320, 180)))
    return slug


def forget(slug):
    for p in glob.glob(os.path.join(EV_DIR, slug + "*")):
        os.remove(p)


def _templates():
    out = []
    for m in list_events():
        for p in sorted(glob.glob(os.path.join(EV_DIR, m["slug"] + "_*.npy"))):
            t = np.load(p).astype(np.float32)
            t = t - t.mean()
            n = float(np.sqrt((t * t).sum())) or 1.0
            out.append((m["name"], float(m.get("weight", 4.0)), t / n))
    return out


def _match(center_edges, templates):
    """Best (name, weight, correlation) of this frame's centre against the taught screens."""
    if not templates:
        return None
    f = center_edges - center_edges.mean()
    n = float(np.sqrt((f * f).sum()))
    if n < 1e-3:
        return None
    f = f / n
    best = None
    for name, w, t in templates:
        c = float((f * t).sum())
        if not best or c > best[2]:
            best = (name, w, c)
    return best


# ---------------------------------------------------------------- per-frame features


def frame_features(rgb, prev_gray, templates):
    cv2 = _cv2()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    f = {"luma": float(gray.mean()),
         "sat": float((rgb.max(axis=2).astype(np.int16) - rgb.min(axis=2)).mean()),
         "motion": float(np.abs(gray.astype(np.int16) - prev_gray).mean()) if prev_gray is not None else 0.0}
    ce = _edges(_center(gray))
    f["banner"] = float((ce > 40).mean())
    m = _match(ce, templates)
    f["match"] = (m[0], m[1], m[2]) if m else None
    return f, gray.astype(np.int16)


def _rolling_median(x, w):
    out = np.empty_like(x)
    for i in range(len(x)):
        a = max(0, i - w)
        out[i] = np.median(x[a:i + 1]) if i > a else x[i]
    return out


class Tracker:
    """Turns a stream of frame features into per-second event scores, with the stream's own
    rolling baseline (works for a 10-hour VOD and for a live stream fed segment by segment)."""

    def __init__(self, match_thr=0.42):
        self.hist = collections.deque(maxlen=FPS * 300)      # 5 min of frames
        self.templates = _templates()
        self.prev = None
        self.thr = match_thr
        self.cooldown = {}

    def add(self, t, rgb):
        f, self.prev = frame_features(rgb, self.prev, self.templates)
        f["t"] = t
        h = self.hist
        score, label = 0.0, None
        if len(h) >= FPS * 20:
            luma = np.array([x["luma"] for x in h], np.float32)
            sat = np.array([x["sat"] for x in h], np.float32)
            mot = np.array([x["motion"] for x in h], np.float32)
            ban = np.array([x["banner"] for x in h], np.float32)
            l_med, s_med = float(np.median(luma[-FPS * 10:])), float(np.median(sat[-FPS * 30:]))
            m_med = float(np.median(mot))
            m_mad = float(np.median(np.abs(mot - m_med))) + 0.5
            b_med = float(np.median(ban[-FPS * 20:]))
            parts = {
                "flash": 1.5 if f["luma"] - l_med > 35 else 0.0,
                "drained": 2.0 if s_med > 18 and f["sat"] < 0.42 * s_med else 0.0,
                "chaos": min(2.0, max(0.0, (f["motion"] - m_med) / (4 * m_mad) - 1.0)),
                "banner": 1.5 if f["banner"] - b_med > 0.07 and f["banner"] > 0.10 else 0.0,
            }
            label = max(parts, key=parts.get)
            score = sum(parts.values())
            if parts[label] <= 0:
                label = None
            else:
                label = LABELS[label]
        if f["match"] and f["match"][2] >= self.thr:
            name, w, _c = f["match"]
            if t - self.cooldown.get(name, -1e9) > 8:        # one hit per showing of the screen
                score += w
                label = name
                self.cooldown[name] = t
            else:
                score += 0.5 * w
                label = name
        h.append(f)
        return score, label


def track(path, n, fps=FPS, on_progress=None):
    """Per-second game-event score (array of n) and labels {second: label} for a whole video."""
    tr = Tracker()
    score = np.zeros(n, np.float32)
    labels = {}
    for k, (t, rgb) in enumerate(iter_frames(path, fps)):
        sc, lab = tr.add(t, rgb)
        i = int(t)
        if 0 <= i < n and sc > score[i]:
            score[i] = sc
            if lab:
                labels[i] = lab
        if on_progress and k % (fps * 600) == 0:
            on_progress(t)
    # a little smoothing: events usually span 1-3 s
    sm = np.maximum(score, np.maximum(np.roll(score, 1), np.roll(score, -1)) * 0.6)
    return sm, labels


def segment_scores(tracker, path, t0):
    """Live: feed one recorded segment. Returns [(abs_second, score, label)]."""
    out = {}
    for t, rgb in iter_frames(path):
        sc, lab = tracker.add(t0 + t, rgb)
        i = int(t0 + t)
        if sc > out.get(i, (0, None))[0]:
            out[i] = (sc, lab)
    return [(i, v[0], v[1]) for i, v in sorted(out.items())]


# ---------------------------------------------------------------- HUD (minimap, kill feed...)


def _near(a, b, gap):
    """True if box b touches box a (both [x, y, w, h], 0..1) within gap."""
    return not (b[0] > a[0] + a[2] + gap or b[0] + b[2] < a[0] - gap or
                b[1] > a[1] + a[3] + gap or b[1] + b[3] < a[1] - gap)


def detect_hud(path, duration, inset=None, n=24):
    """Screen-locked HUD pieces: edges that stay in the same place while the game world moves.
    Returns up to 2 boxes [{"zone": "tr"|"tl"|"br"|"bl", "box": [x, y, w, h]}] normalised 0..1."""
    cv2 = _cv2()
    if not duration or duration < 6:
        return []
    fps = max(0.2, min(2.0, n / duration))
    edges, grays = [], []
    for _t, rgb in iter_frames(path, fps):
        g = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        grays.append(g.astype(np.float32))
        edges.append(cv2.Canny(g, 70, 160) > 0)
        if len(edges) >= n:
            break
    if len(edges) < 8:
        return []
    persist = np.mean(edges, axis=0)
    world_motion = np.std(np.stack(grays), axis=0)
    if float(np.median(world_motion)) < 6:      # static screen (menu, paused): nothing to tell apart
        return []
    mask = (persist > 0.6).astype(np.uint8)
    if inset:
        x, y, w, h = inset
        mask[int(y * FH):int((y + h) * FH) + 1, int(x * FW):int((x + w) * FW) + 1] = 0
    mask = cv2.dilate(mask, np.ones((7, 7), np.uint8))
    num, _lab, stats, _c = cv2.connectedComponentsWithStats(mask, 8)
    zones = {"tr": (0.62, 0.0, 1.0, 0.42), "tl": (0.0, 0.0, 0.38, 0.42),
             "br": (0.62, 0.58, 1.0, 1.0), "bl": (0.0, 0.58, 0.38, 1.0)}
    best = {}
    for i in range(1, num):
        x, y, w, h, area = stats[i]
        fx, fy, fw, fh = x / FW, y / FH, w / FW, h / FH
        a = fw * fh
        if not (0.004 <= a <= 0.09) or fw > 0.36 or fh > 0.42:
            continue
        cx, cy = fx + fw / 2, fy + fh / 2
        for z, (x0, y0, x1, y1) in zones.items():
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                dens = area / float(w * h)
                px_aspect = (w * 16 / 9) / float(h)     # FW x FH is 16:9, w/h in real pixels
                if z in ("tr", "tl") and px_aspect < 1.2:
                    continue                            # a tall text column up top is the stream chat, not HUD
                if z in ("br", "bl") and px_aspect > 2.2:
                    continue                            # a wide strip in a bottom corner is a stream overlay
                if z in ("br", "bl") and a < 0.012:
                    continue                            # a sliver of the minimap, not the whole thing
                if inset and _near(inset, (fx, fy, fw, fh), 0.06):
                    continue                            # follower/sub counters glued to the webcam
                if dens > 0.25 and (z not in best or a > best[z]["a"]):
                    best[z] = {"zone": z, "box": [round(fx, 4), round(fy, 4), round(fw, 4), round(fh, 4)], "a": a}
    out = sorted(best.values(), key=lambda b: -b["a"])[:2]
    for b in out:
        b.pop("a")
        x, y, w, h = b["box"]                     # a little breathing room around the HUD piece
        b["box"] = [float(v) for v in [max(0, x - 0.01), max(0, y - 0.015), min(1 - max(0, x - 0.01), w + 0.02),
                    min(1 - max(0, y - 0.015), h + 0.03)]]
    return out


# ---------------------------------------------------------------- screen layout scan
SW, SH = 640, 360


def _gray_frames(path, duration, n=20):
    cv2 = _cv2()
    fps = max(0.2, min(2.0, n / max(duration, 1.0)))
    out = []
    for _t, rgb in iter_frames(path, fps, size=(SW, SH)):
        out.append(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY))
        if len(out) >= n:
            break
    return out


def _webcam_rect(persist, face):
    """The real webcam rectangle around a streamer's face: the overlay border is a straight edge that
    stays put in every frame, so look for the four persistent lines that box the face in."""
    H, W = persist.shape
    fcx, fcy, fw, fh = face[0] * W, face[1] * H, face[2] * W, face[3] * H
    fw, fh = max(fw, 4), max(fh, 4)

    def vscore(x, y0, y1):
        if x <= 0 or x >= W - 1:
            return 1.0                                  # the frame edge is a border too
        y0, y1 = max(0, int(y0)), min(H, int(y1))
        if y1 - y0 < 3:
            return 0.0
        return float(persist[y0:y1, max(0, x - 1):x + 2].max(axis=1).mean())

    def hscore(y, x0, x1):
        if y <= 0 or y >= H - 1:
            return 1.0
        x0, x1 = max(0, int(x0)), min(W, int(x1))
        if x1 - x0 < 3:
            return 0.0
        return float(persist[max(0, y - 1):y + 2, x0:x1].max(axis=0).mean())

    def cands(lo, hi, fn, edge):
        lo, hi = int(max(0, lo)), int(min(hi, (W if fn is vscore else H) - 1))
        sc = [(fn(v), v) for v in range(lo, hi + 1)]
        sc = [c for c in sc if c[0] >= 0.35]
        sc.sort(reverse=True)
        keep = []
        for c in sc:
            if all(abs(c[1] - k[1]) > 3 for k in keep):
                keep.append(c)
            if len(keep) >= 6:
                break
        vals = [k[1] for k in keep]
        if edge is not None and edge not in vals and lo <= edge <= hi:
            vals.append(edge)
        return vals

    ys0, ys1 = fcy - 1.2 * fh, fcy + 1.2 * fh
    xs0, xs1 = fcx - 1.2 * fw, fcx + 1.2 * fw
    L = cands(fcx - 0.42 * W, fcx - 0.9 * fw, lambda x, a=ys0, b=ys1: vscore(x, a, b), 0)
    R = cands(fcx + 0.9 * fw, fcx + 0.42 * W, lambda x, a=ys0, b=ys1: vscore(x, a, b), W - 1)
    T = cands(fcy - 0.4 * H, fcy - 0.9 * fh, lambda y, a=xs0, b=xs1: hscore(y, a, b), 0)
    B = cands(fcy + 0.9 * fh, fcy + 0.45 * H, lambda y, a=xs0, b=xs1: hscore(y, a, b), H - 1)
    best = None
    for l in L:
        for r in R:
            w = r - l
            for t in T:
                for b in B:
                    h = b - t
                    if h < 8 or w < 8:
                        continue
                    if not (0.95 <= w / h <= 2.3) or not (0.09 <= fh / h <= 0.6):
                        continue
                    if w * h > 0.3 * W * H:
                        continue
                    sides = [vscore(l, t, b), vscore(r, t, b), hscore(t, l, r), hscore(b, l, r)]
                    if sum(1 for v in sides if v == 1.0) >= 3:
                        continue                        # three frame edges = not a box, just the screen
                    sc = min(sides)
                    key = (round(sc, 2), w * h)
                    if best is None or key > best[0]:
                        best = (key, (l, t, w, h))
    if not best or best[0][0] < 0.55:
        return None
    l, t, w, h = best[1]
    return [round(l / W, 4), round(t / H, 4), round((w + 1) / W, 4), round((h + 1) / H, 4)]


def _subtitle_band(grays, avoid=None):
    """Top of the game's own subtitle band (bottom-centre text that comes and goes), as a 0..1 y.
    Zippet's captions already say those lines, so the crop can leave the game's copy out."""
    cv2 = _cv2()
    H, W = grays[0].shape
    y0, y1, x0, x1 = int(0.70 * H), int(0.975 * H), int(0.18 * W), int(0.82 * W)
    rows, hits = np.zeros(y1 - y0), 0
    tops = []
    for g in grays:
        roi = g[y0:y1, x0:x1]
        txt = (roi > 185) & (cv2.dilate(cv2.Canny(roi, 80, 200), np.ones((3, 3), np.uint8)) > 0)
        per_row = txt.mean(axis=1)
        on = per_row > 0.025
        if on.sum() < 4 or on.sum() > 0.6 * len(on):
            continue
        ys, xs = np.nonzero(txt[on.nonzero()[0].min():on.nonzero()[0].max() + 1])
        if len(xs) < 30:
            continue
        cxm = (xs.mean() + x0) / W
        spread = (np.percentile(xs, 95) - np.percentile(xs, 5)) / W
        if not (0.38 <= cxm <= 0.62) or spread < 0.12:
            continue                                  # not centred line(s) of text
        hits += 1
        rows += on
        tops.append(on.nonzero()[0].min())
    n = len(grays)
    if hits < max(3, 0.2 * n):
        return None
    if (rows > 0.9 * n).sum() > 3:
        return None                                   # never changes: a static HUD/logo, not dialogue
    top = (np.percentile(tops, 10) + y0) / H - 0.025
    return round(float(min(0.92, max(0.72, top))), 4)


def scan_screen(path, duration, face_inset=None, n=20):
    """One pass over the frames: the exact webcam rectangle (when a face inset was found) and the
    game subtitle band. {"inset": [x, y, w, h] | None, "subband": y | None}"""
    cv2 = _cv2()
    out = {"inset": None, "subband": None}
    if not duration or duration < 4:
        return out
    grays = _gray_frames(path, duration, n)
    if len(grays) < 6:
        return out
    if face_inset:
        persist = np.mean([cv2.dilate(cv2.Canny(g, 60, 150), np.ones((2, 2), np.uint8)) > 0 for g in grays], axis=0)
        out["inset"] = _webcam_rect(persist, face_inset)
    out["subband"] = _subtitle_band(grays)
    return out
