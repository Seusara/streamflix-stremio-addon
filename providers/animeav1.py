# Ported from Streamflix Reborn (Apache-2.0): app/src/main/java/com/streamflixreborn/streamflix/providers/AnimeAv1Provider.kt
"""
AnimeAv1 provider: animeav1.com (Spanish anime, Latino dub + Japanese with subs).

URL structure (SvelteKit site):
  Search:   /catalogo?search=QUERY               (HTML, <article> cards)
  Media:    /media/{slug}/__data.json            (SvelteKit devalue JSON, show info)
  Episode:  /media/{slug}/{N}/__data.json        (devalue JSON with embeds)

Episode JSON: one node's data array starts with
  {"media": i, "episode": j, "embeds": k, "downloads": l}
data[k] is {"SUB": a, "DUB": b}; data[a] / data[b] are lists of indexes of
{"server": x, "url": y} objects whose values are again indexes into data.
"DUB" is the Latino Spanish dub -> tagged [LAT]; "SUB" -> [SUB].

Episodes are numbered per show (each season is its own /media/{slug}), so the
season argument is ignored. Movies are a media with a single episode 1.
Embeds are returned as iframe player URLs (not resolved).
"""

import re
import logging
from typing import Optional
from urllib.parse import quote, urljoin

from utils.urlsafe import is_public_url, same_site
import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE_URL = "https://animeav1.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}

# Site group key -> our language tag, in output order (LAT first).
_GROUPS = (("DUB", "LAT"), ("SUB", "SUB"))


def _get(url: str, referer: Optional[str] = None) -> Optional[requests.Response]:
    """GET a URL (absolute or path on animeav1.com). None on error / non-200."""
    url = url if url.startswith("http") else urljoin(BASE_URL, url)
    headers = dict(HEADERS)
    headers["Referer"] = referer or BASE_URL + "/"
    try:
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code != 200:
            log.debug(f"GET {url} -> {r.status_code}")
            return None
        return r
    except Exception as e:
        log.warning(f"GET {url} failed: {e}")
        return None


# ============================================================
# Search
# ============================================================
def search(query: str) -> list[dict]:
    """Search the catalog. Returns [{name, slug, type, year}]."""
    try:
        if not query or not query.strip():
            return []
        r = _get(f"{BASE_URL}/catalogo?search={quote(query.strip())}")
        if r is None:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        results, seen = [], set()
        for art in soup.select("article"):
            a = art.select_one("a[href*='/media/']")
            if not a:
                continue
            m = re.search(r"/media/([^/?#]+)", a.get("href", ""))
            if not m:
                continue
            slug = m.group(1)
            if slug in seen:
                continue
            seen.add(slug)
            h3 = art.select_one("h3")
            name = h3.get_text(strip=True) if h3 else slug
            badge = art.select_one("div.bg-line")
            kind = badge.get_text(strip=True) if badge else ""
            typ = "movie" if kind.lower().startswith("pel") else "series"
            # Catalog cards carry no year; fetching it would cost one request per result.
            results.append({"name": name, "slug": slug, "type": typ, "year": ""})
        return results
    except Exception as e:
        log.warning(f"animeav1 search({query!r}) failed: {e}")
        return []


# ============================================================
# Embeds
# ============================================================
def _load_data(url: str, referer: Optional[str] = None) -> Optional[list]:
    """Fetch a SvelteKit __data.json and return the list of node data arrays."""
    r = _get(url, referer=referer)
    if r is None:
        return None
    try:
        nodes = r.json().get("nodes") or []
    except Exception:
        return None
    return [n["data"] for n in nodes if isinstance(n, dict) and isinstance(n.get("data"), list)]


def _embeds_from_data(datas: list) -> list[dict]:
    for data in datas:
        head = data[0] if data else None
        if not (isinstance(head, dict) and "embeds" in head):
            continue
        groups = data[head["embeds"]]
        if not isinstance(groups, dict):
            return []
        out, seen = [], set()
        for key, tag in _GROUPS:
            idx = groups.get(key)
            if not isinstance(idx, int) or idx < 0:
                continue
            lst = data[idx]
            if not isinstance(lst, list):
                continue
            for oi in lst:
                try:
                    obj = data[oi]
                    server = str(data[obj["server"]]).strip()
                    url = str(data[obj["url"]]).strip()
                except Exception:
                    continue
                if not is_public_url(url) or (tag, url) in seen:
                    continue
                seen.add((tag, url))
                out.append({
                    "name": f"StreamFlix [{tag}] {server} (AnimeAv1)",
                    "title": f"AnimeAv1 • {server} · {tag}",
                    "url": url,
                    "embedUrl": url,
                })
        return out
    return []


def _embeds_for(slug: str, number: int) -> list[dict]:
    page = f"{BASE_URL}/media/{slug}/{number}"
    datas = _load_data(page + "/__data.json", referer=page)
    return _embeds_from_data(datas) if datas else []


def episode_embeds(slug: str, season: int, episode: int) -> list[dict]:
    """Embeds for episode N of a show (season ignored; site numbers per show)."""
    try:
        return _embeds_for(slug, int(episode))
    except Exception as e:
        log.warning(f"animeav1 episode_embeds({slug}, {season}, {episode}) failed: {e}")
        return []


def movie_embeds(slug: str) -> list[dict]:
    """Movies are a media with one episode (normally number 1)."""
    try:
        res = _embeds_for(slug, 1)
        if res:
            return res
        # Fallback: read the media's episode list and try its first number.
        datas = _load_data(f"{BASE_URL}/media/{slug}/__data.json") or []
        for data in datas:
            head = data[0] if data else None
            if not (isinstance(head, dict) and "media" in head):
                continue
            media = data[head["media"]]
            eps = data[media["episodes"]] if isinstance(media, dict) and "episodes" in media else []
            for ei in eps or []:
                num = data[data[ei]["number"]]
                if str(num) != "1":
                    return _embeds_for(slug, int(num))
                break
        return []
    except Exception as e:
        log.warning(f"animeav1 movie_embeds({slug}) failed: {e}")
        return []
