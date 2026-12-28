"""
Auto-scraper: when Stremio asks for a movie or episode by IMDb ID,
this module searches across ALL providers in parallel and aggregates
the best streams.

Strategy:
  1. Convert IMDb ID → TMDB ID (using TMDB API if available)
  2. Search FlixLatam: embed69.org/f/{imdb_id}/ directly (movies and episodes)
  3. Search Fanpelis: query API for the title (need TMDB metadata)
  4. Search SeriesFlix: query web search for the title
  5. Rank streams: 1080p > 720p > SD, Latino > Castellano > Sub

Cache: resolved streams are cached for 1 hour per (item_type, item_id).
If Stremio asks for the same item again within the cache window, we return
the cached result instantly. Use invalidate_cache() to force a refresh.
"""

import os
import re
import time
import logging
import concurrent.futures
import contextvars
import difflib
import unicodedata
from typing import Optional

import requests

# Import the stream verifier for filtering out dead/test streams
from utils.stream_verifier import verify_streams_parallel, is_blacklisted

log = logging.getLogger(__name__)

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_BASE = "https://api.themoviedb.org/3"

# ============================================================
# Stream cache (in-memory, 1 hour TTL)
# ============================================================
_STREAM_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CACHE_TTL = 3600  # 1 hour in seconds


def _cache_key(item_type: str, item_id: str) -> str:
    """Build a cache key from item type and ID (strips .json suffix)."""
    clean_id = item_id.replace(".json", "")
    return f"{item_type}:{clean_id}"


def get_cached_streams(item_type: str, item_id: str) -> Optional[list[dict]]:
    """Return cached streams if they exist and are not expired, else None."""
    key = _cache_key(item_type, item_id)
    if key in _STREAM_CACHE:
        ts, streams = _STREAM_CACHE[key]
        if time.time() - ts < _CACHE_TTL:
            log.info(f"Cache HIT for {key} (age={int(time.time()-ts)}s)")
            return streams
        else:
            log.info(f"Cache EXPIRED for {key}")
            del _STREAM_CACHE[key]
    return None


def set_cached_streams(item_type: str, item_id: str, streams: list[dict]) -> None:
    """Store streams in the cache with current timestamp."""
    key = _cache_key(item_type, item_id)
    _STREAM_CACHE[key] = (time.time(), streams)
    log.info(f"Cache SET for {key} ({len(streams)} streams)")


def invalidate_cache(item_type: str, item_id: str) -> bool:
    """Remove an item (streams and embeds) from the cache. Returns True if it was present."""
    found = False
    for t in (item_type, f"embeds-{item_type}"):
        key = _cache_key(t, item_id)
        if key in _STREAM_CACHE:
            del _STREAM_CACHE[key]
            log.info(f"Cache INVALIDATED for {key}")
            found = True
    return found


def get_cache_stats() -> dict:
    """Return cache statistics (size, oldest entry age, etc.)."""
    now = time.time()
    items = []
    for key, (ts, streams) in _STREAM_CACHE.items():
        items.append({
            "key": key,
            "age_seconds": int(now - ts),
            "stream_count": len(streams),
        })
    return {
        "total_items": len(_STREAM_CACHE),
        "ttl_seconds": _CACHE_TTL,
        "items": sorted(items, key=lambda x: x["age_seconds"]),
    }


def _tmdb_request(path: str, params: dict) -> Optional[dict]:
    """GET a TMDB v3 endpoint. TMDB_API_KEY may be a v3 key or a v4 read token (eyJ...)."""
    if not TMDB_API_KEY:
        return None
    headers = {}
    params = dict(params)
    if TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        params["api_key"] = TMDB_API_KEY
    try:
        r = requests.get(f"{TMDB_BASE}{path}", params=params, headers=headers, timeout=6)
        return r.json() if r.status_code == 200 else None
    except Exception as e:
        log.warning(f"TMDB {path} failed: {e}")
        return None


def _tmdb_find(imdb_id: str, is_movie: bool) -> Optional[dict]:
    """
    Use TMDB /find to convert IMDb ID -> metadata.

    Returns title (es-MX), every useful title variant (es-MX, es-ES, original)
    for searching sites that only know the Spanish name, the year, and whether
    it looks like anime (animation + Japanese).
    """
    key_title = "title" if is_movie else "name"
    key_orig = "original_title" if is_movie else "original_name"
    key_date = "release_date" if is_movie else "first_air_date"
    bucket = "movie_results" if is_movie else "tv_results"

    titles: list[str] = []
    first = None
    for lang in ("es-MX", "es-ES"):
        data = _tmdb_request(f"/find/{imdb_id}", {"external_source": "imdb_id", "language": lang})
        items = (data or {}).get(bucket) or []
        if not items:
            continue
        m = items[0]
        first = first or m
        for t in (m.get(key_title), m.get(key_orig)):
            if t and t not in titles:
                titles.append(t)
    if not first:
        return None
    return {
        "tmdb_id": first.get("id"),
        "title": titles[0],
        "titles": titles,
        "overview": first.get("overview", ""),
        "poster": f"https://image.tmdb.org/t/p/w500{first.get('poster_path')}" if first.get("poster_path") else None,
        "year": (first.get(key_date) or "")[:4],
        "rating": first.get("vote_average"),
        "genres": [],
        "is_anime": 16 in (first.get("genre_ids") or []) and first.get("original_language") == "ja",
        "original_language": first.get("original_language") or "",
        "genre_ids": first.get("genre_ids") or [],
    }


# ============================================================
# Title matching (pick the right search result, not just the first one)
# ============================================================
_NOISE_RE = re.compile(
    r"\b(ver|online|latino|castellano|subtitulado|sub|espa[nñ]ol|hd|pel[ií]cula|serie|anime)\b",
    re.IGNORECASE,
)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = re.sub(r"\(\d{4}\)", " ", text)
    text = _NOISE_RE.sub(" ", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _pick(results: list[dict], titles: list[str], year: str = "", min_ratio: float = 0.8) -> Optional[dict]:
    """Return the search result whose name best matches any of the titles."""
    best, best_score = None, 0.0
    wanted = [_norm(t) for t in titles if t]
    for item in results or []:
        name = item.get("name") or item.get("title") or item.get("slug", "").replace("-", " ")
        n = _norm(name)
        if not n:
            continue
        score = max((difflib.SequenceMatcher(None, n, w).ratio() for w in wanted), default=0.0)
        raw = f"{name} {item.get('release_date', '')} {item.get('year', '')}"
        if year and year in raw:
            score += 0.1
        elif year and re.search(r"(19|20)\d{2}", raw):
            score -= 0.15  # names a different year: probably a remake/other title
        if score > best_score:
            best, best_score = item, score
    return best if best_score >= min_ratio else None


def _search_any(search_fn, titles: list[str], year: str = "") -> Optional[dict]:
    """Try each title variant until a search returns a good match."""
    for t in titles:
        try:
            hit = _pick(search_fn(t), titles, year)
        except Exception as e:
            log.warning(f"search failed for {t!r}: {e}")
            hit = None
        if hit:
            return hit
    return None


# ============================================================
# Quality ranking
# ============================================================
def _quality_score(stream: dict) -> int:
    """Higher = better. Used to sort streams."""
    name = stream.get("name", "").lower()
    title = stream.get("title", "").lower()
    text = name + " " + title
    score = 0
    # Quality
    if "1080" in text: score += 100
    elif "720" in text: score += 50
    elif "hd" in text: score += 30
    elif "4k" in text or "2160" in text: score += 200
    # Language preference (latino > castellano > sub)
    if "lat" in text: score += 20
    elif "cast" in text or "esp" in text: score += 15
    elif "sub" in text: score += 5
    # Dual audio bonus
    if "dual" in text: score += 10
    return score


def sort_streams(streams: list[dict]) -> list[dict]:
    """Sort streams by quality (best first)."""
    return sorted(streams, key=_quality_score, reverse=True)


# ============================================================
# Provider search functions
# ============================================================
def _try_flixlatam_movie(imdb_id: str) -> list[dict]:
    """Try FlixLatam with the IMDb ID directly."""
    from providers import flixlatam
    return flixlatam.resolve_movie_streams(imdb_id)


def _try_flixlatam_episode(imdb_id: str, season: int, episode: int) -> list[dict]:
    """Try FlixLatam episode with the IMDb ID directly."""
    from providers import flixlatam
    return flixlatam.resolve_episode_streams(imdb_id, season, episode)


def _try_fanpelis_movie(titles: list[str], year: str) -> list[dict]:
    from providers import fanpelis
    hit = _search_any(lambda q: fanpelis.search(q, item_type="movies"), titles, year)
    return fanpelis.resolve_streams(hit["post_id"]) if hit and hit.get("post_id") else []


def _try_fanpelis_series(titles: list[str], year: str, season: int, episode: int) -> list[dict]:
    from providers import fanpelis
    hit = _search_any(lambda q: fanpelis.search(q, item_type="tvshows"), titles, year)
    if not hit or not hit.get("slug"):
        return []
    info = fanpelis.get_tvshow_detail(hit["slug"])
    if not info or not info.get("post_id"):
        return []
    for ep in fanpelis.get_episodes(info["post_id"]):
        if ep.get("season") == season and ep.get("episode") == episode:
            ep_id = ep.get("_id") or ep.get("id")
            if ep_id:
                return fanpelis.resolve_streams(ep_id)
    return []


def _try_seriesflix_series(titles: list[str], year: str, season: int, episode: int) -> list[dict]:
    from providers import seriesflix
    hit = _search_any(seriesflix.search_series, titles, year)
    return seriesflix.resolve_episode_streams(hit["slug"], season, episode) if hit and hit.get("slug") else []


# Providers ported from Streamflix Reborn (Apache-2.0). Same interface:
#   search(q) -> [{name, slug, type: "movie"|"series", year}], movie_embeds(slug), episode_embeds(slug, s, e)
_ASIAN_LANGS = {"ko", "zh", "cn", "th", "tw", "ja"}


def _try_ported(module: str, titles: list[str], year: str, kind: str,
                season: Optional[int] = None, episode: Optional[int] = None) -> list[dict]:
    import importlib
    mod = importlib.import_module(f"providers.{module}")
    hit = _search_any(lambda q: [r for r in mod.search(q) if r.get("type") == kind], titles, year)
    if not hit or not hit.get("slug"):
        return []
    if kind == "movie":
        return mod.movie_embeds(hit["slug"]) if hasattr(mod, "movie_embeds") else []
    return mod.episode_embeds(hit["slug"], season, episode)


def _is_dorama(info: dict) -> bool:
    return info.get("original_language") in _ASIAN_LANGS and not info.get("is_anime")


def _is_cartoon(info: dict) -> bool:
    # Animation (16) or Kids (10762), not Japanese anime
    ids = info.get("genre_ids") or []
    return (16 in ids or 10762 in ids) and not info.get("is_anime")


def _try_cinecalidad_episode(tmdb_id, season: int, episode: int) -> list[dict]:
    from providers import cinecalidad
    return cinecalidad.videoapp_embeds(tmdb_id, season, episode)


def _try_cinecalidad_movie(titles: list[str], year: str, tmdb_id=None) -> list[dict]:
    from providers import cinecalidad
    # videoapp.zip by TMDB id first: no title search, answers from cloud IPs
    direct = cinecalidad.videoapp_embeds(tmdb_id)
    if direct:
        return direct
    # Some long titles only match by the part before the colon
    variants = titles + [t.split(":")[0].strip() for t in titles if ":" in t]
    hit = _search_any(cinecalidad.search_movies, variants, year)
    return cinecalidad.resolve_movie_streams(hit["slug"]) if hit and hit.get("slug") else []


def _try_sololatino_movie(titles: list[str], year: str) -> list[dict]:
    from providers import sololatino
    results_filter = lambda q: [r for r in sololatino.search(q) if r.get("type") == "movie"]
    hit = _search_any(results_filter, titles, year)
    return sololatino.resolve_movie_streams(hit["slug"]) if hit and hit.get("slug") else []


def _try_tioanime(titles: list[str], episode: int) -> list[dict]:
    from providers import tioanime
    hit = _search_any(tioanime.search_anime, titles)
    return tioanime.get_episode_streams(hit["slug"], episode) if hit and hit.get("slug") else []


def _try_latanime(titles: list[str], episode: int) -> list[dict]:
    from providers import latanime
    hit = _search_any(latanime.search_anime, titles)
    return latanime.get_episode_streams(hit["slug"], episode) if hit and hit.get("slug") else []


# ============================================================
# Aggregator
# ============================================================
_SEARCH_TIMEOUT = int(os.environ.get("SCRAPE_TIMEOUT", "60"))
_EMPTY_CACHE_TTL = 300  # cache "nothing found" for 5 min only, so a transient outage doesn't stick for 1h


def _run_providers(jobs: dict) -> list[dict]:
    """
    jobs = {provider_name: callable}. Runs them in parallel, tags each stream
    with the provider, dedupes by URL and sorts by quality. A slow or broken
    provider never fails the whole request.
    """
    all_streams: list[dict] = []
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(jobs)))
    # copy_context so per-request flags (EMBED_ONLY) reach the worker threads
    futures = {executor.submit(contextvars.copy_context().run, fn): name for name, fn in jobs.items()}
    try:
        for future in concurrent.futures.as_completed(futures, timeout=_SEARCH_TIMEOUT):
            provider = futures[future]
            try:
                streams = future.result() or []
            except Exception as e:
                log.warning(f"Auto-scrape {provider} error: {e}")
                continue
            for s in streams:
                if provider not in s.get("name", ""):
                    s["name"] = f"{s['name']} ({provider})"
                s.setdefault("provider", provider)
            all_streams.extend(streams)
            log.info(f"Auto-scrape {provider}: {len(streams)} streams")
    except concurrent.futures.TimeoutError:
        slow = [futures[f] for f in futures if not f.done()]
        log.warning(f"Auto-scrape timed out after {_SEARCH_TIMEOUT}s waiting for: {', '.join(slow)}")
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    seen_urls = set()
    deduped = []
    for s in all_streams:
        url = s.get("url", "")
        if url and url not in seen_urls:
            seen_urls.add(url)
            deduped.append(s)
    return sort_streams(deduped)


def _finish(item_type: str, cache_id: str, streams: list[dict]) -> list[dict]:
    log.info(f"Verifying {len(streams)} streams for {item_type} {cache_id}...")
    verified = verify_streams_parallel(streams)
    log.info(f"Verified: {len(verified)}/{len(streams)} streams are working")
    set_cached_streams(item_type, cache_id, verified)
    if not verified:
        # Back-date the entry so it expires after _EMPTY_CACHE_TTL instead of _CACHE_TTL
        key = _cache_key(item_type, cache_id)
        _STREAM_CACHE[key] = (time.time() - (_CACHE_TTL - _EMPTY_CACHE_TTL), verified)
    return verified


def _movie_jobs(imdb_id: str) -> dict:
    info = _tmdb_find(imdb_id, is_movie=True) or {}
    titles, year = info.get("titles", []), info.get("year", "")

    jobs = {"FlixLatam": lambda: _try_flixlatam_movie(imdb_id)}
    if titles:
        jobs["Fanpelis"] = lambda: _try_fanpelis_movie(titles, year)
        jobs["CineCalidad"] = lambda: _try_cinecalidad_movie(titles, year, info.get("tmdb_id"))
        jobs["SoloLatino"] = lambda: _try_sololatino_movie(titles, year)
        jobs["PelisflixHd"] = lambda: _try_ported("pelisflixhd", titles, year, "movie")
        if _is_dorama(info):
            jobs["Doramasflix"] = lambda: _try_ported("doramasflix", titles, year, "movie")
        if info.get("is_anime"):
            jobs["AnimeAv1"] = lambda: _try_ported("animeav1", titles, year, "movie")
    return jobs


def find_movie_streams(imdb_id: str) -> list[dict]:
    """
    Find streams for a movie given an IMDb ID, across all providers in parallel:
    FlixLatam (by IMDb ID) + Fanpelis, CineCalidad, SoloLatino (by title, needs TMDB_API_KEY).
    Results are cached for 1 hour (empty results for 5 minutes).
    """
    cached = get_cached_streams("movie", imdb_id)
    if cached is not None:
        return cached
    return _finish("movie", imdb_id, _run_providers(_movie_jobs(imdb_id)))


def find_episode_streams(imdb_id: str, season: int, episode: int) -> list[dict]:
    """
    Find streams for an episode given an IMDb ID:
    FlixLatam (by IMDb ID) + SeriesFlix, Fanpelis (by title), and for anime
    (season 1 only, these sites number episodes per show) TioAnime + Latanime.
    """
    cache_id = f"{imdb_id}:{season}:{episode}"
    cached = get_cached_streams("series", cache_id)
    if cached is not None:
        return cached
    return _finish("series", cache_id, _run_providers(_episode_jobs(imdb_id, season, episode)))


def _episode_jobs(imdb_id: str, season: int, episode: int) -> dict:
    info = _tmdb_find(imdb_id, is_movie=False) or {}
    titles, year = info.get("titles", []), info.get("year", "")

    jobs = {"FlixLatam": lambda: _try_flixlatam_episode(imdb_id, season, episode)}
    if titles:
        jobs["SeriesFlix"] = lambda: _try_seriesflix_series(titles, year, season, episode)
        jobs["Fanpelis"] = lambda: _try_fanpelis_series(titles, year, season, episode)
        if info.get("tmdb_id") and not info.get("is_anime"):
            jobs["CineCalidad"] = lambda: _try_cinecalidad_episode(info["tmdb_id"], season, episode)
        if info.get("is_anime") and season == 1:
            jobs["TioAnime"] = lambda: _try_tioanime(titles, episode)
            jobs["Latanime"] = lambda: _try_latanime(titles, episode)
            jobs["AnimeAv1"] = lambda: _try_ported("animeav1", titles, year, "series", season, episode)
        if not info.get("is_anime"):
            jobs["PelisflixHd"] = lambda: _try_ported("pelisflixhd", titles, year, "series", season, episode)
        if _is_dorama(info):
            jobs["Doramasflix"] = lambda: _try_ported("doramasflix", titles, year, "series", season, episode)
        if _is_cartoon(info):
            jobs["LaCartoons"] = lambda: _try_ported("lacartoons", titles, year, "series", season, episode)
    return jobs


# ============================================================
# Embed pages (for web players such as Suenema)
# ============================================================
def _find_embeds(item_type: str, cache_id: str, jobs_fn) -> list[dict]:
    """
    Same provider search as the stream functions, but returns the embed page
    URLs (to iframe) instead of extracting raw m3u8/mp4. Much faster, works
    for hosts whose direct links are locked to the embed page, and skips the
    verification step (embeds can't be HEAD-checked meaningfully).
    """
    from extractors.hosts import EMBED_ONLY

    cache_type = f"embeds-{item_type}"
    cached = get_cached_streams(cache_type, cache_id)
    if cached is not None:
        return cached
    token = EMBED_ONLY.set(True)
    try:
        streams = _run_providers(jobs_fn())
    finally:
        EMBED_ONLY.reset(token)
    embeds, seen = [], set()
    for s in streams:
        url = s.get("embedUrl") or s.get("url")
        if not url or url in seen or is_blacklisted(url):
            continue
        seen.add(url)
        embeds.append({
            "provider": s.get("provider", ""),
            "name": s.get("name", ""),
            "title": s.get("title", ""),
            "url": url,
        })
    set_cached_streams(cache_type, cache_id, embeds)
    if not embeds:
        _STREAM_CACHE[_cache_key(cache_type, cache_id)] = (time.time() - (_CACHE_TTL - _EMPTY_CACHE_TTL), embeds)
    return embeds


def find_movie_embeds(imdb_id: str) -> list[dict]:
    return _find_embeds("movie", imdb_id, lambda: _movie_jobs(imdb_id))


def find_episode_embeds(imdb_id: str, season: int, episode: int) -> list[dict]:
    cache_id = f"{imdb_id}:{season}:{episode}"
    return _find_embeds("series", cache_id, lambda: _episode_jobs(imdb_id, season, episode))


def find_anime_streams(title: str, episode: int) -> list[dict]:
    """Find streams for an anime episode given a title (TioAnime + Latanime)."""
    return _run_providers({
        "TioAnime": lambda: _try_tioanime([title], episode),
        "Latanime": lambda: _try_latanime([title], episode),
    })
