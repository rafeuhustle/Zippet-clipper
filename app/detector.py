"""Spike scoring. Pure functions so they can be tested without a live stream."""
import math
import re

WINDOW = 10          # seconds of chat counted for "now"
BASELINE = 300       # seconds of history used as the normal level
MIN_BASELINE_SAMPLES = 30


def _mean_std(vals):
    n = len(vals)
    if n == 0:
        return 0.0, 1.0
    m = sum(vals) / n
    var = sum((v - m) ** 2 for v in vals) / n
    return m, math.sqrt(var)


def keyword_fraction(texts, keywords):
    if not texts:
        return 0.0
    kws = [k.lower() for k in keywords if k]
    hit = 0
    for t in texts:
        low = (t or "").lower()
        words = set(re.findall(r"[a-z0-9']+", low))
        for k in kws:
            if (" " in k or not k.isascii() or not k.isalnum()) and k in low:
                hit += 1
                break
            if k in words:
                hit += 1
                break
    return hit / len(texts)


def score(now, chat, rate_history, audio, keywords):
    """
    chat: list of (ts, text) received recently
    rate_history: list of (ts, count_in_window) samples (older samples form the baseline)
    audio: dict {second: loudness_db}
    Returns dict with count, z_chat, kw, z_audio, score, baseline_ready.
    """
    window = [t for ts, t in chat if now - WINDOW <= ts <= now]
    count = len(window)
    base = [c for ts, c in rate_history if now - BASELINE <= ts <= now - 2 * WINDOW]
    ready = len(base) >= MIN_BASELINE_SAMPLES
    m, sd = _mean_std(base)
    z_chat = (count - m) / max(sd, 1.0) if ready else 0.0
    kw = keyword_fraction(window, keywords)

    z_audio = 0.0
    if audio:
        secs = sorted(audio)
        recent = [audio[s] for s in secs[-WINDOW:]]
        older = [audio[s] for s in secs if s >= secs[-1] - BASELINE and s < secs[-1] - WINDOW]
        if len(older) >= 60 and recent:
            am, asd = _mean_std(older)
            z_audio = (sum(recent) / len(recent) - am) / max(asd, 1.0)

    total = z_chat + 2.0 * kw + 0.5 * max(0.0, z_audio)
    return {"count": count, "z_chat": round(z_chat, 2), "kw": round(kw, 2),
            "z_audio": round(z_audio, 2), "score": round(total, 2), "baseline_ready": ready,
            "window_texts": window}


def should_trigger(res, settings, last_trigger, now, chat_alive):
    if now - last_trigger < settings["cooldown"]:
        return False
    if chat_alive:
        return (res["baseline_ready"] and res["count"] >= settings["min_msgs"]
                and res["score"] >= settings["threshold"])
    # no chat available: fall back to loud audio moments only
    return res["z_audio"] >= settings["threshold"] + 1.0
