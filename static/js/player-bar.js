/*
 * MusicLounge Player -- shared playback engine.
 *
 * This used to be Player's own thing while Room Mode and Share links
 * each ran their own separate, bespoke <audio> element and transport
 * JS -- three different audio implementations in one app. This is
 * the single shared one, used everywhere: Player, Playlists, Room
 * Mode's dashboard, and Share's /linked page.
 *
 * Public API:
 *   MLPlayer.playTrack(track)
 *   MLPlayer.playQueue(tracks, startIndex)
 *   MLPlayer.pause()
 *   MLPlayer.resume()
 *   MLPlayer.isPaused()
 *   MLPlayer.getCurrent()          -> {track, index, queueLength} | null
 *   MLPlayer.setShuffle(bool)
 *   MLPlayer.isShuffleOn()
 *   MLPlayer.getUpNext()           -> track that auto-plays next, or null
 *   MLPlayer.rehydrate(data, startAt)  restore a saved queue, paused;
 *                                     startAt (seconds) applies on play
 *   MLPlayer.getPendingResume()    -> that position while still unapplied
 *   MLPlayer.onChange(callback)    -> callback({track, index, isPaused})
 *                                     fires on every play/pause/track
 *                                     change, for pages with their own
 *                                     additional now-playing display
 *                                     (Room's big card, /linked's
 *                                     track-row highlighting) to stay
 *                                     in sync with the shared bar.
 *   MLPlayer.attemptAutoplay(track, onBlocked)
 *                                     Room-specific need: resuming
 *                                     playback on page load/poll
 *                                     without a fresh user gesture,
 *                                     which browsers may block. Calls
 *                                     onBlocked() if so, so the page
 *                                     can show a "tap to start" banner.
 *
 * Shuffle uses the same Fisher-Yates-queue-plus-history approach
 * proven in the original /linked player: a shuffled order is built
 * once, tracks are popped off it as they play, and a history stack
 * makes "previous" work correctly even while shuffled.
 *
 * Requires templates/partials/_now_playing_bar.html to be included
 * on the page before this script runs.
 */
window.MLPlayer = (function () {
  let audioEl = document.getElementById("audio-el"); // ACTIVE element; MLGapless swaps it on handoff
  const nowPlayingBar = document.getElementById("now-playing-bar");
  const npTitle = document.getElementById("np-title");
  const npArtist = document.getElementById("np-artist");
  const npAlbum = document.getElementById("np-album");
  const npArt = document.getElementById("np-art");
  const npPlayPause = document.getElementById("np-playpause");
  const npVolume = document.getElementById("np-volume");
  const npPrev = document.getElementById("np-prev");
  const npNext = document.getElementById("np-next");
  const npShuffle = document.getElementById("np-shuffle");

  let queue = [];
  let queueIndex = -1;
  let shuffleOn = false;
  let shuffleOrder = [];   // remaining shuffled indices, popped as played
  let shuffleHistory = []; // indices played while shuffled, for "prev"
  // Repeat: "off" | "all" | "one". Personal-queue feature only -- ignored
  // wherever the bar UI is page-hidden (Room Mode's queue is server-driven).
  let repeatMode = "off";
  try {
    const savedRepeat = localStorage.getItem("mlplayer.repeat");
    if (savedRepeat === "all" || savedRepeat === "one") repeatMode = savedRepeat;
  } catch (e) { /* storage unavailable -- default off */ }
  function repeatEffective() {
    return repeatMode !== "off" && !nowPlayingBar.classList.contains("now-playing-bar-page-hidden");
  }
  let resumeAt = null;        // seconds to jump to once a restored track is playing
  let notifiedPaused = true;  // paused state last sent to onChange listeners
  let changeListeners = [];
  let endedListeners = [];
  let timeUpdateListeners = [];

  // ---------------------------------------------------------------
  // Gapless handoff -- shared engine (static/js/gapless.js, MLGapless v2).
  // audioEl is the ACTIVE element; the engine re-points it via onSwap on
  // every handoff. If gapless.js failed to load, a minimal stand-in keeps
  // plain playback working (no preload, no early handoff): a missing
  // script must never take MLPlayer -- and with it every page -- down.
  // ---------------------------------------------------------------
  let upNext = null;          // Room Mode: track the SERVER says plays next (see setUpNext)
  // /linked only: once a share link expires, let the current track finish
  // but go no further (no preload, no auto-advance). See setStopAfterCurrent.
  let stopAfterCurrent = false;
  let pendingBlocked = null;  // Room Mode: current attemptAutoplay's onBlocked callback

  function peekNextIndex() {
    // What goNext() WOULD pick, without mutating shuffle state.
    // -1 = unknown (end of queue, or shuffle about to rebuild).
    if (queueIndex === -1) return -1;
    const rep = repeatEffective() ? repeatMode : "off";
    if (rep === "one") return queueIndex;
    if (shuffleOn) {
      if (shuffleOrder.length) return shuffleOrder[0];
      // End of a shuffle pass: with repeat-all (or on pages with the bar
      // hidden, where shuffle always loops), build the next pass now so the
      // preload and "up next" have a real target.
      const loops = rep === "all" || nowPlayingBar.classList.contains("now-playing-bar-page-hidden");
      if (loops && queue.length > 1) {
        rebuildShuffleOrder();
        return shuffleOrder.length ? shuffleOrder[0] : -1;
      }
      return -1;
    }
    if (queueIndex + 1 < queue.length) return queueIndex + 1;
    return rep === "all" && queue.length > 0 ? 0 : -1;
  }

  function peekNextRef() {
    if (stopAfterCurrent) return null;   // nothing preloads, so nothing hands off early
    const i = peekNextIndex();
    if (i !== -1 && queue[i]) return queue[i].rating_key;
    return upNext ? upNext.rating_key : null;
  }

  const gapless = (function () {
    try {
      if (window.MLGapless) {
        return MLGapless.create({
          audio: audioEl,
          urlFor: ref => `/stream/${ref}`,
          nextRef: peekNextRef,
          onSwap: el => { audioEl = el; },
          onBlocked: () => { if (pendingBlocked) pendingBlocked(); },
        });
      }
    } catch (e) {
      console.error("MLPlayer: gapless engine failed to start (non-fatal), using plain playback:", e);
    }
    return {
      on: (type, fn) => audioEl.addEventListener(type, fn),
      start: ref => { audioEl.src = `/stream/${ref}`; audioEl.play().catch(() => { if (pendingBlocked) pendingBlocked(); }); },
      refresh: () => {},
    };
  })();

  function getUpNext() {
    // The track that will auto-play after this one, or null if none will.
    if (stopAfterCurrent || queueIndex === -1) return null;
    const i = peekNextIndex();
    return i !== -1 && queue[i] ? queue[i] : upNext;
  }

  function setStopAfterCurrent(on) {
    stopAfterCurrent = !!on;
    gapless.refresh();
  }

  function setUpNext(track) {
    // Room Mode: the dashboard tells the engine which track the server
    // will promote next (head of the room queue), so it can be preloaded
    // and handed off to gaplessly. Pass null when nothing is queued.
    upNext = track || null;
    gapless.refresh();
  }

  function notifyChange(isRehydration) {
    const current = getCurrent();
    notifiedPaused = audioEl.paused;
    changeListeners.forEach(cb => {
      try { cb({ track: current ? current.track : null, index: queueIndex, isPaused: audioEl.paused, isRehydration: !!isRehydration }); }
      catch (e) { console.error("MLPlayer onChange listener error:", e); }
    });
  }

  function updateNavButtons() {
    gapless.refresh();   // queue/shuffle state just changed; re-aim the preload
    if (shuffleOn) {
      // With shuffle on, "next" is valid whenever there's more queue left
      // (or it can reshuffle once exhausted) -- not simply index-based.
      // "prev" is valid whenever something is loaded: with no history to
      // go back to it restarts the current track.
      npPrev.disabled = queueIndex === -1;
      npNext.disabled = queue.length <= 1;
    } else {
      npPrev.disabled = queueIndex === -1;   // on the first track, "prev" restarts it
      npNext.disabled = queueIndex >= queue.length - 1 && !(repeatEffective() && repeatMode === "all");
    }
  }

  function renderNowPlaying(track, isPlayingIcon) {
    nowPlayingBar.hidden = false;
    npTitle.textContent = track.title;
    npArtist.textContent = track.artist;
    if (npAlbum) {
      npAlbum.textContent = track.album || "";
      npAlbum.hidden = !track.album;
    }
    npArt.src = `/art/${track.rating_key}?w=128`;
    npPlayPause.classList.toggle("is-playing", isPlayingIcon !== false);
    updateMediaSessionMetadata(track);
    updateMediaSessionPlaybackState();
  }

  function updateMediaSessionMetadata(track) {
    // Feeds the OS-level media surfaces -- CarPlay, lock screen,
    // Bluetooth car displays, Control Center -- with real track info.
    // Without this, those surfaces fall back to guessing from
    // whatever scraps are available (often showing "No Artist Info"
    // and a garbled title, which is exactly what CarPlay showed
    // before this existed).
    //
    // Wrapped in try/catch deliberately: this runs synchronously
    // inside renderNowPlaying(), which itself runs inside playAt()
    // BEFORE updateNavButtons()/notifyChange(). An uncaught exception
    // here -- on some browser/OS combination that behaves differently
    // than tested against -- would silently abort the rest of
    // playAt(), breaking the whole UI-update chain (play/pause icon,
    // art, track highlighting) even though audio.play() already
    // started. Peripheral CarPlay-support code should never be able
    // to break core playback UI.
    if (!("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: track.title || "",
        artist: track.artist || "",
        album: track.album || "",
        artwork: [{ src: `/art/${track.rating_key}`, sizes: "512x512", type: "image/jpeg" }],
      });
    } catch (e) {
      console.error("MLPlayer: MediaSession metadata update failed (non-fatal):", e);
    }
  }

  function updateMediaSessionPlaybackState() {
    if (!("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.playbackState = audioEl.paused ? "paused" : "playing";
    } catch (e) {
      console.error("MLPlayer: MediaSession playbackState update failed (non-fatal):", e);
    }
  }

  function rebuildShuffleOrder() {
    shuffleOrder = queue.map((_, i) => i).filter(i => i !== queueIndex);
    for (let i = shuffleOrder.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [shuffleOrder[i], shuffleOrder[j]] = [shuffleOrder[j], shuffleOrder[i]];
    }
  }

  function playAt(index, fromShuffleAdvance) {
    if (index < 0 || index >= queue.length) return;

    if (shuffleOn && !fromShuffleAdvance) {
      if (queueIndex !== -1) shuffleHistory.push(queueIndex);
      const pos = shuffleOrder.indexOf(index);
      if (pos !== -1) shuffleOrder.splice(pos, 1);
    }

    queueIndex = index;
    resumeAt = null;
    const track = queue[queueIndex];
    gapless.start(track.rating_key);
    renderNowPlaying(track);
    updateNavButtons();
    notifyChange();
  }

  function playQueue(tracks, startIndex) {
    queue = tracks.slice();
    shuffleHistory = [];
    if (shuffleOn) rebuildShuffleOrder();
    playAt(startIndex || 0);
  }

  function enqueue(track) {
    // Appends without interrupting whatever's currently playing --
    // distinct from playQueue()/playTrack(), which replace the queue
    // and start playback immediately. If nothing is loaded at all
    // (fresh page, nothing played yet), there's nothing to append
    // to -- just start playing it instead of silently doing nothing.
    queue.push(track);
    if (shuffleOn) shuffleOrder.push(queue.length - 1);
    if (queueIndex === -1) {
      playAt(queue.length - 1, true);
    } else {
      updateNavButtons();
    }
  }

  function playNext(tracks) {
    // Inserts right after the currently playing track, so it plays
    // NEXT -- distinct from enqueue(), which appends to the end of
    // the queue. If nothing is currently playing, there's nothing
    // meaningful to insert "after" -- just start playing these tracks
    // now, same fallback enqueue() already uses.
    if (queueIndex === -1) {
      playQueue(tracks, 0);
      return;
    }
    queue.splice(queueIndex + 1, 0, ...tracks);
    if (shuffleOn) {
      // Shift existing shuffle-state indices that pointed past the
      // insertion point, then place the newly-inserted tracks'
      // indices at the FRONT of the remaining shuffle order -- so
      // shuffle mode still honors "play next" rather than scattering
      // them randomly. Same documented v1-limitation spirit as
      // reorderQueue()'s own shuffle handling: correct for the common
      // case, not claiming perfection for every edge case shuffle
      // state could be in.
      shuffleOrder = shuffleOrder.map(i => i > queueIndex ? i + tracks.length : i);
      shuffleHistory = shuffleHistory.map(i => i > queueIndex ? i + tracks.length : i);
      const newIndices = tracks.map((_, i) => queueIndex + 1 + i);
      shuffleOrder = newIndices.concat(shuffleOrder);
    }
    updateNavButtons();
    notifyChange();
  }

  function playTrack(track) {
    playQueue([track], 0);
  }

  function jumpTo(index) {
    // Manual selection from the queue view -- goes through the normal
    // playAt() path (pushes shuffle history, removes from shuffle
    // order) rather than the "fromShuffleAdvance" shortcut, since this
    // is a deliberate pick, not an automatic advance.
    playAt(index);
  }

  function removeFromQueue(index) {
    if (index < 0 || index >= queue.length) return;
    const wasCurrent = index === queueIndex;

    queue.splice(index, 1);
    // Shuffle bookkeeping: drop the removed index, shift anything
    // after it down by one so the remaining indices still point at
    // the right tracks post-splice.
    shuffleOrder = shuffleOrder.filter(i => i !== index).map(i => i > index ? i - 1 : i);
    shuffleHistory = shuffleHistory.filter(i => i !== index).map(i => i > index ? i - 1 : i);

    if (wasCurrent) {
      if (queue.length === 0) {
        queueIndex = -1;
        audioEl.pause();
        audioEl.removeAttribute("src");
        nowPlayingBar.hidden = true;
        notifyChange();
      } else {
        // Whatever now occupies this same position is the natural
        // "next" track -- advance into it. Clamp in case the removed
        // track was the last one in the queue.
        playAt(Math.min(index, queue.length - 1), true);
      }
    } else {
      if (index < queueIndex) queueIndex -= 1;
      updateNavButtons();
      notifyChange();
    }
  }

  function clearQueue() {
    // Same "nothing left to play" end-state as removeFromQueue()
    // hitting zero, just reachable directly without removing one at
    // a time. Also clears the OS-level media session -- otherwise
    // CarPlay/lock-screen would keep showing a stale "now playing"
    // card for a track that's no longer actually loaded.
    queue = [];
    queueIndex = -1;
    resumeAt = null;
    shuffleOrder = [];
    shuffleHistory = [];
    audioEl.pause();
    audioEl.removeAttribute("src");
    nowPlayingBar.hidden = true;
    if ("mediaSession" in navigator) {
      navigator.mediaSession.metadata = null;
      navigator.mediaSession.playbackState = "none";
    }
    notifyChange();
  }

  function reorderQueue(fromIndex, toIndex) {
    if (fromIndex === toIndex || fromIndex < 0 || fromIndex >= queue.length) return;
    toIndex = Math.max(0, Math.min(toIndex, queue.length - 1));

    const [moved] = queue.splice(fromIndex, 1);
    queue.splice(toIndex, 0, moved);

    // Keep queueIndex pointing at the same TRACK (the one actually
    // playing), not the same numeric slot, as things shift around it.
    // NOTE: shuffleOrder/shuffleHistory are deliberately NOT remapped
    // here -- reordering while shuffled may leave the remaining
    // shuffle order slightly stale (pointing at a still-valid but not
    // perfectly repositioned set of upcoming tracks). Acceptable v1
    // limitation: it can't point at the wrong track or crash, worst
    // case is a slightly different remaining shuffle order than a
    // full rebuild would produce.
    if (queueIndex === fromIndex) {
      queueIndex = toIndex;
    } else if (fromIndex < queueIndex && toIndex >= queueIndex) {
      queueIndex -= 1;
    } else if (fromIndex > queueIndex && toIndex <= queueIndex) {
      queueIndex += 1;
    }

    updateNavButtons();
    notifyChange();
  }

  // `auto === true` means a natural end-of-track advance (from the ended
  // handler). The Next button always passes nothing, so under repeat-one it
  // still moves on to the next track instead of replaying.
  function goNext(auto) {
    if (auto === true && repeatEffective() && repeatMode === "one" && queueIndex !== -1) {
      playAt(queueIndex, true);   // replay current; true = don't touch shuffle history
      return;
    }
    if (shuffleOn) {
      if (queueIndex !== -1) shuffleHistory.push(queueIndex);
      if (shuffleOrder.length === 0) {
        rebuildShuffleOrder();
        if (shuffleOrder.length === 0) return;
      }
      const next = shuffleOrder.shift();
      playAt(next, true);
    } else {
      let n = queueIndex + 1;
      if (n >= queue.length) {
        if (repeatEffective() && repeatMode === "all" && queue.length > 0) n = 0;
        else return;
      }
      playAt(n);
    }
  }

  function renderRepeat() {
    [document.getElementById("np-repeat"), document.getElementById("npx-repeat")].forEach(btn => {
      if (!btn) return;
      btn.classList.toggle("np-shuffle-on", repeatMode !== "off");   // same mint "on" colour as shuffle
      btn.classList.toggle("np-repeat-one", repeatMode === "one");
      btn.title = repeatMode === "all" ? "Repeat: all" : repeatMode === "one" ? "Repeat: one" : "Repeat: off";
      btn.setAttribute("aria-pressed", repeatMode === "off" ? "false" : "true");
    });
  }

  function setRepeat(mode) {
    repeatMode = (mode === "all" || mode === "one") ? mode : "off";
    try { localStorage.setItem("mlplayer.repeat", repeatMode); } catch (e) { /* non-fatal */ }
    renderRepeat();
    updateNavButtons();   // re-aims the gapless preload for the new mode
  }

  function cycleRepeat() {
    setRepeat(repeatMode === "off" ? "all" : repeatMode === "all" ? "one" : "off");
  }

  function goPrev() {
    // Standard transport behavior (car stereos, lock screen, Plexamp): more
    // than a few seconds in -- or with nothing earlier to go back to --
    // "previous" restarts the current track; only near the start does it go
    // to the previous one. Also what CarPlay/lock-screen "previoustrack" gets.
    const PREV_RESTART_AFTER_S = 3;
    const nothingEarlier = shuffleOn ? shuffleHistory.length === 0 : queueIndex <= 0;
    if (queueIndex !== -1 && (audioEl.currentTime > PREV_RESTART_AFTER_S || nothingEarlier)) {
      resumeAt = null;
      audioEl.currentTime = 0;
      return;
    }
    if (shuffleOn) {
      if (shuffleHistory.length > 0) {
        const prev = shuffleHistory.pop();
        playAt(prev, true);
      }
    } else {
      playAt(queueIndex - 1);
    }
  }

  function setShuffle(on) {
    shuffleOn = on;
    if (npShuffle) npShuffle.classList.toggle("np-shuffle-on", shuffleOn);
    if (shuffleOn) {
      shuffleHistory = [];
      rebuildShuffleOrder();
    }
    updateNavButtons();
    notifyChange();   // queue view re-renders in the new (shuffled/unshuffled) order
  }

  function getDisplayOrder() {
    // Real queue indices in the order the Queue modal should show them:
    // played (shuffle history), current, upcoming (shuffleOrder), then
    // any stragglers. Unshuffled = plain queue order.
    const all = queue.map((_, i) => i);
    if (!shuffleOn || queueIndex === -1) return all;
    const seen = new Set();
    const out = [];
    const add = (i) => {
      if (i >= 0 && i < queue.length && !seen.has(i)) { seen.add(i); out.push(i); }
    };
    shuffleHistory.filter(i => i !== queueIndex).forEach(add);
    add(queueIndex);
    shuffleOrder.forEach(add);
    all.forEach(add);
    return out;
  }

  function getCurrent() {
    if (queueIndex === -1 || !queue[queueIndex]) return null;
    return { track: queue[queueIndex], index: queueIndex, queueLength: queue.length };
  }

  function getQueue() {
    return queue.slice();
  }

  function rehydrate(data, startAt) {
    // Restores a previously-saved queue (see static/js/player-queue-sync.js)
    // without auto-playing -- avoids autoplay-blocked issues entirely,
    // and avoids surprising audio starting the moment a page loads.
    // The track loads and shows in the bar, paused, ready for the
    // user's own tap to resume.
    //
    // notifyChange(true) marks this as a rehydration, not a genuine
    // new track start -- lastfm-scrobble.js and similar consumers use
    // this to avoid re-sending "now playing"/re-scrobbling a track
    // that was already playing before navigation, which previously
    // caused duplicate now-playing updates and inconsistent-looking
    // scrobbles whenever the admin navigated between Player pages
    // mid-track.
    if (!data || !Array.isArray(data.queue) || data.queue.length === 0) return;
    queue = data.queue.slice();
    const idx = data.current_index;
    queueIndex = (typeof idx === "number" && idx >= 0 && idx < queue.length) ? idx : 0;
    const track = queue[queueIndex];
    resumeAt = startAt > 0 ? startAt : null;
    audioEl.src = `/stream/${track.rating_key}`;
    renderNowPlaying(track, false);
    updateNavButtons();
    notifyChange(true);
  }

  npPlayPause.addEventListener("click", () => {
    if (audioEl.paused) { audioEl.play(); npPlayPause.classList.add("is-playing"); }
    else { audioEl.pause(); npPlayPause.classList.remove("is-playing"); }
    updateMediaSessionPlaybackState();
    notifyChange();
  });

  npPrev.addEventListener("click", goPrev);
  npNext.addEventListener("click", () => goNext());
  if (npShuffle) npShuffle.addEventListener("click", () => setShuffle(!shuffleOn));
  ["np-repeat", "npx-repeat"].forEach(id => {
    const b = document.getElementById(id);
    if (b) b.addEventListener("click", cycleRepeat);
  });
  renderRepeat();

  if ("mediaSession" in navigator) {
    // Lets CarPlay/lock-screen/Bluetooth car displays' own transport
    // controls actually drive playback here, same as the in-page
    // buttons already do.
    //
    // Each call is wrapped individually and deliberately: this is
    // TOP-LEVEL code that runs immediately when this IIFE first
    // executes, BEFORE the final `return {...}` at the bottom of the
    // file. If any single setActionHandler call throws -- real
    // browsers have historically had inconsistent Media Session
    // support, and an unrecognized/unsupported action name can throw
    // on some implementations rather than being silently ignored as
    // the spec intends -- an uncaught exception here would abort the
    // rest of this IIFE entirely, meaning window.MLPlayer would never
    // get assigned AT ALL. Every page using MLPlayer (Player, Room,
    // /linked, everywhere) would break completely, not just this one
    // feature -- a far bigger blast radius than a single broken
    // OS-level control. Wrapping each individually also means one
    // genuinely unsupported action doesn't prevent the other four
    // from registering successfully.
    const mediaSessionActions = [
      ["play", () => resume()],
      ["pause", () => pause()],
      ["previoustrack", () => goPrev()],
      ["nexttrack", () => goNext()],
      ["seekto", (details) => { if (typeof details.seekTime === "number") seekTo(details.seekTime); }],
    ];
    mediaSessionActions.forEach(([action, handler]) => {
      try {
        navigator.mediaSession.setActionHandler(action, handler);
      } catch (e) {
        console.error(`MLPlayer: could not register MediaSession action "${action}" (non-fatal):`, e);
      }
    });
  }

  npVolume.addEventListener("input", () => { audioEl.volume = npVolume.value / 100; });
  audioEl.volume = npVolume.value / 100;

  gapless.on("ended", () => {
    // Internal auto-advance for local-queue usage (Player, Playlists,
    // /linked). Room Mode's "queue" is server-authoritative, not a
    // local array -- attemptAutoplay() always sets a one-track queue,
    // so this is naturally a no-op there (nothing to advance to).
    const repEnd = repeatEffective() ? repeatMode : "off";
    // Shuffle's stop-after-one-pass only applies where repeat exists; on pages
    // with the bar hidden (/linked, Room Mode) shuffle keeps looping as before.
    const repeatAvailable = !nowPlayingBar.classList.contains("now-playing-bar-page-hidden");
    const atEnd = shuffleOn ? (repeatAvailable && shuffleOrder.length === 0) : queueIndex >= queue.length - 1;
    if (stopAfterCurrent) {
      // Share link expired mid-track: this was the last one. Same end-state
      // as running off the end of the queue.
      npPlayPause.classList.remove("is-playing");
      updateMediaSessionPlaybackState();
      notifyChange();
    } else if (repEnd !== "off" || !atEnd) {
      goNext(true);
    } else {
      npPlayPause.classList.remove("is-playing");
      updateMediaSessionPlaybackState();
      notifyChange();
    }
    // Separate hook for pages that need to react to natural
    // end-of-track regardless of local queue state -- Room Mode uses
    // this to ask the server for the next track.
    endedListeners.forEach(cb => {
      try { cb(); } catch (e) { console.error("MLPlayer onEnded listener error:", e); }
    });
  });

  // The system can pause or resume audio on its own (a call, Siri, another
  // app, headphones unplugged). Make the buttons, lock screen and listeners
  // follow what the audio element is really doing. Deferred one tick so that
  // track changes, which pause and play in passing, have settled.
  function syncWithAudio() {
    setTimeout(() => {
      if (queueIndex === -1 || audioEl.ended) return;   // end of track belongs to "ended"
      npPlayPause.classList.toggle("is-playing", !audioEl.paused);
      updateMediaSessionPlaybackState();
      if (audioEl.paused !== notifiedPaused) notifyChange();
    }, 0);
  }
  gapless.on("pause", syncWithAudio);
  gapless.on("playing", syncWithAudio);

  function applyResume() {
    // Only once audio is really advancing. Seeking while the track's details
    // are still loading can freeze the progress bar and block further seeks
    // on iOS (WebKit bug 261512).
    if (resumeAt === null || audioEl.paused || !(audioEl.currentTime > 0)) return;
    const duration = audioEl.duration;
    if (!duration || !isFinite(duration)) return;
    const target = resumeAt;
    resumeAt = null;
    if (target < duration - 10) audioEl.currentTime = target;   // nearly over: just start again
  }

  gapless.on("timeupdate", () => {
    applyResume();
    const current = getCurrent();
    if ("mediaSession" in navigator && "setPositionState" in navigator.mediaSession) {
      const duration = audioEl.duration;
      if (duration && isFinite(duration) && duration > 0) {
        try {
          navigator.mediaSession.setPositionState({
            duration: duration,
            playbackRate: audioEl.playbackRate || 1,
            position: Math.min(audioEl.currentTime, duration),
          });
        } catch (e) { /* invalid state (e.g. mid-track-swap) -- safe to skip a frame */ }
      }
    }
    timeUpdateListeners.forEach(cb => {
      try {
        cb({
          currentTime: audioEl.currentTime,
          duration: audioEl.duration || 0,
          track: current ? current.track : null,
        });
      } catch (e) { console.error("MLPlayer onTimeUpdate listener error:", e); }
    });
  });

  function pause() { audioEl.pause(); npPlayPause.classList.remove("is-playing"); updateMediaSessionPlaybackState(); notifyChange(); }
  function resume() { audioEl.play().catch(() => {}); npPlayPause.classList.add("is-playing"); updateMediaSessionPlaybackState(); notifyChange(); }
  function isPaused() { return audioEl.paused; }

  function seekTo(seconds) {
    if (!audioEl.duration || isNaN(audioEl.duration)) return;
    resumeAt = null;   // the listener's own choice wins
    audioEl.currentTime = Math.max(0, Math.min(seconds, audioEl.duration));
  }

  function attemptAutoplay(track, onBlocked) {
    // Room Mode's specific need: resuming playback on page load or on
    // a poll-detected track change, without a fresh user gesture.
    // Browsers may block this -- the caller shows a "tap to start"
    // banner if so, same UX the original Room dashboard already had.
    if (getCurrent() && getCurrent().track.rating_key === track.rating_key) {
      // Already the current track (e.g. a poll re-confirming state) --
      // just try to resume if paused, don't reload the source.
      const p = audioEl.play();
      updateMediaSessionPlaybackState();
      if (p !== undefined) p.catch(() => { if (onBlocked) onBlocked(); });
      return;
    }
    queue = [track];
    queueIndex = 0;
    resumeAt = null;
    pendingBlocked = onBlocked || null;
    gapless.start(track.rating_key);   // hands off gaplessly when this is the preloaded up-next track
    renderNowPlaying(track);
    updateNavButtons();
    notifyChange();
  }

  function onChange(callback) {
    changeListeners.push(callback);
  }

  function onEnded(callback) {
    endedListeners.push(callback);
  }

  function onTimeUpdate(callback) {
    timeUpdateListeners.push(callback);
  }

  return {
    playTrack, playQueue, enqueue, playNext, pause, resume, isPaused, seekTo,
    getCurrent, getQueue, getUpNext, getDisplayOrder, rehydrate, getPendingResume: () => resumeAt, setShuffle, isShuffleOn: () => shuffleOn,
    getRepeat: () => repeatMode, setRepeat, cycleRepeat,
    jumpTo, removeFromQueue, reorderQueue, clearQueue,
    onChange, onEnded, onTimeUpdate, attemptAutoplay, setUpNext, setStopAfterCurrent,
  };
})();
