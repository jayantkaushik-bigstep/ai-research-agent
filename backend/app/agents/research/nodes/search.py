"""search node (RP-11): a section's queries → up to `MAX_CANDIDATES` candidate URLs to read.

Input (part of the section worker's state, wired by T15), a `SearchInput`: the `OutlineSection`
whose 2-3 queries are searched, concurrently, through `get_search_provider()` (fallback chain,
URL normalization and per-query dedupe live there; Contract 5).

Output: `{"candidates": [Candidate, ...]}`. Results are taken round-robin across the queries,
so every query contributes, then deduplicated across queries and capped at `MAX_PER_DOMAIN` per
domain and `MAX_CANDIDATES` in total. Candidates are only URLs to try: nothing is cited until the
read node has fetched it (Contract 1). No hits at all gives an empty list, and the read node marks
the section `insufficient_sources`.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection, Iterator
from itertools import chain, zip_longest
from typing import NotRequired, TypedDict
from urllib.parse import urlsplit

from app.agents.research.state import Candidate, OutlineSection
from app.providers.search import SearchHit, get_search_provider, normalize_url

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 8
MAX_PER_DOMAIN = 2
# Asked of each query: enough to fill MAX_CANDIDATES even if the others return nothing.
RESULTS_PER_QUERY = MAX_CANDIDATES


class SearchInput(TypedDict):
    section: OutlineSection
    report_id: NotRequired[str]
    # Set by `replace_sources` feedback (RP-16): weak sources and their domains are not
    # offered again.
    exclude_urls: NotRequired[list[str]]
    exclude_domains: NotRequired[list[str]]


async def search_section(state: SearchInput) -> dict[str, list[Candidate]]:
    section = state["section"]
    provider = get_search_provider()
    results = await asyncio.gather(
        *(provider.search(query, RESULTS_PER_QUERY) for query in section.queries)
    )
    candidates = select_candidates(
        results,
        exclude_urls=set(state.get("exclude_urls", [])),
        exclude_domains=set(state.get("exclude_domains", [])),
    )
    # Ids and counts only: queries and URLs can echo user content (Contract 6).
    logger.info(
        "search: %d candidates from %d queries, report_id=%s section_id=%s",
        len(candidates),
        len(section.queries),
        state.get("report_id"),
        section.id,
    )
    return {"candidates": candidates}


def select_candidates(
    results: list[list[SearchHit]],
    *,
    exclude_urls: Collection[str] = (),
    exclude_domains: Collection[str] = (),
) -> list[Candidate]:
    """Interleave the per-query results, drop duplicates and excluded URLs and domains, and
    enforce the domain and total caps."""
    seen: set[str] = set()
    per_domain: Counter[str] = Counter()
    candidates: list[Candidate] = []
    for hit in _round_robin(results):
        url = normalize_url(hit.url)  # the provider already normalized; this keeps it certain
        if url is None or url in seen:
            continue
        seen.add(url)
        domain = domain_of(url)
        if url in exclude_urls or domain in exclude_domains:
            continue
        if per_domain[domain] >= MAX_PER_DOMAIN:
            continue
        per_domain[domain] += 1
        candidates.append(Candidate(url=url, domain=domain, title=hit.title.strip() or None))
        if len(candidates) == MAX_CANDIDATES:
            break
    return candidates


def domain_of(url: str) -> str:
    """The host the domain cap counts by: lowercase, with a leading `www.` folded away.

    The cap is per host, not per registrable domain: `blog.x.com` and `x.com` count apart.
    """
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def _round_robin(results: list[list[SearchHit]]) -> Iterator[SearchHit]:
    rows = zip_longest(*results)
    return (hit for hit in chain.from_iterable(rows) if hit is not None)
