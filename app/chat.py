"""Live chat listeners. Each calls on_msg(text) for every chat message received."""
import json
import re
import time


def kick_slug(url):
    m = re.search(r"kick\.com/([A-Za-z0-9_\-]+)", url)
    return m.group(1).lower() if m else None


# ---------------- YouTube live chat (reads the same feed as the chat pop-out) ----------------
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


def youtube_video_id(url):
    m = re.search(r"(?:[?&]v=|/live/|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def extract_json(html, marker):
    """Return the JSON object that starts after `marker` in an HTML page."""
    i = html.find(marker)
    if i < 0:
        return None
    i = html.find("{", i)
    if i < 0:
        return None
    depth, in_str, esc = 0, False, False
    for j in range(i, len(html)):
        ch = html[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[i:j + 1])
    return None


def _continuation(conts):
    for c in conts or []:
        for k in ("invalidationContinuationData", "timedContinuationData", "reloadContinuationData"):
            if k in c:
                return c[k].get("continuation"), int(c[k].get("timeoutMs", 3000))
    return None, 3000


def runs_text(message):
    out = []
    for r in (message or {}).get("runs", []):
        if "text" in r:
            out.append(r["text"])
        elif "emoji" in r:
            e = r["emoji"]
            out.append(e.get("emojiId") if len(e.get("emojiId", "")) <= 4 else
                       ((e.get("shortcuts") or [""])[0]))
    return "".join(out)


def parse_chat_actions(actions):
    texts = []
    for a in actions or []:
        item = (a.get("addChatItemAction") or {}).get("item") or {}
        rend = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer")
        if rend:
            texts.append(runs_text(rend.get("message")))
    return texts


def initial_continuation(data):
    """Prefer the 'Live chat' (all messages) view over 'Top chat'."""
    lcr = (data or {}).get("contents", {}).get("liveChatRenderer") or {}
    try:
        items = (lcr["header"]["liveChatHeaderRenderer"]["viewSelector"]
                 ["sortFilterSubMenuRenderer"]["subMenuItems"])
        for it in items[::-1]:
            cont, _ = _continuation([it.get("continuation", {})])
            if cont:
                return cont
    except (KeyError, TypeError, IndexError):
        pass
    cont, _ = _continuation(lcr.get("continuations"))
    return cont


def listen_youtube(url, on_msg, stop_evt, video_id=None):
    import requests
    vid = video_id or youtube_video_id(url)
    if not vid:
        raise ValueError("Could not find the video ID in this YouTube link")
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    s.cookies.set("SOCS", "CAI", domain=".youtube.com")
    s.cookies.set("CONSENT", "YES+1", domain=".youtube.com")
    html = s.get(f"https://www.youtube.com/live_chat?is_popout=1&v={vid}", timeout=30).text
    key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
    ver = re.search(r'"INNERTUBE_CONTEXT_CLIENT_VERSION":"([^"]+)"', html)
    data = extract_json(html, 'window["ytInitialData"]') or extract_json(html, "ytInitialData")
    cont = initial_continuation(data)
    if not cont:
        raise ConnectionError("Live chat not found (chat may be off or the stream isn't live)")
    api = "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat"
    if key:
        api += "?key=" + key.group(1)
    ctx = {"client": {"clientName": "WEB", "clientVersion": ver.group(1) if ver else "2.20251101.00.00",
                      "hl": "en", "gl": "US"}}
    while not stop_evt.is_set():
        r = s.post(api, json={"context": ctx, "continuation": cont}, timeout=30)
        r.raise_for_status()
        lcc = (r.json().get("continuationContents") or {}).get("liveChatContinuation")
        if not lcc:
            raise ConnectionError("YouTube chat feed stopped (stream may have ended)")
        for t in parse_chat_actions(lcc.get("actions")):
            on_msg(t)
        nxt, wait_ms = _continuation(lcc.get("continuations"))
        if not nxt:
            raise ConnectionError("YouTube chat feed ended")
        cont = nxt
        stop_evt.wait(min(max(wait_ms / 1000.0, 1.0), 6.0))


def kick_chatroom_id(slug):
    from curl_cffi import requests as creq
    r = creq.get(f"https://kick.com/api/v2/channels/{slug}", impersonate="chrome", timeout=20)
    r.raise_for_status()
    data = r.json()
    return data["chatroom"]["id"], (data.get("user") or {}).get("username") or slug


def listen_kick(url, on_msg, stop_evt, pusher_key, cluster="us2"):
    import websocket
    slug = kick_slug(url)
    if not slug:
        raise ValueError("Could not read Kick channel name from link")
    chatroom, _ = kick_chatroom_id(slug)
    ws_url = (f"wss://ws-{cluster}.pusher.com/app/{pusher_key}"
              "?protocol=7&client=js&version=8.4.0&flash=false")
    ws = websocket.create_connection(ws_url, timeout=45)
    try:
        ws.send(json.dumps({"event": "pusher:subscribe",
                            "data": {"auth": "", "channel": f"chatrooms.{chatroom}.v2"}}))
        last_ping = time.time()
        while not stop_evt.is_set():
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                ws.send(json.dumps({"event": "pusher:ping", "data": {}}))
                continue
            if not raw:
                raise ConnectionError("Kick chat connection closed")
            msg = json.loads(raw)
            ev = msg.get("event", "")
            if ev == "pusher:ping":
                ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
            elif ev.endswith("ChatMessageEvent"):
                data = msg.get("data")
                if isinstance(data, str):
                    data = json.loads(data)
                on_msg((data or {}).get("content", ""))
            if time.time() - last_ping > 60:
                ws.send(json.dumps({"event": "pusher:ping", "data": {}}))
                last_ping = time.time()
    finally:
        ws.close()


# ---------------- Twitch live chat (anonymous IRC over websocket) ----------------
def twitch_name(url):
    m = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", url)
    name = m.group(1).lower() if m else None
    return None if name in (None, "videos", "directory") else name


def listen_twitch(url, on_msg, stop_evt):
    import random
    import websocket
    name = twitch_name(url)
    if not name:
        raise ValueError("Could not read the Twitch channel name from the link")
    ws = websocket.create_connection("wss://irc-ws.chat.twitch.tv:443", timeout=60)
    try:
        ws.send("PASS SCHMOOPIIE")
        ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
        ws.send(f"JOIN #{name}")
        while not stop_evt.is_set():
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                ws.send("PING :tmi.twitch.tv")
                continue
            if not raw:
                raise ConnectionError("Twitch chat connection closed")
            for line in raw.split("\r\n"):
                if line.startswith("PING"):
                    ws.send("PONG :tmi.twitch.tv")
                elif " PRIVMSG #" in line:
                    rest = line[line.find(" PRIVMSG #"):]
                    on_msg(rest.split(" :", 1)[1] if " :" in rest else "")
    finally:
        ws.close()
