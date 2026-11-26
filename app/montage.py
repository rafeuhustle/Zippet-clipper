"""Montage maker: "Top 5 Speed moments this week", "Best of the stream", built from your clips.

* picks the strongest clips (moment strength, the AI's viral score and, once posted, real views)
* 9:16 Short (<= 3 min) or 16:9 YouTube video (any length, with chapters)
* every clip keeps its own captions, smart framing, emoji and memes (it is re-rendered for 16:9)
* countdown order (#5 -> #1) with rank badges, best-first or in the order they happened
* intro card with the title over a blurred teaser of the #1 moment, quick transitions with a whoosh,
  optional outro ("subscribe for more"), streamer name tag, thumbnail, title, description, chapters
* weekly autopilot: every week, a montage per streamer (or one for everyone)
The original audio of every clip is kept; only a short whoosh is added at the joins.
"""
import json
import math
import os
import re
import subprocess
import threading
import time
import traceback

from . import config, db, reframe
from .config import DATA_DIR

FONT = os.path.join(os.path.dirname(__file__), "fonts", "Anton-Regular.ttf")
FONT2 = os.path.join(os.path.dirname(__file__), "fonts", "Montserrat-ExtraBold.ttf")
RED = "0xFF5A4E"
XF = 0.3                      # transition length (s)
_lock = threading.Lock()


def _run(cmd, cwd=None, timeout=3600):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "")[-500:])
    return p


def _vdur(path):
    """Length of the VIDEO stream (the container can be longer when audio runs on)."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return reframe.probe(path)[3]


def _views(clip_id):
    best = 0
    for p in db.q("SELECT stats FROM posts WHERE clip_id=? AND stats IS NOT NULL", (clip_id,)):
        try:
            best = max(best, int((json.loads(p["stats"]) or {}).get("views") or 0))
        except (ValueError, TypeError):
            pass
    return best


def rank_value(c):
    """Strength of a clip for ranking: the AI's viral score (0-99) or moment score, plus real views."""
    base = float(c.get("viral") or 0) or min(99.0, float(c.get("score") or 0) * 10)
    v = _views(c["id"])
    return base + (25.0 * math.log10(1 + v) / 6.0 if v else 0.0)


def candidates(days=7, channel=None, vibe=None, ids=None):
    if ids:
        qm = ",".join("?" * len(ids))
        rows = db.q(f"SELECT * FROM clips WHERE id IN ({qm})", tuple(ids))
        order = {i: k for k, i in enumerate(ids)}
        rows.sort(key=lambda c: order.get(c["id"], 0))
    else:
        rows = db.q("SELECT * FROM clips WHERE created_at>? AND status NOT IN ('rejected','failed','rendering','pending') "
                    "AND COALESCE(source,'live') NOT IN ('montage','translated','dub') ORDER BY id DESC",
                    (time.time() - float(days) * 86400,))
    out = []
    for c in rows:
        if not c.get("path") or not os.path.exists(c["path"]):
            continue
        if c.get("source") == "montage":
            continue
        if channel and (c.get("channel") or "").lower() != channel.lower():
            continue
        if vibe and (c.get("vibe") or "") != vibe:
            continue
        c["rank"] = round(rank_value(c), 1)
        try:
            c["duration"] = reframe.probe(c["path"])[3]
        except Exception:  # noqa: BLE001
            continue
        out.append(c)
    return out


# ---------------------------------------------------------------- "make a montage about ..."
def _clip_text(c, job_titles):
    return " | ".join(x for x in (c.get("title"), c.get("hook"), c.get("hashtags"), c.get("channel"),
                                   job_titles.get(c.get("job_id")), c.get("vibe"), c.get("reason"),
                                   (c.get("caption") or "")[:200], (c.get("transcript") or "")[:400]) if x)


def _topic_terms(topic, s):
    """Words the matching clips would carry in their title, hashtags, captions or what is said."""
    from . import extras, search
    base = [w for w in search._norm(topic).split() if w not in search.STOP and w not in TOPIC_STOP and len(w) > 1]
    terms = {w: 1.0 for w in base}
    try:
        got = extras.ollama_json(
            f'A clipper wants a montage of stream clips about: "{topic}".\n'
            "List words and short phrases that would appear in those clips' titles, hashtags or what is said "
            "(game names and their short forms, characters, places, slang). Ignore filler like 'best', 'funny', "
            "'moments'.\n"
            'Return ONLY JSON: {"terms": ["..."]} with 6-20 lowercase items.', s, temperature=0.3)
        for w in got.get("terms", [])[:20]:
            w = search._norm(str(w)).strip()
            if w and w not in TOPIC_STOP:
                terms.setdefault(w, 0.8)
    except Exception:  # noqa: BLE001
        pass
    # "gta 6" also as "gta6"
    for w in list(terms):
        if " " in w and len(w) <= 12:
            terms.setdefault(w.replace(" ", ""), terms[w])
    return terms


TOPIC_STOP = set("best top funniest funny craziest crazy moments moment clips clip montage compilation of for "
                 "the most ever all time week".split())


def topic_filter(cands, topic, s):
    """Keep the clips that are about the topic, any creator. Score 0..1 on each kept clip ('fit')."""
    from . import extras, search
    topic = (topic or "").strip()
    if not topic or not cands:
        return cands
    jobs = {j["id"]: j["title"] for j in db.q("SELECT id, title FROM jobs")}
    terms = _topic_terms(topic, s)
    if not terms:                                   # "best moments": every clip qualifies
        return cands
    scored = []
    for c in cands:
        txt = _clip_text(c, jobs)
        strong = " ".join(x for x in (c.get("title"), c.get("hashtags"), jobs.get(c.get("job_id"))) if x)
        scored.append((search._hits(txt, terms) + search._hits(strong, terms), c))
    hits = {c["id"]: sc for sc, c in scored if sc > 0}
    # the local AI reads the shortlist (and clips without obvious words) and says which really fit
    pool = sorted(scored, key=lambda x: -x[0])[:60]
    verdict = {}
    try:
        lines = "\n".join(f"{c['id']}: {_clip_text(c, jobs)[:260]}" for _sc, c in pool)
        got = extras.ollama_json(
            f'Montage topic: "{topic}". Which of these stream clips fit it? Clips from any streamer are fine.\n'
            f"{lines}\n"
            'Return ONLY JSON: {"fit": {"<id>": 0-10, ...}} (10 = exactly the topic, 0 = unrelated).', s,
            temperature=0.1)
        for k, v in (got.get("fit") or {}).items():
            try:
                verdict[int(k)] = max(0.0, min(10.0, float(v)))
            except (TypeError, ValueError):
                continue
    except Exception:  # noqa: BLE001
        pass
    out = []
    top_hit = max(hits.values(), default=1.0)
    for sc, c in scored:
        kw = sc / top_hit if top_hit else 0.0
        if verdict:
            v = verdict.get(c["id"])
            if v is None:
                fit = kw * 0.6 if kw >= 0.3 else 0.0
            else:
                fit = 0.65 * v / 10 + 0.35 * kw
                if v <= 3:
                    fit = 0.0
        else:
            fit = kw
        if fit >= 0.3:
            c["fit"] = round(fit, 2)
            c["rank"] = round(c["rank"] * (0.6 + 0.4 * fit), 1)
            out.append(c)
    return out


def plan(p):
    """Which clips, in which order, fitting the format's length limit."""
    if p.get("pool"):                               # fresh montage: only these clips, ranked as usual
        cands = candidates(ids=p["pool"])
        if p.get("vibe"):
            cands = [c for c in cands if (c.get("vibe") or "") == p["vibe"]]
    else:
        cands = candidates(p.get("days", 7), p.get("channel"), p.get("vibe"), p.get("ids"))
    if p.get("topic") and not p.get("ids"):
        cands = topic_filter(cands, p["topic"], p.get("_s") or config.get())
    if not p.get("ids"):
        cands.sort(key=lambda c: -c["rank"])
    count = max(2, min(30, int(p.get("count") or 5)))
    wide = p.get("format") == "16:9"
    limit = float(p.get("max_seconds") or (20 * 60 if wide else 175))
    picked, total = [], 3.0
    for c in cands:
        if len(picked) >= count:
            break
        if total + c["duration"] - XF > limit:
            continue                                   # too long for a Short: try a shorter clip
        picked.append(c)
        total += c["duration"] - XF
    order = p.get("order") or "countdown"
    if order == "countdown" and not p.get("ids"):
        picked = sorted(picked, key=lambda c: c["rank"])        # weakest first, #1 last
    elif order == "chrono":
        picked = sorted(picked, key=lambda c: c["created_at"])
    return picked, total


def _wrap(text, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines[:4])


def _txt(work, name, text):
    path = os.path.join(work, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path.replace("\\", "/").replace(":", "\\:")


def _emoji_free(t):
    return re.sub(r"[^\w\s#!?'.,:&+\-/]", "", t or "").strip()


def _centered(work, key, text, font, fs, cy, color="white", border=True, width=13):
    """drawtext filters for text wrapped to lines, each line centred, block centred on y=cy (px)."""
    lines = _wrap(text, width).split("\n")
    lh = int(fs * 1.05)
    top = int(cy - lh * len(lines) / 2)
    out = []
    for i, ln in enumerate(lines):
        tf = _txt(work, f"{key}{i}.txt", ln)
        b = f":borderw={max(4, fs // 14)}:bordercolor=black" if border else ""
        out.append(f"drawtext=fontfile='{font}':textfile='{tf}':fontsize={fs}:fontcolor={color}{b}:"
                   f"x=(w-tw)/2:y={top + i * lh}")
    return out, top + lh * len(lines)


# ---------------------------------------------------------------- "Ranking" style
# The ranking Shorts look: a black header with a big multi-coloured title ("Ranking Speed's Funniest
# GTA 6 Moments") and an orange "(Last one is the winner 😭)" line; the clip fills the rest; down the
# left side the numbers 1..N, each getting its short label written in as that clip plays; countdown
# from N to #1, hard cuts so the header never moves.
RANK_WORD_COLORS = [(255, 255, 255), (255, 225, 26), (60, 230, 60), (46, 197, 255), (255, 70, 70)]
RANK_NUM_COLORS = {1: (255, 210, 31), 2: (215, 215, 215), 3: (214, 140, 60), 4: (46, 197, 255),
                   5: (60, 230, 60), 6: (255, 110, 200)}


def ranking_on(p, W, H):
    return p.get("style") == "ranking" and H > W


def _header_h(H):
    return int(H * 0.17)


def _fit_font(draw, words, font_path, max_w, start):
    from PIL import ImageFont
    size = start
    while size > 20:
        f = ImageFont.truetype(font_path, size)
        if max(draw.textlength(" ".join(ln), font=f) for ln in words) <= max_w:
            return f
        size -= 4
    return ImageFont.truetype(font_path, size)


def _split_two(words):
    """Two balanced lines."""
    if len(words) <= 2:
        return [words]
    best, cut = None, 1
    for i in range(1, len(words)):
        d = abs(len(" ".join(words[:i])) - len(" ".join(words[i:])))
        if best is None or d < best:
            best, cut = d, i
    return [words[:cut], words[cut:]]


def _rank_overlay(path, W, H, title, sub, n, labels, current):
    """Full-frame transparent PNG: header + the rank list with the labels revealed so far."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    hh = _header_h(H)
    d.rectangle([0, 0, W, hh], fill=(0, 0, 0, 255))
    words = _emoji_free(title).split()
    lines = _split_two(words)
    sub_h = int(hh * 0.2) if sub else 0
    room = hh - sub_h - int(hh * 0.14)                    # keep the title clear of the orange line
    f = _fit_font(d, lines, FONT, W * 0.94, int(min(hh * (0.36 if len(lines) > 1 else 0.5),
                                                    room / (1.08 * len(lines)))))
    lh = int(f.size * 1.08)
    y = int(hh * 0.04)
    wi = 0
    for ln in lines:
        x = (W - d.textlength(" ".join(ln), font=f)) / 2
        for w in ln:
            col = RANK_WORD_COLORS[wi % len(RANK_WORD_COLORS)]
            d.text((x, y), w, font=f, fill=col + (255,), stroke_width=max(2, f.size // 22), stroke_fill=(0, 0, 0, 255))
            x += d.textlength(w + " ", font=f)
            wi += 1
        y += lh
    if sub:
        sf = ImageFont.truetype(FONT2, max(18, int(sub_h * 0.85)))
        tw_ = d.textlength(sub, font=sf)
        emo = None
        try:
            from . import extras
            emo = Image.open(extras.emoji_png("\U0001F62D")).convert("RGBA").resize((int(sf.size * 1.1),) * 2)
        except Exception:  # noqa: BLE001
            pass
        close = sub.startswith("(") and not sub.endswith(")")     # "(Last one is the winner 😭)"
        cw_ = d.textlength(")", font=sf) if close else 0
        total = tw_ + (emo.width + 8 if emo else 0) + cw_
        sx = int((W - total) / 2)
        sy = hh - sub_h - int(hh * 0.07)
        kw = dict(font=sf, fill=(255, 150, 30, 255), stroke_width=2, stroke_fill=(0, 0, 0, 255))
        d.text((sx, sy), sub, **kw)
        ex = sx + tw_
        if emo:
            img.alpha_composite(emo, (int(ex + 6), int(sy + sf.size * 0.05)))
            ex += emo.width + 8
        if close:
            d.text((int(ex), sy), ")", **kw)
    # the numbers down the left
    # below a floating facecam + hook, above the captions
    top = H * 0.37
    step = min(H * 0.065, (H * 0.76 - top) / max(1, n))
    nf = ImageFont.truetype(FONT, int(min(step * 0.82, H * 0.055)))
    lf = ImageFont.truetype(FONT2, int(nf.size * 0.42))
    for r in range(1, n + 1):
        yy = int(top + (r - 1) * step)
        col = RANK_NUM_COLORS.get(r, (255, 255, 255))
        d.text((int(W * 0.02), yy), f"{r}.", font=nf, fill=col + (255,), stroke_width=max(3, nf.size // 14),
               stroke_fill=(0, 0, 0, 255))
        lab = labels.get(r)
        if lab:
            lx = int(W * 0.02 + d.textlength(f"{r}. ", font=nf))
            ly = yy + int((nf.size - lf.size) * 0.55)
            fill = (255, 230, 60, 255) if r == current else (255, 255, 255, 255)
            d.text((lx, ly), lab, font=lf, fill=fill, stroke_width=max(3, lf.size // 9), stroke_fill=(0, 0, 0, 255))
    img.save(path)
    return path


def _rank_labels(picks, s):
    """2-4 word label per clip for the list ("Wth is this bro", "Fortnite rage"); with several
    creators the label starts with who it is ("Speed falls off")."""
    out = {}
    mixed = len({(c.get("channel") or "").lower() for c in picks}) > 1
    try:
        from . import extras
        got = extras.ollama_json(
            "For each stream clip, write a very short label (2 to 4 words, slang ok, no emoji) to show next to its "
            "number in a ranking video." + (" The clips are from different streamers: start each label with the "
                                            "streamer's short name." if mixed else "") + "\n" +
            "\n".join(f"{c['id']}: [{c.get('channel') or '?'}] {(c.get('title') or '')[:90]}" for c in picks) +
            '\nReturn ONLY JSON: {"labels": {"<id>": "label", ...}}', s, temperature=0.6)
        for k, v in (got.get("labels") or {}).items():
            out[int(k)] = _emoji_free(str(v))[:22]
    except Exception:  # noqa: BLE001
        pass
    for c in picks:
        if not out.get(c["id"]):
            words = " ".join(_emoji_free(c.get("title") or "Moment").split()[:3])
            out[c["id"]] = ((_emoji_free(c.get("channel") or "")[:10] + ": " if mixed and c.get("channel") else "")
                            + words)[:24]
    return out


def _segment(c, k, n, p, W, H, fps, work, s):
    """One clip normalised to the montage size/fps, with its rank badge and name tag."""
    wide = W > H
    src = c["path"]
    if wide:
        cw = os.path.dirname(c["path"])
        src = os.path.join(cw, "final_16x9_1080.mp4")
        if not os.path.exists(src) or os.path.getmtime(src) < os.path.getmtime(c["path"]):
            from . import clipper
            if not os.path.exists(os.path.join(cw, "raw.mp4")):
                src = c["path"]                       # footage gone: use the vertical clip, padded
            else:
                clipper.render_format(cw, "16:9", 1080, s)
    overlay_png = None
    if ranking_on(p, W, H):
        hh = _header_h(H)
        vh = H - hh
        # fill the area under the header edge to edge; trim a little more off the top than the bottom
        vf = [f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos", f"crop={W}:{vh}:(iw-{W})/2:(ih-{vh})*0.35",
              f"pad={W}:{H}:0:{hh}:color=black", "setsar=1", f"fps={fps}"]
        rank = n - k
        labels = {r: lab for r, lab in p["_labels"].items() if r >= rank}
        overlay_png = _rank_overlay(os.path.join(work, f"rank{k}.png"), W, H, p["_title"], p.get("_sub"), n,
                                    labels, rank)
    else:
        vf = [f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos",
              f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black", "setsar=1", f"fps={fps}"]
    if overlay_png:
        pass
    elif p.get("badges", True) and p.get("order", "countdown") in ("countdown", "best"):
        rank = (n - k) if p.get("order", "countdown") == "countdown" else (k + 1)
        bh = int(H * (0.09 if wide else 0.055))
        bw = int(bh * (1.45 if rank < 10 else 1.9))
        bx, by = int(W * 0.03), int(H * (0.05 if wide else 0.16))
        t_badge = _txt(work, f"rank{k}.txt", f"#{rank}")
        vf += [f"drawbox=x={bx}:y={by}:w={bw}:h={bh}:color={RED}@0.96:t=fill:enable='lt(t,2.6)'",
               f"drawtext=fontfile='{FONT}':textfile='{t_badge}':fontsize={int(bh * 0.78)}:fontcolor=white:"
               f"x={bx}+({bw}-tw)/2:y={by}+({bh}-th)/2:enable='lt(t,2.6)'"]
    if (wide or p.get("_mixed")) and p.get("name_tags", True) and c.get("channel") and not overlay_png:
        fs = int(H * (0.04 if wide else 0.022))
        ny = int(H * (0.13 if wide else 0.24))
        t_name = _txt(work, f"name{k}.txt", _emoji_free(c["channel"]))
        vf += [f"drawtext=fontfile='{FONT2}':textfile='{t_name}':fontsize={fs}:fontcolor=white:"
               f"box=1:boxcolor=black@0.55:boxborderw={int(fs * 0.45)}:x={int(W * 0.03)}:y=h-{ny}:"
               f"enable='between(t,0.3,3.5)'"]
    out = os.path.join(work, f"seg{k}.mp4")
    has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                "-of", "csv=p=0", src], capture_output=True, text=True).stdout.strip()
    audio_in = [] if has_audio else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    vlen = _vdur(src)
    if overlay_png:
        ov_idx = 1 if has_audio else 2
        vargs = ["-loop", "1", "-i", overlay_png, "-filter_complex",
                 f"[0:v]{','.join(vf)}[base];[base][{ov_idx}:v]overlay=0:0:shortest=1,format=yuv420p[vo]"]
        amap = ["-map", "[vo]", "-map", "0:a" if has_audio else "1:a", "-shortest"]
    else:
        vargs = ["-vf", ",".join(vf)]
        amap = ["-map", "0:v", "-map", "0:a" if has_audio else "1:a", "-shortest"]
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src, *audio_in, *vargs,
          *amap, "-t", f"{vlen:.3f}", "-af", "aresample=48000,aformat=channel_layouts=stereo,apad",
          "-c:v", "libx264", "-preset", "veryfast",
          "-crf", "15", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", out])
    return out, _vdur(out)


def _card(kind, text, sub, teaser, W, H, fps, work, dur):
    """Intro/outro: big text over a blurred, darkened piece of the best moment."""
    wide = W > H
    fs = int(H * (0.11 if wide else 0.068))
    vf = [f"scale={W}:{H}:force_original_aspect_ratio=increase", f"crop={W}:{H}", "boxblur=22:2",
          "eq=brightness=-0.18:saturation=1.15", f"fps={fps}"]
    texts, bottom = _centered(work, kind, _emoji_free(text).upper(), FONT, fs, H * 0.46, width=20 if wide else 12)
    vf += texts
    if sub:
        sfs = int(fs * 0.42)
        t_sub = _txt(work, f"{kind}_sub.txt", _emoji_free(sub))
        vf.append(f"drawtext=fontfile='{FONT2}':textfile='{t_sub}':fontsize={sfs}:fontcolor=white:box=1:"
                  f"boxcolor={RED}@0.95:boxborderw={int(sfs * 0.5)}:x=(w-tw)/2:y={bottom + int(fs * 0.45)}")
    out = os.path.join(work, f"{kind}.mp4")
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.5", "-t", f"{dur:.2f}", "-i", teaser,
          "-vf", ",".join(vf), "-af", "volume=0.35,aresample=48000,aformat=channel_layouts=stereo",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "15", "-pix_fmt", "yuv420p", "-c:a", "aac",
          "-b:a", "192k", "-shortest", out])
    return out, _vdur(out)


def _join(parts, out, transitions=True):
    """Concatenate with quick fade-through-black transitions (or hard cuts). Returns join times."""
    if len(parts) == 1:
        os.replace(parts[0][0], out)
        return []
    inputs = []
    for path, _d in parts:
        inputs += ["-i", path]
    joins = []
    if transitions:
        g, vcur, acur, t = [], "[0:v]", "[0:a]", parts[0][1]
        for i in range(1, len(parts)):
            off = t - XF
            joins.append(off + XF / 2)
            g.append(f"{vcur}[{i}:v]xfade=transition=fadeblack:duration={XF}:offset={off:.3f}[v{i}]")
            g.append(f"{acur}[{i}:a]acrossfade=d={XF}[a{i}]")
            vcur, acur = f"[v{i}]", f"[a{i}]"
            t = off + parts[i][1]
        graph = ";".join(g)
    else:
        labels = "".join(f"[{i}:v][{i}:a]" for i in range(len(parts)))
        graph = f"{labels}concat=n={len(parts)}:v=1:a=1[vc][ac]"
        vcur, acur, t = "[vc]", "[ac]", 0.0
        for _p, d in parts[:-1]:
            t += d
            joins.append(t)
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", graph,
          "-map", vcur, "-map", acur, "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-pix_fmt", "yuv420p",
          "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out], timeout=7200)
    return joins


def _thumb(picks, W, H, title, work):
    """Thumbnail: the #1 moment (vertical) or three moments side by side (wide), with the title."""
    frames = []
    for i, c in enumerate(sorted(picks, key=lambda c: -c["rank"])[:3 if W > H else 1]):
        fp = os.path.join(work, f"tf{i}.jpg")
        src, at = c["path"], max(0.5, reframe.probe(c["path"])[3] * 0.45)
        cw = os.path.dirname(c["path"])
        try:                                   # a clean frame (no captions) from the original footage
            with open(os.path.join(cw, "words.json"), encoding="utf-8") as f:
                wj = json.load(f)
            if os.path.exists(os.path.join(cw, "raw.mp4")):
                src = os.path.join(cw, "raw.mp4")
                at = float(wj.get("peak") or (wj["in"] + (wj["out"] - wj["in"]) * 0.45))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, at):.2f}",
              "-i", src, "-frames:v", "1", "-q:v", "3", fp])
        frames.append(fp)
    out = os.path.join(work, "thumb.jpg")
    fs = int(H * (0.12 if W > H else 0.075))
    lines, _b = _centered(work, "thumb", _emoji_free(title).upper(), FONT, fs, H * (0.78 if W > H else 0.74),
                          width=18 if W > H else 11)
    text = ",".join(lines)
    if W > H and len(frames) == 3:
        cw = W // 3
        inputs = sum((["-i", f] for f in frames), [])
        g = ";".join(f"[{i}:v]scale={cw}:{H}:force_original_aspect_ratio=increase,crop={cw}:{H}[t{i}]"
                     for i in range(3)) + f";[t0][t1][t2]hstack=3,{text}[o]"
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", g, "-map", "[o]",
              "-frames:v", "1", "-q:v", "3", out])
    else:
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", frames[0], "-vf",
              f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},{text}", "-frames:v", "1",
              "-q:v", "3", out])
    return out


def _ts(t):
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _meta(picks, p, s):
    chans = sorted({c.get("channel") or "" for c in picks if c.get("channel")})
    who = chans[0] if len(chans) == 1 else "Streamers"
    n = len(picks)
    default = (f"Top {n} {who} moments this week" if p.get("days", 7) <= 8 else f"Top {n} {who} moments")
    if p.get("style") == "ranking":
        default = f"Ranking {who}'s Craziest Moments"
    if p.get("topic"):
        t_ = " ".join(w.capitalize() if w.islower() else w for w in _emoji_free(p["topic"]).split())
        default = (f"Ranking the {t_}" if p.get("style") == "ranking" else f"Top {n} {t_}")[:90]
    title = (p.get("title") or "").strip()
    desc = ""
    if not title:
        try:
            from . import extras, llm
            got = extras.ollama_json(
                "Write the title for a compilation video of the best stream moments.\n" +
                (f"The montage is about: \"{p['topic']}\". The title must say that.\n" if p.get("topic") else "") +
                f"Streamer(s): {', '.join(chans) or 'various'}. Number of moments: {n}.\n"
                "The moments: " + " | ".join((c.get("title") or "")[:80] for c in picks) + "\n" +
                (f"It is a RANKING video: start the title with 'Ranking', e.g. 'Ranking Speed's Funniest GTA 6 Moments'. "
                 "4 to 7 words, no emoji, no hashtags.\n" if p.get("style") == "ranking" else
                 f"Title rule: {llm._title_rule(s)}. It must say it's a compilation (e.g. 'TOP {n}', 'Best of').\n") +
                'Return ONLY JSON: {"title": "...", "description": "2 sentences"}', s, temperature=0.7)
            title = llm._clean(got.get("title"), 90) or default
            desc = llm._clean(got.get("description"), 400)
        except Exception:  # noqa: BLE001
            title = default
    return title, desc or f"The {n} best {who} moments, back to back.", chans


def build(p, clip_id=None):
    """Make the montage. p: topic ("best gta moments", any creators), format ('9:16'|'16:9'), count, days,
    channel, vibe, ids, order
    ('countdown'|'best'|'chrono'), title, intro, outro, transitions, badges, name_tags."""
    s = config.get()
    picks, _total = plan(p)
    if len(picks) < 2:
        raise ValueError("Not enough finished clips for a montage with these filters (need at least 2).")
    wide = p.get("format") == "16:9"
    title, desc, chans = _meta(picks, p, s)
    if clip_id is None:
        first = picks[-1]
        clip_id = db.ex(
            "INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, chat_sample, "
            "status, source, reason, title, aspect) VALUES (?,?,?,?,?,?,?,?,?, 'rendering', 'montage', ?, ?, ?)",
            (first.get("stream_id"), chans[0] if len(chans) == 1 else "Various", first.get("site"), time.time(),
             first.get("spike_at"), max(c.get("score") or 0 for c in picks), first.get("start_at"),
             first.get("end_at"), "[]", "Montage of " + ", ".join(f"#{c['id']}" for c in picks), title,
             "16:9" if wide else "9:16"))
    threading.Thread(target=_build_job, args=(clip_id, picks, p, title, desc, chans, s), daemon=True).start()
    return clip_id


def _build_job(clip_id, picks, p, title, desc, chans, s):
    work = os.path.join(DATA_DIR, "clips", str(clip_id))
    os.makedirs(work, exist_ok=True)
    try:
        with _lock:                                   # one montage at a time: they are heavy
            wide = p.get("format") == "16:9"
            if wide:
                W, H = 1920, 1080
            else:
                rh = int(s.get("render_res", 1080))
                W, H = (1440, 2560) if rh == 1440 else (1080, 1920)
            if ranking_on(p, W, H):
                p = dict(p, order="countdown", intro=False, transitions=False)
                labs = _rank_labels(picks, s)
                n_ = len(picks)
                p["_labels"] = {n_ - k: labs[c["id"]] for k, c in enumerate(picks)}
                p["_title"] = title
                p["_sub"] = "(Last one is the winner"
            p = dict(p, _mixed=len({(c.get("channel") or "").lower() for c in picks}) > 1)
            src_fps = [reframe.probe(c["path"])[2] for c in picks]
            fps = 60 if src_fps and min(src_fps) >= 45 and str(s.get("output_fps", "auto")) != "30" else 30
            parts = []
            n = len(picks)
            for k, c in enumerate(picks):
                db.ex("UPDATE clips SET note=? WHERE id=?", (f"Montage: preparing clip {k + 1} of {n}", clip_id))
                parts.append(_segment(c, k, n, p, W, H, fps, work, s))
            best_seg = parts[max(range(n), key=lambda i: picks[i]["rank"])][0]
            if p.get("intro", True):
                sub = f"TOP {n}" if p.get("order", "countdown") != "chrono" else f"{n} MOMENTS"
                parts.insert(0, _card("intro", title, sub, best_seg, W, H, fps, work, 1.9 if wide else 1.5))
            if p.get("outro", wide):
                parts.append(_card("outro", "Subscribe for more", s.get("channel_name") or "Zippet",
                                   parts[-1][0], W, H, fps, work, 2.4))
            db.ex("UPDATE clips SET note=? WHERE id=?", ("Montage: joining the clips", clip_id))
            joined = os.path.join(work, "joined.mp4")
            joins = _join(parts, joined, p.get("transitions", True))
            final = os.path.join(work, "final.mp4")
            dur = reframe.probe(joined)[3]
            try:                                      # whoosh at each join (never over speech)
                from . import remix
                if remix.sound_design(joined, final, dur, cuts=joins, s={"sfx_open": True}):
                    os.remove(joined)
                else:
                    os.replace(joined, final)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                os.replace(joined, final)
            # chapters (YouTube needs the first at 0:00, at least 3, each >= 10 s): the intro is folded
            # into the first chapter
            xf = XF if p.get("transitions", True) else 0.0
            has_intro = p.get("intro", True)
            t = (parts[0][1] - xf) if has_intro else 0.0
            chap = []
            for k, c in enumerate(picks):
                rank = (n - k) if p.get("order", "countdown") == "countdown" else (k + 1)
                label = (f"#{rank} " if p.get("order", "countdown") != "chrono" else "") + \
                    _emoji_free(c.get("title") or c.get("channel") or "Moment")[:60]
                chap.append((0.0 if k == 0 else t, label))
                t += parts[k + (1 if has_intro else 0)][1] - xf
            ends = [c2[0] for c2 in chap[1:]] + [reframe.probe(final)[3]]
            ok_chap = len(chap) >= 3 and all(e2 - c2[0] >= 10 for c2, e2 in zip(chap, ends))
            chapters = "\n".join(f"{_ts(a)} {lab}" for a, lab in chap)
            caption = desc + ("\n\n" + chapters if ok_chap else "")
            credits = "Clips from: " + ", ".join(chans) if chans else ""
            if credits:
                caption += "\n\n" + credits
            thumb = _thumb(picks, W, H, title, work)
            tags = []
            for c in picks:
                for tg in (c.get("hashtags") or "").split():
                    if tg.lower() not in [x.lower() for x in tags]:
                        tags.append(tg)
            db.ex("UPDATE clips SET path=?, thumb=?, caption=?, hashtags=?, status='review', note=?, transcript=? "
                  "WHERE id=?", (final, thumb, caption, " ".join(tags[:8]),
                                 f"Montage, {_ts(reframe.probe(final)[3])} long" + (" (16:9 YouTube video)" if wide else ""),
                                 " ".join((c.get("transcript") or "")[:200] for c in picks), clip_id))
            for f in os.listdir(work):                # tidy the pieces
                if re.match(r"(seg\d+|intro|outro)\.mp4$|.*\.txt$|tf\d\.jpg$|rank\d+\.png$", f):
                    try:
                        os.remove(os.path.join(work, f))
                    except OSError:
                        pass
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (f"Montage failed: {e}"[:300], clip_id))


# ---------------------------------------------------------------- weekly autopilot


def _weekly_tick():
    s = config.get()
    a = s.get("montage_auto") or {}
    if not a.get("enabled"):
        return
    lt = time.localtime()
    if lt.tm_wday != int(a.get("weekday", 6)) or lt.tm_hour != int(a.get("hour", 20)):
        return
    week = time.strftime("%Y-%W")
    if a.get("last_week") == week:
        return
    config.update({"montage_auto": {**a, "last_week": week}})
    base = {"format": a.get("format", "9:16"), "count": int(a.get("count", 5)), "days": 7,
            "order": "countdown", "intro": True, "outro": a.get("format") == "16:9"}
    if a.get("per_streamer", True):
        chans = {}
        for c in candidates(7):
            chans[c.get("channel") or ""] = chans.get(c.get("channel") or "", 0) + 1
        for ch, k in chans.items():
            if ch and k >= base["count"]:
                try:
                    build({**base, "channel": ch})
                except ValueError:
                    pass
    else:
        try:
            build(base)
        except ValueError:
            pass


def _loop():
    while True:
        time.sleep(600)
        try:
            _weekly_tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def start():
    threading.Thread(target=_loop, daemon=True, name="montage").start()
