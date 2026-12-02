"""Safe fetch and main-text extraction for web pages (RP-7).

Every server-side fetch of a URL that came from search results or a user goes through here
(security rule 2, CLAUDE.md Contract 4). The fetcher:

- accepts http/https URLs only, without credentials in them;
- resolves the host itself and rejects the request if **any** resolved address is not public
  (private, loopback, link-local and cloud-metadata ranges, multicast, reserved, ...);
- connects to the exact address it vetted, sending the original host as the Host header and as
  the TLS SNI / certificate name, so a DNS answer that changes between check and connect can't
  reach an internal address;
- follows at most 3 redirects by hand, re-checking each hop the same way;
- stops after 10 s in total and 2 MB of body, and accepts HTML or plain text only;
- extracts the main text with trafilatura;
- reads and writes a shared page cache (7-day TTL) when one is supplied;
- traces each `fetch()` as a LangSmith `tool` run named `fetch` (counted by
  `eval/system_metrics.toml`), nested under the calling graph node's run. The trace carries the
  URL's host and the outcome (`ok`, `error`, `from_cache`, `http_status`) only, never the full
  URL or the page text (Contract 6). It is a no-op while tracing is off.

Expected failures never raise: `fetch()` returns a `FetchResult` with `ok=False` and a short
`error` code, so a failing source is skipped and never cited.
"""

import asyncio
import codecs
import hashlib
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, Self

import httpx
import trafilatura
from langsmith import traceable

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3

_ALLOWED_SCHEMES = {"http", "https"}
_ALLOWED_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_USER_AGENT = "ResearchPilot/0.1 (research assistant; fetches public pages for citation)"

# A resolver returns every address a host name resolves to, as strings.
Resolver = Callable[[str, int], Awaitable[list[str]]]


@dataclass(frozen=True)
class FetchResult:
    """The outcome of one fetch. Only `ok` results may be cited."""

    url: str
    ok: bool
    text: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    error: str | None = None
    from_cache: bool = False


@dataclass(frozen=True)
class CachedPage:
    text: str
    http_status: int | None


class PageCache(Protocol):
    """Shared cache of extracted pages. `app.db.repositories.fetch_cache` is the Postgres one."""

    async def get(self, url: str) -> CachedPage | None: ...

    async def put(self, url: str, text: str, http_status: int | None) -> None: ...


class _Rejected(Exception):
    """A fetch that must stop, with the error code reported in `FetchResult.error`."""

    def __init__(self, code: str, http_status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


def url_hash(url: str) -> str:
    """Cache key for a URL (the `fetch_cache.url_hash` column)."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def is_public_address(address: str) -> bool:
    """True only for globally routable unicast addresses.

    `is_global` already excludes private, loopback, link-local (including the 169.254.169.254
    cloud-metadata address), carrier-grade NAT (100.64/10, used by some cloud metadata services)
    and reserved ranges. Multicast is excluded on top, and IPv4-mapped IPv6 addresses
    (`::ffff:127.0.0.1`) are judged by the IPv4 address they map to.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def system_resolver(host: str, port: int) -> list[str]:
    """Every address the OS resolver returns for `host`, without duplicates."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _trace_inputs(inputs: dict) -> dict:
    """The traced inputs of a fetch: the URL's host only (a path or query can carry user input)."""
    return {"host": _host_for_log(inputs.get("url", ""))}


def _trace_outputs(result: FetchResult | None) -> dict:
    """The traced outputs of a fetch: the outcome only, never the page text. `None` when an
    unexpected exception ended the fetch (the run then records the error instead)."""
    if result is None:
        return {}
    return {
        "ok": result.ok,
        "error": result.error,
        "from_cache": result.from_cache,
        "http_status": result.http_status,
    }


class SafeFetcher:
    """Fetches public web pages safely. Create one per process or job and close it when done."""

    def __init__(
        self,
        *,
        cache: PageCache | None = None,
        resolver: Resolver = system_resolver,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cache = cache
        self._resolve = resolver
        self._timeout_s = timeout_s
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._client = httpx.AsyncClient(
            timeout=timeout_s,
            follow_redirects=False,  # redirects are followed by hand, re-checking every hop
            trust_env=False,  # a proxy from the environment would resolve hosts itself
            headers={"User-Agent": _USER_AGENT, "Accept": "text/html, text/plain;q=0.8"},
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    @traceable(
        name="fetch",
        run_type="tool",
        process_inputs=_trace_inputs,
        process_outputs=_trace_outputs,
    )
    async def fetch(self, url: str) -> FetchResult:
        cached = await self._cache_get(url)
        if cached is not None:
            return FetchResult(
                url=url, ok=True, text=cached.text, http_status=cached.http_status, from_cache=True
            )

        try:
            async with asyncio.timeout(self._timeout_s):
                final_url, status, content_type, charset, body = await self._download(url)
        except _Rejected as exc:
            return self._failed(url, exc.code, exc.http_status)
        except (TimeoutError, httpx.TimeoutException):
            return self._failed(url, "timeout")
        except httpx.HTTPError:
            return self._failed(url, "network_error")

        text = await asyncio.to_thread(_extract, body, content_type, charset)
        if not text:
            return self._failed(url, "no_content", status)

        await self._cache_put(url, text, status)
        return FetchResult(url=url, ok=True, text=text, final_url=final_url, http_status=status)

    async def _download(self, url: str) -> tuple[str, int, str, str | None, bytes]:
        current = _parse_url(url)
        for _ in range(self._max_redirects + 1):
            address = await self._vetted_address(current)
            request = _pinned_request(self._client, current, address)
            response = await self._client.send(request, stream=True)
            try:
                location = response.headers.get("location")
                if response.status_code in _REDIRECT_STATUSES and location:
                    current = _parse_url(str(current.join(location)))
                    continue
                if not response.is_success:
                    raise _Rejected("http_error", response.status_code)
                content_type = _content_type(response)
                if content_type not in _ALLOWED_CONTENT_TYPES:
                    raise _Rejected("unsupported_content_type", response.status_code)
                body = await self._read_capped(response)
                return (
                    str(current),
                    response.status_code,
                    content_type,
                    response.charset_encoding,
                    body,
                )
            finally:
                await response.aclose()
        raise _Rejected("too_many_redirects")

    async def _vetted_address(self, url: httpx.URL) -> str:
        """Resolve the host and return an address to connect to, if every address is public."""
        host = url.raw_host.decode("ascii")
        try:
            addresses = await self._resolve(host, url.port or _default_port(url))
        except OSError as exc:
            raise _Rejected("dns_failed") from exc
        if not addresses:
            raise _Rejected("dns_failed")
        if not all(is_public_address(a) for a in addresses):
            raise _Rejected("blocked_address")
        return addresses[0]

    async def _read_capped(self, response: httpx.Response) -> bytes:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max_bytes:
            raise _Rejected("too_large", response.status_code)
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > self._max_bytes:
                raise _Rejected("too_large", response.status_code)
            chunks.append(chunk)
        return b"".join(chunks)

    async def _cache_get(self, url: str) -> CachedPage | None:
        if self._cache is None:
            return None
        try:
            return await self._cache.get(url)
        except Exception as exc:  # a cache outage must never stop a fetch
            logger.warning("Fetch cache read failed (%s); fetching instead", type(exc).__name__)
            return None

    async def _cache_put(self, url: str, text: str, http_status: int) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.put(url, text, http_status)
        except Exception as exc:
            logger.warning("Fetch cache write failed (%s)", type(exc).__name__)

    def _failed(self, url: str, code: str, http_status: int | None = None) -> FetchResult:
        logger.info("Fetch skipped: %s (%s)", code, _host_for_log(url))
        return FetchResult(url=url, ok=False, http_status=http_status, error=code)


def _parse_url(url: str) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError) as exc:
        raise _Rejected("invalid_url") from exc
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.raw_host or parsed.userinfo:
        raise _Rejected("invalid_url")
    return parsed


def _default_port(url: httpx.URL) -> int:
    return 443 if url.scheme == "https" else 80


def _pinned_request(client: httpx.AsyncClient, url: httpx.URL, address: str) -> httpx.Request:
    """A request that connects to `address` but presents itself as `url`'s host.

    The Host header carries the original name for virtual hosting, and the `sni_hostname`
    extension makes TLS send that name and verify the certificate against it.
    """
    host = url.raw_host.decode("ascii")
    host_header = host if url.port is None else f"{host}:{url.port}"
    return client.build_request(
        "GET",
        url.copy_with(host=address),
        headers={"Host": host_header},
        extensions={"sni_hostname": host},
    )


def _content_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _extract(body: bytes, content_type: str, charset: str | None) -> str | None:
    """Main text of a page: trafilatura for HTML, the decoded body for plain text."""
    if charset is not None:
        try:
            codecs.lookup(charset)
        except LookupError:
            charset = None  # an unknown charset in the header is ignored, not fatal
    if content_type == "text/plain":
        text = body.decode(charset or "utf-8", errors="replace")
    else:
        # Without a declared charset, trafilatura detects it from the bytes (e.g. <meta charset>).
        html = body.decode(charset, errors="replace") if charset else body
        text = trafilatura.extract(html, include_comments=False, include_tables=True)
    text = (text or "").strip()
    return text or None


def _host_for_log(url: str) -> str:
    try:
        return httpx.URL(url).host or "?"
    except (httpx.InvalidURL, TypeError):
        return "?"
