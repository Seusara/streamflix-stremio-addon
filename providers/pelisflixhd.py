# Ported from Streamflix Reborn (Apache-2.0): app/src/main/java/com/streamflixreborn/streamflix/providers/PelisflixHdProvider.kt
"""
PelisflixHD provider: scrapes pelisflixhd.win (Spanish movies + series).

URL structure (live site, Dec 2026):
  Search:   https://pelisflixhd.win/busqueda/{query}       (substring match, %20 for spaces)
  Movie:    https://pelisflixhd.win/pelicula/{slug}/
  Series:   https://pelisflixhd.win/serie/{slug}/
  Season:   https://pelisflixhd.win/temporada/{slug}-{season}/
  Episode:  https://pelisflixhd.win/episodio/{slug}-{season}x{episode}/
  Players:  #player li.tab-video-item  (one tab per audio: Latino / Castellano / Subtitulado)
              li[data-server] = base64(embed URL)
"""

import re
import base64
import logging
import unicodedata
from typing import Optional
from urllib.parse import quote, urlparse, parse_qs

from utils.urlsafe import is_public_url, same_site
import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE_URL = "https://pelisflixhd.win"
PROVIDER = "PelisflixHd"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}


def _get(url: str, referer: str = None) -> Optional[requests.Response]:
    """GET a URL; returns the response on HTTP 200, else None."""
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
        if r.status_code == 200:
            return r
        log.debug(f"GET {url} -> {r.status_code}")
    except Exception as e:
        log.debug(f"GET {url} failed: {e}")
    return None


def _soup(url: str, referer: str = None) -> Optional[BeautifulSoup]:
    r = _get(url, referer=referer)
    if r is None:
        return None
    return BeautifulSoup(r.text, "html.parser")


def _path(href: str) -> str:
    """Return the path part of a (relative or absolute) href."""
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    return urlparse(href).path if href.startswith("http") else href


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# ============================================================
# Search
# ============================================================
def _parse_results(soup: BeautifulSoup) -> list[dict]:
    out, seen = [], set()
    base_host = urlparse(BASE_URL).netloc
    for a in soup.select("a[href*='/pelicula/'], a[href*='/serie/']"):
        href = (a.get("href") or "").strip()
        # Real results use relative hrefs; absolute links to a mirror domain
        # (pelisflixhd.love) are an unrelated "recommended" filler grid.
        if href.startswith("http") or href.startswith("//"):
            if urlparse(href if href.startswith("http") else "https:" + href).netloc != base_host:
                continue
        m = re.match(r"^/(pelicula|serie)/([^/?#]+)", _path(href))
        if not m:
            continue
        kind, slug = m.group(1), m.group(2)
        key = (kind, slug)
        if key in seen:
            continue
        p = a.select_one(".item-detail p")
        title = p.get_text(strip=True) if p else ""
        if not title:
            img = a.select_one("img")
            title = (img.get("alt") or "").replace("Poster ", "").strip() if img else ""
        if not title:
            continue
        year_el = a.select_one(".card-hover-year, .item-picture .year")
        year = year_el.get_text(strip=True) if year_el else ""
        if not re.fullmatch(r"\d{4}", year):
            year = ""
        seen.add(key)
        out.append({
            "name": title,
            "slug": slug,
            "type": "movie" if kind == "pelicula" else "series",
            "year": year,
        })
    return out


def _search_page(query: str) -> list[dict]:
    soup = _soup(f"{BASE_URL}/busqueda/{quote(query.strip(), safe='')}")
    return _parse_results(soup) if soup else []


def search(query: str) -> list[dict]:
    """
    Search the site. The site does a literal substring match, so a query like
    "Dune Parte Dos" misses "Dune: Parte dos" and "la profecia" misses
    "La profecía". If the full query returns nothing, retry with the part
    before ':' and then with the longest word, filtering by normalized tokens.
    """
    try:
        query = (query or "").strip()
        if not query:
            return []
        results = _search_page(query)
        if results:
            return results

        tokens = _norm(query).split()
        if not tokens:
            return []
        fallbacks = []
        head = query.split(":")[0].strip()
        if head and head != query:
            fallbacks.append(head)
        words = [w for w in re.split(r"[\s:,.\-]+", query) if len(_norm(w)) >= 3]
        if words:
            longest = max(words, key=lambda w: len(w))
            if longest not in fallbacks:
                fallbacks.append(longest)

        for fb in fallbacks:
            res = _search_page(fb)
            filtered = [r for r in res if all(t in _norm(r["name"]).split() for t in tokens)]
            if filtered:
                return filtered
        return []
    except Exception as e:
        log.warning(f"PelisflixHd search failed for {query!r}: {e}")
        return []


# ============================================================
# Embeds
# ============================================================
_HOST_NAMES = {
    "voe": "Voe", "filemoon": "Filemoon", "streamwish": "Streamwish",
    "nupload": "Nupload", "dood": "Doodstream", "streamtape": "Streamtape",
    "vidhide": "Vidhide", "mixdrop": "Mixdrop", "uqload": "Uqload",
    "okru": "Okru", "ok": "Okru", "waaw": "Netu", "netu": "Netu",
}


def _server_name(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    parts = [p for p in host.split(".") if p not in ("www", "")]
    label = parts[-2] if len(parts) >= 2 else (parts[0] if parts else "Server")
    for key, name in _HOST_NAMES.items():
        if label.startswith(key):
            return name
    return label.capitalize()


def _unwrap(url: str) -> str:
    """nupload.my/iframe/?url=<real embed> -> <real embed>."""
    try:
        u = urlparse(url)
        if "/iframe" in u.path:
            inner = parse_qs(u.query).get("url", [""])[0]
            if inner.startswith("http"):
                return inner
    except Exception:
        pass
    return url


def _lang_tag(tab) -> str:
    text = ""
    img = tab.select_one("img")
    if img:
        text += " " + (img.get("alt") or "") + " " + (img.get("src") or "")
    name = tab.select_one(".tab-item-name")
    if name:
        text += " " + name.get_text(" ", strip=True)
    t = _norm(text)
    if "latino" in t or re.search(r"\blat\b", t):
        return "LAT"
    if "castellano" in t or re.search(r"\bcas\b", t) or "espana" in t:
        return "CAST"
    if "subtitulado" in t or re.search(r"\bsub\b", t) or "vose" in t:
        return "SUB"
    return ""


def _decode(encoded: str) -> str:
    encoded = (encoded or "").strip()
    if not encoded:
        return ""
    try:
        encoded += "=" * (-len(encoded) % 4)
        return base64.b64decode(encoded).decode("utf-8", "ignore").strip()
    except Exception:
        return ""


def _embeds_from_soup(soup: BeautifulSoup) -> list[dict]:
    out, seen = [], set()
    player = soup.select_one("#player")
    if not player:
        return []
    tabs = player.select("li.tab-video-item") or [player]
    for tab in tabs:
        lang = _lang_tag(tab) if tab is not player else ""
        for li in tab.select("li[data-server]"):
            url = _decode(li.get("data-server"))
            if url.startswith("//"):
                url = "https:" + url
            if not url.startswith("http"):
                continue
            url = _unwrap(url)
            if url in seen or not is_public_url(url):
                continue
            seen.add(url)
            server = _server_name(url)
            tag = f" [{lang}]" if lang else ""
            title_lang = f" · {lang}" if lang else ""
            out.append({
                "name": f"StreamFlix{tag} {server} ({PROVIDER})",
                "title": f"{PROVIDER} • {server}{title_lang}",
                "url": url,
                "embedUrl": url,
            })
    return out


def movie_embeds(slug: str) -> list[dict]:
    try:
        soup = _soup(f"{BASE_URL}/pelicula/{slug}/")
        return _embeds_from_soup(soup) if soup else []
    except Exception as e:
        log.warning(f"PelisflixHd movie_embeds failed for {slug}: {e}")
        return []


def _find_episode_url(slug: str, season: int, episode: int) -> Optional[str]:
    """Walk serie -> temporada -> episodio links (fallback when the direct URL fails)."""
    show_url = f"{BASE_URL}/serie/{slug}/"
    soup = _soup(show_url)
    if not soup:
        return None
    season_path = None
    for a in soup.select("a[href*='/temporada/']"):
        path = _path(a.get("href"))
        m = re.search(r"-(\d+)/?$", path) or re.search(r"Temporada\s+(\d+)", a.get_text(" "), re.I)
        if m and int(m.group(1)) == season:
            season_path = path
            break
    if not season_path:
        return None
    season_url = same_site(BASE_URL, season_path, "/temporada/")
    if not season_url:
        return None
    ssoup = _soup(season_url, referer=show_url)
    if not ssoup:
        return None
    for a in ssoup.select("a[href*='/episodio/']"):
        path = _path(a.get("href"))
        code = " ".join(s.get_text(strip=True) for s in a.select("span")) + " " + path
        m = re.search(r"(\d+)x(\d+)", code, re.I)
        if m and int(m.group(1)) == season and int(m.group(2)) == episode:
            return same_site(BASE_URL, path, "/episodio/")
    return None


def episode_embeds(slug: str, season: int, episode: int) -> list[dict]:
    try:
        season, episode = int(season), int(episode)
        soup = _soup(f"{BASE_URL}/episodio/{slug}-{season}x{episode}/")
        embeds = _embeds_from_soup(soup) if soup else []
        if embeds:
            return embeds
        ep_url = _find_episode_url(slug, season, episode)
        if not ep_url:
            return []
        soup = _soup(ep_url)
        return _embeds_from_soup(soup) if soup else []
    except Exception as e:
        log.warning(f"PelisflixHd episode_embeds failed for {slug} {season}x{episode}: {e}")
        return []
