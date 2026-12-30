"""Foxtron DALI232 / DALI2net wire format.

A frame is SOH (0x01), the payload as hex ASCII, a checksum byte as hex ASCII (one's complement
of the byte sum), then ETB (0x17). A signed frame has STX (0x02) and the sender's sign as two hex
characters in front of the SOH; a gateway (daliproxy) adds the sign, and replies to a signed
command come back signed so the gateway can route them.

Payload layouts used here (byte 0 is the message type; Foxtron's "Komunikační protokol" v1.10,
docs/protocol.md):

    1   send            01 prio bits data...            unsigned command
    11  send            0B prio bits data... param      param 0x02 = part of a locked sequence
    10  end sequence    0A
    3   echo + answer   03 bits data... 08 answer       frame seen on the bus, with its answer
    4   echo            04 bits data...                 frame seen on the bus, no answer
    13  echo + answer   0D bits data... 08 answer       reply to our type-11 command
    14  echo            0E bits data...                 reply to our type-11 command
    5   special         05 code                         bus power change or converter error (SPECIAL_*)
    6   config query    06 item                         ask for a converter item (ITEM_*)
    7   config value    07 item hi lo                   the converter's answer, 16 bits
"""
from __future__ import annotations

from dataclasses import dataclass

SOH, STX, ETB = 0x01, 0x02, 0x17

SEND = 1
ECHO_ANSWER = 3
ECHO = 4
SPECIAL = 5
CONFIG_QUERY = 6
CONFIG_VALUE = 7
END_SEQUENCE = 10
SEND_SIGNED = 11
REPLY_ANSWER = 13
REPLY = 14
BUFFER_QUERY = CONFIG_QUERY  # with ITEM_BUFFER: frames waiting in the converter's buffer
BUFFER_COUNT = CONFIG_VALUE

# Converter items for CONFIG_QUERY; every value is 16 bits.
ITEM_SERIAL = 1
ITEM_FIRMWARE = 2  # high.low, 258 = "1.2"
ITEM_BUS_POWER = 3  # POWER_* below
ITEM_BUFFER = 4  # 0-16
ITEM_HARDWARE = 5  # high.low
NOT_AVAILABLE = 0xFFFF  # a DALIusb answers items 1 and 5 with this: it has neither

# Bus power (ITEM_BUS_POWER, and SPECIAL codes 0-3); SPECIAL codes 4-6 are converter errors.
POWER_OK = 0
POWER_LOST = 1  # no bus power supply, or the bus is shorted
POWER_MAINS = 2  # mains voltage on the bus
POWER_BAD_SUPPLY = 3  # a faulty supply, or a plain voltage source that cannot power DALI
SPECIAL_BUFFER_FULL = 4
SPECIAL_CHECKSUM = 5
SPECIAL_INVALID = 6
SPECIAL_NAMES = {POWER_OK: "bus power ok", POWER_LOST: "bus power lost or bus shorted",
                 POWER_MAINS: "mains voltage on the bus", POWER_BAD_SUPPLY: "unsuitable bus power supply",
                 SPECIAL_BUFFER_FULL: "converter buffer full", SPECIAL_CHECKSUM: "checksum error",
                 SPECIAL_INVALID: "invalid command"}

PRIORITY_AUTO = 0
PARAM_SEQUENCE = 0x02


def checksum(payload: bytes) -> int:
    return ~sum(payload) & 0xFF


def encode(payload: bytes, sign: int | None = None) -> bytes:
    """Wrap a payload in SOH/checksum/ETB, optionally signed."""
    body = (bytes(payload) + bytes([checksum(payload)])).hex().upper().encode("ascii")
    framed = bytes([SOH]) + body + bytes([ETB])
    if sign is not None:
        framed = bytes([STX]) + f"{sign:02X}".encode("ascii") + framed
    return framed


@dataclass(frozen=True)
class WireFrame:
    payload: bytes
    checksum_ok: bool
    sign: int | None = None
    raw: bytes = b""  # the frame as received, STX/SOH to ETB, for forwarding unchanged

    @property
    def type(self) -> int | None:
        return self.payload[0] if self.payload else None


class StreamDecoder:
    """Turns a byte stream into WireFrames, resynchronising on junk.

    Anything before a frame start is discarded. A frame whose body is not valid hex is
    dropped; a frame with a bad checksum is returned with checksum_ok=False.
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[WireFrame]:
        self._buf += data
        frames = []
        while True:
            start = self._find_start()
            if start == -1:
                self._buf.clear()
                return frames
            del self._buf[:start]
            end = self._buf.find(ETB)
            if end == -1:
                return frames
            raw = bytes(self._buf[:end])
            del self._buf[:end + 1]
            frame = self._parse(raw, bytes([*raw, ETB]))
            if frame is not None:
                frames.append(frame)

    def _find_start(self) -> int:
        positions = [p for p in (self._buf.find(SOH), self._buf.find(STX)) if p != -1]
        return min(positions) if positions else -1

    @staticmethod
    def _parse(raw: bytes, whole: bytes) -> WireFrame | None:
        sign = None
        if raw[0] == STX:
            try:
                sign = int(raw[1:3], 16)
            except ValueError:
                return None
            raw = raw[3:]
        if not raw or raw[0] != SOH:
            return None
        try:
            data = bytes.fromhex(raw[1:].decode("ascii"))
        except ValueError:
            return None
        if not data:
            return None
        payload, chk = data[:-1], data[-1]
        return WireFrame(payload, checksum(payload) == chk, sign, whole)


def send_payload(bits: int, data: int, *, sequence: bool = False) -> bytes:
    """Type-11 command payload for a forward frame of `bits` bits."""
    return (bytes([SEND_SIGNED, PRIORITY_AUTO, bits]) + data.to_bytes(bits // 8, "big")
            + bytes([PARAM_SEQUENCE if sequence else 0]))


END_SEQUENCE_PAYLOAD = bytes([END_SEQUENCE])
BUFFER_QUERY_PAYLOAD = bytes([CONFIG_QUERY, ITEM_BUFFER])


def config_query(item: int) -> bytes:
    return bytes([CONFIG_QUERY, item])


def config_value(payload: bytes) -> tuple[int, int] | None:
    """A type-7 payload -> (item, 16-bit value), or None for anything else."""
    if len(payload) >= 4 and payload[0] == CONFIG_VALUE:
        return payload[1], payload[2] << 8 | payload[3]
    return None


def version(value: int) -> str:
    """16-bit high.low version -> "1.2"."""
    return f"{value >> 8}.{value & 0xFF}"


@dataclass(frozen=True)
class Echo:
    """A forward frame reported by the converter, with its backward answer if any."""
    bits: int
    data: int
    answer: int | None
    ours: bool  # reply to our own type-11 command (13/14), not bus traffic (3/4)

    @classmethod
    def from_payload(cls, payload: bytes) -> Echo | None:
        if len(payload) < 2 or payload[0] not in (ECHO_ANSWER, ECHO, REPLY_ANSWER, REPLY):
            return None
        bits = payload[1]
        n = bits // 8
        if n == 0 or len(payload) < 2 + n:
            return None
        data = int.from_bytes(payload[2:2 + n], "big")
        rest = payload[2 + n:]
        answer = rest[1] if payload[0] in (ECHO_ANSWER, REPLY_ANSWER) and len(rest) >= 2 else None
        return cls(bits, data, answer, payload[0] in (REPLY_ANSWER, REPLY))

    def to_payload(self) -> bytes:
        """Inverse of from_payload (used by the fake converter)."""
        if self.ours:
            t = REPLY_ANSWER if self.answer is not None else REPLY
        else:
            t = ECHO_ANSWER if self.answer is not None else ECHO
        out = bytes([t, self.bits]) + self.data.to_bytes(self.bits // 8, "big")
        if self.answer is not None:
            out += bytes([8, self.answer])
        return out
