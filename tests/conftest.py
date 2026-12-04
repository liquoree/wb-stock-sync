"""Тесты никогда не обращаются к реальной сети."""

import socket

import pytest


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_socketpair = socket.socketpair

    def denied(*args: object, **kwargs: object) -> None:
        raise AssertionError("Тест попытался открыть реальную сеть")

    def local_pair(*args: object, **kwargs: object) -> tuple[socket.socket, socket.socket]:
        # Windows asyncio использует loopback socketpair как внутренний wakeup pipe.
        # Снимаем запрет только внутри синхронного stdlib socketpair, не вокруг теста.
        with monkeypatch.context() as context:
            context.setattr(socket.socket, "connect", original_connect)
            context.setattr(socket.socket, "connect_ex", original_connect_ex)
            return original_socketpair(*args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket, "socketpair", local_pair)
