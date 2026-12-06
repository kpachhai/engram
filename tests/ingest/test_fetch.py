"""Fetching the one URL a user named: what is followed, what is refused, and the size cap.

Every case runs against ``httpx.MockTransport``; nothing here opens a socket.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest

from engram.errors import IngestError
from engram.ingest.fetch import MAX_REDIRECTS, checked_url, fetch_url, looks_like_url


def _transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _page(
    body: bytes = b"<h1>Hi</h1>", **headers: str
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "text/html", **headers})

    return handler


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("https://example.com/a", True),
        ("HTTP://example.com", True),
        ("notes.pdf", False),
        ("ftp://example.com/a", False),
        ("file:///etc/passwd", False),
        ("./https:/x", False),
    ],
)
def test_looks_like_url(source: str, expected: bool) -> None:
    assert looks_like_url(source) is expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("ftp://example.com/a", "only http and https"),
        ("file:///etc/passwd", "only http and https"),
        ("https://user:secret@example.com/", "user name or password"),  # pii-allow: fixture
        ("https://token@example.com/", "user name or password"),
        ("http:///nohost", "no host"),
    ],
)
def test_checked_url_refuses(raw: str, message: str) -> None:
    with pytest.raises(IngestError, match=message):
        checked_url(raw)


def test_checked_url_drops_the_fragment() -> None:
    assert str(checked_url("https://example.com/a?b=1#section")) == "https://example.com/a?b=1"


def test_fetch_returns_body_type_and_final_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"hello", headers={"content-type": "text/plain"})

    fetched = fetch_url("https://example.com/notes#frag", transport=_transport(handler))
    assert fetched.data == b"hello"
    assert fetched.content_type == "text/plain"
    assert fetched.url == "https://example.com/notes"
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].headers["user-agent"].startswith("engram/")
    assert "cookie" not in seen[0].headers
    assert "authorization" not in seen[0].headers


def test_redirects_are_followed_one_hop_at_a_time() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new#x"})
        return httpx.Response(200, content=b"moved", headers={"content-type": "text/plain"})

    fetched = fetch_url("https://example.com/old", transport=_transport(handler))
    assert fetched.url == "https://example.com/new"
    assert fetched.data == b"moved"


def test_too_many_redirects_are_refused() -> None:
    hops: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        return httpx.Response(302, headers={"location": f"/r{len(hops)}"})

    with pytest.raises(IngestError, match="redirects"):
        fetch_url("https://example.com/r0", transport=_transport(handler))
    assert len(hops) == MAX_REDIRECTS + 1


@pytest.mark.parametrize(
    ("location", "message"),
    [
        ("http://example.com/plain", "https to plain http"),
        ("file:///etc/passwd", "not fetched"),
        ("ftp://example.com/x", "not fetched"),
        ("https://u:p@example.com/x", "user name or password"),  # pii-allow: fixture
    ],
)
def test_unsafe_redirects_are_refused(location: str, message: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(IngestError, match=message):
        fetch_url("https://example.com/", transport=_transport(handler))


def test_a_redirect_without_location_is_refused() -> None:
    with pytest.raises(IngestError, match="no Location"):
        fetch_url("https://example.com/", transport=_transport(lambda _r: httpx.Response(302)))


def test_an_http_page_may_redirect_to_https() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "http":
            return httpx.Response(301, headers={"location": "https://example.com/"})
        return httpx.Response(200, content=b"secure", headers={"content-type": "text/plain"})

    assert fetch_url("http://example.com/", transport=_transport(handler)).data == b"secure"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 503])
def test_error_status_is_refused(status: int) -> None:
    with pytest.raises(IngestError, match=str(status)):
        fetch_url("https://example.com/", transport=_transport(lambda _r: httpx.Response(status)))


def test_declared_length_over_the_cap_is_refused_before_reading() -> None:
    handler = _page(b"x" * 10, **{"content-length": "1000"})
    with pytest.raises(IngestError, match="cap"):
        fetch_url("https://example.com/", max_bytes=100, transport=_transport(handler))


def test_a_body_that_lies_about_its_length_still_stops_at_the_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        def chunks() -> Iterator[bytes]:
            for _ in range(50):
                yield b"y" * 10

        return httpx.Response(200, content=chunks(), headers={"content-type": "text/plain"})

    with pytest.raises(IngestError, match="passed the 100-byte cap"):
        fetch_url("https://example.com/", max_bytes=100, transport=_transport(handler))


def test_a_body_at_the_cap_is_accepted() -> None:
    fetched = fetch_url(
        "https://example.com/", max_bytes=11, transport=_transport(_page(b"x" * 11))
    )
    assert len(fetched.data) == 11


def test_a_connection_failure_is_an_ingest_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(IngestError, match="could not be fetched"):
        fetch_url("https://example.com/", transport=_transport(handler))
