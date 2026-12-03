import asyncio

import httpx
import pytest

from wb_stock_sync.adapters.http import NetworkDisabledError, create_client
from wb_stock_sync.settings import Settings


def test_dry_run_blocks_even_injected_transport() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def run() -> None:
        async with create_client(Settings(), transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(NetworkDisabledError):
                await client.get("/api/v3/warehouses")

    asyncio.run(run())
    assert not calls


def test_factory_never_opens_network_by_default() -> None:
    settings = Settings(dry_run=False, token="fixture-only", warehouse_id=7)

    async def run() -> None:
        async with create_client(settings) as client:
            with pytest.raises(NetworkDisabledError):
                await client.get("/api/v3/warehouses")

    asyncio.run(run())


def test_redirect_is_not_followed_and_proxy_env_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", "nonexistent-certificate-file")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["authorization"] == "fixture-only"
        return httpx.Response(302, headers={"Location": "https://example.invalid/leak"})

    async def run() -> None:
        settings = Settings(dry_run=False, token="fixture-only", warehouse_id=7)
        async with create_client(settings, transport=httpx.MockTransport(handler)) as client:
            response = await client.get("/api/v3/warehouses")
            assert response.status_code == 302 and not client.follow_redirects
            assert not client.trust_env
            assert client.timeout.connect == 5

    asyncio.run(run())
    assert len(calls) == 1


def test_non_mock_transport_is_rejected_before_use() -> None:
    class InertTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            pytest.fail("Запрещённый transport не должен вызываться")

    settings = Settings(dry_run=False, token="fixture-only", warehouse_id=7)
    with pytest.raises(NetworkDisabledError, match="MockTransport"):
        create_client(settings, transport=InertTransport())  # type: ignore[arg-type]
