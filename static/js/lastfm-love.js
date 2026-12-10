/*
 * MusicLounge Player -- Last.fm "love" heart.
 *
 * Drives the heart in the compact bar (#np-love, wide screens only)
 * and in the expanded Now Playing view (#npx-love). Only loaded when
 * Last.fm is configured and connected (see base.html), and the
 * buttons are only rendered on the admin's own player pages, never
 * on Room Mode or share pages.
 *
 * On each new track it asks the server whether the connected account
 * already loves it (track.getInfo userloved), so the heart starts in
 * the right state. A tap flips it straight away and sends track.love
 * or track.unlove; if Last.fm refuses, the heart flips back.
 */
(function () {
  const buttons = ["np-love", "npx-love"]
    .map((id) => document.getElementById(id))
    .filter(Boolean);
  if (!buttons.length || !window.MLPlayer) return;

  const lovedByKey = new Map(); // rating_key -> true/false, once known
  let currentKey = null;
  let busy = false;

  function currentTrack() {
    const cur = MLPlayer.getCurrent();
    return cur && cur.track ? cur.track : null;
  }

  function render() {
    const track = currentTrack();
    const key = track ? track.rating_key : null;
    const loved = key !== null && lovedByKey.get(key) === true;
    buttons.forEach((b) => {
      b.classList.toggle("is-loved", loved);
      b.setAttribute("aria-pressed", loved ? "true" : "false");
      b.title = loved ? "Loved on Last.fm (tap to unlove)" : "Love on Last.fm";
      b.disabled = !track;
    });
  }

  function lookup(track) {
    const key = track.rating_key;
    if (lovedByKey.has(key) || !track.artist || !track.title) return;
    const q = new URLSearchParams({ artist: track.artist, title: track.title });
    fetch(`/api/player/lastfm/loved?${q}`)
      .then((r) => r.json())
      .then((d) => {
        if (typeof d.loved === "boolean" && !lovedByKey.has(key)) {
          lovedByKey.set(key, d.loved);
          render();
        }
      })
      .catch(() => {});
  }

  function trackChanged(track) {
    const key = track ? track.rating_key : null;
    if (key === currentKey) return;
    currentKey = key;
    if (track) lookup(track);
  }

  function toggle(e) {
    e.stopPropagation();
    const track = currentTrack();
    if (!track || busy) return;
    const key = track.rating_key;
    const next = lovedByKey.get(key) !== true;
    lovedByKey.set(key, next);
    busy = true;
    render();
    fetch("/api/player/lastfm/love", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ artist: track.artist, title: track.title, loved: next }),
    })
      .then((r) => r.json())
      .then((d) => { if (!d || !d.ok) lovedByKey.set(key, !next); })
      .catch(() => { lovedByKey.set(key, !next); })
      .finally(() => { busy = false; render(); });
  }

  buttons.forEach((b) => b.addEventListener("click", toggle));

  MLPlayer.onChange(({ track }) => {
    trackChanged(track);
    render();
  });

  trackChanged(currentTrack());
  render();
})();
