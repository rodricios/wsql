import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web

from wsql import WSQLExecutor, parse

CATALOG = 'WITH items AS (SELECT string(.) AS slug FROM https://example.org/list PER //li) '


@pytest.mark.parametrize(
    'clause',
    [
        'LEFT JOIN items ON items.slug',
        'RIGHT JOIN items ON items.slug',
        'FULL JOIN items ON items.slug',
        'CROSS JOIN items',
        'INNER JOIN items',
        'INNER JOIN items ON 1 = 0',
        'INNER JOIN items ON other.slug',
        'INNER JOIN items ON items.typo',
        'INNER JOIN missing ON missing.slug',
    ],
)
def test_reject_unsupported_joins(clause):
    with pytest.raises(ValueError, match='JOIN|ON|CTE'):
        parse(CATALOG + 'SELECT //h1 FROM https://example.org/ ' + clause)


@pytest.mark.parametrize(
    'query',
    [
        'SELECT //h1 FROM https://example.org/{items.typo}',
        'SELECT //h1 FROM https://example.org/{other.slug}',
        'SELECT //h1 FROM https://example.org/{unqualified}',
        'SELECT items.typo FROM https://example.org/ INNER JOIN items ON items.slug',
        'SELECT items.slug FROM https://example.org/',
        'SELECT //h1 FROM (SELECT //a FROM https://example.org/ INNER JOIN items ON 1 = 0) AS x',
    ],
)
def test_reject_unresolved_references(query):
    with pytest.raises(ValueError, match='CTE|template|JOIN'):
        parse(CATALOG + query)


@pytest_asyncio.fixture
async def site():
    state = SimpleNamespace(paths=[], active=0, peak=0)

    async def handle(request):
        state.paths.append(request.path)
        if request.path == '/list':
            html = '<li id="1">a</li><li id="2">b</li><li id="3">a</li><li id="4"></li>'
        elif request.path == '/bad':
            raise web.HTTPNotFound()
        else:
            state.active += 1
            state.peak = max(state.active, state.peak)
            await asyncio.sleep(0.03)
            state.active -= 1
            html = f'<h1>{request.path}</h1><p>{request.headers.get("X-Test", "")}</p>'
            if request.path in ('/a', '/b'):
                html += f'<a href="{request.path}/next">next</a>'
        return web.Response(text=html, content_type='text/html')

    app = web.Application()
    app.router.add_get('/{path:.*}', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        state.url = f'http://127.0.0.1:{runner.addresses[0][1]}'
        yield state
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_unused_cte_never_reaches_the_server(site):
    query = f"""
        WITH unused AS (SELECT //h1 FROM {site.url}/bad)
        SELECT string(//h1) AS title FROM {site.url}/home
    """
    assert await WSQLExecutor(yield_errors=True).execute_collect(query) == [{'title': '/home'}]
    assert site.paths == ['/home']


@pytest.mark.asyncio
async def test_default_crawler_honors_headers(site):
    rows = await WSQLExecutor(headers={'X-Test': 'sent'}).execute_collect(
        f'SELECT string(//p) AS header FROM {site.url}/home'
    )
    assert rows == [{'header': 'sent'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('join', ['', 'INNER JOIN items ON items.slug'])
@pytest.mark.parametrize(('concurrency', 'per_host'), [(4, 1), (1, 4), (2, 2)])
async def test_template_fetches_once_and_preserves_input_rows(site, join, concurrency, per_host):
    query = f"""
        WITH items AS (
            SELECT string(.) AS slug, string(@id) AS id FROM {site.url}/list PER //li
        )
        SELECT items.id, string(//h1) AS title FROM {site.url}/{{items.slug}} {join}
    """
    executor = WSQLExecutor(concurrency=concurrency, per_host=per_host)
    rows = await executor.execute_collect(query)
    assert site.peak == min(concurrency, per_host)
    assert sorted(site.paths) == ['/a', '/b', '/list']
    assert sorted((row['id'], row['title']) for row in rows) == [
        ('1', '/a'),
        ('2', '/b'),
        ('3', '/a'),
    ]


@pytest.mark.asyncio
async def test_failed_template_provider_reports_error_once(site):
    query = f"""
        WITH items AS (SELECT string(.) AS slug FROM {site.url}/bad)
        SELECT //h1 FROM {site.url}/{{items.slug}}
    """
    rows = await WSQLExecutor(yield_errors=True).execute_collect(query)
    assert site.paths == ['/bad']
    assert [row.get('__type__') for row in rows] == ['error']


@pytest.mark.asyncio
async def test_join_key_filters_empty_values_independently_of_template(site):
    query = f"""
        WITH items AS (
            SELECT string(.) AS slug, string(@id) AS id FROM {site.url}/list PER //li
        )
        SELECT items.slug, string(//h1) AS title FROM {site.url}/{{items.id}}
        INNER JOIN items ON items.slug
    """
    rows = await WSQLExecutor().execute_collect(query)
    assert sorted(row['title'] for row in rows) == ['/1', '/2', '/3']
    assert '/4' not in site.paths


@pytest.mark.asyncio
async def test_join_inside_required_cte_preserves_duplicate_source_rows(site):
    query = f"""
        WITH items AS (SELECT string(.) AS slug FROM {site.url}/list PER //li),
        details AS (
            SELECT items.slug, string(//h1) AS title FROM {site.url}/detail
            INNER JOIN items ON items.slug
        )
        SELECT details.title, items.slug FROM {site.url}/{{details.slug}}
        INNER JOIN items ON items.slug
    """
    rows = await WSQLExecutor().execute_collect(query)
    assert sorted(row['slug'] for row in rows) == ['a', 'a', 'b']
    assert {row['title'] for row in rows} == {'/detail'}


@pytest.mark.asyncio
async def test_follow_uses_resolved_seeds_and_shared_host_limit(site):
    query = f"""
        WITH items AS (SELECT string(.) AS slug FROM {site.url}/list PER //li)
        SELECT items.slug, string(//h1) AS title FROM {site.url}/{{items.slug}}
        FOLLOW //a/@href DEPTH 1
    """
    rows = await WSQLExecutor(concurrency=4, per_host=1).execute_collect(query)
    assert sorted(site.paths) == ['/a', '/a/next', '/b', '/b/next', '/list']
    assert site.peak == 1
    assert sorted(row['title'] for row in rows) == [
        '/a',
        '/a',
        '/a/next',
        '/a/next',
        '/b',
        '/b/next',
    ]


@pytest.mark.asyncio
async def test_cycle_fails_before_any_requests(site):
    query = f"""
        WITH items AS (SELECT string(.) AS slug FROM {site.url}/{{items.slug}})
        SELECT //h1 FROM {site.url}/{{items.slug}}
    """
    with pytest.raises(ValueError, match='cycle'):
        await WSQLExecutor().execute_collect(query)
    assert site.paths == []


@pytest.mark.parametrize('limits', [{'concurrency': 0}, {'per_host': 0}])
def test_invalid_limits_fail_instead_of_hanging(limits):
    with pytest.raises(ValueError, match='positive'):
        WSQLExecutor(**limits)
