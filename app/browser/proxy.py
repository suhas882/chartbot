"""
Every request of the agent's browser goes through this small local proxy, which only connects to public addresses.

Agent Mode is reachable by any visitor, so without this a task or a web page could point the browser at private
services next to the server. Checking the address at the moment of connecting also covers redirects and names that
change their address, which checks on the URL alone would miss.
"""

import asyncio
import ipaddress
import socket
import threading
from typing import Optional, Tuple
from urllib.parse import urlsplit

ALLOWED_PORTS = {80, 443}
HEADER_LIMIT = 64 * 1024
CONNECT_SECONDS = 10
# Ranges that wrap an IPv4 address, which could be a private one.
WRAPPED = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")]


class BlockedAddress(Exception):
    pass


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in WRAPPED):
            return False
    return ip.is_global and not ip.is_multicast


class SafeProxy:
    def __init__(self, own_site: Optional[Tuple[str, int]] = None):
        self._own_site = own_site  # this app's own address, the only local one allowed
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="agent-proxy", daemon=True)
        self._server = None
        self.port = 0
        # Browsers drop connections all the time, which Windows reports as errors.
        self._loop.set_exception_handler(
            lambda loop, info: None if isinstance(info.get("exception"), OSError) else loop.default_exception_handler(info))

    def start(self) -> None:
        self._thread.start()
        self._server = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(self._handle, "127.0.0.1", 0, limit=HEADER_LIMIT), self._loop).result(10)
        self.port = self._server.sockets[0].getsockname()[1]

    def stop(self) -> None:
        async def shut_down():
            self._server.close()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server:
            asyncio.run_coroutine_threadsafe(shut_down(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()

    async def _connect(self, host: str, port: int):
        if (host, port) == self._own_site:
            return await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_SECONDS)
        if port not in ALLOWED_PORTS:
            raise BlockedAddress(f"port {port}")
        found = await self._loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0] for item in found))
        if not addresses or not all(is_public(a) for a in addresses):
            raise BlockedAddress(host)
        error: Exception = OSError("no address")
        for address in addresses[:3]:  # connect to the address that was checked, not to the name again
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_SECONDS)
            except (OSError, asyncio.TimeoutError) as e:
                error = e
        raise error

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            request, _, headers = head.partition(b"\r\n")
            method, target, version = request.decode("latin-1").split(" ", 2)
            tunnel = method == "CONNECT"
            parts = urlsplit(f"//{target}" if tunnel else target)
            if not parts.hostname:
                raise BlockedAddress("no host")
            upstream_reader, upstream = await self._connect(parts.hostname, parts.port or (443 if tunnel else 80))
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                # One request per connection, so a second one cannot reach a host that was not checked.
                kept = [h for h in headers.split(b"\r\n") if h and not h.lower().startswith((b"connection:", b"proxy-"))]
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                upstream.write(f"{method} {path} {version}\r\n".encode("latin-1") + b"\r\n".join([*kept, b"Connection: close"]) + b"\r\n\r\n")
            await asyncio.gather(self._pipe(reader, upstream), self._pipe(upstream_reader, writer))
        except BlockedAddress:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
                         b"Blocked: the agent may only open public websites.")
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        finally:
            for stream in (upstream, writer):
                if stream:
                    stream.close()

    @staticmethod
    async def _pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        try:
            while data := await source.read(65536):
                target.write(data)
                await target.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            target.close()
