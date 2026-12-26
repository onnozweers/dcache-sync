"""Breaking off connections that another thread is using."""

from __future__ import annotations

import logging
import socket
from typing import Any, Iterator

logger = logging.getLogger("dcache_sync.remote")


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
