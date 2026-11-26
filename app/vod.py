"""Long-video mode: find the most viral moments in a finished video and render them as clips.

Pipeline (inspired by OpenShorts / AI-YouTube-Shorts-Generator, but signal-first so a 6-hour
stream doesn't need a 6-hour transcript):
  1. metadata (title, length, YouTube "Most replayed" heatmap)
  2. audio-only download -> loudness per second
  3. chat replay (YouTube past streams) -> messages per second + hype words
  4. combine into one score per second, pick the strongest separate peaks
  5. quick transcript of each candidate -> local LLM picks exact start/end and rates it 1-10
  6. download only the chosen sections in full quality -> captions, hook, vertical render
Clips from long videos always wait for your approval.
"""
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback

import numpy as np
import requests

from . import chat as chatmod
from . import clipper, config, db, gameevents, llm, search
from .config import DATA_DIR

_q = queue.Queue()
_cancel = set()


class Cancelled(Exception):
    pass


# ---------------- helpers ----------------
def vod_site(url):
    u = url.lower()
    for k in ("kick", "youtube", "twitch"):
        if k in u or (k == "youtube" and "youtu.be" in u):
            return k
    return "other"


def ytdlp(site, warnings=False):
    cmd = ["yt-dlp", "--no-progress", "--no-playlist"] + ([] if warnings else ["--no-warnings"])
    if site == "kick":
        cmd += ["--impersonate", "chrome"]
    return cmd


def _run(cmd, cwd=None, timeout=4 * 3600):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        lines = [ln for ln in p.stderr.strip().splitlines() if ln.strip()]
        raise RuntimeError(" | ".join(lines[-3:])[-500:] or f"{cmd[0]} failed")
    return p


def _step(job_id, step, pct):
    if job_id in _cancel:
        raise Cancelled()
    db.ex("UPDATE jobs SET step=?, pct=? WHERE id=?", (step, round(pct, 1), job_id))


# ---------------- signals ----------------
def loudness_track(path):
    """Loudness (dB) for every second of the file, streamed so long videos don't fill memory."""
    p = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-vn", "-ac", "1",
                          "-ar", "8000", "-f", "s16le", "-"], stdout=subprocess.PIPE)
    out, buf = [], b""
    while True:
        chunk = p.stdout.read(8000 * 2 * 60)
        if not chunk:
            break
        buf += chunk
        n = len(buf) // 16000
        if n:
            a = np.frombuffer(buf[:n * 16000], dtype=np.int16).astype(np.float32).reshape(n, 8000)
            rms = np.sqrt(np.mean(a * a, axis=1)) + 1e-6
            out.extend((20 * np.log10(rms / 32768.0)).tolist())
            buf = buf[n * 16000:]
    p.wait()
    return np.array(out, dtype=np.float32)


def parse_chat_replay(path):
    """YouTube live_chat.json (one JSON object per line) -> [(seconds, text)]."""
    msgs = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            r = obj.get("replayChatItemAction") or {}
            try:
                off = int(r.get("videoOffsetTimeMsec", obj.get("videoOffsetTimeMsec", 0))) / 1000.0
            except (TypeError, ValueError):
                continue
            for t in chatmod.parse_chat_actions(r.get("actions")):
                msgs.append((off, t))
    return msgs


def heat_track(info, n):
    arr = np.zeros(n, dtype=np.float32)
    for h in info.get("heatmap") or []:
        a, b = int(h.get("start_time", 0)), int(h.get("end_time", 0)) + 1
        arr[max(0, a):min(n, b)] = float(h.get("value", 0))
    return arr


def _rolling(x, w):
    w = max(3, min(w, len(x)))
    k = np.ones(w) / w
    pad = w // 2
    xp = np.pad(x, (pad, w - 1 - pad), mode="edge")
    m = np.convolve(xp, k, mode="valid")
    m2 = np.convolve(xp * xp, k, mode="valid")
    return m, np.sqrt(np.maximum(m2 - m * m, 0))


def _forward_sum(x, w):
    c = np.concatenate([[0.0], np.cumsum(x)])
    idx = np.arange(len(x))
    return c[np.minimum(idx + w, len(x))] - c[idx]


def moment_scores(n, loud, msgs, heat, keywords):
    """One score per second. High = something is happening."""
    score = np.zeros(n, dtype=np.float32)
    if len(loud):
        L = np.full(n, float(np.median(loud)), dtype=np.float32)
        L[:min(n, len(loud))] = loud[:n]
        Ls, _ = _rolling(L, 4)
        m, sd = _rolling(Ls, 600)
        score += 0.7 * np.clip((Ls - m) / np.maximum(sd, 1.0), 0, None)
    if msgs:
        counts = np.zeros(n, dtype=np.float32)
        hype = np.zeros(n, dtype=np.float32)
        kw = [k.lower() for k in keywords if k]
        for t, text in msgs:
            i = int(t)
            if 0 <= i < n:
                counts[i] += 1
                low = (text or "").lower()
                words = set(re.findall(r"[a-z0-9']+", low))
                if any((k in words) if k.isalnum() and k.isascii() and " " not in k else (k in low) for k in kw):
                    hype[i] += 1
        c20 = _forward_sum(counts, 20)        # chat reacts in the ~20 s after a moment
        h20 = _forward_sum(hype, 20)
        m, sd = _rolling(c20, 600)
        score += (c20 - m) / np.maximum(sd, 1.0) + 2.0 * h20 / np.maximum(c20, 1.0)
    if heat is not None and heat.any():
        score += 3.0 * heat
    return score


def pick_peaks(score, n, min_gap=90, edge=20):
    chosen = []
    for i in np.argsort(-score):
        i = int(i)
        if i < edge or i > len(score) - 10:
            continue
        if all(abs(i - c) >= min_gap for c in chosen):
            chosen.append(i)
            if len(chosen) >= n:
                break
    return chosen


def twitch_viewer_clips(url, s):
    """Clips Twitch viewers made from this VOD: [(start_s, dur_s, views)]. Needs a free Twitch app
    (client id + secret in Settings). The moments viewers clipped are often wordless action that a
    transcript misses. Idea from OpenShorts (MIT)."""
    m = re.search(r"twitch\.tv/(?:[^/]+/)?videos?/(\d+)", url)
    t = s.get("twitch") or {}
    if not m or not t.get("client_id") or not t.get("client_secret"):
        return []
    from datetime import datetime, timedelta, timezone
    tok = requests.post("https://id.twitch.tv/oauth2/token", data={
        "client_id": t["client_id"], "client_secret": t["client_secret"], "grant_type": "client_credentials"},
        timeout=20).json().get("access_token")
    if not tok:
        return []
    h = {"Client-Id": t["client_id"], "Authorization": f"Bearer {tok}"}
    v = (requests.get("https://api.twitch.tv/helix/videos", params={"id": m.group(1)}, headers=h, timeout=20)
         .json().get("data") or [None])[0]
    if not v:
        return []
    created = datetime.strptime(v["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    params = {"broadcaster_id": v["user_id"], "first": 100,
              "started_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "ended_at": (created + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    out = []
    for _ in range(5):
        r = requests.get("https://api.twitch.tv/helix/clips", params=params, headers=h, timeout=20).json()
        for c in r.get("data") or []:
            if c.get("video_id") == m.group(1) and c.get("vod_offset") is not None:
                out.append((float(c["vod_offset"]), float(c.get("duration") or 20), int(c.get("view_count") or 0)))
        cur = (r.get("pagination") or {}).get("cursor")
        if not cur:
            break
        params["after"] = cur
    return out


def viewer_heat(clips, n):
    """0..1 per second, weighted by how many people watched each viewer clip."""
    arr = np.zeros(n, dtype=np.float32)
    for start, dur, views in clips:
        a, b = int(start), int(min(n, start + dur))
        if 0 <= a < n:
            arr[a:b] += np.log1p(views) + 1.0
    return arr / arr.max() if arr.max() > 0 else arr


# ---------------- LLM judgement ----------------
def reaction_end(score, p, n):
    """Second at which the reaction to the peak at `p` has died down (crowd cheer, chat flood, screaming).
    The payoff of a moment is usually AFTER the loudest second (someone walks up, celebrates, reacts),
    so a clip must run at least this long."""
    peak = float(score[p])
    lo = max(0, p - 300)
    base = float(np.median(score[lo:p])) if p - lo > 10 else 0.0
    level = base + 0.35 * max(0.0, peak - base)
    quiet = 0
    for t in range(p + 4, min(n, p + 90)):          # big reactions (a walk to the stage, a long rant) last
        quiet = quiet + 1 if score[t] < level else 0
        if quiet >= 4:
            return t - 3
    return min(n, p + 20)


def _snap(segs, start, end, lo, hi, window, must_start=None, must_end=None):
    """Move start/end to sentence edges, always keep the peak and its reaction, length lo..hi
    (up to hi+15 s when that is what it takes to keep the payoff)."""
    if segs:
        starts = [s for s, _e, _t in segs if s <= start + 1.5]
        if starts:
            start = max(starts)
        ends = [e for _s, e, _t in segs if e >= end - 1.5]
        if ends:
            end = min(ends)
    if must_start is not None:
        start = min(start, max(0.0, must_start))
    if must_end is not None:
        end = max(end, min(window, must_end))
        # finish the sentence that is running when the reaction ends
        for a, b, _t in segs:
            if a < end < b and b - end < 8:
                end = b
    for a, b, _t in segs:                       # never stop or start inside a spoken line
        if a < end < b and b - end < 8:
            end = b
        if a < start < b and start - a < 8:
            start = a
    # don't cut into the middle of continuous speech: if the line before/after runs straight into the
    # cut, include it (a few lines at most)
    for _ in range(3):
        prev = [(a, b) for a, b, _t in segs if b <= start + 0.05 and start - b < 0.35 and start - a < 12]
        if not prev:
            break
        start = min(a for a, _b in prev)
    for _ in range(3):
        nxt = [(a, b) for a, b, _t in segs if a >= end - 0.05 and a - end < 0.35 and b - end < 12]
        if not nxt:
            break
        end = max(b for _a, b in nxt)
    start = max(0.0, start - 0.3)
    end = min(window, end + 0.8)
    if end - start < lo:
        end = min(window, start + lo)
        start = max(0.0, end - lo)
    if end - start > hi:
        # trim the setup, never the payoff
        latest_start = must_start if must_start is not None else end - hi
        start = min(max(start, end - hi), max(start, latest_start))
        if end - start > hi + 15:
            start = end - (hi + 15)
    return round(start, 2), round(end, 2)


def judge(channel, title, segs, chat_texts, window, peak_rel, s, react_rel=None):
    lo, hi = s["vod_min_len"], s["vod_max_len"]
    react_rel = react_rel if react_rel is not None else peak_rel + 12
    d = {}
    hard = min(175, max(hi, int(s.get("max_clip_len", 150))))
    lines = "\n".join(f"[{a:.1f}-{b:.1f}] {t}" for a, b, t in segs)[:6000]
    prompt = (
        f"You are an expert short-form video editor. Below is a {window:.0f}-second section of the video "
        f"\"{title}\" by {channel}. Timestamps are seconds from the start of this section.\n"
        f"{lines or '(no clear speech)'}\n"
        f"Live chat during this section: {' | '.join(chat_texts[:40]) or '(none)'}\n"
        f"The crowd/chat/audio reaction peaks at {peak_rel:.0f}s and lasts until about {react_rel:.0f}s. "
        f"Something visual may happen there without words (celebrating, walking up, a crash). "
        f"The clip MUST include {max(0, peak_rel - 6):.0f}s to {react_rel:.0f}s.\n\n"
        f"Choose the single best self-contained clip for YouTube Shorts, Instagram Reels and TikTok. Aim for "
        f"{lo}-{hi} seconds, but the WHOLE moment matters more than the length: if the setup, the payoff and "
        f"the full reaction need it, go up to {hard} seconds. A viewer who never saw the stream must "
        "understand what is happening from the first second: start at the beginning of the setup (never "
        "mid-sentence, never after the thing starts), and end only when the payoff AND the reaction are "
        "completely over - never leave the moment hanging, never stop mid-sentence or mid-action. Do not "
        "pad with unrelated talk before or after.\n"
        "Rate how likely it is to go viral from 1 to 10: funny, shocking, emotional, impressive, wild "
        "reactions or controversial moments score high; ordinary talk or silence scores low.\n"
        'Return ONLY JSON: {"score": 1-10, "start": seconds, "end": seconds, "reason": "max 12 words", '
        '"title": "' + llm._title_rule(s).replace('"', "'") + '", "hook": "max 6 words for the top of the screen", '
        '"caption": "1-2 sentences", "hashtags": ["3-6 tags without #"], '
        '"vibe": "one of funny, hype, wholesome, rage, scary, clutch, fail, emotional, chaos, wtf", '
        '"scores": {"hook": 0-10, "emotion": 0-10, "retention": 0-10, "share": 0-10}, '
        '"skip": null or [start, end] of a boring middle part (waiting, off-topic talk) to cut out so the setup '
        'jumps straight to the payoff - never inside the must-include part}\n'
        "Only describe what actually happens in the transcript or chat."
    )
    try:
        r = llm.ollama_post(prompt, s, 0.4)
        r.raise_for_status()
        d = json.loads(r.json().get("response", "{}"))
        score = float(d.get("score", 5))
        start, end = float(d.get("start", peak_rel - 30)), float(d.get("end", peak_rel + 15))
        if not (0 <= start < end <= window + 1):
            raise ValueError("bad range")
        tags = d.get("hashtags") or []
        if isinstance(tags, str):
            tags = re.split(r"[\s,]+", tags)
        meta = {"title": llm._clean(d.get("title"), 90), "hook": llm._clean(d.get("hook"), 40),
                "caption": llm._clean(d.get("caption"), 400),
                "hashtags": [re.sub(r"[^\w]", "", t.lstrip("#")) for t in tags if t][:6]}
        vibe = re.sub(r"[^a-z]", "", str(d.get("vibe") or "").lower())
        if vibe in llm.VIBES:
            meta["vibe"] = vibe
        vp = llm.parse_scores(d.get("scores"))
        if vp:
            meta["viral_parts"] = vp
        reason = llm._clean(d.get("reason"), 120)
        if not meta["title"]:
            meta.update(llm.fallback(channel, " ".join(t for _a, _b, t in segs)))
    except Exception:  # noqa: BLE001
        score, start, end, reason = 5.0, peak_rel - 30, peak_rel + 15, "Loud / busy moment"
        meta = llm.fallback(channel, " ".join(t for _a, _b, t in segs))
    start, end = _snap(segs, start, end, lo, hard, window, must_start=peak_rel - 6, must_end=react_rel)
    try:                                   # optional story cut: drop a dull middle, keep setup + payoff
        sk = d.get("skip") if isinstance(d, dict) else None
        if sk and len(sk) == 2:
            k0, k1 = float(sk[0]), float(sk[1])
            if (start + 3 <= k0 < k1 <= end - 3 and 2.0 <= k1 - k0 <= 0.4 * (end - start)
                    and (k1 <= peak_rel - 6 or k0 >= react_rel)):
                meta["skip_rel"] = [k0, k1]
    except (NameError, TypeError, ValueError):
        pass
    return max(1.0, min(10.0, score)), start, end, reason, meta


# ---------------- job runner ----------------
def _find(work, prefix):
    files = [f for f in glob.glob(os.path.join(work, prefix + ".*")) if not f.endswith((".part", ".ytdl"))]
    return files[0] if files else None


def _download_section(url, site, work, a, b, idx):
    if url.startswith("file://"):
        return url[len("file://"):], 0.0          # uploaded file: cut straight from it
    out = os.path.join(work, f"sec{idx}.%(ext)s")
    try:
        h = int(config.get().get("source_max_height", 1440))
        _run(ytdlp(site) + ["-f", f"bv*[height<={h}][vcodec!*=av01]+ba/bv*[height<={h}]+ba/b[height<={h}]/b",
                            "--download-sections", f"*{a:.2f}-{b:.2f}", "--force-keyframes-at-cuts",
                            "--merge-output-format", "mp4", "-o", out, url], timeout=1800)
        f = _find(work, f"sec{idx}")
        if f:
            return f, a
    except RuntimeError:
        pass
    # fallback: grab the whole video once (1080p) and cut locally
    full = _find(work, "full")
    if not full:
        _run(ytdlp(site) + ["-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
                            "-o", os.path.join(work, "full.%(ext)s"), url])
        full = _find(work, "full")
    return full, 0.0


def run_job(job_id):
    job = db.q("SELECT * FROM jobs WHERE id=?", (job_id,), one=True)
    s = config.get()
    url, site = job["url"], job["site"]
    work = os.path.join(DATA_DIR, "vods", str(job_id))
    os.makedirs(work, exist_ok=True)
    db.ex("UPDATE jobs SET status='analyzing' WHERE id=?", (job_id,))

    _step(job_id, "Reading video info", 2)
    local = url.startswith("file://")
    if local:
        path = url[len("file://"):]
        if not os.path.exists(path):
            raise RuntimeError("The uploaded file is missing")
        from .reframe import probe
        duration = float(probe(path)[3] or 0)
        info = {"title": job.get("title") or os.path.basename(path), "duration": duration}
        title = info["title"]
        channel = job.get("channel") or "Uploaded video"
    else:
        info = json.loads(_run(ytdlp(site) + ["-J", "--skip-download", url], timeout=300).stdout)
        title = info.get("title") or "video"
        channel = info.get("channel") or info.get("uploader") or info.get("uploader_id") or "streamer"
        duration = float(info.get("duration") or 0)
    db.ex("UPDATE jobs SET title=?, channel=?, duration=? WHERE id=?", (title, channel, duration, job_id))
    try:                                  # a paid campaign for this streamer: its length rules apply
        from . import campaigns
        camp = campaigns.active_for(channel)
        if camp:
            s = {**s, **campaigns.overrides(camp)}
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    blocked = [b.strip().lower() for b in s["blocklist"] if b.strip()]
    if channel.lower() in blocked:
        raise RuntimeError(f"{channel} is on your block list")

    if local:
        audio = path                       # ffmpeg reads the audio straight from the uploaded file
    else:
        _step(job_id, "Downloading audio", 5)
        _run(ytdlp(site) + ["-f", "ba/wa/w", "-o", os.path.join(work, "audio.%(ext)s"), url])
        audio = _find(work, "audio")
    if not audio:
        raise RuntimeError("Audio download failed")

    _step(job_id, "Measuring loudness", 22)
    loud = loudness_track(audio)
    n = int(max(duration, len(loud)))
    if n < 30:
        raise RuntimeError("Video is too short")

    msgs = []
    if site == "youtube" and (info.get("was_live") or info.get("live_status") == "was_live"):
        _step(job_id, "Downloading chat replay", 30)
        try:
            _run(ytdlp(site) + ["--skip-download", "--write-subs", "--sub-langs", "live_chat",
                                "-o", os.path.join(work, "chat"), url], timeout=3600)
            cf = _find(work, "chat.live_chat")
            if cf:
                msgs = parse_chat_replay(cf)
        except RuntimeError:
            msgs = []

    _step(job_id, "Finding the biggest moments", 40)
    heat = heat_track(info, n)
    if site == "twitch":
        try:
            vc = twitch_viewer_clips(url, s)
            if vc:
                heat = np.maximum(heat, viewer_heat(vc, n))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    score = moment_scores(n, loud, msgs, heat, s["keywords"])
    game_labels = {}
    if s.get("game_events", True):
        # watch the gameplay itself: flashes, grey death screens, chaos, big text, taught event screens
        try:
            _step(job_id, "Watching the gameplay for big moments", 42)
            vpath = path if local else None
            if not vpath:
                _run(ytdlp(site) + ["-f", "bv*[height<=360][vcodec!*=av01]/bv*[height<=480]/wv*/w",
                                    "-o", os.path.join(work, "lowres.%(ext)s"), url], timeout=7200)
                vpath = _find(work, "lowres")
            if vpath:
                game, game_labels = gameevents.track(
                    vpath, n, on_progress=lambda t: _step(job_id, f"Watching the gameplay ({int(t // 60)} min)", 42))
                score = score + 1.2 * game
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    query = (job.get("query") or "").strip()
    if query:
        # "find the moment where...": what is said, what chat says, what is on screen
        _step(job_id, "Reading what is said", 45)
        lines = search.youtube_captions(_run, ytdlp(site), url, work) if site == "youtube" else []
        if not lines:
            lines = search.transcribe_long(
                audio, n, clipper._model,
                on_progress=lambda t: _step(job_id, f"Transcribing to search ({int(t // 60)} of {n // 60} min)", 46))
        _step(job_id, f"Looking for: {query[:60]}", 50)
        terms, cterms, sterms = search.expand(
            query, s, lambda prompt, ss: json.loads(llm.ollama_post(prompt, ss, 0.3).json()["response"]))
        rel = search.relevance(n, query, terms, cterms, sterms, lines, msgs, game_labels, loud)
        if rel.max() <= 0:
            raise RuntimeError(f'Couldn\'t find "{query}" in this video. Try describing it with other words.')
        score = rel + 0.1 * np.clip(score, 0, None)
    wanted = int(job["clips_wanted"] or s["vod_clips"])
    peaks = pick_peaks(score, min(120, max(12, int(wanted * 2.5))))
    if not peaks:
        raise RuntimeError("No moments found")
    max_sig = max(float(score[p]) for p in peaks) or 1.0

    cands = []
    for i, p in enumerate(peaks):
        _step(job_id, f"Judging moment {i + 1}/{len(peaks)}", 42 + 33 * i / len(peaks))
        react = reaction_end(score, p, n)
        a, b = max(0, p - 120), min(n, max(p + 60, react + 25))
        wav = os.path.join(work, f"cand{i}.wav")
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", str(a), "-t", str(b - a), "-i", audio,
              "-ac", "1", "-ar", "16000", wav], timeout=600)
        try:
            _w, segs, _text, _sp = clipper.transcribe(wav, s["scan_whisper_model"], s.get("caption_language") or None)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            segs = []          # still judge the moment from loudness and chat
        chat_texts = [t for tt, t in msgs if a <= tt <= b]
        seen = sorted({lab for sec, lab in game_labels.items() if p - 8 <= sec <= p + 8})
        jtitle = title + (f" [on screen around the moment: {', '.join(seen)}]" if seen else "")
        if query:
            jtitle += f" [the clipper is looking for: {query}; score low if this moment is not it]"
        llm_score, st, en, reason, meta = judge(channel, jtitle, segs, chat_texts, b - a, p - a, s, react - a)
        meta["events_abs"] = [[float(sec), lab] for sec, lab in sorted(game_labels.items()) if a <= sec <= b]
        final = 0.6 * llm_score / 10 + 0.4 * max(0.0, float(score[p])) / max_sig
        if meta.get("skip_rel"):
            meta["skip_abs"] = [a + meta["skip_rel"][0], a + meta["skip_rel"][1]]
        cands.append({"start": a + st, "end": a + en, "final": final, "llm": llm_score, "reason": reason,
                      "meta": meta, "chat": chat_texts[-40:], "peak": float(p)})
        try:
            os.remove(wav)
        except OSError:
            pass

    cands.sort(key=lambda c: -c["final"])
    picked = []
    for c in cands:
        if all(c["end"] <= o["start"] or c["start"] >= o["end"] for o in picked):
            picked.append(c)
        if len(picked) >= wanted:
            break
    picked.sort(key=lambda c: c["start"])

    db.ex("UPDATE jobs SET status='clipping' WHERE id=?", (job_id,))
    made = 0
    for i, c in enumerate(picked):
        _step(job_id, f"Making clip {i + 1}/{len(picked)}", 76 + 23 * i / len(picked))
        cid = db.ex(
            "INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, chat_sample, "
            "status, source, job_id, reason) VALUES (0,?,?,?,?,?,?,?,?, 'rendering', 'vod', ?, ?)",
            (channel, site, time.time(), c["start"], round(c["final"] * 10, 1), c["start"], c["end"],
             json.dumps(c["chat"], ensure_ascii=False), job_id, c["reason"]))
        try:
            # keep PAD extra seconds either side so the clip can be trimmed longer in the editor
            raw_a = max(0.0, c["start"] - clipper.PAD)
            raw_b = min(float(n), c["end"] + clipper.PAD)
            src, src_start = _download_section(url, site, work, raw_a, raw_b, i)
            cwork = os.path.join(DATA_DIR, "clips", str(cid))
            os.makedirs(cwork, exist_ok=True)
            dur = c["end"] - c["start"]
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{raw_a - src_start:.2f}",
                  "-i", src, "-t", f"{raw_b - raw_a:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                  "-c:a", "aac", "-b:a", "192k", os.path.join(cwork, "raw.mp4")], timeout=1800)
            if src != _find(work, "full") and not src.startswith(UPLOAD_DIR):
                os.remove(src)
            note = f"AI rating {c['llm']:.0f}/10: {c['reason']}" if c["reason"] else ""
            c["meta"]["peak"] = c["peak"] - raw_a        # the moment itself: never jump-cut around it
            c["meta"]["events"] = [[t - raw_a, lab] for t, lab in c["meta"].pop("events_abs", [])]
            if c["meta"].get("skip_abs"):
                c["meta"]["skips"] = [[c["meta"]["skip_abs"][0] - raw_a, c["meta"]["skip_abs"][1] - raw_a]]
            clipper.finish(cid, cwork, dur, s, s["vod_whisper_model"], meta=c["meta"],
                           force_review=True, review_note=note,
                           clip_in=c["start"] - raw_a, clip_out=c["end"] - raw_a)
            made += 1
        except Cancelled:
            db.ex("UPDATE clips SET status='failed', note='cancelled' WHERE id=?", (cid,))
            raise
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            db.ex("UPDATE clips SET status='failed', note=? WHERE id=?", (str(e)[:400], cid))
    db.ex("UPDATE jobs SET status='done', step=?, pct=100, finished_at=? WHERE id=?",
          (f"{made} clips ready for you to review", time.time(), job_id))


def _loop():
    while True:
        job_id = _q.get()
        try:
            run_job(job_id)
        except Cancelled:
            db.ex("UPDATE jobs SET status='cancelled', step='Cancelled', finished_at=? WHERE id=?",
                  (time.time(), job_id))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            db.ex("UPDATE jobs SET status='failed', error=?, finished_at=? WHERE id=?",
                  (str(e)[:500], time.time(), job_id))
        finally:
            _cancel.discard(job_id)
            shutil.rmtree(os.path.join(DATA_DIR, "vods", str(job_id)), ignore_errors=True)
            job = db.q("SELECT url FROM jobs WHERE id=?", (job_id,), one=True)
            if job and job["url"].startswith("file://" + UPLOAD_DIR):     # clips keep their own footage
                try:
                    os.remove(job["url"][len("file://"):])
                except OSError:
                    pass


UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")


def submit(url, clips_wanted, title=None, site=None, query=None):
    site = site or ("file" if url.startswith("file://") else vod_site(url))
    jid = db.ex("INSERT INTO jobs (url, site, title, clips_wanted, status, step, pct, created_at, query) "
                "VALUES (?,?,?,?, 'queued', 'Waiting to start', 0, ?, ?)",
                (url, site, title, clips_wanted, time.time(), (query or "").strip()[:200] or None))
    _q.put(jid)
    return jid


def cancel(job_id):
    _cancel.add(job_id)
    db.ex("UPDATE jobs SET step='Cancelling...' WHERE id=? AND status IN ('queued','analyzing','clipping')",
          (job_id,))


def start():
    db.ex("UPDATE jobs SET status='failed', error='App restarted - paste the link again' "
          "WHERE status IN ('queued','analyzing','clipping')")
    threading.Thread(target=_loop, daemon=True).start()
