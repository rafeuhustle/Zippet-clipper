"""Everything OpusClip adds on top of clipping, done locally and for free.

* vocabulary      - names/slang the transcriber gets wrong ("ishow speed" => "iShowSpeed")
* filler words    - "um", "uh"... are cut out of the video and the captions
* clean voice     - denoise + gentle compression before loudness normalising
* emoji captions  - a colour emoji pops in above the caption on words like "crazy", "money", "fire"
* B-roll          - short stock cutaways (free Pexels API key) where the speaker mentions something visual
* brand logo      - data/brand/logo.png in the corner of every clip
* English captions- translate non-English captions to English
* AI edit         - "make it shorter and remove the music" -> edit applied by the local LLM
* combine         - stitch several clips into one "best moments" Short
* Premiere pack   - zip with the edit as Premiere/Resolve XML, captions .srt and the media
* edit log        - what was changed in each render and why
"""
import glob
import io
import json
import os
import re
import subprocess
import threading
import time
import traceback
import zipfile
from urllib.parse import quote

import requests

from .config import DATA_DIR

EMOJI_DIR = os.path.join(DATA_DIR, "emoji")
BROLL_DIR = os.path.join(DATA_DIR, "broll")
BRAND_DIR = os.path.join(DATA_DIR, "brand")
for _d in (EMOJI_DIR, BROLL_DIR, BRAND_DIR):
    os.makedirs(_d, exist_ok=True)

# ---------------------------------------------------------------- LLM helper


def ollama_json(prompt, s, timeout=None, temperature=0.3):
    from . import llm
    return json.loads(llm.ollama_post(prompt, s, temperature, timeout).json()["response"])


# ---------------------------------------------------------------- vocabulary


def parse_vocab(text):
    """Lines like  'ishow speed => iShowSpeed'  or just  'Kai Cenat'  (a name to spell right)."""
    fixes, names = [], []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=>" in line:
            a, b = (x.strip() for x in line.split("=>", 1))
            if a and b:
                fixes.append((a, b))
        else:
            names.append(line)
    return fixes, names


def whisper_prompt(s):
    """Initial prompt: keeps disfluencies (so fillers can be cut) and teaches the spelling of names."""
    _fixes, names = parse_vocab(s.get("vocabulary", ""))
    base = "Umm, uh, so like, hmm... okay." if s.get("remove_fillers", True) else ""
    if names:
        base += " Names: " + ", ".join(names[:30]) + "."
    return base.strip() or None


def apply_vocab(words, s):
    """Fix spellings on word timings. Multi-word wrong phrases are merged into one timed word."""
    fixes, names = parse_vocab(s.get("vocabulary", ""))
    for n in names:                      # "Kai Cenat" also fixes "kai cenat" / "Kai cenat"
        fixes.append((n, n))
    if not fixes or not words:
        return words
    words = [list(w) for w in words]
    norm = lambda t: re.sub(r"[^\w']", "", t.lower())  # noqa: E731
    for wrong, right in sorted(fixes, key=lambda f: -len(f[0].split())):
        parts = [norm(p) for p in wrong.split() if norm(p)]
        if not parts:
            continue
        n, i = len(parts), 0
        while i <= len(words) - n:
            if [norm(w[2]) for w in words[i:i + n]] == parts:
                tail = re.search(r"[^\w']+$", words[i + n - 1][2])
                words[i:i + n] = [[words[i][0], words[i + n - 1][1], right + (tail.group(0) if tail else "")]]
            i += 1
    return [tuple(w) for w in words]


# ---------------------------------------------------------------- fillers

FILLERS = {"um", "umm", "ummm", "uh", "uhh", "uhhh", "uhm", "erm", "er", "ah", "ahh", "hmm", "hmmm", "mm",
           "mmm", "mhm", "eh"}


def is_filler(text):
    return re.sub(r"[^\w]", "", text.lower()) in FILLERS


# ---------------------------------------------------------------- clean voice

CLEAN_VOICE = ("highpass=f=75,afftdn=nr=10:nf=-40:tn=1,"
               "acompressor=threshold=-21dB:ratio=2.5:attack=8:release=150:makeup=1.5,")


# ---------------------------------------------------------------- emoji captions

EMOJI_WORDS = [
    ("\U0001F525", "fire lit heat hot flames cooking cooked"),
    ("\U0001F480", "crazy insane wild dead dying died skull bruh unreal"),
    ("\U0001F602", "funny laugh laughing lol lmao haha hahaha joke hilarious"),
    ("\U0001F62D", "cry crying cried sad tears emotional"),
    ("\U0001F496", "love loved heart cute beautiful sweet wholesome"),
    ("\U0001F4B0", "money cash rich dollars dollar paid million millions bands"),
    ("\U0001F3C6", "win won winner winning champion champions trophy first"),
    ("\U0001F410", "goat goated greatest legend"),
    ("\U0001F631", "scared scary scream screaming ghost horror terrified"),
    ("\U0001F633", "what omg wow shocked bro whoa wait"),
    ("\U0001F354", "food eat eating hungry burger pizza chicken"),
    ("\U0001F697", "car cars drive driving lambo ferrari"),
    ("\U0001F94A", "fight fighting punch boxing box"),
    ("⚽", "goal football soccer ronaldo messi score scored"),
    ("\U0001F3C0", "basketball dunk lebron hoop"),
    ("\U0001F3AE", "game gaming gta minecraft fortnite controller"),
    ("⚡", "speed fast faster quick lightning"),
    ("\U0001F451", "king queen crown boss"),
    ("\U0001F976", "cold freezing ice"),
    ("\U0001F621", "angry mad rage furious pissed"),
    ("\U0001F4AA", "strong gym muscle muscles workout"),
    ("\U0001F440", "look looking watch watching eyes see"),
    ("\U0001F4AC", "chat comments"),
    ("\U0001F914", "think thinking why how"),
    ("\U0001F6A8", "police cops alert emergency"),
    ("\U0001F680", "rocket launch flying fly"),
    ("\U0001F3A4", "sing singing song music rap"),
    ("\U0001F4F8", "photo picture camera selfie"),
    ("\U0001F436", "dog puppy"),
    ("\U0001F92F", "mind blown unbelievable"),
]
_EMOJI_INDEX = {w: e for e, ws in EMOJI_WORDS for w in ws.split()}
_EMOJI_FONT = None


def pick_emojis(words, duration, max_n=6, gap=2.5, avoid=()):
    """(time, emoji) pairs from caption words. words are (start, end, text) in clip time."""
    out = []
    for st, _en, txt in words:
        key = re.sub(r"[^\w]", "", txt.lower())
        e = _EMOJI_INDEX.get(key)
        if not e or st < 0.6 or st > duration - 1.0:
            continue
        if any(a <= st <= b for a, b in avoid):
            continue
        if out and (st - out[-1][0] < gap or e == out[-1][1]):
            continue
        out.append((st, e))
        if len(out) >= max_n:
            break
    return out


def _emoji_font_path():
    here = os.path.join(os.path.dirname(__file__), "fonts", "NotoColorEmoji.ttf")
    for p in [here, "/usr/share/fonts/truetype/zippet/NotoColorEmoji.ttf",
              "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
              *glob.glob("/usr/share/fonts/**/NotoColorEmoji*.ttf", recursive=True)]:
        if os.path.exists(p):
            return p
    return None


def emoji_png(ch):
    """Render one colour emoji to a transparent PNG (cached)."""
    global _EMOJI_FONT
    path = os.path.join(EMOJI_DIR, "-".join(f"{ord(c):x}" for c in ch) + ".png")
    if os.path.exists(path):
        return path
    from PIL import Image, ImageDraw, ImageFont
    if _EMOJI_FONT is None:
        fp = _emoji_font_path()
        if not fp:
            raise RuntimeError("Colour emoji font not installed (fonts-noto-color-emoji)")
        _EMOJI_FONT = ImageFont.truetype(fp, 109)
    img = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((10, 10), ch, font=_EMOJI_FONT, embedded_color=True)
    box = img.getbbox()
    if not box:
        raise RuntimeError("emoji did not render")
    img = img.crop(box).resize((256, 256), Image.LANCZOS)
    img.save(path)
    return path


# ---------------------------------------------------------------- B-roll (Pexels)


def _pexels_pick(query, key):
    cache = os.path.join(BROLL_DIR, "index.json")
    try:
        with open(cache) as f:
            index = json.load(f)
    except (OSError, ValueError):
        index = {}
    q = query.lower().strip()
    if q in index and os.path.exists(index[q]):
        return index[q]
    r = requests.get(f"https://api.pexels.com/videos/search?query={quote(q)}&orientation=portrait"
                     "&size=medium&per_page=10", headers={"Authorization": key}, timeout=30)
    r.raise_for_status()
    best = None
    for v in r.json().get("videos", []):
        if v.get("duration", 0) < 3:
            continue
        for f in v.get("video_files", []):
            w, h = f.get("width") or 0, f.get("height") or 0
            if f.get("file_type") != "video/mp4" or not (500 <= min(w, h) <= 1440):
                continue
            score = (h > w) * 2 + (min(w, h) >= 700)
            if not best or score > best[0]:
                best = (score, f["link"], v["id"])
        if best and best[0] >= 3:
            break
    if not best:
        return None
    path = os.path.join(BROLL_DIR, f"pexels_{best[2]}.mp4")
    if not os.path.exists(path):
        with requests.get(best[1], stream=True, timeout=120) as resp:
            resp.raise_for_status()
            with open(path + ".part", "wb") as f:
                for chunk in resp.iter_content(1 << 16):
                    f.write(chunk)
        os.replace(path + ".part", path)
    index[q] = path
    with open(cache, "w") as f:
        json.dump(index, f)
    return path


def plan_broll(words, duration, s, avoid=(), max_n=2):
    """Ask the local LLM where a cutaway helps, then fetch matching stock clips.
    Returns [(start, end, path, query)] in clip time."""
    key = (s.get("pexels") or {}).get("key", "")
    if not key or len(words) < 6:
        return []
    from . import dub
    lines = dub.lines_from_words(words)
    numbered = [{"i": i, "t": round(l["start"], 1), "text": l["text"]} for i, l in enumerate(lines)]
    prompt = (
        "You edit short vertical clips. Pick at most " + str(max_n) + " lines where a 2-second stock-footage "
        "cutaway would help the viewer SEE what is said (a concrete thing or place: a car, money, a city, "
        "food, a stadium). Never pick lines that are a reaction, a joke punchline or about the people on "
        "screen. If nothing fits return an empty list.\n" + json.dumps(numbered, ensure_ascii=False) +
        '\nReturn ONLY JSON: {"broll": [{"i": 0, "query": "2-3 word stock video search"}]}')
    try:
        picks = ollama_json(prompt, s).get("broll", [])[:max_n]
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return []
    out = []
    for p in picks:
        try:
            line = lines[int(p["i"])]
            q = str(p.get("query", "")).strip()[:40]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        st = line["start"]
        en = min(st + max(1.6, min(2.6, line["end"] - st + 0.3)), duration - 1.5)
        if not q or st < 1.5 or en - st < 1.2:
            continue
        if any(st < b and en > a for a, b in avoid) or any(st < b and en > a for a, b, *_ in out):
            continue
        try:
            path = _pexels_pick(q, key)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            continue
        if path:
            out.append((st, en, path, q))
    return out


# ---------------------------------------------------------------- brand logo


def logo_path():
    for name in ("logo.png", "logo.webp", "logo.jpg"):
        p = os.path.join(BRAND_DIR, name)
        if os.path.exists(p):
            return p
    return None


# ---------------------------------------------------------------- English captions


def translate_words_to_english(words, s):
    """Translate caption lines to English; words are spread evenly over each line's time."""
    from . import dub
    lines = dub.lines_from_words(words)
    if not lines:
        return words
    tr = dub.translate(lines, "en", s)
    out = []
    for line in tr:
        toks = line["text"].split()
        if not toks:
            continue
        span = max(0.3, line["end"] - line["start"])
        step = span / len(toks)
        for k, t in enumerate(toks):
            out.append((line["start"] + k * step, line["start"] + (k + 1) * step, t))
    return out


# ---------------------------------------------------------------- AI edit by instruction

EDIT_KEYS = {"hook", "title", "style", "layout", "punch_in", "tighten", "sfx", "music", "emoji", "broll",
             "remove_fillers"}


def instruct(instruction, wj, clip, s):
    """Turn a plain-language request into concrete edits. Returns (changes, explanation)."""
    from .subs import STYLE_NAMES
    words_txt = " ".join(w[2] for w in wj["words"] if wj["in"] <= w[0] < wj["out"])[:1800]
    state = {"start": round(wj["in"], 1), "end": round(wj["out"], 1), "raw_length": round(wj["raw_duration"], 1),
             "hook": wj.get("hook", ""), "title": clip.get("title") or "",
             "style": wj.get("style") or s.get("caption_style"), "layout": wj.get("layout") or s.get("layout"),
             **{k: wj.get(k, s.get(k, True)) for k in ("punch_in", "tighten", "sfx", "music", "emoji", "broll",
                                                       "remove_fillers")}}
    prompt = (
        "You are the editor of a short vertical clip cut from a livestream. Apply the user's request by "
        "changing ONLY the fields that need to change.\n"
        f"Current clip: {json.dumps(state, ensure_ascii=False)}\n"
        f"Transcript of the raw footage (start/end are seconds into it): {words_txt}\n"
        f"Caption styles: {', '.join(STYLE_NAMES)}. Layouts: auto (smart framing), fit (whole picture), fill (crop sides).\n"
        "Fields you may return: start, end (seconds, keep 3-180 s long and inside 0..raw_length), hook "
        "(max 6 words), title, style, layout, punch_in, tighten, sfx, music, emoji, broll, remove_fillers "
        "(true/false).\n"
        f"User request: {instruction}\n"
        'Return ONLY JSON: {"changes": {...}, "explain": "one short sentence saying what you changed"}')
    got = ollama_json(prompt, s, temperature=0.2)
    ch = got.get("changes") or {}
    out = {}
    for k, v in ch.items():
        if k in ("start", "end"):
            try:
                out["in" if k == "start" else "out"] = float(v)
            except (TypeError, ValueError):
                pass
        elif k in EDIT_KEYS:
            if k in ("hook", "title", "style", "layout"):
                if isinstance(v, str) and v.strip():
                    out[k] = v.strip()[:100]
            else:
                out[k] = bool(v)
    cin, cout = out.get("in", wj["in"]), out.get("out", wj["out"])
    cin, cout = max(0.0, cin), min(float(wj["raw_duration"]), cout)
    if cout - cin < 3 or cout - cin > 180:
        out.pop("in", None), out.pop("out", None)
    else:
        out["in"], out["out"] = cin, cout
    if out.get("style") not in (None, *STYLE_NAMES):
        out.pop("style")
    if out.get("layout") not in (None, "auto", "fit", "fill"):
        out.pop("layout")
    return out, str(got.get("explain") or "")[:200]


# ---------------------------------------------------------------- Premiere / Resolve pack


def _srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def srt(words, max_words=6):
    from .subs import chunk_words, normalize_words
    out = []
    for i, c in enumerate(chunk_words(normalize_words(words), max_words=max_words, max_chars=36, max_len=3.0), 1):
        out.append(f"{i}\n{_srt_time(c[0][0])} --> {_srt_time(c[-1][1])}\n{' '.join(w[2] for w in c)}\n")
    return "\n".join(out)


def xmeml(name, keep, fps, w, h, raw_name="raw.mp4", raw_dur=0.0):
    """Final Cut Pro 7 XML (imports in Premiere Pro and DaVinci Resolve): the cut list on raw.mp4."""
    fr = int(round(fps)) or 30
    f = lambda t: int(round(t * fr))  # noqa: E731
    total = sum(f(b) - f(a) for a, b in keep)
    rate = f"<rate><timebase>{fr}</timebase><ntsc>FALSE</ntsc></rate>"
    file_def = (f'<file id="raw1"><name>{raw_name}</name><pathurl>{raw_name}</pathurl>{rate}'
                f"<duration>{f(raw_dur)}</duration><media><video><samplecharacteristics><width>{w}</width>"
                f"<height>{h}</height></samplecharacteristics></video><audio><channelcount>2</channelcount>"
                "</audio></media></file>")
    v, a, pos = [], [], 0
    for i, (s0, s1) in enumerate(keep):
        ln = f(s1) - f(s0)
        ref = file_def if i == 0 else '<file id="raw1"/>'
        common = (f"<name>{raw_name}</name><enabled>TRUE</enabled><duration>{f(raw_dur)}</duration>{rate}"
                  f"<start>{pos}</start><end>{pos + ln}</end><in>{f(s0)}</in><out>{f(s1)}</out>")
        v.append(f'<clipitem id="v{i}">{common}{ref}</clipitem>')
        a.append(f'<clipitem id="a{i}">{common}<file id="raw1"/><sourcetrack><mediatype>audio</mediatype>'
                 "<trackindex>1</trackindex></sourcetrack></clipitem>")
        pos += ln
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="4"><sequence id="seq1">'
            f"<name>{name}</name><duration>{total}</duration>{rate}<media><video><format><samplecharacteristics>"
            f"<width>{w}</width><height>{h}</height>{rate}</samplecharacteristics></format><track>{''.join(v)}"
            f"</track></video><audio><track>{''.join(a)}</track></audio></media></sequence></xmeml>")


def premiere_pack(work, title):
    """Zip: edit.xml (cut list on raw.mp4), captions.srt, raw.mp4, final.mp4, README.txt."""
    with open(os.path.join(work, "words.json"), encoding="utf-8") as fh:
        wj = json.load(fh)
    try:
        with open(os.path.join(work, "edit_log.json"), encoding="utf-8") as fh:
            log = json.load(fh)
    except (OSError, ValueError):
        log = {}
    keep = log.get("keep") or [[wj["in"], wj["out"]]]
    words = log.get("words") or [(w[0] - wj["in"], w[1] - wj["in"], w[2]) for w in wj["words"]
                                 if wj["in"] <= w[0] < wj["out"]]
    from .reframe import probe
    w, h, fps, dur = probe(os.path.join(work, "raw.mp4"))
    buf = io.BytesIO()
    safe = re.sub(r"[^\w\- ]", "", title or "zippet clip").strip()[:50] or "zippet clip"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("edit.xml", xmeml(safe, keep, fps, w, h, raw_dur=dur))
        z.writestr("captions.srt", srt(words))
        z.write(os.path.join(work, "raw.mp4"), "raw.mp4")
        if os.path.exists(os.path.join(work, "final.mp4")):
            z.write(os.path.join(work, "final.mp4"), "zippet_final.mp4")
        z.writestr("README.txt",
                   "Premiere Pro: File > Import > edit.xml (keep raw.mp4 in the same folder; if asked, "
                   "locate raw.mp4). The sequence is Zippet's cut, uncropped, so you can reframe and add "
                   "effects yourself. Captions: File > Import > captions.srt.\n"
                   "DaVinci Resolve: File > Import > Timeline > edit.xml.\n"
                   "zippet_final.mp4 is the finished vertical clip.\n")
    return buf.getvalue(), safe


# ---------------------------------------------------------------- combine clips


def combine(clip_ids, title=None):
    """Stitch several clips (their chosen in..out) into one new clip, in the given order."""
    from . import clipper, config, db
    s = config.get()
    clips = [db.q("SELECT * FROM clips WHERE id=?", (i,), one=True) for i in clip_ids]
    clips = [c for c in clips if c and c.get("path")]
    if len(clips) < 2:
        raise ValueError("Pick at least two finished clips.")
    parts, words, t = [], [], 0.0
    for c in clips:
        work = os.path.dirname(c["path"])
        with open(os.path.join(work, "words.json"), encoding="utf-8") as f:
            wj = json.load(f)
        parts.append((os.path.join(work, "raw.mp4"), float(wj["in"]), float(wj["out"])))
        for w in wj["words"]:
            if wj["in"] <= w[0] < wj["out"]:
                words.append([w[0] - wj["in"] + t, w[1] - wj["in"] + t, w[2]])
        t += float(wj["out"]) - float(wj["in"])
    if t > 180:
        raise ValueError(f"Together these are {int(t)} s; a Short can be at most 3 minutes. Trim some first.")
    first = clips[0]
    cid = db.ex("INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, "
                "chat_sample, status, source, job_id, reason, title) "
                "VALUES (?,?,?,?,?,?,?,?,?, 'rendering', 'combo', ?, ?, ?)",
                (first["stream_id"], first["channel"], first["site"], time.time(), first["spike_at"],
                 max(c.get("score") or 0 for c in clips), first["start_at"], first["end_at"], first["chat_sample"],
                 first.get("job_id"), "Combined from clips " + ", ".join(f"#{c['id']}" for c in clips),
                 (title or f"Best moments: {first.get('title') or first.get('channel') or ''}")[:90]))
    work = os.path.join(DATA_DIR, "clips", str(cid))
    os.makedirs(work, exist_ok=True)

    def job():
        try:
            inputs, graph, labels = [], [], ""
            from .reframe import probe
            combo_fps = 60 if all(probe(pp[0])[2] >= 45 for pp in parts) and \
                str(s.get("output_fps", "auto")) != "30" else 30
            for i, (path, a, b) in enumerate(parts):
                inputs += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", path]
                graph.append(f"[{i}:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
                             f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={combo_fps},format=yuv420p[v{i}]")
                graph.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
                labels += f"[v{i}][a{i}]"
            graph.append(f"{labels}concat=n={len(parts)}:v=1:a=1[v][a]")
            p = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex",
                                ";".join(graph), "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset",
                                "veryfast", "-crf", "15", "-c:a", "aac", "-b:a", "192k",
                                os.path.join(work, "raw.mp4")], capture_output=True, text=True, timeout=1800)
            if p.returncode != 0:
                raise RuntimeError(p.stderr[-300:])
            from . import llm
            meta = {}
            try:
                meta = llm.make_meta(first.get("channel") or "", " ".join(w[2] for w in words), "", s)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            hook = (meta.get("hook") or "")[:60]
            joins = [round(sum(pp[2] - pp[1] for pp in parts[:k]), 3) for k in range(1, len(parts))]
            with open(os.path.join(work, "words.json"), "w", encoding="utf-8") as f:
                json.dump({"words": words, "hook": hook, "in": 0.0, "out": t, "raw_duration": t, "duration": t,
                           "style": None, "layout": None, "joins": joins}, f, ensure_ascii=False)
            clipper.render_format(work, "9:16", int(s.get("render_res", 1080)), s, out_name="final.mp4")
            clipper.make_thumb(work)
            db.ex("UPDATE clips SET path=?, thumb=?, hook=?, title=COALESCE(?, title), caption=?, hashtags=?, "
                  "transcript=?, status='review' WHERE id=?",
                  (os.path.join(work, "final.mp4"), os.path.join(work, "thumb.jpg"), hook,
                   None if title else meta.get("title"), meta.get("caption") or first.get("caption"),
                   " ".join(meta.get("hashtags") or []) or first.get("hashtags"), " ".join(w[2] for w in words), cid))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (f"Combine failed: {e}"[:300], cid))
    threading.Thread(target=job, daemon=True).start()
    return cid


def cleanup_broll(max_files=200):
    files = sorted(glob.glob(os.path.join(BROLL_DIR, "pexels_*.mp4")), key=os.path.getmtime)
    for p in files[:-max_files]:
        try:
            os.remove(p)
        except OSError:
            pass




# ---------------------------------------------------------------- meme moments (original, no copyrighted media)

MEME_FALLBACK = {
    "screen went grey": ("BRO IS COOKED", "\U0001F480"), "flash on screen": ("WHAT JUST HAPPENED", "\U0001F633"),
    "chaos on screen": ("PURE CHAOS", "\U0001F525"), "big text on screen": ("NO WAY", "\U0001F631"),
}
GENERIC_MEMES = [("NAH", "\U0001F62D"), ("BRO WHAT", "\U0001F480"), ("HE'S HIM", "\U0001F525"),
                 ("CHAT IS THIS REAL", "\U0001F633"), ("EMOTIONAL DAMAGE", "\U0001F494"), ("LET HIM COOK", "\U0001F525")]
MEME_EMOJIS = ["\U0001F480", "\U0001F62D", "\U0001F525", "\U0001F633", "\U0001F631", "\U0001F602", "\U0001F494",
               "\U0001F92F", "\U0001F410", "\U0001F6A8", "\U0001F440"]


def meme_texts(work, memes, words, s):
    """Short meme captions for each moment, written once by the local LLM, then cached."""
    cache = os.path.join(work, "memes.json")
    key = [[round(t, 1), lab] for t, lab in memes]
    try:
        with open(cache, encoding="utf-8") as f:
            c = json.load(f)
        if c.get("key") == key:
            return [tuple(x) for x in c["texts"]]
    except (OSError, ValueError):
        pass
    ctx = []
    for t, lab in memes:
        said = " ".join(w[2] for w in words if t - 5 <= w[0] <= t + 2)[:200]
        ctx.append({"said_around_it": said, "on_screen": lab or ""})
    out = []
    try:
        got = ollama_json(
            "You add meme captions to a gaming/stream Short, like the big clip channels do. For each moment write "
            "ONE short reaction caption, 1-4 words, ALL CAPS, internet humour that fits what happened "
            "(e.g. BRO IS COOKED, NAH, HE'S HIM, WHAT WAS THAT, EMOTIONAL DAMAGE). No slurs, no insults about "
            "looks or identity. Also pick one emoji from: " + " ".join(MEME_EMOJIS) + ".\n"
            + json.dumps(ctx, ensure_ascii=False)
            + '\nReturn ONLY JSON: {"memes": [{"text": "...", "emoji": "..."}]} with one item per moment, same order.',
            s, temperature=0.8)
        for m in (got.get("memes") or [])[:len(memes)]:
            txt = re.sub(r"[^A-Z0-9 '?!.]", "", str(m.get("text", "")).upper()).strip()[:28]
            emo = m.get("emoji") if m.get("emoji") in MEME_EMOJIS else None
            if txt:
                out.append((txt, emo))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    for i, (t, lab) in enumerate(memes):
        if i >= len(out):
            out.append(MEME_FALLBACK.get(lab) or GENERIC_MEMES[int(t * 7) % len(GENERIC_MEMES)])
    with open(cache, "w", encoding="utf-8") as f:
        json.dump({"key": key, "texts": out}, f, ensure_ascii=False)
    return out


def meme_ass(text, t0, t1, x, y, fs):
    """Big tilted meme text that slams in and settles (drawn by the caption renderer)."""
    def ts(t):
        cs = int(round(t * 100))
        return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"
    safe = text.replace("{", "(").replace("}", ")")
    tilt = -5 if int(t0 * 10) % 2 else 4
    return (f"Dialogue: 3,{ts(t0)},{ts(t1)},Caption,,0,0,0,,"
            f"{{\\an5\\pos({x:.0f},{y:.0f})\\fnAnton\\fs{fs}\\bord{max(6, fs // 9)}\\shad0\\1c&H00FFFFFF&"
            f"\\3c&H00000000&\\frz{tilt}\\fscx30\\fscy30\\t(0,120,\\fscx118\\fscy118)"
            f"\\t(120,220,\\fscx100\\fscy100)\\fad(0,160)}}{safe}")


# ---------------------------------------------------------------- caption swear masking (audio untouched)

_SWEARS = re.compile(
    r"^(f+u+c+k\w*|motherf\w*|mf+|sh+i+t+\w*|bullshit\w*|b+i+t+c+h\w*|a+ss+(hole)?s?|dumbass|badass|"
    r"d+i+c+k+\w*|p+u+s+s+y\w*|c+u+n+t+\w*|n+i+g+g+\w*|f+a+g+\w*|wh+o+r+e+s?|sl+u+t+s?|bastards?|"
    r"c+o+c+k+s?|twats?|wtf|stfu|af)$", re.I)


def censor(text):
    """f***, s***... keeps the first letter so captions still read naturally."""
    m = re.match(r"^(\W*)([\w']+)(\W*)$", text)
    if not m:
        return text
    lead, word, tail = m.groups()
    if _SWEARS.match(word.replace("'", "")):
        return lead + word[0] + "*" * max(2, len(word) - 1) + tail
    return text


def censor_text(text):
    return " ".join(censor(w) for w in (text or "").split(" "))


# ---------------------------------------------------------------- style presets per streamer

PRESET_KEYS = ["caption_style", "caption_color", "caption_upper", "hook_position", "layout", "emoji", "memes",
               "sfx", "progress_bar", "punch_in", "tighten", "remove_fillers", "title_style", "brand_logo",
               "censor_captions", "speaker_colors"]


def preset_for(s, channel):
    """Settings with the preset assigned to this streamer applied on top."""
    ch = (channel or "").strip().lower()
    if not ch:
        return s
    for name, p in (s.get("style_presets") or {}).items():
        if ch in [c.strip().lower() for c in p.get("channels", []) if c.strip()]:
            return {**s, **{k: v for k, v in (p.get("values") or {}).items() if k in PRESET_KEYS},
                    "_preset": name}
    return s


def channel_of_work(work):
    from . import db
    row = db.q("SELECT channel FROM clips WHERE path LIKE ? ORDER BY id DESC LIMIT 1",
               (os.path.join(work, "") + "%",), one=True)
    return row["channel"] if row else ""


# ---------------------------------------------------------------- bulk download


def export_zip(clips, out_path):
    """All chosen clips in one zip, plus a text file with each clip's title, caption and hashtags."""
    from . import config, llm
    s = config.get()
    notes, used = [], set()
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED) as z:
        for c in clips:
            if not c.get("path") or not os.path.exists(c["path"]):
                continue
            base = re.sub(r"[^A-Za-z0-9]+", "-", c.get("title") or "clip").strip("-")[:60] or "clip"
            name = f"{c['id']:04d}-{base}.mp4"
            if name in used:
                continue
            used.add(name)
            z.write(c["path"], name)
            notes.append(f"== {name}\nTITLE: {c.get('title') or ''}\n\n{llm.build_caption(c, s, 'youtube')}\n")
        z.writestr("titles-and-captions.txt", "\n\n".join(notes) or "No finished clips.")
    return len(used)
