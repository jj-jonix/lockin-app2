const q = new URLSearchParams(location.search);
document.getElementById("reason").textContent = q.get("r") || "";
document.getElementById("url").textContent = q.get("u") || "";
document.getElementById("close").onclick = () => chrome.runtime.sendMessage({ type: "close" });

const fmt = sec => {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0");
};
let st = null, offset = 0;
const load = () => chrome.runtime.sendMessage({ type: "state" }).then(s => {
  st = s; if (s && s.now) offset = s.now * 1000 - Date.now();
});
load(); setInterval(load, 15000);
setInterval(() => {
  const s = st && st.session;
  if (!s) return;
  const now = (Date.now() + offset) / 1000, el = now - s.phase_started;
  const h1 = document.querySelector("h1"), sub = document.getElementById("sub");
  if (s.phase === "break") {
    h1.textContent = "You're on a break.";
    sub.textContent = `${s.subject} starts again by itself when the break is over.`;
    document.getElementById("time").textContent = fmt(s.pomo.break_ends - now);
    return;
  }
  h1.textContent = "Not right now.";
  document.getElementById("time").textContent = el < s.target && s.mode !== "countup" ? fmt(s.target - el) : fmt(el);
  sub.textContent = el < s.target ? `${s.subject}. ${fmt(s.target - el)} until you can stop.` : `${s.subject}. Minimum done, stop from the dashboard when you're ready.`;
}, 500);
