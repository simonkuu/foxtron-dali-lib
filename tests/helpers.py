"""Shared test helpers: a Bus connected to a FakeBus."""
import asyncio
import contextlib

from foxdali import Bus


def run(coro, timeout: float = 60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


@contextlib.asynccontextmanager
async def on_bus(fake, name: str = "b1"):
    await fake.start()
    bus = Bus("127.0.0.1", fake.port, name, backoff=(0.05, 0.1))
    bus.start()
    await bus.wait_connected(2)
    await fake.wait_client()
    try:
        yield bus
    finally:
        await bus.stop()
        await fake.stop()


def bank0(firmware: tuple[int, int] = (4, 9), last_bank: int = 3) -> bytes:
    """Bank 0 as the units store it: last location 20, last bank, firmware at 9-10."""
    b = bytearray(21)
    b[0], b[2], b[9], b[10] = 20, last_bank, *firmware
    return bytes(b)


def bank2(name: bytes, code: int, maker: bytes = b"Foxtron") -> bytes:
    return bytes([44, 0, 0xFF]) + maker.ljust(10, b"\0") + name.ljust(10, b"\0") + bytes([code]) + bytes(21)


def locked(data: bytes) -> bytes:
    """A bank from 1 up as delivered: lock byte (location 2) 0xFF."""
    b = bytearray(data)
    b[2] = 0xFF
    return bytes(b)
