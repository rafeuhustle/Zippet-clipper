const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const PLATFORMS = ["youtube", "instagram", "facebook", "tiktok", "x"];
const PNAME = { youtube: "YouTube", instagram: "Instagram", facebook: "Facebook", tiktok: "TikTok", x: "X" };
var clipQuery = "", vibeFilter = "";
const RUNNING_JOB = ["queued", "analyzing", "clipping"];
const ACTIVE_STREAM = ["starting", "recording"];
const STATUS_TEXT = {
  starting: "Connecting", recording: "Recording", ended: "Ended", stopped: "Stopped", blocked: "Blocked",
  failed: "Failed", queued: "Waiting", analyzing: "Finding moments", clipping: "Making clips", done: "Done",
  cancelled: "Cancelled", pending: "Waiting for footage", rendering: "Rendering", ready: "Ready to post",
  review: "Needs you", rejected: "Rejected", posted: "Posted", exported: "Downloaded", uploading: "Uploading",
  scheduled: "Scheduled",
};
function fmtNum(n) {
  n = Number(n) || 0;
  return n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n);
}
function when(ts) {
  return new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

let STATE = null;
let paused = false;
let clipFilter = "review";
let sourceFilter = null;          // {kind:'job'|'stream', id, label}

// ---------- utils ----------
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
async function api(path, method = "GET", body) {
  const r = await fetch(path, {
    method, headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || "Something went wrong (" + r.status + ")");
  return data;
}
function ago(ts, now) {
  const s = Math.max(0, now - ts);
  if (s < 60) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  return new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
}
function elapsed(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0");
}
function fmtDur(sec) {
  if (!sec) return "";
  const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
  return h ? `${h} h ${m} min` : `${m} min`;
}
function pill(status) { return `<span class="pill p-${esc(status)}">${esc(STATUS_TEXT[status] || status)}</span>`; }
let toastTimer;
function toast(text, err = false) {
  const t = $("#toast");
  t.textContent = text; t.className = "toast show" + (err ? " err" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.className = "toast"; }, 3500);
}

// ---------- routing ----------
function route() {
  const page = (location.hash || "#live").slice(1);
  const known = ["live", "long", "clips", "montages", "campaigns", "autopilot", "study", "history", "settings", "connections"];
  const p = known.includes(page) ? page : "live";
  $$(".page").forEach((el) => el.classList.toggle("active", el.id === "page-" + p));
  $$(".nav a").forEach((a) => a.classList.toggle("active", a.dataset.page === p));
  if (p === "clips") { $("#clipGrid").dataset.sig = ""; if (STATE) renderClips(STATE); }
  if (p === "study") { loadStudy(); loadInsights(); }
  if (p === "montages") loadMontageOpts();
  if (p === "campaigns") loadCampaigns();
}
window.addEventListener("hashchange", route);

// ---------- live ----------
function strip(m, threshold) {
  const pts = (m.spark || []).slice(-75);
  const W = 300, H = 74, n = 75, bw = W / n;
  const max = Math.max(threshold * 1.6, ...pts, 1);
  const y = (v) => H - (v / max) * (H - 6);
  const bars = pts.map((v, i) => {
    const x = (n - pts.length + i) * bw;
    const hot = v >= threshold;
    return `<rect x="${x.toFixed(1)}" y="${y(v).toFixed(1)}" width="${(bw - 1).toFixed(1)}" height="${(H - y(v)).toFixed(1)}"
      fill="${hot ? "var(--rec)" : "var(--info)"}" fill-opacity="${hot ? 1 : 0.45}" stroke="none"/>`;
  }).join("");
  const ty = y(threshold);
  return `<div class="strip" title="Spike score over the last 5 minutes">
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">${bars}
      <line x1="0" x2="${W}" y1="${ty}" y2="${ty}" stroke="var(--text)" stroke-opacity=".5" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/></svg>
    <span class="thr-label" style="top:${(ty / H * 100).toFixed(1)}%">clip line</span></div>`;
}

function renderLive(st) {
  const el = $("#streams");
  const live = st.streams.filter((s) => ACTIVE_STREAM.includes(s.status));
  if (!live.length) {
    el.innerHTML = `<div class="howto">
      <div><b>1</b><h3>Paste a live link</h3><p>YouTube, Kick or Twitch. Up to three streams at once, or let Autopilot start them for you.</p></div>
      <div><b>2</b><h3>Zippet watches</h3><p>Chat spikes, loud reactions and big moments on screen. It keeps recording until the moment is over.</p></div>
      <div><b>3</b><h3>Clips land in Clips</h3><p>Framed, captioned and titled, with a viral score. Approve, copy the text, or let it post.</p></div>
    </div><p class="hint">Nothing is recording right now. Past streams are in <a href="#history">History</a>.</p>`;
    return;
  }
  el.innerHTML = live.map((s) => {
    const m = s.metrics || {};
    const learning = m.baseline_ready ? "" : `<span>Learning this chat's normal speed, about 1–2 minutes</span>`;
    const chatOk = (m.chat || "").startsWith("connected");
    return `<article class="tape">
      <div class="tape-top">
        <span class="dot ${s.status === "recording" ? "rec" : ""}"></span>
        <div><div class="tape-name">${esc(s.channel || "Connecting…")}</div><div class="tape-url">${esc(s.url)}</div></div>
        ${pill(s.status)}
        <span class="spacer"></span>
        ${m.started_at ? `<span class="stats"><b>${elapsed(st.now - m.started_at)}</b></span>` : ""}
        <span class="clipnow" role="group" aria-label="Clip what just happened">
          <span class="lbl">Clip the last</span>
          <button class="btn small" data-clipnow="${s.id}" data-secs="30">30 s</button><button class="btn small" data-clipnow="${s.id}" data-secs="60">1 min</button><button class="btn small" data-clipnow="${s.id}" data-secs="120">2 min</button>
        </span>
        <button class="btn small danger" data-stop="${s.id}">Stop</button>
      </div>
      ${m.game ? `<div class="stats"><span>On screen now: <b>${esc(m.game)}</b></span></div>` : ""}
      ${strip(m, st.threshold)}
      <div class="stats">
        <span>Spike score <b>${m.score ?? 0}</b> of ${st.threshold}</span>
        <span>Chat <b>${m.count ?? 0}</b> messages in 10 s</span>
        <span>Clips <b>${s.clips_made || 0}</b></span>
        <span>Chat ${chatOk ? "<b>connected</b>" : esc(m.chat || "connecting")}</span>
        ${learning}
      </div>
      ${m.error ? `<div class="note">${esc(m.error)}</div>` : ""}
    </article>`;
  }).join("");
}

// ---------- long videos ----------
function jobCard(j, st) {
  const running = RUNNING_JOB.includes(j.status);
  return `<article class="tape">
    <div class="tape-top">
      <span class="dot ${j.status === "done" ? "ok" : ""}"></span>
      <div><div class="tape-name">${esc(j.title || "Reading the video…")}</div>${j.query ? `<div class="tape-query">Looking for: ${esc(j.query)}</div>` : ""}
        <div class="tape-url">${esc(j.channel ? j.channel + " — " : "")}${esc(fmtDur(j.duration))}</div></div>
      ${pill(j.status)}
      <span class="spacer"></span>
      ${running ? `<button class="btn small danger" data-cancel="${j.id}">Cancel</button>` : ""}
      ${j.clips_made ? `<button class="btn small" data-show="job:${j.id}">Show ${j.clips_made} clips</button>` : ""}
    </div>
    ${running || j.status === "done" ? `<div class="bar ${j.status === "done" ? "done" : ""}"><i style="width:${j.pct || 0}%"></i></div>` : ""}
    <div class="stats"><span>${esc(j.error || j.step || "")}</span><span>Added ${ago(j.created_at, st.now)}</span></div>
  </article>`;
}

function renderLong(st) {
  const el = $("#jobs");
  const recent = st.jobs.filter((j) => RUNNING_JOB.includes(j.status) || st.now - (j.finished_at || j.created_at) < 6 * 3600).slice(0, 6);
  el.innerHTML = recent.length ? recent.map((j) => jobCard(j, st)).join("")
    : `<div class="empty">No videos in progress. Paste a link above. Finished ones are in <a href="#history">History</a>.</div>`;
}

// ---------- clips ----------
function isPosted(c) { return Object.values(c.posts || {}).some((p) => p.status === "posted" || p.status === "exported"); }

function postControls(c) {
  return PLATFORMS.map((p) => {
    const post = c.posts[p];
    if (post && post.status === "scheduled") {
      return `<span class="pill p-scheduled" title="Scheduled">${PNAME[p]} ${when(post.at)}<button class="x" data-unsched="${post.id}" aria-label="Cancel">✕</button></span>`;
    }
    if (post && ["posted", "exported", "uploading"].includes(post.status)) {
      const st = post.stats;
      let label = post.status === "exported" ? "downloaded" : post.status;
      if (st) label = st.views != null ? `${fmtNum(st.views)} views` : `${fmtNum(st.likes || 0)} likes`;
      const tip = st ? `${st.likes ?? 0} likes, ${st.comments ?? 0} comments` : (post.remote_id || "");
      const inner = `${PNAME[p]} ${label}`;
      return st && st.url
        ? `<a class="pill p-${post.status}" href="${esc(st.url)}" target="_blank" rel="noopener" title="${esc(tip)}">${inner}</a>`
        : `<span class="pill p-${post.status}" title="${esc(tip)}">${inner}</span>`;
    }
    const failed = post && post.status === "failed";
    const self = STATE && STATE.today[p] && STATE.today[p].mode === "export";
    if (self && !failed) {
      return `<button class="btn small" data-post="${c.id}:${p}" data-self="1" title="Download the video for ${PNAME[p]} and post it yourself">⬇ ${PNAME[p]}</button>`;
    }
    return `<button class="btn small ${failed ? "danger" : ""}" data-post="${c.id}:${p}" title="${esc(failed ? post.error : "Post to " + PNAME[p] + " now")}">${failed ? "Retry " : ""}${PNAME[p]}</button>`;
  }).join("");
}

function clipCard(c, now) {
  const media = c.has_video
    ? `<video controls preload="none" playsinline poster="/media/thumb/${c.id}.jpg?v=${c.v}" src="/media/clip/${c.id}.mp4?v=${c.v}"></video>`
    : `<div class="ph">${c.status === "failed" ? "This clip failed" : `<span class="spin" aria-hidden="true"></span>${esc(c.note || "Rendering…")}`}</div>`;
  const src = { vod: "Long video", dub: "Dub", combo: "Combined", montage: c.aspect === "16:9" ? "Montage · 16:9" : "Montage",
    translated: "Translated" }[c.source] || "Live";
  let vp = null; try { vp = c.viral_parts ? JSON.parse(c.viral_parts) : null; } catch (e) { vp = null; }
  const vtitle = vp ? `Viral score ${c.viral}/99. Hook ${vp.hook}, emotion ${vp.emotion}, watch-to-end ${vp.retention}, shareable ${vp.share} (out of 10)`
    : c.viral != null ? `Viral score ${c.viral}/99` : "How strong the moment was on stream";
  const vnum = c.viral != null ? Number(c.viral) : Math.min(99, Math.round(Number(c.score || 0) * 10));
  const tier = vnum >= 80 ? "hot" : vnum >= 60 ? "warm" : "cool";
  const ring = `<span class="vring ${tier}" title="${esc(vtitle)}"><svg viewBox="0 0 36 36" aria-hidden="true"><circle cx="18" cy="18" r="15.5" class="trk"/><circle cx="18" cy="18" r="15.5" class="val" style="stroke-dasharray:${(vnum / 99 * 97.4).toFixed(1)} 97.4"/></svg><b>${vnum}</b></span>`;
  const camp = c.campaign_id ? `<div class="camp-row"><span class="pill p-scheduled">Campaign</span>${c.submitted
    ? `<span class="hint">Submitted ✓</span>` : `<button class="btn small" data-submitted="${c.id}">Mark submitted</button>`}</div>` : "";
  const pick = combineMode && c.has_video
    ? `<label class="pick"><input type="checkbox" data-pick="${c.id}" ${combinePick.includes(c.id) ? "checked" : ""}> #${c.id}</label>` : "";
  const tlen = (c.title || "").length;
  const tags = (c.tag_line || "").split(/\s+/).filter(Boolean);
  const kit = `
        <div class="kit">
          <div class="kit-field">
            <div class="kit-head"><span>Title</span><span class="kit-count ${tlen > 100 ? "over" : ""}">${tlen}/100</span><button class="copy" data-copy="title" data-id="${c.id}" type="button">Copy</button></div>
            <textarea class="title" rows="2" data-edit="title" aria-label="Title">${esc(c.title)}</textarea>
          </div>
          <div class="kit-field">
            <div class="kit-head"><span>Description</span><button class="copy" data-copy="desc" data-id="${c.id}" type="button">Copy</button></div>
            <textarea rows="3" data-edit="caption" aria-label="Description">${esc(c.caption)}</textarea>
            ${c.desc_extra ? `<p class="kit-extra">${esc(c.desc_extra).replace(/\n+/g, "<br>")}</p>` : ""}
          </div>
          <div class="kit-field">
            <div class="kit-head"><span>Hashtags</span><span class="kit-count">${tags.length}</span><button class="copy" data-copy="tags" data-id="${c.id}" type="button">Copy</button></div>
            <div class="tagchips">${tags.map((t) => `<span>${esc(t)}</span>`).join("") || '<span class="none">No hashtags yet</span>'}</div>
            <input class="tagedit" data-edit="hashtags" value="${esc((c.hashtags || "").split(/\s+/).filter(Boolean).map((t) => "#" + t.replace(/^#/, "")).join(" "))}" placeholder="Add this clip's own tags, e.g. #ishowspeed #gta6" aria-label="This clip's hashtags">
          </div>
          <button class="btn small ghost copyall" data-copy="all" data-id="${c.id}" type="button">Copy title, description and hashtags</button>
        </div>`;
  return `<article class="clip ${c.status === "review" ? "needs" : ""} ${pick ? "picking" : ""}" data-clip="${c.id}">
    <div class="clip-media ${c.aspect === "16:9" ? "wide" : ""}">${media}${pick}
      ${ring}${c.vibe ? `<span class="vibe-tag">${esc(c.vibe)}</span>` : ""}
      ${c.dur ? `<span class="dur">${Math.floor(c.dur / 60)}:${String(Math.round(c.dur % 60)).padStart(2, "0")}</span>` : ""}
    </div>
    <div class="clip-body">
      <div class="clip-meta">${pill(c.status)}<span class="who">${esc(c.channel)}</span><span>${src}</span><span>${ago(c.created_at, now)}</span></div>
      ${c.note && c.has_video ? `<div class="reason">${esc(c.note)}</div>` : ""}${c.reason && !c.note ? `<div class="why">${esc(c.reason)}</div>` : ""}${camp}
      ${c.has_video ? `${kit}
        <div class="posts">${postControls(c)}</div>
        <div class="clip-actions">
          ${c.status === "review" ? `<button class="btn small primary grow" data-approve="${c.id}" title="Adds it to the posting schedule">Approve</button>` : ""}
          ${c.source !== "montage" ? `<button class="btn small" data-edit-clip="${c.id}">Edit</button>` : ""}
          <button class="btn small" data-sched="${c.id}">Schedule</button>
          ${!["dub", "montage", "translated"].includes(c.source) ? `<button class="btn small" data-dub="${c.id}">Dub</button>` : ""}
          ${["review", "ready"].includes(c.status) ? `<button class="btn small ghost" data-reject="${c.id}">Reject</button>` : ""}
        </div>
        <details class="dl">
          <summary>Download</summary>
          <div class="dl-row">
            ${c.source === "montage" ? "" : `<select data-fmt aria-label="Format">
              <option value="9:16" title="Shorts, Reels, TikTok">9:16 best</option>
              <option value="4:5" title="Instagram feed">4:5 feed</option>
              <option value="1:1" title="Square">1:1 square</option>
              <option value="16:9" title="Widescreen, YouTube">16:9 wide</option>
            </select>`}
            <a class="btn small" data-dl="${c.id}" data-res="1440" href="/media/clip/${c.id}.mp4?download=1&res=1440&fmt=9:16" download title="1440x2560: YouTube gives these a sharper encode">1440p</a>
            <a class="btn small" data-dl="${c.id}" data-res="1080" href="/media/clip/${c.id}.mp4?download=1&res=1080&fmt=9:16" download>1080p</a>
            <a class="btn small" data-dl="${c.id}" data-res="720" href="/media/clip/${c.id}.mp4?download=1&res=720&fmt=9:16" download>720p</a>
            ${c.source === "montage" ? "" : `<a class="btn small ghost" href="/media/clip/${c.id}/premiere.zip" download title="Edit as XML + captions for Premiere Pro or DaVinci Resolve">Premiere</a>`}
          </div>
        </details>` : ""}
    </div></article>`;
}

function clipMatches(c) {
  if (vibeFilter && c.vibe !== vibeFilter) return false;
  if (!clipQuery) return true;
  const hay = [c.title, c.channel, c.hook, c.caption, c.hashtags, c.reason, c.vibe, c.transcript].join(" ").toLowerCase();
  return clipQuery.toLowerCase().split(/\s+/).every((w) => hay.includes(w));
}
function filteredClips(st) {
  return st.clips.filter((c) => {
    if (!clipMatches(c)) return false;
    if (sourceFilter) {
      if (sourceFilter.kind === "job" && c.job_id !== sourceFilter.id) return false;
      if (sourceFilter.kind === "stream" && !(c.stream_id === sourceFilter.id && (c.source || "live") === "live")) return false;
    }
    switch (clipFilter) {
      case "review": return c.status === "review";
      case "live": return (c.source || "live") === "live" && c.status !== "rejected";
      case "vod": return c.source === "vod" && c.status !== "rejected";
      case "montage": return c.source === "montage" && c.status !== "rejected";
      case "posted": return isPosted(c);
      default: return c.status !== "rejected";
    }
  });
}

function renderClipStats(st) {
  const live = st.clips.filter((c) => c.status !== "rejected" && c.status !== "failed");
  const dayAgo = st.now - 86400, weekAgo = st.now - 7 * 86400;
  const posted24 = st.clips.reduce((n, c) => n + Object.values(c.posts || {}).filter((p) => p.status === "posted" && (p.created || 0) > dayAgo).length, 0);
  const week = live.filter((c) => c.created_at > weekAgo && c.viral != null);
  const best = week.sort((a, b) => b.viral - a.viral)[0];
  const views = st.clips.reduce((n, c) => n + Object.values(c.posts || {}).reduce((m, p) => m + ((p.stats && p.stats.views) || 0), 0), 0);
  const cell = (k, v, sub, f) => `<button class="stat" ${f ? `data-statf="${f}"` : "disabled"}><span>${k}</span><b>${v}</b>${sub ? `<em>${sub}</em>` : ""}</button>`;
  const html = cell("Needs you", live.filter((c) => c.status === "review").length, "waiting for approval", "review")
    + cell("Ready to post", live.filter((c) => c.status === "ready").length, "in the queue", "all")
    + cell("Posted, last 24 h", posted24, "", "posted")
    + cell("Best this week", best ? best.viral : "–", best ? esc((best.title || "").slice(0, 38)) : "no scored clips yet", "")
    + cell("Views so far", views >= 1e6 ? (views / 1e6).toFixed(1) + "M" : views >= 1e3 ? (views / 1e3).toFixed(1) + "K" : views, "on posted clips", "");
  if ($("#clipStats").dataset.sig !== html) { $("#clipStats").innerHTML = html; $("#clipStats").dataset.sig = html; }
}
function renderClips(st) {
  renderClipStats(st);
  const el = $("#clipGrid");
  const sf = $("#sourceFilter");
  if (sourceFilter) {
    sf.hidden = false;
    sf.innerHTML = `Showing clips from <b>${esc(sourceFilter.label)}</b> <button class="btn small ghost" data-clearsource>Show all</button>`;
  } else { sf.hidden = true; }
  const clips = filteredClips(st);
  const ids = clips.filter((c) => c.has_video).map((c) => c.id);
  $("#dlShown").href = ids.length ? `/api/clips/export.zip?ids=${ids.join(",")}` : "#";
  $("#dlShown").textContent = ids.length ? `Download shown (${ids.length})` : "Download shown";
  const vc = {};
  st.clips.forEach((c) => { if (c.vibe && c.status !== "rejected") vc[c.vibe] = (vc[c.vibe] || 0) + 1; });
  const chips = Object.entries(vc).sort((x, y) => y[1] - x[1]).map(([v, n]) =>
    `<button class="chip ${vibeFilter === v ? "on" : ""}" data-vibe="${esc(v)}">${esc(v)} <span>${n}</span></button>`).join("");
  if ($("#vibeChips").dataset.sig !== chips) { $("#vibeChips").innerHTML = chips; $("#vibeChips").dataset.sig = chips; }
  const a = document.activeElement;
  if (a && a.closest && a.closest("#clipGrid") && ["TEXTAREA", "SELECT", "INPUT"].includes(a.tagName)) return;
  if ($$("#clipGrid details.dl[open]").length) return;          // don't close a download menu mid-choice
  if ($$("#clipGrid video").some((v) => !v.paused)) return;
  const sig = clipFilter + combineMode + clipQuery + vibeFilter + JSON.stringify(sourceFilter) + JSON.stringify(clips.map((c) => [c.id, c.status, c.title, c.caption, c.hashtags, c.tag_line, c.desc_extra, c.note, c.posts, c.has_video, c.v, c.viral, c.submitted, c.dur]));
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  if (!clips.length) {
    const msg = { review: "Nothing waiting for you. New long-video clips and music-heavy live clips land here.",
      posted: "Nothing posted yet.", live: "No live clips yet. They appear when chat spikes.",
      vod: "No long-video clips yet.", all: "No clips yet." }[clipFilter];
    el.innerHTML = `<div class="empty" style="grid-column:1/-1">${msg}</div>`;
    return;
  }
  el.innerHTML = clips.map((c) => clipCard(c, st.now)).join("");
}

// ---------- history ----------
function renderHistory(st) {
  const items = [
    ...st.streams.filter((s) => !ACTIVE_STREAM.includes(s.status)).map((s) => ({ kind: "stream", t: s.created_at, s })),
    ...st.jobs.filter((j) => !RUNNING_JOB.includes(j.status)).map((j) => ({ kind: "job", t: j.created_at, j })),
  ].sort((a, b) => b.t - a.t);
  const el = $("#historyList");
  if (!items.length) { el.innerHTML = `<div class="empty">No history yet.</div>`; return; }
  const dayStart = new Date(); dayStart.setHours(0, 0, 0, 0);
  let lastGroup = "";
  el.innerHTML = items.map((it) => {
    const group = it.t * 1000 >= dayStart.getTime() ? "Today" : "Earlier";
    const head = group !== lastGroup ? `<div class="hgroup">${group}</div>` : "";
    lastGroup = group;
    if (it.kind === "stream") {
      const s = it.s;
      return head + `<div class="hrow">
        <svg class="kind" viewBox="0 0 24 24" aria-label="Live stream"><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="9" fill="none"/></svg>
        <div><div class="t">${esc(s.channel || s.url)}</div><div class="sub">Live on ${esc(s.site)}, ${ago(s.created_at, st.now)}, ${s.clips_made || 0} clips${s.error ? " — " + esc(s.error) : ""}</div></div>
        ${pill(s.status)}
        <div class="btns">${s.clips_made ? `<button class="btn small" data-show="stream:${s.id}">Clips</button>` : ""}
          <button class="btn small ghost" data-forget="stream:${s.id}" aria-label="Delete from history">Delete</button></div></div>`;
    }
    const j = it.j;
    return head + `<div class="hrow">
      <svg class="kind" viewBox="0 0 24 24" aria-label="Long video"><rect x="3" y="5" width="18" height="14" rx="2" fill="none"/><path d="M10 9l5 3-5 3z"/></svg>
      <div><div class="t">${esc(j.title || j.url)}</div><div class="sub">${esc(j.channel || j.site)}, ${ago(j.created_at, st.now)}, ${j.clips_made || 0} clips${j.error ? " — " + esc(j.error) : ""}</div></div>
      ${pill(j.status)}
      <div class="btns">${j.clips_made ? `<button class="btn small" data-show="job:${j.id}">Clips</button>` : ""}
        <button class="btn small ghost" data-forget="job:${j.id}" aria-label="Delete from history">Delete</button></div></div>`;
  }).join("");
}

// ---------- autopilot ----------
const SITE_NAME = { youtube: "YouTube", kick: "Kick", twitch: "Twitch" };
function renderWatch(st) {
  const el = $("#watchList");
  const a = document.activeElement;
  if (a && a.closest && a.closest("#watchList")) return;          // don't redraw while editing a row
  const list = st.watch || [];
  $("#nWatch").textContent = list.length || "";
  if (!list.length) { el.innerHTML = `<div class="empty">No channels yet. Add the streamers you clip above.</div>`; return; }
  el.innerHTML = list.map((w) => {
    const state = w.is_live ? `<span class="pill p-recording">Live now</span>` : `<span class="pill p-stopped" style="opacity:.6">Offline</span>`;
    const checked = Math.max(w.live_checked || 0, w.vod_checked || 0);
    return `<div class="wrow">
      <svg class="kind" viewBox="0 0 24 24"><path d="M12 3v3M12 18v3M3 12h3M18 12h3" fill="none"/><circle cx="12" cy="12" r="5" fill="none"/></svg>
      <div><div class="t">${esc(w.name)} <span class="sub">on ${SITE_NAME[w.site] || w.site}</span></div>
        <div class="sub">${w.last_error ? esc(w.last_error) : (checked ? "Last checked " + ago(checked, st.now) : "Waiting for the first check")}</div></div>
      ${state}
      <label class="check"><input type="checkbox" data-watch="${w.id}:auto_live" ${w.auto_live ? "checked" : ""}> Live</label>
      <label class="check"><input type="checkbox" data-watch="${w.id}:auto_vod" ${w.auto_vod ? "checked" : ""}> Videos</label>
      <button class="btn small ghost" data-unwatch="${w.id}">Remove</button></div>`;
  }).join("");
}

$("#watchForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/watch", "POST", { url: $("#watchUrl").value, auto_live: $("#watchLive").checked,
      auto_vod: $("#watchVod").checked, clips: Number($("#watchClips").value) });
    $("#watchUrl").value = ""; toast("Channel added. The first check runs within a minute.");
  } catch (err) { toast(err.message, true); }
  refresh();
});

document.addEventListener("change", async (e) => {
  const cb = e.target.closest("input[data-watch]");
  if (!cb) return;
  const [id, key] = cb.dataset.watch.split(":");
  try { await api(`/api/watch/${id}`, "PATCH", { [key]: cb.checked }); toast("Saved."); cb.blur(); refresh(); }
  catch (err) { toast(err.message, true); }
});

document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-unwatch]");
  if (!b) return;
  if (!confirm("Stop watching this channel?")) return;
  await api(`/api/watch/${b.dataset.unwatch}`, "DELETE"); toast("Removed."); refresh();
});

// ---------- sidebar ----------
function renderSide(st) {
  $("#today").innerHTML = PLATFORMS.map((p) => {
    const t = st.today[p];
    let v;
    if (!t.enabled) v = "off";
    else if (t.mode === "export") v = "you post";
    else if (!t.connected) v = "not connected";
    else v = `${t.posted} of ${t.cap}`;
    return `<li class="${t.enabled ? "on" : "off"}"><span>${PNAME[p]}</span><span>${v}</span></li>`;
  }).join("");
  paused = st.paused;
  const b = $("#pauseBtn");
  b.textContent = paused ? "Resume posting" : "Pause posting";
  b.className = "btn wide " + (paused ? "paused" : "ghost");
  const live = st.streams.filter((s) => ACTIVE_STREAM.includes(s.status)).length;
  const jobs = st.jobs.filter((j) => RUNNING_JOB.includes(j.status)).length;
  const review = st.clips.filter((c) => c.status === "review").length;
  $("#nLive").textContent = live || ""; $("#nLive").className = "count" + (live ? " rec" : "");
  $("#nLong").textContent = jobs || "";
  $("#nReview").textContent = review || "";
}

async function refresh() {
  try {
    const st = await api("/api/state");
    STATE = st;
    renderSide(st); renderLive(st); renderLong(st); renderClips(st); renderHistory(st); renderWatch(st);
  } catch (e) { /* app restarting */ }
}

// ---------- actions ----------
$("#addForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/streams", "POST", { url: $("#url").value });
    $("#url").value = ""; toast("Started. Recording begins in a few seconds.");
  } catch (err) { toast(err.message, true); }
  refresh();
});

$("#jobFile").addEventListener("change", (e) => {
  const f = e.target.files[0];
  $("#jobUrl").value = f ? `File: ${f.name}` : "";
  $("#jobUrl").readOnly = !!f;
});
$("#jobForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = $("#jobFile").files[0];
  let q = $("#jobQuery").value.trim();
  const n = Math.max(1, Math.min(50, Number($("#jobClips").value) || 8));
  // a link pasted into the "describe the moment" box: treat it as the video link
  const linkRe = /^https?:\/\/\S+$/i;
  if (!f && linkRe.test(q) && !linkRe.test($("#jobUrl").value.trim())) { $("#jobUrl").value = q; q = ""; }
  const btn = $("#jobGo"); btn.disabled = true;
  try {
    if (f) {
      const fd = new FormData(); fd.append("file", f); fd.append("clips", n); fd.append("query", q);
      toast("Uploading the file…");
      const r = await fetch("/api/jobs/upload", { method: "POST", body: fd });
      if (!r.ok) throw new Error((await r.json()).detail || "Upload failed");
      $("#jobFile").value = ""; $("#jobUrl").readOnly = false;
    } else {
      const u = $("#jobUrl").value.trim();
      if (!/^https?:\/\//.test(u)) throw new Error(u ? "That isn't a video link. It should start with https://" : "Paste the video link in the top box, or choose a file.");
      await api("/api/jobs", "POST", { url: $("#jobUrl").value.trim(), clips: n, query: q });
    }
    $("#jobUrl").value = ""; $("#jobQuery").value = "";
    toast(q ? `Looking for "${q}". Clips will wait for you in Clips.`
            : "Added. A 3-hour video takes roughly 20–60 minutes. Clips will wait for you in Clips.");
  } catch (err) { toast(err.message, true); } finally { btn.disabled = false; }
  refresh();
});

$("#clipFilter").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  clipFilter = b.dataset.f;
  $$("#clipFilter button").forEach((x) => x.classList.toggle("on", x === b));
  $("#clipGrid").dataset.sig = ""; if (STATE) renderClips(STATE);
});

$("#pauseBtn").addEventListener("click", async () => {
  await api("/api/pause", "POST", { paused: !paused });
  toast(paused ? "Posting resumed." : "Posting paused. Clips keep being made.");
  refresh();
});

$("#clearHistory").addEventListener("click", async () => {
  if (!confirm("Clear the history list? Clips are kept.")) return;
  await api("/api/history/clear", "POST", {}); toast("History cleared."); refresh();
});

document.addEventListener("click", async (e) => {
  const t = e.target.closest("button[data-stop],button[data-cancel],button[data-approve],button[data-reject],button[data-post],button[data-show],button[data-forget],button[data-clearsource],button[data-save],button[data-edit-clip]");
  if (!t) return;
  try {
    if (t.dataset.stop) { await api("/api/streams/" + t.dataset.stop, "DELETE"); toast("Stopped."); }
    else if (t.dataset.cancel) { await api("/api/jobs/" + t.dataset.cancel, "DELETE"); toast("Cancelling…"); }
    else if (t.dataset.approve) { await api(`/api/clips/${t.dataset.approve}/approve`, "POST"); toast("Approved. It's in the posting schedule."); }
    else if (t.dataset.reject) { await api(`/api/clips/${t.dataset.reject}/reject`, "POST"); toast("Rejected."); }
    else if (t.dataset.post) {
      const [id, p] = t.dataset.post.split(":");
      if (t.dataset.self) {                  // you post it yourself: download it, and mark it done
        const a = document.createElement("a");
        a.href = `/media/clip/${id}.mp4?download=1`; a.download = ""; document.body.appendChild(a); a.click(); a.remove();
        await api(`/api/clips/${id}/post/${p}`, "POST");
        toast(`Downloading. Copy the title, description and hashtags from the card, then post it on ${PNAME[p]}.`);
      } else {
        t.disabled = true; t.textContent = "Posting…";
        await api(`/api/clips/${id}/post/${p}`, "POST"); toast(`Sending to ${PNAME[p]}…`);
      }
    } else if (t.dataset.show) {
      const [kind, id] = t.dataset.show.split(":");
      const src = kind === "job" ? STATE.jobs.find((j) => j.id === Number(id)) : STATE.streams.find((s) => s.id === Number(id));
      sourceFilter = { kind, id: Number(id), label: kind === "job" ? (src && src.title) || "this video" : (src && src.channel) || "this stream" };
      clipFilter = "all"; $$("#clipFilter button").forEach((x) => x.classList.toggle("on", x.dataset.f === "all"));
      location.hash = "#clips";
    } else if (t.dataset.forget) {
      const [kind, id] = t.dataset.forget.split(":");
      await api(`/api/history/${kind}/${id}`, "DELETE"); toast("Removed from history.");
    } else if ("clearsource" in t.dataset) { sourceFilter = null; }
    else if ("save" in t.dataset) { await saveSettings(t); return; }
    else if (t.dataset.editClip) { await openEditor(Number(t.dataset.editClip)); return; }
    $("#clipGrid").dataset.sig = "";
    refresh();
  } catch (err) { toast(err.message, true); }
});

document.addEventListener("change", (e) => {
  const sel = e.target.closest("select[data-fmt]");
  if (!sel) return;
  sel.closest(".dl").querySelectorAll("a[data-dl]").forEach((a) => {
    a.href = `/media/clip/${a.dataset.dl}.mp4?download=1&res=${a.dataset.res}&fmt=${sel.value}`;
  });
});

document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-dl]");
  if (!a) return;
  const sel = a.closest(".dl").querySelector("select");
  const fmt = sel ? sel.value : "9:16";
  if (fmt !== "9:16") toast(`Making the ${fmt} version. It downloads in about a minute, the next time it's instant.`);
  else if (a.dataset.res === "720") toast("Preparing the 720p file. The download starts in a few seconds.");
});

document.addEventListener("focusout", async (e) => {
  const t = e.target;
  if (t.dataset && t.dataset.edit) {
    const id = t.closest("[data-clip]").dataset.clip;
    try {
      await api("/api/clips/" + id, "PATCH", { [t.dataset.edit]: t.value });
      t.classList.add("saved"); setTimeout(() => t.classList.remove("saved"), 900);
      $("#clipGrid").dataset.sig = ""; refresh();
    } catch (err) { toast(err.message, true); }
  }
});

// ---------- settings ----------
function getPath(o, path) { return path.split(".").reduce((a, k) => (a == null ? a : a[k]), o); }
function setPath(o, path, v) {
  const ks = path.split("."); let cur = o;
  ks.slice(0, -1).forEach((k) => { cur[k] = cur[k] || {}; cur = cur[k]; });
  cur[ks[ks.length - 1]] = v;
}

async function loadSettings() {
  const s = await api("/api/settings");
  $$("[data-k]").forEach((el) => {
    const v = getPath(s, el.dataset.k);
    if (el.type === "checkbox") el.checked = !!v;
    else if (el.dataset.type === "list") el.value = (v || []).join(", ");
    else el.value = v == null ? "" : v;
  });
  $("#jobClips").value = s.vod_clips || 8;
  $("#metaAppId").value = s.meta.app_id || "";
  $("#metaSecret").value = s.meta.app_secret || "";
  $("#metaStatus").textContent = s.meta.page_id
    ? `Connected to ${s.meta.page_name}${s.meta.ig_username ? " and @" + s.meta.ig_username : " (no Instagram linked)"}`
    : "Not connected";
  $("#ytStatus").textContent = s.youtube.connected ? "Connected" : (s.youtube.client_saved ? "Client file saved, not connected" : "Not connected");
}

async function saveSettings(btn) {
  const patch = {};
  $$("[data-k]").forEach((el) => {
    let v;
    if (el.type === "checkbox") v = el.checked;
    else if (el.dataset.type === "list") v = el.value.split(",").map((x) => x.trim()).filter(Boolean);
    else if (el.type === "number") v = Number(el.value);
    else v = el.value;
    setPath(patch, el.dataset.k, v);
  });
  const msg = btn.parentElement.querySelector(".saveMsg");
  try {
    await api("/api/settings", "POST", patch);
    if (msg) { msg.className = "msg saveMsg"; msg.textContent = "Saved."; }
    toast("Settings saved."); await loadSettings(); refresh();
  } catch (err) { if (msg) { msg.className = "msg saveMsg err"; msg.textContent = err.message; } }
}

$("#metaConnect").addEventListener("click", async () => {
  const msg = $("#metaMsg");
  msg.className = "msg"; msg.textContent = "Connecting…";
  try {
    const r = await api("/api/meta/connect", "POST", {
      app_id: $("#metaAppId").value, app_secret: $("#metaSecret").value,
      user_token: $("#metaToken").value, page: $("#metaPage").value });
    msg.textContent = `Connected to ${r.page}, Instagram ${r.instagram}.`;
    $("#metaToken").value = ""; loadSettings(); refresh();
  } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
});

$("#ytSave").addEventListener("click", async () => {
  try { await api("/api/youtube/client", "POST", { json: $("#ytJson").value }); $("#ytJson").value = ""; toast("Client file saved. Now click Connect YouTube."); loadSettings(); }
  catch (err) { toast(err.message, true); }
});

// ---------- scheduling ----------
function platChecks(el, prefix) {
  const t = STATE ? STATE.today : {};
  el.innerHTML = PLATFORMS.map((p) => {
    const on = t[p] && t[p].enabled;
    const note = t[p] && t[p].mode === "export" ? " (you post)" : "";
    return `<label class="check"><input type="checkbox" data-${prefix}="${p}" ${on ? "checked" : ""}> ${PNAME[p]}${note}</label>`;
  }).join("");
}
function localInput(d) {
  const z = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
  return z.toISOString().slice(0, 16);
}
let schedClip = null;
document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-sched]");
  if (b) {
    schedClip = Number(b.dataset.sched);
    const d = new Date(Date.now() + 3600 * 1000); d.setMinutes(0, 0, 0);
    $("#schedAt").value = localInput(d); $("#schedMsg").textContent = "";
    platChecks($("#schedPlats"), "sp"); $("#schedDlg").showModal(); return;
  }
  const u = e.target.closest("button[data-unsched]");
  if (u) { await api(`/api/posts/${u.dataset.unsched}`, "DELETE"); toast("Schedule cancelled."); $("#clipGrid").dataset.sig = ""; refresh(); return; }
  if (e.target.closest("dialog.small-dlg [data-close]")) e.target.closest("dialog").close();
});
$("#schedOk").addEventListener("click", async () => {
  const plats = $$("#schedPlats input:checked").map((i) => i.dataset.sp);
  const at = new Date($("#schedAt").value).getTime() / 1000;
  try {
    const r = await api(`/api/clips/${schedClip}/schedule`, "POST", { at, platforms: plats });
    $("#schedDlg").close(); toast(`Scheduled for ${when(at)} on ${r.scheduled.map((p) => PNAME[p]).join(", ") || "nothing new"}.`);
    $("#clipGrid").dataset.sig = ""; refresh();
  } catch (err) { $("#schedMsg").className = "msg err"; $("#schedMsg").textContent = err.message; }
});
$("#planBtn").addEventListener("click", () => {
  const d = new Date(); d.setDate(d.getDate() + 1);
  $("#planStart").value = localInput(d).slice(0, 10); $("#planMsg").textContent = "";
  platChecks($("#planPlats"), "pp"); $("#planDlg").showModal();
});
$("#planOk").addEventListener("click", async () => {
  const plats = $$("#planPlats input:checked").map((i) => i.dataset.pp);
  const days = Math.max(1, Number($("#planDays").value) || 7);
  const times = $("#planTimes").value.split(",").map((x) => x.trim()).filter((x) => /^\d{1,2}:\d{2}$/.test(x));
  const [y, m, dd] = $("#planStart").value.split("-").map(Number);
  const slots = [];
  for (let i = 0; i < days; i++) for (const t of times) {
    const [hh, mm] = t.split(":").map(Number);
    slots.push(new Date(y, m - 1, dd + i, hh, mm).getTime() / 1000);
  }
  try {
    const r = await api("/api/schedule/plan", "POST", { slots, platforms: plats, include_review: $("#planReview").checked });
    $("#planDlg").close();
    toast(r.planned.length ? `Scheduled ${r.planned.length} clips, first one ${when(r.planned[0].at)}.`
      : "No unposted clips to schedule. Approve some clips first.", !r.planned.length);
    $("#clipGrid").dataset.sig = ""; refresh();
  } catch (err) { $("#planMsg").className = "msg err"; $("#planMsg").textContent = err.message; }
});

// ---------- dubbing ----------
let dubClip = null;
document.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-dub]");
  if (!b) return;
  dubClip = Number(b.dataset.dub); $("#dubMsg").textContent = ""; $("#dubDlg").showModal();
});
$("#dubOk").addEventListener("click", async () => {
  const b = $("#dubOk"); b.disabled = true;
  try {
    await api(`/api/clips/${dubClip}/dub`, "POST", { lang: $("#dubLang").value });
    $("#dubDlg").close(); toast("Dubbing started. The new clip appears under Needs you when it's ready.");
    $("#clipGrid").dataset.sig = ""; refresh();
  } catch (err) { $("#dubMsg").className = "msg err"; $("#dubMsg").textContent = err.message; }
  b.disabled = false;
});
$("#vsCheck").addEventListener("click", async () => {
  try {
    const r = await api("/api/dub/check");
    $("#vsStatus").textContent = r.models.length ? `Connected. Models: ${r.models.slice(0, 4).join(", ")}` : "Connected, but no speech model is installed yet";
  } catch (err) { $("#vsStatus").textContent = err.message; }
});

// ---------- clip editor ----------
const ED = { id: null, data: null, sel: null };
const edEl = $("#editor");

function edRender() {
  const d = ED.data;
  const cin = Number($("#edIn").value), cout = Number($("#edOut").value);
  const R = d.raw_duration || cout;
  $("#edSel").style.left = (cin / R * 100) + "%";
  $("#edSel").style.width = (Math.max(0, cout - cin) / R * 100) + "%";
  $("#edOrig").style.left = (d.in / R * 100) + "%";
  $("#edOrig").style.width = ((d.out - d.in) / R * 100) + "%";
  $("#edLen").textContent = `Clip length ${(cout - cin).toFixed(1)} s. You can extend up to ${d.in.toFixed(1)} s earlier and ${(R - d.out).toFixed(1)} s later than the original cut.`;
  $("#edWords").innerHTML = d.words.map((w, i) => {
    const out = w[0] < cin || w[0] >= cout;
    return `<button type="button" data-wi="${i}" class="${out ? "out" : ""} ${ED.sel === i ? "sel" : ""}" title="${w[0].toFixed(1)} s">${esc(w[2])}</button>`;
  }).join("") || '<span class="hint">No speech found in this clip.</span>';
}

async function openEditor(id) {
  try {
    const d = await api(`/api/clips/${id}/editor`);
    ED.id = id; ED.data = d; ED.sel = null;
    $("#edIn").value = d.in.toFixed(1); $("#edOut").value = d.out.toFixed(1);
    $("#edHook").value = d.hook; $("#edTitleIn").value = d.title; $("#edCaption").value = d.caption;
    $("#edStyle").value = d.style; $("#edLayout").value = ["auto", "fit", "fill"].includes(d.layout) ? d.layout : "auto";
    $("#edPunch").checked = d.punch_in !== false;
    $("#edTight").checked = d.tighten !== false;
    $$("[data-tg]").forEach((el) => { el.checked = !!d[el.dataset.tg]; });
    $("#edLog").innerHTML = (d.edit_log || []).map((x) => `<li>${esc(x)}</li>`).join("") || "<li>Re-render to see the edit log.</li>";
    $("#edPremiere").href = `/media/clip/${id}/premiere.zip`;
    $("#edAsk").value = ""; $("#edAskMsg").textContent = "";
    $("#edTitleOpts").innerHTML = ""; $("#edMsg").textContent = "";
    $("#edVideo").src = `/media/clip/${id}.mp4?v=${Date.now()}`;
    $("#edStatus").textContent = "This preview shows the clip as it is now. Save to re-render it with your changes.";
    edRender();
    edEl.showModal();
  } catch (err) { toast(err.message, true); }
}

function clampTrim() {
  const R = ED.data.raw_duration;
  let a = Math.max(0, Number($("#edIn").value) || 0), b = Math.min(R, Number($("#edOut").value) || R);
  if (b - a < 3) b = Math.min(R, a + 3);
  $("#edIn").value = a.toFixed(1); $("#edOut").value = b.toFixed(1);
  edRender();
}

edEl.addEventListener("click", async (e) => {
  const t = e.target;
  if (t.closest("[data-close]")) { edEl.close(); $("#edVideo").pause(); return; }
  const nudge = t.closest("[data-nudge]");
  if (nudge) {
    const [k, v] = nudge.dataset.nudge.split(":");
    const inp = k === "in" ? $("#edIn") : $("#edOut");
    inp.value = (Number(inp.value) + Number(v)).toFixed(1); clampTrim(); return;
  }
  const wb = t.closest("[data-wi]");
  if (wb) { ED.sel = Number(wb.dataset.wi); edRender(); return; }
  const tool = t.closest("[data-wt]");
  if (tool) {
    if (ED.sel == null) { $("#edMsg").textContent = "Click a word first."; return; }
    const w = ED.data.words[ED.sel];
    if (tool.dataset.wt === "start") $("#edIn").value = Math.max(0, w[0] - 0.15).toFixed(1);
    if (tool.dataset.wt === "end") $("#edOut").value = (w[1] + 0.4).toFixed(1);
    if (tool.dataset.wt === "edit") { const v = prompt("Fix the word", w[2]); if (v != null && v.trim()) w[2] = v.trim(); }
    if (tool.dataset.wt === "delete") { ED.data.words.splice(ED.sel, 1); ED.sel = null; }
    clampTrim(); return;
  }
  const opt = t.closest("[data-title-opt]");
  if (opt) { $("#edTitleIn").value = opt.textContent; return; }
});
$("#edIn").addEventListener("change", clampTrim);
$("#edOut").addEventListener("change", clampTrim);

$("#edMoreTitles").addEventListener("click", async () => {
  const b = $("#edMoreTitles"); b.disabled = true; b.textContent = "Thinking…";
  try {
    const r = await api(`/api/clips/${ED.id}/titles`, "POST", {});
    $("#edTitleOpts").innerHTML = r.titles.map((t) => `<button type="button" class="btn small ghost" data-title-opt>${esc(t)}</button>`).join("");
  } catch (err) { $("#edMsg").textContent = err.message; }
  b.disabled = false; b.textContent = "Suggest titles";
});

$("#edSave").addEventListener("click", async () => {
  try {
    await api(`/api/clips/${ED.id}/edit`, "POST", {
      in: Number($("#edIn").value), out: Number($("#edOut").value), words: ED.data.words,
      hook: $("#edHook").value, title: $("#edTitleIn").value, caption: $("#edCaption").value,
      style: $("#edStyle").value, layout: $("#edLayout").value, punch_in: $("#edPunch").checked, tighten: $("#edTight").checked,
      ...Object.fromEntries($$("[data-tg]").map((el) => [el.dataset.tg, el.checked])) });
    edEl.close(); $("#edVideo").pause();
    toast("Saved. The clip is re-rendering, it takes about a minute.");
    $("#clipGrid").dataset.sig = ""; refresh();
  } catch (err) { $("#edMsg").textContent = err.message; $("#edMsg").className = "msg err"; }
});

$("#edAskForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("#edAsk").value.trim();
  if (!text) return;
  const b = $("#edAskGo"), m = $("#edAskMsg");
  b.disabled = true; m.className = "hint"; m.textContent = "The AI editor is working on it…";
  try {
    const r = await api(`/api/clips/${ED.id}/instruct`, "POST", { text });
    if (!r.changed) { m.textContent = r.explain; return; }
    m.textContent = `${r.explain || "Done."} Re-rendering now; the clip updates in about a minute.`;
    $("#clipGrid").dataset.sig = ""; refresh();
  } catch (err) { m.className = "hint err"; m.textContent = err.message; }
  finally { b.disabled = false; }
});

// ---------- combine clips ----------
var combineMode = false;
var combinePick = [];
function updateCombineBar() {
  const bar = $("#combineBar");
  bar.hidden = !combineMode;
  $("#combineCount").textContent = combinePick.length
    ? `${combinePick.length} picked, in this order: ${combinePick.map((i) => "#" + i).join(" → ")}`
    : "Tick the clips to stitch, in the order they should play.";
  $("#combineGo").disabled = combinePick.length < 2;
  $("#combineBtn").classList.toggle("on", combineMode);
}
$("#combineBtn").addEventListener("click", () => {
  combineMode = !combineMode; combinePick.length = 0;
  $("#clipGrid").dataset.sig = ""; if (STATE) renderClips(STATE); updateCombineBar();
});
$("#combineCancel").addEventListener("click", () => $("#combineBtn").click());
$("#clipGrid").addEventListener("change", (e) => {
  const cb = e.target.closest("[data-pick]");
  if (!cb) return;
  const id = Number(cb.dataset.pick), i = combinePick.indexOf(id);
  if (cb.checked && i < 0) combinePick.push(id);
  if (!cb.checked && i >= 0) combinePick.splice(i, 1);
  updateCombineBar();
});
$("#combineGo").addEventListener("click", async () => {
  try {
    await api("/api/clips/combine", "POST", { ids: combinePick });
    toast("Stitching the clips into one Short. It appears in Needs you in a couple of minutes.");
    $("#combineBtn").click(); refresh();
  } catch (err) { toast(err.message, true); }
});

// ---------- brand logo ----------
function loadLogo() {
  const box = $("#logoPrev");
  const img = new Image();
  img.alt = "Your logo";
  img.onload = () => { box.innerHTML = ""; box.appendChild(img); };
  img.onerror = () => { box.innerHTML = "<span>No logo</span>"; };
  img.src = `/media/brand/logo?t=${Date.now()}`;
}
$("#logoFile").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  try {
    const r = await fetch("/api/brand/logo", { method: "POST", body: fd });
    if (!r.ok) throw new Error((await r.json()).detail || "Upload failed");
    toast("Logo saved. New renders show it."); loadLogo();
  } catch (err) { toast(err.message, true); }
  e.target.value = "";
});
$("#logoRemove").addEventListener("click", async () => {
  try { await api("/api/brand/logo", "DELETE"); toast("Logo removed."); loadLogo(); } catch (err) { toast(err.message, true); }
});
loadLogo();

// ---------- AI model test ----------
async function loadModels() {
  const box = $("#llmPick");
  try {
    const r = await api("/api/llm/models");
    $("#ollamaModels").innerHTML = r.models.map((m) => `<option value="${esc(m.name)}">`).join("");
    if (!r.models.length) { box.innerHTML = '<span class="hint">No models in Ollama yet.</span>'; return; }
    const big = r.models.filter((m) => m.name !== r.current).sort((a, b) => b.gb - a.gb)[0];
    box.innerHTML = r.models.map((m) => `<label class="check"><input type="checkbox" value="${esc(m.name)}"
      ${m.name === r.current || (big && m.name === big.name) ? "checked" : ""}> ${esc(m.name)}
      <span class="hint">${esc(m.params)} · ${m.gb} GB${m.name === r.current ? " · in use" : ""}</span></label>`).join("");
  } catch (err) { box.innerHTML = `<span class="hint err">${esc(err.message)}</span>`; }
}
$("#llmTestGo").addEventListener("click", async () => {
  const models = $$("#llmPick input:checked").map((i) => i.value).slice(0, 3);
  if (!models.length) { toast("Tick at least one model.", true); return; }
  const b = $("#llmTestGo"), m = $("#llmMsg");
  b.disabled = true; m.className = "msg"; m.textContent = `Testing ${models.length} model(s)… the first load of a big model can take a few minutes.`;
  try {
    const r = await api("/api/llm/test", "POST", { models });
    $("#llmOut").innerHTML = `<table class="tbl"><thead><tr><th>Model</th><th>Speed</th><th>Time per clip</th><th>Kept the payoff</th><th>Title it wrote</th><th></th></tr></thead><tbody>`
      + r.results.map((x) => x.error
        ? `<tr><th>${esc(x.model)}</th><td colspan="5" class="muted">${esc(x.error)}</td></tr>`
        : `<tr><th>${esc(x.model)}</th><td>${x.tokens_per_s ?? "–"} words/s</td><td>${x.judge_s} s</td>
           <td>${x.ok ? (x.keeps_payoff ? "Yes" : "No") : "Answer unusable"} <span class="muted">(${x.start}–${x.end} s, score ${x.score})</span></td>
           <td>${esc(x.title || "")}</td><td><button class="btn small" data-use-model="${esc(x.model)}">Use</button></td></tr>`).join("")
      + "</tbody></table>";
    m.textContent = "Done. The moment is at 35 s and the walk up ends around 52 s, so a good pick starts before 31 s and ends after 50 s.";
  } catch (err) { m.className = "msg err"; m.textContent = err.message; }
  finally { b.disabled = false; }
});
$("#llmOut").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-use-model]");
  if (!b) return;
  try { await api("/api/settings", "POST", { ollama_model: b.dataset.useModel }); toast(`Now using ${b.dataset.useModel}.`); loadSettings(); loadModels(); }
  catch (err) { toast(err.message, true); }
});
loadModels();

// ---------- game events ----------
async function loadTaught() {
  try {
    const r = await api("/api/game-events");
    $("#taughtList").innerHTML = r.events.length ? r.events.map((e) => `<div class="taught-item">
        <img src="/media/game-events/${esc(e.slug)}_0.jpg" alt="">
        <div><b>${esc(e.name)}</b><span class="hint">${e.samples} screenshot${e.samples === 1 ? "" : "s"}</span></div>
        <button class="btn small ghost" data-forget="${esc(e.slug)}">Remove</button></div>`).join("")
      : '<p class="hint">No event screens taught yet.</p>';
  } catch (err) { $("#taughtList").innerHTML = `<p class="hint err">${esc(err.message)}</p>`; }
}
$("#teachFile").addEventListener("change", (e) => {
  const f = e.target.files[0];
  e.target.parentElement.firstChild.textContent = f ? f.name.slice(0, 24) : "Choose screenshot";
});
$("#teachForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = $("#teachFile").files[0], name = $("#teachName").value.trim();
  if (!f || !name) { toast("Give the event a name and choose a screenshot.", true); return; }
  const fd = new FormData(); fd.append("name", name); fd.append("file", f);
  const b = $("#teachGo"); b.disabled = true;
  try {
    const r = await fetch("/api/game-events", { method: "POST", body: fd });
    if (!r.ok) throw new Error((await r.json()).detail || "Could not learn that screen");
    toast(`Learned "${name}". Add more screenshots of it to make it sharper.`);
    $("#teachFile").value = ""; $("#teachFile").parentElement.firstChild.textContent = "Choose screenshot";
    loadTaught();
  } catch (err) { toast(err.message, true); } finally { b.disabled = false; }
});
$("#taughtList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-forget]");
  if (!b) return;
  try { await api(`/api/game-events/${b.dataset.forget}`, "DELETE"); loadTaught(); } catch (err) { toast(err.message, true); }
});
loadTaught();

document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-clipnow]");
  if (!b) return;
  b.disabled = true;
  try {
    await api(`/api/streams/${b.dataset.clipnow}/clip`, "POST", { seconds: Number(b.dataset.secs) });
    toast(`Clipping the last ${b.textContent}. It appears in Clips in a minute or two.`);
  } catch (err) { toast(err.message, true); } finally { setTimeout(() => { b.disabled = false; }, 1500); }
});

// ---------- clip library search ----------
let searchTimer = null;
$("#clipSearch").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { clipQuery = e.target.value.trim(); if (STATE) renderClips(STATE); }, 200);
});
$("#vibeChips").addEventListener("click", (e) => {
  const b = e.target.closest("[data-vibe]");
  if (!b) return;
  vibeFilter = vibeFilter === b.dataset.vibe ? "" : b.dataset.vibe;
  $("#vibeChips").dataset.sig = ""; if (STATE) renderClips(STATE);
});
$("#dlShown").addEventListener("click", (e) => {
  if ($("#dlShown").getAttribute("href") === "#") { e.preventDefault(); toast("No finished clips in this view.", true); }
});

// ---------- Discord ----------
$("#discordTest").addEventListener("click", async () => {
  const inp = document.querySelector('[data-k="discord.webhook"]');
  try { await api("/api/discord/test", "POST", { webhook: inp.value }); toast("Test message sent. Check Discord."); }
  catch (err) { toast(err.message, true); }
});

// ---------- style presets ----------
async function loadPresets() {
  try {
    const r = await api("/api/presets");
    const names = Object.keys(r.presets);
    $("#presetList").innerHTML = names.length ? names.map((n) => `<div class="taught-item preset">
        <div><b>${esc(n)}</b><span class="hint">${esc((r.presets[n].values || {}).caption_style || "")} captions${(r.presets[n].values || {}).memes ? ", memes" : ""}</span></div>
        <input value="${esc((r.presets[n].channels || []).join(", "))}" placeholder="Streamers, e.g. IShowSpeed, Kai Cenat" data-preset-ch="${esc(n)}" aria-label="Streamers for ${esc(n)}">
        <button class="btn small" data-preset-save="${esc(n)}">Save streamers</button>
        <button class="btn small ghost" data-preset-del="${esc(n)}">Delete</button></div>`).join("")
      : '<p class="hint">No presets yet.</p>';
  } catch (err) { $("#presetList").innerHTML = `<p class="hint err">${esc(err.message)}</p>`; }
}
$("#presetForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("#presetName").value.trim();
  if (!name) return;
  try { await api("/api/presets", "POST", { name }); toast(`Saved "${name}". Now list the streamers it's for.`); $("#presetName").value = ""; loadPresets(); }
  catch (err) { toast(err.message, true); }
});
$("#presetList").addEventListener("click", async (e) => {
  const sv = e.target.closest("[data-preset-save]"), dl = e.target.closest("[data-preset-del]");
  try {
    if (sv) {
      const n = sv.dataset.presetSave;
      const inp = $$("[data-preset-ch]").find((i) => i.dataset.presetCh === n);
      await api(`/api/presets/${encodeURIComponent(n)}`, "PATCH", { channels: inp.value });
      toast("Saved. New clips from these streamers use this preset.");
    }
    if (dl) { await api(`/api/presets/${encodeURIComponent(dl.dataset.presetDel)}`, "DELETE"); loadPresets(); }
  } catch (err) { toast(err.message, true); }
});
loadPresets();

// ---------- montages ----------
function montParams() {
  return { topic: $("#mTopic").value.trim() || null, format: $("#mFormat").value, count: Number($("#mCount").value) || 5, days: Number($("#mDays").value),
    channel: $("#mChannel").value || null, vibe: $("#mVibe").value || null, order: $("#mOrder").value,
    title: $("#mTitle").value.trim() || null, intro: $("#mIntro").checked, outro: $("#mOutro").checked,
    transitions: $("#mTrans").checked, badges: $("#mBadges").checked, style: $("#mStyle").value };
}
async function loadMontageOpts() {
  try {
    const r = await api("/api/montage/channels");
    const keep = [$("#mChannel").value, $("#mVibe").value];
    $("#mChannel").innerHTML = '<option value="">Everyone</option>' + r.channels.map((c) =>
      `<option value="${esc(c.channel)}">${esc(c.channel)} (${c.n})</option>`).join("");
    $("#mVibe").innerHTML = '<option value="">Any</option>' + r.vibes.map((v) =>
      `<option value="${esc(v.vibe)}">${esc(v.vibe)} (${v.n})</option>`).join("");
    $("#mChannel").value = keep[0]; $("#mVibe").value = keep[1];
    const a = r.auto || {};
    $("#maOn").checked = !!a.enabled; $("#maDay").value = String(a.weekday ?? 6); $("#maHour").value = a.hour ?? 20;
    $("#maCount").value = a.count ?? 5; $("#maFormat").value = a.format || "9:16"; $("#maPer").checked = a.per_streamer !== false;
  } catch (err) { toast(err.message, true); }
}
$("#mFormat").addEventListener("change", () => { $("#mOutro").checked = $("#mFormat").value === "16:9"; });
$("#mPreview").addEventListener("click", async () => {
  try {
    const r = await api("/api/montage/preview", "POST", montParams());
    const fmtT = (t) => `${Math.floor(t / 60)}:${String(Math.round(t % 60)).padStart(2, "0")}`;
    $("#mPicks").innerHTML = r.clips.length ? `<p class="hint">${r.clips.length} clips, about ${fmtT(r.total)} long, in this order:</p>
      <div class="mont-picks">${r.clips.map((c, i) => `<div class="mont-pick"><img src="/media/thumb/${c.id}.jpg" alt="" loading="lazy">
        <div><b>${i + 1}. ${esc(c.title || "")}</b><span class="hint">${esc(c.channel || "")} · ${c.duration} s · strength ${c.rank}${c.vibe ? " · " + esc(c.vibe) : ""}</span></div></div>`).join("")}</div>`
      : '<p class="hint">No finished clips match. Widen the time range or pick "Everyone".</p>';
  } catch (err) { toast(err.message, true); }
});
$("#montForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const b = $("#mGo"); b.disabled = true;
  try {
    await api("/api/montage", "POST", montParams());
    $("#mMsg").textContent = "Making it now. It appears in Clips → Montages in a few minutes.";
    toast("Montage started.");
  } catch (err) { toast(err.message, true); } finally { b.disabled = false; }
});
$("#maSave").addEventListener("click", async () => {
  try {
    await api("/api/settings", "POST", { montage_auto: { enabled: $("#maOn").checked, weekday: Number($("#maDay").value),
      hour: Number($("#maHour").value) || 20, count: Number($("#maCount").value) || 5, format: $("#maFormat").value,
      per_streamer: $("#maPer").checked } });
    toast("Saved.");
  } catch (err) { toast(err.message, true); }
});

// ---------- campaigns ----------
const money = (x) => "$" + Number(x || 0).toFixed(2);
async function loadCampaigns() {
  try {
    const r = await api("/api/campaigns");
    $("#campList").innerHTML = r.campaigns.length ? r.campaigns.map((c) => `<article class="camp ${c.active ? "" : "off"}">
      <div class="camp-top"><div><b>${esc(c.name)}</b><span class="hint">${esc(c.streamer)}${c.rate ? ` · ${money(c.rate)} per 1,000 views` : ""}${c.ends_at ? ` · ends ${new Date(c.ends_at * 1000).toLocaleDateString()}` : ""}</span></div>
        <span class="spacer"></span>
        ${c.link ? `<a class="btn small" href="${esc(c.link)}" target="_blank" rel="noopener">Open campaign</a>` : ""}
        <button class="btn small ghost" data-camp-toggle="${c.id}" data-on="${c.active ? 0 : 1}">${c.active ? "Pause" : "Resume"}</button>
        <button class="btn small ghost" data-camp-del="${c.id}">Delete</button></div>
      <div class="camp-stats"><span><b>${c.made}</b> clips</span><span><b>${c.submitted_n}</b> submitted</span><span><b>${Number(c.views).toLocaleString()}</b> views on submitted</span><span>about <b>${money(c.earned)}</b> earned</span></div>
      ${c.tags ? `<p class="hint">Adds to every caption: ${esc(c.tags)}</p>` : ""}${c.rules ? `<p class="hint">Rules: ${esc(c.rules)}</p>` : ""}
      ${c.clips.length ? `<table class="tbl"><tbody>${c.clips.map((cl) => `<tr><td>${esc(cl.title || "Clip #" + cl.id)}</td>
        <td>${cl.posted.map((p) => p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(PNAME[p.platform] || p.platform)}</a>` : esc(PNAME[p.platform] || p.platform)).join(", ") || '<span class="muted">not posted</span>'}</td>
        <td>${Number(cl.views || 0).toLocaleString()} views</td>
        <td>${cl.submitted ? "Submitted ✓" : `<button class="btn small" data-submitted="${cl.id}">Mark submitted</button>`}</td></tr>`).join("")}</tbody></table>` : '<p class="hint">No clips yet. They appear as soon as this streamer gets clipped.</p>'}
    </article>`).join("") : '<p class="hint">No campaigns yet.</p>';
  } catch (err) { $("#campList").innerHTML = `<p class="hint err">${esc(err.message)}</p>`; }
}
$("#campForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/api/campaigns", "POST", { name: $("#cName").value, streamer: $("#cStreamer").value,
      link: $("#cLink").value, source_url: $("#cSource").value, rate: $("#cRate").value, ends: $("#cEnds").value,
      min_len: $("#cMin").value, max_len: $("#cMax").value, tags: $("#cTags").value, rules: $("#cRules").value });
    $("#cMsg").textContent = "Added. " + (r.note || "");
    $("#campForm").reset(); loadCampaigns();
  } catch (err) { toast(err.message, true); }
});
document.addEventListener("click", async (e) => {
  const sub = e.target.closest("[data-submitted]"), tg = e.target.closest("[data-camp-toggle]"), dl = e.target.closest("[data-camp-del]");
  try {
    if (sub) { await api(`/api/clips/${sub.dataset.submitted}/submitted`, "POST", { submitted: true }); toast("Marked as submitted."); refresh(); if (location.hash === "#campaigns") loadCampaigns(); }
    if (tg) { await api(`/api/campaigns/${tg.dataset.campToggle}`, "PATCH", { active: tg.dataset.on === "1" }); loadCampaigns(); }
    if (dl) { await api(`/api/campaigns/${dl.dataset.campDel}`, "DELETE"); loadCampaigns(); }
  } catch (err) { toast(err.message, true); }
});

// ---------- insights ----------
async function loadInsights() {
  try {
    const r = await api("/api/insights");
    const F = r.factors || {};
    const names = { vibe: "Mood", channel: "Streamer", length: "Length", platform: "Platform", hour: "Posting hour" };
    if (!r.posts || !Object.keys(F).length) {
      $("#insightsOut").innerHTML = `<p class="hint">Not enough results yet (${r.posts || 0} posted clips with views). Zippet starts learning after a few clips in each group have been up for 1.5 days.</p>`;
      return;
    }
    $("#insightsOut").innerHTML = Object.entries(F).map(([k, groups]) => `<h4 class="sub4">${names[k] || k}</h4>
      <table class="tbl"><tbody>${Object.entries(groups).sort((a, b) => b[1].mult - a[1].mult).map(([g, v]) =>
        `<tr><th>${esc(g)}</th><td>${v.avg_views.toLocaleString()} avg views</td><td>${v.n} clips</td><td><span class="pill ${v.mult >= 1 ? "p-ready" : "p-review"}">${v.mult >= 1 ? "+" : ""}${Math.round((v.mult - 1) * 100)}%</span></td></tr>`).join("")}</tbody></table>`).join("")
      + (r.tags && r.tags.length ? `<p class="hint">Your best hashtags: ${r.tags.map((t) => "#" + esc(t)).join(" ")}</p>` : "");
  } catch (err) { $("#insightsOut").innerHTML = `<p class="hint err">${esc(err.message)}</p>`; }
}

// ---------- caption translation copies ----------
(async () => {
  try {
    const r = await api("/api/sub-langs");
    $("#edLang").innerHTML = Object.entries(r.langs).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  } catch (e) { /* editor still works */ }
})();
$("#edTranslate").addEventListener("click", async () => {
  try {
    await api(`/api/clips/${ED.id}/translate`, "POST", { lang: $("#edLang").value });
    toast("Making the translated copy. It appears in Clips in a minute or two.");
  } catch (err) { toast(err.message, true); }
});

// ---------- YouTube channels ----------
async function loadYtAccounts() {
  try {
    const r = await api("/api/youtube/accounts");
    $("#ytAccounts").innerHTML = r.accounts.map((a) => `<div class="taught-item preset">
      <div><b>${esc(a.name)}</b><span class="hint">${a.connected ? "Connected" + (a.title ? ": " + esc(a.title) : "") : "Not connected"}</span></div>
      <input value="${esc(a.streamers.join(", "))}" placeholder="${a.name === "main" ? "Everything else" : "Streamers for this channel"}" data-yt-ch="${esc(a.name)}" aria-label="Streamers for ${esc(a.name)}">
      <button class="btn small" data-yt-save="${esc(a.name)}">Save</button>
      <a class="btn small ${a.connected ? "ghost" : "primary"}" href="/auth/youtube/start?account=${encodeURIComponent(a.name)}">${a.connected ? "Reconnect" : "Connect"}</a>
      ${a.name !== "main" ? `<button class="btn small ghost" data-yt-del="${esc(a.name)}">Remove</button>` : ""}</div>`).join("");
  } catch (e) { $("#ytAccounts").innerHTML = ""; }
}
$("#ytAccounts").addEventListener("click", async (e) => {
  const sv = e.target.closest("[data-yt-save]"), dl = e.target.closest("[data-yt-del]");
  try {
    if (sv) {
      const inp = $$("[data-yt-ch]").find((i) => i.dataset.ytCh === sv.dataset.ytSave);
      await api(`/api/youtube/accounts/${encodeURIComponent(sv.dataset.ytSave)}`, "PATCH", { streamers: inp.value });
      toast("Saved.");
    }
    if (dl) { await api(`/api/youtube/accounts/${encodeURIComponent(dl.dataset.ytDel)}`, "DELETE"); loadYtAccounts(); }
  } catch (err) { toast(err.message, true); }
});
$("#ytAddForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const n = $("#ytAddName").value.trim();
  if (n) location.href = `/auth/youtube/start?account=${encodeURIComponent(n)}`;
});
loadYtAccounts();

$("#clipStats").addEventListener("click", (e) => {
  const b = e.target.closest("[data-statf]");
  if (!b) return;
  const f = b.dataset.statf;
  const btn = $$("#clipFilter button").find((x) => x.dataset.f === f);
  if (btn) btn.click();
});

// ---------- copy kit ----------
document.addEventListener("input", (e) => {
  const t = e.target;
  if (t.matches && t.matches('.clip textarea[data-edit="title"]')) {
    const n = t.value.length, cnt = t.closest(".kit-field").querySelector(".kit-count");
    if (cnt) { cnt.textContent = `${n}/100`; cnt.classList.toggle("over", n > 100); }
  }
});
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (e) {
    const ta = document.createElement("textarea");           // http over Tailscale / old browsers
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0"; document.body.appendChild(ta);
    ta.select(); let ok = false; try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    ta.remove(); return ok;
  }
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const card = b.closest(".clip");
  const c = (STATE && STATE.clips.find((x) => x.id === Number(b.dataset.id))) || {};
  const title = card ? card.querySelector('[data-edit="title"]').value.trim() : (c.title || "");
  const cap = card ? card.querySelector('[data-edit="caption"]').value.trim() : (c.caption || "");
  const desc = [cap, c.desc_extra].filter(Boolean).join("\n\n");
  const tags = c.tag_line || "";
  const text = { title, desc, tags, all: [title, desc, tags].filter(Boolean).join("\n\n") }[b.dataset.copy] || "";
  if (!text) { toast("Nothing to copy yet.", true); return; }
  const ok = await copyText(text);
  const old = b.textContent;
  b.textContent = ok ? "Copied ✓" : "Couldn't copy"; b.classList.toggle("done", ok);
  setTimeout(() => { b.textContent = old; b.classList.remove("done"); }, 1400);
});

route();
// ---------- study ----------
var studyTimer = null;
const SETTING_NAMES = { vod_min_len: "Shortest clip", vod_max_len: "Longest clip", tighten_gap: "Cut silences longer than",
  tighten: "Jump-cut dead air", title_style: "Title style", sfx: "Sound effects", progress_bar: "Progress bar",
  punch_in: "Punch-in zoom", title_examples: "Title examples" };
function sv(v) { return Array.isArray(v) ? `${v.length} real titles` : (v === true ? "on" : v === false ? "off" : esc(v)); }
function verdict(theirs, ours, better) {
  if (theirs == null || ours == null) return "";
  const win = better === "lower" ? ours <= theirs : ours >= theirs;
  return `<span class="pill ${win ? "p-ready" : "p-review"}">${win ? "Zippet ahead" : "Behind"}</span>`;
}
function studyHtml(st) {
  if (!st || st.status === "idle") return '<p class="hint">Nothing studied yet. The links above are the Shorts you sent; press Study these. It runs on your laptop and takes a few minutes.</p>';
  let h = "";
  if (st.status === "running") h += `<p class="study-step"><span class="dot rec"></span>${esc(st.step || "Working")}…</p>`;
  if (st.status === "failed") h += `<p class="err-box">Study failed: ${esc(st.error)}</p>`;
  const P = st.profile || {}, O = (st.ours || {}).profile || {};
  if (P.count) {
    const rows = [
      ["Length (median)", P.duration_median + " s", O.duration_median != null ? O.duration_median + " s" : "–", ""],
      ["Typical range", `${P.duration_p25}–${P.duration_p75} s`, O.duration_p25 != null ? `${O.duration_p25}–${O.duration_p75} s` : "–", ""],
      ["Cuts per 10 s", P.cuts_per_10s, O.cuts_per_10s ?? "–", verdict(P.cuts_per_10s, O.cuts_per_10s, "higher")],
      ["Longest shot without a cut", P.longest_shot + " s", O.longest_shot != null ? O.longest_shot + " s" : "–", verdict(P.longest_shot, O.longest_shot, "lower")],
      ["Dead air", Math.round(P.dead_air * 100) + "%", O.dead_air != null ? Math.round(O.dead_air * 100) + "%" : "–", verdict(P.dead_air, O.dead_air, "lower")],
      ["Words in title", P.title_words, O.title_words ?? "–", ""],
      ["Titles with emojis", Math.round(P.emoji_share * 100) + "%", O.emoji_share != null ? Math.round(O.emoji_share * 100) + "%" : "–", verdict(P.emoji_share, O.emoji_share, "higher")],
    ];
    h += `<h2 class="sub">Them vs your clips</h2><table class="tbl"><thead><tr><th></th><th>Studied (${P.count})</th><th>Zippet (${(st.ours?.items || []).length})</th><th></th></tr></thead><tbody>`
      + rows.map((r) => `<tr><th>${r[0]}</th><td>${r[1]}</td><td>${r[2]}</td><td>${r[3]}</td></tr>`).join("") + "</tbody></table>";
    if (P.top_emojis?.length) h += `<p class="hint">Their favourite emojis: ${P.top_emojis.join(" ")} · median views ${fmtNum(P.views_median)}</p>`;
    const rec = st.recommend || {};
    if (Object.keys(rec).length) {
      h += `<div class="apply-box"><div><b>Tune Zippet to beat them</b><ul>`
        + Object.entries(rec).map(([k, v]) => `<li>${esc(SETTING_NAMES[k] || k)}: <b>${sv(v)}</b></li>`).join("")
        + `</ul></div><button class="btn primary" id="studyApply">Apply to my settings</button></div>`;
    }
  }
  const items = st.items || [];
  if (items.length) {
    h += `<h2 class="sub">Shorts studied</h2><table class="tbl"><thead><tr><th>Title</th><th>Views</th><th>Length</th><th>Cuts/10 s</th><th>Dead air</th></tr></thead><tbody>`
      + items.map((i) => i.error
        ? `<tr><td><a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.id)}</a></td><td colspan="4" class="muted">${esc(i.error)}</td></tr>`
        : `<tr><td><a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.title)}</a></td><td>${fmtNum(i.views)}</td><td>${i.duration} s</td><td>${i.cuts_per_10s}</td><td>${Math.round(i.dead_air * 100)}%</td></tr>`).join("")
      + "</tbody></table>";
  }
  return h;
}
async function loadStudy() {
  clearTimeout(studyTimer);
  let st;
  try { st = await api("/api/study"); } catch (e) { return; }
  $("#studyOut").innerHTML = studyHtml(st);
  const ap = $("#studyApply");
  if (ap) ap.onclick = async () => {
    ap.disabled = true;
    try { await api("/api/study/apply", "POST", {}); toast("Applied. New clips use the studied style."); loadSettings(); }
    catch (e) { toast(e.message, true); } finally { ap.disabled = false; }
  };
  if (st.status === "running" && location.hash === "#study") studyTimer = setTimeout(loadStudy, 3000);
}
$("#studyForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#studyGo"); btn.disabled = true;
  try {
    await api("/api/study", "POST", { urls: $("#studyUrls").value.split(/\s+/), per_channel: +$("#studyPer").value || 12 });
    toast("Studying… this takes a few minutes."); loadStudy();
  } catch (err) { toast(err.message, true); } finally { btn.disabled = false; }
});

loadSettings();
refresh();
setInterval(refresh, 3000);


// ---------- fresh montages (go online, clip, then montage) ----------
async function loadFresh() {
  try {
    const r = await api("/api/montage/fresh");
    $("#fList").innerHTML = r.items.map((f) => {
      const live = ["finding", "clipping", "montage"].includes(f.status);
      const what = `${esc(f.who || "")}, last ${Number(f.days) === 1 ? "day" : `${Number(f.days)} days`}${f.topic ? ` · ${esc(f.topic)}` : ""}`;
      const tail = f.status === "done" && f.montage_id
        ? `<a href="#clips" class="btn small" data-page-link="clips">Open in Clips</a>`
        : live ? `<button class="btn small" data-fresh-stop="${f.id}">Stop</button>` : "";
      const msg = f.status === "failed" ? (f.error || f.step) : f.step;
      return `<li class="fresh ${f.status}"><b>${what}</b><span>${esc(msg || "")}</span>${tail}</li>`;
    }).join("");
    if (r.items.some((f) => ["finding", "clipping", "montage"].includes(f.status))) setTimeout(loadFresh, 8000);
  } catch (e) { /* page not open yet */ }
}
$("#fGo").addEventListener("click", async () => {
  const who = $("#fWho").value.trim();
  if (!who) { $("#fMsg").textContent = "Type a streamer or paste their channel link."; return; }
  const b = $("#fGo"); b.disabled = true;
  try {
    await api("/api/montage/fresh", "POST", { ...montParams(), who, days: Number($("#fDays").value),
      clips_per_video: Number($("#fPer").value) || 6 });
    $("#fMsg").textContent = "Started. You can leave this page; the montage lands in Clips when it's done.";
    loadFresh();
  } catch (e) { $("#fMsg").textContent = e.message; }
  b.disabled = false;
});
document.addEventListener("click", async (e) => {
  const t = e.target.closest("button[data-fresh-stop]");
  if (!t) return;
  await api(`/api/montage/fresh/${t.dataset.freshStop}`, "DELETE");
  loadFresh();
});
loadFresh();
