"""
URL checks for links scraped from third-party pages.

Embed URLs come out of other sites' HTML/JSON. In /embeds they only go to the viewer's
browser, but /stream may fetch them server-side (verify_stream), and some providers follow
in-site links. So a scraped URL must be http(s) to a public host, and in-site navigation must
stay on the provider's own host.
"""
import ipaddress
from urllib.parse import urljoin, urlparse

_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".arpa")


def is_public_url(url: str) -> bool:
    """http(s) URL whose host is a name or a global IP (no localhost, private, link-local...)."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower().rstrip(".")
    if p.scheme not in ("http", "https") or not host or "@" in (p.netloc or ""):
        return False
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host  # a dotted name; bare intranet names are rejected


def same_site(base: str, href: str, path_prefix: str = "/") -> str | None:
    """urljoin(base, href) if it stays on base's scheme+host under path_prefix, else None."""
    if not href:
        return None
    url = urljoin(base.rstrip("/") + "/", href)
    b, u = urlparse(base), urlparse(url)
    if u.scheme != b.scheme or (u.hostname or "").lower() != (b.hostname or "").lower():
        return None
    return url if u.path.startswith(path_prefix) else None
