"""Breaking off connections: those that are dead, and those that another thread
is using."""

from __future__ import annotations

import logging
import socket
from typing import Any, Iterator

logger = logging.getLogger("dcache_sync.remote")


#: Seconds. Check a silent connection after this time, and then this often.
CHECK_AFTER, CHECK_EVERY = 60, 15


def notice_dead(client: Any, seconds: int) -> None:
    """Let the system break off a connection when the other side is gone for this
    long: it doesn't confirm that it received what we sent, or that it's still
    there. For instance because the network is gone, or because this computer
    has slept, which a virtual machine can't notice. Otherwise we would wait for
    an answer that never comes. A server that is busy does confirm it, so we can
    wait for its answer for much longer.

    Only for new connections.
    """
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    # The last one is only on Linux, and also counts while we are sending.
    for name, value in (("TCP_KEEPIDLE", CHECK_AFTER), ("TCP_KEEPINTVL", CHECK_EVERY),
                        ("TCP_KEEPCNT", max(1, (seconds - CHECK_AFTER) // CHECK_EVERY)),
                        ("TCP_USER_TIMEOUT", seconds * 1000)):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), value))
    try:
        for transport in (client._transport, *client._mounts.values()):
            pool = getattr(transport, "_pool", None)
            if pool is not None:
                pool._socket_options = [*(pool._socket_options or ()), *options]
    except AttributeError as exc:            # another version of httpx
        logger.debug("Can't set a time limit for dead connections: %s", exc)


def _sockets(client: Any) -> Iterator[socket.socket]:
    """The sockets of an httpx client. It has no public way to get them."""
    for transport in (client._transport, *client._mounts.values()):
        while hasattr(transport, "inner"):   # our own layer
            transport = transport.inner
        if transport is None or not hasattr(transport, "_pool"):
            continue
        for connection in list(transport._pool.connections):
            # Through e.g. a proxy, there are several layers.
            while getattr(connection, "_connection", None) is not None:
                connection = connection._connection
            stream = getattr(connection, "_network_stream", None)
            sock = stream.get_extra_info("socket") if stream is not None else None
            if sock is not None:
                yield sock


def hang_up(client: Any) -> None:
    """Let everything that uses this httpx client's connections fail at once.

    ``client.close()`` is not safe for that. It frees the numbers of the
    sockets, which the system gives to the next new connections, while the
    other threads still read from those numbers: they would then take data
    from connections that have nothing to do with it. After this, each thread
    closes its own connection. Close the client when they're ready.
    """
    try:
        for sock in _sockets(client):
            try:
                # Not SSLSocket.shutdown(), which changes the object as well.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass                         # closed already
    except AttributeError as exc:            # another version of httpx
        logger.debug("Can't hang up (%s); closing instead.", exc)
        client.close()
