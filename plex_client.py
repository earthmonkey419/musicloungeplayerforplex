"""
Plex client wrapper for MusicLounge.

Layered search and mood-bucket matching follow RiderMusic's proven
pattern exactly (see RIDERMUSIC-PROJECT-SYNOPSIS.md): literal artist
match first, then literal track-title match, then Plex's fuzzy hub
search as a last resort -- preserving fuzzy matching for genuinely
vague queries (the mood pills) while fixing the "search for one
artist, get a loosely related one instead" problem hub search has on
its own.
"""
from plexapi.server import PlexServer
import config

_plex = None


def get_plex():
    global _plex
    if _plex is None:
        _plex = PlexServer(config.PLEX_URL, config.PLEX_TOKEN, timeout=6)
    return _plex


def get_music_section():
    return get_plex().library.section(config.MUSIC_LIB)


MOOD_BUCKETS = {
    "funk": ["funk"],
    "soul": ["soul", "r&b", "rnb"],
    "jazz": ["jazz"],
    "dance": ["dance", "disco", "electronic"],
    "chill": ["chill", "ambient", "downtempo", "lounge"],
    "rock": ["rock"],
    # Fallback Genres pill row, used only when MusicMind isn't
    # available to provide the library's own real genre list (see
    # musicmind_bridge.available_genres()). A few broad, generally-
    # recognizable genres not already covered by the mood buckets
    # above -- some natural overlap with "dance" (e.g. "electronic")
    # is fine here, same as the existing buckets already have.
    "pop": ["pop"],
    "electronic": ["electronic", "edm", "techno", "house"],
    "classical": ["classical"],
    "hiphop": ["hip hop", "hip-hop", "rap"],
    "country": ["country"],
    "blues": ["blues"],
    "gospel": ["gospel", "spirituals", "hymn", "worship", "contemporary christian"],
}


# Tags that contain a bucket keyword but are not what a tap on that
# bucket should return (verified against real musicmind.db tag counts).
MOOD_BUCKET_EXCLUDED_TAGS = {
    "gospel": {
        "gospel-influenced r&b",
        "gospel-influenced",
        "gospel influence",
        "gospel influences",
    },
}


def _track_to_dict(track):
    duration_sec = int((track.duration or 0) / 1000)
    return {
        "rating_key": track.ratingKey,
        "title": track.title,
        "artist": track.originalTitle or track.grandparentTitle or "Unknown Artist",
        "album": track.parentTitle or "",
        # Album identity, used to tell a single-album share from a mixed
        # playlist (compare IDs, never title strings -- two different
        # albums can share a name). Extra keys are safe for the callers
        # that only read rating_key/title/artist/duration_sec.
        "album_key": getattr(track, "parentRatingKey", None),
        "album_year": getattr(track, "parentYear", None),
        "duration_sec": duration_sec,
        "play_count": getattr(track, "viewCount", 0) or 0,
    }


def search_tracks(query, limit=20):
    """Layered search: literal artist match, then literal title match,
    then Plex's fuzzy hub search. Returns a list of track dicts,
    deduplicated by rating_key, capped at `limit`.

    Ported to match RiderMusic's exact proven implementation after
    real-world testing found two root-cause bugs in the original
    version here:
    1. Artist match used section.searchArtists(title=query), trusting
       Plex's server-side title filter -- RiderMusic instead fetches
       ALL artists (no title kwarg) and filters client-side by
       substring, which is what actually works reliably.
    2. Title match used section.searchTracks(title=query, ...) --
       plain title= does not do a substring/contains match. The fix
       is the `title__icontains` filter operator, which does. This
       alone explains "the firstborn" returning nothing (partial
       phrase match) while "blind lemon jefferson" (matching a full
       track title) worked."""
    section = get_music_section()
    q_norm = query.lower().replace(".", "")
    results = []
    seen = set()

    def add(tracks):
        for t in tracks:
            if t.ratingKey not in seen:
                seen.add(t.ratingKey)
                results.append(_track_to_dict(t))

    try:
        all_artists = section.searchArtists()
        matching_artists = [a for a in all_artists if q_norm in a.title.lower().replace(".", "")]
        for artist in matching_artists[:8]:
            add(artist.tracks()[:20])
    except Exception:
        pass

    if len(results) < limit:
        try:
            add(section.searchTracks(title__icontains=query, limit=limit))
        except Exception:
            pass

    if not results:
        try:
            hub_results = get_plex().search(query, mediatype="track")
            add(hub_results[:limit])
        except Exception:
            pass

    return results[:limit]


def tracks_by_mood(mood_key, limit=12):
    """Genre-tag lookup for one mood bucket -- Player's live-Plex
    fallback when MusicMind isn't available (see musicmind_bridge.py
    for the preferred fast path).

    Ported to match RiderMusic's proven approach after the same
    root-cause bug found in search_tracks(): the original version
    here queried section.searchTracks(genre=keyword, limit=limit)
    with our own guessed keyword (e.g. "soul") as an exact match --
    but real Plex genre tags are specific ("Neo-Soul", "Motown"), so
    an exact match against a guessed keyword rarely hits anything.
    The fix: enumerate the library's REAL genre tag vocabulary via
    listFilterChoices(), filter those tag strings by keyword substring
    client-side, then query exactly per real matching tag."""
    keywords = MOOD_BUCKETS.get(mood_key.lower())
    if not keywords:
        return []
    excluded = MOOD_BUCKET_EXCLUDED_TAGS.get(mood_key.lower(), set())
    section = get_music_section()
    results = []
    seen = set()
    try:
        all_genres = section.listFilterChoices("genre", libtype="track")
        matching_tags = [
            g.title for g in all_genres
            if any(kw in g.title.lower() for kw in keywords)
            and g.title.lower() not in excluded
        ]
        for tag in matching_tags:
            if len(results) >= limit:
                break
            tracks = section.searchTracks(**{"track.genre": tag}, limit=limit)
            for t in tracks:
                if t.ratingKey not in seen:
                    seen.add(t.ratingKey)
                    results.append(_track_to_dict(t))
                if len(results) >= limit:
                    break
    except Exception:
        pass
    return results[:limit]


def get_track(rating_key):
    """Fetch a single track by rating key. Raises if not found --
    callers should handle (e.g. queue-add against a stale/deleted
    library item)."""
    return get_plex().fetchItem(int(rating_key))


def search_content(content_type, query, limit=8):
    """Content-type-scoped search for Share Mode's predictive selector
    (track/album/playlist/artist), separate from search_tracks()'s
    free-text track search. Returns dicts with content_ref/title/subtitle.

    Every branch explicitly checks item.type before including a
    result -- real-world testing surfaced that a plain
    section.search(libtype=...) call can return a mismatched type
    (an Artist result for an album search), so type is verified
    directly rather than trusted from the query method alone."""
    content_type = content_type.lower()
    results = []
    q_lower = query.lower()
    try:
        if content_type == "track":
            section = get_music_section()
            for item in section.searchTracks(title__icontains=query, limit=limit * 2):
                if getattr(item, "type", None) != "track":
                    continue
                results.append({
                    "content_ref": item.ratingKey,
                    "title": item.title,
                    "subtitle": item.grandparentTitle,
                })
        elif content_type == "album":
            section = get_music_section()
            all_albums = section.albums()
            for item in all_albums:
                if getattr(item, "type", None) != "album":
                    continue
                if q_lower in item.title.lower():
                    results.append({
                        "content_ref": item.ratingKey,
                        "title": item.title,
                        "subtitle": item.parentTitle,
                    })
                if len(results) >= limit:
                    break
        elif content_type == "artist":
            section = get_music_section()
            all_artists = section.searchArtists()
            for item in all_artists:
                if getattr(item, "type", None) != "artist":
                    continue
                if q_lower in item.title.lower():
                    results.append({
                        "content_ref": item.ratingKey,
                        "title": item.title,
                        "subtitle": "Artist",
                    })
                if len(results) >= limit:
                    break
        elif content_type == "playlist":
            # playlistType="audio" -- without this, a Plex server with
            # movie/TV/photo playlists would surface those here too,
            # since .playlists() with no filter returns every playlist
            # regardless of media type. Confirmed via MusicMind's own
            # production code, which uses this exact same parameter
            # for its own playlist sidebar.
            for item in get_plex().playlists(playlistType="audio"):
                if q_lower in item.title.lower():
                    results.append({
                        "content_ref": item.ratingKey,
                        "title": item.title,
                        "subtitle": f"{getattr(item, 'leafCount', '?')} tracks",
                    })
                if len(results) >= limit:
                    break
    except Exception:
        raise
    return results[:limit]


def get_content_tracks(content_type, rating_key, limit=100):
    """Resolves a shared track/album/playlist/artist into (title,
    artist, [track dicts]) for the /linked player. Artist mode caps
    at the first 10 albums to avoid pulling an entire discography."""
    item = get_plex().fetchItem(int(rating_key))
    content_type = content_type.lower()

    if content_type == "track":
        title = item.title
        artist = item.grandparentTitle
        tracks = [item]
    elif content_type == "album":
        title = item.title
        artist = item.parentTitle
        tracks = item.tracks()[:limit]
    elif content_type == "playlist":
        title = item.title
        artist = None
        # Ask Plex for only the first `limit` items. item.items() downloads
        # the ENTIRE playlist (32K+ tracks for smart playlists like
        # "All Music", ~85s) just to slice off 100.
        tracks = item.fetchItems(
            f"/playlists/{item.ratingKey}/items",
            container_start=0,
            container_size=limit,
            maxresults=limit,
        )
    elif content_type == "artist":
        title = item.title
        artist = item.title
        tracks = []
        for album in item.albums()[:10]:
            tracks.extend(album.tracks())
            if len(tracks) >= limit:
                break
        tracks = tracks[:limit]
    else:
        raise ValueError(f"Unknown content_type: {content_type}")

    return title, artist, [_track_to_dict(t) for t in tracks]


_ALBUM_INFO_TTL = 600
_album_info_cache = {}  # {album_key: (timestamp, info-dict)}


def _album_details(album_key):
    """Display details for one album, cached briefly. Only fields Plex
    actually has are filled; the template skips the rest."""
    now = _time.time()
    hit = _album_info_cache.get(album_key)
    if hit and now - hit[0] < _ALBUM_INFO_TTL:
        return hit[1]
    album = get_plex().fetchItem(int(album_key))
    info = {
        "rating_key": album.ratingKey,
        "title": album.title,
        "artist": album.parentTitle or "",
        "artist_key": getattr(album, "parentRatingKey", None),
        "year": getattr(album, "year", None),
        "genres": [g.tag for g in (getattr(album, "genres", None) or [])][:3],
        "label": (getattr(album, "studio", None) or "").strip(),
        "summary": (getattr(album, "summary", None) or "").strip(),
        "total_tracks": getattr(album, "leafCount", None),
    }
    _album_info_cache[album_key] = (now, info)
    return info


def get_share_album_info(content_type, content_ref, tracks):
    """Album details for a share page, or None.

    Returns a dict when the share should get the album header: an album
    share, or a playlist/artist share where every track (two or more)
    comes from the same album ID. A single-track share returns None --
    it keeps its track layout and shows the album as a line instead.
    Never raises: album info is decoration, so any Plex hiccup just means
    the page falls back to the plain layout."""
    try:
        keys = {t.get("album_key") for t in tracks}
        keys.discard(None)
        if content_type.lower() == "album":
            album_key = int(content_ref)
        elif len(tracks) >= 2 and len(keys) == 1 and all(t.get("album_key") for t in tracks):
            album_key = next(iter(keys))
        else:
            return None
        info = dict(_album_details(album_key))
        info["shared_tracks"] = len(tracks)
        info["runtime_sec"] = sum(t.get("duration_sec") or 0 for t in tracks)
        total = info.get("total_tracks")
        info["is_partial"] = bool(total) and len(tracks) < total
        return info
    except Exception:
        return None


def get_album_page_info(rating_key, tracks):
    """Album details for the album browse page (year, runtime, genres,
    label, summary), or None. Same data and the same short cache as the
    share page's album header. Never raises: album info is decoration,
    so any Plex hiccup just means the page shows title and artist only."""
    try:
        info = dict(_album_details(int(rating_key)))
        info["runtime_sec"] = sum(t.get("duration_sec") or 0 for t in tracks)
        info["shown_tracks"] = len(tracks)
        return info
    except Exception:
        return None


_artist_info_cache = {}  # {artist_key: (timestamp, info-dict)}


def get_artist_info(rating_key):
    """Display details for one artist (genres, country, bio), for the
    artist page and artist share pages, or None. Only fields Plex actually
    has are filled; the templates skip the rest. Never raises: artist info
    is decoration, so any Plex hiccup just means the page shows the name."""
    try:
        key = int(rating_key)
        now = _time.time()
        hit = _artist_info_cache.get(key)
        if hit and now - hit[0] < _ALBUM_INFO_TTL:
            return hit[1]
        artist = get_plex().fetchItem(key)
        info = {
            "rating_key": artist.ratingKey,
            "title": artist.title,
            "genres": [g.tag for g in (getattr(artist, "genres", None) or [])][:4],
            "countries": [c.tag for c in (getattr(artist, "countries", None) or [])][:2],
            "summary": (getattr(artist, "summary", None) or "").strip(),
        }
        _artist_info_cache[key] = (now, info)
        return info
    except Exception:
        return None


def group_tracks_by_album(tracks):
    """Splits an artist share's track list into album sections, keeping
    play order. Each track keeps its position in the full list as
    "index", which the page uses to start playback."""
    sections = []
    for i, t in enumerate(tracks):
        key = t.get("album_key") or t.get("album") or ""
        if not sections or sections[-1]["key"] != key:
            sections.append({
                "key": key,
                "title": t.get("album") or "Unknown Album",
                "year": t.get("album_year"),
                # Art is requested by track key: it resolves to the album
                # cover, and share visitors are already allowed to see it.
                "art_ref": t["rating_key"],
                "tracks": [],
            })
        sections[-1]["tracks"].append(dict(t, index=i))
    return sections


def track_art_path(rating_key):
    """Returns the Plex thumb `key` path (no token) for an item's cover
    art. For tracks: prefers the album's cover via parentThumb over
    the track's own, often-absent thumb.

    For albums/artists/playlists: prefers the item's OWN thumb. An
    earlier version of this function checked parentThumb first
    regardless of item type, on the (wrong) assumption that only
    tracks have a parentThumb -- an Album actually DOES have one too
    (its parent is the Artist), so that unconditional check was
    silently returning the ARTIST's photo instead of the album's own
    cover for every album/artist/playlist lookup."""
    item = get_track(rating_key)
    if getattr(item, "type", None) == "track":
        return getattr(item, "parentThumb", None) or getattr(item, "thumb", None)
    return getattr(item, "thumb", None) or getattr(item, "parentThumb", None)


def track_stream_part(rating_key):
    """Returns the Plex part `key` path (not a full URL, no token) for
    a track."""
    track = get_track(rating_key)
    return track.media[0].parts[0].key


# --- Library browsing (Artists -> Albums -> Tracklist) --------------------

def list_all_artists():
    """All artists, sorted alphabetically by title (actual sort order
    applied at request time lives in library_browse.py). Uses
    section.searchArtists() with no filter -- the same proven,
    reliable call already used elsewhere, rather than any server-side
    title-filtered call. added_at included for the "Recently Added"
    sort option."""
    section = get_music_section()
    artists = section.search(libtype="artist", container_size=1000)
    return sorted(
        [
            {
                "rating_key": a.ratingKey,
                "title": a.title,
                "added_at": str(getattr(a, "addedAt", "") or ""),
            }
            for a in artists
        ],
        key=lambda a: a["title"].lower(),
    )


def list_all_albums():
    """All albums across the whole library (not scoped to one artist)
    -- for the top-level Albums browse view. Sorting happens in
    library_browse.py; this is just the raw data fetch."""
    section = get_music_section()
    albums = section.search(libtype="album", container_size=1000)
    return [
        {
            "rating_key": a.ratingKey,
            "title": a.title,
            "artist": getattr(a, "parentTitle", "") or "",
            "year": getattr(a, "year", None),
            "track_count": getattr(a, "leafCount", None),
            "added_at": str(getattr(a, "addedAt", "") or ""),
        }
        for a in albums
    ]


def list_album_genres():
    """The library's real Plex album genre tags, A-Z. Browse -> Genres
    falls back to these when MusicMind isn't available."""
    section = get_music_section()
    titles = {g.title for g in section.listFilterChoices("genre", libtype="album") if g.title}
    return sorted(titles, key=str.lower)


def album_keys_for_genre(genre):
    """Rating keys of every album carrying one Plex genre tag (exact
    match, same "album.genre" filter style as tracks_by_mood)."""
    section = get_music_section()
    albums = section.searchAlbums(**{"album.genre": genre}, container_size=1000)
    return {a.ratingKey for a in albums}


def get_artist_detail(rating_key):
    """Returns (artist_title, [album dicts]) for one artist, albums
    sorted by year (newest first), falling back to title for albums
    with no year set."""
    artist = get_plex().fetchItem(int(rating_key))
    albums = artist.albums()
    album_dicts = [
        {
            "rating_key": a.ratingKey,
            "title": a.title,
            "year": getattr(a, "year", None),
            "track_count": getattr(a, "leafCount", None),
        }
        for a in albums
    ]
    album_dicts.sort(key=lambda a: (-(a["year"] or 0), a["title"].lower()))
    return artist.title, album_dicts


def get_album_detail(rating_key):
    """Returns (album_title, artist_title, [track dicts]) for one
    album, tracks in their real album track order (not alphabetical --
    album.tracks() already returns them in Plex's own track-order)."""
    album = get_plex().fetchItem(int(rating_key))
    tracks = album.tracks()
    return album.title, album.parentTitle, [_track_to_dict(t) for t in tracks]


def list_all_tracks():
    """All tracks in the library, for the Tracks browse view -- the
    live-Plex fallback when MusicMind isn't available (see
    musicmind_bridge.browse_tracks_page for the preferred fast path).
    Uses section.searchTracks() with no filter, the same proven
    pattern as list_all_artists()."""
    section = get_music_section()
    tracks = section.searchTracks()
    return [_track_to_dict(t) for t in tracks]


def recently_added_tracks(days=14, limit=300, shuffle=True):
    """Tracks Plex added within the last `days` days, for the Recently
    Added mix. The whole window is gathered, shuffled (unless
    shuffle=False, which keeps newest album first in disc/track order),
    then capped at `limit` tracks."""
    section = get_music_section()
    tracks = section.search(
        libtype="track",
        filters={"addedAt>>": f"{int(days)}d"},
        sort="addedAt:desc",
        maxresults=limit * 10,
    )
    groups, order = {}, []
    for t in tracks:
        gk = t.parentRatingKey
        if gk not in groups:
            groups[gk] = []
            order.append(gk)
        groups[gk].append(t)
    out = []
    for gk in order:
        for t in sorted(groups[gk], key=lambda x: (x.parentIndex or 0, x.index or 0)):
            out.append(_track_to_dict(t))
    if shuffle:
        import random as _random
        _random.shuffle(out)
    return out[:limit]


def list_all_playlists():
    """All actual music playlists in Plex (playlistType="audio" --
    same fix already applied in search_content(), otherwise a server
    with movie/TV/photo playlists would include those too). Player no
    longer requires an explicit "import" step per playlist -- every
    one of these is automatically listed and viewable directly."""
    playlists = get_plex().playlists(playlistType="audio")
    return [
        {
            "rating_key": p.ratingKey,
            "title": p.title,
            "track_count": getattr(p, "leafCount", None),
            "added_at": str(getattr(p, "addedAt", "") or ""),
            "updated_at": str(getattr(p, "updatedAt", "") or ""),
        }
        for p in playlists
    ]


# --- Player search: artists & playlists --------------------------------------
import time as _time

_ARTIST_CACHE = {"at": 0.0, "rows": None}
_ARTIST_CACHE_TTL = 600     # artist list rarely changes; one full fetch per 10 min
_PLAYLIST_CACHE = {"at": 0.0, "rows": None}
_PLAYLIST_CACHE_TTL = 60


def _norm_name(s):
    """Lowercase, drop periods, collapse spaces -- so "Mary J. Blige" and
    "Mary J Blige" match each other (same idea as the track search)."""
    return " ".join((s or "").lower().replace(".", "").split())


def clear_artist_cache():
    """Forget the cached artist list so the next search refetches it."""
    _ARTIST_CACHE["rows"] = None


def _cached_artists():
    now = _time.time()
    if _ARTIST_CACHE["rows"] is None or now - _ARTIST_CACHE["at"] > _ARTIST_CACHE_TTL:
        rows = [
            {"rating_key": a["rating_key"], "title": a["title"], "norm": _norm_name(a["title"])}
            for a in list_all_artists()
        ]
        _ARTIST_CACHE["rows"] = rows
        _ARTIST_CACHE["at"] = now
    return _ARTIST_CACHE["rows"]


def search_artists_for_player(query, limit=6):
    """Artists whose name matches the query, best matches first (exact,
    then prefix, then word-start, then anywhere). Matches against Plex's
    own artist list, so every result has a real artist page."""
    q = _norm_name(query)
    if not q:
        return []
    scored = []
    for a in _cached_artists():
        n = a["norm"]
        if n == q:
            score = 0
        elif n.startswith(q):
            score = 1
        elif (" " + q) in (" " + n):
            score = 2
        elif q in n:
            score = 3
        else:
            continue
        scored.append((score, n, a))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [{"rating_key": a["rating_key"], "title": a["title"]} for _, _, a in scored[:limit]]


def list_all_playlists_cached():
    now = _time.time()
    if _PLAYLIST_CACHE["rows"] is None or now - _PLAYLIST_CACHE["at"] > _PLAYLIST_CACHE_TTL:
        _PLAYLIST_CACHE["rows"] = list_all_playlists()
        _PLAYLIST_CACHE["at"] = now
    return _PLAYLIST_CACHE["rows"]
