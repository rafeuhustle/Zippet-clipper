"""Who is talking: tells two voices apart so each speaker gets their own caption colour
(Speed in yellow, Kai in cyan). Pure numpy: a voice "fingerprint" per caption line (spectral shape +
pitch), then two-way clustering. It only switches colours when the two voices are clearly
different and both talk a fair amount; otherwise captions stay one colour.
"""
import subprocess

import numpy as np

SR = 16000


def _audio(path, t0, dur):
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t0):.3f}", "-t", f"{dur:.3f}", "-i", path,
                        "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, timeout=300)
    return np.frombuffer(p.stdout, np.float32)


def _mel_bank(n_fft=512, n_mels=24, fmin=80, fmax=7600):
    def hz2mel(f):
        return 2595 * np.log10(1 + f / 700.0)

    def mel2hz(m):
        return 700 * (10 ** (m / 2595.0) - 1)
    mels = np.linspace(hz2mel(fmin), hz2mel(fmax), n_mels + 2)
    bins = np.floor((n_fft + 1) * mel2hz(mels) / SR).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), np.float32)
    for m in range(1, n_mels + 1):
        a, b, c = bins[m - 1], bins[m], bins[m + 1]
        for k in range(a, b):
            fb[m - 1, k] = (k - a) / max(1, b - a)
        for k in range(b, c):
            fb[m - 1, k] = (c - k) / max(1, c - b)
    return fb


_FB = _mel_bank()


def _pitch(frame):
    frame = frame - frame.mean()
    if np.sqrt(np.mean(frame ** 2)) < 0.01:
        return None
    ac = np.correlate(frame, frame, "full")[len(frame) - 1:]
    lo, hi = SR // 400, SR // 70                      # 70-400 Hz voices
    if hi >= len(ac):
        return None
    k = lo + int(np.argmax(ac[lo:hi]))
    return SR / k if ac[k] > 0.3 * ac[0] else None


def fingerprint(x):
    if len(x) < SR * 0.4:
        return None
    n, hop = 512, 160
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::hop]
    if len(frames) < 10:
        return None
    win = np.hanning(n).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win, axis=1)) ** 2
    energy = spec.sum(axis=1)
    voiced = energy > np.percentile(energy, 40)          # ignore pauses and quiet bits
    if voiced.sum() < 8:
        return None
    mel = np.log(spec[voiced] @ _FB.T + 1e-8)
    mel -= mel.mean(axis=1, keepdims=True)              # loudness-independent spectral shape
    pitches = [p for p in (_pitch(f) for f in frames[voiced][::4]) if p]
    f0 = np.log(np.median(pitches)) if len(pitches) >= 3 else np.nan
    return np.concatenate([mel.mean(axis=0), mel.std(axis=0) * 0.5, [f0 * 4 if not np.isnan(f0) else np.nan]])


def _kmeans2(X, iters=20):
    d0 = np.linalg.norm(X - X.mean(axis=0), axis=1)
    a = X[int(np.argmax(d0))]
    b = X[int(np.argmax(np.linalg.norm(X - a, axis=1)))]
    C = np.stack([a, b])
    lab = np.zeros(len(X), int)
    for _ in range(iters):
        lab = np.argmin(((X[:, None, :] - C[None]) ** 2).sum(-1), axis=1)
        for k in (0, 1):
            if (lab == k).any():
                C[k] = X[lab == k].mean(axis=0)
    return lab, C


def assign(path, offset, lines, min_lines=4):
    """lines: [{'start','end',...}] in clip time; path/offset: where the clip's audio is.
    Returns a speaker index (0/1) per line, or None when there's only one clear voice."""
    if len(lines) < min_lines:
        return None
    t0 = lines[0]["start"]
    x = _audio(path, offset + t0, lines[-1]["end"] - t0 + 0.2)
    feats, keep = [], []
    for i, ln in enumerate(lines):
        a, b = int((ln["start"] - t0) * SR), int((ln["end"] - t0) * SR)
        f = fingerprint(x[max(0, a):max(a, b)])
        if f is not None:
            feats.append(f)
            keep.append(i)
    if len(feats) < min_lines:
        return None
    X = np.array(feats, np.float32)
    f0 = X[:, -1] / 4.0                                    # log pitch per line (nan if unvoiced)
    col_mean = np.nanmean(X, axis=0)
    X = np.where(np.isnan(X), col_mean, X)
    X = (X - X.mean(axis=0)) / (X.std(axis=0) + 1e-6)
    lab, C = _kmeans2(X)
    dur = np.array([lines[i]["end"] - lines[i]["start"] for i in keep])
    share = dur[lab == 1].sum() / max(1e-6, dur.sum())
    if not 0.2 <= share <= 0.8 or min((lab == 0).sum(), (lab == 1).sum()) < 2:
        return None
    within = np.mean([np.linalg.norm(X[lab == k] - C[k], axis=1).mean() for k in (0, 1)])
    between = np.linalg.norm(C[0] - C[1])
    ratio = between / max(within, 1e-6)
    p0, p1 = np.nanmedian(f0[lab == 0]), np.nanmedian(f0[lab == 1])
    pitch_gap = abs(p0 - p1) if not (np.isnan(p0) or np.isnan(p1)) else 0.0
    # different people = clearly different pitch (>~12%), or very different voices overall
    if not ((pitch_gap >= 0.12 and ratio >= 1.35) or ratio >= 2.6):
        return None                                       # voices too similar: probably one person
    out = [None] * len(lines)
    for i, k in zip(keep, lab):
        out[i] = int(k)
    first = next(k for k in out if k is not None)         # whoever talks first gets the main colour
    out = [None if k is None else int(k != first) for k in out]
    for i in range(len(out)):                             # unknown lines inherit the previous speaker
        if out[i] is None:
            out[i] = out[i - 1] if i and out[i - 1] is not None else 0
    return out
