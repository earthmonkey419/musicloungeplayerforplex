/*
 * MusicLounge Player -- personal queue persistence.
 *
 * Deliberately separate from player-bar.js, same reasoning as
 * play-history.js: the engine stays agnostic of this kind of
 * business logic. This script:
 *   1. On page load, fetches the last-saved queue and rehydrates
 *      MLPlayer with it (paused, not auto-playing).
 *   2. On every queue/track change, debounces a save back to the
 *      server so a refresh never loses your place again.
 *   3. Remembers the position within the current track in this browser,
 *      so pressing play after a reload carries on from there.
 *
 * Only included on Player's own pages (home, playlist detail) --
 * deliberately NOT on Room Mode (its queue is server-authoritative
 * and shared across devices already -- a completely different, and
 * already-correct, design) or /linked (a share recipient's own
 * temporary session, not the admin's personal queue to overwrite).
 */
(function () {
  let saveTimer = null;

  function saveQueueDebounced() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      const current = MLPlayer.getCurrent();
      fetch("/api/player/queue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          queue: MLPlayer.getQueue(),
          current_index: current ? current.index : -1,
        }),
      }).catch(() => {});
    }, 800);
  }

  MLPlayer.onChange(() => saveQueueDebounced());

  const POSITION_KEY = "mlplayer.position";
  const MIN_RESUME_SECONDS = 5;
  const SAVE_EVERY_SECONDS = 2;
  let latest = null;    // {key, position} as last heard from the player
  let written = null;   // same, as last stored

  function writePosition() {
    if (!latest || MLPlayer.getPendingResume() !== null) return;   // keep the saved spot until it's used
    try { localStorage.setItem(POSITION_KEY, JSON.stringify(latest)); written = latest; }
    catch (e) { /* storage unavailable -- resume is a convenience */ }
  }

  function savedPosition(track) {
    try {
      const saved = JSON.parse(localStorage.getItem(POSITION_KEY));
      if (saved && track && saved.key === String(track.rating_key) && saved.position >= MIN_RESUME_SECONDS) {
        return saved.position;
      }
    } catch (e) { /* nothing usable saved */ }
    return 0;
  }

  MLPlayer.onTimeUpdate(({ currentTime, track }) => {
    if (!track) return;
    latest = { key: String(track.rating_key), position: currentTime };
    if (!written || written.key !== latest.key || Math.abs(currentTime - written.position) >= SAVE_EVERY_SECONDS) {
      writePosition();
    }
  });
  MLPlayer.onChange(({ isPaused }) => { if (isPaused) writePosition(); });
  window.addEventListener("pagehide", writePosition);
  document.addEventListener("visibilitychange", () => { if (document.hidden) writePosition(); });

  fetch("/api/player/queue")
    .then(r => r.json())
    .then(data => {
      if (data && Array.isArray(data.queue) && data.queue.length > 0) {
        const i = data.current_index;
        const track = data.queue[i >= 0 && i < data.queue.length ? i : 0];
        MLPlayer.rehydrate(data, savedPosition(track));
      }
    })
    .catch(() => {});
})();
