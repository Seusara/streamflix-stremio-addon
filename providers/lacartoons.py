# Ported from Streamflix Reborn (Apache-2.0): app/src/main/java/com/streamflixreborn/streamflix/providers/LaCartoonsProvider.kt
"""
LaCartoons provider: classic cartoons dubbed in Latin-American Spanish (lacartoons.com).

URL structure (Rails site, no Cloudflare):
  Search:   /?Titulo=QUERY          cards: div.conjuntos-series a[href^="/serie/"] > div.serie
                                    (p.nombre-serie = title, span.marcador-ano = year)
  Series:   /serie/{id}             section.contenedor-episodio-temporada:
                                      h4.accordion[data-temporada-id]  "Temporada N"
                                      div.episodio-panel ul.listas-de-episodion li a
                                        href=/serie/capitulo/{cid}?t=N, text "Capitulo X- Title"
  Episode:  /serie/capitulo/{cid}?t=N   one <iframe src="https://host/embed/..."> player

Series only (the site has no movies). The slug is the numeric series id ("141").
"""

import re
import logging
from typing import Optional
from urllib.parse import urljoin, quote_plus, urlparse

from utils.urlsafe import is_public_url, same_site
import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE_URL = "https://www.lacartoons.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "es-419,es;q=0.9"}


def _get(url: str, referer: Optional[str] = None) -> Optional[requests.Response]:
    """GET a URL (absolute or site-relative) on lacartoons.com; None on error/non-200."""
    url = url if url.startswith("http") else urljoin(BASE_URL, url)
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code != 200:
            log.debug(f"GET {url} -> {r.status_code}")
            return None
        return r
    except Exception as e:
        log.warning(f"GET {url} failed: {e}")
        return None


def _slug_from_href(href: str) -> Optional[str]:
    m = re.search(r"/serie/(\d+)(?:[/?#]|$)", href or "")
    return m.group(1) if m else None


def search(query: str) -> list[dict]:
    """Title search via /?Titulo=. The site returns all matches on one page."""
    try:
        if not query or not query.strip():
            return []
        r = _get(f"{BASE_URL}/?Titulo={quote_plus(query.strip())}")
        if not r:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out, seen = [], set()
        for container in soup.select("div.conjuntos-series"):
            for a in container.select('a[href*="/serie/"]'):
                slug = _slug_from_href(a.get("href", ""))
                card = a.select_one("div.serie")
                if not slug or not card or slug in seen:
                    continue
                name_el = card.select_one("p.nombre-serie")
                name = name_el.get_text(strip=True) if name_el else ""
                if not name:
                    continue
                year_el = card.select_one("span.marcador-ano")
                year = year_el.get_text(strip=True) if year_el else ""
                if not re.fullmatch(r"\d{4}", year):
                    year = ""
                seen.add(slug)
                out.append({"name": name, "slug": slug, "type": "series", "year": year})
        return out
    except Exception as e:
        log.warning(f"lacartoons search({query!r}) failed: {e}")
        return []


def _episode_number(text: str) -> Optional[int]:
    m = re.search(r"Cap[ií]tulo\s+(\d+)", text or "", re.I)
    return int(m.group(1)) if m else None


def _find_episode_url(soup: BeautifulSoup, season: int, episode: int) -> Optional[str]:
    """Locate the /serie/capitulo/ link for (season, episode) on a series page."""
    section = soup.select_one("section.contenedor-episodio-temporada") or soup
    headers = section.select("h4.accordion")
    panels = section.select("div.episodio-panel")

    links = []
    # Match the "Temporada N" header (falls back to data-temporada-id, then position).
    for idx, h4 in enumerate(headers):
        m = re.search(r"Temporada\s+(\d+)", h4.get_text(" ", strip=True), re.I)
        num = int(m.group(1)) if m else None
        if num is None and (h4.get("data-temporada-id") or "").isdigit():
            num = int(h4["data-temporada-id"])
        if num is None:
            num = idx + 1
        if num == season:
            panel = h4.find_next_sibling("div", class_="episodio-panel")
            if panel is None and idx < len(panels):
                panel = panels[idx]
            if panel is not None:
                links = panel.select("ul.listas-de-episodion li a")
            break
    if not links:
        # Kotlin fallback: links carrying ?t=season anywhere on the page.
        links = [a for a in soup.select("ul.listas-de-episodion li a")
                 if re.search(rf"[?&]t={season}(?:&|$)", a.get("href", ""))]
    if not links and season == 1 and not headers:
        links = soup.select("ul.listas-de-episodion li a")
    if not links:
        return None

    for a in links:
        if _episode_number(a.get_text(" ", strip=True)) == episode and a.get("href"):
            return same_site(BASE_URL, a["href"], "/serie/capitulo/")
    # No "Capitulo X" label matched: fall back to list position.
    if 1 <= episode <= len(links) and links[episode - 1].get("href"):
        if all(_episode_number(a.get_text(" ", strip=True)) is None for a in links):
            return same_site(BASE_URL, links[episode - 1]["href"], "/serie/capitulo/")
    return None


def _server_name(url: str) -> str:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    label = host.split(".")[0] if host else "Player"
    return label[:1].upper() + label[1:]


def episode_embeds(slug: str, season: int, episode: int) -> list[dict]:
    try:
        series_url = f"{BASE_URL}/serie/{slug}"
        r = _get(series_url)
        if not r:
            return []
        ep_url = _find_episode_url(BeautifulSoup(r.text, "html.parser"), int(season), int(episode))
        if not ep_url:
            return []
        r = _get(ep_url, referer=series_url)
        if not r:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out, seen = [], set()
        for iframe in soup.select("iframe[src]"):
            src = (iframe.get("src") or "").strip()
            if src.startswith("//"):
                src = "https:" + src
            if not is_public_url(src) or src in seen:
                continue
            seen.add(src)
            server = _server_name(src)
            out.append({
                "name": f"StreamFlix [LAT] {server} (LaCartoons)",
                "title": f"LaCartoons • {server} · LAT",
                "url": src,
                "embedUrl": src,
            })
        return out
    except Exception as e:
        log.warning(f"lacartoons episode_embeds({slug}, {season}, {episode}) failed: {e}")
        return []
