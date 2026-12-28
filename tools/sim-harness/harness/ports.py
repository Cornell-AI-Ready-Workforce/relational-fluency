"""Ports for harness servers: 8801 and up, never 8765 (kept for manual testing)."""
from __future__ import annotations

import socket
from typing import Callable, Iterable, List

MANUAL_PORT = 8765
FIRST_PORT = 8801


def is_free(port: int) -> bool:
    # SO_REUSEADDR, as uvicorn binds: a port whose only trace is closed
    # connections in TIME_WAIT is free to a server, and a plain bind() says it
    # is not. An active listener still makes this bind fail.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_ports(n: int, *, start: int = FIRST_PORT, avoid: Iterable[int] = (MANUAL_PORT,),
               is_free: Callable[[int], bool] = is_free, span: int = 100) -> List[int]:
    avoid = set(avoid)
    got: List[int] = []
    for port in range(start, start + span):
        if port in avoid or not is_free(port):
            continue
        got.append(port)
        if len(got) == n:
            return got
    raise RuntimeError(f"found {len(got)} of {n} free ports in {start}..{start + span - 1}")
