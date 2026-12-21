"""Execute the dependencies of a WSQL query with isolated wxpath engines."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterator
from contextlib import aclosing
from graphlib import TopologicalSorter
from typing import Any, AsyncGenerator

from wxpath.core.runtime.engine import WXPathEngine
from wxpath.http.client import crawler as crawler_module

from wsql.core.models import (
    _CTE_REF_FROM_URL_RE,
    FromClause,
    WSQLProgram,
    WSQLQuery,
)
from wsql.core.parser import (
    _build_dependencies,
    _transpile_query,
    _validate_references,
    parse,
)
from wsql.util.logging import get_logger
from wsql.util.rows import row_to_dict

log = get_logger(__name__)


def _get_effective_max_depth(query: WSQLQuery) -> int:
    """Extract the effective max crawl depth from a query.

    For queries with subquery sources, the effective depth is the
    *inner* subquery's depth.
    """
    fc = query.from_clause
    if fc.subquery:
        return _get_effective_max_depth(fc.subquery)
    return fc.depth


Crawler = crawler_module.Crawler
try:
    PlaywrightCrawler = crawler_module.PlaywrightCrawler
except AttributeError:
    PlaywrightCrawler = None
try:
    FlareSolverrCrawler = crawler_module.FlareSolverrCrawler
except AttributeError:
    FlareSolverrCrawler = None

CRAWLER_NAME_TO_CRAWLER_CLASS: dict[str, type[Any]] = {
    'default': Crawler,
    'aiohttp': Crawler,
}
if PlaywrightCrawler is not None:
    CRAWLER_NAME_TO_CRAWLER_CLASS['playwright'] = PlaywrightCrawler
if FlareSolverrCrawler is not None:
    CRAWLER_NAME_TO_CRAWLER_CLASS['flaresolverr'] = FlareSolverrCrawler


def _get_crawler_class(crawler_name: str | None = None) -> type[Any]:
    """Get the crawler class for a given crawler name."""
    if crawler_name is None:
        return Crawler
    # TODO: Change this runtime error to a parse error.
    if crawler_name not in CRAWLER_NAME_TO_CRAWLER_CLASS:
        raise ValueError(f'Invalid crawler name: {crawler_name}')
    return CRAWLER_NAME_TO_CRAWLER_CLASS[crawler_name]


def _validate_click_requires_playwright(
    from_clause: FromClause,
    resolved_crawler_name: str | None,
) -> None:
    """Ensure ``CLICK`` pagination only runs under the playwright crawler.

    Raises:
        ValueError: If ``from_clause.click`` is set but the resolved
            crawler is not ``\"playwright\"``.
    """
    if from_clause.click and resolved_crawler_name != 'playwright':
        raise ValueError(
            'CLICK pagination requires CRAWLER playwright (got '
            f'{resolved_crawler_name!r}). Add CRAWLER playwright to the '
            'FROM clause or configure default_crawler_name="playwright".'
        )


class WSQLExecutor:
    """High-level executor for WSQL programs.

    Only CTEs reachable from the main query run. Each level shares
    the configured request limits across all of its crawlers.

    All HTTP fetching is delegated to the wxpath engine.

    Args:
        default_crawler_name: Default crawler type used when query does not
            provide ``CRAWLER <name>`` inline.
        concurrency: Number of concurrent fetches.
        per_host: Number of concurrent fetches per host.
        respect_robots: Whether to respect ``robots.txt``.
        verify_ssl: Whether TLS certificate verification is enabled.
        headers: Optional HTTP headers for crawler requests.
        playwright_stealth: Whether to enable Playwright stealth mode.
        flaresolverr_url: FlareSolverr API endpoint when that crawler is used.
        yield_errors: Whether to yield error dictionaries for failures.

    Notes:
        ``default_crawler_name`` is the public crawler selection API.
        ``WSQLExecutor`` intentionally does not accept a pre-built engine,
        because shared engine instances are not concurrency-safe across
        independent query executions.
    """

    def __init__(
        self,
        default_crawler_name: str | None = None,
        concurrency: int = 16,
        per_host: int = 8,
        respect_robots: bool = False,
        verify_ssl: bool = True,
        headers: dict[str, str] | None = None,
        playwright_stealth: bool = False,
        flaresolverr_url: str = 'http://localhost:8191/v1',
        yield_errors: bool = False,
        download_delay: float | None = None,
        **legacy_kwargs: Any,
    ) -> None:
        if 'engine' in legacy_kwargs:
            raise TypeError(
                'WSQLExecutor(..., engine=...) is no longer supported because '
                'shared engines are not concurrency-safe. Configure crawler '
                'behavior with default_crawler_name and executor settings.'
            )
        if 'crawler' in legacy_kwargs:
            raise TypeError(
                'WSQLExecutor(..., crawler=...) is no longer supported. '
                'Use default_crawler_name for crawler selection.'
            )
        if legacy_kwargs:
            unknown = ', '.join(sorted(legacy_kwargs))
            raise TypeError(f'Unexpected keyword argument(s): {unknown}')

        self._default_crawler_name = (
            default_crawler_name.strip().lower()
            if isinstance(default_crawler_name, str) and default_crawler_name.strip()
            else None
        )
        if concurrency < 1 or per_host < 1:
            raise ValueError('concurrency and per_host must be positive')
        self._concurrency = concurrency
        self._per_host = per_host
        self._respect_robots = respect_robots
        self._verify_ssl = verify_ssl
        self._headers = dict(headers) if headers else None
        self._playwright_stealth = playwright_stealth
        self._flaresolverr_url = flaresolverr_url
        self.yield_errors = yield_errors
        self._download_delay = (
            max(0.0, float(download_delay)) if download_delay is not None else None
        )

    def _resolve_crawler_name(self, crawler_name: str | None = None) -> str | None:
        """Resolve crawler name with expression value taking precedence."""
        if isinstance(crawler_name, str) and crawler_name.strip():
            return crawler_name.strip().lower()
        return self._default_crawler_name

    def _create_engine(
        self,
        crawler_name: str | None = None,
        from_clause: FromClause | None = None,
    ) -> WXPathEngine:
        """Create a fresh WXPathEngine instance.

        Args:
            crawler_name: Inline ``CRAWLER <name>`` override from the query,
                if any.
            from_clause: The originating ``FromClause``, used to validate
                that ``CLICK`` pagination is paired with the ``playwright``
                crawler.
        """
        resolved_crawler_name = self._resolve_crawler_name(crawler_name)
        if from_clause is not None:
            _validate_click_requires_playwright(from_clause, resolved_crawler_name)
        crawler = self._create_crawler(resolved_crawler_name)
        log.debug('Creating WXPathEngine with crawler %s', crawler)

        return WXPathEngine(
            crawler=crawler,
            concurrency=self._concurrency,
            per_host=self._per_host,
            respect_robots=self._respect_robots,
        )

    def _create_crawler(self, crawler_name: str | None = None) -> Any:
        """Apply executor settings to both default and named crawlers."""
        crawler_class = _get_crawler_class(crawler_name)
        crawler_kwargs: dict[str, Any] = {
            'concurrency': self._concurrency,
            'per_host': self._per_host,
            'respect_robots': self._respect_robots,
            'verify_ssl': self._verify_ssl,
            'headers': self._headers,
        }
        if self._download_delay is not None:
            from wxpath.http.policy.throttler import FixedDelayThrottler, ImpoliteThrottle

            if self._download_delay > 0:
                crawler_kwargs['throttler'] = FixedDelayThrottler(self._download_delay)
            else:
                crawler_kwargs['throttler'] = ImpoliteThrottle()
        if crawler_name == 'playwright':
            crawler_kwargs['stealth'] = self._playwright_stealth
        elif crawler_name == 'flaresolverr':
            crawler_kwargs['flaresolverr_url'] = self._flaresolverr_url

        return crawler_class(**crawler_kwargs)

    async def execute(
        self,
        source: str | WSQLProgram,
        progress: bool = False,
        yield_errors: bool | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Execute a WSQL query and yield result dictionaries.

        Resolve JOIN and URL dependencies before making any requests.

        Args:
            source: WSQL source string or pre-parsed ``WSQLProgram``.
            progress: If ``True``, show progress bar.
            yield_errors: If ``True``, yield error dictionaries.

        Yields:
            Result dictionaries from ``SELECT`` column evaluation.
        """
        log.info('Executing WSQL query %s', source)
        if isinstance(source, str):
            program = parse(source)
        else:
            program = source
            _validate_references(program)
        if yield_errors is None:
            yield_errors = self.yield_errors

        dependencies, _ = _build_dependencies(program)
        main = program.main_query.alias
        required = _collect_required_queries(dependencies, main)
        queries = {q.alias: q for q in program.get_all_queries() if q.alias in required}
        plan = TopologicalSorter({name: dependencies[name] for name in queries})
        plan.prepare()

        contexts: dict[str, list[Context]] = defaultdict(list)
        global_slots = asyncio.Semaphore(self._concurrency)
        host_slots = defaultdict(lambda: asyncio.Semaphore(self._per_host))
        pending = asyncio.Queue(maxsize=self._concurrency)

        async def run(job: CrawlJob) -> None:
            query, url, inputs = job
            fc = query.from_clause
            segments = _transpile_query(query)
            columns = [col for col in query.select if col.is_cte_ref]
            if url is not None:
                segments[0].args[0].value = url
                segments[0].projection_metadata.projected_values = _values(fc, inputs[0])

            engine = self._create_engine(fc.crawler_name, fc)
            # wxpath keeps request limits on each crawler. Share only the
            # permits so FOLLOW requests also count against this program.
            if isinstance(engine, WXPathEngine) and len(required) > 1:
                engine.crawler._sem_global = global_slots
                engine.crawler._sem_host = host_slots
            outputs = engine.run(
                segments,
                _get_effective_max_depth(query),
                progress=progress,
                yield_errors=yield_errors,
            )
            async with aclosing(outputs):
                async for output in outputs:
                    if isinstance(output, dict) and output.get('__type__') == 'error':
                        if yield_errors:
                            await pending.put(output)
                        continue
                    row = row_to_dict(output)
                    if row is None:
                        continue
                    for context in inputs:
                        merged = dict(row)
                        for col in columns:
                            merged[col.alias] = context[col.cte_name].get(col.cte_field)
                        if query.alias == main:
                            await pending.put(merged)
                        else:
                            contexts[query.alias].append({**context, query.alias: merged})

        async def worker(jobs: Iterator[CrawlJob]) -> None:
            try:
                for job in jobs:
                    await run(job)
            except Exception as exc:
                await pending.put(exc)
            else:
                await pending.put(None)

        while plan.is_active():
            level = plan.get_ready()
            jobs = (
                job
                for name in level
                for job in _crawl_jobs(queries[name], dependencies[name], contexts)
            )
            count = self._concurrency
            if not any(dependencies[name] for name in level):
                count = min(count, len(level))
            tasks = [asyncio.create_task(worker(jobs)) for _ in range(count)]
            try:
                remaining = len(tasks)
                while remaining:
                    item = await pending.get()
                    if item is None:
                        remaining -= 1
                    elif isinstance(item, Exception):
                        raise item
                    else:
                        yield item
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            plan.done(*level)

    async def execute_collect(
        self,
        source: str | WSQLProgram,
        progress: bool = False,
        yield_errors: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a WSQL query and return all results as a list."""
        results: list[dict[str, Any]] = []
        async for output in self.execute(source, progress, yield_errors):
            results.append(output)
        return results


# --------------------------------------------------------------------
#  Helper functions
# --------------------------------------------------------------------


def _collect_required_queries(
    dependencies: dict[str, list[str]],
    sink: str,
) -> set[str]:
    """Collect all queries required to produce results for *sink*.

    Args:
        dependencies: Query dependency map (consumer -> providers).
        sink: Target query alias (typically ``main``).

    Returns:
        Set containing *sink* and all transitive provider queries.
    """
    required: set[str] = set()
    stack = [sink]
    while stack:
        node = stack.pop()
        if node in required:
            continue
        required.add(node)
        stack.extend(dependencies.get(node, []))
    return required


Context = dict[str, dict[str, Any]]
CrawlJob = tuple[WSQLQuery, str | None, list[Context]]


def _combine_provider_contexts(
    providers: list[str], contexts: dict[str, list[Context]]
) -> Iterator[Context]:
    """Combine branches only when they descend from the same source row."""
    if not providers:
        yield {}
        return
    if len(providers) == 1:
        yield from contexts[providers[0]]
        return
    for left in _combine_provider_contexts(providers[:-1], contexts):
        for right in contexts[providers[-1]]:
            if all(left[key] is right[key] for key in left.keys() & right.keys()):
                yield left | right


def _values(source: FromClause, context: Context) -> dict[str, Any]:
    return {
        ref.key(): context[ref.cte_name].get(ref.cte_field) for ref in source.expected_projections
    }


def _crawl_jobs(
    query: WSQLQuery, providers: list[str], contexts: dict[str, list[Context]]
) -> Iterator[CrawlJob]:
    """Group equal template URLs within one query, keeping every contributing row."""
    source = query.from_clause
    while source.subquery:
        source = source.subquery.from_clause
    groups: dict[str, list[Context]] = defaultdict(list)
    keys = [(join.cte_name, join.on_field.split('.')[1]) for join in query.joins]
    for context in _combine_provider_contexts(providers, contexts):
        if any(context[name].get(key) in (None, '', []) for name, key in keys):
            continue
        if not source.expected_projections:
            yield query, None, [context]
            continue
        values = _values(source, context)
        if any(value in (None, '', []) for value in values.values()):
            continue
        url = _CTE_REF_FROM_URL_RE.sub(
            lambda match, row=values: str(row[f'{match[1]}.{match[2]}']), source.url
        )
        groups[url].append(context)

    for url, inputs in groups.items():
        yield query, url, inputs


# --------------------------------------------------------------------
#  Synchronous blocking API
# --------------------------------------------------------------------


def wsql_execute(
    source: str | WSQLProgram,
    progress: bool = False,
    executor: WSQLExecutor | None = None,
    yield_errors: bool | None = None,
) -> list[dict[str, Any]]:
    """Execute a WSQL query synchronously and return all results.

    This function creates its own event loop and must **not** be
    called from within an active asyncio event loop.

    Args:
        source: WSQL source string or pre-parsed ``WSQLProgram``.
        progress: Whether to show progress bar.
        executor: Optional pre-configured ``WSQLExecutor``.
        yield_errors: Override the configured executor error setting.

    Returns:
        List of result dictionaries.

    Example::

        >>> results = wsql_execute(
        ...     "SELECT //h1/text() AS title FROM https://example.com DEPTH 1"
        ... )
        >>> results[0]['title']
        'Example Domain'
    """
    if executor is None:
        executor = WSQLExecutor()

    previous_loop: asyncio.AbstractEventLoop | None
    try:
        previous_loop = asyncio.get_event_loop()
    except RuntimeError:
        previous_loop = None

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        return loop.run_until_complete(executor.execute_collect(source, progress, yield_errors))
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
        if previous_loop is not None and not previous_loop.is_closed():
            asyncio.set_event_loop(previous_loop)
        else:
            asyncio.set_event_loop(asyncio.new_event_loop())
