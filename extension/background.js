// lockin browser extension: blocks everything that isn't on the session's allow list.
const DAEMON = "http://127.0.0.1:7777";
const BROWSER = navigator.userAgent.includes("Firefox") ? "firefox" : "chromium";

// ---------- session state (from the daemon, cached so killing the daemon doesn't free you)
let memo = null, memoAt = 0;

async function getState(fresh = false) {
  if (!fresh && memo && Date.now() - memoAt < 3000) return memo;
  let s;
  try {
    const r = await fetch(`${DAEMON}/api/status?lite=1&browser=${BROWSER}`, { cache: "no-store" });
    s = await r.json();
    await chrome.storage.local.set({ cached: s });
  } catch {
    // Daemon unreachable (killed?): keep enforcing the last known lock window
    // until the minimum would have been reached.
    const { cached } = await chrome.storage.local.get("cached");
    const now = Date.now() / 1000;
    const inWindow = cached && cached.session && cached.lock_from <= now && now < cached.lock_until;
    s = inWindow ? { ...cached, locked: true, offline: true } : { locked: false, offline: true };
  }
  memo = s; memoAt = Date.now();
  return s;
}

// ---------- rules
const hostIn = (host, list) => list.some(d => host === d || host.endsWith("." + d));
const isYouTube = h => hostIn(h, ["youtube.com", "youtu.be", "youtube-nocookie.com"]);

async function channelOf(vid) {
  const key = "ch_" + vid;
  const got = await chrome.storage.local.get(key);
  if (got[key]) return got[key];
  try {
    const watch = "https://www.youtube.com/watch?v=" + vid;
    const r = await fetch("https://www.youtube.com/oembed?format=json&url=" + encodeURIComponent(watch));
    if (!r.ok) return null;
    const m = ((await r.json()).author_url || "").match(/youtube\.com\/(@[^/?#]+|channel\/[^/?#]+)/);
    const id = m ? decodeURIComponent(m[1]).replace(/^channel\//, "").toLowerCase() : null;
    if (id) await chrome.storage.local.set({ [key]: id });
    return id;
  } catch { return null; }
}

async function checkYouTube(u, y) {
  if (y.mode === "off") return "YouTube is off in this profile.";
  if (u.hostname.startsWith("music.")) return "YouTube Music is blocked during sessions.";
  let path = u.pathname.replace(/\/+$/, "") || "/";
  let vid = null;
  const list = u.searchParams.get("list");
  if (u.hostname.endsWith("youtu.be")) { vid = path.slice(1).split("/")[0]; path = "/watch"; }

  if (path === "/") return "The YouTube homepage is a distraction feed. Search for the lecture or open it directly.";
  if (path.startsWith("/shorts")) return "Shorts are blocked.";
  if (path.startsWith("/feed/") && !["/feed/playlists", "/feed/library", "/feed/you", "/feed/history"].includes(path))
    return "YouTube feeds are blocked during sessions.";
  if (path === "/results") return y.search ? null : "YouTube search is off in this profile. Open your playlist directly.";
  if (y.mode !== "whitelist") return null; // "clean": any video is fine

  if (path === "/watch" || path.startsWith("/embed/") || path.startsWith("/live/")) {
    vid = vid || u.searchParams.get("v") || path.split("/")[2];
    if (list && y.playlists.includes(list)) return null;
    if (vid && y.videos.includes(vid)) return null;
    if (vid && y.channels.includes(await channelOf(vid))) return null;
    return "This video isn't from one of your allowed channels or playlists.";
  }
  if (path === "/playlist")
    return list && y.playlists.includes(list) ? null : "This playlist isn't on your list.";
  const ch = path.match(/^\/(@[^/]+|channel\/[^/]+)/);
  if (ch) {
    const id = decodeURIComponent(ch[1]).replace(/^channel\//, "").toLowerCase();
    return y.channels.includes(id) ? null : "This channel isn't on your list.";
  }
  return null; // account pages, sign-in, history etc.
}

// Returns null if allowed, otherwise a reason string.
async function check(urlStr, s) {
  let u;
  try { u = new URL(urlStr); } catch { return null; }
  if (!/^https?:$/.test(u.protocol)) return null;
  if (["127.0.0.1", "localhost"].includes(u.hostname)) return null;
  const r = s.rules;
  if (isYouTube(u.hostname)) return checkYouTube(u, r.youtube);
  if (hostIn(u.hostname, r.allow_sites)) return null;
  return `${u.hostname} isn't on your allow list for this session.`;
}

// ---------- enforcement
async function enforceTab(tabId, url, s) {
  s = s || await getState();
  if (!s.locked) return;
  const reason = await check(url, s);
  if (!reason) return;
  const page = chrome.runtime.getURL("blocked.html") + "?" + new URLSearchParams({ u: url, r: reason });
  chrome.tabs.update(tabId, { url: page }).catch(() => {});
  fetch(`${DAEMON}/api/block`, {
    method: "POST", headers: { "Content-Type": "application/json", "X-Lockin": "1" },
    body: JSON.stringify({ url }),
  }).catch(() => {});
}

async function sweep() {
  const s = await getState(true); // also acts as the heartbeat
  if (!s.locked) return;
  for (const t of await chrome.tabs.query({})) if (t.url) enforceTab(t.id, t.url, s);
}

chrome.tabs.onUpdated.addListener((tabId, info) => { if (info.url) enforceTab(tabId, info.url); });
chrome.alarms.create("lockin", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(a => { if (a.name === "lockin") sweep(); });
chrome.runtime.onStartup.addListener(sweep);
chrome.runtime.onInstalled.addListener(sweep);

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg.type === "state") { getState().then(reply); return true; }
  if (msg.type === "close" && sender.tab) chrome.tabs.remove(sender.tab.id);
});

if (typeof module !== "undefined") module.exports = { check }; // for tests
