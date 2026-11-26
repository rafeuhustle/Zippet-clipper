"""Turns raw footage into a finished vertical clip with captions, hook and title."""
import glob
import json
import os
import queue
import re
import subprocess
import threading
import time
import traceback

from . import config, db, extras, gameevents, llm, reframe, remix, subs
from .config import DATA_DIR

_q = queue.Queue()
_models = {}
_model_lock = threading.Lock()

# Phrases Whisper tends to invent over music or silence.
HALLUCINATIONS = re.compile(
    r"^(thanks?( you)? (so much )?for watching|please subscribe|subscribe to (my|the) channel|"
    r"like and subscribe|see you (in the )?next (time|video)|bye[.!]*|you|thank you[.!]*|"
    r"\[?music\]?|\(music\)|♪+)[.!\s]*$", re.I)


def enqueue(clip_id, segments):
    _q.put((clip_id, segments))


def start():
    threading.Thread(target=_loop, daemon=True).start()


def run(cmd, cwd=None, timeout=1800):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr.strip()[-400:]}")
    return p


def _model(name):
    from faster_whisper import WhisperModel
    with _model_lock:
        if name not in _models:
            _models[name] = WhisperModel(name, device="cpu", compute_type="int8",
                                         download_root=os.path.join(DATA_DIR, "models"))
        return _models[name]


_parakeet = None


def load_audio(path, seconds=None):
    """Decode audio with ffmpeg to 16 kHz mono float32 (avoids PyAV version problems)."""
    import numpy as np
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000"]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-f", "s16le", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg could not read the audio: " + p.stderr.decode("utf-8", "ignore")[-300:])
    return np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def _to_wav16k(path):
    out = path.rsplit(".", 1)[0] + ".16k.wav"
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", out], timeout=600)
    return out


def parakeet_words(tokens, stamps, end_time):
    """Join Parakeet sub-word tokens into words with start/end times."""
    words = []
    for i, (tok, t) in enumerate(zip(tokens, stamps)):
        if tok is None:
            continue
        new_word = tok.startswith((" ", "\u2581")) or not words
        piece = tok.replace("\u2581", " ")
        if new_word and piece.strip():
            words.append([float(t), float(t), piece.strip()])
        elif words:
            words[-1][2] += piece.strip() if piece.strip() else ""
        nxt = stamps[i + 1] if i + 1 < len(stamps) else min(end_time, float(t) + 0.4)
        if words:
            words[-1][1] = float(nxt)
    out = []
    for i, (s_, e, w) in enumerate(words):
        if i + 1 < len(words):
            e = min(e, words[i + 1][0])
        out.append((s_, max(e, s_ + 0.08), w))
    return out


def transcribe_parakeet(path, duration):
    """English captions with NVIDIA Parakeet (free, CC-BY-4.0) through the onnx-asr library."""
    global _parakeet
    import onnx_asr
    with _model_lock:
        if _parakeet is None:
            _parakeet = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v2", quantization="int8").with_timestamps()
    wav = _to_wav16k(path)
    try:
        res = _parakeet.recognize(wav)
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass
    words = parakeet_words(list(res.tokens or []), list(res.timestamps or []), duration)
    text = (res.text or "").strip()
    speech = sum(e - s_ for s_, e, _ in words)
    return words, [(0.0, duration, text)] if text else [], text, speech


def detect_language(path):
    """Quick language check with the small Whisper 'base' model on the first 30 seconds."""
    try:
        audio = load_audio(path, seconds=30)
        _segments, info = _model("base").transcribe(audio, beam_size=1, vad_filter=True)
        return info.language or "en"
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return "en"


def transcribe_best(path, s, model_name, duration):
    """Parakeet for English (most accurate), Whisper for other languages or if Parakeet fails."""
    lang = s.get("caption_language") or ""
    if s.get("caption_engine") == "parakeet":
        if not lang:
            lang = detect_language(path)
        if lang == "en":
            try:
                r = transcribe_parakeet(path, duration)
                if r[0]:
                    return r
            except Exception:  # noqa: BLE001
                traceback.print_exc()
    return transcribe(path, model_name, lang or None, prompt=extras.whisper_prompt(s))


def transcribe(path, model_name, language=None, prompt=None):
    """Return (words, segments, text, speech_seconds).
    words = [(start, end, word)], segments = [(start, end, text)]."""
    try:
        model = _model(model_name)
    except ImportError:
        return [], [], "", 0.0
    audio = load_audio(path)
    if audio.size < 1600:
        return [], [], "", 0.0
    segments, _info = model.transcribe(
        audio, word_timestamps=True, beam_size=5, language=language or None,
        vad_filter=True, vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200},
        condition_on_previous_text=False, no_speech_threshold=0.6, temperature=[0.0, 0.2, 0.4],
        initial_prompt=prompt or None)
    words, segs, texts = [], [], []
    for seg in segments:
        t = seg.text.strip()
        if not t:
            continue
        if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
            continue                         # probably noise
        if HALLUCINATIONS.match(t) and seg.no_speech_prob > 0.2:
            continue
        if seg.compression_ratio > 2.6:      # repeated-text loop
            continue
        segs.append((float(seg.start), float(seg.end), t))
        texts.append(t)
        for w in seg.words or []:
            if w.word.strip():
                words.append((float(w.start), float(w.end), w.word.strip()))
    speech = sum(e - s for s, e, _ in words)
    return words, segs, " ".join(texts).strip(), speech


def _layout_filter(layout, tw=1080, th=1920):
    if layout == "crop":
        return f"[0:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1"
    return (f"[0:v]split=2[a][b];"
            f"[a]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},boxblur=24:2[bg];"
            f"[b]scale={tw}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")


PAD = 10.0     # seconds of extra footage kept on each side of a clip, so it can be trimmed longer later


def finish(clip_id, work, duration, s, model_name, meta=None, force_review=False, review_note="",
           clip_in=0.0, clip_out=None, peak=None):
    """raw.mp4 in `work` (the clip plus up to PAD seconds either side) -> captions, title, vertical
    final.mp4, thumbnail; updates the clip row. clip_in/clip_out mark the clip inside raw.mp4."""
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    s = extras.preset_for(s, clip.get("channel"))
    try:
        from . import campaigns
        camp = campaigns.active_for(clip.get("channel"))
        if camp:
            s = {**s, **campaigns.overrides(camp)}
            db.ex("UPDATE clips SET campaign_id=? WHERE id=?", (camp["id"], clip_id))
            clip["campaign_id"] = camp["id"]
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    raw = os.path.join(work, "raw.mp4")
    raw_dur = reframe.probe(raw)[3] or (clip_in + duration)
    clip_out = clip_out if clip_out is not None else min(raw_dur, clip_in + duration)
    words, caption_error = [], ""
    if s["subtitles"]:
        try:
            words, _segs, _text, _speech = transcribe_best(raw, s, model_name, raw_dur)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            caption_error = f"Captions failed: {str(e)[:150]}"
    if words:
        words = extras.apply_vocab(words, s)
    if peak is not None and words and meta is None and s.get("complete_moments", True):
        # live clip: let the editor-AI pick where the WHOLE moment starts and ends inside the recording
        # (setup -> payoff -> full reaction), on sentence edges, instead of a fixed 40 s / 15 s window
        try:
            from . import dub, vod
            segs = [(ln["start"], ln["end"], ln["text"]) for ln in dub.lines_from_words(words)]
            moment = max(0.0, peak - 8)                 # chat reacts a few seconds after the moment
            react = max(clip_out - 3, peak + 6)
            manual = (clip.get("reason") or "").startswith("Clipped by you")
            hard = min(175, max(int(s["vod_max_len"]), int(s.get("max_clip_len", 150))))
            if manual:
                clip_in, clip_out = vod._snap(segs, clip_in, clip_out, 5, hard + 60, raw_dur,
                                              must_start=clip_in + 2, must_end=clip_out - 2)
            else:
                chat = json.loads(clip.get("chat_sample") or "[]")
                _sc, st, en, why, jm = vod.judge(clip["channel"], "live stream", segs, chat, raw_dur, moment, s,
                                                 react_rel=react)
                if why != "Loud / busy moment" and en - st >= 5:
                    clip_in, clip_out = st, en
                    if jm.get("title"):
                        if jm.get("skip_rel"):
                            jm["skips"] = [jm["skip_rel"]]
                        meta = jm
                else:
                    clip_in, clip_out = vod._snap(segs, clip_in, clip_out, int(s["vod_min_len"]), hard, raw_dur,
                                                  must_start=moment - 4, must_end=react)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        if s.get("caption_translate_en"):
            try:
                if (s.get("caption_language") or detect_language(raw)) != "en":
                    words = extras.translate_words_to_english(words, s)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
    inside = [w for w in words if clip_in <= w[0] < clip_out]
    text = " ".join(w[2] for w in inside)
    speech_ratio = sum(e - s_ for s_, e, _ in inside) / max(0.1, clip_out - clip_in)
    if meta is None:
        chat_sample = json.loads(clip.get("chat_sample") or "[]")
        meta = llm.make_meta(clip["channel"], text, chat_sample, s)

    # everything needed to re-render, trim or restyle later
    with open(os.path.join(work, "words.json"), "w", encoding="utf-8") as f:
        json.dump({"words": words, "hook": meta.get("hook", ""), "in": clip_in, "out": clip_out,
                   "raw_duration": raw_dur, "duration": clip_out - clip_in, "style": None, "layout": None,
                   "peak": meta.get("peak", peak), "live": peak is not None, "skips": meta.get("skips") or [],
                   "events": meta.get("events") or [], "channel": clip.get("channel") or ""},
                  f, ensure_ascii=False)
    render_format(work, "9:16", int(s.get("render_res", 1080)), s, out_name="final.mp4")
    make_thumb(work)

    status, note = "ready", ""
    if caption_error:
        status, note = "review", caption_error
    elif force_review:
        status, note = "review", review_note
    elif s["music_hold"] and s["subtitles"] and speech_ratio < 0.2:
        status, note = "review", "Little speech found - may be mostly music. Check before posting."
    elif not s["auto_publish"]:
        status = "review"
    vparts = meta.get("viral_parts")
    viral = llm.viral_score(vparts, clip.get("score") or 0)
    db.ex("UPDATE clips SET viral=?, viral_parts=? WHERE id=?",
          (viral, json.dumps(vparts) if vparts else None, clip_id))
    if s.get("censor_captions"):
        for k in ("title", "hook", "caption"):
            meta[k] = extras.censor_text(meta.get(k, ""))
    db.ex("UPDATE clips SET path=?, thumb=?, title=?, hook=?, caption=?, hashtags=?, transcript=?, "
          "speech_ratio=?, status=?, note=?, vibe=? WHERE id=?",
          (os.path.join(work, "final.mp4"), os.path.join(work, "thumb.jpg"), meta.get("title", ""),
           meta.get("hook", ""), meta.get("caption", ""), " ".join(meta.get("hashtags") or []), text,
           round(speech_ratio, 2), status, note, (meta.get("vibe") or "")[:20] or None, clip_id))


def make_thumb(work):
    with open(os.path.join(work, "words.json"), encoding="utf-8") as f:
        dur = json.load(f).get("duration", 2)
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", str(min(1.0, dur / 2)), "-i", "final.mp4",
         "-frames:v", "1", "-q:v", "4", "thumb.jpg"], cwd=work)


LAYOUT_MODES = {"auto": "auto", "fit": "fit", "fill": "fill", "blur": "fit", "crop": "fill"}


def _analysis(work, src="raw.mp4"):
    path = os.path.join(work, "analysis.json" if src == "raw.mp4" else f"analysis_{src[:-4]}.json")
    a = None
    if os.path.exists(path):
        with open(path) as f:
            a = json.load(f)
        if "subband" in a:
            return a
    else:
        for old in glob.glob(os.path.join(work, "analysis_tight_*.json")):
            os.remove(old)
        a = reframe.analyze(os.path.join(work, src))
    try:                                   # exact webcam box + the game's own subtitle line
        scan = gameevents.scan_screen(os.path.join(work, src), a.get("duration"), reframe.inset_face(a["samples"]))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        scan = {"inset": None, "subband": None}
    a["inset"], a["subband"] = scan.get("inset"), scan.get("subband")
    try:                                   # screen-locked HUD (minimap, kill feed) for game-aware framing
        a["hud"] = gameevents.detect_hud(os.path.join(work, src), a.get("duration"),
                                         inset=a["inset"] or reframe.detect_inset(a["samples"]))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        a["hud"] = []
    with open(path, "w") as f:
        json.dump(a, f)
    return a


def render_format(work, aspect, res, s, out_name=None):
    """Render the clip (in..out of raw.mp4) to one format/resolution with captions. Returns the path."""
    out_name = out_name or f"final_{aspect.replace(':', 'x')}_{res}.mp4"
    out = os.path.join(work, out_name)
    raw = os.path.join(work, "raw.mp4")
    with open(os.path.join(work, "words.json"), encoding="utf-8") as f:
        wj = json.load(f)
    try:                                   # the streamer's style preset, if one is assigned
        s = extras.preset_for(s, wj.get("channel") or extras.channel_of_work(work))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    cin = float(wj.get("in", 0.0))
    cout = float(wj.get("out") or (cin + wj["duration"]))
    style = wj.get("style") or s.get("caption_style", "bold")
    tw, th = reframe.ASPECTS[aspect]
    if res != 1080:
        tw, th = reframe._even(tw * res / 1080), reframe._even(th * res / 1080)
    mode = LAYOUT_MODES.get(wj.get("layout") or s.get("layout", "auto"), "auto")
    opt = lambda k, d=True: wj.get(k, s.get(k, d))  # noqa: E731  per-clip override, else setting
    cin0 = cin
    log = []

    # remix edit: jump-cut dead air, filler words and skipped parts (never the loud reaction),
    # then work on the tightened file
    src, cuts, keep = raw, [], [(cin, cout)]
    loud = reframe.emphasis_times(raw, cin, cout - cin)
    # zooms only on the biggest reactions: at most one per ~20 s
    strong = reframe.emphasis_times(raw, cin, cout - cin, max_count=max(1, int((cout - cin) // 20)), strict=True)
    protect = [cin + t for t in loud]
    if wj.get("peak") is not None:      # live: chat reacts ~10 s after the moment
        pk = float(wj["peak"])
        protect.append((pk - 10, pk + 1) if wj.get("live") else (pk - 3, pk + 3))
    zones = [(p - 1.5, p + 1.5) if isinstance(p, (int, float)) else p for p in protect]
    skips = [tuple(x) for x in wj.get("skips") or []]
    if opt("tighten") or opt("remove_fillers") or skips:
        try:
            keep = remix.keep_ranges(raw, cin, cout, wj["words"], protect=protect,
                                     min_gap=float(s.get("tighten_gap", 0.6)), gaps=bool(opt("tighten")),
                                     fillers=bool(opt("remove_fillers")), exclude=skips)
            if len(keep) > 1 or keep[0][0] > cin + 0.05 or keep[-1][1] < cout - 0.05:
                src = remix.build_tight(raw, keep, work)
                cut_total = (cout - cin) - sum(b - a for a, b in keep)
                log.append(f"Cut {len(keep) - 1 + (keep[0][0] > cin + 0.05)} pauses/fillers/skips "
                           f"({cut_total:.1f} s) so it never drags")
                words = []
                for w in wj["words"]:
                    t0 = remix.remap(w[0], keep)
                    if t0 is not None:
                        words.append((t0, t0 + (w[1] - w[0]), w[2]))
                cuts = remix.cut_points(keep)
                loud = [x for x in (remix.remap(cin + t, keep) for t in loud) if x is not None]
                strong = [x for x in (remix.remap(cin + t, keep) for t in strong) if x is not None]
                zones = [(remix.remap_near(a, keep), remix.remap_near(b, keep)) for a, b in zones]
                cin, cout = 0.0, sum(b - a for a, b in keep)
            else:
                keep = [(cin, cout)]
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            src, cuts, keep = raw, [], [(cin, cout)]
    if src == raw:
        words = [(w[0] - cin, w[1] - cin, w[2]) for w in wj["words"] if cin - 0.05 <= w[0] < cout]
        zones = [(a - cin, b - cin) for a, b in zones]
    if opt("remove_fillers"):
        before = len(words)
        words = [w for w in words if not extras.is_filler(w[2])]
        if before - len(words) and not any("fillers" in x for x in log):
            log.append(f"Hid {before - len(words)} filler words from the captions")
    duration = cout - cin
    for j in wj.get("joins") or []:                 # combined clips: a whoosh where two moments meet
        cuts.append(float(j))
    memes = []
    if opt("memes"):
        cands = []
        for t_abs, lab in wj.get("events") or []:   # game events first, then the loudest reactions
            t = (t_abs - cin0) if src == raw else remix.remap(t_abs, keep)
            if t is not None:
                cands.append((float(t) + 0.4, lab))
        cands += [(float(t), None) for t in loud]
        for t, lab in cands:
            if 1.0 < t < duration - 1.6 and all(abs(t - m[0]) >= 6 for m in memes):
                memes.append((t, lab))
            if len(memes) >= 2:
                break
        loud = sorted(set(loud) | {m[0] for m in memes})
    try:
        analysis = reframe.window(_analysis(work, os.path.basename(src)), cin, cout)
        segs = reframe.plan(analysis, aspect, mode)
        if opt("punch_in"):
            # zoom only when it earns it: the biggest reactions, at most one per ~20 s and never
            # closer than 12 s; jump cuts already give the edit its rhythm, so they get no zoom
            picked = []
            for t in sorted(strong):
                if all(abs(t - q) >= 12.0 for q in picked):
                    picked.append(t)
            segs = reframe.apply_punch_ins(segs, picked)
            if picked:
                log.append(f"Punch-in zoom at {', '.join(f'{t:.1f}s' for t in picked[:6])}")
        W, H = analysis["w"], analysis["h"]
        margin_at = lambda t: reframe.caption_margin(reframe.layout_at(segs, t), tw, th, W, H)  # noqa: E731
        hook_px = reframe.hook_top(reframe.layout_at(segs, 0.5), tw, th, W, H)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        analysis, segs, margin_at, hook_px = None, None, None, None

    if s.get("_preset"):
        log.append(f"Style preset: {s['_preset']}")
    if opt("censor_captions", False):
        masked = [(a, b, extras.censor(t)) for a, b, t in words]
        n_m = sum(1 for x, y in zip(words, masked) if x[2] != y[2])
        words = masked
        if n_m:
            log.append(f"Masked {n_m} swear word(s) in the captions (the audio is untouched)")
    speaker_at, alt_color = None, None
    if opt("speaker_colors") and s["subtitles"] and len(words) >= 8:
        try:
            from . import dub, speakers
            lines = dub.lines_from_words(words)
            who = speakers.assign(src, cin, lines)
            if who and any(who):
                spans = [(ln["start"], ln["end"], k) for ln, k in zip(lines, who)]
                speaker_at = lambda t: next((k for a, b, k in spans if a - 0.05 <= t < b + 0.3), 0)  # noqa: E731
                main_c = s.get("caption_color", "yellow")
                alt_color = subs.HIGHLIGHTS["cyan" if main_c != "cyan" else "yellow"]
                log.append(f"Two speakers: {sum(1 for k in who if k == 0)} lines in the main colour, "
                           f"{sum(1 for k in who if k == 1)} in the second colour")
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    # overlays: B-roll under the captions, emojis and logo on top
    under, over = [], []
    if opt("broll", False):
        try:
            for st, en, path, q in extras.plan_broll(words, duration, s, avoid=zones):
                under.append({"kind": "video", "path": path, "start": st, "end": en, "cover": True})
                log.append(f"B-roll \"{q}\" at {st:.1f}s")
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    if opt("emoji") and s["subtitles"]:
        try:
            st_ = subs.STYLES.get(style, subs.STYLES["bold"])
            fsize = st_["size"] * tw / 1080
            picks = extras.pick_emojis(words, duration, avoid=[(m[0] - 1.5, m[0] + 1.8) for m in memes])
            for t, e in picks:
                m = margin_at(t) if margin_at else int(th * 0.2)
                size = int(fsize * 1.45)
                cy = th - m - fsize * 1.35 - size * 0.55
                over.append({"kind": "image", "path": extras.emoji_png(e), "start": t, "end": min(duration, t + 1.3),
                             "w": size, "cx": tw / 2, "cy": max(size * 0.6, cy), "pop": True})
            if over:
                log.append("Emoji pops: " + " ".join(f"{e} {t:.1f}s" for t, e in picks))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            over = []
    meme_lines = []
    if memes and s["subtitles"]:
        try:
            texts = extras.meme_texts(work, memes, words, s)
            st_ = subs.STYLES.get(style, subs.STYLES["bold"])
            cap_fs = st_["size"] * tw / 1080
            fs = int(tw * 0.115)
            for (t, lab), (txt, emo) in zip(memes, texts):
                if opt("censor_captions", False):
                    txt = extras.censor_text(txt)
                m = margin_at(t) if margin_at else int(th * 0.2)
                y = max(th * 0.2, th - m - cap_fs * 1.7 - fs * 0.6)
                meme_lines.append(extras.meme_ass(txt, t, min(duration, t + 1.5), tw / 2, y, fs))
                if emo:
                    try:
                        size = int(fs * 1.25)
                        over.append({"kind": "image", "path": extras.emoji_png(emo), "start": t + 0.08,
                                     "end": min(duration, t + 1.5), "w": size, "cx": tw / 2,
                                     "cy": max(size * 0.6, y - fs * 1.05), "pop": True})
                    except Exception:  # noqa: BLE001
                        pass
            log.append("Meme moments: " + ", ".join(f"\"{x[0]}\" at {t:.1f}s" + (f" ({lab})" if lab else "")
                                                     for (t, lab), x in zip(memes, texts)))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    lp = extras.logo_path() if opt("brand_logo", False) else None
    if lp:
        lw = int(tw * 0.13)
        over.append({"kind": "image", "path": lp, "start": 0, "end": duration, "w": lw, "x": tw - lw - int(tw * 0.03),
                     "y": int(th * 0.015), "opacity": 0.85})

    ass = os.path.join(work, f"subs_{aspect.replace(':', 'x')}_{res}.ass")
    with open(ass, "w", encoding="utf-8") as f:
        f.write(subs.build(words if s["subtitles"] else [], extras.censor_text(wj.get("hook", "")) if opt("censor_captions", False) else wj.get("hook", ""), duration,
                           highlight=s.get("caption_color", "yellow"), upper=s.get("caption_upper", True),
                           caption_margin=int(th * 0.2), play=(tw, th), margin_at=margin_at, style=style,
                           hook_pos=s.get("hook_position", "top"), progress=s.get("progress_bar", True),
                           speaker_at=speaker_at, alt_color=alt_color, hook_top=hook_px))
        for ln in meme_lines:
            f.write(ln + "\n")
    audio = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000"
    try:
        fps = reframe.pick_fps(reframe.probe(src)[2], s.get("output_fps", "auto"))
    except Exception:  # noqa: BLE001
        fps = 30
    if fps == 60:
        log.append("Kept the smooth 60 fps of the original")
    if opt("clean_voice", False):
        audio = extras.CLEAN_VOICE + audio
        log.append("Cleaned the voice (noise reduction + compression)")
    sound = {k: opt(k) for k in ("sfx", "music")}

    def done():
        n = _finish_sound(work, out, duration, loud, cuts, {**s, **sound}, words=words)
        if n:
            log.append(n)
        if opt("spoken_hook", False) and wj.get("hook"):
            n2 = _spoken_hook(work, out, wj["hook"], duration, s)
            if n2:
                log.append(n2)
        if out_name == "final.mp4":
            with open(os.path.join(work, "edit_log.json"), "w", encoding="utf-8") as f:
                json.dump({"log": log, "keep": [list(k) for k in keep], "duration": duration,
                           "words": [list(w) for w in words]}, f, ensure_ascii=False)
        return out

    if segs:
        try:
            reframe.render(src, out, aspect, analysis, segs, ass_path=ass, res=res, workdir=work,
                           audio_filter=audio, src_offset=cin, duration=duration, under=under, over=over,
                           fps=fps)
            return done()
        except Exception:  # noqa: BLE001
            traceback.print_exc()          # fall back to the simple layout below
    vf = (_layout_filter("blur", tw, th) if aspect != "16:9" else
          f"[0:v]scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{cin:.3f}", "-t", f"{duration:.3f}",
         "-i", os.path.basename(src), "-filter_complex",
         vf + f",subtitles={os.path.basename(ass)}:fontsdir=/usr/share/fonts[v]",
         "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "aac", "-b:a", "160k", "-af", audio,
         "-movflags", "+faststart", out_name], cwd=work)
    return done()


def _spoken_hook(work, out, hook, duration, s):
    """A narrator reads the hook over the first seconds (AutoClip-style). Generic voice from
    VoiceStudio, never a streamer's; the original audio only dips a little underneath, then returns."""
    try:
        from . import dub
        text = re.sub(r"[^\w\s'?!.,]", "", hook).strip()
        if not text:
            return ""
        vo = os.path.join(work, "hook_vo.wav")
        key = os.path.join(work, "hook_vo.txt")
        if not (os.path.exists(vo) and os.path.exists(key) and open(key, encoding="utf-8").read() == text):
            dub.speak(text, "en", min(3.0, 0.5 + 0.33 * len(text.split())), s, vo)
            with open(key, "w", encoding="utf-8") as f:
                f.write(text)
        vlen = min(duration - 0.5, dub._dur(vo) or 2.5)
        tmp = out[:-4] + "_vo.mp4"
        graph = (f"[0:a]volume='if(lt(t,{vlen + 0.35:.2f}),0.4,1)':eval=frame[orig];"
                 "[1:a]aresample=48000,adelay=120|120,volume=1.6[vo];"
                 "[orig][vo]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95[a]")
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", out, "-i", vo, "-filter_complex", graph,
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
             tmp], cwd=work)
        os.replace(tmp, out)
        return f"Spoken hook: \"{text}\""
    except Exception as e:  # noqa: BLE001
        print("spoken hook skipped:", e)
        return ""


def _finish_sound(work, out, duration, impacts, cuts, s, words=()):
    """Whoosh/impact/swish SFX and an optional ducked music bed. Never fatal. Returns a log line."""
    if not (s.get("sfx", True) or s.get("music", True)):
        return ""
    try:
        music = remix.music_track(work) if s.get("music", True) else None
        tmp = out[:-4] + "_snd.mp4"
        sfx_on = s.get("sfx", True)
        if remix.sound_design(out, tmp, duration, impacts=impacts if sfx_on else (),
                              cuts=cuts if sfx_on else (), music=music, s={**s, "sfx_open": sfx_on},
                              speech=[(w[0], w[1]) for w in words]):
            os.replace(tmp, out)
            bits = []
            if sfx_on:
                bits.append(f"whoosh + {min(3, len(impacts))} impacts + {min(5, len(cuts))} cut swishes")
            if music:
                bits.append(f"music bed '{os.path.basename(music)}' ducked under the voice")
            return "Sound: " + ", ".join(bits)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    return ""


def rerender(clip_id):
    """Re-render a clip after an edit; drops cached extra formats so they are rebuilt on demand."""
    s = config.get()
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    work = os.path.dirname(clip["path"])
    prev = clip["status"] if clip["status"] not in ("rendering", "failed") else "review"
    db.ex("UPDATE clips SET status='rendering' WHERE id=?", (clip_id,))
    try:
        for f in os.listdir(work):
            if f.startswith("final_") and f.endswith(".mp4"):
                os.remove(os.path.join(work, f))
        render_format(work, "9:16", int(s.get("render_res", 1080)), s, out_name="final.mp4")
        make_thumb(work)
        db.ex("UPDATE clips SET status=?, note=? WHERE id=?", (prev, "Edited", clip_id))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        db.ex("UPDATE clips SET status=?, note=? WHERE id=?", (prev, f"Edit failed: {str(e)[:200]}", clip_id))


def render_live(clip_id, segments):
    s = config.get()
    clip = db.q("SELECT * FROM clips WHERE id=?", (clip_id,), one=True)
    if not clip:
        return
    work = os.path.join(DATA_DIR, "clips", str(clip_id))
    os.makedirs(work, exist_ok=True)
    db.ex("UPDATE clips SET status='rendering' WHERE id=?", (clip_id,))
    with open(os.path.join(work, "list.txt"), "w") as f:
        for _t, p in segments:
            f.write(f"file '{os.path.basename(p)}'\n")
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", "list.txt", "-c", "copy", "joined.ts"], cwd=work)
    avail = reframe.probe(os.path.join(work, "joined.ts"))[3] or (segments[-1][0] + 10 - segments[0][0])
    raw_start = max(segments[0][0], clip["start_at"] - PAD - 45)   # lead-in so the setup can be included
    raw_end = min(segments[0][0] + avail, clip["end_at"] + PAD)
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{raw_start - segments[0][0]:.2f}",
         "-i", "joined.ts", "-t", f"{raw_end - raw_start:.2f}", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "15", "-c:a", "aac", "-b:a", "192k", "raw.mp4"], cwd=work)
    for _t, p in segments:
        try:
            os.remove(p)
        except OSError:
            pass
    for f in ("joined.ts", "list.txt"):
        try:
            os.remove(os.path.join(work, f))
        except OSError:
            pass
    clip_in = clip["start_at"] - raw_start
    clip_out = min(raw_end - raw_start, clip["end_at"] - raw_start)
    peak = (clip["spike_at"] - raw_start) if clip.get("spike_at") else None
    finish(clip_id, work, clip_out - clip_in, s, s["whisper_model"], clip_in=clip_in, clip_out=clip_out,
           peak=peak)


# kept for older imports
render = render_live


def _loop():
    while True:
        clip_id, segments = _q.get()
        try:
            render_live(clip_id, segments)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (str(e)[:500], clip_id))
        time.sleep(0.5)
