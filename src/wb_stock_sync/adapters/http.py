"""HTTPX clients pinned to configured training hosts."""

import httpx

from wb_stock_sync.settings import Settings


class NetworkDisabledError(RuntimeError):
    pass


class DisabledTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise NetworkDisabledError("Сеть отключена в безопасном основании")


def create_client(
    settings: Settings,
    *,
    base_url: str | None = None,
    transport: httpx.MockTransport | None = None,
    allow_network: bool = False,
) -> httpx.AsyncClient:
    """Create a disabled, fake, or explicitly opted-in live client.

    Live transport requires both DRY_RUN=false and allow_network=True. The
    default remains offline, including for non-dry-run settings.
    """
    if transport is not None and not isinstance(transport, httpx.MockTransport):
        raise NetworkDisabledError("В этом этапе разрешён только MockTransport")
    selected_url = settings.marketplace_url if base_url is None else base_url
    allowed_urls = {settings.marketplace_url.rstrip("/"), settings.content_url.rstrip("/")}
    if selected_url.rstrip("/") not in allowed_urls:
        raise NetworkDisabledError("Разрешены только настроенные Content и Marketplace hosts")
    if settings.dry_run and allow_network:
        raise NetworkDisabledError("DRY_RUN блокирует сеть")
    if allow_network and not settings.token.strip():
        raise NetworkDisabledError("WB_TOKEN обязателен для сетевого клиента")
    if transport is not None and allow_network:
        raise NetworkDisabledError("Выберите fake transport или live transport, не оба")
    selected_transport: httpx.AsyncBaseTransport | None
    if settings.dry_run or (transport is None and not allow_network):
        selected_transport = DisabledTransport()
    else:
        selected_transport = transport
    headers = {} if settings.dry_run or not settings.token else {"Authorization": settings.token}
    return httpx.AsyncClient(
        base_url=selected_url.rstrip("/"),
        headers=headers,
        transport=selected_transport,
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
