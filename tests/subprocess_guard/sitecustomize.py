"""Python автоматически подключает guard в дочерних CLI smoke-процессах."""

import socket


def denied(*args: object, **kwargs: object) -> None:
    raise RuntimeError("subprocess-network-disabled")


socket.socket.connect = denied  # type: ignore[method-assign]
socket.socket.connect_ex = denied  # type: ignore[method-assign, assignment]
socket.getaddrinfo = denied  # type: ignore[assignment]
