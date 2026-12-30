"""Gateway: one converter connection per bus, shared by any number of TCP clients.

Successor to Foxtron's daliproxy (`daliproxy/prox.py`), with the same wire behaviour so FOXsoft,
DALIconfig, DaliMac and the foxdali integration work through it unchanged:

- Clients' send frames (types 1, 11, 12) and end-of-sequence (10) are queued per client; other
  frames go straight to the converter. Type-11 frames are signed with the client's sign.
- Signed replies (13/14) go to the client with that sign with the sign stripped; every other
  client gets them relabelled 13 -> 3, 14 -> 4. Unsigned frames go to all clients.
- A client's `06 04` is answered with its own queue length (at most 16); a client whose queue
  reaches 14 gets that count unasked.
- Pacing: frames are sent while the converter's buffer count is below 15, polling `06 04` at the
  8th and 15th frame and at least every second.
- A type-11 frame with param bit 0x02 locks the bus to its client until that client's next
  frame without the bit, the client disconnects, or 5 s pass without a frame from it.

Changes from daliproxy (design decision D3/D13): the next frame is picked by priority, then age (daliproxy
compared age first, so priority never applied); a new client gets the lowest unused sign
(daliproxy used the last client's sign + 1); clients are refused and dropped while the converter
link is down, so they see the outage; no Foxtron-site retransmit table; timestamped logging.

`allowed` (addresses or networks) limits who may connect; the converter protocol has no
authentication, so anyone who reaches the port can drive the bus. Empty allows everyone.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import itertools
import logging
import time
from dataclasses import dataclass, field

from . import wire

_LOGGER = logging.getLogger(__name__)

QUEUED_TYPES = (wire.SEND, wire.SEND_SIGNED, 12)
BUFFER_LIMIT = 15
SEQUENCE_TIMEOUT = 5.0
UPSTREAM_IDLE_TIMEOUT = 20.0
PRIORITY_AUTO_AS = 6  # daliproxy: priority 0 ("automatic") ranks lowest


@dataclass(order=True)
class _Queued:
    priority: int
    t: float
    n: int  # tie-break: arrival order
    data: bytes = field(compare=False)
    sequence: bool = field(compare=False)


class _Client:
    def __init__(self, gateway: BusGateway, writer: asyncio.StreamWriter, sign: int) -> None:
        self.gateway = gateway
        self.writer = writer
        self.sign = sign
        self.queue: list[_Queued] = []
        self.closed = False
        peer = writer.get_extra_info("peername")
        self.name = f"{peer[0]}:{peer[1]}" if peer else "?"

    def write(self, data: bytes) -> None:
        if not self.closed:
            self.writer.write(data)

    def close(self) -> None:
        self.closed = True
        self.writer.close()

    def buffer_count(self) -> bytes:
        return wire.encode(bytes([wire.BUFFER_COUNT, 4, 0, min(len(self.queue), 16)]))


class BusGateway:
    def __init__(self, name: str, upstream_host: str, upstream_port: int, listen_port: int, *,
                 listen_host: str = "0.0.0.0", backoff: tuple[float, float] = (1.0, 10.0),
                 allowed: list[str] | None = None) -> None:
        self.name = name
        self.allowed = [ipaddress.ip_network(a, strict=False) for a in allowed or []]
        self.upstream = (upstream_host, upstream_port)
        self.listen = (listen_host, listen_port)
        self.backoff = backoff
        self.clients: list[_Client] = []
        self._up: asyncio.StreamWriter | None = None
        self._buflen = 0
        self._last_count = 0.0
        self._seq_owner: _Client | None = None
        self._seq_time = 0.0
        self._seq_timer: asyncio.TimerHandle | None = None
        self._order = itertools.count()
        self._server: asyncio.Server | None = None
        self._tasks: list[asyncio.Task] = []
        self.port = listen_port
        self.upstream_connected = asyncio.Event()

    # --- lifecycle ---------------------------------------------------------------------------

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, *self.listen)
        self.port = self._server.sockets[0].getsockname()[1]
        self._tasks.append(asyncio.create_task(self._upstream_loop()))
        _LOGGER.info("%s: listening on %s:%s, converter %s:%s", self.name, *self.listen, *self.upstream)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        for c in list(self.clients):
            c.close()
        if self._up:
            self._up.close()

    # --- upstream ----------------------------------------------------------------------------

    async def _upstream_loop(self) -> None:
        delay = self.backoff[0]
        while True:
            try:
                reader, writer = await asyncio.open_connection(*self.upstream)
            except OSError as e:
                _LOGGER.debug("%s: converter connect failed: %s", self.name, e)
            else:
                delay = self.backoff[0]
                await self._serve_upstream(reader, writer)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.backoff[1])

    async def _serve_upstream(self, reader, writer) -> None:
        self._up, self._buflen, self._last_count = writer, 0, 0.0
        self.upstream_connected.set()
        _LOGGER.info("%s: converter connected", self.name)
        ping = asyncio.create_task(self._ping())
        decoder = wire.StreamDecoder()
        try:
            while True:
                data = await asyncio.wait_for(reader.read(4096), UPSTREAM_IDLE_TIMEOUT)
                if not data:
                    break
                for frame in decoder.feed(data):
                    self._from_converter(frame)
        except (OSError, asyncio.TimeoutError) as e:
            _LOGGER.warning("%s: converter link: %r", self.name, e)
        finally:
            ping.cancel()
            self._up = None
            self.upstream_connected.clear()
            writer.close()
            _LOGGER.warning("%s: converter disconnected; dropping %d clients", self.name, len(self.clients))
            for c in list(self.clients):
                c.close()
            self._seq_owner = None

    async def _ping(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if time.monotonic() - self._last_count > 0.5:
                self._write_up(wire.encode(wire.BUFFER_QUERY_PAYLOAD))

    def _write_up(self, data: bytes) -> None:
        if self._up:
            self._up.write(data)

    def _from_converter(self, frame: wire.WireFrame) -> None:
        p = frame.payload
        if not p:  # only a checksum: p[0] below would raise and end the upstream loop for good
            return
        if p[:2] == bytes([wire.BUFFER_COUNT, 4]) and len(p) >= 4:
            self._last_count = time.monotonic()
            self._buflen = p[3]
            if self._buflen >= BUFFER_LIMIT:
                self._write_up(wire.encode(wire.BUFFER_QUERY_PAYLOAD))
            self._pump()
            return
        if frame.sign is None:
            for c in self.clients:
                c.write(frame.raw)
            return
        relabelled = bytes([{wire.REPLY_ANSWER: wire.ECHO_ANSWER, wire.REPLY: wire.ECHO}.get(p[0], p[0])]) + p[1:]
        to_others = wire.encode(relabelled)
        own = frame.raw[3:]  # sign stripped, type kept (13/14), as daliproxy does
        for c in self.clients:
            c.write(own if c.sign == frame.sign else to_others)

    # --- clients -----------------------------------------------------------------------------

    def _free_sign(self) -> int:
        used = {c.sign for c in self.clients}
        return next(s for s in range(255) if s not in used)

    def _allows(self, host: str) -> bool:
        return not self.allowed or any(ipaddress.ip_address(host) in n for n in self.allowed)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host = writer.get_extra_info("peername")[0]
        if not self._allows(host):
            _LOGGER.warning("%s: refusing client %s, not in allowed_clients", self.name, host)
            writer.close()
            return
        if self._up is None:
            _LOGGER.info("%s: refusing client, converter not connected", self.name)
            writer.close()
            return
        client = _Client(self, writer, self._free_sign())
        self.clients.append(client)
        _LOGGER.info("%s: client %s connected, sign %d", self.name, client.name, client.sign)
        decoder = wire.StreamDecoder()
        try:
            while data := await reader.read(4096):
                for frame in decoder.feed(data):
                    if frame.sign is None:
                        self._from_client(client, frame)
                if len(client.queue) >= 14:
                    client.write(client.buffer_count())
        except OSError:
            pass
        finally:
            client.closed = True
            self.clients.remove(client)
            writer.close()
            if self._seq_owner is client:
                self._seq_owner = None
            _LOGGER.info("%s: client %s disconnected", self.name, client.name)
            self._pump()

    def _from_client(self, client: _Client, frame: wire.WireFrame) -> None:
        p = frame.payload
        t = p[0] if p else None
        if t in QUEUED_TYPES:
            prio = p[1] if len(p) > 1 and p[1] else PRIORITY_AUTO_AS
            sequence = t == wire.SEND_SIGNED and bool(p[-1] & wire.PARAM_SEQUENCE)
            data = frame.raw
            if t == wire.SEND_SIGNED:
                data = bytes([wire.STX]) + f"{client.sign:02X}".encode() + frame.raw
            client.queue.append(_Queued(prio, time.monotonic(), next(self._order), data, sequence))
            self._pump()
        elif t == wire.END_SEQUENCE:
            client.queue.append(_Queued(0, time.monotonic(), next(self._order), frame.raw, False))
            self._pump()
        elif p[:2] == wire.BUFFER_QUERY_PAYLOAD:
            client.write(client.buffer_count())
        else:
            self._write_up(frame.raw)

    # --- scheduling --------------------------------------------------------------------------

    def _next(self) -> _Queued | None:
        owner = self._seq_owner
        if owner is not None:
            if owner.closed:
                self._seq_owner = None
            elif owner.queue:
                msg = owner.queue.pop(0)
                if msg.sequence:
                    self._seq_time = time.monotonic()
                else:
                    self._seq_owner = None
                return msg
            elif time.monotonic() - self._seq_time > SEQUENCE_TIMEOUT:
                _LOGGER.warning("%s: sequence from %s timed out", self.name, owner.name)
                self._seq_owner = None
            else:
                if self._seq_timer is None:
                    self._seq_timer = asyncio.get_running_loop().call_later(SEQUENCE_TIMEOUT, self._seq_expired)
                return None
        heads = [(c.queue[0], c) for c in self.clients if c.queue]
        if not heads:
            return None
        starts = [(m, c) for m, c in heads if m.sequence]
        msg, client = min(starts or heads, key=lambda mc: mc[0])
        client.queue.pop(0)
        if msg.sequence:
            self._seq_owner, self._seq_time = client, time.monotonic()
        return msg

    def _seq_expired(self) -> None:
        self._seq_timer = None
        self._pump()

    def _pump(self) -> None:
        if self._up is None:
            return
        while self._buflen < BUFFER_LIMIT:
            msg = self._next()
            if msg is None:
                return
            self._write_up(msg.data)
            self._buflen += 1
            if self._buflen in (8, BUFFER_LIMIT):
                self._write_up(wire.encode(wire.BUFFER_QUERY_PAYLOAD))


class Gateway:
    """All buses: {name: (converter host, converter port, listen port)}."""

    def __init__(self, buses: dict[str, tuple[str, int, int]], listen_host: str = "0.0.0.0",
                 allowed: list[str] | None = None) -> None:
        self.buses = {n: BusGateway(n, h, p, lp, listen_host=listen_host, allowed=allowed)
                      for n, (h, p, lp) in buses.items()}

    async def start(self) -> None:
        for b in self.buses.values():
            await b.start()

    async def stop(self) -> None:
        for b in self.buses.values():
            await b.stop()
