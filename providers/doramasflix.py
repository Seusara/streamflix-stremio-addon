# Ported from Streamflix Reborn (Apache-2.0): app/src/main/java/com/streamflixreborn/streamflix/providers/DoramasflixProvider.kt
"""
Doramasflix provider: Asian dramas and movies in Spanish (doramasflix.in).

The Kotlin provider talked to a GraphQL API at sv1.fluxcedene.net/api/gql. That
origin now answers 502 (checked Dec 2026), and the site itself became a Next.js
App Router app that renders everything server side, so this port reads the site:

  Search:   /buscar?q=QUERY                 -> RSC payload "initialData" (tab doramas)
            /buscar?q=QUERY&tab=peliculas   -> same, movies
  Episode:  /episodios/{slug}-{S}x{E}       -> RSC payload "initialLinks" + "listServers"
  Movie:    /peliculas-online/{slug}        -> movie _id + "listServers"; the links come
            from the Next.js server action getMovieLinks (POST to the page with a
            `Next-Action` header, body [{"brandHost", "movie_id"}]).

Each link is an embedshortener.co/e/<JWT> URL whose payload carries the real
host embed URL in base64 (voe.sx/e/..., streamtape.com/e/..., ok.ru/videoembed/...).
We return that decoded embed URL (the shortener token expires after ~2 days) and
fall back to the shortener URL if it cannot be decoded. Nothing is resolved to
m3u8/mp4 here.

Slugs: series "doramas-online/{slug}" style ids are accepted but the bare slug
(e.g. "goblin", "reply-1988") is what search() returns.
"""

import re
import json
import base64
import logging
import concurrent.futures
from typing import Optional
from urllib.parse import quote, urlparse

from utils.urlsafe import is_public_url, same_site
import requests

log = logging.getLogger(__name__)

BASE_URL = "https://doramasflix.in"
BRAND_HOST = "doramasflix.in"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}
TIMEOUT = 10

# Next.js server action ids (change on every site deploy; rediscovered from the JS
# chunks when the cached one stops working, see _action_id()).
_ACTIONS = {
    "getMovieLinks": "4001add532f83d7cda1cff9c6e163b7f1fe6fc48e1",
    "getEpisodeLinks": "408ab63d99cf29869f8ccf431e60549f9e0f62947d",
}

# Legacy GraphQL API constants from the Kotlin provider (API currently down; kept
# for reference / in case it comes back).
LEGACY_API_URL = "https://sv1.fluxcedene.net/api/gql"
LEGACY_API_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "platform": "doramasflix",
    "authorization": "Bear",
    "x-access-jwt-token": "",
    "x-access-platform": "RxARncfg1S_MdpSrCvreoLu_SikCGMzE1NzQzODc3NjE2MQ==",
}

# Language code_flix -> addon tag. Original-audio tracks (Korean, Japanese, ...)
# come with Spanish subtitles on this site, so they are [SUB].
_LANGS = {
    "38": "LAT",
    "37": "CAST",
    "192": "SUB",
    "36": "SUB",       # English audio
    "1327": "SUB",     # Portuguese
    "13109": "SUB",    # Korean
    "13110": "SUB",    # Japanese
    "13111": "SUB",    # Mandarin
    "13112": "SUB",    # Thai
    "13113": "SUB",    # Filipino
    "13114": "SUB",    # Indonesian
    "343422": "SUB",   # Vietnamese
}
_LANG_ORDER = {"LAT": 0, "CAST": 1, "SUB": 2}

# Server code_flix -> name (from the site's listServers; the page copy wins).
_SERVERS = {
    "7286": "Dood", "958695": "Filemoon", "453634": "Mega", "3889": "Mixdrop",
    "1234": "Mp4Upload", "1113": "Ok", "4721": "Primeload", "8309": "Streamtape",
    "38585": "Streamwish", "1233": "Uqload", "576857": "VidHide", "1230": "Voe",
}

_HEX24 = re.compile(r"^[0-9a-fA-F]{24}$")
_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')


# ============================================================
# HTTP
# ============================================================
def _get(url: str, referer: Optional[str] = None) -> Optional[requests.Response]:
    url = url if url.startswith("http") else BASE_URL + url
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT)
        if r.status_code != 200:
            log.debug(f"GET {url} -> {r.status_code}")
            return None
        return r
    except Exception as e:
        log.warning(f"GET {url} failed: {e}")
        return None


def _post(url: str, json_body, headers: Optional[dict] = None) -> Optional[requests.Response]:
    url = url if url.startswith("http") else BASE_URL + url
    h = dict(HEADERS)
    if headers:
        h.update(headers)
    try:
        # requests keeps a caller-supplied Content-Type when json= is used
        r = requests.post(url, json=json_body, headers=h, timeout=TIMEOUT)
        if r.status_code != 200:
            log.debug(f"POST {url} -> {r.status_code}")
            return None
        return r
    except Exception as e:
        log.warning(f"POST {url} failed: {e}")
        return None


# ============================================================
# RSC payload helpers
# ============================================================
def _rsc_strings(html: str) -> list[str]:
    """Decoded self.__next_f.push([1, "..."]) strings of a Next.js App Router page."""
    out = []
    for m in _PUSH_RE.finditer(html or ""):
        try:
            out.append(json.loads(m.group(1)))
        except Exception:
            continue
    return out


def _rsc_find(chunks: list[str], key: str, want=None):
    """First JSON value stored under "key": in the RSC strings (that passes want), or None."""
    needle = f'"{key}":'
    dec = json.JSONDecoder()
    for s in chunks:
        start = 0
        while True:
            i = s.find(needle, start)
            if i < 0:
                break
            start = i + 1
            try:
                val = dec.raw_decode(s[i + len(needle):])[0]
            except Exception:
                continue
            if want is None or want(val):
                return val
    return None


def _has_id(v) -> bool:
    return isinstance(v, dict) and bool(_HEX24.match(str(v.get("_id") or "")))


def _server_names(chunks: list[str]) -> dict:
    names = dict(_SERVERS)
    servers = _rsc_find(chunks, "listServers", lambda v: isinstance(v, list))
    if isinstance(servers, list):
        for s in servers:
            if isinstance(s, dict) and s.get("code_flix") and s.get("name"):
                names[str(s["code_flix"])] = s["name"]
    return names


def _decode_link(link: str) -> str:
    """embedshortener.co/e/<JWT> -> real embed URL from the JWT payload."""
    try:
        if "embedshortener" not in link:
            return link
        token = link.rstrip("/").split("/e/")[-1]
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        real = base64.b64decode(data["link"] + "=" * (-len(data["link"]) % 4)).decode("utf-8").strip()
        if real.startswith("//"):
            real = "https:" + real
        return real if real.startswith("http") else link
    except Exception:
        return link


def _host_name(url: str) -> str:
    try:
        host = urlparse(url).hostname or ""
        part = next(p for p in host.split(".") if p != "www")
        return part[:1].upper() + part[1:]
    except Exception:
        return "Server"


def _build_embeds(links, names: dict) -> list[dict]:
    out, seen = [], set()
    for item in links or []:
        if not isinstance(item, dict):
            continue
        raw = (item.get("embed") or "").strip() or (item.get("link") or "").strip()
        if not raw or raw.endswith("/e/"):
            continue
        url = _decode_link(raw)
        if not url.startswith("https://") and not url.startswith("http://"):
            continue
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        if url in seen or not is_public_url(url):
            continue
        seen.add(url)
        lang = _LANGS.get(str(item.get("lang") or ""), "SUB")
        server = names.get(str(item.get("server") or "")) or _host_name(url)
        out.append({
            "name": f"StreamFlix [{lang}] {server} (Doramasflix)",
            "title": f"Doramasflix • {server} · {lang}",
            "url": url,
            "embedUrl": url,
            "_lang": lang,
            "_rec": bool(item.get("is_recommended")),
        })
    out.sort(key=lambda e: (_LANG_ORDER.get(e["_lang"], 9), not e["_rec"]))
    for e in out:
        e.pop("_lang", None)
        e.pop("_rec", None)
    return out


# ============================================================
# Server actions
# ============================================================
_ACTION_RE = r'createServerReference\)\("([0-9a-f]{40,})"[^"]*"%s"'


def _discover_action(page_html: str, name: str) -> Optional[str]:
    """Find a server action id in the page's JS chunks (after a site deploy)."""
    chunks = sorted(set(re.findall(r'/_next/static/chunks/[^"\\\s]+\.js', page_html or "")))
    if not chunks:
        return None
    pat = re.compile(_ACTION_RE % re.escape(name))

    def scan(path):
        r = _get(path)
        if r is None:
            return None
        m = pat.search(r.text)
        return m.group(1) if m else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for found in pool.map(scan, chunks):
            if found:
                return found
    return None


def _parse_action_result(text: str):
    """RSC action reply: lines like `0:{...}` and `1:[...]`; return the `1:` value."""
    for line in (text or "").splitlines():
        if line.startswith("1:"):
            try:
                return json.loads(line[2:])
            except Exception:
                return None
    return None


def _call_action(page_path: str, name: str, args: dict, page_html: str = ""):
    """POST a Next.js server action on page_path; rediscover the id once if stale."""
    url = BASE_URL + page_path

    def call(action_id):
        r = _post(url, [args], headers={
            "Next-Action": action_id,
            "Content-Type": "text/plain;charset=UTF-8",
            "Accept": "text/x-component",
            "Origin": BASE_URL,
            "Referer": url,
        })
        return _parse_action_result(r.text) if r is not None else None

    result = call(_ACTIONS[name])
    if isinstance(result, list):
        return result
    fresh = _discover_action(page_html, name)
    if fresh and fresh != _ACTIONS[name]:
        _ACTIONS[name] = fresh
        result = call(fresh)
        if isinstance(result, list):
            return result
    return []


# ============================================================
# Public interface
# ============================================================
def _clean_slug(slug: str) -> str:
    s = (slug or "").strip()
    for prefix in (BASE_URL, "https://doramasflix.in", "/", "peliculas-online/", "doramas-online/",
                   "variedades-online/", "dorama/", "pelicula/", "series/"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return s.strip("/")


def _search_tab(query: str, tab: str) -> list[dict]:
    path = f"/buscar?q={quote(query)}" + (f"&tab={tab}" if tab else "")
    r = _get(path)
    if r is None:
        return []
    data = _rsc_find(_rsc_strings(r.text), "initialData", lambda v: isinstance(v, dict) and "data" in v)
    if not isinstance(data, dict):
        return []
    kind = "movie" if data.get("tab") == "peliculas" else "series"
    if tab == "peliculas" and kind != "movie":
        return []
    out = []
    for it in ((data.get("data") or {}).get("items") or []):
        if not isinstance(it, dict) or not it.get("slug"):
            continue
        name = it.get("name") or it.get("name_es") or it["slug"]
        date = it.get("first_air_date") or it.get("release_date") or ""
        year = str(it.get("year") or (date[:4] if re.match(r"^\d{4}", str(date)) else ""))
        out.append({"name": name, "slug": it["slug"], "type": kind, "year": year})
    return out


def search(query: str) -> list[dict]:
    try:
        if not (query or "").strip():
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            series_f = pool.submit(_search_tab, query, "")
            movies_f = pool.submit(_search_tab, query, "peliculas")
            return series_f.result() + movies_f.result()
    except Exception as e:
        log.warning(f"doramasflix search failed: {e}")
        return []


def _episode_page(slug: str, season: int, episode: int) -> Optional[str]:
    r = _get(f"/episodios/{slug}-{season}x{episode}")
    if r is not None:
        return r.text
    # Fallback: find the episode link on the series page
    page = _get(f"/doramas-online/{slug}") or _get(f"/variedades-online/{slug}")
    if page is None:
        return None
    m = re.search(rf'/episodios/([a-z0-9-]+-{season}x{episode})(?=["\\?])', page.text)
    if not m:
        return None
    r = _get(f"/episodios/{m.group(1)}")
    return r.text if r is not None else None


def episode_embeds(slug: str, season: int, episode: int) -> list[dict]:
    try:
        slug = _clean_slug(slug)
        html = _episode_page(slug, int(season), int(episode))
        if not html:
            return []
        chunks = _rsc_strings(html)
        names = _server_names(chunks)
        links = _rsc_find(chunks, "initialLinks", lambda v: isinstance(v, list))
        if not links:
            ep = _rsc_find(chunks, "episode", _has_id)
            ep_id = ep.get("_id") if isinstance(ep, dict) else None
            if ep_id and _HEX24.match(ep_id):
                path = f"/episodios/{ep.get('slug') or f'{slug}-{season}x{episode}'}"
                links = _call_action(path, "getEpisodeLinks",
                                     {"brandHost": BRAND_HOST, "episode_id": ep_id}, html)
        return _build_embeds(links, names)
    except Exception as e:
        log.warning(f"doramasflix episode_embeds failed: {e}")
        return []


def movie_embeds(slug: str) -> list[dict]:
    try:
        slug = _clean_slug(slug)
        path = f"/peliculas-online/{slug}"
        r = _get(path)
        if r is None:
            return []
        chunks = _rsc_strings(r.text)
        names = _server_names(chunks)
        movie = _rsc_find(chunks, "movie", _has_id)
        movie_id = movie.get("_id") if isinstance(movie, dict) else None
        if not movie_id:
            m = re.search(r'\\"_id\\":\\"([0-9a-f]{24})\\"', r.text)
            movie_id = m.group(1) if m else None
        links = (movie or {}).get("links_online") if isinstance(movie, dict) else None
        if not links and movie_id:
            links = _call_action(path, "getMovieLinks",
                                 {"brandHost": BRAND_HOST, "movie_id": movie_id}, r.text)
        return _build_embeds(links, names)
    except Exception as e:
        log.warning(f"doramasflix movie_embeds failed: {e}")
        return []
