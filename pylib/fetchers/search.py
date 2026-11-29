'''
Web search ("SERP") fetchers: turn a *query* into a markdown list of result
URLs + snippets, so a controller can discover opportunities by search instead of
by crawling a fixed listing page.

Unlike the page fetchers (`fetch(url)`), a searcher takes a query
(`search(query)`) and returns a `FetchResult` whose markdown lists each result's
title, URL, and snippet. That markdown drops straight into the same
extract→validate pipeline the page fetchers feed: the result URLs appear
verbatim, so they serve as the allow-list for any URL the LLM later returns.

Providers:
  - **tavily** — Tavily Search API. Secret: `TAVILY_API_KEY` (env).
  - **brave**  — Brave Web Search API. Secret: `BRAVE_API_KEY` (env).

Non-secret knobs live in `config.toml [fetch]` (`tavily_max_results`,
`brave_max_results`). Keys are secrets and stay in the environment, like every
other Anya secret.

`search(query, max_age_days=N)` asks for recent results only. Both providers take
coarse windows, so N rounds up to a day, week, month, or year. The normalized results
are also returned as `FetchResult.items` ({title, url, snippet, published}), where
`published` is whatever date or age the provider gave, or ''.
'''

import os
from collections.abc import Callable
from typing import Protocol

import httpx
import structlog

from anya._http import client_or_new
from anya.config import get_config
from anya.fetchers.protocol import FetchResult


logger = structlog.get_logger()

TAVILY_SEARCH_URL = 'https://api.tavily.com/search'
BRAVE_SEARCH_URL = 'https://api.search.brave.com/res/v1/web/search'


def _results_to_markdown(query: str, results: list[dict]) -> str:
    '''
    Render normalized results ({title, url, snippet}) into markdown. Each URL is
    emitted verbatim on its own line so downstream URL allow-listing can find it.
    '''
    lines = [f'# Search results for: {query}', '']
    for r in results:
        title = (r.get('title') or '').strip() or '(untitled)'
        url = (r.get('url') or '').strip()
        snippet = (r.get('snippet') or '').strip()
        published = (r.get('published') or '').strip()
        lines.append(f'## {title}')
        if url:
            lines.append(url)
        if published:
            lines.append(f'Published: {published}')
        if snippet:
            lines.append('')
            lines.append(snippet)
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def _parse_tavily(data: dict) -> list[dict]:
    '''Normalize a Tavily /search JSON response to [{title, url, snippet}].'''
    out = []
    for r in (data.get('results') or []):
        if not isinstance(r, dict):
            continue
        out.append({
            'title': r.get('title', ''),
            'url': r.get('url', ''),
            'snippet': r.get('content', ''),
            'published': r.get('published_date') or '',
        })
    return out


def _parse_brave(data: dict) -> list[dict]:
    '''Normalize a Brave web-search JSON response to [{title, url, snippet}].'''
    out = []
    for r in ((data.get('web') or {}).get('results') or []):
        if not isinstance(r, dict):
            continue
        out.append({
            'title': r.get('title', ''),
            'url': r.get('url', ''),
            'snippet': r.get('description', ''),
            'published': r.get('page_age') or r.get('age') or '',
        })
    return out


# Recency windows both providers understand, smallest first: (max days, tavily, brave).
_RECENCY = ((1, 'day', 'pd'), (7, 'week', 'pw'), (31, 'month', 'pm'), (366, 'year', 'py'))


def recency_window(max_age_days: int | None) -> tuple[str, str] | None:
    '''
    The smallest provider window covering max_age_days, as (tavily time_range, brave
    freshness), or None for no limit (None, or older than a year).
    '''
    if max_age_days is None:
        return None
    for days, tavily, brave in _RECENCY:
        if max_age_days <= days:
            return tavily, brave
    return None


class WebSearcher(Protocol):
    '''Anything with an async search(query) -> FetchResult (the SERP analogue of WebFetcher).'''

    async def search(self, query: str, *, max_age_days: int | None = None) -> FetchResult:
        '''Run a search (optionally recent results only) and return its results as markdown and items.'''
        ...


# Search provider name → constructor; see register_searcher().
SEARCHERS: dict[str, Callable[..., WebSearcher]] = {}


def register_searcher(name: str, factory: Callable[..., WebSearcher]) -> None:
    '''Make a search provider available to create_searcher() (and `anya fetch --method`).'''
    SEARCHERS[name] = factory


class TavilySearchFetcher:
    '''Tavily Search API. Key from `TAVILY_API_KEY`; result count from config.'''

    def __init__(self, api_key: str | None = None, max_results: int | None = None,
                 timeout: float = 30.0, client: httpx.AsyncClient | None = None):
        self.api_key = api_key or os.environ.get('TAVILY_API_KEY')
        self.max_results = max_results if max_results is not None else get_config().fetch.tavily_max_results
        self.timeout = timeout
        self.client = client

    async def search(self, query: str, *, max_age_days: int | None = None) -> FetchResult:
        if not self.api_key:
            logger.warning('TAVILY_API_KEY not set; tavily search skipped', query=query)
            return FetchResult(url=query, markdown='', success=False, error='TAVILY_API_KEY not set')
        body = {
            'api_key': self.api_key,
            'query': query,
            'max_results': self.max_results,
            'search_depth': 'basic',
        }
        if window := recency_window(max_age_days):
            body['time_range'] = window[0]
        try:
            async with client_or_new(self.client, lambda: httpx.AsyncClient(timeout=self.timeout)) as client:
                resp = await client.post(TAVILY_SEARCH_URL, json=body)
                resp.raise_for_status()
                results = _parse_tavily(resp.json())
        except Exception as e:  # noqa: BLE001
            return FetchResult(url=query, markdown='', success=False, error=f'Tavily search failed: {e}')
        return FetchResult(url=query, markdown=_results_to_markdown(query, results),
                           title=f'Tavily: {query}', success=True, items=results)


class BraveSearchFetcher:
    '''Brave Web Search API. Key from `BRAVE_API_KEY`; result count from config.'''

    def __init__(self, api_key: str | None = None, max_results: int | None = None,
                 timeout: float = 30.0, client: httpx.AsyncClient | None = None):
        self.api_key = api_key or os.environ.get('BRAVE_API_KEY')
        self.max_results = max_results if max_results is not None else get_config().fetch.brave_max_results
        self.timeout = timeout
        self.client = client

    async def search(self, query: str, *, max_age_days: int | None = None) -> FetchResult:
        if not self.api_key:
            logger.warning('BRAVE_API_KEY not set; brave search skipped', query=query)
            return FetchResult(url=query, markdown='', success=False, error='BRAVE_API_KEY not set')
        params: dict = {'q': query, 'count': self.max_results}
        if window := recency_window(max_age_days):
            params['freshness'] = window[1]
        try:
            async with client_or_new(self.client, lambda: httpx.AsyncClient(timeout=self.timeout)) as client:
                resp = await client.get(BRAVE_SEARCH_URL, params=params, headers={
                    'X-Subscription-Token': self.api_key,
                    'Accept': 'application/json',
                })
                resp.raise_for_status()
                results = _parse_brave(resp.json())
        except Exception as e:  # noqa: BLE001
            return FetchResult(url=query, markdown='', success=False, error=f'Brave search failed: {e}')
        return FetchResult(url=query, markdown=_results_to_markdown(query, results),
                           title=f'Brave: {query}', success=True, items=results)


def create_searcher(provider: str = 'tavily', **kwargs) -> WebSearcher:
    '''
    Create a searcher by provider name: 'tavily', 'brave', or any name added with
    register_searcher(). Mirrors create_fetcher, but searchers take a query, not a URL.
    '''
    try:
        factory = SEARCHERS[provider]
    except KeyError:
        raise ValueError(f'Unknown search provider {provider!r}. Registered: {sorted(SEARCHERS)}') from None
    return factory(**kwargs)


async def search_web(query: str, *, provider: str = 'tavily', searcher: WebSearcher | None = None,
                     max_age_days: int | None = None) -> FetchResult:
    '''Run a search and return markdown results (and items). Convenience for jobs/controllers.'''
    s = searcher or create_searcher(provider)
    if max_age_days is None:  # keep working with custom searchers that predate max_age_days
        return await s.search(query)
    return await s.search(query, max_age_days=max_age_days)


register_searcher('tavily', TavilySearchFetcher)
register_searcher('brave', BraveSearchFetcher)
