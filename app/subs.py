"""Caption builder: short-form captions with the spoken word highlighted, in several styles.

Styles follow the looks trending on Shorts/Reels/TikTok (and OpenShorts' presets, MIT):
  bold     1-3 words, active word coloured and popped (default)
  hormozi  words appear as they are spoken, active word coloured
  pill     active word on a solid colour box (CapCut / Submagic look)
  oneword  one big word at a time
  clean    sentence case, soft shadow, the rest of the line dimmed
  classic  condensed Anton type, active word coloured
Fonts: Montserrat ExtraBold and Anton (SIL Open Font License), with Noto as fallback for other scripts.
"""
import re

HIGHLIGHTS = {            # ASS inline colours are &HBBGGRR (blue-green-red)
    "yellow": "&H00E5FF",
    "green": "&H12FFA3",
    "red": "&H5A3DFF",
    "cyan": "&HFFE14D",
    "purple": "&HED3A7C",
    "orange": "&H1A8CFF",
    "pink": "&HB45AFF",
    "white": "&HFFFFFF",
}
HOOK_BOX = "&H005A3DFF"   # Zippet red

STYLES = {
    "bold":    dict(font="Montserrat ExtraBold", size=82, max_words=3, max_chars=16, effect="pop", upper=True,
                    outline=7, shadow=3),
    "hormozi": dict(font="Montserrat ExtraBold", size=84, max_words=3, max_chars=14, effect="pop", upper=True,
                    outline=7, shadow=3, reveal=True),
    "pill":    dict(font="Montserrat ExtraBold", size=80, max_words=3, max_chars=14, effect="box", upper=True,
                    outline=6, shadow=0),
    "oneword": dict(font="Anton", size=140, max_words=1, max_chars=14, effect="pop", upper=True,
                    outline=8, shadow=3),
    "clean":   dict(font="Montserrat ExtraBold", size=66, max_words=4, max_chars=22, effect="dim", upper=False,
                    outline=0, shadow=4),
    "classic": dict(font="Anton", size=106, max_words=3, max_chars=18, effect="color", upper=True,
                    outline=6, shadow=2),
    "beast":   dict(font="Anton", size=124, max_words=2, max_chars=12, effect="pop", upper=True,
                    outline=11, shadow=4),
    "karaoke": dict(font="Montserrat ExtraBold", size=76, max_words=4, max_chars=20, effect="color", upper=True,
                    outline=6, shadow=2, reveal=True),
    "neon":    dict(font="Montserrat ExtraBold", size=80, max_words=3, max_chars=16, effect="pop", upper=True,
                    outline=3, shadow=9),
    "boxed":   dict(font="Anton", size=96, max_words=2, max_chars=12, effect="box", upper=True,
                    outline=7, shadow=0),
    "stack":   dict(font="Anton", size=132, max_words=2, max_chars=11, effect="pop", upper=True,
                    outline=9, shadow=3, reveal=True),
    "subtitle": dict(font="Montserrat ExtraBold", size=58, max_words=7, max_chars=34, effect="dim", upper=False,
                     outline=4, shadow=0),
}
STYLE_NAMES = {"bold": "Bold pop", "hormozi": "Word by word", "pill": "Pill box", "oneword": "One word",
               "clean": "Clean", "classic": "Classic", "beast": "Beast (huge, 2 words)", "karaoke": "Karaoke",
               "neon": "Neon glow", "boxed": "Boxed word", "stack": "Big stack", "subtitle": "Subtitles"}


def _scale(play):
    pw, ph = play
    return min(pw, ph) / 1080.0 * (0.78 if pw > ph else 1.0)


def header(caption_margin, st, play, highlight, hook_pos="top", hook_top=None):
    pw, ph = play
    base = _scale(play)
    size = int(round(st["size"] * base))
    hook_size = int(round(64 * base))
    outline = int(round(st["outline"] * base))
    shadow = int(round(st["shadow"] * base))
    hook_align, hook_margin = (8, int(round(ph * 0.075))) if hook_pos == "top" else (5, 0)
    if hook_top and hook_pos == "top":
        hook_margin = int(hook_top)                    # below a floating facecam
    box_pad = max(6, int(round(12 * base)))
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {pw}
PlayResY: {ph}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{st['font']},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,-1,0,0,0,100,100,1,0,1,{outline},{shadow},2,70,70,{caption_margin},1
Style: Active,{st['font']},{size},&H00FFFFFF,&H00FFFFFF,&H00{highlight[2:]},&H00000000,-1,0,0,0,100,100,1,0,3,{box_pad},0,2,70,70,{caption_margin},1
Style: Hook,Montserrat ExtraBold,{hook_size},&H00FFFFFF,&H00FFFFFF,{HOOK_BOX},&H00000000,-1,0,0,0,100,100,0,0,3,{max(8, int(18 * base))},0,{hook_align},90,90,{hook_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ts(sec):
    cs = int(round(max(0.0, sec) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


_EMOJI = re.compile(r"[\U00010000-\U0010FFFF☀-➿️]")


def clean(text):
    text = _EMOJI.sub("", text or "")
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def normalize_words(words):
    """Merge punctuation-only tokens into the previous word, drop empties, fix overlaps."""
    out = []
    for s, e, w in words:
        w = clean(w)
        if not w:
            continue
        if out and re.fullmatch(r"[^\w]+", w):
            ps, pe, pw = out[-1]
            out[-1] = (ps, max(pe, e), pw + w)
            continue
        out.append([float(s), float(e), w])
    for i, w in enumerate(out):
        if w[1] <= w[0]:
            w[1] = w[0] + 0.15
        # a single word is never on screen for long: Whisper sometimes stretches a word over
        # music or crowd noise, which left one word ("ARE") showing for 10+ seconds
        w[1] = min(w[1], w[0] + 0.25 + 0.09 * len(w[2]), w[0] + 1.2)
        if i + 1 < len(out) and w[1] > out[i + 1][0]:
            w[1] = max(w[0] + 0.05, out[i + 1][0])
    return [tuple(w) for w in out]


def chunk_words(words, max_words=3, max_chars=18, max_len=1.6, pause=0.45):
    chunks, cur = [], []
    for w in words:
        if cur:
            text_len = len(" ".join(x[2] for x in cur + [w]))
            ends_sentence = re.search(r"[.!?,;:]$", cur[-1][2]) is not None
            if (len(cur) >= max_words or text_len > max_chars or w[1] - cur[0][0] > max_len
                    or w[0] - cur[-1][1] > pause or ends_sentence):
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def _word_markup(chunk, wi, st, color):
    parts = []
    eff = st["effect"]
    for wj, (_s, _e, text) in enumerate(chunk):
        t = text.upper() if st["upper"] else text
        if wj == wi:
            if eff == "box":
                parts.append(r"{\rActive\3c" + color + r"&}" + t + r"{\rCaption}")
            elif eff == "pop":
                parts.append(r"{\c" + color + r"&\fscx112\fscy112}" + t + r"{\c&HFFFFFF&\fscx100\fscy100}")
            elif eff == "dim":
                parts.append(t)
            else:
                parts.append(r"{\c" + color + r"&}" + t + r"{\c&HFFFFFF&}")
        elif st.get("reveal") and wj > wi:
            parts.append(r"{\alpha&HFF&}" + t + r"{\alpha&H00&}")       # not spoken yet: keeps its slot
        elif eff == "dim":
            parts.append(r"{\alpha&H70&}" + t + r"{\alpha&H00&}")
        else:
            parts.append(t)
    return " ".join(parts)


def build(words, hook, duration, highlight="yellow", upper=True, caption_margin=560, font=None,
          play=(1080, 1920), margin_at=None, style="bold", hook_pos="top", progress=False,
          speaker_at=None, alt_color=None, hook_top=None):
    """margin_at(t) -> caption distance from the bottom for the layout on screen at time t."""
    st = dict(STYLES.get(style, STYLES["bold"]))
    if style != "clean" and style != "subtitle":
        st["upper"] = st["upper"] and upper
    color = HIGHLIGHTS.get(highlight, HIGHLIGHTS["yellow"])
    if st["effect"] == "box" and highlight in ("yellow", "white"):
        color = HIGHLIGHTS["purple"]                 # white text on a yellow/white box is unreadable
    if st["effect"] != "box" and highlight == "white":
        color = HIGHLIGHTS["yellow"]                 # white highlight on white text would be invisible
    lines = [header(caption_margin, st, play, color, hook_pos, hook_top)]
    h = clean(hook)
    if h:
        lines.append(f"Dialogue: 1,{ts(0)},{ts(duration)},Hook,,0,0,0,,{h.upper()}")
    if progress and duration > 1:
        # thin progress bar along the bottom edge, grows left -> right over the clip
        pw, ph = play
        bh = max(6, int(ph * 0.006))
        shape = f"m 0 0 l {pw} 0 l {pw} {bh} l 0 {bh}"
        lines.append(f"Dialogue: 2,{ts(0)},{ts(duration)},Caption,,0,0,0,,"
                     f"{{\\an7\\pos(0,{ph - bh})\\bord0\\shad0\\blur0\\1c{color}&\\1a&H10&"
                     f"\\fscx0\\fscy100\\t(0,{int(duration * 1000)},\\fscx100)\\p1}}{shape}{{\\p0}}")
    words = [w for w in normalize_words(words) if w[0] < duration]
    chunks = chunk_words(words, max_words=st["max_words"], max_chars=st["max_chars"])
    for ci, chunk in enumerate(chunks):
        c_start = chunk[0][0]
        c_end = max(chunk[-1][1], c_start + 0.4)
        nxt = chunks[ci + 1][0][0] if ci + 1 < len(chunks) else duration
        if 0 < nxt - c_end < 0.35:          # bridge tiny gaps -> no flicker
            c_end = nxt
        c_end = min(c_end, nxt if nxt > c_start else c_end, duration)
        mv = int(margin_at(c_start)) if margin_at else 0
        ccol = alt_color if (speaker_at and alt_color and speaker_at(c_start)) else color
        for wi, (ws, _we, _w) in enumerate(chunk):
            ev_start = c_start if wi == 0 else ws
            ev_end = chunk[wi + 1][0] if wi + 1 < len(chunk) else c_end
            if ev_end <= ev_start:
                continue
            pop = r"{\fad(40,0)}" if wi == 0 else ""
            lines.append(f"Dialogue: 0,{ts(ev_start)},{ts(ev_end)},Caption,,0,0,{mv},,{pop}"
                         f"{_word_markup(chunk, wi, st, ccol)}")
    return "\n".join(lines) + "\n"
