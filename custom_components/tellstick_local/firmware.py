"""TellStick Net firmware files and the TFTP upload. No Home Assistant imports.

The TellStick Net (v1) updates over TFTP: the running firmware restarts into
its bootloader when a TFTP write request arrives, and the bootloader takes
an Intel HEX file. The bootloader lives at 0x1D000-0x1FFF7 and is never
rewritten by a firmware file, so an interrupted upload leaves the device in
recovery mode (192.168.97.60) instead of bricking it - as long as the file
keeps out of that range, which check_image() makes sure of.

Telldus' firmware isn't shipped here; the user downloads it from Telldus.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
from dataclasses import dataclass

TFTP_PORT = 69

# PIC18F97J60 program flash, as Telldus' images use it: application up to
# 0x1CFFF, the TFTP bootloader above it, and the four config bytes that
# every image writes at the very end.
APP_END = 0x1D000
BOOTLOADER = range(APP_END, 0x1FFF8)
CONFIG = range(0x1FFF8, 0x1FFFC)
MAX_FILE_SIZE = 512 * 1024


@dataclass(frozen=True)
class KnownImage:
    name: str
    # Firmware without the local interface: flashing it cuts Home
    # Assistant off from the device
    has_local_interface: bool


FW17_SHA256 = "137933246e425f526765b2c75c6b9359078baa836f3002b97e8367747a470684"
FW17_NOCLOUD_SHA256 = "69f0d2ae86e93d4ad829301926d47986a39c6ce433ebd6b10680a39cc30a7a9b"

# SHA-256 of Telldus' published images (download.telldus.com, fetched
# 2026-11-09), and of fw17 patched by patch-fw17-nocloud.py.
KNOWN_IMAGES: dict[str, KnownImage] = {
    FW17_SHA256: KnownImage("TellStick Net firmware 17 (official)", True),
    "3517bb37f1f82262a493b9b535e7279c93b5b47c744e2b5c296f37f02d3fb3b8": KnownImage(
        "TellStick Net beta 18 (official, never released as stable)", True
    ),
    FW17_NOCLOUD_SHA256: KnownImage(
        "TellStick Net firmware 17, cloud client disabled (patched)", True
    ),
    "4569c4e330f2231fd22a2170d01f34b414f8ce27a27a7b1a1e65d1447679ae4a": KnownImage(
        "TellStick Net firmware 17, no reboot on cloud failure (patched)", True
    ),
    "b6fc42da7de5caf72ca3ab1966ad80d3f15e2c94fdeab68995854b67b4acdeac": KnownImage(
        "TellStick Net firmware 2 (official)", False
    ),
    "d7475adb2a333b90bc36f45fe95ab31907aa42add97546b127ac56c1946703f9": KnownImage(
        "TellStick Net firmware 3 (official)", False
    ),
    "ba103630c1048178c59c8253a9e510ab3ac565c6ecf592b78aeb78fefacd8a90": KnownImage(
        "TellStick Net firmware 4 (official)", False
    ),
    "9b97e8dce39127758b277eff5fc3d5bf9ab2958f5eb5f8c321d5208e83b96579": KnownImage(
        "TellStick Net beta 12 (official)", False
    ),
    "7dbd5e0d6c0630e2449374fbf2093911c1d2223f03f31bded7e978252dcf75af": KnownImage(
        "TellStick Net beta 16 (official)", False
    ),
}


class InvalidImage(ValueError):
    """The file must not be flashed; the message says why."""


@dataclass(frozen=True)
class CheckedImage:
    data: bytes
    sha256: str
    known: KnownImage | None
    # Number of program bytes the file writes
    size: int


def check_image(data: bytes) -> CheckedImage:
    """Validate an Intel HEX firmware file for the TellStick Net.

    Checks every record's checksum and that the file only writes the
    application area and the config bytes - never the bootloader, which
    is what makes a failed update recoverable. Raises InvalidImage.

    >>> check_image(b":04000000AABBCCDDEE\\n:00000001FF\\n").size
    4
    """
    if len(data) > MAX_FILE_SIZE:
        raise InvalidImage(f"file is larger than {MAX_FILE_SIZE // 1024} KB")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise InvalidImage("not a text (Intel HEX) file") from None

    base = 0
    size = 0
    has_reset_vector = False
    ended = False
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if ended:
            raise InvalidImage(f"line {number}: data after the end-of-file record")
        if not line.startswith(":"):
            raise InvalidImage(f"line {number}: not an Intel HEX record")
        try:
            record = bytes.fromhex(line[1:])
        except ValueError:
            raise InvalidImage(f"line {number}: not an Intel HEX record") from None
        if len(record) < 5 or len(record) != record[0] + 5:
            raise InvalidImage(f"line {number}: wrong record length")
        if sum(record) & 0xFF:
            raise InvalidImage(f"line {number}: checksum error")
        count, kind = record[0], record[3]
        address = base + ((record[1] << 8) | record[2])
        payload = record[4:-1]
        if kind == 0x00:  # data
            for offset in range(count):
                if not (address + offset < APP_END or address + offset in CONFIG):
                    raise InvalidImage(
                        f"line {number}: writes 0x{address + offset:05X}, outside "
                        "the application area (the bootloader must stay intact)"
                    )
            if address == 0:
                has_reset_vector = True
            size += count
        elif kind == 0x01:  # end of file
            ended = True
        elif kind == 0x04:  # extended linear address
            if count != 2:
                raise InvalidImage(f"line {number}: bad extended address record")
            base = struct.unpack(">H", payload)[0] << 16
        else:
            raise InvalidImage(f"line {number}: unsupported record type {kind:02X}")
    if not ended:
        raise InvalidImage("no end-of-file record (file cut short?)")
    if not has_reset_vector:
        raise InvalidImage("no reset vector at address 0 (not a TellStick Net firmware?)")

    sha256 = hashlib.sha256(data).hexdigest()
    return CheckedImage(data, sha256, KNOWN_IMAGES.get(sha256), size)


# Stock fw17 runs a Telldus Live cloud client from its main loop and resets
# the device 10-137 s after any cloud failure, so without Telldus Live it
# reboots every minute or two (seen on hardware: 12 restarts in 20 minutes)
# and drops RF events meanwhile. This replaces the main loop's call to the
# cloud client (CALL 0x16C32, words 0xEC19 0xF0B6, little-endian) with two
# NOPs. Only addresses and bytes, no Telldus code; the user supplies the
# image. Same patch as patch-fw17-nocloud.py in the firmware repository.
_NOCLOUD_PATCH = (0x3C86, bytes([0x19, 0xEC, 0xB6, 0xF0]), bytes(4))


def can_disable_cloud(image: CheckedImage) -> bool:
    return image.sha256 == FW17_SHA256


def disable_cloud(image: CheckedImage) -> CheckedImage:
    """Telldus' fw17 with its cloud client disabled.

    Only for the exact official fw17, and the result must be the known
    patched image byte for byte. Raises InvalidImage otherwise.
    """
    if not can_disable_cloud(image):
        raise InvalidImage("the cloud client can only be disabled in the official firmware 17")
    patched = check_image(patch_image(image.data, *_NOCLOUD_PATCH))
    if patched.sha256 != FW17_NOCLOUD_SHA256:
        raise InvalidImage("patching gave an unexpected result")
    return patched


def patch_image(data: bytes, address: int, expected: bytes, replacement: bytes) -> bytes:
    """Replace ``expected`` at program ``address`` in an Intel HEX file,
    rewriting only the data records involved (and their checksums).
    Raises InvalidImage if the bytes there aren't ``expected``."""
    wanted = {address + i: (expected[i], replacement[i]) for i in range(len(expected))}
    lines = data.decode("ascii").splitlines(keepends=True)
    base = 0
    out = []
    for line in lines:
        text = line.rstrip("\r\n")
        if not text.startswith(":"):
            out.append(line)
            continue
        record = bytearray(bytes.fromhex(text[1:]))
        count, kind = record[0], record[3]
        offset = (record[1] << 8) | record[2]
        if kind == 0x04:
            base = struct.unpack(">H", record[4:6])[0] << 16
        if kind == 0x00:
            hit = False
            for i in range(count):
                a = base + offset + i
                if a in wanted:
                    old, new = wanted.pop(a)
                    if record[4 + i] != old:
                        raise InvalidImage(f"unexpected byte at 0x{a:05X}")
                    record[4 + i] = new
                    hit = True
            if hit:
                record[-1] = -sum(record[:-1]) & 0xFF
                line = ":" + record.hex().upper() + line[len(text) :]
        out.append(line)
    if wanted:
        raise InvalidImage("patch address not in the file")
    return "".join(out).encode("ascii")


class TftpError(Exception):
    """The upload failed."""


_RRQ, _WRQ, _DATA, _ACK, _ERROR = 1, 2, 3, 4, 5
BLOCK = 512


class _TftpProtocol(asyncio.DatagramProtocol):
    def __init__(self, host: str) -> None:
        self.host = host
        self.queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if addr[0] == self.host:
            self.queue.put_nowait((data, addr))


async def tftp_put(
    host: str,
    data: bytes,
    filename: str = "firmware.hex",
    *,
    port: int = TFTP_PORT,
    start_timeout: float = 60.0,
    retry: float = 1.0,
    block_timeout: float = 3.0,
    block_retries: int = 10,
) -> None:
    """Upload ``data`` with a TFTP write request (octet mode, RFC 1350).

    The first write requests only make the running firmware restart into
    its bootloader, so the request is repeated every ``retry`` seconds for
    up to ``start_timeout`` seconds, as Telldus' guide does with
    ``rexmt 1`` / ``timeout 60``.
    """
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(
        lambda: _TftpProtocol(host), local_addr=("0.0.0.0", 0)
    )
    try:
        request = struct.pack(">H", _WRQ) + filename.encode() + b"\0octet\0"
        server = await _start(transport, proto, request, (host, port), start_timeout, retry)
        blocks = [data[i : i + BLOCK] for i in range(0, len(data), BLOCK)]
        if len(data) % BLOCK == 0:
            blocks.append(b"")  # a short final block marks the end
        for number, chunk in enumerate(blocks, start=1):
            packet = struct.pack(">HH", _DATA, number & 0xFFFF) + chunk
            await _send_block(
                transport, proto, packet, server, number & 0xFFFF, block_timeout, block_retries
            )
    finally:
        transport.close()


async def _start(transport, proto, request, address, start_timeout, retry):
    """Send the write request until the server acknowledges block 0;
    returns the server's transfer address (its own port, per RFC 1350)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + start_timeout
    while loop.time() < deadline:
        transport.sendto(request, address)
        try:
            async with asyncio.timeout(retry):
                while True:
                    packet, addr = await proto.queue.get()
                    if _ack_of(packet) == 0:
                        return addr
        except TimeoutError:
            continue
    raise TftpError(f"no answer from {address[0]} within {start_timeout:.0f} s")


async def _send_block(transport, proto, packet, server, number, timeout, retries):
    for _ in range(retries):
        transport.sendto(packet, server)
        try:
            async with asyncio.timeout(timeout):
                while True:
                    reply, addr = await proto.queue.get()
                    if addr != server:
                        continue
                    if _ack_of(reply) == number:
                        return
        except TimeoutError:
            continue
    raise TftpError(f"block {number} was not acknowledged")


def _ack_of(packet: bytes) -> int | None:
    """The block number an ACK acknowledges; raises on a TFTP error."""
    if len(packet) < 4:
        return None
    opcode, value = struct.unpack(">HH", packet[:4])
    if opcode == _ERROR:
        message = packet[4:].split(b"\0", 1)[0].decode(errors="replace")
        raise TftpError(f"device reported error {value}: {message}")
    return value if opcode == _ACK else None
