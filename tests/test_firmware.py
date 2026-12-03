"""Firmware file checks and the TFTP upload, against a fake bootloader.

No Telldus firmware is used (or may be committed): the images here are
synthetic Intel HEX files.
"""

import asyncio
import doctest
import importlib.util
import struct
import sys
import types
import unittest
import urllib.request
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "tellstick_local"

if "tellstick_local" not in sys.modules:
    pkg = types.ModuleType("tellstick_local")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules["tellstick_local"] = pkg
_spec = importlib.util.spec_from_file_location(
    "tellstick_local.firmware", PKG_DIR / "firmware.py"
)
fw = importlib.util.module_from_spec(_spec)
sys.modules["tellstick_local.firmware"] = fw
_spec.loader.exec_module(fw)


def load_tests(loader, tests, ignore):
    tests.addTests(doctest.DocTestSuite(fw))
    return tests


def record(kind: int, address: int, payload: bytes) -> bytes:
    body = bytes([len(payload), address >> 8, address & 0xFF, kind]) + payload
    return b":" + (body + bytes([-sum(body) & 0xFF])).hex().upper().encode() + b"\n"


def image(*chunks: tuple[int, bytes], eof: bool = True) -> bytes:
    """An Intel HEX file writing ``(address, bytes)`` chunks, like Telldus'
    images: one extended-address record, 16-byte data records."""
    out = record(4, 0, b"\x00\x00")
    base = 0
    for address, data in chunks:
        for offset in range(0, len(data), 16):
            a = address + offset
            if a >> 16 != base:
                base = a >> 16
                out += record(4, 0, struct.pack(">H", base))
            out += record(0, a & 0xFFFF, data[offset : offset + 16])
    if eof:
        out += record(1, 0, b"")
    return out


# Reset vector, some code, and the config bytes, as every Telldus image has
GOOD = image((0x0, b"\xef\x14\xf0\x00"), (0x8, bytes(range(64))), (0x1FFF8, b"\x9e\xf7\xfd\xff"))


class CheckImageTests(unittest.TestCase):
    def test_valid_image(self):
        checked = fw.check_image(GOOD)
        self.assertEqual(checked.size, 4 + 64 + 4)
        self.assertIsNone(checked.known)
        self.assertEqual(len(checked.sha256), 64)

    def test_crlf_line_endings(self):
        self.assertEqual(fw.check_image(GOOD.replace(b"\n", b"\r\n")).size, 72)

    def test_checksum_error(self):
        lines = GOOD.splitlines(keepends=True)
        bad = lines[2][:-3] + (b"00" if lines[2][-3:-1] != b"00" else b"01") + b"\n"
        with self.assertRaisesRegex(fw.InvalidImage, "line 3: checksum error"):
            fw.check_image(b"".join([lines[0], lines[1], bad, *lines[3:]]))

    def test_bootloader_is_never_written(self):
        for address in (0x1D000, 0x1E000, 0x1FFF7):
            with self.assertRaisesRegex(fw.InvalidImage, "bootloader"):
                fw.check_image(image((0x0, b"\x00\x00"), (address, b"\x00")))

    def test_record_reaching_into_bootloader(self):
        with self.assertRaisesRegex(fw.InvalidImage, "0x1D000"):
            fw.check_image(image((0x0, b"\x00\x00"), (0x1CFF8, bytes(16))))

    def test_beyond_flash_refused(self):
        with self.assertRaises(fw.InvalidImage):
            fw.check_image(image((0x0, b"\x00\x00"), (0x1FFFC, b"\x00")))
        with self.assertRaises(fw.InvalidImage):
            fw.check_image(image((0x0, b"\x00\x00"), (0x300000, b"\x00")))  # PIC18 config space

    def test_cut_short(self):
        with self.assertRaisesRegex(fw.InvalidImage, "end-of-file"):
            fw.check_image(GOOD[: GOOD.rindex(b":")])

    def test_needs_reset_vector(self):
        with self.assertRaisesRegex(fw.InvalidImage, "reset vector"):
            fw.check_image(image((0x8, b"\x00\x00")))

    def test_other_record_types_refused(self):
        bad = record(4, 0, b"\x00\x00") + record(2, 0, b"\x10\x00") + record(1, 0, b"")
        with self.assertRaisesRegex(fw.InvalidImage, "record type 02"):
            fw.check_image(bad)

    def test_garbage(self):
        for data in (b"\xff\xfe", b"hello\n", b":zz\n", b":0400\n"):
            with self.assertRaises(fw.InvalidImage):
                fw.check_image(data)
        with self.assertRaisesRegex(fw.InvalidImage, "larger"):
            fw.check_image(b":" * (fw.MAX_FILE_SIZE + 1))

    def test_known_image_lookup(self):
        known = fw.KnownImage("test image", True)
        sha = fw.check_image(GOOD).sha256
        try:
            fw.KNOWN_IMAGES[sha] = known
            self.assertIs(fw.check_image(GOOD).known, known)
        finally:
            del fw.KNOWN_IMAGES[sha]

    def test_known_images_without_local_interface(self):
        names = [k.name for k in fw.KNOWN_IMAGES.values() if not k.has_local_interface]
        self.assertEqual(len(names), 5)  # fw 2, 3, 4, beta 12, beta 16


CALL_CLOUD = bytes([0x19, 0xEC, 0xB6, 0xF0])
# Telldus' fw17: a local copy, else fetched from Telldus at test time.
# Never committed or stored by the tests.
FW17 = Path.home() / "repos/tellstick-net/reference/telldus-firmware/tellstick_net_fw17.hex"
FW17_URL = "http://download.telldus.com/TellStick/Software/firmware/tellstick_net_fw17.hex"


def official_fw17() -> bytes | None:
    if FW17.exists():
        return FW17.read_bytes()
    try:
        with urllib.request.urlopen(FW17_URL, timeout=30) as response:
            return response.read(fw.MAX_FILE_SIZE + 1)
    except OSError:
        return None


class DisableCloudTests(unittest.TestCase):
    def test_patch_rewrites_one_record(self):
        data = image((0x0, b"\xef\x14"), (0x3C80, bytes(6) + CALL_CLOUD + bytes(6)))
        patched = fw.patch_image(data, 0x3C86, CALL_CLOUD, bytes(4))
        changed = [
            (a, b) for a, b in zip(data.splitlines(), patched.splitlines()) if a != b
        ]
        self.assertEqual(len(changed), 1)
        self.assertEqual(fw.check_image(patched).size, fw.check_image(data).size)
        self.assertNotIn(CALL_CLOUD.hex().upper().encode(), patched)

    def test_patch_across_records(self):
        data = image((0x0, b"\xef\x14"), (0x3C78, bytes(14) + CALL_CLOUD + bytes(14)))
        patched = fw.patch_image(data, 0x3C86, CALL_CLOUD, bytes(4))
        fw.check_image(patched)  # checksums still right
        self.assertEqual(sum(a != b for a, b in zip(data.splitlines(), patched.splitlines())), 2)

    def test_patch_refuses_unexpected_bytes(self):
        data = image((0x0, b"\xef\x14"), (0x3C80, bytes(16)))
        with self.assertRaisesRegex(fw.InvalidImage, "0x03C86"):
            fw.patch_image(data, 0x3C86, CALL_CLOUD, bytes(4))
        with self.assertRaisesRegex(fw.InvalidImage, "not in the file"):
            fw.patch_image(GOOD, 0x3C86, CALL_CLOUD, bytes(4))

    def test_only_official_fw17(self):
        checked = fw.check_image(GOOD)
        self.assertFalse(fw.can_disable_cloud(checked))
        with self.assertRaises(fw.InvalidImage):
            fw.disable_cloud(checked)

    def test_real_fw17_gives_known_patched_image(self):
        data = official_fw17()
        if data is None:
            self.skipTest("Telldus' fw17 not available (offline?)")
        stock = fw.check_image(data)
        self.assertEqual(stock.sha256, fw.FW17_SHA256)
        self.assertTrue(fw.can_disable_cloud(stock))
        patched = fw.disable_cloud(stock)
        self.assertEqual(patched.sha256, fw.FW17_NOCLOUD_SHA256)
        self.assertTrue(patched.known.has_local_interface)


class FakeBootloader:
    """A TFTP server on 127.0.0.1 that, like the TellStick, ignores the first
    write requests (the running firmware restarting into its bootloader)
    and answers from a new port, as RFC 1350 servers do."""

    def __init__(self, ignore_first=2, drop_ack_of=None, error=None):
        self.ignore_first = ignore_first
        self.drop_ack_of = drop_ack_of  # block whose first ACK gets lost
        self.error = error
        self.requests = []
        self.received = b""
        self.done = False
        self.started = False
        self.session = None

    async def start(self):
        loop = asyncio.get_running_loop()
        dev = self

        class Listen(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                dev.requests.append(data)
                if len(dev.requests) <= dev.ignore_first:
                    return
                asyncio.ensure_future(dev._session(addr))

        self.listen, _ = await loop.create_datagram_endpoint(
            Listen, local_addr=("127.0.0.1", 0)
        )
        self.port = self.listen.get_extra_info("sockname")[1]

    async def _session(self, client):
        if self.started:
            return  # duplicate request; one transfer at a time
        self.started = True
        loop = asyncio.get_running_loop()
        dev = self
        dropped = set()

        class Transfer(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                opcode, block = struct.unpack(">HH", data[:4])
                if opcode != 3:
                    return
                if block == len(dev.received) // 512 + 1:
                    dev.received += data[4:]
                    if len(data) - 4 < 512:
                        dev.done = True
                if block == dev.drop_ack_of and block not in dropped:
                    dropped.add(block)
                    return
                dev.session.sendto(struct.pack(">HH", 4, block), addr)

        self.session, _ = await loop.create_datagram_endpoint(
            Transfer, local_addr=("127.0.0.1", 0)
        )
        if self.error:
            self.session.sendto(struct.pack(">HH", 5, 2) + self.error + b"\0", client)
            return
        self.session.sendto(struct.pack(">HH", 4, 0), client)

    def stop(self):
        self.listen.close()
        if self.session is not None:
            self.session.close()


class TftpTests(unittest.IsolatedAsyncioTestCase):
    async def put(self, server, data, **kwargs):
        await server.start()
        try:
            await fw.tftp_put(
                "127.0.0.1", data, port=server.port, retry=0.05, block_timeout=0.1, **kwargs
            )
        finally:
            server.stop()

    async def test_upload_after_restart(self):
        server = FakeBootloader(ignore_first=3)
        data = GOOD * 30  # several blocks
        await self.put(server, data)
        self.assertTrue(server.done)
        self.assertEqual(server.received, data)
        self.assertGreaterEqual(len(server.requests), 4)
        self.assertTrue(server.requests[0].startswith(b"\x00\x02firmware.hex\x00octet\x00"))

    async def test_exact_multiple_of_block_size(self):
        server = FakeBootloader(ignore_first=0)
        await self.put(server, b"x" * 1024)
        self.assertTrue(server.done)
        self.assertEqual(server.received, b"x" * 1024)

    async def test_lost_ack_is_retransmitted(self):
        server = FakeBootloader(ignore_first=0, drop_ack_of=2)
        data = bytes(range(256)) * 8
        await self.put(server, data)
        self.assertEqual(server.received, data)

    async def test_no_answer(self):
        server = FakeBootloader(ignore_first=1000)
        with self.assertRaisesRegex(fw.TftpError, "no answer"):
            await self.put(server, GOOD, start_timeout=0.3)

    async def test_device_error(self):
        server = FakeBootloader(ignore_first=0, error=b"disk full")
        with self.assertRaisesRegex(fw.TftpError, "disk full"):
            await self.put(server, GOOD, start_timeout=1.0)


if __name__ == "__main__":
    unittest.main()
