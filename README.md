# Zippet Clipper

A free clipping studio that runs on your own laptop. It watches livestreams and long videos from
YouTube, Kick and Twitch, finds the moments worth clipping, and turns them into finished vertical
Shorts: reframed, captioned, titled, with hashtags. It also builds ranking montages. Clips can post
to Instagram, Facebook and X automatically, or you download them and post them yourself (YouTube
and TikTok by default).

Everything runs locally in Docker at **http://localhost:8000**. The AI parts use your own
[Ollama](https://ollama.com) model, so there are no paid APIs and no per-clip costs.

---

## Contents

1. [Quick start](#quick-start)
2. [How it works, start to finish](#how-it-works-start-to-finish)
3. [Finding moments](#finding-moments)
4. [Editing: how a clip is made](#editing-how-a-clip-is-made)
5. [Framing and layouts](#framing-and-layouts)
6. [Montages](#montages)
7. [Posting](#posting)
8. [The dashboard, page by page](#the-dashboard-page-by-page)
9. [Code map](#code-map)
10. [Connecting accounts](#connecting-accounts)
11. [Folders and privacy](#folders-and-privacy)
12. [Troubleshooting](#troubleshooting)
13. [Credits and licences](#credits-and-licences)

---

## Quick start

You need: Windows with **Docker Desktop**, and **Ollama** with a model pulled
(`qwen3-coder:30b` or `qwen2.5-coder:7b` both work).

1. Let Docker reach Ollama: set the Windows environment variable `OLLAMA_HOST=0.0.0.0`,
   then restart Ollama.
2. Open Docker Desktop and wait for "Engine running".
3. Double-click **`start.bat`**. The first build takes a few minutes. The dashboard opens at
   http://localhost:8000.
4. Double-click **`stop.bat`** to shut it down.

Keep the laptop plugged in and stop it from sleeping while streams are being clipped.
After changing any code, run `start.bat` again; it rebuilds only what changed.

---

## How it works, start to finish

```
 live stream / long video / uploaded file
            │
            ▼
   1. FIND MOMENTS      chat spikes · loudness · "most replayed" · game events · your search
            │
            ▼
   2. PICK THE WHOLE MOMENT   local AI reads the transcript, picks clean start/end (20 s – 2.5 min)
            │
            ▼
   3. EDIT              jump cuts · fillers out · captions · hook · zooms on big reactions
            │
            ▼
   4. FRAME             facecam on top + whole gameplay, or follow the person, or whole screen
            │
            ▼
   5. PACKAGE           title · description · hashtags · viral score · thumbnail
            │
            ▼
   6. POST / DOWNLOAD   auto-post (IG, FB, X) or ⬇ download and post yourself (YouTube, TikTok)
```

Every step runs in the background. The dashboard shows each clip's progress, and clips that need
a decision wait in **Clips**.

---

## Finding moments

### Live streams (`stream_worker.py`, `chat.py`, `detector.py`)

Paste up to 3 live links on the **Live** page, or let **Autopilot** start them when a saved
streamer goes live. Every 2 seconds each stream gets a score made from:

- **Chat speed:** messages in the last 10 s compared with the last 5 minutes.
- **Hype words:** LMAO, W, "clip it", 💀 and so on.
- **Loudness:** how loud the stream is compared with normal.
- **Game events:** flashes, death screens, chaos and big on-screen text (see below).

When the score passes the threshold, Zippet keeps recording while the moment is still hot (up to
2 minutes after). It then reads the transcript and picks the whole moment, so a clip never cuts
off mid-sentence. The **Clip last 30 s / 1 min / 2 min** buttons grab a moment chat missed.

### Long videos (`vod.py`)

Paste a finished stream or upload from YouTube, Kick or Twitch, or upload a file. Ask for **up to
50 clips**. Zippet:

1. downloads only the audio first and measures every second's loudness;
2. reads the chat replay and the YouTube "Most replayed" graph when they exist;
3. scans a low-resolution copy for game events;
4. picks the strongest separate moments, transcribes them, and lets the local AI rate each one,
   choose clean edges and skip weak ones;
5. downloads only those parts in full quality and renders them.

Optional: describe what you want ("when Speed falls off the bike") and Zippet searches what is
said, chat and the screen for it (`search.py`).

### Game events (`gameevents.py`)

Zippet looks at the gameplay itself. It notices sudden flashes, screens going grey (death or
"WASTED"-style slow motion), bursts of chaos and big text in the middle of the screen. In
**Settings → Game events** you can teach it screens like "MISSION PASSED" from a screenshot.

---

## Editing: how a clip is made

`clipper.py` runs the edit. The main helpers are `remix.py`, `subs.py`, `extras.py` and
`reframe.py`.

- **Tight edit:** silent gaps and filler words ("um", "uh") are cut. The peak and the reaction
  are never cut.
- **Captions:** transcribed with faster-whisper or Parakeet and shown 1–3 words at a time, with
  the spoken word highlighted. There are 12 styles (Bold pop, Hormozi, Beast, Karaoke, Neon,
  Boxed and more). Names and slang lists fix spelling, and swear words can be masked in text.
- **Hook:** a short line at the top that makes people stay ("WHERE'S SHIRLEY?").
- **Zoom only when it's earned:** a punch-in lands only on the biggest reactions, at most one
  every ~20 seconds and never closer than 12 s apart.
- **Emoji pops and meme captions:** used on the 1–2 biggest moments only.
- **Sound:** the stream's **original audio is always kept**. There's no music bed by default,
  and effects never play over speech.
- **Speaker colours:** two clearly different voices get two caption colours.
- **Package:** the AI writes the title, description and hashtags, and a **viral score (0–99)**
  combines its hook, emotion, watch-to-end and share ratings with how big the moment was on
  stream.
- **60 fps:** 60 fps sources stay 60 fps. The final encode is H.264 CRF 17 with 192 kbps AAC.

Each clip keeps 10 extra seconds on each side, so the **Edit** screen can trim, fix words, swap
the hook or style, and re-render in about a minute. The edit log lists everything Zippet changed.

---

## Framing and layouts

`reframe.py` decides the layout scene by scene. The goal is a calm picture: no frequent switching
and no camera chasing things around.

| What's on screen | Vertical layout |
|---|---|
| **Gameplay + streamer webcam** | Hook at the top, the **facecam** in a box under it, the **whole game screen** under that, captions below. If the webcam sits on the left or right edge of the stream, that strip is trimmed off the gameplay so the face isn't shown twice. Nothing in the gameplay is blurred. The layout stays the same for the whole clip. |
| **Gameplay, no webcam** | The whole game screen over a dark blurred copy of itself. No zoomed crop. |
| **One person (IRL)** | A smooth, slow camera that follows them. It waits about a second before moving and glides instead of jumping. |
| **Two people apart** | Split screen, one on top and one underneath. |
| **Nobody / a crowd** | The whole picture over a blurred copy. |

How the webcam is found:

1. The face detector looks for a face that keeps coming back to the **same spot across the whole
   clip** (a game character standing still in one scene doesn't count).
2. A screen scan then finds the webcam's real **rectangle** from its border, which stays fixed
   while the game moves. That gives the exact cam box instead of a guess from the face size.
3. The same scan finds the game's own **subtitle line**, so captions don't sit on top of it.

Stream chat, "time played" overlays and follower counters are never mistaken for game HUD.

Clips download as 9:16, 4:5, 1:1 or 16:9 at 1080p or 720p.

---

## Montages

`montage.py` and `freshmont.py`, on the **Montages** page.

### Make a montage about anything

Type what it should be about, for example **"best moments for gta"**. Zippet searches **all
your clips from every creator**: titles, hashtags, what was said, and the source video's title.
The local AI also adds related words ("gta" also finds "gta6" and "vice city") and rates which
clips really fit. Clips from different streamers are mixed, each labelled with the streamer's
name. Leave the box empty for the best of everything.

### Ranking style (default)

The look of the popular ranking Shorts:

- a black header with a big **multi-coloured title** ("Ranking the Best GTA 6 Moments");
- an orange **"(Last one is the winner 😭)"** line;
- the numbers **1 to N down the left**, in gold, silver and bronze for the top three. Each clip's
  short label is written in as it plays and stays there;
- a countdown from N to **#1 last**, with hard cuts so the header never moves.

**Classic** style adds an intro card, #5 → #1 badges, fade transitions and an outro (16:9).
Both styles make a thumbnail, title, description and YouTube chapters.

### Find new videos and make a montage

Type a streamer (`ishowspeed`, or a channel link) and pick the last 1 day, 3 days or a week.
Zippet then:

1. goes online and finds their **new streams and uploads** on every platform you saved them on
   (YouTube, Twitch, Kick);
2. clips them with the long-video clipper (up to 8 videos per run; videos it already clipped are
   reused);
3. builds the montage from the best of those clips.

Progress shows live on the page. One long stream can take an hour or more to clip.

---

## Posting

`publisher.py` and `platforms.py`.

| Platform | Default | Notes |
|---|---|---|
| Instagram | Automatic | Needs your own Meta app |
| Facebook | Automatic | Same Meta app |
| X | Off | OAuth 1.0a keys from your X developer app |
| YouTube | **I post it myself** | API uploads are private until Google's audit |
| TikTok | **I post it myself** | API posts are private until TikTok's audit |

**"I post it myself"** saves nothing automatically. Each clip card has a **⬇ YouTube** /
**⬇ TikTok** button that downloads the video and marks it as done. Copy the **title**,
**description** and **hashtags** from their own boxes on the card (each has a Copy button, or
copy all three at once).

Posting limits start at 5 clips a day per platform and grow weekly. The clips predicted to do best
go first. Zippet learns that from your real views by mood, streamer, length, platform and posting
hour (`insights.py`). Campaign clips (`campaigns.py`) get the campaign's tags and rules, and
Discord reminds you to submit them.

---

## The dashboard, page by page

| Page | What it's for |
|---|---|
| **Live** | Paste up to 3 live links and watch the scores. Clip the last 30 s / 1 min / 2 min. |
| **Long videos** | Paste a link or upload a file, choose up to 50 clips, optionally describe a moment. |
| **Clips** | Every clip with its viral score, mood and length, plus copy-ready title, description and hashtags. Download, post, schedule, edit, combine, search and filter. |
| **Autopilot** | Saved streamers. Live clipping starts when they go live, and new uploads are clipped automatically. |
| **Montages** | Topic montages, Ranking/Classic styles, and "Find new videos and make a montage". |
| **Campaigns** | Paid clipping campaigns: rules, tags, submissions and estimated earnings. |
| **Study** | Paste top channels' Shorts and compare their pacing with yours. Also shows what works on your channel. |
| **History** | Finished jobs and posts. |
| **Settings** | Detection, captions, polish, remix edit, game events, style presets, brand, posting. |
| **Connections** | Meta, YouTube (several channels), TikTok, X, Discord, Pexels, Twitch, AI dubbing. |

---

## Code map

```
app/
  main.py          FastAPI app: every /api route and the dashboard
  config.py        default settings and data paths (settings live in data/settings.json)
  db.py            SQLite helpers and migrations (data/zippet.db)

  stream_worker.py live recording, scoring, live clip decisions
  chat.py          YouTube / Kick / Twitch live chat readers
  detector.py      chat + loudness spike scoring
  vod.py           long videos: audio scan, chat replay, heatmap, AI judging, section downloads
  search.py        "find a moment by describing it"
  gameevents.py    game-event detection, taught screens, HUD + webcam box + subtitle-line scan
  autopilot.py     saved streamers: go-live checks and new-upload checks

  clipper.py       the edit pipeline for one clip (finish + render)
  remix.py         jump cuts, keep ranges, sound effects
  reframe.py       face analysis, layout planning, the ffmpeg framing graphs
  subs.py          ASS caption styles, hook, progress bar
  speakers.py      voice-based caption colours
  extras.py        fillers, emoji pops, memes, B-roll, logo, translation, Premiere pack, censor
  llm.py           Ollama calls: titles, descriptions, hashtags, viral score

  montage.py       montages: picking, topic search, Ranking/Classic rendering, thumbnail, chapters
  freshmont.py     "find new videos and make a montage"
  campaigns.py     paid campaign rules and tracking
  insights.py      learning from real post stats
  publisher.py     posting queue, limits, scheduling
  platforms.py     Instagram, Facebook, YouTube, TikTok and X uploaders
  notify.py        Discord webhooks
  study.py         studying other channels' Shorts
  dub.py           optional AI dubbing through VoiceStudio

  static/          the dashboard (index.html, app.js, style.css)
  fonts/           Montserrat, Anton, Noto Color Emoji (+ licences)
Dockerfile, docker-compose.yml, requirements.txt, start.bat, stop.bat
```

Main tools inside the container: Python 3.12, FastAPI, yt-dlp, ffmpeg/libass, MediaPipe
(faces), OpenCV, faster-whisper / Parakeet (speech), numpy, Pillow.

---

## Connecting accounts

All keys are pasted in **Connections** and saved only in `data/settings.json` on your laptop.

- **Instagram + Facebook:** create a Business app at developers.facebook.com. Add Instagram
  and Facebook Login for Business, then generate a User token in Graph API Explorer with
  `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `instagram_basic`,
  `instagram_content_publish` and `business_management`. Paste the App ID, App secret and token,
  then press **Connect Meta**.
- **YouTube:** create a Google Cloud project, enable YouTube Data API v3, set up the OAuth
  consent screen and add yourself as a test user. Create a Web OAuth client with the redirect
  `http://localhost:8000/auth/youtube/callback`, paste its JSON and press **Connect YouTube**.
  Add more channels and route streamers to each one.
- **TikTok:** use an app with the Content Posting API, then paste the access and refresh tokens.
- **X:** paste the four keys from your X developer app and turn X on in Settings → Platforms.
- **Discord:** paste a webhook to get pings with previews when clips are ready and when posts
  go out.
- **Pexels (optional B-roll):** a free key from pexels.com/api.
- **AI dubbing (optional):** start with `start-with-dubbing.bat`, which runs VoiceStudio at
  localhost:3900. Zippet never clones a streamer's voice.

---

## Folders and privacy

```
data/                      (never uploaded to GitHub, see .gitignore)
  settings.json            settings and ALL tokens/keys: keep private
  zippet.db                clips, jobs, posts, stats
  clips/<id>/final.mp4     finished clip  (+ raw.mp4, tight_*.mp4 for re-renders, captions, thumbnail)
  montages, segments, study, game_events, brand, sfx, music, models …
```

`data/` holds videos (tens of GB) and your logins, so `.gitignore` keeps it out of the repo.
After posting a clip you can delete its `raw.mp4` and `tight_*.mp4` to save space. The clip still
plays; it just can't be re-rendered.

---

## Troubleshooting

- **Docker build can't reach deb.debian.org:** your network may only offer IPv6 DNS. The
  Dockerfile avoids new system packages for this reason, so rebuilding app code still works.
- **Titles are plain:** Ollama isn't reachable. Set `OLLAMA_HOST=0.0.0.0`, restart Ollama,
  then press **Test** in Settings → AI model.
- **"Paste a video link":** the link goes in the top box on Long videos. A link pasted in the
  "describe a moment" box is moved there automatically.
- **A clip's framing looks wrong:** press **Re-render** on it. Older clips are re-scanned for the
  webcam box with the newer method.

---

## Credits and licences

- Framing ideas (scene layouts, steady camera, two-person split, webcam detection) adapted from
  [OpenShorts](https://github.com/mutonby/openshorts) (MIT).
- Fonts: Montserrat and Anton (SIL Open Font License), Noto Color Emoji (SIL OFL). Licences are
  in `app/fonts/licenses`.
- Optional dubbing: [VoiceStudio](https://github.com/debpalash/voicestudio) (AGPL-3.0, runs as
  its own container).

Clip responsibly: follow each platform's rules and each streamer's clipping policy, and mark
AI-dubbed clips as altered content when you post them.
