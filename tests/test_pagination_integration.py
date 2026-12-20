"""WSQL CLICK execution against wxpath's paginated response contract."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from wxpath.http.client.crawler import PlaywrightCrawler
from wxpath.http.client.request import Request
from wxpath.http.client.response import Response

from wsql.runtime import executor as executor_module
from wsql.runtime.executor import WSQLExecutor


class PaginatedCrawler(PlaywrightCrawler):
    """Provide two browser page responses without launching a browser."""

    requests: list[Request] = []

    async def __aenter__(self) -> PaginatedCrawler:
        return self

    async def __aexit__(self, *args) -> None:
        return None

    def submit(self, request: Request) -> None:
        self.requests.append(request)
        for number, name in enumerate(('one', 'two'), start=1):
            self._results.put_nowait(
                Response(
                    request,
                    200,
                    f'<html><body><li>{name}</li></body></html>',
                    page_url=f'https://example.test/page/{number}',
                    complete=number == 2,
                )
            )


@pytest.mark.asyncio
async def test_click_query_returns_rows_from_each_page(monkeypatch: pytest.MonkeyPatch) -> None:
    PaginatedCrawler.requests = []
    monkeypatch.setitem(
        executor_module.CRAWLER_NAME_TO_CRAWLER_CLASS, 'playwright', PaginatedCrawler
    )
    query = (
        'SELECT //li/text() AS name FROM https://example.test/page/1 '
        "CLICK //a[@id='next'] PAGES 2 CRAWLER playwright"
    )

    rows = await WSQLExecutor().execute_collect(query)

    assert rows == [{'name': 'one'}, {'name': 'two'}]
    assert len(PaginatedCrawler.requests) == 1
    assert PaginatedCrawler.requests[0].pagination.click_xpath == "//a[@id='next']"
    assert PaginatedCrawler.requests[0].pagination.max_pages == 2


@pytest.mark.asyncio
async def test_click_preserves_rows_and_reports_failed_navigation() -> None:
    pytest.importorskip('playwright.async_api')
    pytest.importorskip('playwright_stealth')
    paths = []

    async def handle(request: web.Request) -> web.Response:
        paths.append(request.path)
        if request.path == '/robots.txt':
            return web.Response(text='User-agent: *\nAllow: /\n')
        if request.path == '/failure':
            return web.Response(status=500, text='<li>error page</li>', content_type='text/html')
        following = {'/one': '/two', '/two': '/failure'}.get(request.path)
        if not following:
            raise web.HTTPNotFound()
        return web.Response(
            text=f"<li>{request.path[1:]}</li><a id='next' href='{following}'>Next</a>",
            content_type='text/html',
        )

    app = web.Application()
    app.router.add_get('/{path}', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        origin = f'http://127.0.0.1:{runner.addresses[0][1]}'
        query = (
            f'SELECT //li/text() AS name FROM {origin}/one '
            "CLICK //a[@id='next'] PAGES 3 CRAWLER playwright"
        )
        executor = WSQLExecutor(respect_robots=True, yield_errors=True)
        rows = await asyncio.wait_for(executor.execute_collect(query), timeout=30)
    finally:
        await runner.cleanup()

    assert paths[0] == '/robots.txt'
    assert rows[:-1] == [{'name': 'one'}, {'name': 'two'}]
    assert rows[-1]['reason'] == 'bad_status'
    assert rows[-1]['status'] == 500
    assert rows[-1]['url'] == origin + '/failure'
