"""Safe fetch and extract (RP-7). HTTP is mocked with respx and DNS with a fake resolver, so no
test touches the network.

Behaviours covered:
- address check: private, loopback, link-local, metadata, CGNAT, multicast and mapped addresses
  are blocked; public ones pass
- a host resolving to a blocked address is never contacted, including when only one of several
  addresses is blocked
- redirects: re-checked per hop (redirect to a private host blocked), relative Location
  followed, more than 3 hops rejected
- the connection goes to the vetted address with the original Host header and TLS SNI name
- URL validation: non-http(s) schemes, credentials in the URL, garbage
- limits: oversize body (declared and streamed), per-request timeout, total deadline
- content: non-HTML/text rejected, HTTP errors reported, main text extracted from a fixture,
  plain text passed through, empty page rejected, DNS failure reported
- cache: a hit skips the network, a success is written, failures are not written, a cache
  outage never stops a fetch
- tracing (RP-67): each fetch is a LangSmith `tool` run named `fetch` whose inputs are the host
  only and whose outputs are the outcome only (no URL path/query, no page text); nothing is
  traced while tracing is off. A mock LangSmith client stands in, so nothing is sent.
"""

import asyncio
import logging
import socket
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import langsmith
import pytest
import respx

from app.providers.fetch import CachedPage, SafeFetcher, is_public_address, url_hash

FIXTURES = Path(__file__).parent / "fixtures"
ARTICLE_HTML = (FIXTURES / "article.html").read_bytes()
PUBLIC_IP = "93.184.216.34"
OTHER_PUBLIC_IP = "93.184.216.35"
HTML = {"content-type": "text/html; charset=utf-8"}


def resolver(table: dict[str, list[str]]):
    async def resolve(host: str, port: int) -> list[str]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return table[host]

    return resolve


class MemoryCache:
    def __init__(self, pages: dict[str, CachedPage] | None = None) -> None:
        self.pages = dict(pages or {})
        self.writes: list[str] = []

    async def get(self, url: str) -> CachedPage | None:
        return self.pages.get(url)

    async def put(self, url: str, text: str, http_status: int | None) -> None:
        self.writes.append(url)
        self.pages[url] = CachedPage(text=text, http_status=http_status)


class BrokenCache:
    async def get(self, url: str) -> CachedPage | None:
        raise ConnectionError("database down")

    async def put(self, url: str, text: str, http_status: int | None) -> None:
        raise ConnectionError("database down")


def traced_runs(client: MagicMock) -> list[dict]:
    """Every run the mock LangSmith client was asked to create or update, as keyword args."""
    return [c.kwargs for c in client.mock_calls if c[0] in ("create_run", "update_run")]


def fetcher(hosts: dict[str, list[str]] | None = None, **kwargs) -> SafeFetcher:
    table = {"example.test": [PUBLIC_IP]} if hosts is None else hosts
    return SafeFetcher(resolver=resolver(table), **kwargs)


@pytest.fixture
def mock_http():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


# ------------------------------------------------------------------ address check


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "169.254.169.254",  # cloud metadata
        "::1",
        "172.16.0.1",
        "192.168.1.1",
        "0.0.0.0",  # noqa: S104 - a blocked address under test, not a bind
        "100.100.100.200",  # CGNAT range, used by some cloud metadata services
        "fd00:ec2::254",  # IPv6 unique-local (AWS IPv6 metadata)
        "fe80::1",
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:169.254.169.254",
        "224.0.0.1",
        "240.0.0.1",
        "not-an-ip",
    ],
)
def test_non_public_addresses_are_blocked(address: str) -> None:
    assert is_public_address(address) is False


@pytest.mark.parametrize("address", [PUBLIC_IP, "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_pass(address: str) -> None:
    assert is_public_address(address) is True


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"])
async def test_host_resolving_to_blocked_address_is_never_contacted(
    mock_http: respx.MockRouter, address: str
) -> None:
    async with fetcher({"evil.test": [address]}) as f:
        result = await f.fetch("http://evil.test/page")
    assert (result.ok, result.error) == (False, "blocked_address")
    assert mock_http.calls.call_count == 0


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://[::1]:8080/", "http://10.0.0.5/x"])
async def test_ip_literal_urls_are_blocked(mock_http: respx.MockRouter, url: str) -> None:
    async def literal(host: str, port: int) -> list[str]:
        return [host]

    async with SafeFetcher(resolver=literal) as f:
        result = await f.fetch(url)
    assert result.error == "blocked_address"
    assert mock_http.calls.call_count == 0


async def test_any_blocked_address_among_several_blocks_the_fetch(
    mock_http: respx.MockRouter,
) -> None:
    async with fetcher({"mixed.test": [PUBLIC_IP, "10.0.0.5"]}) as f:
        result = await f.fetch("https://mixed.test/")
    assert result.error == "blocked_address"
    assert mock_http.calls.call_count == 0


# ------------------------------------------------------------------ redirects and pinning


async def test_redirect_to_private_host_is_blocked(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/start").respond(
        302, headers={"location": "http://internal.test/admin"}
    )
    hosts = {"example.test": [PUBLIC_IP], "internal.test": ["169.254.169.254"]}
    async with fetcher(hosts) as f:
        result = await f.fetch("https://example.test/start")
    assert result.error == "blocked_address"
    assert mock_http.calls.call_count == 1  # the private hop was never requested


async def test_relative_redirect_is_followed_and_rechecked(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/old").respond(301, headers={"location": "/new"})
    mock_http.get(f"https://{PUBLIC_IP}/new").respond(200, headers=HTML, content=ARTICLE_HTML)
    async with fetcher() as f:
        result = await f.fetch("https://example.test/old")
    assert result.ok
    assert result.final_url == "https://example.test/new"


async def test_redirect_to_another_public_host_connects_to_its_own_address(
    mock_http: respx.MockRouter,
) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/a").respond(
        302, headers={"location": "https://other.test/b"}
    )
    target = mock_http.get(f"https://{OTHER_PUBLIC_IP}/b").respond(
        200, headers=HTML, content=ARTICLE_HTML
    )
    hosts = {"example.test": [PUBLIC_IP], "other.test": [OTHER_PUBLIC_IP]}
    async with fetcher(hosts) as f:
        result = await f.fetch("https://example.test/a")
    assert result.ok
    assert target.calls.last.request.headers["host"] == "other.test"


async def test_more_than_three_redirects_are_rejected(mock_http: respx.MockRouter) -> None:
    for hop in range(4):
        mock_http.get(f"https://{PUBLIC_IP}/{hop}").respond(
            302, headers={"location": f"/{hop + 1}"}
        )
    async with fetcher() as f:
        result = await f.fetch("https://example.test/0")
    assert result.error == "too_many_redirects"
    assert mock_http.calls.call_count == 4  # the original request plus 3 redirects


@pytest.mark.parametrize(
    ("url", "connect_url", "host_header"),
    [
        ("https://example.test/p?q=1", f"https://{PUBLIC_IP}/p?q=1", "example.test"),
        ("http://example.test:8080/p", f"http://{PUBLIC_IP}:8080/p", "example.test:8080"),
    ],
)
async def test_connection_is_pinned_to_the_vetted_address(
    mock_http: respx.MockRouter, url: str, connect_url: str, host_header: str
) -> None:
    route = mock_http.get(connect_url).respond(200, headers=HTML, content=ARTICLE_HTML)
    async with fetcher() as f:
        assert (await f.fetch(url)).ok
    request = route.calls.last.request
    assert request.headers["host"] == host_header
    assert request.extensions["sni_hostname"] == "example.test"


# ------------------------------------------------------------------ URL validation


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.test/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@example.test/",
        "not a url",
        "",
    ],
)
async def test_invalid_urls_are_rejected(mock_http: respx.MockRouter, url: str) -> None:
    async with fetcher() as f:
        result = await f.fetch(url)
    assert result.error == "invalid_url"
    assert mock_http.calls.call_count == 0


async def test_dns_failure_is_reported(mock_http: respx.MockRouter) -> None:
    async with fetcher({}) as f:
        result = await f.fetch("https://nowhere.test/")
    assert result.error == "dns_failed"


# ------------------------------------------------------------------ limits


async def test_declared_oversize_body_is_rejected(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/big").respond(
        200, headers={**HTML, "content-length": str(3 * 1024 * 1024)}, content=b""
    )
    async with fetcher() as f:
        result = await f.fetch("https://example.test/big")
    assert result.error == "too_large"


async def test_streamed_oversize_body_is_rejected(mock_http: respx.MockRouter) -> None:
    async def chunks():
        for _ in range(5):
            yield b"x" * 1024

    mock_http.get(f"https://{PUBLIC_IP}/stream").respond(200, headers=HTML, stream=chunks())
    async with fetcher(max_bytes=4 * 1024) as f:
        result = await f.fetch("https://example.test/stream")
    assert result.error == "too_large"


async def test_request_timeout_is_reported(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/slow").mock(side_effect=httpx.ReadTimeout("slow"))
    async with fetcher() as f:
        result = await f.fetch("https://example.test/slow")
    assert result.error == "timeout"


async def test_total_deadline_covers_the_whole_fetch(mock_http: respx.MockRouter) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, headers=HTML, content=ARTICLE_HTML)

    mock_http.get(f"https://{PUBLIC_IP}/hang").mock(side_effect=hang)
    async with fetcher(timeout_s=0.1) as f:
        result = await f.fetch("https://example.test/hang")
    assert result.error == "timeout"


async def test_connection_error_is_reported(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/down").mock(side_effect=httpx.ConnectError("refused"))
    async with fetcher() as f:
        result = await f.fetch("https://example.test/down")
    assert result.error == "network_error"


# ------------------------------------------------------------------ content


@pytest.mark.parametrize(
    "headers",
    [
        {"content-type": "application/pdf"},
        {"content-type": "image/png"},
        {"content-type": "application/json"},
        {},
    ],
)
async def test_non_html_content_is_rejected(
    mock_http: respx.MockRouter, headers: dict[str, str]
) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/file").respond(200, headers=headers, content=b"%PDF-1.7")
    async with fetcher() as f:
        result = await f.fetch("https://example.test/file")
    assert result.error == "unsupported_content_type"


@pytest.mark.parametrize("status", [404, 500])
async def test_http_errors_are_reported(mock_http: respx.MockRouter, status: int) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/missing").respond(status, headers=HTML, content=b"no")
    async with fetcher() as f:
        result = await f.fetch("https://example.test/missing")
    assert (result.ok, result.error, result.http_status) == (False, "http_error", status)


async def test_main_text_is_extracted_from_fixture_page(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/article").respond(200, headers=HTML, content=ARTICLE_HTML)
    async with fetcher() as f:
        result = await f.fetch("https://example.test/article")
    assert result.ok and result.text is not None
    assert "exchange a depleted scooter battery" in result.text
    assert "common battery standards" in result.text
    assert "SCRIPT-CONTENT" not in result.text
    assert "FOOTER-BOILERPLATE" not in result.text
    assert result.http_status == 200


async def test_plain_text_is_passed_through(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/notes.txt").respond(
        200,
        headers={"content-type": "text/plain; charset=not-a-charset"},
        content=b"  Plain notes. ",
    )
    async with fetcher() as f:
        result = await f.fetch("https://example.test/notes.txt")
    assert result.text == "Plain notes."


async def test_page_without_main_text_is_rejected(mock_http: respx.MockRouter) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/empty").respond(
        200, headers=HTML, content=b"<html><body><script>x()</script></body></html>"
    )
    async with fetcher() as f:
        result = await f.fetch("https://example.test/empty")
    assert result.error == "no_content"


# ------------------------------------------------------------------ cache


async def test_cache_hit_skips_the_network(mock_http: respx.MockRouter) -> None:
    url = "https://example.test/cached"
    cache = MemoryCache({url: CachedPage(text="cached text", http_status=200)})
    client = MagicMock(spec=langsmith.Client)
    with langsmith.tracing_context(enabled=False, client=client):
        async with fetcher({}, cache=cache) as f:  # no DNS entries: any lookup would fail
            result = await f.fetch(url)
    assert (result.ok, result.text, result.from_cache) == (True, "cached text", True)
    assert mock_http.calls.call_count == 0
    assert client.mock_calls == []  # tracing off: the traced wrapper sends nothing


async def test_successful_fetch_is_cached_and_failures_are_not(
    mock_http: respx.MockRouter,
) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/good").respond(200, headers=HTML, content=ARTICLE_HTML)
    mock_http.get(f"https://{PUBLIC_IP}/bad").respond(404, headers=HTML, content=b"no")
    cache = MemoryCache()
    client = MagicMock(spec=langsmith.Client)
    with langsmith.tracing_context(enabled=True, client=client):
        async with fetcher(cache=cache) as f:
            await f.fetch("https://example.test/good")
            await f.fetch("https://example.test/bad?q=private-query")
            again = await f.fetch("https://example.test/good")
    assert cache.writes == ["https://example.test/good"]
    assert again.from_cache
    assert mock_http.calls.call_count == 2

    # Each fetch is one traced `fetch` tool run carrying the host and the outcome only.
    runs = traced_runs(client)
    assert {(r["name"], r["run_type"]) for r in runs} == {("fetch", "tool")}
    assert [r["inputs"] for r in runs if r["inputs"]] == [{"host": "example.test"}] * 3
    assert [r["outputs"] for r in runs if r["outputs"]] == [
        {"ok": True, "error": None, "from_cache": False, "http_status": 200},
        {"ok": False, "error": "http_error", "from_cache": False, "http_status": 404},
        {"ok": True, "error": None, "from_cache": True, "http_status": 200},
    ]
    posted = repr(runs)
    assert "private-query" not in posted and "/good" not in posted
    assert "scooter battery" not in posted  # no page text


async def test_cache_outage_never_stops_a_fetch(
    mock_http: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    mock_http.get(f"https://{PUBLIC_IP}/article").respond(200, headers=HTML, content=ARTICLE_HTML)
    with caplog.at_level(logging.WARNING):
        async with fetcher(cache=BrokenCache()) as f:
            result = await f.fetch("https://example.test/article")
    assert result.ok and not result.from_cache
    assert "Fetch cache read failed" in caplog.text
    assert "Fetch cache write failed" in caplog.text


def test_url_hash_is_a_stable_sha256() -> None:
    assert url_hash("https://example.test/") == url_hash("https://example.test/")
    assert len(url_hash("https://example.test/")) == 64
