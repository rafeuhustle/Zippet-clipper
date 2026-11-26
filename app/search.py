"""Find a moment by describing it ("when Speed falls off the bike", "the part where chat goes crazy
about the car") in a long video, Choppity "Clip anything"-style, but free and local.

Signals for each second: what is SAID (YouTube captions when they exist, otherwise a fast local
transcript), what CHAT says, what is ON SCREEN (game-event labels: grey death screen, chaos, big
text, taught screens) and a little loudness. The local LLM expands the request into the words people
would actually say or type, and later judges each candidate moment against the request.
"""
import glob
import json
import os
import re
import subprocess

import numpy as np

STOP = set("a an the of to in on at for and or but is are was were be been it its this that these those "
           "with when where what who whom which how why from by as he she they them his her their him "
           "i me my we our you your clip part moment find show bit time".split())


def _norm(t):
    return re.sub(r"[^a-z0-9' ]+", " ", (t or "").lower())


# ---------------------------------------------------------------- what is said


def youtube_captions(run, ytdlp_args, url, work):
    """[(start, end, text)] from YouTube's own (auto) captions, or [] if there are none."""
    out = os.path.join(work, "caps")
    try:
        run(ytdlp_args + ["--skip-download", "--write-auto-subs", "--write-subs", "--sub-langs", "en.*,en,-live_chat",
                          "--sub-format", "json3", "-o", out, url], timeout=900)
    except Exception:  # noqa: BLE001
        return []
    files = [f for f in glob.glob(out + "*.json3") if "live_chat" not in f]
    if not files:
        return []
    with open(files[0], encoding="utf-8", errors="ignore") as f:
        data = json.load(f)
    lines = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        txt = "".join(sg.get("utf8", "") for sg in segs).strip()
        if txt and txt != "\n":
            a = ev.get("tStartMs", 0) / 1000.0
            lines.append((a, a + ev.get("dDurationMs", 2000) / 1000.0, txt))
    return lines


def transcribe_long(audio, duration, model_fn, on_progress=None, chunk=600):
    """Fast transcript of a long file in 10-minute pieces (memory stays small)."""
    model = model_fn("base")
    lines, t = [], 0.0
    while t < duration:
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.1f}", "-t", f"{chunk}", "-i", audio, "-vn",
                            "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, timeout=900)
        a = np.frombuffer(p.stdout, np.float32)
        if len(a) > 16000:
            segs, _info = model.transcribe(a, language=None, vad_filter=True, beam_size=1,
                                           condition_on_previous_text=False)
            for sg in segs:
                lines.append((t + sg.start, t + sg.end, sg.text.strip()))
        t += chunk
        if on_progress:
            on_progress(min(t, duration))
    return lines


# ---------------------------------------------------------------- understanding the request


def expand(query, s, llm_json):
    """Words/phrases someone would SAY, TYPE IN CHAT, or SEE for this moment."""
    base = [w for w in _norm(query).split() if w not in STOP and len(w) > 1]
    terms = {w: 1.0 for w in base}
    if len(base) >= 2:
        terms[" ".join(base)] = 2.0
    try:
        got = llm_json(
            "A clipper wants to find this moment in a long livestream: \"" + query + "\".\n"
            "List what would be SAID on stream at that moment (words and short phrases), what CHAT would type "
            "(slang, emotes like LUL, OMEGALUL, W, L, 💀), and whether the screen would show one of: "
            "flash on screen, screen went grey, chaos on screen, big text on screen.\n"
            'Return ONLY JSON: {"said": ["..."], "chat": ["..."], "screen": ["..."]} with 5-15 said, '
            "3-10 chat, 0-2 screen items, all lowercase.", s)
        for w in got.get("said", [])[:15]:
            if isinstance(w, str) and _norm(w).strip():
                terms.setdefault(_norm(w).strip(), 0.8)
        chat = [_norm(w).strip() for w in got.get("chat", [])[:10] if isinstance(w, str) and _norm(w).strip()]
        screen = [w.lower().strip() for w in got.get("screen", [])[:2] if isinstance(w, str)]
    except Exception:  # noqa: BLE001
        chat, screen = [], []
    return terms, chat, screen


def _hits(text, terms):
    t = " " + _norm(text) + " "
    score = 0.0
    for term, w in terms.items():
        if " " in term:
            if f" {term} " in t:
                score += w
        elif re.search(rf"\b{re.escape(term)}\w{{0,3}}\b", t):      # fall / falls / falling
            score += w
    return score


def relevance(n, query, terms, chat_terms, screen_terms, lines, msgs, game_labels, loud=None):
    """Per-second relevance to the request (0 = unrelated)."""
    said = np.zeros(n, np.float32)
    for a, b, txt in lines:
        h = _hits(txt, terms)
        if h:
            for i in range(max(0, int(a)), min(n, int(b) + 1)):
                said[i] = max(said[i], h)
    chat = np.zeros(n, np.float32)
    if chat_terms or terms:
        cterms = {**{t: 0.5 for t in chat_terms}, **{t: 0.3 for t in terms if " " not in t}}
        for t, txt in msgs or []:
            i = int(t)
            if 0 <= i < n:
                chat[i] += _hits(txt, cterms)
    screen = np.zeros(n, np.float32)
    names = [_norm(x) for x in screen_terms] + [w for w in _norm(query).split() if len(w) > 3]
    for sec, lab in (game_labels or {}).items():
        lab_n = _norm(lab)
        if 0 <= sec < n and any(x and (x in lab_n or lab_n in x) for x in names):
            screen[sec] = 2.5
    # people talk about it around the moment; chat reacts in the ~20 s after it
    k_said = np.ones(25, np.float32)
    rel = np.convolve(said, k_said, mode="same") / 4.0
    c_fwd = np.convolve(chat[::-1], np.ones(20, np.float32), mode="full")[:n][::-1]   # sum of next 20 s
    rel += np.minimum(c_fwd, 12.0) * 0.25
    rel += np.convolve(screen, np.ones(5, np.float32), mode="same")
    if loud is not None and len(loud) and rel.max() > 0:
        L = np.zeros(n, np.float32)
        L[:min(n, len(loud))] = loud[:n]
        z = (L - np.median(L)) / (np.std(L) + 1e-6)
        rel += 0.15 * np.clip(z, 0, 3) * (rel > 0)
    return rel
