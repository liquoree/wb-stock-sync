"""Python автоматически подключает guard в дочерних CLI smoke-процессах."""

import socket

original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
original_socketpair = socket.socketpair


def denied(*args: object, **kwargs: object) -> None:
    raise RuntimeError("subprocess-network-disabled")


def local_pair(*args: object, **kwargs: object) -> tuple[socket.socket, socket.socket]:
    # Разрешаем только loopback socketpair, который Windows asyncio использует
    # как внутренний wakeup pipe; все остальные сетевые вызовы остаются закрыты.
    socket.socket.connect = original_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = original_connect_ex  # type: ignore[method-assign, assignment]
    try:
        return original_socketpair(*args, **kwargs)
    finally:
        socket.socket.connect = denied  # type: ignore[method-assign]
        socket.socket.connect_ex = denied  # type: ignore[method-assign, assignment]


socket.socket.connect = denied  # type: ignore[method-assign]
socket.socket.connect_ex = denied  # type: ignore[method-assign, assignment]
socket.getaddrinfo = denied  # type: ignore[assignment]
socket.socketpair = local_pair  # type: ignore[assignment]
