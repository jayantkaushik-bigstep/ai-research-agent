"""Search providers (RP-6). Offline: ddgs is stubbed, Tavily and Wikipedia are mocked with respx."""

import asyncio
import json
import logging
import re

import httpx
import pytest
import respx

from app.config import Settings
from app.providers import keypool, search
from app.providers.search import (
    OVERFETCH,
    DdgsSearch,
    FakeSearch,
    FallbackSearch,
    SearchHit,
    TavilySearch,
    WikipediaSearch,
    clean_hits,
    get_search_provider,
    normalize_url,
)

TAVILY_URL = "https://api.tavily.com/search"
WIKIPEDIA_URL = "https://en.wikipedia.org/w/api.php"


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def hit(url: str, provider: str = "test") -> SearchHit:
    return SearchHit(url, f"title {url}", "snippet", provider)


class StubProvider:
    def __init__(self, name: str, result: list[SearchHit] | Exception, delay: float = 0) -> None:
        self.name = name
        self.result = result
        self.delay = delay
        self.requested: list[int] = []

    async def search(self, query: str, k: int) -> list[SearchHit]:
        self.requested.append(k)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


# ---------------------------------------------------------------- URL normalization


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/page/", "https://example.com/page"),
        ("https://example.com/", "https://example.com"),
        ("https://example.com", "https://example.com"),
        ("HTTPS://Example.COM/Path", "https://example.com/Path"),
        ("https://example.com/a#section-2", "https://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        ("https://[2001:DB8::1]:8443/a", "https://[2001:db8::1]:8443/a"),
        ("https://user:secret@example.com/a", "https://example.com/a"),  # credentials dropped
        # tracking params removed, everything else kept byte for byte
        (
            "https://example.com/a?utm_source=x&id=7&UTM_Medium=y&gclid=z&fbclid=q",
            "https://example.com/a?id=7",
        ),
        ("https://example.com/a?b=2&a=1", "https://example.com/a?b=2&a=1"),
        ("https://example.com/a?x=1;y=2", "https://example.com/a?x=1;y=2"),
        ("https://example.com/a?q=%zz&r=%2F", "https://example.com/a?q=%zz&r=%2F"),
        ("https://example.com/a?flag&utm_id=1", "https://example.com/a?flag"),
        ("  https://example.com/a  ", "https://example.com/a"),
        # not usable
        ("ftp://example.com/file", None),
        ("javascript:alert(1)", None),
        ("mailto:someone@example.test", None),
        ("/relative/path", None),
        ("https://", None),
        ("https://example.com:notaport/", None),
        (None, None),
        (123, None),
    ],
)
def test_normalize_url(url: object, expected: str | None) -> None:
    assert normalize_url(url) == expected


def test_clean_hits_dedupes_keeps_first_drops_invalid_and_caps() -> None:
    hits = [
        hit("https://a.test/x/?utm_source=1", "first"),
        hit("javascript:void(0)"),
        hit("https://A.test/x#top", "duplicate"),
        hit("https://b.test/y"),
        hit("https://c.test/z"),
    ]
    cleaned = clean_hits(hits, k=2)
    assert [h.url for h in cleaned] == ["https://a.test/x", "https://b.test/y"]
    assert cleaned[0].provider == "first"
    assert clean_hits(hits, k=0) == []


# ---------------------------------------------------------------- fallback chain


async def test_falls_back_on_exception_then_stops_at_first_success() -> None:
    broken = StubProvider("broken", RuntimeError("rate limited"))
    good = StubProvider("good", [hit("https://a.test/1", "good")])
    unused = StubProvider("unused", [hit("https://b.test/1", "unused")])
    hits = await FallbackSearch([broken, good, unused], timeout_s=5).search("q", 5)
    assert [h.provider for h in hits] == ["good"]
    assert (len(broken.requested), len(good.requested), unused.requested) == (1, 1, [])


@pytest.mark.parametrize(
    "unusable",
    [
        [],
        [hit("javascript:void(0)", "first"), hit("ftp://x.test/f", "first")],
        [SearchHit("https://a.test/1", None, None, "first")],  # type: ignore[arg-type]
    ],
    ids=["empty", "invalid-urls", "malformed-row"],
)
async def test_falls_back_when_results_are_empty_unusable_or_malformed(
    unusable: list[SearchHit],
) -> None:
    first = StubProvider("first", unusable)
    second = StubProvider("second", [hit("https://a.test/1", "second")])
    hits = await FallbackSearch([first, second], timeout_s=5).search("q", 5)
    assert [h.provider for h in hits] == ["second"]


async def test_falls_back_on_timeout() -> None:
    slow = StubProvider("slow", [hit("https://slow.test/1", "slow")], delay=1)
    fast = StubProvider("fast", [hit("https://fast.test/1", "fast")])
    hits = await FallbackSearch([slow, fast], timeout_s=0.05).search("q", 5)
    assert [h.provider for h in hits] == ["fast"]


async def test_overfetches_so_duplicates_dont_leave_results_short() -> None:
    raw = [hit(f"https://a.test/{i}") for i in range(3)] + [
        hit(f"https://a.test/{i}?utm_source=feed") for i in range(3)
    ]
    provider = StubProvider("dupes", raw[::2] + raw[1::2])  # duplicates interleaved
    hits = await FallbackSearch([provider], timeout_s=5).search("q", 3)
    assert provider.requested == [3 * OVERFETCH]
    assert sorted(h.url for h in hits) == [f"https://a.test/{i}" for i in range(3)]


async def test_all_providers_failing_returns_empty_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chain = FallbackSearch(
        [StubProvider("a", RuntimeError("down")), StubProvider("b", [])], timeout_s=5
    )
    with caplog.at_level(logging.WARNING):
        assert await chain.search("secret query text", 5) == []
    assert "All search providers failed" in caplog.text
    assert "secret query text" not in caplog.text


async def test_non_positive_k_returns_nothing_without_calling_providers() -> None:
    provider = StubProvider("p", [hit("https://a.test/1")])
    assert await FallbackSearch([provider], timeout_s=5).search("q", 0) == []
    assert provider.requested == []


def test_empty_chain_rejected() -> None:
    with pytest.raises(ValueError, match="at least one provider"):
        FallbackSearch([], timeout_s=5)


@pytest.mark.parametrize(
    ("overrides", "order"),
    [
        ({"search_provider": "ddgs"}, ["ddgs", "wikipedia"]),
        (
            {"search_provider": "ddgs", "tavily_api_key": "test-tavily-key"},
            ["ddgs", "tavily", "wikipedia"],
        ),
        (
            {"search_provider": "tavily", "tavily_api_key": "test-tavily-key"},
            ["tavily", "ddgs", "wikipedia"],
        ),
        (
            {
                "search_provider": "tavily",
                "tavily_api_key": "test-tavily-a",
                "tavily_api_keys": "test-tavily-b",
            },
            ["tavily", "tavily", "ddgs", "wikipedia"],
        ),
        ({"search_provider": "wikipedia"}, ["wikipedia", "ddgs"]),
        ({}, ["fake"]),
    ],
)
def test_chain_order_from_settings(overrides: dict[str, object], order: list[str]) -> None:
    chain = get_search_provider(make(**overrides))
    assert [p.name for p in chain.providers] == order
    assert "test-tavily-key" not in repr(chain.providers)


# ---------------------------------------------------------------- providers


async def test_fake_search_is_deterministic() -> None:
    first = await FakeSearch().search("EV policy, India!", 3)
    assert first == await FakeSearch().search("EV policy, India!", 3)
    assert [h.url for h in first] == [
        f"https://example.test/ev-policy-india/{i}" for i in (1, 2, 3)
    ]


async def test_ddgs_maps_results_and_uses_a_short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, str, int]] = []

    class StubDDGS:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, max_results: int) -> list[dict[str, object]]:
            calls.append((self.timeout, query, max_results))
            return [
                {"href": "https://a.test/1", "title": "A", "body": "about A"},
                {"href": None, "title": None, "body": None},
            ]

    monkeypatch.setattr(search, "DDGS", StubDDGS)
    chain = get_search_provider(make(search_provider="ddgs", search_timeout_s=15))
    hits = await chain.search("electric scooters", 4)
    assert calls == [(5, "electric scooters", 4 * OVERFETCH)]
    assert hits == [SearchHit("https://a.test/1", "A", "about A", "ddgs")]
    assert await DdgsSearch().search("q", 1)  # also works constructed directly


@respx.mock
async def test_tavily_maps_results_sends_key_and_survives_nulls() -> None:
    route = respx.post(TAVILY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"url": None, "title": "no url", "content": "x"},
                    {"url": "https://t.test/1", "title": None, "content": None},
                    {"url": "https://t.test/2", "title": "T", "content": "about T"},
                ]
            },
        )
    )
    hits = await TavilySearch("test-tavily-key", timeout_s=5).search("solar", 3)
    assert [h.url for h in clean_hits(hits, 3)] == ["https://t.test/1", "https://t.test/2"]
    assert hits[1] == SearchHit("https://t.test/1", "", "", "tavily")
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer test-tavily-key"
    body = json.loads(request.content)
    assert (body["query"], body["max_results"]) == ("solar", 3)


@respx.mock
async def test_spent_tavily_key_moves_the_chain_to_the_next_key_and_is_skipped_after() -> None:
    keypool.reset()
    route = respx.post(TAVILY_URL).mock(
        side_effect=[
            httpx.Response(429, json={"detail": {"error": "rate limit"}}),
            httpx.Response(200, json={"results": [{"url": "https://t.test/1", "title": "T"}]}),
            httpx.Response(200, json={"results": [{"url": "https://t.test/2", "title": "T"}]}),
        ]
    )
    settings = make(
        search_provider="tavily", tavily_api_key="test-tavily-a", tavily_api_keys="test-tavily-b"
    )
    first = await get_search_provider(settings).search("solar", 1)
    second = await get_search_provider(settings).search("solar", 1)

    assert [h.url for h in first + second] == ["https://t.test/1", "https://t.test/2"]
    assert [c.request.headers["authorization"] for c in route.calls] == [
        "Bearer test-tavily-a",
        "Bearer test-tavily-b",
        "Bearer test-tavily-b",  # the spent key is not asked again during its cooldown
    ]
    keypool.reset()


@respx.mock
async def test_wikipedia_builds_urls_and_strips_snippet_html() -> None:
    route = respx.get(WIKIPEDIA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "query": {
                    "search": [
                        {
                            "title": "Electric vehicle (India)",
                            "snippet": (
                                'The <span class="searchmatch">EV</span> market &amp; policy'
                            ),
                        },
                        {"title": None, "snippet": "dropped"},
                    ]
                }
            },
        )
    )
    hits = await WikipediaSearch("research-agent/0.1 (python-httpx)", 5).search("EV India", 2)
    assert hits == [
        SearchHit(
            # parentheses unescaped, as in Wikipedia's own URLs and other engines' results
            "https://en.wikipedia.org/wiki/Electric_vehicle_(India)",
            "Electric vehicle (India)",
            "The EV market & policy",
            "wikipedia",
        )
    ]
    request = route.calls.last.request
    assert request.url.params["srsearch"] == "EV India"
    assert request.url.params["srlimit"] == "2"
    assert request.headers["user-agent"] == "research-agent/0.1 (python-httpx)"


@respx.mock
async def test_wikipedia_http_error_raises_so_the_chain_moves_on() -> None:
    respx.get(WIKIPEDIA_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        await WikipediaSearch("ua", 5).search("q", 2)


def test_default_wikipedia_user_agent_has_no_contact_details() -> None:
    agent = make().wikipedia_user_agent
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", agent)  # no email address
    assert not re.search(r"https?://", agent)  # no project URL by default
