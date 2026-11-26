"""Smart reframing: turn a 16:9 clip into 9:16 (or 4:5, 1:1) the way an editor would.

Per scene it picks one layout:
  TRACK      one person (or a tight group): crop follows them with a calm, smoothed camera and
             zooms in when they are small in the frame
  STACK      two people far apart talking or reacting: each gets half the screen, both always visible
  CAMSPLIT   gameplay with a webcam in a corner: streamer's cam on top, gameplay underneath
  FIT        no people / crowd / pure gameplay: the whole picture over a blurred copy of itself
  PASS       16:9 output: nothing to reframe

Ideas adapted from OpenShorts (MIT, github.com/mutonby/openshorts): per-scene layout choice,
the "heavy tripod" camera with jump confirmation, the two-shot stack test, the corner-anchored
webcam inset, and per-frame crop commands sent to ffmpeg.
"""
import json
import math
import os
import subprocess
import threading

import numpy as np

ASPECTS = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
SAMPLE_FPS = 5
ANALYSIS_W = 640
OUT_FPS = 30
_tl = threading.local()       # frame rate of the render running in this thread (30 or 60)


def _ofps():
    return getattr(_tl, "fps", OUT_FPS)


def pick_fps(src_fps, setting="auto"):
    """auto: keep 60 fps footage at 60 (smooth gameplay), everything else 30."""
    if str(setting) == "60":
        return 60 if src_fps >= 45 else 30
    if str(setting) == "30":
        return 30
    return 60 if src_fps >= 45 else 30


# ---------------------------------------------------------------- probing / sampling
def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,r_frame_rate:format=duration", "-of", "json", path],
                         capture_output=True, text=True, timeout=60)
    d = json.loads(out.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    num, _, den = (st.get("r_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    return int(st.get("width", 1920)), int(st.get("height", 1080)), fps or 30.0, float(d.get("format", {}).get("duration", 0))


class FaceDetector:
    """MediaPipe face detection (bundled models in mediapipe 0.10.14). Returns relative boxes."""

    def __init__(self):
        self.ok = False
        try:
            import mediapipe as mp
            fd = mp.solutions.face_detection
            self.full = fd.FaceDetection(model_selection=1, min_detection_confidence=0.5)    # up to ~5 m
            self.near = fd.FaceDetection(model_selection=0, min_detection_confidence=0.55)   # close faces
            self.ok = True
        except Exception:  # noqa: BLE001
            self.ok = False
        self.pose = None
        try:                                    # body fallback: back to camera, face turned away, far away
            import mediapipe as mp
            self.pose = mp.solutions.pose.Pose(static_image_mode=True, model_complexity=0,
                                               min_detection_confidence=0.5)
        except Exception:  # noqa: BLE001
            self.pose = None

    @staticmethod
    def _boxes(res):
        out = []
        for d in (res.detections or []) if res else []:
            b = d.location_data.relative_bounding_box
            x, y, w, h = max(0.0, b.xmin), max(0.0, b.ymin), b.width, b.height
            if w > 0.004 and h > 0.004:
                out.append([round(x, 4), round(y, 4), round(min(w, 1 - x), 4), round(min(h, 1 - y), 4),
                            round(float(d.score[0]), 3)])
        return out

    def detect(self, bgr):
        if not self.ok:
            return []
        import cv2
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        boxes = self._boxes(self.full.process(rgb))
        near = self._boxes(self.near.process(rgb))
        for nb in near:                                  # merge, skipping duplicates
            if all(_iou(nb, b) < 0.3 for b in boxes):
                boxes.append(nb)
        if not boxes and self.pose is not None:
            body = self._body(rgb)
            if body:
                boxes.append(body)
        return boxes

    def _body(self, rgb):
        """A head-sized box from body landmarks, so the camera keeps the person when no face is visible."""
        try:
            res = self.pose.process(rgb)
        except Exception:  # noqa: BLE001
            return None
        if not res or not res.pose_landmarks:
            return None
        lm = res.pose_landmarks.landmark
        nose, ls, rs = lm[0], lm[11], lm[12]
        if max(ls.visibility, rs.visibility) < 0.5 and nose.visibility < 0.5:
            return None
        h, w = rgb.shape[:2]
        sw = abs(ls.x - rs.x)
        fw = max(0.03, sw * 0.55)
        fh = fw * w / h
        if nose.visibility >= 0.4:
            cx, cy = nose.x, nose.y
        else:
            cx, cy = (ls.x + rs.x) / 2, min(ls.y, rs.y) - fh * 0.9
        x, y = max(0.0, cx - fw / 2), max(0.0, cy - fh / 2)
        return [round(x, 4), round(y, 4), round(min(fw, 1 - x), 4), round(min(fh, 1 - y), 4), 0.5]


def _iou(a, b):
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def analyze(path, detector=None):
    """One pass over the clip at 5 fps / 640 px: faces per sample + scene cuts."""
    import cv2
    W, H, fps, dur = probe(path)
    aw = ANALYSIS_W
    ah = int(round(H * aw / W / 2)) * 2
    det = detector or FaceDetector()
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-i", path, "-vf", f"fps={SAMPLE_FPS},scale={aw}:{ah}",
                          "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    size = aw * ah * 3
    samples, cuts, prev_hist, i = [], [], None, 0
    while True:
        buf = p.stdout.read(size)
        if len(buf) < size:
            break
        frame = np.frombuffer(buf, np.uint8).reshape(ah, aw, 3)
        t = i / SAMPLE_FPS
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [24, 16], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        if prev_hist is not None:
            corr = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL)
            if corr < 0.55 and (not cuts or t - cuts[-1] >= 0.8):
                cuts.append(round(t, 2))
        prev_hist = hist
        dark = float(frame.mean()) < 16
        samples.append({"t": round(t, 2), "dark": dark, "faces": [] if dark else det.detect(frame)})
        i += 1
    p.wait()
    return {"w": W, "h": H, "fps": fps, "duration": dur or len(samples) / SAMPLE_FPS,
            "samples": samples, "cuts": cuts, "detector": bool(getattr(det, "ok", True))}


# ---------------------------------------------------------------- planning
MIN_FACE_H = 0.045          # smaller faces are background people
MAIN_FACE_RATIO = 0.35      # a face counts as "main" if its area is >= 35 % of the largest


def _main_faces(faces):
    fs = [f for f in faces if f[3] >= MIN_FACE_H]
    if not fs:
        return []
    big = max(f[2] * f[3] for f in fs)
    return sorted([f for f in fs if f[2] * f[3] >= MAIN_FACE_RATIO * big], key=lambda f: f[0])


def inset_face(samples):
    """Median face of a corner/side webcam inset as [cx, cy, w, h] (0..1), or None."""
    box = detect_inset(samples, _face=True)
    return box


def detect_inset(samples, _face=False):
    """Webcam composited into a corner of a game/screen recording: a small face, off-centre,
    near a side edge, that barely moves for most of the clip."""
    cands = []
    for s in samples:
        for f in s["faces"]:
            cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
            if f[3] < 0.22 and abs(cx - 0.5) > 0.18 and (cx < 0.33 or cx > 0.67):
                cands.append((cx, cy, f[2], f[3], s["t"]))
    usable = [s for s in samples if not s["dark"]]
    if not usable or not cands:
        return None
    # the webcam face sits on the SAME spot every time it is seen; game characters wander. The face
    # detector misses a small cam face in many frames, so a steady spot seen in a fifth of them is enough.
    # a character standing still in one scene also makes a steady spot, so the cam is the spot that
    # keeps coming back across the WHOLE clip (counted in 4-second slices)
    dur = max(s["t"] for s in samples) or 1.0
    slices = max(1, int(dur // 4) + 1)

    def spread(c):
        return len({int(d[4] // 4) for d in cands if abs(d[0] - c[0]) < 0.035 and abs(d[1] - c[1]) < 0.05})

    best = max(cands, key=spread)
    near = [c for c in cands if abs(c[0] - best[0]) < 0.035 and abs(c[1] - best[1]) < 0.05]
    if len(near) < 4 or spread(best) < max(3, 0.35 * slices):
        return None
    if np.std([c[0] for c in near]) > 0.02 or np.std([c[1] for c in near]) > 0.03:
        return None
    cx = float(np.median([c[0] for c in near])); cy = float(np.median([c[1] for c in near]))
    fw = float(np.median([c[2] for c in near])); fh = float(np.median([c[3] for c in near]))
    if _face:
        return [float(cx), float(cy), fw, fh]
    # a webcam frames head and shoulders: grow the face box into a 16:9-ish rectangle
    bh = min(0.42, max(0.16, fh * 2.6))
    # on a 16:9 frame a 16:9 webcam is as wide (in frame fractions) as it is tall
    bw = min(0.45, max(bh, fw * 3.2))
    x = cx - bw / 2
    y = cy - bh * 0.45
    # snap to the nearest edges when close (insets are pinned to corners)
    if x < 0.06: x = 0.0
    if x + bw > 0.94: x = 1.0 - bw
    if y < 0.08: y = 0.0
    if y + bh > 0.92: y = 1.0 - bh
    x = min(max(0.0, x), 1 - bw); y = min(max(0.0, y), 1 - bh)
    return [round(float(x), 4), round(float(y), 4), round(float(bw), 4), round(float(bh), 4)]


def _inset_present(samples, box):
    hit = 0
    ok = [s for s in samples if not s["dark"]]
    for s in ok:
        if any(box[0] <= f[0] + f[2] / 2 <= box[0] + box[2] and box[1] <= f[1] + f[3] / 2 <= box[1] + box[3]
               for f in s["faces"]):
            hit += 1
    return hit / len(ok) if ok else 0.0


def scenes_from(analysis):
    dur = analysis["duration"]
    edges = [0.0] + [c for c in analysis["cuts"] if 0.5 < c < dur - 0.5] + [dur]
    out = []
    for a, b in zip(edges, edges[1:]):
        if b - a > 0.05:
            out.append([a, b])
    return out


def crop_size(W, H, aspect):
    ch, cw = H, H * aspect
    if cw > W:
        cw, ch = W, W / aspect
    return cw, ch


def plan(analysis, out_aspect, mode="auto"):
    """List of segments: {start, end, layout, ...}. Coordinates are source pixels.
    Layouts are chosen moment by moment inside each scene (tight on one person, split when two people
    are on screen apart, pull out for a crowd), then very short runs are absorbed by a neighbour."""
    W, H = analysis["w"], analysis["h"]
    tw, th = ASPECTS[out_aspect]
    a_out = tw / th
    if out_aspect == "16:9" or W / H <= a_out * 1.02:
        return [{"start": 0.0, "end": analysis["duration"], "layout": "PASS"}]
    samples = analysis["samples"]
    inset = None
    if mode == "auto":
        inset = analysis.get("inset")
        if not inset:
            guess = detect_inset(samples)
            # the screen scan found no webcam border: only trust a guess the face detector sees a lot
            if guess and (analysis.get("scan_v") != 2 or _inset_present(samples, guess) >= 0.35):
                inset = guess
    band = analysis.get("subband")
    # a cam that is on screen for most of the clip keeps the cam + gameplay layout the whole way:
    # flipping between split and full-screen crops looks broken and cuts the cam in half
    # a cam whose border the screen scan confirmed is there the whole time, even when the face
    # detector misses the face
    steady_cam = bool(inset) and _inset_present(samples, inset) >= 0.12
    segs = []
    for a, b in scenes_from(analysis):
        ss = [s for s in samples if a <= s["t"] < b and not s["dark"]]
        if mode == "fit":
            segs.append({"start": a, "end": b, "layout": "FIT"})
            continue
        if mode == "fill":
            segs.append(dict(start=a, end=b, **_track(ss, W, H, a_out, center_only=True)))
            continue
        # share of moments where a big face fills the frame (real-life / face-cam scenes, not a one-off
        # close-up of a game character)
        big_share = (sum(1 for x in ss if any(f[3] >= 0.3 for f in _main_faces(x["faces"]))) / len(ss)) if ss else 0
        present = _inset_present(ss, inset) if inset and ss else 0
        # with a steady cam the layout never switches: cam on top, gameplay under, start to finish
        if inset and ss and (steady_cam or (big_share < 0.35 and present >= 0.4)):
            # a square frame has no room for two bands: show the whole game screen instead
            segs.append({"start": a, "end": b, "layout": "FIT"} if out_aspect == "1:1" else
                        {"start": a, "end": b, "layout": "CAMSPLIT", "box": inset, "hud": analysis.get("hud") or [],
                         "band": band})
            continue
        if steady_cam and not ss:
            segs.append({"start": a, "end": b, "layout": "CAMSPLIT", "box": inset, "hud": analysis.get("hud") or [],
                         "band": band})
            continue
        for ra, rb, label in _runs(ss, a, b, W, H, a_out):
            rs = [s for s in ss if ra <= s["t"] < rb]
            segs.append(dict(start=ra, end=rb, **_layout_for(label, rs, W, H, a_out)))
    # a gameplay clip (mostly whole-screen scenes) stays on the whole screen: no cutting into a
    # zoomed crop for a cutscene close-up and back again
    tot = sum(sg["end"] - sg["start"] for sg in segs) or 1.0
    fit = sum(sg["end"] - sg["start"] for sg in segs if sg["layout"] == "FIT")
    gamey = bool(analysis.get("hud")) or bool(analysis.get("subband"))      # HUD / game subtitles on screen
    if not inset and th_ratio_tall(out_aspect) and (fit / tot >= 0.6 or (gamey and fit / tot >= 0.35)):
        segs = [dict(sg, layout="FIT") if sg["layout"] == "TRACK" else sg for sg in segs]
        for sg in segs:
            if sg["layout"] == "FIT":
                for k in ("path", "cw", "ch", "zoom_base"):
                    sg.pop(k, None)
    segs = _absorb_short(segs)
    if band and band < 0.95:
        for sg in segs:
            if sg["layout"] in ("TRACK", "FIT"):
                # the game's own subtitle line: zoomed out of a crop, blurred on the full screen
                sg["band"] = band
    return segs


def _label(s, W, cw):
    m = _main_faces(s["faces"])
    if not m:
        return "none"
    if len(m) == 1:
        return "one"
    areas = sorted((f[2] * f[3] for f in m), reverse=True)
    if areas[1] < 0.45 * areas[0]:
        return "one"                                    # one star + someone smaller nearby: stay on the star
    span = (max(f[0] + f[2] for f in m) - min(f[0] for f in m)) * W
    if span * 1.25 <= cw:
        return "group"                                  # everyone fits in one crop
    return "pair" if len(m) == 2 else "crowd"


def _runs(ss, a, b, W, H, a_out):
    """Split a scene into stretches with a stable framing need (2 s majority vote, >= 2.5 s runs)."""
    if not ss:
        return [(a, b, "none")]
    cw, _ch = crop_size(W, H, a_out)
    raw = [_label(s, W, cw) for s in ss]
    k = 5
    voted = []
    for i in range(len(raw)):
        win = raw[max(0, i - k):i + k + 1]
        counts = {lab: win.count(lab) for lab in set(win)}
        # a missed detection should not drop the subject: people win unless "none" clearly dominates
        if len(counts) > 1 and counts.get("none", 0) < len(win) * 0.7:
            counts.pop("none", None)
        voted.append(max(counts, key=lambda lab: counts[lab]))
    runs = []
    for s, lab in zip(ss, voted):
        if runs and runs[-1][2] == lab:
            runs[-1][1] = s["t"]
        else:
            runs.append([s["t"], s["t"], lab])
    out = []
    for i, (ra, _rb, lab) in enumerate(runs):
        start = a if i == 0 else ra
        end = runs[i + 1][0] if i + 1 < len(runs) else b
        out.append([start, end, lab])
    merged = []
    for r in out:
        if merged and r[1] - r[0] < 2.5:
            merged[-1][1] = r[1]                        # too short to deserve its own framing
        elif len(merged) == 1 and merged[0][1] - merged[0][0] < 2.5:
            merged[0][1], merged[0][2] = r[1], r[2]
        else:
            merged.append(r)
    return [tuple(r) for r in merged]


def _layout_for(label, rs, W, H, a_out):
    if label in ("none", "crowd") or not rs:
        # nobody, or a room full of people: keep the whole picture (gameplay, b-roll, stage screens)
        return {"layout": "FIT"}
    if label == "pair":
        both = [m for m in (_main_faces(s["faces"]) for s in rs) if len(m) >= 2]
        if len(both) >= max(3, len(rs) * 0.4):
            return _stack(both, W, H, a_out)
        return _track(rs, W, H, a_out, group=True)
    return _track(rs, W, H, a_out, group=(label == "group"))


def th_ratio_tall(out_aspect):
    try:
        a, b = (float(x) for x in str(out_aspect).split(":"))
        return b / a >= 1.5
    except ValueError:
        return False


def _absorb_short(segs, min_len=1.2):
    """A segment shorter than min_len (a whip pan, a detection blip) takes its neighbour's look."""
    if not segs:
        return segs
    out = []
    for sg in segs:
        if out and sg["end"] - sg["start"] < min_len:
            out[-1]["end"] = sg["end"]
        else:
            out.append(sg)
    if len(out) > 1 and out[0]["end"] - out[0]["start"] < min_len:
        out[1]["start"] = out[0]["start"]
        out.pop(0)
    merged = []
    for sg in out:
        if merged and sg["layout"] in ("FIT", "CAMSPLIT") and merged[-1]["layout"] == sg["layout"] \
                and merged[-1].get("box") == sg.get("box"):
            merged[-1]["end"] = sg["end"]
        else:
            merged.append(sg)
    return merged


def _stack(both, W, H, a_out):
    """Two people side by side -> left on top, right underneath."""
    panel_aspect = a_out * 2                              # each half of the output
    people = []
    for idx in (0, -1):
        cx = float(np.median([m[idx][0] + m[idx][2] / 2 for m in both])) * W
        cy = float(np.median([m[idx][1] + m[idx][3] / 2 for m in both])) * H
        fh = float(np.median([m[idx][3] for m in both])) * H
        ch = min(H, max(fh * 3.6, H * 0.45))
        cw = ch * panel_aspect
        if cw > W * 0.5 + fh:                              # keep the two crops from overlapping much
            cw = W * 0.5 + fh
            ch = cw / panel_aspect
        x = min(max(0.0, cx - cw / 2), W - cw)
        y = min(max(0.0, cy - ch * 0.5), H - ch)
        people.append([round(x), round(y), round(cw), round(ch)])
    return {"layout": "STACK", "top": people[0], "bottom": people[1]}


def _keep_box(faces, W, H):
    """What must stay on screen for a set of faces: head and shoulders with some margin,
    in source pixels as (left, right, top, bottom)."""
    l = min((f[0] - f[2] * 0.6) for f in faces) * W
    r = max((f[0] + f[2] * 1.6) for f in faces) * W
    top = min((f[1] - f[3] * 0.55) for f in faces) * H                 # headroom above the hair
    bot = max((f[1] + f[3] * 2.2) for f in faces) * H                  # chin + shoulders
    return max(0.0, l), min(float(W), r), max(0.0, top), min(float(H), bot)


def _track(ss, W, H, a_out, group=False, center_only=False):
    """Camera path for one subject (or the centre of a tight group)."""
    cw, ch = crop_size(W, H, a_out)
    targets, keeps, sizes, real = [], [], [], 0
    for s in ss:
        m = _main_faces(s["faces"])
        if center_only or not m:
            targets.append(None); keeps.append(None)
            continue
        use = m if group else [max(m, key=lambda f: f[2] * f[3])]
        l, r, top, bot = _keep_box(use, W, H)
        targets.append(((l + r) / 2, (min(f[1] for f in use) + max(f[3] for f in use) / 2) * H))
        keeps.append((l, r, top, bot))
        sizes.append(max(f[3] for f in use))
        real += 1 if all(len(f) < 5 or f[4] > 0.5 for f in use) else 0       # body estimates score 0.5
    # Zoom in a little on ONE clearly detected, steady face that is small in the frame.
    # Never for groups or body estimates, and never so far that the keep-box would not fit.
    zoom = 1.0
    if sizes and not center_only and not group and real >= 0.8 * len(sizes):
        fh = float(np.median(sizes))
        steady = float(np.std(sizes)) <= 0.35 * fh
        xs_seen = [t[0] for t in targets if t]
        calm = float(np.std(xs_seen)) <= 0.08 * W if xs_seen else True    # fast action needs room: no zoom
        if steady and calm:
            zoom = float(np.clip(0.15 / max(fh, 1e-3), 1.0, 1.15))
    widest = max((k[1] - k[0] for k in keeps if k), default=0.0)
    if widest:
        zoom = min(zoom, max(1.0, cw / (widest * 1.1)))                 # the subject must fit with margin
    zw, zh = cw / zoom, ch / zoom
    times = [s["t"] for s in ss]
    xs, ys = _smooth_path(times, targets, W, H, zw, zh, keeps)
    if sizes and float(np.median(sizes)) < 0.13 and not group:
        # small faces = gameplay characters: show the whole game screen, never a zoomed crop that
        # chases them back and forth
        return {"layout": "FIT"}
    path = []
    for t, x, y, k in zip(times, xs, ys, keeps):
        path.append([t, x, y] + ([round(k[0]), round(k[1]), round(k[2])] if k else []))
    return {"layout": "TRACK", "cw": round(zw), "ch": round(zh), "zoom_base": round(zoom, 3), "path": path}


def _contain(x, y, k, cw, ch, W, H):
    """Shift the crop the least amount so the keep-box k is inside it."""
    if k:
        l, r, top, _bot = k
        if r - l <= cw:
            if l < x:
                x = l
            elif r > x + cw:
                x = r - cw
        else:
            x = (l + r) / 2 - cw / 2                     # wider than the crop: centre it
        if top < y:
            y = top
    return min(max(0.0, x), W - cw), min(max(0.0, y), H - ch)


def _smooth_path(times, targets, W, H, cw, ch, keeps=None):
    """'Heavy tripod': hold still inside a dead zone, confirm big jumps, ease towards the target.
    Hard rule on top: the subject's head and shoulders are never cut off."""
    keeps = keeps or [None] * len(targets)
    known = [t for t in targets if t]
    if not known:
        x = (W - cw) / 2; y = (H - ch) / 2
        return [round(x)] * len(times), [round(y)] * len(times)
    filled, last, kfilled, klast = [], known[0], [], next((k for k in keeps if k), None)
    for t, k in zip(targets, keeps):                          # hold the last position through misses
        last = t or last
        klast = k or klast
        filled.append(last)
        kfilled.append(klast)
    dead = cw * 0.18
    cur_x, cur_y = filled[0]
    pending, count = None, 0
    xs, ys = [], []
    for (tx, ty), k in zip(filled, kfilled):
        dx = tx - cur_x
        if abs(dx) > cw * 0.45:                             # far jump: must repeat before we follow
            if pending is not None and abs(tx - pending) < cw * 0.2:
                count += 1
            else:
                pending, count = tx, 1
            if count >= 4:                              # ~0.8 s of the new spot before we move
                cur_x += dx * 0.5
                pending, count = None, 0
        elif abs(dx) > dead:
            cur_x += (dx - math.copysign(dead, dx)) * 0.15
            pending, count = None, 0
        cur_y += (ty - cur_y) * 0.1
        x = min(max(0.0, cur_x - cw / 2), W - cw)
        y = min(max(0.0, cur_y - ch * 0.38), H - ch)
        x, y = _contain(x, y, k, cw, ch, W, H)
        cur_x = x + cw / 2                                    # the camera really is where it was forced to
        xs.append(x); ys.append(y)
    # light moving average for silk-smooth motion, then re-apply the keep-in-frame rule
    k5 = 11                                                  # ~2 s window at 5 fps samples
    if len(xs) >= k5:
        pad = k5 // 2
        xs = list(np.convolve(np.pad(xs, pad, mode="edge"), np.ones(k5) / k5, mode="valid"))
        ys = list(np.convolve(np.pad(ys, pad, mode="edge"), np.ones(k5) / k5, mode="valid"))
        for i in range(len(xs)):
            xs[i], ys[i] = _contain(xs[i], ys[i], kfilled[i], cw, ch, W, H)
    return [round(v) for v in xs], [round(v) for v in ys]


# ---------------------------------------------------------------- trimming / punch-in
def window(analysis, t0, t1):
    """The analysis of the part of the footage between t0 and t1, with times starting at 0."""
    a = dict(analysis)
    a["samples"] = [dict(s, t=round(s["t"] - t0, 2)) for s in analysis["samples"] if t0 <= s["t"] < t1]
    a["cuts"] = [round(c - t0, 2) for c in analysis["cuts"] if t0 < c < t1]
    a["duration"] = t1 - t0
    return a


def emphasis_times(raw, t0, dur, max_count=None, strict=False):
    """Loudest moments (shouts, big reactions) in the window, at least 6 s apart.
    strict: only real spikes (well above the clip's own loudness), for zooms."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}", "-i", raw, "-vn", "-ac", "1",
                        "-ar", "8000", "-f", "s16le", "-"], capture_output=True, timeout=300)
    a = np.frombuffer(p.stdout, np.int16).astype(np.float32)
    step = 800                                              # 0.1 s
    n = len(a) // step
    if n < 30:
        return []
    rms = np.sqrt(np.mean(a[:n * step].reshape(n, step) ** 2, axis=1)) + 1e-6
    db = 20 * np.log10(rms / 32768.0)
    sm = np.convolve(db, np.ones(5) / 5, mode="same")
    thr = float(np.mean(sm) + 1.6 * np.std(sm))
    if strict:
        thr = max(float(np.mean(sm) + 2.2 * np.std(sm)), float(np.median(sm)) + 8.0)
    picks = []
    for i in np.argsort(-sm):
        t = i / 10.0
        if sm[i] < thr or t < 1.0 or t > dur - 1.5:
            continue
        if all(abs(t - q) >= 6.0 for q in picks):
            picks.append(t)
        if len(picks) >= (max_count or max(1, int(dur // 12))):
            break
    return sorted(picks)


PUNCH_ZOOM = 1.08
PUNCH_LEN = 2.2


def _punch_safe(sg, a, b):
    """True if the subject's head and shoulders stay inside the punched-in crop for the whole beat."""
    z = PUNCH_ZOOM
    cw, ch = sg["cw"], sg["ch"]
    pw, ph = cw / z, ch / z
    pts = [p for p in sg["path"] if a - 0.2 <= p[0] <= b + 0.2]
    if not pts:
        return False
    for p in pts:
        if len(p) < 6:
            return False                                   # nobody tracked here: don't guess
        px = p[1] + (cw - pw) / 2
        py = p[2] + (ch - ph) * 0.4
        l, r, top = p[3], p[4], p[5]
        if l < px or r > px + pw or top < py:
            return False
    return True


def apply_punch_ins(segs, times):
    """Jump-zoom ~8 % closer for a beat on the biggest moments: only on calm TRACK shots that are
    not already zoomed, and only when nobody would be cut off."""
    out = []
    for sg in segs:
        if sg["layout"] != "TRACK" or not times or sg.get("zoom_base", 1.0) > 1.02:
            out.append(sg)
            continue
        cuts = [t for t in times if sg["start"] + 0.5 < t < sg["end"] - PUNCH_LEN - 0.3
                and _punch_safe(sg, t - 0.15, t - 0.15 + PUNCH_LEN)]
        cur = sg["start"]
        for t in cuts:
            a, b = t - 0.15, t - 0.15 + PUNCH_LEN
            if a - cur > 0.3:
                out.append(dict(sg, start=cur, end=a))
            out.append(dict(sg, start=a, end=b, zoom=PUNCH_ZOOM))
            cur = b
        out.append(dict(sg, start=cur, end=sg["end"]))
    return out


# ---------------------------------------------------------------- caption placement
def cam_float(seg, tw, th, W, H):
    """Facecam above the WHOLE gameplay screen (nothing cropped off the game): blurred backdrop, the
    cam box centred on top, the full 16:9 game right under it with the cam's own spot blurred out of
    it (it's already shown above). None for wide outputs, which keep the classic stacked split."""
    if th / tw < 1.5:
        return None
    bw, bh = seg["box"][2] * W, seg["box"][3] * H
    cam_aspect = min(1.9, max(1.15, bw / max(bh, 1)))
    cam_w = _even(tw * 0.66)
    cam_h = _even(cam_w / cam_aspect)
    # the cam is shown big above, so trim it off the gameplay when it sits on the left/right edge
    # (no blur: the game stays clean); otherwise the whole screen
    gx0, gx1 = 0.0, 1.0
    bx, bw_ = seg["box"][0], seg["box"][2]
    if bw_ <= 0.24:
        if bx <= 0.02:
            gx0 = min(0.24, bx + bw_)
        elif bx + bw_ >= 0.98:
            gx1 = max(0.76, bx)
    game_h = _even(tw * H / (W * (gx1 - gx0)))
    gap = _even(th * 0.012)
    top = _even(max(th * 0.13, th * 0.45 - (cam_h + gap + game_h) / 2))
    return {"cam_w": cam_w, "cam_h": cam_h, "cam_x": (tw - cam_w) // 2, "cam_y": top, "cam_aspect": cam_aspect,
            "game_y": top + cam_h + gap, "game_h": game_h, "gx0": gx0, "gx1": gx1}


def hook_top(layout_seg, tw, th, W, H):
    """Where the hook's top edge goes (px from the top) so it never covers the cam."""
    if layout_seg and layout_seg.get("layout") == "CAMSPLIT":
        f = cam_float(layout_seg, tw, th, W, H)
        if f:                                           # in the space above the cam
            return int(max(th * 0.03, f["cam_y"] - th * 0.075))
    return None


def cam_height(seg, tw, th, W, H):
    bw, bh = seg["box"][2] * W, seg["box"][3] * H
    return _even(min(th * 0.45, max(th * 0.3, tw * bh / bw)))


def caption_margin(layout_seg, tw, th, W, H):
    """Distance of the caption baseline from the bottom edge for this layout (output pixels)."""
    lay = layout_seg["layout"]
    if lay == "PASS":
        return int(th * 0.07)
    if lay == "FIT":
        fh = tw * H / W
        band_bottom = (th + fh) / 2
        return int(max(th * 0.12, th - band_bottom - th * 0.075))
    if lay == "STACK":
        return int(th / 2 - th * 0.03)
    if lay == "CAMSPLIT":
        f = cam_float(layout_seg, tw, th, W, H)
        if f:                                                  # just under the gameplay
            return int(th - (f["game_y"] + f["game_h"]) - th * 0.075)
        return int(th - cam_height(layout_seg, tw, th, W, H) - th * 0.03)
    return int(th * 0.2)                                       # TRACK: lower third, above app buttons


# ---------------------------------------------------------------- rendering
def _even(v):
    v = int(round(v))
    return v - (v % 2)


def _seg_graph(seg, W, H, tw, th, cmd_file=None):
    lay = seg["layout"]
    if lay == "PASS":
        return (f"[0:v]scale={tw}:{th}:force_original_aspect_ratio=decrease,"
                f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={_ofps()}[v]")
    if lay == "FIT":
        fg = f"[b]scale={tw}:-2[fg];"
        return (f"[0:v]split=2[a][b];[a]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},"
                f"scale={tw // 4}:{th // 4},gblur=sigma=12,scale={tw}:{th},eq=brightness=-0.06[bg];"
                f"{fg}[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={_ofps()}[v]")
    if lay == "TRACK":
        z = _track_zoom(seg, H)
        cw, ch = _even(min(seg["cw"], W) / z), _even(min(seg["ch"], H) / z)
        x0 = int(seg["path"][0][1] + (seg["cw"] - cw) / 2)
        y0 = min(int(seg["path"][0][2] + (seg["ch"] - ch) * 0.4), _band_ymax(seg, H, ch))
        send = f"sendcmd=f='{cmd_file}'," if cmd_file else ""
        return (f"[0:v]{send}crop@c=w={cw}:h={ch}:x={x0}:y={y0},scale={tw}:{th}:flags=lanczos,"
                f"setsar=1,fps={_ofps()}[v]")
    if lay == "STACK":
        half = _even(th / 2)
        t, b = seg["top"], seg["bottom"]
        return (f"[0:v]split=2[p][q];"
                f"[p]crop={_even(t[2])}:{_even(t[3])}:{t[0]}:{t[1]},scale={tw}:{half}:flags=lanczos[top];"
                f"[q]crop={_even(b[2])}:{_even(b[3])}:{b[0]}:{b[1]},scale={tw}:{th - half}:flags=lanczos[bot];"
                f"[top][bot]vstack,drawbox=x=0:y={half - 3}:w={tw}:h=6:color=black@0.85:t=fill,"
                f"setsar=1,fps={_ofps()}[v]")
    if lay == "CAMSPLIT" and cam_float(seg, tw, th, W, H):
        return _float_graph(seg, W, H, tw, th)
    if lay == "CAMSPLIT":
        bx, by, bw, bh = seg["box"]
        cx, cy, cwid, chei = bx * W, by * H, bw * W, bh * H
        cam_h = cam_height(seg, tw, th, W, H)
        cam_aspect = tw / cam_h
        # crop the cam box to the panel aspect (centre it on the box)
        if cwid / chei > cam_aspect:
            nw = chei * cam_aspect; cx += (cwid - nw) / 2; cwid = nw
        else:
            nh = cwid / cam_aspect; cy += (chei - nh) * 0.35; chei = nh
        game_h = th - cam_h
        g_aspect = tw / game_h
        # leave the game's own subtitle line out: Zippet's captions already say it
        avail_h = H * seg["band"] if seg.get("band") else H
        gcw, gch = crop_size(W, avail_h, g_aspect)
        gx = (W - gcw) / 2; gy = (avail_h - gch) / 2
        # game-aware: HUD pieces the centre crop cuts away (minimap, kill feed, wanted level) are kept
        # as small insets along the bottom of the gameplay panel (captions sit at its top)
        huds = []
        for hb in seg.get("hud") or []:
            hx, hy, hw, hh = hb["box"]
            if gx <= (hx + hw / 2) * W <= gx + gcw:
                continue                                    # already visible in the crop
            sw = _even(min(tw * 0.34, hw * W * tw / gcw * 0.9))
            if sw < 60:
                continue
            sh = _even(sw * hh * H / (hw * W))
            if sh > game_h * 0.3:                          # tall piece (minimap): shrink to fit
                sh = _even(game_h * 0.3)
                sw = _even(sh * hw * W / (hh * H))
            if sw < 60:
                continue
            ox = 14 if hx + hw / 2 < 0.5 else tw - sw - 14
            oy = game_h - sh - int(th * 0.07)
            huds.append((hx, hy, hw, hh, sw, sh, ox, oy))
        n = 2 + len(huds)
        g = (f"[0:v]split={n}[p][q]{''.join(f'[h{i}]' for i in range(len(huds)))};"
             f"[p]crop={_even(cwid)}:{_even(chei)}:{round(cx)}:{round(cy)},scale={tw}:{cam_h}:flags=lanczos[cam];"
             f"[q]crop={_even(gcw)}:{_even(gch)}:{round(gx)}:{round(gy)},scale={tw}:{game_h}:flags=lanczos[game0];")
        cur = "[game0]"
        for i, (hx, hy, hw, hh, sw, sh, ox, oy) in enumerate(huds):
            g += (f"[h{i}]crop={_even(hw * W)}:{_even(hh * H)}:{round(hx * W)}:{round(hy * H)},"
                  f"scale={sw}:{sh}:flags=lanczos[hs{i}];{cur}[hs{i}]overlay={ox}:{oy}[game{i + 1}];")
            cur = f"[game{i + 1}]"
        return (g + f"[cam]{cur}vstack,drawbox=x=0:y={cam_h - 3}:w={tw}:h=6:color=black@0.85:t=fill,"
                f"setsar=1,fps={_ofps()}[v]")
    raise ValueError(lay)


def _float_graph(seg, W, H, tw, th):
    f = cam_float(seg, tw, th, W, H)
    bx, by, bw, bh = seg["box"]
    cx, cy, cwid, chei = bx * W, by * H, bw * W, bh * H
    a = f["cam_aspect"]
    if cwid / chei > a:
        nw = chei * a; cx += (cwid - nw) / 2; cwid = nw
    else:
        nh = cwid / a; cy += (chei - nh) * 0.35; chei = nh
    game_h, game_y = f["game_h"], f["game_y"]
    gx = _even(f["gx0"] * W); gw = _even((f["gx1"] - f["gx0"]) * W)
    g = (f"[0:v]split=3[bgs][p][q];"
         f"[bgs]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},"
         f"scale={tw // 6}:{th // 6},gblur=sigma=6,scale={tw}:{th},eq=brightness=-0.14:saturation=1.1[bg];"
         f"[p]crop={_even(cwid)}:{_even(chei)}:{round(cx)}:{round(cy)},scale={f['cam_w']}:{f['cam_h']}:flags=lanczos,"
         f"drawbox=x=0:y=0:w=iw:h=ih:color=black@0.55:t=4[cam];"
         f"[q]crop={gw}:{_even(H)}:{gx}:0,scale={tw}:{game_h}:flags=lanczos[game];")
    cur = "[game]"
    return (g + f"[bg]{cur}overlay=0:{game_y}[bg2];[bg2][cam]overlay={f['cam_x']}:{f['cam_y']},"
            f"setsar=1,fps={_ofps()}[v]")


def _track_zoom(seg, H):
    z = seg.get("zoom", 1.0)
    band = seg.get("band")
    if band:
        bz = min(1.25, max(1.0, min(seg["ch"], H) / (band * H)))
        z = min(1.4, z * bz)                            # punch-ins still land on top of the band zoom
    return z


def _band_ymax(seg, H, ch):
    band = seg.get("band")
    return int(H - ch) if not band else max(0, int(band * H - ch))


def _write_sendcmd(seg, path, cw, ch, W, H):
    """Per-frame crop x/y, linearly interpolated between the 5 fps analysis samples."""
    pts = seg["path"]
    t0 = seg["start"]
    z = _track_zoom(seg, H)
    full_w, full_h = min(seg["cw"], W), min(seg["ch"], H)
    times = np.array([p[0] for p in pts]) - t0
    xs = np.array([p[1] for p in pts], dtype=float) + (full_w - cw) / 2 * (1 if z != 1.0 else 0)
    ys = np.array([p[2] for p in pts], dtype=float) + (full_h - ch) * 0.4 * (1 if z != 1.0 else 0)
    n = int(math.ceil((seg["end"] - seg["start"]) * _ofps())) + 1
    lines, px, py = [], None, None
    for i in range(n):
        t = i / _ofps()
        x = int(round(np.interp(t, times, xs))) if len(times) else 0
        y = int(round(np.interp(t, times, ys))) if len(times) else 0
        x = max(0, min(int(W - cw), x)); y = max(0, min(_band_ymax(seg, H, ch), y))
        cmds = []
        if x != px:
            cmds.append(f"crop@c x {x}")
        if y != py:
            cmds.append(f"crop@c y {y}")
        if cmds:
            lines.append(f"{t:.4f} " + ", ".join(cmds) + ";")
        px, py = x, y
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def overlay_graph(under, over, ass_path, tw, th, duration, first_input=2, pre=""):
    """Filter graph for the final pass: B-roll cutaways (under the captions), captions,
    then emoji pops and the logo on top. Returns (extra ffmpeg inputs, graph ending in [v])."""
    inputs, g, cur, k = [], [], "[0:v]", first_input
    if pre:
        g.append(f"[0:v]{pre}[pre]")
        cur = "[pre]"

    def add(o):
        nonlocal k
        d = max(0.1, o["end"] - o["start"])
        if o["kind"] == "video":
            inputs.extend(["-stream_loop", "-1", "-t", f"{d:.3f}", "-i", o["path"]])
        else:
            inputs.extend(["-loop", "1", "-framerate", "30", "-t", f"{d:.3f}", "-i", o["path"]])
        k += 1
        return k - 1, d

    for n, o in enumerate(under):
        idx, d = add(o)
        fo = max(0.0, d - 0.15)
        g.append(f"[{idx}:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1,fps={_ofps()},"
                 f"format=yuva420p,fade=t=in:st=0:d=0.15:alpha=1,fade=t=out:st={fo:.3f}:d=0.15:alpha=1,"
                 f"setpts=PTS-STARTPTS+{o['start']:.3f}/TB[u{n}]")
        g.append(f"{cur}[u{n}]overlay=0:0:eof_action=pass:enable='between(t,{o['start']:.3f},{o['end']:.3f})'[bu{n}]")
        cur = f"[bu{n}]"
    if ass_path:
        g.append(f"{cur}subtitles={os.path.basename(ass_path)}:fontsdir=/usr/share/fonts[subs]")
        cur = "[subs]"
    for n, o in enumerate(over):
        idx, d = add(o)
        w = int(o["w"]) // 2 * 2
        alpha = f",colorchannelmixer=aa={o['opacity']}" if o.get("opacity") else ""
        if o.get("pop"):
            # pops in: 55% -> 112% -> 100% in the first 0.25 s, fades out at the end
            scale = (f"scale=w='trunc({w}*if(lt(t,0.16),0.55+3.6*t,if(lt(t,0.26),1.126-1.26*(t-0.16),1))/2)*2'"
                     f":h=ow:eval=frame")
            fo = max(0.0, d - 0.18)
            g.append(f"[{idx}:v]format=rgba,{scale},fade=t=out:st={fo:.3f}:d=0.18:alpha=1{alpha},"
                     f"setpts=PTS-STARTPTS+{o['start']:.3f}/TB[o{n}]")
            pos = f"x='{o['cx']:.1f}-overlay_w/2':y='{o['cy']:.1f}-overlay_h/2'"
        else:
            g.append(f"[{idx}:v]format=rgba,scale={w}:-2{alpha},setpts=PTS-STARTPTS+{o['start']:.3f}/TB[o{n}]")
            pos = f"x={int(o['x'])}:y={int(o['y'])}"
        g.append(f"{cur}[o{n}]overlay={pos}:eof_action=pass:"
                 f"enable='between(t,{o['start']:.3f},{o['end']:.3f})'[bo{n}]")
        cur = f"[bo{n}]"
    if cur == "[0:v]":
        return inputs, "[0:v]null[v]"
    g.append(f"{cur}null[v]")
    return inputs, ";".join(g)


def render(raw, out_path, aspect, analysis, segs, ass_path=None, res=1080, workdir=None, audio_filter=None,
           src_offset=0.0, duration=None, under=None, over=None, fps=None):
    """Render each segment with its layout, join them, then burn captions and add audio.
    Segment times are relative to src_offset in the raw file (the clip's trimmed start)."""
    _tl.fps = int(fps or OUT_FPS)
    duration = duration or analysis["duration"]
    W, H = analysis["w"], analysis["h"]
    tw, th = ASPECTS[aspect]
    if res != 1080:
        scale = res / 1080.0
        tw, th = _even(tw * scale), _even(th * scale)
    workdir = workdir or os.path.dirname(out_path)
    tag = f"{aspect.replace(':', 'x')}_{res}"
    parts = []
    for i, seg in enumerate(segs):
        dur = max(0.04, seg["end"] - seg["start"])
        cmd_file = None
        if seg["layout"] == "TRACK":
            cmd_file = os.path.join(workdir, f"crop_{tag}_{i}.txt")
            z = _track_zoom(seg, H)
            _write_sendcmd(seg, cmd_file, _even(min(seg["cw"], W) / z), _even(min(seg["ch"], H) / z), W, H)
        graph = _seg_graph(seg, W, H, tw, th, cmd_file)
        part = os.path.join(workdir, f"part_{tag}_{i}.mp4")
        p = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{seg['start'] + src_offset:.3f}",
                            "-t", f"{dur:.3f}", "-i", raw, "-filter_complex", graph, "-map", "[v]", "-an",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "13", "-pix_fmt", "yuv420p", part],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError(f"render {seg['layout']} failed: {p.stderr.strip()[-300:]}")
        parts.append(part)
    lst = os.path.join(workdir, f"parts_{tag}.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{os.path.basename(p)}'\n" for p in parts)
    joined = os.path.join(workdir, f"joined_{tag}.mp4")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-c", "copy", joined], check=True, cwd=workdir, capture_output=True, timeout=600)
    # upscaled crops look soft: a gentle sharpen brings back detail (never on sharp/downscaled sources)
    src_w, src_h = analysis.get("w", tw), analysis.get("h", th)
    up = tw / max(1.0, min(src_w, src_h * tw / th))
    pre = "unsharp=5:5:0.7:5:5:0.0" if up > 1.35 else "unsharp=5:5:0.45:5:5:0.0" if up > 1.1 else ""
    extra_in, vf = overlay_graph(under or [], over or [], ass_path, tw, th, duration, pre=pre)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", joined,
           "-ss", f"{src_offset:.3f}", "-t", f"{duration:.3f}", "-i", raw, *extra_in,
           "-filter_complex", vf, "-map", "[v]", "-map", "1:a?", "-c:v", "libx264", "-preset", "medium",
           "-crf", "17" if res >= 1080 else "19", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k",
           "-shortest", "-movflags", "+faststart"]
    if audio_filter:
        cmd[cmd.index("-c:a"):cmd.index("-c:a")] = ["-af", audio_filter]
    p = subprocess.run(cmd + [out_path], cwd=workdir, capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError(f"final render failed: {p.stderr.strip()[-300:]}")
    for pth in parts + [lst, joined]:
        try:
            os.remove(pth)
        except OSError:
            pass
    for i in range(len(segs)):
        try:
            os.remove(os.path.join(workdir, f"crop_{tag}_{i}.txt"))
        except OSError:
            pass
    return out_path


def layout_at(segs, t):
    for s in segs:
        if s["start"] <= t < s["end"]:
            return s
    return segs[-1] if segs else {"layout": "FIT"}
