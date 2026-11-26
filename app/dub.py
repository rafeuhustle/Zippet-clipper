"""Dubbing: a clip in another language, spoken by VoiceStudio (github.com/debpalash/voicestudio).

VoiceStudio runs as its own container (start-with-dubbing.bat) and is used only through its
OpenAI-compatible speech API (POST /v1/audio/speech), so its AGPL code is never mixed into Zippet.

Steps for one clip:
  1. group the clip's caption words into lines
  2. translate the lines with the local Ollama model
  3. VoiceStudio speaks each line, asked to fit the time the original line took
  4. the original audio is turned down under the new voice (game sound and crowd stay)
  5. a new clip is rendered with the dubbed audio and captions in the new language

The voice is VoiceStudio's default voice, or a voice you design in VoiceStudio and name in
Settings. Zippet never clones the streamer's voice: that needs the streamer's permission.
"""
import json
import os
import re
import subprocess
import threading
import time
import traceback

import requests

from . import clipper, config, db, llm
from .config import DATA_DIR

LANGS = {"es": "Spanish", "pt": "Portuguese", "fr": "French", "de": "German", "it": "Italian",
         "hi": "Hindi", "bn": "Bangla", "ar": "Arabic", "id": "Indonesian", "ms": "Malay", "tr": "Turkish",
         "ru": "Russian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "en": "English"}


class DubError(Exception):
    pass


def _vs(s):
    v = s.get("voicestudio") or {}
    url = (v.get("url") or "http://voicestudio:3900").rstrip("/")
    headers = {"Authorization": f"Bearer {v['key']}"} if v.get("key") else {}
    return url, headers, v


def check(s=None):
    """Is VoiceStudio reachable and does it have a speech model? Returns a short status text."""
    s = s or config.get()
    url, headers, _ = _vs(s)
    try:
        r = requests.get(url + "/v1/models", headers=headers, timeout=10)
    except requests.RequestException:
        raise DubError("VoiceStudio isn't running. Start the app with start-with-dubbing.bat.")
    if r.status_code in (401, 403):
        raise DubError("VoiceStudio refused the key. Check the VoiceStudio key in Connections.")
    if r.status_code >= 400:
        raise DubError(f"VoiceStudio answered {r.status_code}.")
    models = [m.get("id") for m in (r.json().get("data") or [])]
    return {"ok": True, "models": models}


def lines_from_words(words, max_len=9.0, pause=0.6):
    """Group (start, end, word) into spoken lines: split on sentence ends, pauses and length."""
    lines, cur = [], []
    for w in words:
        if cur and (w[0] - cur[-1][1] > pause or w[1] - cur[0][0] > max_len
                    or re.search(r"[.!?]$", cur[-1][2])):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return [{"start": l[0][0], "end": l[-1][1], "text": " ".join(x[2] for x in l)} for l in lines]


def translate(lines, lang, s):
    """Translate all lines in one request so the model keeps the context."""
    target = LANGS.get(lang, lang)
    numbered = [{"i": i, "text": l["text"], "seconds": round(l["end"] - l["start"], 1)} for i, l in enumerate(lines)]
    prompt = (
        f"Translate these lines from a livestream clip into natural, casual {target} that a young "
        f"{target}-speaking audience would say. Keep slang energy. Each translation must be about as "
        "long to say as the original (see seconds), so keep it short. Keep names as they are.\n"
        f"{json.dumps(numbered, ensure_ascii=False)}\n"
        'Return ONLY JSON: {"lines": [{"i": 0, "text": "..."}]}'
    )
    try:
        r = llm.ollama_post(prompt, s, 0.3)
        r.raise_for_status()
        got = {int(x["i"]): str(x["text"]).strip() for x in json.loads(r.json()["response"]).get("lines", [])
               if str(x.get("text", "")).strip()}
    except Exception as e:  # noqa: BLE001
        raise DubError(f"Translation failed (is Ollama running?): {e}")
    missing = [i for i in range(len(lines)) if i not in got]
    if len(missing) > len(lines) // 3:
        raise DubError("The translation came back incomplete. Try again, or use a bigger Ollama model.")
    return [dict(l, text=got.get(i, l["text"])) for i, l in enumerate(lines)]


def speak(text, lang, seconds, s, out_path):
    url, headers, v = _vs(s)
    body = {"model": v.get("model") or "omnivoice", "input": text, "voice": v.get("voice") or "default",
            "language": lang, "response_format": "wav", "duration": max(0.6, round(seconds, 2))}
    if v.get("instruct"):
        body["instruct"] = v["instruct"]
    r = requests.post(url + "/v1/audio/speech", json=body, headers=headers, timeout=600)
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message") or r.text[:200]
        except ValueError:
            msg = r.text[:200]
        raise DubError(f"VoiceStudio could not speak a line: {msg}")
    with open(out_path, "wb") as f:
        f.write(r.content)


def _dur(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def _fit(src, dst, slot):
    """Speed a line up (max 1.3x, pitch kept) when it runs past its slot."""
    d = _dur(src)
    rate = min(1.3, d / slot) if slot > 0 and d > slot * 1.04 else 1.0
    af = f"atempo={rate:.3f}," if rate > 1.0 else ""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-af", af + "aresample=48000", "-ac", "2", dst],
                   check=True, timeout=120)
    return d / rate


def dub_clip(clip_id, lang):
    s = config.get()
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    work = os.path.dirname(clip["path"])
    with open(os.path.join(work, "words.json"), encoding="utf-8") as f:
        wj = json.load(f)
    cin = float(wj.get("in", 0.0))
    cout = float(wj.get("out") or (cin + wj["duration"]))
    dur = cout - cin
    words = [(w[0] - cin, w[1] - cin, w[2]) for w in wj["words"] if cin <= w[0] < cout]
    if not words:
        raise DubError("This clip has no speech to dub.")
    lines = lines_from_words(words)

    new_id = db.ex("INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, "
                   "chat_sample, status, source, job_id, reason) VALUES (?,?,?,?,?,?,?,?,?, 'rendering', 'dub', ?, ?)",
                   (clip["stream_id"], clip["channel"], clip["site"], time.time(), clip["spike_at"], clip["score"],
                    clip["start_at"], clip["end_at"], clip["chat_sample"], clip["job_id"],
                    f"{LANGS.get(lang, lang)} dub of clip {clip_id}"))
    dwork = os.path.join(DATA_DIR, "clips", str(new_id))
    os.makedirs(dwork, exist_ok=True)
    try:
        lines = translate(lines, lang, s)
        # 1. each line spoken by VoiceStudio, sped up slightly if it overruns
        tracks = []
        for i, ln in enumerate(lines):
            nxt = lines[i + 1]["start"] if i + 1 < len(lines) else dur
            slot = max(0.6, min(nxt, dur) - ln["start"])
            raw_wav = os.path.join(dwork, f"line{i}.wav")
            speak(ln["text"], lang, ln["end"] - ln["start"], s, raw_wav)
            fit_wav = os.path.join(dwork, f"fit{i}.wav")
            ln["spoken"] = _fit(raw_wav, fit_wav, slot)
            tracks.append(fit_wav)
            os.remove(raw_wav)

        # 2. original sound turned down under the new voice, then the lines on top
        duck = float((s.get("voicestudio") or {}).get("duck", 0.15))
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{cin:.3f}", "-t", f"{dur:.3f}", "-i", os.path.join(work, "raw.mp4")]
        for t in tracks:
            cmd += ["-i", t]
        speech_windows = "+".join(f"between(t,{ln['start']:.2f},{ln['start'] + ln['spoken']:.2f})" for ln in lines)
        graph = [f"[0:a]aresample=48000,volume='if({speech_windows},{duck},1)':eval=frame[bg]"]
        mix = ["[bg]"]
        for i, ln in enumerate(lines):
            ms = int(ln["start"] * 1000)
            graph.append(f"[{i + 1}:a]adelay={ms}|{ms},volume=1.6[v{i}]")
            mix.append(f"[v{i}]")
        graph.append("".join(mix) + f"amix=inputs={len(mix)}:normalize=0:dropout_transition=0,"
                     f"alimiter=limit=0.95[a]")
        cmd += ["-filter_complex", ";".join(graph), "-map", "0:v", "-map", "[a]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
                "-c:a", "aac", "-b:a", "192k", "-t", f"{dur:.3f}", os.path.join(dwork, "raw.mp4")]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            raise DubError("Mixing the dub failed: " + p.stderr.strip()[-300:])
        for t in tracks:
            os.remove(t)

        # 3. captions in the new language: each line's words spread over the time it is spoken
        new_words = []
        for ln in lines:
            toks = ln["text"].split()
            total = sum(len(t) for t in toks) or 1
            t0, span = ln["start"], ln["spoken"]
            for tok in toks:
                d = span * len(tok) / total
                new_words.append([round(t0, 3), round(t0 + d, 3), tok])
                t0 += d
        apath = os.path.join(work, "analysis.json")       # same picture: reuse the framing analysis
        if os.path.exists(apath):
            from . import reframe
            with open(apath) as f:
                a = reframe.window(json.load(f), cin, cout)
            with open(os.path.join(dwork, "analysis.json"), "w") as f:
                json.dump(a, f)
        with open(os.path.join(dwork, "words.json"), "w", encoding="utf-8") as f:
            json.dump({"words": new_words, "hook": "", "in": 0.0, "out": dur, "raw_duration": dur, "duration": dur,
                       "style": wj.get("style"), "layout": wj.get("layout"), "punch_in": wj.get("punch_in", True)},
                      f, ensure_ascii=False)
        hook = translate([{"start": 0, "end": 2, "text": clip.get("hook") or ""}], lang, s)[0]["text"] \
            if clip.get("hook") else ""
        title = translate([{"start": 0, "end": 4, "text": clip.get("title") or ""}], lang, s)[0]["text"] \
            if clip.get("title") else ""
        wjp = os.path.join(dwork, "words.json")
        with open(wjp, encoding="utf-8") as f:
            w2 = json.load(f)
        w2["hook"] = hook
        with open(wjp, "w", encoding="utf-8") as f:
            json.dump(w2, f, ensure_ascii=False)
        clipper.render_format(dwork, "9:16", int(s.get("render_res", 1080)), s, out_name="final.mp4")
        clipper.make_thumb(dwork)
        db.ex("UPDATE clips SET path=?, thumb=?, title=?, hook=?, caption=?, hashtags=?, transcript=?, status='review', "
              "note=? WHERE id=?",
              (os.path.join(dwork, "final.mp4"), os.path.join(dwork, "thumb.jpg"), title or clip["title"], hook,
               clip["caption"], clip["hashtags"], " ".join(l["text"] for l in lines),
               f"{LANGS.get(lang, lang)} dub. AI voice: label it as altered or synthetic content when you post.",
               new_id))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (f"Dub failed: {str(e)[:300]}", new_id))
        raise
    return new_id


def preflight(clip_id):
    """Fast checks before starting, so problems show up straight away in the dashboard."""
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    if not clip or not clip["path"]:
        raise DubError("This clip isn't rendered yet.")
    wpath = os.path.join(os.path.dirname(clip["path"]), "words.json")
    if not os.path.exists(wpath):
        raise DubError("This clip was made before dubbing existed. Re-make it to dub it.")
    check()


def start_dub(clip_id, lang):
    def run():
        try:
            dub_clip(clip_id, lang)
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=run, daemon=True).start()


SUB_LANGS = {"es": "Spanish", "pt": "Portuguese", "fr": "French", "de": "German", "it": "Italian", "nl": "Dutch",
             "pl": "Polish", "tr": "Turkish", "ru": "Russian", "uk": "Ukrainian", "ar": "Arabic", "hi": "Hindi",
             "bn": "Bengali", "ur": "Urdu", "id": "Indonesian", "ms": "Malay", "tl": "Filipino", "vi": "Vietnamese",
             "th": "Thai", "zh": "Chinese", "ja": "Japanese", "ko": "Korean", "sv": "Swedish", "no": "Norwegian",
             "da": "Danish", "fi": "Finnish", "el": "Greek", "ro": "Romanian", "hu": "Hungarian", "cs": "Czech",
             "he": "Hebrew", "fa": "Persian", "sw": "Swahili", "en": "English"}


def subtitle_clip(clip_id, lang):
    """A copy of the clip with captions, hook and title in another language. The ORIGINAL audio is kept;
    nothing is spoken by an AI voice. Good for separate language accounts."""
    s = config.get()
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    work = os.path.dirname(clip["path"])
    with open(os.path.join(work, "words.json"), encoding="utf-8") as f:
        wj = json.load(f)
    cin = float(wj.get("in", 0.0))
    cout = float(wj.get("out") or (cin + wj["duration"]))
    dur = cout - cin
    words = [(w[0] - cin, w[1] - cin, w[2]) for w in wj["words"] if cin <= w[0] < cout]
    if not words:
        raise DubError("This clip has no speech to translate.")
    name = SUB_LANGS.get(lang, lang)
    new_id = db.ex("INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, "
                   "chat_sample, status, source, job_id, reason, vibe, viral) "
                   "VALUES (?,?,?,?,?,?,?,?,?, 'rendering', 'translated', ?, ?, ?, ?)",
                   (clip["stream_id"], clip["channel"], clip["site"], time.time(), clip["spike_at"], clip["score"],
                    clip["start_at"], clip["end_at"], clip["chat_sample"], clip["job_id"],
                    f"{name} captions of clip {clip_id}", clip.get("vibe"), clip.get("viral")))
    dwork = os.path.join(DATA_DIR, "clips", str(new_id))
    os.makedirs(dwork, exist_ok=True)
    try:
        lines = translate(lines_from_words(words), lang, s)
        new_words = []
        for ln in lines:
            toks = ln["text"].split()
            total = sum(len(t) for t in toks) or 1
            t0, span = ln["start"], max(0.3, ln["end"] - ln["start"])
            for tok in toks:
                d = span * len(tok) / total
                new_words.append([round(t0, 3), round(t0 + d, 3), tok])
                t0 += d
        p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{cin:.3f}", "-t", f"{dur:.3f}",
                            "-i", os.path.join(work, "raw.mp4"), "-c:v", "libx264", "-preset", "veryfast", "-crf", "15",
                            "-c:a", "copy", os.path.join(dwork, "raw.mp4")], capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            raise DubError("Copying the footage failed: " + p.stderr.strip()[-200:])
        apath = os.path.join(work, "analysis.json")
        if os.path.exists(apath):
            from . import reframe
            with open(apath) as f:
                a = reframe.window(json.load(f), cin, cout)
            with open(os.path.join(dwork, "analysis.json"), "w") as f:
                json.dump(a, f)
        tr = lambda t, n=4: translate([{"start": 0, "end": n, "text": t}], lang, s)[0]["text"] if t else ""  # noqa: E731
        hook, title = tr(clip.get("hook") or wj.get("hook") or "", 2), tr(clip.get("title") or "")
        with open(os.path.join(dwork, "words.json"), "w", encoding="utf-8") as f:
            json.dump({"words": new_words, "hook": hook, "in": 0.0, "out": dur, "raw_duration": dur, "duration": dur,
                       "style": wj.get("style"), "layout": wj.get("layout"), "punch_in": wj.get("punch_in", True),
                       "tighten": False, "remove_fillers": False, "emoji": False, "speaker_colors": False,
                       "channel": clip.get("channel") or ""}, f, ensure_ascii=False)
        clipper.render_format(dwork, "9:16", int(s.get("render_res", 1080)), s, out_name="final.mp4")
        clipper.make_thumb(dwork)
        db.ex("UPDATE clips SET path=?, thumb=?, title=?, hook=?, caption=?, hashtags=?, transcript=?, status='review', "
              "note=? WHERE id=?",
              (os.path.join(dwork, "final.mp4"), os.path.join(dwork, "thumb.jpg"), title or clip["title"], hook,
               tr(clip.get("caption") or ""), clip["hashtags"], " ".join(l["text"] for l in lines),
               f"{name} captions, original audio", new_id))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (f"Translation failed: {str(e)[:300]}", new_id))
        raise
    return new_id
