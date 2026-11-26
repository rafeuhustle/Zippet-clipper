"""Titles, hooks and captions from the local Ollama model, with a plain fallback."""
import json
import re

import requests


def _clean(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip().strip('"')
    return s[:n]


def _title_rule(settings):
    """Remix titles = how the biggest clip channels title Shorts: 3-8 words, an emotion or a tease,
    one or two matching emojis at the end ("The ENDING is crazy 💀🔥"). Examples come from Study."""
    if settings.get("title_style", "remix") != "remix":
        return "max 70 characters, punchy, curiosity-driven, no hashtags"
    ex = [e for e in (settings.get("title_examples") or []) if isinstance(e, str)][:8]
    ex_txt = (" Match the style of these real top-performing titles (do not copy them): "
              + " | ".join(ex)) if ex else ""
    return ("3 to 8 words, max 50 characters, emotional or teasing (what the viewer will FEEL or "
            "a reason to watch to the end), write like a fan not a news reporter, may name the streamer, "
            "end with 1-2 matching emojis such as 💀🔥 😭😭 💖 😳, "
            "CAPITALISE at most one word for emphasis, no hashtags, no clickbait lies" + ex_txt)


def ollama_post(prompt, settings, temperature=0.4, timeout=None):
    """One Ollama /api/generate call tuned for big models (Qwen3 30B etc.):
    no hidden "thinking" (it wastes minutes and can break the JSON), a context big enough for
    long transcripts, and the model kept in memory between clips. Returns the requests response."""
    timeout = timeout or int(settings.get("ollama_timeout", 600))
    body = {"model": settings["ollama_model"], "prompt": prompt, "format": "json", "stream": False,
            "think": False, "keep_alive": "30m",
            "options": {"temperature": temperature, "num_ctx": int(settings.get("ollama_ctx", 8192))}}
    url = settings["ollama_url"].rstrip("/") + "/api/generate"
    r = requests.post(url, json=body, timeout=timeout)
    if r.status_code == 400 and "think" in r.text.lower():     # older Ollama / model without a think switch
        body.pop("think")
        r = requests.post(url, json=body, timeout=timeout)
    r.raise_for_status()
    return r


VIBES = ["funny", "hype", "wholesome", "rage", "scary", "clutch", "fail", "emotional", "chaos", "wtf"]


def parse_scores(sc):
    """{'hook','emotion','retention','share'} 0-10 from the model, or None."""
    if not isinstance(sc, dict):
        return None
    out = {}
    for k in ("hook", "emotion", "retention", "share"):
        try:
            out[k] = max(0.0, min(10.0, float(sc.get(k))))
        except (TypeError, ValueError):
            return None
    return out


def viral_score(parts, moment_score=0.0):
    """0-99: mostly the AI's read of the clip (hook, emotion, retention, shareability), plus how big the
    moment was on stream (chat/audio/game signals)."""
    sig = min(99.0, max(0.0, float(moment_score or 0) * 10))
    if not parts:
        return int(round(sig * 0.9))
    ai = (parts["hook"] * 0.3 + parts["emotion"] * 0.25 + parts["retention"] * 0.25 + parts["share"] * 0.2) * 9.9
    return int(round(min(99.0, 0.75 * ai + 0.25 * sig)))


def fallback(channel, transcript):
    title = f"{channel} couldn't believe this \U0001F633\U0001F633"
    return {"title": _clean(title, 90), "hook": "WAIT FOR IT...",
            "caption": f"Insane moment from {channel}'s stream.", "hashtags": []}


def make_meta(channel, transcript, chat_sample, settings):
    prompt = (
        f"You write metadata for viral short clips (YouTube Shorts, Reels, TikTok) cut from a "
        f"livestream by the streamer \"{channel}\".\n"
        f"What was said in the clip: {transcript[:1500] or '(no clear speech)'}\n"
        f"Live chat reactions at that moment: {' | '.join(chat_sample[:40]) or '(none)'}\n\n"
        "Return ONLY a JSON object with keys:\n"
        f"  title: {_title_rule(settings)}\n"
        "  hook: max 6 words shown on screen at the top of the video\n"
        "  caption: 1-2 short sentences\n"
        "  hashtags: list of 3-6 relevant tags without the # symbol\n"
        "  vibe: ONE word for the clip's mood: funny, hype, wholesome, rage, scary, clutch, fail, emotional, "
        "chaos or wtf\n"
        "  scores: honest 0-10 ratings {\"hook\": grabs attention in the first 2 s, \"emotion\": how strong the "
        "feeling is, \"retention\": would people watch to the end, \"share\": would people send it to a friend}\n"
        "Do not invent events that are not supported by the transcript or chat."
    )
    try:
        from . import insights
        best = insights.best_tags()
        if best:
            prompt += ("\nHashtags that have done best on this channel (use the ones that fit): "
                       + " ".join("#" + t for t in best[:8]))
    except Exception:  # noqa: BLE001
        pass
    try:
        r = ollama_post(prompt, settings, 0.8)
        r.raise_for_status()
        data = json.loads(r.json().get("response", "{}"))
        tags = data.get("hashtags") or []
        if isinstance(tags, str):
            tags = re.split(r"[\s,]+", tags)
        meta = {"title": _clean(data.get("title"), 90), "hook": _clean(data.get("hook"), 40),
                "caption": _clean(data.get("caption"), 400),
                "hashtags": [re.sub(r"[^\w]", "", t.lstrip("#")) for t in tags if t][:6]}
        vibe = re.sub(r"[^a-z]", "", str(data.get("vibe") or "").lower())
        if vibe in VIBES:
            meta["vibe"] = vibe
        parts = parse_scores(data.get("scores"))
        if parts:
            meta["viral_parts"] = parts
        if not meta["title"]:
            raise ValueError("empty title")
        return meta
    except Exception:  # noqa: BLE001
        return fallback(channel, transcript)


def caption_parts(clip, settings):
    """(extra description lines, hashtag list) exactly as Zippet posts them: the clip's description is
    followed by the campaign's required text (if any) and the streamer credit; hashtags = your default
    tags + the clip's own, without duplicates."""
    tags = [t for t in (clip.get("hashtags") or "").split() if t]
    extra = [t for t in settings["hashtags"].split() if t]
    if clip.get("aspect") == "16:9":
        extra = [t for t in extra if t.lower() != "#shorts"]
    all_tags = []
    for t in extra + ["#" + t.lstrip("#") for t in tags]:
        if t.lower() not in [a.lower() for a in all_tags]:
            all_tags.append(t)
    lines = []
    if clip.get("campaign_id"):
        try:
            from . import campaigns
            ct = campaigns.tags_for(clip)
            if ct:
                lines.append(ct)              # the campaign's required hashtags / @mentions / text
        except Exception:  # noqa: BLE001
            pass
    if settings.get("credit_streamer", True) and clip.get("channel"):
        lines.append(f"\U0001F3A5 Credit: {clip.get('channel')}")
    return lines, all_tags


def build_caption(clip, settings, platform):
    lines, all_tags = caption_parts(clip, settings)
    parts = [clip.get("caption") or clip.get("title") or ""] + lines + [" ".join(all_tags)]
    text = "\n\n".join(p for p in parts if p)
    if platform == "tiktok":
        text = (clip.get("title") or "") + "\n" + text
    return text[:2100]


def title_options(channel, transcript, current, settings, n=6):
    """Several different title ideas for one clip (curiosity, quote, reaction, stakes...)."""
    prompt = (
        f"Write {n} different titles for a short vertical clip from {channel}'s stream.\n"
        f"What is said in the clip: {transcript[:1500] or '(no clear speech)'}\n"
        f"Current title: {current or '(none)'}\n"
        f"Each title: {_title_rule(settings)}. Use different angles: curiosity, a direct quote, "
        "the reaction, what's at stake, a question. Only describe what really happens.\n"
        'Return ONLY JSON: {"titles": ["...", "..."]}'
    )
    try:
        r = ollama_post(prompt, settings, 0.9)
        r.raise_for_status()
        titles = json.loads(r.json().get("response", "{}")).get("titles") or []
        out = [_clean(t, 90) for t in titles if isinstance(t, str) and t.strip()]
        return out[:n] or [current]
    except Exception:  # noqa: BLE001
        return [t for t in [current, fallback(channel, transcript)["title"]] if t]
