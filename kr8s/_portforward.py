# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
from __future__ import annotations

import asyncio
import contextlib
import errno
import random
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Literal, Union

import anyio
import httpx
import httpx_ws

from ._exceptions import ConnectionClosedError, ServerError
from ._types import APIObjectWithPods

LocalPortType = Union[Literal["match", "auto"], int, None]

if TYPE_CHECKING:
    from ._objects import APIObject

if sys.version_info < (3, 12, 1):
    # contextlib.supress() in Python 3.12.1 supprts ExceptionGroups
    # For older versions, we use the exceptiongroup backport
    from exceptiongroup import suppress  # type: ignore # noqa: F811


class PortForward:
    """Start a tcp server and forward all connections to a Pod port.

    You can either pass a :class:`kr8s.objects.Pod` or any resource with a ``ready_pods`` method
    such as a :class:`kr8s.objects.Service`.

    .. note::
        The ``ready_pods`` method should return a list of Pods that are ready to accept connections.

    .. warning:
        Currently Port Forwards only work when using ``asyncio`` and not ``trio``.

    Args:
        resource:
            The Pod or Resource to forward to.
        remote_port:
            The port on the Pod to forward to.
        local_port:
            The local port to listen on. Defaults to ``"match"``, which will match the ``remote_port``.
            Set to ``"auto"`` or ``None`` to let the operating system pick a free port.
            Set to an ``int`` to specify a specific port.
        address:
            List of addresses or address to listen on. Defaults to ["127.0.0.1"], will listen only on 127.0.0.1.

    Example:
        This class can be used as a an async context manager or with explicit start/stop methods.

        Context manager:

        >>> async with PortForward(pod, 8888) as port:
        ...     print(f"Forwarding to port {port}")
        ...     # Do something with port 8888 on the Pod


        Explict start/stop:

        >>> pf = PortForward(pod, 8888)
        >>> await pf.start()
        >>> print(f"Forwarding to port {pf.local_port}")
        >>> # Do something with port 8888 on the Pod
        >>> await pf.stop()

        Explict bind address:

        >>> async with PortForward(pod, 8888, address=["127.0.0.1", "10.20.0.1"]) as port:
        ...     print(f"Forwarding to port {port}")
        ...     # Do something with port 8888 on the Pod, port will be bind to 127.0.0.1 and 10.20.0.1

    """

    def __init__(
        self,
        resource: APIObject,
        remote_port: int,
        local_port: LocalPortType = "match",
        address: list[str] | str = "127.0.0.1",
    ) -> None:
        with suppress(ImportError):
            import sniffio

            with suppress(sniffio.AsyncLibraryNotFoundError):
                if sniffio.current_async_library() != "asyncio":
                    raise RuntimeError(
                        "PortForward only works with asyncio, "
                        "see https://github.com/kr8s-org/kr8s/issues/104"
                    )
        self.server = None
        self.servers: list[asyncio.Server] = []
        self.remote_port = remote_port
        if local_port == "match":
            self.local_port = remote_port
        elif local_port == "auto" or local_port is None:
            self.local_port = 0
        elif isinstance(local_port, int):
            self.local_port = local_port
        else:
            raise TypeError("local_port must be 'match', 'auto', an int or None")
        if isinstance(address, str):
            address = [address]
        if not address:
            raise ValueError("address must name at least one address")
        self.address = address
        from ._objects import Pod

        if not isinstance(resource, Pod) and not hasattr(resource, "ready_pods"):
            raise ValueError(
                "resource must be a Pod or a resource with a ready_pods method"
            )
        self._resource = resource
        self.pod = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._closing = False
        self._run_task = None
        self._bg_future: asyncio.Future | None = None
        self._bg_task: asyncio.Task | None = None
        self._started: anyio.Event | None = None

    async def __aenter__(self, *args, **kwargs):
        self._run_task = self._run()
        return await self._run_task.__aenter__(*args, **kwargs)

    async def __aexit__(self, *args, **kwargs):
        assert self._run_task
        return await self._run_task.__aexit__(*args, **kwargs)

    async def start(self) -> int:
        """Start a background task with the port forward running.

        Returns:
            The local port the port forward listens on.

        Raises:
            OSError: If a local address cannot be bound.
        """
        return await self.async_start()

    async def async_start(self) -> int:
        if self._loop is None:
            self._loop = asyncio.get_event_loop()
        if self._bg_task is None:
            started = self._started = anyio.Event()

            async def f():
                self._bg_future = self._loop.create_future()
                try:
                    async with self:
                        started.set()
                        await self._bg_future
                finally:
                    started.set()

            task = self._bg_task = self._loop.create_task(f())
            try:
                await started.wait()
            except BaseException:
                if self._bg_task is task:
                    self._bg_task = None
                task.cancel()
                raise
        else:
            assert self._started
            await self._started.wait()
        if self._bg_task is not None and self._bg_task.done():
            # The port forward failed to start, raise its error.
            task, self._bg_task = self._bg_task, None
            task.result()
        return self.local_port

    async def stop(self) -> None:
        """Stop the background task."""
        return await self.async_stop()

    async def async_stop(self) -> None:
        task, self._bg_task = self._bg_task, None
        if self._bg_future is not None and not self._bg_future.done():
            self._bg_future.set_result(None)
        if task is not None:
            await task

    async def run_forever(self) -> None:
        """Run the port forward forever.

        Example:
            >>> pf = pod.portforward(remote_port=8888, local_port=8889)
            >>> # or
            >>> pf = PortForward(pod, remote_port=8888, local_port=8889)
            >>> await pf.run_forever()
        """
        return await self.async_run_forever()

    async def async_run_forever(self) -> None:
        async with self:
            with contextlib.suppress(asyncio.CancelledError):
                for server in self.servers:
                    await server.serve_forever()

    @asynccontextmanager
    async def _run(self) -> AsyncGenerator[int]:
        """Start the port forward for multiple bind addresses and yield the local port."""
        self._closing = False
        try:
            port = self.local_port
            first, *rest = self.address
            hosts = [first]
            if port == 0:
                # A host name can resolve to several addresses, and each would get its
                # own port 0. Bind them one at a time, so the rest reuse the first port.
                infos = await anyio.getaddrinfo(
                    first or None, 0, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
                )
                hosts = list(dict.fromkeys(str(info[4][0]) for info in infos))
                if not hosts:
                    raise OSError(f"{first!r} resolved to no address")
            errors = []
            for host in hosts:
                try:
                    server = await asyncio.start_server(
                        self._sync_sockets, port=port, host=host
                    )
                except OSError as e:
                    # Like kubectl for localhost, one address of the host name is enough.
                    # An address family that is not available, such as ::1 with IPv6
                    # off, can fail first: Python 3.11+ raises without an errno, older
                    # versions raise EADDRNOTAVAIL.
                    if not self.servers and e.errno not in (None, errno.EADDRNOTAVAIL):
                        raise
                    errors.append(e)
                    continue
                if not server.sockets:
                    # Python 3.9 and 3.10 return no sockets for a family the kernel lacks.
                    server.close()
                    errors.append(OSError(f"could not bind on any address of {host}"))
                    continue
                self.servers.append(server)
                if port == 0:
                    port = server.sockets[0].getsockname()[1]
            if not self.servers:
                raise errors[0]
            for address in rest:
                server = await asyncio.start_server(
                    self._sync_sockets, port=port, host=address
                )
                self.servers.append(server)
            self.local_port = port
            for server in self.servers:
                await server.start_serving()
            yield self.local_port

        finally:
            self._closing = True
            # Close every listener before waiting on any.
            servers, self.servers = self.servers, []
            for server in servers:
                server.close()
            # From Python 3.12.1 wait_closed() waits for every client connection.
            # Abort them: close() would wait to flush data to a client that may
            # never read it.
            for writer in list(self._writers):
                writer.transport.abort()
            for server in servers:
                await server.wait_closed()

    async def _select_pod(self) -> APIObject:
        """Select a Pod to forward to."""
        from ._objects import Pod

        if isinstance(self._resource, Pod):
            return self._resource

        if isinstance(self._resource, APIObjectWithPods):
            try:
                return random.choice(await self._resource.async_ready_pods())
            except IndexError:
                pass
        raise RuntimeError("No ready pods found")

    @asynccontextmanager
    async def _connect_websocket(self):
        """Connect to the Kubernetes portforward websocket."""
        connection_attempts = 0
        while True:
            if not self.pod:
                self.pod = await self._select_pod()
            try:
                assert self.pod.api
                async with self.pod.api.open_websocket(
                    version=self.pod.version,
                    url=f"{self.pod.endpoint}/{self.pod.name}/portforward",
                    namespace=self.pod.namespace,
                    params={
                        "name": self.pod.name,
                        "namespace": self.pod.namespace,
                        "ports": f"{self.remote_port}",
                        "_preload_content": "false",
                    },
                ) as websocket:
                    yield websocket
                    break
            except httpx_ws.HTTPXWSException as e:
                self.pod = None
                connection_attempts += 1
                if connection_attempts > 5:
                    if isinstance(
                        e, httpx_ws.WebSocketUpgradeError
                    ) and e.response.status_code in (401, 403):
                        error_message = f"Permission denied: {e.response.status_code}"
                        with suppress(httpx.StreamClosed, httpx.ResponseNotRead):
                            await e.response.aread()
                            error_message = e.response.text
                        raise ServerError(error_message, response=e.response) from e
                    raise ConnectionClosedError("Unable to connect to Pod") from e
                await anyio.sleep(0.1 * connection_attempts)

    async def _sync_sockets(self, reader, writer) -> None:
        """Start two tasks to copy bytes from tcp=>websocket and websocket=>tcp."""
        if self._closing:  # pragma: no cover
            # Accepted just before the listeners closed, so the stop missed it.
            writer.transport.abort()
            return
        self._writers.add(writer)
        try:
            async with self._connect_websocket() as ws:
                with suppress(ConnectionClosedError, httpx_ws.WebSocketDisconnect):
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(self._tcp_to_ws, ws, reader)
                        tg.start_soon(self._ws_to_tcp, ws, writer)
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _tcp_to_ws(self, ws, reader) -> None:
        while True:
            try:
                data = await reader.read(1024 * 1024)
            except ConnectionResetError:
                data = None
            if not data:
                raise ConnectionClosedError("TCP socket closed")
            else:
                # Send data to channel 0 of the websocket.
                # TODO Support multiple channels for multiple ports.
                try:
                    await ws.send_bytes(b"\x00" + data)
                except ConnectionResetError as e:
                    raise ConnectionClosedError("Websocket closed") from e

    async def _ws_to_tcp(self, ws, writer) -> None:
        channels = []
        while True:
            message = await ws.receive_bytes()
            # Kubernetes portforward protocol prefixes all frames with a byte to represent
            # the channel. Channel 0 is rw for data and channel 1 is ro for errors.
            if message[0] not in channels:
                # Keep track of our channels. Could be useful later for listening to multiple ports.
                channels.append(message[0])
            else:
                if message[0] % 2 == 1:  # pragma: no cover
                    # Odd channels are for errors.
                    raise ConnectionClosedError(message[1:].decode())
                writer.write(message[1:])
                await writer.drain()
