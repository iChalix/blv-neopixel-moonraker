"""Verbindung zur BLE-USB-Bruecke (ESP32-S3, firmware/ble-usb-bridge).

``port = ble://AA:BB:CC:DD:EE:FF``: Der Arduino steckt nicht am Raspberry Pi,
sondern per USB an einer ESP32-S3-Bruecke. Die reicht die Bytes ueber
Bluetooth Low Energy durch (Dienst nach dem Muster des Nordic UART Service):

* RX   (schreiben): Bytes an den Arduino
* TX   (Benachrichtigung): Bytes vom Arduino
* CTRL (lesen/Benachrichtigung): ``usb=1 baud=57600 ...``; schreiben:
  ``BAUD n``, ``DTR 0|1``, ``RTS 0|1``, ``RESET``

:class:`BlePort` sieht nach aussen aus wie ein serieller Port: ``write`` puffert
und kehrt sofort zurueck, empfangene Bytes liegen in einem Socket-Paar, dessen
Leseseite ``fileno()`` liefert (fuer ``loop.add_reader``). Reisst die Verbindung
ab oder wird der Arduino an der Bruecke abgezogen, liefert ``read`` das
Dateiende ``b""`` - wie ein abgezogener USB-Port.

Diese Datei ist in moonraker-lcd und blv-neopixel identisch.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import warnings

LOGGER = logging.getLogger(__name__)

try:  # pragma: no cover - nur mit installiertem bleak
    from bleak import BleakClient, BleakScanner
except ImportError:  # pragma: no cover
    BleakClient = BleakScanner = None

SCHEME = "ble://"

_BASE = "-b5a3-f393-e0a9-e50e24dcca9e"
UUID_SERVICE = "6e400001" + _BASE
UUID_RX = "6e400002" + _BASE
UUID_TX = "6e400003" + _BASE
UUID_CTRL = "6e400010" + _BASE

#: Geraetename der Bruecke: BLE-Bruecke-XXYY-1 bzw. -2 (Slot)
NAME_PREFIX = "BLE-Bruecke"

_ADDRESS = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

#: so lange nach dem Verbinden darauf warten, dass ein Arduino an der Bruecke steckt
USB_WAIT = 10.0


class BleError(OSError):
    """BLE-Verbindung nicht aufzubauen oder verloren."""


class BleUnavailable(BleError):
    """Das Python-Paket ``bleak`` fehlt."""


class NoUsbDevice(BleError):
    """Die Bruecke ist erreichbar, aber an ihr steckt kein Arduino."""


def parse_address(port: str):
    """Geraeteadresse bei ``ble://...``, sonst ``None``. ``ValueError`` bei ungueltiger Adresse."""
    if not port.lower().startswith(SCHEME):
        return None
    address = port[len(SCHEME):].strip("/").upper()
    if not _ADDRESS.match(address):
        raise ValueError("ungueltige BLE-Adresse %r (erwartet ble://AA:BB:CC:DD:EE:FF)" % port)
    return address


def parse_status(text: str) -> dict:
    """``"usb=1 baud=57600 vid=1a86"`` -> ``{"usb": "1", "baud": "57600", ...}``."""
    status = {}
    for item in text.split():
        key, sep, value = item.partition("=")
        if sep:
            status[key] = value
    return status


async def scan(timeout: float = 8.0) -> list:
    """``(Adresse, Name, RSSI)`` aller Bruecken in Reichweite, nach Name sortiert."""
    if BleakScanner is None:
        raise BleUnavailable("Python-Paket 'bleak' fehlt - bitte 'pip install bleak'")
    try:
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    except Exception as exc:  # noqa: BLE001
        raise BleError("Suche fehlgeschlagen: %s" % (exc or type(exc).__name__)) from exc
    bridges = []
    for device, adv in found.values():
        name = adv.local_name or device.name or ""
        uuids = [uuid.lower() for uuid in adv.service_uuids or ()]
        if name.startswith(NAME_PREFIX) or UUID_SERVICE in uuids:
            bridges.append((device.address, name, adv.rssi))
    return sorted(bridges, key=lambda item: (item[1], item[0]))


async def _query_mtu(client) -> int:
    """ATT-MTU der Verbindung. Unter BlueZ kennt bleak sie erst nach
    ``_acquire_mtu()`` (AcquireWrite) und meldet sonst 23 samt Warnung - dann
    gingen die Daten in 20-Byte-Stuecken statt bis zu 244 Byte hinaus."""
    backend = getattr(client, "_backend", None)
    acquire = getattr(backend, "_acquire_mtu", None)
    if acquire is not None and getattr(backend, "_mtu_size", 0) is None:
        try:
            await acquire()
        except Exception as exc:  # noqa: BLE001 - dann eben mit 23 weiter
            LOGGER.debug("MTU nicht ermittelt: %s", exc)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mtu = getattr(client, "mtu_size", 23) or 23
    return int(mtu)


class BlePort:
    """Ein Slot der BLE-USB-Bruecke als Byte-Strom.

    ``client_factory`` ist fuer Tests da; sonst wird ``bleak.BleakClient`` benutzt.
    """

    def __init__(self, address: str, baudrate: int, connect_timeout: float = 15.0,
                 usb_wait: float = None, client_factory=None) -> None:
        self.address = address
        self.baudrate = baudrate
        self._connect_timeout = connect_timeout
        self._usb_wait = USB_WAIT if usb_wait is None else usb_wait
        self._factory = client_factory or BleakClient
        self._client = None
        self._rsock = None
        self._wsock = None
        self._queue = None
        self._writer = None
        self._usb_ready = None
        self._failure = None
        self._chunk = 20
        #: letzte Statusmeldung der Bruecke
        self.status: dict = {}
        #: Grund, warum die Verbindung endete
        self.lost_reason = ""

    # ------------------------------------------------------------------ Status

    @property
    def is_open(self) -> bool:
        return self._client is not None and not self.lost_reason

    @property
    def usb_present(self) -> bool:
        return self.status.get("usb") == "1"

    def describe(self) -> str:
        info = "BLE %s" % self.address
        if self.usb_present and "port" in self.status:
            port = self.status["port"]
            info += ", USB %s" % ("direkt" if port == "0" else "Hub-Port %s" % port)
        return info

    # ------------------------------------------------------------------ oeffnen

    async def open(self) -> None:
        """Verbinden, Benachrichtigungen einschalten, Baudrate setzen.

        :class:`NoUsbDevice`, wenn nach ``usb_wait`` Sekunden noch kein Arduino
        an der Bruecke steckt; :class:`BleError` bei allen anderen Fehlern.
        """
        if self._factory is None:
            raise BleUnavailable("Python-Paket 'bleak' fehlt - bitte 'pip install bleak'")
        loop = asyncio.get_running_loop()
        self.lost_reason = ""
        self.status = {}
        self._failure = None
        self._usb_ready = loop.create_future()
        self._rsock, self._wsock = socket.socketpair()
        self._rsock.setblocking(False)
        self._wsock.setblocking(False)
        client = self._factory(self.address, disconnected_callback=self._on_disconnect,
                               timeout=self._connect_timeout)
        self._client = client
        try:
            await asyncio.wait_for(client.connect(), self._connect_timeout + 5.0)
            # die Bruecke verlangt eine verschluesselte Verbindung (Kopplung)
            await client.start_notify(UUID_TX, self._on_data)
            await client.start_notify(UUID_CTRL, self._on_ctrl)
            self._on_status(bytes(await client.read_gatt_char(UUID_CTRL)))
            self._chunk = max(20, min(await _query_mtu(client) - 3, 244))
            if self.status.get("baud") != str(self.baudrate):
                await client.write_gatt_char(UUID_CTRL, b"BAUD %d" % self.baudrate, response=True)
            if not self.usb_present:
                try:
                    await asyncio.wait_for(asyncio.shield(self._usb_ready), self._usb_wait)
                except asyncio.TimeoutError:
                    raise NoUsbDevice("%s: kein Arduino an der Bruecke" % self.address) from None
            if self.lost_reason:
                raise BleError(self.lost_reason)
        except BleError:
            await self.aclose()
            raise
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            await self.aclose()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise BleError("%s: Zeitlimit beim Verbinden" % self.address) from None
        except Exception as exc:  # noqa: BLE001 - bleak/dbus werfen diverse Fehler
            await self.aclose()
            raise BleError("%s: %s" % (self.address, exc or type(exc).__name__)) from exc
        self._queue = asyncio.Queue()
        self._writer = loop.create_task(self._write_loop())
        LOGGER.info("BLE-Bruecke verbunden: %s", self.describe())

    # ------------------------------------------------------------------ Ereignisse

    def _on_disconnect(self, _client) -> None:
        self._lost("BLE-Verbindung getrennt")

    def _on_data(self, _sender, data) -> None:
        if self._wsock is None:
            return
        try:
            self._wsock.send(bytes(data))
        except BlockingIOError:
            LOGGER.debug("BLE: Empfangspuffer voll, %d Bytes verworfen", len(data))
        except OSError:
            pass

    def _on_ctrl(self, _sender, data) -> None:
        self._on_status(bytes(data))

    def _on_status(self, raw: bytes) -> None:
        was_present = self.usb_present
        self.status = parse_status(raw.decode("ascii", "replace"))
        if self.usb_present:
            if self._usb_ready is not None and not self._usb_ready.done():
                self._usb_ready.set_result(True)
        elif was_present:
            self._lost("Arduino an der Bruecke abgezogen")

    def _lost(self, reason: str) -> None:
        if self.lost_reason:
            return
        self.lost_reason = reason
        LOGGER.info("BLE %s: %s", self.address, reason)
        # Dateiende fuer den Leser, wie bei einem abgezogenen USB-Port
        if self._wsock is not None:
            self._wsock.close()
            self._wsock = None
        if self._usb_ready is not None and not self._usb_ready.done():
            self._usb_ready.set_result(False)

    # ------------------------------------------------------------------ Byte-Strom

    def fileno(self) -> int:
        if self._rsock is None:
            raise BleError("nicht verbunden")
        return self._rsock.fileno()

    def read(self, size: int) -> bytes:
        """Wie ``socket.recv``: ``b""`` heisst Verbindung verloren."""
        if self._rsock is None:
            return b""
        return self._rsock.recv(size)

    def read_nowait(self) -> bytes:
        """Alles Empfangene; ``b""`` wenn nichts da ist. :class:`BleError` wenn getrennt."""
        if self._rsock is None:
            raise BleError(self.lost_reason or "nicht verbunden")
        try:
            data = self._rsock.recv(4096)
        except BlockingIOError:
            return b""
        if not data:
            raise BleError(self.lost_reason or "BLE-Verbindung getrennt")
        return data

    def write(self, data: bytes) -> None:
        """Puffert und kehrt sofort zurueck; Fehler beenden die Verbindung."""
        if not self.is_open or self._queue is None:
            raise BleError(self.lost_reason or "nicht verbunden")
        self._queue.put_nowait(bytes(data))

    async def drain(self) -> None:
        """Warten, bis alles gesendet ist. :class:`BleError`, wenn es nicht klappte."""
        if self._queue is not None:
            await self._queue.join()
        if self._failure is not None:
            raise BleError(self._failure)
        if self.lost_reason:
            raise BleError(self.lost_reason)

    async def control(self, command: str) -> None:
        """Steuerbefehl an die Bruecke (``DTR 1``, ``RESET`` ...)."""
        if not self.is_open:
            raise BleError(self.lost_reason or "nicht verbunden")
        try:
            await self._client.write_gatt_char(UUID_CTRL, command.encode("ascii"), response=True)
        except Exception as exc:  # noqa: BLE001
            raise BleError("Steuerbefehl %r: %s" % (command, exc)) from exc

    async def _write_loop(self) -> None:
        while True:
            data = await self._queue.get()
            try:
                if self.lost_reason:
                    continue
                for start in range(0, len(data), self._chunk):
                    await self._client.write_gatt_char(
                        UUID_RX, data[start:start + self._chunk], response=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._failure = "Schreibfehler: %s" % (exc or type(exc).__name__)
                self._lost(self._failure)
            finally:
                self._queue.task_done()

    # ------------------------------------------------------------------ schliessen

    async def aclose(self) -> None:
        client, self._client = self._client, None
        writer, self._writer = self._writer, None
        if not self.lost_reason:
            self.lost_reason = "geschlossen"
        if writer is not None:
            writer.cancel()
            try:
                await writer
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._queue = None
        for sock in (self._wsock, self._rsock):
            if sock is not None:
                sock.close()
        self._wsock = self._rsock = None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 5.0)
            except Exception:  # noqa: BLE001
                pass
