"""UDP link to a TellStick Net running local-access firmware.

Deliberately free of Home Assistant imports so it can be exercised against a
fake device in plain asyncio.

Protocol summary (see firmware/ in this repository):
- Discovery: send b"D" to UDP 30303, the device answers from port 30303 with
  "TellStickNet:<MAC>:<code>:<firmware version>".
- Commands: LiveMessage-encoded packets to UDP 42314, e.g. "reglistener",
  "send". The firmware keeps exactly one listener (the last sender of
  "reglistener") and forwards every received RF packet to it as "RawData".

The TellStick ZNet Lite v2 and TellStick Net v2 run Telldus' Python
tellstick-server instead, whose productiontest plugin serves the same two
ports (github.com/telldus/tellstick-server, productiontest/Server.py):
- The discovery reply has a fifth field, "<product>:<MAC>:<code>:<firmware>:
  <uuid>", and the product is spelled "TellstickZnetLiteV2"/"TellstickNetV2".
- "send" only takes the native protocol/model/house/unit/method keys, no raw
  pulse string ("S"), and drops any dim level: dimmers get off, full (an
  "on" with model "selflearning-dimmer") or their own last level.
- After "reglistener" it also sends a "zwaveinfo" message.
Untested on real hardware.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .rf_filter import DROP, REPEAT, CommandFilter
from .tellsticknet import const as tn_const
from .tellsticknet.protocol import (
    _decode as _decode_args,
    _decode_command,
    decode_packet,
    encode,
    encode_packet,
)

_LOGGER = logging.getLogger(__name__)

DISCOVERY_PORT = 30303
COMMAND_PORT = 42314

# Discovery queries double as a liveness check.
PING_INTERVAL = 30.0
# The firmware forgets its listener on reboot. A reboot is over in ~12 s, far
# too quick for the offline detection below to notice, so re-register with
# every ping: one tiny packet bounds lost RF events to PING_INTERVAL.
REGISTER_INTERVAL = PING_INTERVAL
# Considered offline after this long without any reply or RF packet.
OFFLINE_AFTER = 95.0
# While offline, broadcast for our MAC this often in case DHCP moved it.
REDISCOVER_INTERVAL = 120.0


@dataclass(frozen=True)
class DiscoveredDevice:
    """A TellStick Net found on the LAN."""

    host: str
    product: str
    mac: str
    firmware: str


def _firmware_neutral(args: dict[str, Any]) -> dict[str, Any]:
    """A RawData packet as the TellStick Net firmware sends it.

    tellstick-server (ZNet Lite v2, Net v2) sends Oregon's model as hex
    text ("1A2D") where the firmware sends a number (0x1A2D), and adds its
    own decoding ("values", "battery", "id"), which we don't use.
    """
    if args.get("protocol") == "oregon" and isinstance(args.get("model"), str):
        try:
            model = int(args["model"], 16)
        except ValueError:
            return args
        return {
            k: v for k, v in args.items() if k not in ("values", "battery", "id")
        } | {"model": model}
    return args


def unsupported_kind(data: bytes) -> str | None:
    """Name the protocol/model of a RawData packet no decoder handles.

    Used to tell the user, once per kind, which 433 MHz devices are in range
    but not supported yet (e.g. "oregon 0x5D60", "hasta selflearningv2").
    """
    try:
        command, args = _decode_command(data)
    except Exception:  # noqa: BLE001 - not even a LiveMessage
        return None
    if command != "RawData" or not isinstance(args.get("protocol"), str):
        return None
    model = args.get("model")
    if isinstance(model, int):
        # Oregon reports its sensor ID as a number, e.g. 0x1A2D = 6701.
        model = f"0x{model:04X}"
    return f"{args['protocol']} {model}" if model else args["protocol"]


# Discovery product names (case-insensitive prefixes) that speak this protocol
_PRODUCT_PREFIXES = ("tellsticknet", "tellstickznet")
# Original TellStick Net: its own C firmware, with numbered releases
NET_V1 = "TellStickNet"
_PRODUCT_NAMES = {
    NET_V1.lower(): "TellStick Net",
    "tellsticknetv2": "TellStick Net v2",
    "tellstickznetlitev2": "TellStick ZNet Lite v2",
}


def product_name(product: str | None) -> str:
    """Human name of a discovery product string."""
    if not product:
        return _PRODUCT_NAMES[NET_V1.lower()]
    return _PRODUCT_NAMES.get(product.lower(), product)


def runs_tellstick_server(product: str | None) -> bool:
    """True for the newer devices running Telldus' tellstick-server."""
    return bool(product) and product != NET_V1


def parse_discovery_reply(data: bytes, host: str) -> DiscoveredDevice | None:
    """Parse a discovery reply. The third field (activation code/secret) is
    deliberately dropped so it never ends up in logs or config entries."""
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    parts = text.split(":")
    if len(parts) < 4 or not parts[0].lower().startswith(_PRODUCT_PREFIXES):
        return None
    mac = parts[1].lower()
    if len(mac) != 12 or any(c not in "0123456789abcdef" for c in mac):
        return None
    # tellstick-server appends a uuid after the firmware
    return DiscoveredDevice(host=host, product=parts[0], mac=mac, firmware=parts[3])


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, DiscoveredDevice] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        device = parse_discovery_reply(data, addr[0])
        if device is not None:
            self.found[device.mac] = device


async def async_discover(
    timeout: float = 3.0, target: str = "255.255.255.255"
) -> list[DiscoveredDevice]:
    """Broadcast a discovery query (or unicast it to `target`).

    Raises OSError (socket.gaierror) if `target` is a name that won't resolve.
    """
    loop = asyncio.get_running_loop()
    # Resolve a hostname here: sendto would do it blocking, inside the loop
    infos = await loop.getaddrinfo(
        target, DISCOVERY_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM
    )
    address = infos[0][4]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    sock.bind(("", 0))
    transport, proto = await loop.create_datagram_endpoint(
        _DiscoveryProtocol, sock=sock
    )
    try:
        # Repeat a few times; UDP broadcast is lossy on some Wi-Fi setups.
        for _ in range(3):
            transport.sendto(b"D", address)
            await asyncio.sleep(timeout / 3)
    finally:
        transport.close()
    return sorted(proto.found.values(), key=lambda d: d.host)


class _HubProtocol(asyncio.DatagramProtocol):
    def __init__(self, hub: TellStickHub) -> None:
        self._hub = hub

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._hub._datagram_received(data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UDP error from TellStick Net: %s", exc)


class TellStickHub:
    """Talks to one TellStick Net over UDP."""

    def __init__(
        self,
        host: str,
        on_packet: Callable[[dict[str, Any]], None],
        on_availability: Callable[[bool], None] | None = None,
        *,
        register_interval: float = REGISTER_INTERVAL,
        ping_interval: float = PING_INTERVAL,
        offline_after: float = OFFLINE_AFTER,
        mac: str | None = None,
        on_host_changed: Callable[[str], None] | None = None,
        rediscover_interval: float = REDISCOVER_INTERVAL,
        rediscover_target: str = "255.255.255.255",
        on_firmware: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        # With a MAC, the hub looks for the device elsewhere on the LAN when
        # it goes quiet (new DHCP lease) and follows it.
        self._mac = mac.lower() if mac else None
        self._on_host_changed = on_host_changed
        self._rediscover_interval = rediscover_interval
        self._rediscover_target = rediscover_target
        self._on_firmware = on_firmware
        self.firmware: str | None = None
        # Discovery product string, from the first ping reply
        self.product: str | None = None
        self._on_packet = on_packet
        self._on_availability = on_availability
        self._register_interval = register_interval
        self._ping_interval = ping_interval
        self._offline_after = offline_after
        self._transport: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task | None = None
        self._last_seen: float | None = None
        self._available = False
        # Protocol/model kinds already reported as unsupported.
        self._unsupported: set[str] = set()
        self._filter = CommandFilter()

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unsupported_kinds(self) -> list[str]:
        """Protocol/model kinds heard that no decoder handles, since start."""
        return sorted(self._unsupported)

    @property
    def seconds_since_seen(self) -> float | None:
        if self._last_seen is None:
            return None
        return time.monotonic() - self._last_seen

    async def async_start(self) -> None:
        loop = asyncio.get_running_loop()
        # Ephemeral local port: the firmware sends RF events back to whatever
        # port "reglistener" came from.
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _HubProtocol(self), local_addr=("0.0.0.0", 0)
        )
        self._register()
        self._ping()
        self._task = loop.create_task(self._maintain())

    async def async_stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def turn_on(self, house: int, unit: int) -> None:
        self._send_arctech(house, unit, tn_const.TURNON)

    def turn_off(self, house: int, unit: int) -> None:
        self._send_arctech(house, unit, tn_const.TURNOFF)

    def dim(self, house: int, unit: int, level: int) -> None:
        """Set a self-learning dimmer to an absolute level, 0-255.

        The radio format has 16 steps (level // 16); 0 turns it off. The
        firmware has no native dim command, so this goes out as a raw pulse
        string (the "S" key of "send").

        tellstick-server devices can't send a raw string, and their "send"
        drops the level. They get off for 0; full brightness for 255, via
        tellstick-server's own rule that "on" to a selflearning-dimmer goes
        out as a dim to 255; and a plain on (the dimmer's own last level)
        for anything in between.
        """
        if runs_tellstick_server(self.product):
            if level <= 0:
                self._send_arctech(house, unit, tn_const.TURNOFF)
            elif level >= 255:
                self._send_arctech(house, unit, tn_const.TURNON, model="selflearning-dimmer")
            else:
                self._send_arctech(house, unit, tn_const.TURNON)
            return
        args = encode(
            protocol="arctech",
            model="selflearning-dimmer",
            house=house,
            unit=unit,
            method=tn_const.DIM,
            param=max(0, min(255, int(level))),
        )
        if isinstance(args, bytes):
            self._send_command("send", S=args)
        else:  # level 0 is encoded as a native off command
            self._send_command("send", **args)

    def _send_arctech(
        self, house: int, unit: int, method: int, model: str = "selflearning"
    ) -> None:
        # encode() takes a 1-based unit and returns the arguments for the
        # firmware's native arctech/selflearning on/off command.
        args = encode(
            protocol="arctech",
            model="selflearning",
            house=house,
            unit=unit,
            method=method,
            param=None,
        )
        # Only tellstick-server reads a different model here (see dim())
        self._send_command("send", **{**args, "model": model})

    def _register(self) -> None:
        self._send_command("reglistener")

    def _ping(self) -> None:
        if self._transport is not None:
            self._transport.sendto(b"D", (self.host, DISCOVERY_PORT))

    def _send_command(self, command: str, **args: Any) -> None:
        if self._transport is None:
            raise ConnectionError("TellStick Net link is not running")
        packet = encode_packet(command, **args)
        _LOGGER.debug("-> %s %s", self.host, packet)
        self._transport.sendto(packet, (self.host, COMMAND_PORT))

    async def _maintain(self) -> None:
        last_register = time.monotonic()
        last_rediscover = time.monotonic()
        while True:
            await asyncio.sleep(self._ping_interval)
            now = time.monotonic()
            self._ping()
            if now - last_register >= self._register_interval:
                self._register()
                last_register = now
            if self._available and (
                self._last_seen is None
                or now - self._last_seen > self._offline_after
            ):
                _LOGGER.warning("TellStick Net at %s stopped responding", self.host)
                self._set_available(False)
            if (
                not self._available
                and self._mac
                and now - last_rediscover >= self._rediscover_interval
            ):
                last_rediscover = now
                await self._rediscover()

    async def _rediscover(self) -> None:
        try:
            found = await async_discover(target=self._rediscover_target)
        except OSError as err:
            _LOGGER.debug("Rediscovery failed: %s", err)
            return
        for device in found:
            if device.mac == self._mac and device.host != self.host:
                _LOGGER.warning(
                    "TellStick Net %s moved from %s to %s",
                    self._mac, self.host, device.host,
                )
                self.host = device.host
                self._register()
                self._ping()
                if self._on_host_changed is not None:
                    self._on_host_changed(device.host)
                return

    def _set_available(self, available: bool) -> None:
        if available == self._available:
            return
        self._available = available
        if self._on_availability is not None:
            self._on_availability(available)

    def _seen(self) -> None:
        self._last_seen = time.monotonic()
        if not self._available:
            # Back from offline (or first contact): it may have rebooted and
            # lost its listener. Registering twice is harmless.
            self._register()
            self._set_available(True)

    def _log_unsupported(self, data: bytes) -> None:
        kind = unsupported_kind(data)
        if kind is None or kind in self._unsupported:
            _LOGGER.debug("No decoder for %s", data)
            return
        self._unsupported.add(kind)
        _LOGGER.info(
            "Heard a 433 MHz device this integration can't decode yet: %s "
            "(logged once per kind; packet %s)",
            kind,
            data,
        )

    def _datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if addr[0] != self.host:
            return
        if addr[1] == DISCOVERY_PORT:
            device = parse_discovery_reply(data, addr[0])
            if device is not None:
                self.product = device.product
                if device.firmware != self.firmware:
                    self.firmware = device.firmware
                    if self._on_firmware is not None:
                        self._on_firmware(device.firmware)
                self._seen()
            return

        self._seen()
        _LOGGER.debug("<- %s %s", self.host, data)
        try:
            command, args = _decode_command(data)
        except Exception:  # noqa: BLE001 - garbage; decode_packet logs it
            command, args = None, {}
        if command == "zwaveinfo":
            # tellstick-server answers every reglistener with this; the
            # vendored decoder would log it at info each time
            return
        self._filter.saw_frame(args.get("protocol"))
        try:
            if command == "RawData":
                packet = _decode_args(**_firmware_neutral(args))
            else:
                packet = decode_packet(data)
        except NotImplementedError:
            self._log_unsupported(data)
            return
        except Exception as err:  # noqa: BLE001 - decoders raise anything
            _LOGGER.debug("Could not decode %s: %r", data, err)
            return
        if not packet:
            return
        kind = self._filter.classify(packet)
        if kind == DROP:
            _LOGGER.debug("Dropped phantom %s", packet)
            return
        # The rest of a burst still updates state; events skip it
        packet["repeat"] = kind == REPEAT
        self._on_packet(packet)
