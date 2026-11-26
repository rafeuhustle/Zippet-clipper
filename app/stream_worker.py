"""One StreamWorker per live link: records, listens to chat, detects spikes, queues clips."""
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque

import numpy as np

from . import chat as chatmod
from . import config, db, detector, gameevents
from .config import DATA_DIR

SEGMENT_SECONDS = 10
PAD = 10            # extra seconds kept either side of a clip (for trimming in the editor)
LEAD = 45           # extra lead-in recorded before each clip so the AI can start at the real setup
MAX_AFTER = 120     # a live moment may keep going up to this long after the chat spike


def detect_site(url):
    u = url.lower()
    if "kick.com/" in u:
        return "kick"
    if "youtube.com/" in u or "youtu.be/" in u:
        return "youtube"
    if "twitch.tv/" in u and "/videos/" not in u and "/clip/" not in u:
        return "twitch"
    return None


def _ytdlp_base(site, warnings=False):
    cmd = ["yt-dlp", "--no-progress"] + ([] if warnings else ["--no-warnings"])
    if site == "kick":
        cmd += ["--impersonate", "chrome"]
    return cmd


def resolve_channel(url, site):
    """Return (channel_name, live_status, video_id) using yt-dlp metadata."""
    try:
        out = subprocess.run(_ytdlp_base(site) + ["-J", "--skip-download", "--ignore-no-formats-error", url],
                             capture_output=True, text=True, timeout=120)
        if out.returncode != 0 or not out.stdout.strip():
            return None, "error: " + (out.stderr.strip().splitlines() or ["yt-dlp failed"])[-1][:200], None
        info = json.loads(out.stdout)
        name = info.get("channel") or info.get("uploader") or info.get("uploader_id")
        live = info.get("live_status") or ("is_live" if info.get("is_live") else "unknown")
        return name, live, info.get("id")
    except Exception as e:  # noqa: BLE001
        return None, f"error: {e}", None


# Muxed HLS first (normal for live), then separate video+audio as a fallback.
FORMAT = "b[height<=1440][protocol*=m3u8]/b[height<=1440]/b[protocol*=m3u8]/b/bv*[height<=1440]+ba/bv*+ba"


def stream_urls(url, site, log_path):
    """Ask yt-dlp for the direct stream URL(s); ffmpeg then records them."""
    out = subprocess.run(_ytdlp_base(site, warnings=True) + ["-g", "-f", FORMAT, url],
                         capture_output=True, text=True, timeout=180)
    with open(log_path, "w", encoding="utf-8", errors="ignore") as f:
        f.write(out.stderr)
    urls = [u.strip() for u in out.stdout.splitlines() if u.strip().startswith("http")]
    return urls[:2], out.stderr


def loudness_per_second(path):
    """Return list of loudness (dB) per second of a segment."""
    import numpy as np
    p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path, "-vn",
                        "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                       capture_output=True, timeout=60)
    a = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32)
    out = []
    for i in range(0, len(a) - 7999, 8000):
        rms = float(np.sqrt(np.mean(a[i:i + 8000] ** 2)) + 1e-6)
        out.append(20 * np.log10(rms / 32768.0))
    return out


class StreamWorker:
    def __init__(self, stream_id, url, site, on_clip_ready):
        self.id = stream_id
        self.url = url
        self.site = site
        self.channel = None
        self.on_clip_ready = on_clip_ready
        self.dir = os.path.join(DATA_DIR, "segments", str(stream_id))
        os.makedirs(self.dir, exist_ok=True)
        self.stop_evt = threading.Event()
        self.chat = deque(maxlen=50000)
        self.rate_history = deque(maxlen=400)
        self.audio = {}
        self.game = {}             # second -> (score, label) from watching the gameplay
        self.game_tr = None
        self.game_used = 0.0
        self.done_segments = set()
        self.last_chat = 0.0
        self.last_trigger = 0.0
        self.pending = []           # clip dicts waiting for footage
        self.metrics = {"status": "starting", "count": 0, "score": 0.0, "z_chat": 0, "kw": 0,
                        "z_audio": 0, "chat": "connecting", "segments": 0, "error": ""}
        self.procs = []
        self.video_id = None
        self.score_hist = deque(maxlen=150)
        self.started_at = time.time()

    # ---------- lifecycle ----------
    def start(self):
        threading.Thread(target=self._main, daemon=True).start()

    def stop(self, status="stopped"):
        self.stop_evt.set()
        for p in self.procs:
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
        self._set_status(status)

    def _set_status(self, status, error=None):
        self.metrics["status"] = status
        if error is not None:
            self.metrics["error"] = error
        db.ex("UPDATE streams SET status=?, error=?, ended_at=CASE WHEN ? IN ('ended','stopped','blocked','failed') "
              "THEN ? ELSE ended_at END WHERE id=?",
              (status, self.metrics.get("error", ""), status, time.time(), self.id))

    def _main(self):
        name, live, vid = resolve_channel(self.url, self.site)
        self.video_id = vid
        if self.site == "kick" and not name:
            name = chatmod.kick_slug(self.url)
        self.channel = name or "streamer"
        db.ex("UPDATE streams SET channel=? WHERE id=?", (self.channel, self.id))
        s = config.get()
        if self.channel.lower() in [b.strip().lower() for b in s["blocklist"] if b.strip()]:
            self.stop("blocked")
            return
        if live not in ("is_live", "unknown", None) and not str(live).startswith("error"):
            self.metrics["error"] = f"Stream is not live ({live}). Will keep trying for a few minutes."
        threading.Thread(target=self._record_loop, daemon=True).start()
        threading.Thread(target=self._chat_loop, daemon=True).start()
        self._analyze_loop()

    # ---------- recording ----------
    def _record_loop(self):
        fails = 0
        yt_log_path = os.path.join(self.dir, "yt-dlp.log")
        while not self.stop_evt.is_set():
            started = time.time()
            urls, err = stream_urls(self.url, self.site, yt_log_path)
            if urls:
                ff = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
                for u in urls:
                    ff += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10", "-i", u]
                if len(urls) == 2:
                    ff += ["-map", "0:v:0", "-map", "1:a:0"]
                else:
                    ff += ["-map", "0:v:0?", "-map", "0:a:0?"]
                ff += ["-c", "copy", "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
                       "-reset_timestamps", "1", "-strftime", "1",
                       os.path.join(self.dir, "%Y%m%d-%H%M%S.ts")]
                with open(os.path.join(self.dir, "ffmpeg.log"), "wb") as ff_log:
                    p = subprocess.Popen(ff, stderr=ff_log)
                    self.procs = [p]
                    while not self.stop_evt.is_set() and p.poll() is None:
                        time.sleep(1)
                    try:
                        p.terminate()
                        p.wait(timeout=10)
                    except Exception:  # noqa: BLE001
                        pass
                err = self._tail(os.path.join(self.dir, "ffmpeg.log")) or err
            if self.stop_evt.is_set():
                return
            ran = time.time() - started
            fails = 0 if ran > 120 else fails + 1
            last = [ln for ln in (err or "").splitlines() if ln.strip()]
            msg = " | ".join(ln.strip() for ln in last[-3:])[-400:]
            low = (err or "").lower()
            ended = any(k in low for k in ("has ended", "not currently live", "is offline", "this live event will begin"))
            if fails >= 12 or (ended and fails >= 3):
                self.metrics["error"] = msg
                self._set_status("ended")
                self.stop_evt.set()
                return
            self.metrics["error"] = "Recorder restarting: " + (msg or "no details")
            time.sleep(15)

    @staticmethod
    def _tail(path, n=600):
        try:
            with open(path, "rb") as f:
                return f.read()[-n:].decode("utf-8", "ignore").strip()
        except OSError:
            return ""

    def segments(self):
        out = []
        for f in os.listdir(self.dir):
            if f.endswith(".ts"):
                try:
                    t = time.mktime(time.strptime(f[:-3], "%Y%m%d-%H%M%S"))
                except ValueError:
                    continue
                out.append((t, os.path.join(self.dir, f)))
        out.sort()
        return out

    # ---------- chat ----------
    def _on_msg(self, text):
        now = time.time()
        self.chat.append((now, text))
        self.last_chat = now
        self.metrics["chat"] = "connected"

    def _chat_loop(self):
        while not self.stop_evt.is_set():
            try:
                if self.site == "youtube":
                    chatmod.listen_youtube(self.url, self._on_msg, self.stop_evt, self.video_id)
                elif self.site == "twitch":
                    chatmod.listen_twitch(self.url, self._on_msg, self.stop_evt)
                else:
                    k = config.get()["kick"]
                    chatmod.listen_kick(self.url, self._on_msg, self.stop_evt,
                                        k["pusher_key"], k["pusher_cluster"])
            except Exception as e:  # noqa: BLE001
                self.metrics["chat"] = f"error: {str(e)[:150]} (retrying)"
            if not self.stop_evt.is_set():
                time.sleep(10)

    # ---------- analysis ----------
    def _process_audio(self, segs):
        # every segment except the newest (still being written)
        for t, path in segs[:-1]:
            if path in self.done_segments:
                continue
            self.done_segments.add(path)
            try:
                for i, db_ in enumerate(loudness_per_second(path)):
                    self.audio[t + i] = db_
            except Exception:  # noqa: BLE001
                pass
            if config.get().get("game_events", True):
                try:
                    if self.game_tr is None:
                        self.game_tr = gameevents.Tracker()
                    for sec, sc, lab in gameevents.segment_scores(self.game_tr, path, t):
                        if sc > 0:
                            self.game[sec] = (sc, lab)
                except Exception:  # noqa: BLE001
                    pass
        cutoff = time.time() - 900
        for k in [k for k in self.audio if k < cutoff]:
            del self.audio[k]
        for k in [k for k in self.game if k < cutoff]:
            del self.game[k]

    def _cleanup(self, segs):
        s = config.get()
        keep_from = time.time() - s["raw_keep_minutes"] * 60
        if self.pending:
            keep_from = min(keep_from, min(c["start_at"] for c in self.pending) - PAD - LEAD - 30)
        for t, path in segs[:-1]:
            if t + SEGMENT_SECONDS < keep_from:
                try:
                    os.remove(path)
                except OSError:
                    pass
                self.done_segments.discard(path)

    def _still_hot(self, t):
        """Is the moment still going around time t? Chat far above its normal speed, or audio still
        much louder than normal."""
        base = [cnt for ts, cnt in self.rate_history if t - 300 <= ts <= t - 60]
        now = [cnt for ts, cnt in self.rate_history if t - 12 <= ts <= t]
        if len(base) >= 20 and now:
            b = float(np.median(base))
            if np.mean(now) > max(4.0, 1.7 * b):
                return True
        loud_base = [v for k, v in self.audio.items() if t - 300 <= k <= t - 60]
        loud_now = [v for k, v in self.audio.items() if t - 10 <= k <= t]
        if len(loud_base) >= 60 and loud_now:
            m, sd = float(np.mean(loud_base)), float(np.std(loud_base)) or 1.0
            if (np.mean(loud_now) - m) / sd > 1.2:
                return True
        return False

    def manual_clip(self, seconds):
        """Medal-style "clip that": the last `seconds` of the stream (plus a few seconds after)."""
        now = time.time()
        if not self.segments():
            raise RuntimeError("Nothing recorded yet. Wait a few seconds after starting.")
        seconds = max(10, min(300, int(seconds)))
        texts = [t for ts, t in list(self.chat) if now - seconds <= ts <= now]
        self._queue_clip(now - 2, {"score": 0.0, "window_texts": texts}, config.get(),
                         reason=f"Clipped by you (last {seconds} s)", before=seconds - 2, after=6, auto=False)
        self.last_trigger = max(self.last_trigger, now - 60)     # don't double-clip the same moment

    def _queue_clip(self, spike_at, res, s, reason=None, before=None, after=None, auto=True):
        sample = [t for t in res.get("window_texts", []) if t][-40:]
        before = s["clip_before"] if before is None else before
        after = s["clip_after"] if after is None else after
        clip = {"spike_at": spike_at, "start_at": spike_at - before,
                "end_at": spike_at + after, "score": res["score"], "auto": auto}
        clip["id"] = db.ex(
            "INSERT INTO clips (stream_id, channel, site, created_at, spike_at, score, start_at, end_at, "
            "chat_sample, status) VALUES (?,?,?,?,?,?,?,?,?, 'pending')",
            (self.id, self.channel, self.site, time.time(), spike_at, res["score"],
             clip["start_at"], clip["end_at"], json.dumps(sample, ensure_ascii=False)))
        if reason:
            db.ex("UPDATE clips SET reason=? WHERE id=?", (reason, clip["id"]))
        self.pending.append(clip)
        if auto:
            threading.Timer(22, self._quick_preview, args=(clip, reason or "chat spike")).start()

    def _quick_preview(self, clip, reason):
        try:
            from . import notify
            segs = self.segments()[:-1]          # the newest segment is still being written
            use = [p for t, p in segs if t + SEGMENT_SECONDS > clip["spike_at"] - 25 and t < clip["spike_at"] + 10]
            if use:
                notify.quick_preview(use, self.channel or "the stream", reason, self.dir)
        except Exception:  # noqa: BLE001
            pass

    def _flush_pending(self, segs):
        if not segs:
            return
        newest_start = segs[-1][0]
        still = []
        stopping = self.stop_evt.is_set()
        for c in self.pending:
            # the moment is still going (chat still flooding, still loud): keep recording it, so the
            # clip never stops while the reaction is still happening
            if not stopping and newest_start >= c["end_at"] + PAD + 2 and c.get("auto", True) \
                    and c["end_at"] - c["spike_at"] < MAX_AFTER and self._still_hot(c["end_at"]):
                c["end_at"] += 15
                db.ex("UPDATE clips SET end_at=? WHERE id=?", (c["end_at"], c["id"]))
                still.append(c)
                continue
            # wait for PAD extra seconds after the clip so it can be trimmed longer in the editor;
            # if the stream stops first, use what was recorded
            ready = newest_start >= c["end_at"] + PAD + 2 or (stopping and newest_start >= c["end_at"])
            if ready:
                complete = segs if stopping else segs[:-1]
                use = [(t, p) for t, p in complete
                       if t + SEGMENT_SECONDS > c["start_at"] - PAD - LEAD and t < c["end_at"] + PAD]
                if use:
                    work = os.path.join(DATA_DIR, "clips", str(c["id"]))
                    os.makedirs(work, exist_ok=True)
                    copied = []
                    for t, p in use:   # copy so cleanup can't delete footage mid-render
                        dst = os.path.join(work, os.path.basename(p))
                        shutil.copy2(p, dst)
                        copied.append((t, dst))
                    self.on_clip_ready(c["id"], copied)
                else:
                    db.ex("UPDATE clips SET status='failed', note='footage missing' WHERE id=?", (c["id"],))
            elif stopping or time.time() > c["end_at"] + 300:
                db.ex("UPDATE clips SET status='failed', note='stream stopped before clip finished' "
                      "WHERE id=?", (c["id"],))
            else:
                still.append(c)
        self.pending = still

    def _analyze_loop(self):
        last_audio = 0.0
        while not self.stop_evt.is_set():
            time.sleep(2)
            s = config.get()
            now = time.time()
            segs = self.segments()
            self.metrics["segments"] = len(segs)
            if segs and self.metrics["status"] in ("starting",):
                self._set_status("recording", "")
            if segs and now - segs[-1][0] < 40 and self.metrics.get("error", "").startswith("Recorder"):
                self.metrics["error"] = ""
            if now - last_audio > 5:
                self._process_audio(segs)
                last_audio = now
            chat_alive = now - self.last_chat < 120
            while self.chat and self.chat[0][0] < now - 60:
                self.chat.popleft()
            res = detector.score(now, list(self.chat), list(self.rate_history), self.audio, s["keywords"])
            self.rate_history.append((now, res["count"]))
            self.metrics.update({k: res[k] for k in ("count", "score", "z_chat", "kw", "z_audio")})
            self.metrics["baseline_ready"] = res["baseline_ready"]
            self.score_hist.append(round(max(0.0, res["score"]), 2))
            self.metrics["spark"] = list(self.score_hist)[::2]   # ~5 min, one point per 4 s
            self.metrics["started_at"] = self.started_at
            # gameplay events seen in the recorded segments (they arrive ~10-25 s after they happen)
            g_t, g_sc, g_lab = None, 0.0, None
            for sec, (sc, lab) in list(self.game.items()):
                if sec > self.game_used and now - 60 <= sec and sc > g_sc:
                    g_t, g_sc, g_lab = sec, sc, lab
            res["score"] = round(res["score"] + 0.8 * g_sc, 2)
            self.metrics["game"] = g_lab or ""
            game_hit = (g_t is not None and g_sc >= float(s.get("game_threshold", 3.5))
                        and now - self.last_trigger >= s["cooldown"])
            if segs and game_hit:
                self.last_trigger = now
                self.game_used = g_t + 20
                self._queue_clip(g_t + 8, res, s, reason=f"Game event: {g_lab}")
            elif segs and detector.should_trigger(res, s, self.last_trigger, now, chat_alive):
                spike_at = now if chat_alive else (max(self.audio) if self.audio else now)
                self.last_trigger = now
                if g_t is not None:
                    self.game_used = g_t + 20
                self._queue_clip(spike_at, res, s, reason=f"Chat spike + {g_lab}" if g_lab else None)
            self._flush_pending(segs)
            self._cleanup(segs)
        # stream stopped: finish what we can
        self._flush_pending(self.segments())
