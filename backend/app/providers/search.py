"""Web search providers with fallback, URL normalization and dedupe (RP-6).

`get_search_provider()` returns a `FallbackSearch` over the configured provider followed by the
others in the plan's order (ddgs → Tavily → Wikipedia; Tavily only when it has a key). The chain
moves on when a provider raises, times out, returns malformed rows or returns nothing usable, and
returns an empty list (with a warning) if every provider fails, so the research graph can mark the
section `insufficient_sources` instead of crashing.

Every hit's URL is normalized: lowercase scheme and host, default port, fragment and trailing
slash removed, and `utm_*` and other click-tracking parameters dropped. The rest of the query
string is kept byte for byte, so the URL that gets fetched and cited is the one the page uses.
Hits with non-http(s) URLs are dropped, and duplicates are removed keeping the first one.
Providers are asked for extra results so dedupe can still fill `k`.
"""

import asyncio
import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from ddgs import DDGS
from tavily import AsyncTavilyClient

from app.config import Settings, get_settings
from app.providers import keypool

logger = logging.getLogger(__name__)

# Fallback order from the plan's architecture diagram.
FALLBACK_ORDER = ("ddgs", "tavily", "wikipedia")
# Ask providers for this many times k, so duplicates and unusable URLs don't leave us short.
OVERFETCH = 2

_TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid"}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_TAG = re.compile(r"<[^>]+>")
_WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
# Characters Wikipedia leaves unescaped in article URLs, so its URLs match the ones other
# search engines return for the same article.
_WIKIPEDIA_SAFE = "()/:,'!"

# ddgs is synchronous. A small dedicated pool keeps a slow or timed-out ddgs search from tying
# up the event loop's default executor, which other code relies on.
_DDGS_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ddgs")


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str
    provider: str


class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, k: int) -> list[SearchHit]: ...


def _text(row: dict[str, Any], key: str) -> str:
    """A field from a provider row as text; missing or null becomes an empty string."""
    value = row.get(key)
    return "" if value is None else str(value)


# ---------------------------------------------------------------- URL handling


def _is_tracking_param(segment: str) -> bool:
    key = segment.split("=", 1)[0].lower()
    return key.startswith("utm_") or key in _TRACKING_PARAMS


def normalize_url(url: object) -> str | None:
    """Canonical form used for dedupe and storage; None for anything that isn't http(s)."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    # Drop tracking parameters without decoding or re-encoding the rest of the query.
    query = "&".join(s for s in parts.query.split("&") if s and not _is_tracking_param(s))
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), query, ""))


def clean_hits(hits: list[SearchHit], k: int) -> list[SearchHit]:
    """Normalize URLs, drop non-http(s) hits and duplicates (keeping the first), cap at k."""
    if k <= 0:
        return []
    seen: set[str] = set()
    cleaned: list[SearchHit] = []
    for hit in hits:
        url = normalize_url(hit.url)
        if url is None or url in seen:
            continue
        seen.add(url)
        cleaned.append(SearchHit(url, hit.title.strip(), hit.snippet.strip(), hit.provider))
        if len(cleaned) == k:
            break
    return cleaned


# ---------------------------------------------------------------- providers


class DdgsSearch:
    """DuckDuckGo and friends through the `ddgs` package (no API key). Its client is sync."""

    name = "ddgs"

    def __init__(self, timeout_s: int = 5) -> None:
        self._timeout_s = timeout_s

    async def search(self, query: str, k: int) -> list[SearchHit]:
        loop = asyncio.get_running_loop()
        rows = await loop.run_in_executor(
            _DDGS_POOL, lambda: DDGS(timeout=self._timeout_s).text(query, max_results=k)
        )
        return [
            SearchHit(_text(row, "href"), _text(row, "title"), _text(row, "body"), self.name)
            for row in rows or []
        ]


class TavilySearch:
    name = "tavily"

    def __init__(self, api_key: str, timeout_s: float) -> None:
        self._api_key = api_key
        self._timeout_s = timeout_s

    def __repr__(self) -> str:  # never show the key
        return "TavilySearch()"

    async def search(self, query: str, k: int) -> list[SearchHit]:
        try:
            async with AsyncTavilyClient(api_key=self._api_key) as client:
                data = await client.search(query, max_results=k, timeout=self._timeout_s)
        except Exception as exc:
            if keypool.is_key_exhausted(exc):  # the chain moves on to the next key
                keypool.mark_exhausted("tavily", self._api_key)
            raise
        return [
            SearchHit(_text(row, "url"), _text(row, "title"), _text(row, "content"), self.name)
            for row in (data or {}).get("results") or []
        ]


class WikipediaSearch:
    """English Wikipedia's public search API (no key). Snippets come back as HTML."""

    name = "wikipedia"

    def __init__(self, user_agent: str, timeout_s: float) -> None:
        self._user_agent = user_agent
        self._timeout_s = timeout_s

    async def search(self, query: str, k: int) -> list[SearchHit]:
        params = {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": k,
            "format": "json",
            "utf8": 1,
        }
        async with httpx.AsyncClient(
            timeout=self._timeout_s, headers={"User-Agent": self._user_agent}
        ) as client:
            response = await client.get(_WIKIPEDIA_API, params=params)
            response.raise_for_status()
        hits = []
        for row in response.json().get("query", {}).get("search") or []:
            title = _text(row, "title")
            if not title:
                continue
            hits.append(
                SearchHit(
                    "https://en.wikipedia.org/wiki/"
                    + quote(title.replace(" ", "_"), safe=_WIKIPEDIA_SAFE),
                    title,
                    html.unescape(_TAG.sub("", _text(row, "snippet"))),
                    self.name,
                )
            )
        return hits


class FakeSearch:
    """Deterministic offline results for tests and keyless local runs."""

    name = "fake"

    async def search(self, query: str, k: int) -> list[SearchHit]:
        slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-") or "query"
        return [
            SearchHit(
                f"https://example.test/{slug}/{i}",
                f"{query} (result {i})",
                f"Fake snippet {i} about {query}.",
                self.name,
            )
            for i in range(1, k + 1)
        ]


# ---------------------------------------------------------------- fallback chain


class FallbackSearch:
    """Tries providers in order; moves on after an error, a timeout or no usable results."""

    name = "fallback"

    def __init__(self, providers: list[SearchProvider], timeout_s: float) -> None:
        if not providers:
            raise ValueError("FallbackSearch needs at least one provider")
        self.providers = providers
        self._timeout_s = timeout_s

    async def search(self, query: str, k: int) -> list[SearchHit]:
        if k <= 0:
            return []
        for provider in self.providers:
            try:
                hits = await asyncio.wait_for(
                    provider.search(query, k * OVERFETCH), self._timeout_s
                )
                cleaned = clean_hits(hits, k)
            except Exception as exc:  # noqa: BLE001 - any provider failure means "try the next"
                # Only the provider and error type are logged, never the query or keys.
                logger.warning(
                    "Search provider %s failed (%s); trying the next",
                    provider.name,
                    type(exc).__name__,
                )
                continue
            if cleaned:
                return cleaned
            logger.info("Search provider %s returned no usable results", provider.name)
        logger.warning("All search providers failed or returned nothing")
        return []


def get_search_provider(settings: Settings | None = None) -> FallbackSearch:
    """The configured provider first, then the rest of FALLBACK_ORDER that can run."""
    s = settings or get_settings()
    if s.search_provider == "fake":
        return FallbackSearch([FakeSearch()], s.search_timeout_s)
    order = [s.search_provider] + [p for p in FALLBACK_ORDER if p != s.search_provider]
    # ddgs may run several rounds of engines, each up to its own timeout; keep the total
    # well inside the chain's per-provider budget.
    ddgs_timeout = max(1, int(s.search_timeout_s // 3))
    providers: list[SearchProvider] = []
    for name in order:
        if name == "ddgs":
            providers.append(DdgsSearch(ddgs_timeout))
        elif name == "tavily":
            # One entry per key: a spent key fails fast and the chain tries the next key.
            providers += [
                TavilySearch(key, s.search_timeout_s)
                for key in keypool.order_keys(s.api_keys("tavily"))
            ]
        elif name == "wikipedia":
            providers.append(WikipediaSearch(s.wikipedia_user_agent, s.search_timeout_s))
    return FallbackSearch(providers, s.search_timeout_s)
