import socket

import pytest

from harness import ports


def test_ports_start_at_8801_and_never_use_the_manual_testing_port():
    got = ports.pick_ports(3, is_free=lambda p: True)
    assert got == [8801, 8802, 8803]
    assert 8765 not in ports.pick_ports(3, start=8764, is_free=lambda p: True)


def test_busy_ports_are_skipped():
    busy = {8801, 8803}
    assert ports.pick_ports(2, is_free=lambda p: p not in busy) == [8802, 8804]


def test_it_gives_up_rather_than_loop():
    with pytest.raises(RuntimeError):
        ports.pick_ports(2, is_free=lambda p: False)


def test_is_free_sees_a_real_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert ports.is_free(port) is False
    finally:
        s.close()
    assert ports.is_free(port) is True


def test_a_port_with_only_time_wait_connections_counts_as_free():
    """The false alarm from the first live run: the server had exited, but its
    closed connections sat in TIME_WAIT and a plain bind() refused the port.
    The server itself binds with SO_REUSEADDR, so that is the test to use."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    conn, _ = listener.accept()
    conn.close()          # the side that closes first keeps the TIME_WAIT entry
    client.close()
    listener.close()
    assert ports.is_free(port) is True
