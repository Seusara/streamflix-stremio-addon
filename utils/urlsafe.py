"""
URL checks for links scraped from third-party pages.

Embed URLs come out of other sites' HTML/JSON. In /embeds they only go to the viewer's
browser, but /stream may fetch them server-side (verify_stream), and some providers follow
in-site links. So a scraped URL must be http(s) to a public host, and in-site navigation must
stay on the provider's own host.
"""
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse

_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".arpa")
# backslash, whitespace and control characters: parsers disagree on them
_UNSAFE_CHARS = re.compile(r"[\\\s\x00-\x1f\x7f]")


def is_public_url(url: str) -> bool:
    """http(s) URL whose host is a name or a global IP (no localhost, private, link-local...)."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower().rstrip(".")
    if p.scheme not in ("http", "https") or not host or "@" in (p.netloc or ""):
        return False
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES) or _UNSAFE_CHARS.search(url):
        return False
    # plain ASCII hostname syntax only: full-width digits or %-escapes could be normalised into an IP later
    if not (host.startswith("[") or ":" in host) and not re.fullmatch(r"[a-z0-9._-]+", host):
        return False
    if host.startswith("[") or ":" in host:  # IPv6 literal
        try:
            return ipaddress.ip_address(host.strip("[]")).is_global
        except ValueError:
            return False
    # IPv4 in any spelling the resolver may accept ("127.1", "0x7f.0.0.1", "2130706433", "0177.0.0.1"):
    # if every label is numeric-ish, normalise it with inet_aton rules and check the address
    if re.fullmatch(r"[0-9a-fx.]+", host) and all(re.fullmatch(r"0x[0-9a-f]*|[0-9]+", l) for l in host.split(".") if l):
        try:
            return ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host))).is_global
        except (OSError, ValueError):
            return False
    # a dotted name whose last label is a real TLD-like word (not numeric/hex); bare intranet names are rejected
    return "." in host and not re.fullmatch(r"0x[0-9a-f]*|[0-9]+", host.rsplit(".", 1)[-1])


def same_site(base: str, href: str, path_prefix: str = "/") -> str | None:
    """urljoin(base, href) if it stays on base's scheme+host under path_prefix, else None."""
    if not href or _UNSAFE_CHARS.search(href):
        return None
    url = urljoin(base.rstrip("/") + "/", href)
    try:
        b, u = urlparse(base), urlparse(url)
        same_port = (u.port or 0) == (b.port or 0)
    except ValueError:
        return None
    if "@" in u.netloc or not same_port:
        return None
    if u.scheme != b.scheme or (u.hostname or "").lower() != (b.hostname or "").lower():
        return None
    return url if u.path.startswith(path_prefix) else None
