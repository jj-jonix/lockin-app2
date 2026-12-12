// Hides YouTube's distraction UI during a session and turns autoplay off.
async function refresh() {
  let s;
  try { s = await chrome.runtime.sendMessage({ type: "state" }); } catch { return; }
  const on = !!(s && s.locked);
  document.documentElement.classList.toggle("lockin-on", on);
  if (on) {
    const auto = document.querySelector('.ytp-autonav-toggle-button[aria-checked="true"]');
    if (auto) auto.click();
  }
}
refresh();
setInterval(refresh, 10000);
document.addEventListener("yt-navigate-finish", refresh);
