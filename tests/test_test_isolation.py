from __future__ import annotations

import socket
import tempfile
from pathlib import Path

import pytest

import config


def test_runtime_paths_are_redirected_into_pytest_temp() -> None:
    pytest_root = Path(tempfile.gettempdir()).resolve()

    for name, _relative, _copy_existing in __import__("tests.conftest", fromlist=["_RUNTIME_PATHS"])._RUNTIME_PATHS:
        if not hasattr(config, name):
            continue
        path = Path(getattr(config, name)).resolve()
        assert path == pytest_root or pytest_root in path.parents, (name, path)


def test_order_ack_log_path_is_redirected() -> None:
    assert config.ORDER_ACK_LOG_PATH.endswith("runtime/order_acks_log.csv")


def test_remote_socket_connections_are_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="nonlocal network access blocked"):
            sock.connect(("198.51.100.1", 443))


def test_loopback_lookalike_hostname_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="nonlocal network access blocked"):
            sock.connect(("127.evil.invalid", 443))


def test_remote_udp_sends_are_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(RuntimeError, match="nonlocal network access blocked"):
            sock.sendto(b"x", ("198.51.100.1", 53))


def test_loopback_sockets_are_not_blocked() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=1.0):
            pass
    finally:
        listener.close()
