"""Settings stored in data/settings.json, merged over defaults."""
import copy
import json
import os
import threading

DATA_DIR = os.environ.get("DATA_DIR", os.path.abspath("data"))
os.makedirs(DATA_DIR, exist_ok=True)
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

PLATFORMS = ["youtube", "instagram", "facebook", "tiktok", "x"]

DEFAULTS = {
    "paused": False,
    "auto_publish": True,           # ready clips go out without approval
    "music_hold": True,             # clips with little speech wait for approval
    # --- spike detection ---
    "threshold": 3.0,               # score needed to trigger a clip
    "min_msgs": 8,                  # min chat messages in the 10 s window
    "cooldown": 120,                # seconds between clips from one stream
    "clip_before": 40,              # seconds before the chat spike
    "clip_after": 15,               # seconds after the chat spike
    "keywords": ["lmao", "lmfao", "lol", "omg", "wtf", "no way", "clip", "clip it",
                 "w", "kekw", "bro", "insane", "\U0001F480", "\U0001F602", "\U0001F923"],
    "raw_keep_minutes": 20,         # raw footage kept for clipping, then deleted
    # --- rendering ---
    "subtitles": True,
    "whisper_model": "small",       # captions for live clips (speed matters)
    "vod_whisper_model": "large-v3-turbo",  # captions for long-video clips (accuracy matters)
    "caption_engine": "parakeet",   # parakeet (English, most accurate) with Whisper for other languages
    "scan_whisper_model": "base",   # quick transcript used to judge candidate moments
    "caption_language": "",         # blank = auto-detect, or e.g. "en", "ms"
    "caption_color": "yellow",      # highlight colour of the spoken word
    "caption_style": "bold",        # bold, hormozi, pill, oneword, clean, classic
    "hook_position": "top",         # top or middle
    "punch_in": True,               # small zoom push on the biggest moments
    "caption_upper": True,
    # --- remix edit (what the big clip channels do by hand) ---
    "tighten": True,                # jump-cut dead air between sentences
    "tighten_gap": 0.6,             # silences longer than this (seconds) are cut
    "sfx": True,                    # whoosh / impact / swish sound effects
    "music": False,                 # never add music: the stream's own audio is kept as it is
    "complete_moments": True,       # AI picks the real start/end of each moment (setup -> full reaction)
    "max_clip_len": 150,            # a clip may run this long when the whole moment needs it
    "output_fps": "auto",           # auto = 60 fps when the source is 60 fps (smooth gameplay), else 30
    "render_res": 1080,             # finished clip height basis: 1080 = 1080x1920, 1440 = 1440x2560 (sharper on YouTube)
    "source_max_height": 1440,      # download long videos up to this quality (1080 / 1440 / 2160)
    "music_volume": 0.14,
    "progress_bar": True,
    "title_style": "remix",         # remix = short emotional title + 2 emojis; plain = descriptive
    "title_examples": [],           # filled by Study: real titles from channels you want to beat
    "study_profile": {},
    # --- OpusClip-style extras ---
    "ollama_timeout": 600,          # seconds per AI request (big models on CPU are slow)
    "ollama_ctx": 8192,             # context window: room for long transcripts
    "game_events": True,            # watch the gameplay: flashes, grey death screens, chaos, big text, taught screens
    "game_threshold": 3.5,          # live: a game event this strong makes a clip even if chat is quiet
    "censor_captions": False,       # f*** in captions/titles; the audio is never changed
    "speaker_colors": True,         # two voices -> two caption colours
    "style_presets": {},
    "youtube_accounts": {},         # extra YouTube channels: name -> {"streamers": [...], "title": ...}
    "montage_auto": {"enabled": False, "weekday": 6, "hour": 20, "count": 5, "format": "9:16",
                     "per_streamer": True},
    "channel_name": "Zippet",            # name -> {"values": {...}, "channels": [...]}
    "spoken_hook": False,           # a generic narrator voice reads the hook at the start (VoiceStudio)
    "memes": True,                  # up to 2 meme captions (+emoji, impact) on the biggest moments
    "remove_fillers": True,         # cut "um" / "uh" from video and captions
    "clean_voice": False,           # noise reduction + compression on the voice
    "emoji": True,                  # colour emoji pops above captions on matching words
    "broll": False,                 # stock cutaways from Pexels (needs a free key in Connections)
    "brand_logo": True,             # your logo (Settings > Brand) in the corner, if you uploaded one
    "vocabulary": "",               # one per line: "wrong => Right" or a name to always spell right
    "caption_translate_en": False,  # non-English speech gets English captions
    "layout": "auto",               # auto = smart reframing, fit = full picture + blur, fill = centre crop
    "vod_clips": 8,                 # clips to make from each long video
    "vod_min_len": 20,
    "vod_max_len": 60,
    "ollama_url": "http://host.docker.internal:11434",
    "ollama_model": "qwen2.5-coder:7b",
    "hashtags": "#GTA6 #gaming #shorts",
    "credit_streamer": True,
    # --- posting ---
    "ramp": {"enabled": True, "start": 5, "step": 5, "max": 30},  # clips/day per platform
    "gap_minutes": 20,              # min minutes between posts on one platform
    "max_clip_age_hours": 12,       # don't post clips older than this
    "blocklist": [],                # channel names never clipped
    "platforms": {
        "youtube":   {"enabled": True, "mode": "export"},
        "instagram": {"enabled": True, "mode": "api"},
        "facebook":  {"enabled": True, "mode": "api"},
        "tiktok":    {"enabled": True, "mode": "export"},
        "x":         {"enabled": False, "mode": "export"},
    },
    # --- credentials ---
    "meta": {"graph_version": "v24.0", "app_id": "", "app_secret": "",
             "page_id": "", "page_name": "", "page_token": "", "ig_user_id": "", "ig_username": ""},
    "youtube": {"privacy": "public", "category_id": "20", "connected": False},
    "tiktok": {"client_key": "", "client_secret": "", "access_token": "", "refresh_token": "",
               "expires_at": 0, "privacy_level": "SELF_ONLY"},
    "kick": {"pusher_key": "32cbd69e4b950bf97679", "pusher_cluster": "us2"},
    "twitch": {"client_id": "", "client_secret": ""},
    "pexels": {"key": ""},
    "x": {"api_key": "", "api_secret": "", "access_token": "", "access_secret": ""},
    "discord": {"webhook": "", "send_video": True, "on_ready": True, "on_posted": True, "quick_preview": True},
    "voicestudio": {"url": "http://voicestudio:3900", "key": "zippet-local-voicestudio", "model": "omnivoice",
                    "voice": "default", "instruct": "", "duck": 0.15},
}

SECRET_KEYS = {"app_secret", "page_token", "client_secret", "access_token", "refresh_token", "key",
               "api_key", "api_secret", "access_secret", "webhook"}
MASK = "••••"

_lock = threading.RLock()
_settings = None


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _load():
    global _settings
    if _settings is None:
        data = {}
        if os.path.exists(SETTINGS_PATH):
            try:
                with open(SETTINGS_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        if data.get("layout") in ("blur", "crop", None) and not data.get("_migrated_layout"):
            data["layout"] = "auto"           # one-time: switch existing installs to smart reframing
            data["_migrated_layout"] = True
        if not data.get("_migrated_nomusic"):      # one-time: original audio only, no music bed
            data["music"] = False
            data["_migrated_nomusic"] = True
        if not data.get("_migrated_parakeet"):     # one-time: make Parakeet the engine for existing installs
            data["caption_engine"] = "parakeet"
            data["_migrated_parakeet"] = True
        _settings = _merge(DEFAULTS, data)
    return _settings


def get():
    with _lock:
        return copy.deepcopy(_load())


def _strip_masked(patch):
    """Drop masked secret values coming back from the UI so they don't overwrite real ones."""
    out = {}
    for k, v in patch.items():
        if isinstance(v, dict):
            out[k] = _strip_masked(v)
        elif k in SECRET_KEYS and isinstance(v, str) and v.startswith(MASK):
            continue
        else:
            out[k] = v
    return out


def update(patch):
    global _settings
    with _lock:
        _settings = _merge(_load(), _strip_masked(patch))
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_settings, f, indent=2, ensure_ascii=False)
        os.replace(tmp, SETTINGS_PATH)
        return copy.deepcopy(_settings)


def set_key(key, value):
    """Replace one top-level setting outright (no merging), e.g. to delete a preset."""
    global _settings
    with _lock:
        data = _load()
        data[key] = value
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, SETTINGS_PATH)
        _settings = data
        return copy.deepcopy(data)


def public():
    """Settings for the UI with secrets masked."""
    def mask(d):
        out = {}
        for k, v in d.items():
            if isinstance(v, dict):
                out[k] = mask(v)
            elif k in SECRET_KEYS and v:
                out[k] = MASK + str(v)[-4:]
            else:
                out[k] = v
        return out
    return mask(get())
