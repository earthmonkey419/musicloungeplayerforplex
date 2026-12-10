from flask import Blueprint, render_template, request, jsonify, current_app

import db
import plex_client
import musicmind_bridge
import lastfm_client
import library_browse
from auth import admin_required

bp = Blueprint("player", __name__)


@bp.route("/")
@admin_required
def index():
    playlists = [dict(p) for p in db.list_playlists()]
    recent_plays = [dict(p) for p in db.get_recent_plays(limit=10)]
    try:
        recent_albums = library_browse.browse_albums_page(offset=0, limit=30, sort="added")["results"]
    except Exception:
        current_app.logger.exception("Recently added albums failed")
        recent_albums = []
    return render_template(
        "player.html",
        playlists=playlists,
        recent_plays=recent_plays,
        recent_albums=recent_albums,
        musicmind_available=musicmind_bridge.is_available(),
        lastfm_active=lastfm_client.is_configured() and lastfm_client.is_authorized(),
        player_family=True,
    )


@bp.route("/help")
@admin_required
def help_page():
    return render_template(
        "help.html",
        lastfm_active=lastfm_client.is_configured() and lastfm_client.is_authorized(),
        player_family=True,
    )


@bp.route("/api/player/lastfm/now-playing", methods=["POST"])
@admin_required
def api_lastfm_now_playing():
    body = request.get_json(silent=True) or {}
    artist = body.get("artist")
    title = body.get("title")
    if not artist or not title:
        return jsonify({"ok": False}), 200
    try:
        lastfm_client.update_now_playing(artist, title)
        return jsonify({"ok": True})
    except Exception as e:
        current_app.logger.exception("Last.fm now-playing update failed for artist=%r title=%r", artist, title)
        return jsonify({"ok": False, "error": str(e)}), 200


@bp.route("/api/player/lastfm/scrobble", methods=["POST"])
@admin_required
def api_lastfm_scrobble():
    body = request.get_json(silent=True) or {}
    artist = body.get("artist")
    title = body.get("title")
    if not artist or not title:
        return jsonify({"ok": False}), 200
    try:
        lastfm_client.scrobble(artist, title)
        return jsonify({"ok": True})
    except Exception as e:
        current_app.logger.exception("Last.fm scrobble failed for artist=%r title=%r", artist, title)
        return jsonify({"ok": False, "error": str(e)}), 200


@bp.route("/api/player/lastfm/love", methods=["POST"])
@admin_required
def api_lastfm_love():
    body = request.get_json(silent=True) or {}
    artist = body.get("artist")
    title = body.get("title")
    loved = bool(body.get("loved", True))
    if not artist or not title:
        return jsonify({"ok": False}), 200
    try:
        lastfm_client.set_loved(artist, title, loved)
        return jsonify({"ok": True, "loved": loved})
    except Exception as e:
        current_app.logger.exception("Last.fm %s failed for artist=%r title=%r",
                                     "love" if loved else "unlove", artist, title)
        return jsonify({"ok": False, "error": str(e)}), 200


@bp.route("/api/player/lastfm/loved", methods=["GET"])
@admin_required
def api_lastfm_loved():
    artist = request.args.get("artist", "").strip()
    title = request.args.get("title", "").strip()
    if not artist or not title:
        return jsonify({"loved": None}), 200
    try:
        return jsonify({"loved": lastfm_client.is_loved(artist, title)})
    except Exception:
        # Usually "Track not found" for something Last.fm has never
        # seen; the heart just starts out empty.
        current_app.logger.info("Last.fm loved lookup failed for artist=%r title=%r", artist, title)
        return jsonify({"loved": None}), 200


@bp.route("/api/player/log-play", methods=["POST"])
@admin_required
def api_log_play():
    body = request.get_json(silent=True) or {}
    rating_key = body.get("rating_key")
    if not rating_key:
        return jsonify({"error": "Missing rating_key."}), 400
    try:
        db.log_play({
            "rating_key": rating_key,
            "title": body.get("title", ""),
            "artist": body.get("artist", ""),
        })
        return jsonify({"ok": True})
    except Exception:
        current_app.logger.exception("Failed to log play for rating_key=%r", rating_key)
        return jsonify({"ok": False}), 200


@bp.route("/api/player/queue", methods=["GET"])
@admin_required
def api_get_queue():
    return jsonify(db.get_player_queue())


@bp.route("/api/player/queue", methods=["POST"])
@admin_required
def api_save_queue():
    body = request.get_json(silent=True) or {}
    queue = body.get("queue", [])
    current_index = body.get("current_index", -1)
    if not isinstance(queue, list):
        return jsonify({"error": "queue must be a list"}), 400
    try:
        db.save_player_queue(queue, current_index)
        return jsonify({"ok": True})
    except Exception:
        current_app.logger.exception("Failed to save player queue")
        return jsonify({"ok": False}), 200


def _safe_search(fn):
    """Artists/playlists are extras above the track results -- a failure
    here must never break the main search, so degrade to an empty list."""
    try:
        return fn() or []
    except Exception:
        current_app.logger.exception("Player search extra section failed")
        return []


def _search_playlists(q, limit=6):
    """Native + Plex audio playlists whose title contains q, best first."""
    qn = " ".join(q.lower().split())
    if not qn:
        return []
    found = []
    for p in db.list_playlists():
        name = p["name"] or ""
        n = name.lower()
        if qn in n:
            found.append((0 if n.startswith(qn) else 1, n, {
                "kind": "native", "id": p["id"], "title": name, "href": f"/playlists/{p['id']}",
            }))
    try:
        for p in plex_client.list_all_playlists_cached():
            name = p["title"] or ""
            n = name.lower()
            if qn in n:
                found.append((0 if n.startswith(qn) else 1, n, {
                    "kind": "plex", "title": name, "track_count": p.get("track_count"),
                    "href": f"/playlists/plex/{p['rating_key']}",
                }))
    except Exception:
        current_app.logger.exception("Plex playlist search failed; native playlists only")
    found.sort(key=lambda t: (t[0], t[1]))
    out = [t[2] for t in found[:limit]]
    for item in out:
        if item["kind"] == "native":
            item["track_count"] = len(db.get_playlist_tracks(item.pop("id")))
    return out


@bp.route("/api/player/search")
@admin_required
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"results": [], "albums": [], "artists": [], "playlists": [], "has_more": False, "next_offset": 0})
    offset = max(0, request.args.get("offset", 0, type=int) or 0)
    limit = min(50, max(1, request.args.get("limit", 20, type=int) or 20))
    try:
        page = musicmind_bridge.search_tracks_page(q, offset=offset, limit=limit)
        # Albums only on the first page -- this is a "top matches"
        # section shown once above the track results, not something
        # to re-fetch on every subsequent "load more" page for the
        # same query. None (MusicMind unavailable) degrades to an
        # empty list -- the track results still work either way.
        page["albums"] = (musicmind_bridge.search_albums_for_player(q) or []) if offset == 0 else []
        # Artists and playlists: same "top matches, first page only" treatment as albums.
        page["artists"] = _safe_search(lambda: plex_client.search_artists_for_player(q)) if offset == 0 else []
        page["playlists"] = _safe_search(lambda: _search_playlists(q)) if offset == 0 else []
        return jsonify(page)
    except Exception:
        current_app.logger.exception("Player search failed for query: %r", q)
        return jsonify({"error": "Couldn't reach the music library. Try again in a moment."}), 502


@bp.route("/api/player/mood/<mood_key>")
@admin_required
def api_mood(mood_key):
    offset = max(0, request.args.get("offset", 0, type=int) or 0)
    limit = min(50, max(1, request.args.get("limit", 20, type=int) or 20))
    instrumental_only = request.args.get("instrumental_only") == "1"
    shuffle_seed = request.args.get("seed", type=int)
    try:
        page = musicmind_bridge.tracks_by_mood_page(
            mood_key, offset=offset, limit=limit, instrumental_only=instrumental_only,
            shuffle_seed=shuffle_seed,
        )
        return jsonify(page)
    except Exception:
        current_app.logger.exception("Player mood lookup failed for: %r", mood_key)
        return jsonify({"error": "Couldn't reach the music library. Try again in a moment."}), 502


@bp.route("/api/player/content-tracks")
@admin_required
def api_content_tracks():
    """Read-only tracklist resolver -- powers "Play Next" for an album
    or playlist from the shared Room/Share popover. A single track's
    own data is already known client-side (no resolution needed); this
    is only for the album/playlist case, where the frontend doesn't
    have the full tracklist on hand. Reuses the same get_content_tracks()
    Share links and Start-a-Room already rely on for this exact
    resolution, just returned directly as JSON with no other side
    effects (no room, no share link created)."""
    content_type = request.args.get("type", "")
    content_ref = request.args.get("ref", "")
    if content_type not in ("album", "playlist") or not content_ref:
        return jsonify({"error": "Invalid type or ref."}), 400
    try:
        _, _, tracks = plex_client.get_content_tracks(content_type, content_ref)
        return jsonify({"tracks": tracks})
    except Exception:
        current_app.logger.exception("content-tracks resolver failed type=%r ref=%r", content_type, content_ref)
        return jsonify({"error": "Couldn't reach the music library. Try again in a moment."}), 502


@bp.route("/api/player/tags")
@admin_required
def api_tags():
    """Lists the library's reliable tags for the predictive-typing
    tags field, sourced from MusicMind's track_tags table when
    available -- far more granular than the old tracks.genre-based
    version (confirmed directly against real data: "new wave" alone
    has 4,364 tagged tracks, vs. tracks.genre's 17 broad categories
    that would have folded it into "Pop/Rock"). Genre-like and mood/
    energy-like tags aren't distinguished in track_tags, so both come
    back together -- a deliberate scoping decision. Empty list (not
    an error) when MusicMind isn't configured -- the frontend falls
    back to its own small hardcoded set rather than showing nothing."""
    try:
        tags = musicmind_bridge.available_tags()
        return jsonify({"tags": tags or []})
    except Exception:
        current_app.logger.exception("Tag list lookup failed")
        return jsonify({"tags": []})


@bp.route("/api/player/moods")
@admin_required
def api_moods():
    """Lists the library's genuine mood/energy tags (see
    musicmind_bridge.MOOD_TAG_WORDS) for the Moods pill row. Empty
    list (not an error) when MusicMind isn't configured or none of
    the curated words are present -- the frontend falls back to its
    own small hardcoded genre-based set rather than showing nothing."""
    try:
        moods = musicmind_bridge.available_moods()
        return jsonify({"moods": moods or []})
    except Exception:
        current_app.logger.exception("Mood list lookup failed")
        return jsonify({"moods": []})


@bp.route("/api/player/tag")
@admin_required
def api_tag():
    """Paginated track browse for one tag. A query param, not a path
    segment -- tag values can contain "/" or other characters that
    would break a path segment."""
    tag = request.args.get("name", "")
    if not tag:
        return jsonify({"error": "Missing tag name."}), 400
    offset = max(0, request.args.get("offset", 0, type=int) or 0)
    limit = min(50, max(1, request.args.get("limit", 20, type=int) or 20))
    shuffle_seed = request.args.get("seed", type=int)
    try:
        page = musicmind_bridge.tracks_by_tag_page(tag, offset=offset, limit=limit, shuffle_seed=shuffle_seed)
        if page is None:
            return jsonify({"error": "Tag browsing needs MusicMind, which isn't available right now."}), 502
        return jsonify(page)
    except Exception:
        current_app.logger.exception("Tag browse failed for: %r", tag)
        return jsonify({"error": "Couldn't reach the music library. Try again in a moment."}), 502


# --- Radio -----------------------------------------------------------------
# Five engines, chosen once at /start and echoed back by the client as `ctx`:
#   sim     -- MusicMind tag+Synapse similarity (musicmind_bridge.radio_next)
#   sonic   -- Plex's own sonicallySimilar() (Plex Pass + analyzed library)
#   mood    -- random mood-bucket pool (Random Radio only; always available)
#   library -- random tracks from the whole library (Library Radio)
#   album   -- random whole albums back to back, in album order (Album Radio)
# Errors are 422 + JSON, never 502 (Cloudflare replaces 502 bodies with HTML).

import random as _radio_random
import result_cache as _radio_cache

RADIO_BATCH = 10
RADIO_MAX_SEEDS = 40


def _radio_error(message):
    return jsonify({"error": message}), 422


def _radio_plex_track_dict(t):
    return {
        "rating_key": int(t.ratingKey),
        "title": t.title,
        "artist": t.grandparentTitle or "",
        "album": t.parentTitle or "",
        "duration_sec": int((t.duration or 0) / 1000),
    }


def _radio_sonic_available():
    """One cached probe per hour: does this Plex server actually return
    sonically-similar tracks? (needs Plex Pass + sonic analysis)"""
    cached = _radio_cache.cache_get(("radio_sonic_ok",))
    if cached is not None:
        return cached["ok"]
    ok = False
    try:
        plex = plex_client.get_plex()
        section = next(s for s in plex.library.sections() if s.type == "artist")
        sample = section.searchTracks(limit=1)
        if sample:
            ok = bool(sample[0].sonicallySimilar(limit=1))
    except Exception:
        ok = False
    _radio_cache.cache_set(("radio_sonic_ok",), {"ok": ok}, ttl=3600)
    return ok


def _radio_sonic_batch(seeds, exclude, limit):
    plex = plex_client.get_plex()
    seed = plex.fetchItem(int(_radio_random.choice(seeds)))
    ex = {str(k) for k in exclude} | {str(s) for s in seeds}
    found = seed.sonicallySimilar(limit=limit * 4)
    _radio_random.shuffle(found)  # nearest-4x-limit pool, shuffled: close but not repetitive
    out, per_artist = [], {}
    for t in found:
        if str(t.ratingKey) in ex:
            continue
        artist = t.grandparentTitle or ""
        if per_artist.get(artist, 0) >= 2:
            continue
        per_artist[artist] = per_artist.get(artist, 0) + 1
        out.append(_radio_plex_track_dict(t))
        if len(out) >= limit:
            break
    return out


def _radio_mood_batch(mood, exclude, limit):
    key = ("radio_mood_pool", mood)
    pool = _radio_cache.cache_get(key)
    if pool is None:
        pool = musicmind_bridge._build_mood_pool(mood, False)
        if pool:  # never cache an empty result
            _radio_cache.cache_set(key, pool, ttl=_radio_cache._MOOD_CACHE_TTL)
    ex = {str(k) for k in exclude}
    fresh = [t for t in (pool or []) if str(t["rating_key"]) not in ex]
    _radio_random.shuffle(fresh)
    return fresh[:limit]


def _radio_library_batch(exclude, limit):
    """Library Radio: random tracks from the whole library, no similarity.
    MusicMind when available (one indexed query); otherwise sample random
    albums from the cached album pool and take one random track from each."""
    if musicmind_bridge.is_available():
        batch = musicmind_bridge.random_library_tracks(exclude, limit)
        if batch:
            return batch
    ex = {str(k) for k in exclude}
    pool = [a for a in library_browse.all_albums() if a.get("track_count")]
    if not pool:
        return []
    plex = plex_client.get_plex()
    out, per_artist = [], {}
    for a in _radio_random.sample(pool, min(len(pool), limit * 3)):
        tracks = [t for t in plex.fetchItem(int(a["rating_key"])).tracks()
                  if str(t.ratingKey) not in ex]
        if not tracks:
            continue
        d = plex_client._track_to_dict(_radio_random.choice(tracks))
        artist = (d["artist"] or "").lower()
        if per_artist.get(artist, 0) >= 2:
            continue
        per_artist[artist] = per_artist.get(artist, 0) + 1
        out.append(d)
        if len(out) >= limit:
            break
    return out


def _radio_album_batch(exclude, count=1):
    """Album Radio: `count` random whole albums, tracks in album order.
    Skips any album with a track already played this station. Prefers real
    albums (3+ tracks) so singles don't dominate; falls back to anything.
    The batch size is therefore the album's length, not RADIO_BATCH."""
    ex = {str(k) for k in exclude}
    pool = library_browse.all_albums()
    candidates = [a for a in pool if (a.get("track_count") or 0) >= 3] or list(pool)
    if not candidates:
        return []
    plex = plex_client.get_plex()
    out, found = [], 0
    for a in _radio_random.sample(candidates, min(len(candidates), count * 8)):
        tracks = plex.fetchItem(int(a["rating_key"])).tracks()
        if not tracks or any(str(t.ratingKey) in ex for t in tracks):
            continue
        out.extend(plex_client._track_to_dict(t) for t in tracks)
        ex.update(str(t.ratingKey) for t in tracks)
        found += 1
        if found >= count:
            break
    return out


def _radio_spread(tracks):
    """Reorder a batch so neighbours don't share an artist or album.
    Keeps the incoming (similarity) order as far as possible: each slot
    takes the earliest remaining track that differs from the previous one,
    and falls back to the earliest remaining if none does."""
    def _k(t, f):
        v = (t.get(f) or "").strip().lower()
        return v or None
    rest = list(tracks or [])
    out = []
    prev_art = prev_alb = None
    while rest:
        pick = 0
        for i, t in enumerate(rest):
            a, b = _k(t, "artist"), _k(t, "album")
            if (a and a == prev_art) or (b and b == prev_alb):
                continue
            pick = i
            break
        t = rest.pop(pick)
        out.append(t)
        prev_art, prev_alb = _k(t, "artist"), _k(t, "album")
    return out


def _radio_batch(ctx, seeds, exclude, limit):
    """Returns a list of track dicts (possibly empty), or None on engine failure."""
    mode = (ctx or {}).get("mode")
    if mode == "library":
        return _radio_library_batch(exclude, limit)
    if mode == "album":
        return _radio_album_batch(exclude, 1)
    if mode == "sim":
        div = bool((ctx or {}).get("diverse"))
        got = musicmind_bridge.radio_next(seeds, exclude_keys=exclude, limit=limit,
                                          max_per_artist=1 if div else 2, diverse=div)
        return _radio_spread(got) if got else got
    if mode == "sonic":
        return _radio_sonic_batch(seeds, exclude, limit)
    if mode == "mood":
        return _radio_mood_batch(ctx.get("mood") or "rock", exclude, limit)
    return None


@bp.route("/api/player/radio/capabilities")
@admin_required
def api_radio_capabilities():
    mm = musicmind_bridge.is_available()
    track = mm or _radio_sonic_available()
    return jsonify({
        "track_radio": bool(track),
        "random_radio": True,  # mood-bucket fallback always exists
        "library_radio": True,  # random whole-library; no MusicMind or sonic needed
        "album_radio": True,    # random whole albums; no MusicMind or sonic needed
        "engine": "musicmind" if mm else ("plex-sonic" if track else "mood"),
    })


def _radio_start_seeded(kind, ref):
    mm = musicmind_bridge.is_available()
    plex = plex_client.get_plex()
    item = plex.fetchItem(int(ref))

    if kind == "track":
        seeds = [int(ref)]
        first = musicmind_bridge._track_dicts(seeds) if mm else [_radio_plex_track_dict(item)]
        label = item.title
    else:
        plex_tracks = item.tracks()
        if not plex_tracks:
            return _radio_error(f"That {kind} has no tracks.")
        all_keys = [int(t.ratingKey) for t in plex_tracks]
        pick = _radio_random.choice(all_keys)
        seeds = _radio_random.sample(all_keys, min(len(all_keys), RADIO_MAX_SEEDS))
        first = (musicmind_bridge._track_dicts([pick]) if mm
                 else [_radio_plex_track_dict(t) for t in plex_tracks if int(t.ratingKey) == pick])
        label = item.title

    if mm:
        ctx = {"mode": "sim", "diverse": True}
    elif _radio_sonic_available():
        ctx = {"mode": "sonic"}
    else:
        return _radio_error("Radio needs MusicMind, or a Plex server with sonic analysis.")

    exclude = [t["rating_key"] for t in first]
    batch = _radio_batch(ctx, [str(s) for s in seeds], exclude, RADIO_BATCH)
    if not batch:
        return _radio_error("Couldn't find similar tracks for that one.")
    return jsonify({
        "tracks": _radio_spread(first + batch),
        "seeds": [str(s) for s in seeds],
        "label": f"Radio: {label}",
        "ctx": ctx,
    })


def _radio_start_random():
    if musicmind_bridge.is_available():
        picked = musicmind_bridge.random_tag_seeds(3)
        if picked and picked[1]:
            tag, keys = picked
            first = musicmind_bridge._track_dicts(keys)
            _seen, _uniq = set(), []
            for _t in first:
                _k = (_t.get("artist") or "").lower()
                if _k not in _seen:
                    _seen.add(_k)
                    _uniq.append(_t)
            first = _uniq
            batch = musicmind_bridge.radio_next(keys, exclude_keys=keys, limit=RADIO_BATCH + 3,
                                                max_per_artist=1, diverse=True) or []
            batch = [t for t in batch if (t.get("artist") or "").lower() not in _seen][:RADIO_BATCH]
            if first or batch:
                return jsonify({
                    "tracks": _radio_spread(first + batch),
                    "seeds": [str(k) for k in keys],
                    "label": f"Random Radio: {tag}",
                    "ctx": {"mode": "sim", "diverse": True},
                })
    mood = _radio_random.choice(list(plex_client.MOOD_BUCKETS.keys()))
    tracks = _radio_mood_batch(mood, [], RADIO_BATCH * 2)
    if not tracks:
        return _radio_error("Couldn't build a random station right now.")
    return jsonify({
        "tracks": tracks,
        "seeds": [],
        "label": f"Random Radio: {mood}",
        "ctx": {"mode": "mood", "mood": mood},
    })


def _radio_start_library():
    tracks = _radio_library_batch([], RADIO_BATCH * 2)
    if not tracks:
        return _radio_error("Couldn't build a library station right now.")
    return jsonify({
        "tracks": tracks,
        "seeds": [],
        "label": "Library Radio",
        "ctx": {"mode": "library"},
    })


def _radio_start_random_album():
    # Two albums up front so the queue is never short at the first refill check.
    tracks = _radio_album_batch([], 2)
    if not tracks:
        return _radio_error("Couldn't pick an album right now.")
    return jsonify({
        "tracks": tracks,
        "seeds": [],
        "label": "Album Radio",
        "ctx": {"mode": "album"},
    })


RECENT_MIX_DAYS = 14


@bp.route("/api/player/recently-added-mix")
@admin_required
def api_recently_added_mix():
    try:
        tracks = plex_client.recently_added_tracks(days=RECENT_MIX_DAYS)
    except Exception:
        current_app.logger.exception("Recently added mix failed")
        return _radio_error("Couldn't reach the music library. Try again in a moment.")
    if not tracks:
        return _radio_error(f"Nothing has been added in the last {RECENT_MIX_DAYS} days.")
    return jsonify({
        "tracks": tracks,
        "label": f"Recently Added (last {RECENT_MIX_DAYS} days)",
    })


@bp.route("/api/player/radio/start", methods=["POST"])
@admin_required
def api_radio_start():
    data = request.get_json(silent=True) or {}
    kind = data.get("type")
    ref = data.get("ref")
    try:
        if kind == "random":
            return _radio_start_random()
        if kind == "library":
            return _radio_start_library()
        if kind == "random_album":
            return _radio_start_random_album()
        if kind in ("track", "album", "artist") and ref:
            return _radio_start_seeded(kind, ref)
        return _radio_error("Unknown radio request.")
    except Exception:
        current_app.logger.exception("Radio start failed: %r", data)
        return _radio_error("Couldn't start radio. Try again in a moment.")


@bp.route("/api/player/radio/next", methods=["POST"])
@admin_required
def api_radio_next():
    data = request.get_json(silent=True) or {}
    try:
        seeds = [str(s) for s in (data.get("seeds") or [])][:RADIO_MAX_SEEDS]
        exclude = [str(k) for k in (data.get("exclude") or [])][:600]
        limit = min(20, max(1, int(data.get("limit") or RADIO_BATCH)))
        tracks = _radio_batch(data.get("ctx") or {}, seeds, exclude, limit)
    except Exception:
        current_app.logger.exception("Radio refill failed")
        return _radio_error("Radio refill failed.")
    if tracks is None:
        return _radio_error("Radio engine unavailable.")
    return jsonify({"tracks": tracks})
