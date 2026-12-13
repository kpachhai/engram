"""Fetch one web page a user named on the command line (ADR 015).

This is the only network call ``engram ingest`` makes, and it is made only for a URL the
user typed: nothing reads a URL out of a document, a page or a config and fetches it. The
request is a plain GET over http or https. Redirects are followed one hop at a time, at
most :data:`MAX_REDIRECTS`, and each hop is checked again: it stays on http or https, and
a page served over https never redirects to plain http. The body is read in a stream and
the fetch stops as soon as it passes the size cap, whatever the server said its length was.
A URL carrying a user name or password is refused, because the credentials would land in
the thought's provenance; the fragment is dropped, because a server never sees it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import httpx

from engram import __version__
from engram.errors import IngestError

#: Most redirects one fetch follows.
MAX_REDIRECTS: Final[int] = 5
#: Longest one fetch may take to connect, and separately to receive each part of the body.
FETCH_TIMEOUT_SECONDS: Final[float] = 30.0
#: Largest body fetched when a caller of :func:`fetch_url` sets no cap: 20 MiB. ``engram
#: ingest`` always passes its ``--max-bytes`` cap, so a page it fetches shares the file cap.
DEFAULT_MAX_FETCH_BYTES: Final[int] = 20 * 1024 * 1024

_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
_REDIRECT_CODES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_HEADERS: Final[dict[str, str]] = {
    "User-Agent": f"engram/{__version__}",
    "Accept": (
        "text/html, application/xhtml+xml, text/plain, text/markdown, application/pdf, */*;q=0.5"
    ),
}


@dataclass(frozen=True)
class Fetched:
    """A fetched body: the URL it was finally served from, its media type and its bytes."""

    url: str
    content_type: str | None
    data: bytes

    @property
    def path(self) -> str:
        """The final URL's path, for naming the body when its media type is generic."""
        return httpx.URL(self.url).path


def looks_like_url(source: str) -> bool:
    """Whether ``source``, as typed, names a web page rather than a file."""
    lowered = source.lower()
    return lowered.startswith(("http://", "https://"))


def checked_url(raw: str) -> httpx.URL:
    """``raw`` as a URL engram will fetch, without its fragment.

    Raises:
        IngestError: for a scheme other than http or https, no host, or a user name or
            password in the URL.
    """
    try:
        url = httpx.URL(raw.strip())
    except httpx.InvalidURL as exc:
        msg = f"{raw!r} is not a URL engram can fetch ({exc})"
        raise IngestError(msg) from exc
    if url.scheme not in _SCHEMES:
        msg = f"{raw!r}: only http and https URLs are fetched"
        raise IngestError(msg)
    if not url.host:
        msg = f"{raw!r}: the URL names no host"
        raise IngestError(msg)
    if url.userinfo:
        msg = "a URL with a user name or password is refused; the credentials would be stored"
        raise IngestError(msg)
    return url.copy_with(fragment=None)


def fetch_url(
    raw: str,
    *,
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> Fetched:
    """GET ``raw`` and return its body, following at most :data:`MAX_REDIRECTS` redirects.

    ``transport`` replaces the network, for tests.

    Raises:
        IngestError: for a URL :func:`checked_url` refuses, a redirect that leaves http and
            https or drops from https to http, too many redirects, an error status, a body
            over ``max_bytes``, or a failed connection.
    """
    url = checked_url(raw)
    with httpx.Client(
        transport=transport, timeout=timeout, follow_redirects=False, headers=_HEADERS
    ) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            try:
                with client.stream("GET", url) as response:
                    if response.status_code in _REDIRECT_CODES:
                        url = _next_hop(url, response)
                        continue
                    if response.status_code >= 400:
                        msg = f"{url}: the server answered {response.status_code}"
                        raise IngestError(msg)
                    data = _read_capped(response, max_bytes, url)
                    content_type = response.headers.get("content-type")
                    return Fetched(url=str(url), content_type=content_type, data=data)
            except httpx.HTTPError as exc:
                msg = f"{url}: could not be fetched ({type(exc).__name__}: {exc})"
                raise IngestError(msg) from exc
    msg = f"{raw}: more than {MAX_REDIRECTS} redirects"
    raise IngestError(msg)


def _next_hop(current: httpx.URL, response: httpx.Response) -> httpx.URL:
    location = response.headers.get("location")
    if not location:
        msg = f"{current}: a redirect with no Location"
        raise IngestError(msg)
    target = current.join(location)
    if target.scheme not in _SCHEMES:
        msg = f"{current}: redirects to a {target.scheme or 'schemeless'} URL, which is not fetched"
        raise IngestError(msg)
    if current.scheme == "https" and target.scheme == "http":
        msg = f"{current}: redirects from https to plain http, which is not followed"
        raise IngestError(msg)
    if target.userinfo:
        msg = f"{current}: redirects to a URL with a user name or password"
        raise IngestError(msg)
    return target.copy_with(fragment=None)


def _read_capped(response: httpx.Response, max_bytes: int, url: httpx.URL) -> bytes:
    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        msg = f"{url}: {declared} bytes is over the {max_bytes}-byte cap"
        raise IngestError(msg)
    received = bytearray()
    for piece in response.iter_bytes():
        received.extend(piece)
        if len(received) > max_bytes:
            msg = f"{url}: the body passed the {max_bytes}-byte cap"
            raise IngestError(msg)
    return bytes(received)


__all__ = [
    "DEFAULT_MAX_FETCH_BYTES",
    "FETCH_TIMEOUT_SECONDS",
    "MAX_REDIRECTS",
    "Fetched",
    "checked_url",
    "fetch_url",
    "looks_like_url",
]
