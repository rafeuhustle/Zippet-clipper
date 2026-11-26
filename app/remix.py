"""The "remix" edit: what top clip channels (deagzzzshorts and co.) do by hand in Premiere/After Effects.

* tighten   - jump-cut dead air between sentences (never inside the reaction, never loud moments)
* zoom cuts - a punch-in on every jump cut so the cut feels deliberate, not glitchy
* sound     - whoosh on the opening, an impact under each big moment, soft swish on jump cuts,
              optional royalty-free music bed that ducks under the voice
* progress  - a thin progress bar (drawn in the caption file, no extra encode)

Sound effects are generated with ffmpeg (no licensed audio is shipped). Drop your own files in
data/sfx/ (whoosh.*, boom.*, swish.*) or royalty-free music in data/music/ to replace them.
"""
import glob
import hashlib
import json
import os
import subprocess

import numpy as np

from .config import DATA_DIR

SFX_DIR = os.path.join(DATA_DIR, "sfx")
MUSIC_DIR = os.path.join(DATA_DIR, "music")
os.makedirs(SFX_DIR, exist_ok=True)
os.makedirs(MUSIC_DIR, exist_ok=True)
AUDIO_EXT = (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac")


def _run(cmd, cwd=None, timeout=900):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "")[-600:])
    return p


# ---------------------------------------------------------------- dead-air tightening

def _db_track(path, t0, dur, step=0.05):
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t0):.3f}", "-t", f"{dur:.3f}", "-i", path,
                        "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True, timeout=300)
    a = np.frombuffer(p.stdout, np.int16).astype(np.float32)
    n = int(8000 * step)
    k = len(a) // n
    if k < 4:
        return np.zeros(0)
    rms = np.sqrt(np.mean(a[:k * n].reshape(k, n) ** 2, axis=1)) + 1e-6
    return 20 * np.log10(rms / 32768.0)


def keep_ranges(raw, cin, cout, words, protect=(), min_gap=0.6, pad=0.12, max_cut=0.35, lead_keep=0.3,
                gaps=True, fillers=False, exclude=()):
    """Ranges of raw.mp4 (absolute seconds) to keep.
    gaps:    remove quiet gaps with no words (dead air)
    fillers: remove "um"/"uh" words
    exclude: (start, end) ranges always removed (e.g. a boring middle the editor chose to skip)
    protect: absolute times (+-1.5 s kept) or (start, end) zones that are never cut (the peak / reaction)."""
    from .extras import is_filler
    dur = cout - cin
    zones = [(p - 1.5, p + 1.5) if isinstance(p, (int, float)) else tuple(p) for p in protect]
    inside = sorted((w for w in words if cin <= w[0] < cout), key=lambda w: w[0])
    forced = [(max(cin, a), min(cout, b)) for a, b in exclude if b > cin and a < cout and b - a > 0.05]
    optional = []
    if (gaps or fillers) and len(inside) >= 3 and dur >= 6:
        db = _db_track(raw, cin, dur)
        step = dur / len(db) if len(db) else 1.0

        def seg_db(a, b):
            i, j = int((a - cin) / step), max(int((a - cin) / step) + 1, int((b - cin) / step))
            part = db[max(0, i):min(len(db), j)]
            return float(np.percentile(part, 85)) if len(part) else 0.0

        if gaps and len(db):
            speech_db = float(np.median([seg_db(s, max(e, s + 0.1)) for s, e, _ in inside]))
            quiet_limit = speech_db - 9.0
            first = inside[0][0]
            if first - cin > lead_keep + 0.4 and seg_db(cin, first - lead_keep) < quiet_limit:
                optional.append((cin, first - lead_keep))
            for (_s0, e0, _), (s1, _e1, _) in zip(inside, inside[1:]):
                a, b = e0 + pad, s1 - pad
                if b - a < min_gap - 2 * pad:
                    continue
                if any(a < pb and b > pa for pa, pb in zones):
                    continue
                if seg_db(a, b) < quiet_limit:
                    optional.append((a, b))
        if fillers:
            for k, w in enumerate(inside):
                if not is_filler(w[2]):
                    continue
                a = max(inside[k - 1][1] if k else cin, w[0] - 0.04)
                b = min(inside[k + 1][0] if k + 1 < len(inside) else cout, w[1] + 0.04)
                if b - a > 0.08 and not any(a < pb and b > pa for pa, pb in zones):
                    optional.append((a, b))
    # never cut more than max_cut of the clip: keep the longest optional cuts first
    optional.sort(key=lambda r: r[1] - r[0], reverse=True)
    budget, chosen = max_cut * dur - sum(b - a for a, b in forced), list(forced)
    for r in optional:
        if r[1] - r[0] <= budget:
            chosen.append(r)
            budget -= r[1] - r[0]
    if not chosen:
        return [(cin, cout)]
    chosen.sort()
    merged = [list(chosen[0])]
    for a, b in chosen[1:]:
        if a <= merged[-1][1] + 0.02:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    keep, t = [], cin
    for a, b in merged:
        if a - t > 0.05:
            keep.append((t, a))
        t = max(t, b)
    if cout - t > 0.05:
        keep.append((t, cout))
    return keep or [(cin, cout)]


def remap(t, keep):
    """Absolute raw time -> time in the tightened clip (None if it was cut)."""
    off = 0.0
    for a, b in keep:
        if a <= t < b:
            return off + (t - a)
        off += b - a
    return None


def remap_near(t, keep):
    """Like remap, but a time inside a removed part maps to where the next kept part starts."""
    off = 0.0
    for a, b in keep:
        if t < a:
            return off
        if t < b:
            return off + (t - a)
        off += b - a
    return off


def cut_points(keep):
    """Times in the tightened clip where a jump cut happens."""
    out, off = [], 0.0
    for a, b in keep[:-1]:
        off += b - a
        out.append(off)
    return out


def build_tight(raw, keep, work):
    """Cut the keep ranges out of raw.mp4 into one file (tiny audio fades hide clicks). Cached."""
    key = hashlib.md5(json.dumps([[round(a, 3), round(b, 3)] for a, b in keep]).encode()).hexdigest()[:10]
    name = f"tight_{key}.mp4"
    out = os.path.join(work, name)
    if os.path.exists(out):
        return out
    for old in glob.glob(os.path.join(work, "tight_*.mp4")):
        os.remove(old)
    parts, labels = [], ""
    for i, (a, b) in enumerate(keep):
        d = b - a
        fo = max(0.0, d - 0.02)
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,"
                     f"afade=t=in:d=0.015,afade=t=out:st={fo:.3f}:d=0.02[a{i}]")
        labels += f"[v{i}][a{i}]"
    graph = ";".join(parts) + f";{labels}concat=n={len(keep)}:v=1:a=1[v][a]"
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", raw, "-filter_complex", graph,
          "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", name], cwd=work, timeout=1800)
    return out


# ---------------------------------------------------------------- sound design

_GEN = {
    # airy swoosh: band-limited pink noise that swells and dies
    "whoosh": "anoisesrc=color=pink:duration=0.55:amplitude=0.9,highpass=f=500,lowpass=f=7000,"
              "afade=t=in:d=0.32:curve=exp,afade=t=out:st=0.32:d=0.23",
    # cinematic impact: pitch-dropping sub kick with a short tail
    "boom": "aevalsrc='0.95*sin(2*PI*(42+110*exp(-14*t))*t)*exp(-4.5*t)':d=0.9:s=44100,"
            "lowpass=f=900",
    # soft swish for jump cuts
    "swish": "anoisesrc=color=white:duration=0.22:amplitude=0.5,highpass=f=1800,lowpass=f=9000,"
             "afade=t=in:d=0.08,afade=t=out:st=0.08:d=0.14",
}


def sfx(name):
    """Your own data/sfx/<name>.* if present, otherwise a generated one."""
    for ext in AUDIO_EXT:
        p = os.path.join(SFX_DIR, name + ext)
        if os.path.exists(p):
            return p
    p = os.path.join(SFX_DIR, f"_gen_{name}.wav")
    if not os.path.exists(p):
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", _GEN[name],
              "-ac", "2", "-ar", "44100", p])
    return p


def music_track(seed):
    files = sorted(f for f in glob.glob(os.path.join(MUSIC_DIR, "*")) if f.lower().endswith(AUDIO_EXT))
    if not files:
        return None
    return files[int(hashlib.md5(seed.encode()).hexdigest(), 16) % len(files)]


def sound_design(video, out, duration, impacts=(), cuts=(), music=None, s=None, speech=()):
    """Light SFX (and an optional music bed, off by default) under the clip's own audio, which is never
    lowered. Effects are skipped wherever someone is talking. Video is copied untouched."""
    s = s or {}
    has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                "-of", "csv=p=0", video], capture_output=True, text=True).stdout.strip()
    if not has_audio:
        return False
    talk = [(a - 0.08, b + 0.08) for a, b in speech]

    def clear(t, ln):
        return not any(t < b and t + ln > a for a, b in talk)

    events = []
    if s.get("sfx_open", True) and clear(0.0, 0.35):
        events.append(("whoosh", 0.0, 0.22))
    for t in list(impacts)[:6]:
        if 0.4 < t < duration - 0.3 and clear(t - 0.05, 0.3) and sum(e[0] == "boom" for e in events) < 2:
            events.append(("boom", max(0.0, t - 0.05), 0.28))
    for t in list(cuts)[:8]:
        if 0.6 < t < duration - 0.3 and clear(t - 0.06, 0.18) and sum(e[0] == "swish" for e in events) < 4:
            events.append(("swish", max(0.0, t - 0.06), 0.09))
    if not events and not music:
        return False
    inputs = ["-i", video]
    graph = ["[0:a]aresample=44100,asplit=2[voice][key]"]
    mix = ["[voice]"]
    idx = 1
    for name, t, vol in events:
        inputs += ["-i", sfx(name)]
        ms = int(t * 1000)
        graph.append(f"[{idx}:a]aresample=44100,volume={vol},adelay={ms}|{ms}[e{idx}]")
        mix.append(f"[e{idx}]")
        idx += 1
    if music:
        inputs += ["-stream_loop", "-1", "-i", music]
        vol = float(s.get("music_volume", 0.14))
        graph.append(f"[{idx}:a]aresample=44100,atrim=0:{duration:.3f},volume={vol},"
                     f"afade=t=in:d=0.6,afade=t=out:st={max(0, duration - 1.2):.3f}:d=1.2[mus]")
        graph.append("[mus][key]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=350[duck]")
        mix.append("[duck]")
    else:
        graph.append("[key]anullsink")
    graph.append("".join(mix) + f"amix=inputs={len(mix)}:normalize=0:duration=first,"
                 "alimiter=limit=0.95[aout]")
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", ";".join(graph),
          "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
          "-t", f"{duration:.3f}", "-movflags", "+faststart", out])
    return True
