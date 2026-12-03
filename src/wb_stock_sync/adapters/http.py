"""Фабрика HTTP-клиента; реальная интеграция остаётся Story 2.1."""

import httpx

from wb_stock_sync.settings import Settings


class NetworkDisabledError(RuntimeError):
    pass


class DisabledTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise NetworkDisabledError("Сеть отключена в безопасном основании")


def create_client(
    settings: Settings, *, transport: httpx.MockTransport | None = None
) -> httpx.AsyncClient:
    """Только fake transport; сетевой transport ещё не реализован и не разрешён."""
    if transport is not None and not isinstance(transport, httpx.MockTransport):
        raise NetworkDisabledError("В этом этапе разрешён только MockTransport")
    return httpx.AsyncClient(
        base_url=settings.marketplace_url,
        transport=DisabledTransport() if settings.dry_run or transport is None else transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(
            settings.request_timeout, connect=settings.connect_timeout, pool=settings.pool_timeout
        ),
        limits=httpx.Limits(
            max_connections=settings.max_concurrency,
            max_keepalive_connections=settings.max_concurrency,
        ),
    )
