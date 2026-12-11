"""Sketch auf den Arduino ueber die BLE-USB-Bruecke laden (``flash``).

Der Arduino steckt an der Bruecke, nicht am Pi - also kein avrdude. Stattdessen
spricht dieses Modul das STK500-Protokoll (Version 1) des Arduino-Bootloaders
selbst: Optiboot (115200 Baud) und der alte ATmegaBOOT (57600 Baud, "Old
Bootloader") verstehen dieselben Befehle. Ablauf:

1. Verbinden, Baudrate des Bootloaders setzen, Steuerbefehl ``RESET`` (die
   Bruecke zieht DTR, der Nano startet neu in den Bootloader).
2. Synchronisieren (``0x30 0x20`` -> ``0x14 0x10``), Signatur pruefen.
3. Seite fuer Seite (128 Byte) schreiben, danach alles zuruecklesen und
   vergleichen.
4. Bootloader verlassen: Der Sketch startet.

Jeder Befehl wartet auf seine Antwort, bevor der naechste geht: Waehrend der
Bootloader eine Seite ins Flash schreibt, nimmt er nichts an. Bluetooth kostet
pro Befehl 30-100 ms, ein ganzer Sketch braucht so etwa eine Minute.

Der Dienst, der den Slot sonst nutzt, muss dabei gestoppt sein.

Diese Datei ist in moonraker-lcd und blv-neopixel identisch.
"""

from __future__ import annotations

import asyncio
import time

from . import ble_port

STK_OK, STK_INSYNC, CRC_EOP = 0x10, 0x14, 0x20

#: zuerst Optiboot (neuer Bootloader), dann der alte ATmegaBOOT
BAUDRATES = (115200, 57600)

#: Signatur -> (Name, Seitengroesse, Flash in Byte)
CHIPS = {
    bytes.fromhex("1e950f"): ("ATmega328P", 128, 32768),
    bytes.fromhex("1e9514"): ("ATmega328", 128, 32768),
    bytes.fromhex("1e9516"): ("ATmega328PB", 128, 32768),
    bytes.fromhex("1e9406"): ("ATmega168", 128, 16384),
    bytes.fromhex("1e940b"): ("ATmega168P", 128, 16384),
}

#: so viel Flash belegt der Bootloader am Ende (alt 2 KiB, Optiboot 512 Byte)
BOOT_SIZE = {57600: 2048, 115200: 512}

SYNC_TRIES = 20
SYNC_WAIT = 0.2
SYNC_SETTLE = 0.3
COMMAND_TIMEOUT = 2.0


class FlashError(Exception):
    """Hochladen fehlgeschlagen."""


class NoBootloader(FlashError):
    """Bei dieser Baudrate meldet sich kein Bootloader."""


def parse_hex(text: str) -> bytes:
    """Intel-HEX -> Speicherabbild ab Adresse 0 (Luecken mit 0xFF)."""
    memory = {}
    base = 0
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise FlashError("HEX-Datei, Zeile %d: beginnt nicht mit ':'" % number)
        try:
            raw = bytes.fromhex(line[1:])
        except ValueError:
            raise FlashError("HEX-Datei, Zeile %d: keine Hexzahlen" % number) from None
        if len(raw) < 5 or len(raw) != raw[0] + 5:
            raise FlashError("HEX-Datei, Zeile %d: falsche Laenge" % number)
        if sum(raw) & 0xFF:
            raise FlashError("HEX-Datei, Zeile %d: Pruefsumme falsch" % number)
        address, kind, data = (raw[1] << 8) | raw[2], raw[3], raw[4:4 + raw[0]]
        if kind == 0:
            for offset, value in enumerate(data):
                memory[base + address + offset] = value
        elif kind == 1:
            break
        elif kind == 2:
            base = ((data[0] << 8) | data[1]) << 4
        elif kind == 4:
            base = ((data[0] << 8) | data[1]) << 16
        # 3 und 5 (Startadresse) braucht der Bootloader nicht
    if not memory:
        raise FlashError("HEX-Datei enthaelt keine Daten")
    image = bytearray(b"\xff" * (max(memory) + 1))
    for address, value in memory.items():
        image[address] = value
    return bytes(image)


def to_hex(image: bytes, width: int = 16) -> str:
    """Speicherabbild -> Intel-HEX (bis 64 KiB). Zeilen nur aus 0xFF entfallen."""
    lines = []
    for address in range(0, len(image), width):
        data = image[address:address + width]
        if data.count(0xFF) == len(data):
            continue
        raw = bytes([len(data), address >> 8, address & 0xFF, 0]) + data
        lines.append(":" + (raw + bytes([(-sum(raw)) & 0xFF])).hex().upper())
    return "\n".join(lines + [":00000001FF"]) + "\n"


class Stk500:
    """STK500v1 ueber einen Byte-Strom mit ``write``, ``drain`` und ``read_nowait``."""

    def __init__(self, port, timeout: float = COMMAND_TIMEOUT) -> None:
        self.port = port
        self.timeout = timeout

    async def _send(self, data: bytes) -> None:
        try:
            self.port.write(data)
            await self.port.drain()
        except ble_port.BleError as exc:
            raise FlashError("Senden: %s" % exc) from exc

    def _take(self) -> bytes:
        try:
            return self.port.read_nowait()
        except ble_port.BleError as exc:
            raise FlashError("Verbindung verloren: %s" % exc) from exc

    async def _read(self, count: int, timeout: float) -> bytes:
        data = b""
        deadline = time.monotonic() + timeout
        while len(data) < count and time.monotonic() < deadline:
            chunk = self._take()
            if chunk:
                data += chunk
            else:
                await asyncio.sleep(0.005)
        return data

    async def flush(self, settle: float = 0.0) -> None:
        """Alles Empfangene verwerfen (Ausgaben des Sketches, verspaetete Antworten)."""
        if settle:
            await asyncio.sleep(settle)
        while self._take():
            pass

    async def command(self, data: bytes, answer: int = 0) -> bytes:
        """Befehl senden; liefert die Nutzdaten zwischen INSYNC und OK."""
        await self._send(data)
        reply = await self._read(answer + 2, self.timeout)
        if len(reply) < answer + 2:
            raise FlashError("keine Antwort auf Befehl 0x%02x" % data[0])
        if reply[0] != STK_INSYNC or reply[answer + 1] != STK_OK or len(reply) > answer + 2:
            raise FlashError("falsche Antwort auf Befehl 0x%02x: %s" % (data[0], reply.hex(" ")))
        return reply[1:answer + 1]

    async def sync(self) -> None:
        """Nach dem Reset synchronisieren; :class:`NoBootloader` wenn niemand antwortet."""
        for _ in range(SYNC_TRIES):
            await self._send(bytes([0x30, CRC_EOP]))
            reply = await self._read(2, SYNC_WAIT)
            if reply.endswith(bytes([STK_INSYNC, STK_OK])):
                # mehrere Sync-Befehle koennen beantwortet unterwegs sein
                await self.flush(settle=SYNC_SETTLE)
                await self.command(bytes([0x30, CRC_EOP]))
                return
        raise NoBootloader("kein Bootloader")

    async def signature(self) -> bytes:
        return await self.command(bytes([0x75, CRC_EOP]), 3)

    async def version(self) -> str:
        major = await self.command(bytes([0x41, 0x81, CRC_EOP]), 1)
        minor = await self.command(bytes([0x41, 0x82, CRC_EOP]), 1)
        return "%d.%d" % (major[0], minor[0])

    async def enter(self) -> None:
        await self.command(bytes([0x50, CRC_EOP]))

    async def leave(self) -> None:
        await self.command(bytes([0x51, CRC_EOP]))

    def _address(self, byte_address: int) -> bytes:
        word = byte_address // 2
        return bytes([0x55, word & 0xFF, word >> 8, CRC_EOP])

    async def write_page(self, byte_address: int, data: bytes) -> None:
        # Adresse und Seite zusammen: der Bootloader liest sie nacheinander,
        # schreibt erst nach der ganzen Seite und antwortet dann
        size = len(data)
        await self._send(self._address(byte_address)
                         + bytes([0x64, size >> 8, size & 0xFF, ord("F")]) + data + bytes([CRC_EOP]))
        reply = await self._read(4, self.timeout)
        if reply != bytes([STK_INSYNC, STK_OK, STK_INSYNC, STK_OK]):
            raise FlashError("Seite 0x%04x nicht geschrieben (Antwort %s)" % (byte_address, reply.hex(" ") or "keine"))

    async def read_page(self, byte_address: int, size: int) -> bytes:
        await self._send(self._address(byte_address)
                         + bytes([0x74, size >> 8, size & 0xFF, ord("F"), CRC_EOP]))
        reply = await self._read(size + 4, self.timeout)
        if (len(reply) != size + 4 or reply[:3] != bytes([STK_INSYNC, STK_OK, STK_INSYNC])
                or reply[-1] != STK_OK):
            raise FlashError("Seite 0x%04x nicht gelesen" % byte_address)
        return reply[3:-1]


def _pages(image: bytes, size: int):
    for address in range(0, len(image), size):
        page = image[address:address + size]
        yield address, page + b"\xff" * (size - len(page))


async def _connect(spec: str, baud: int, port_factory, usb_wait: float):
    port = port_factory(spec, baud, usb_wait=usb_wait)
    try:
        await port.open()
    except ble_port.SlotBusy as exc:
        raise FlashError("%s Den Dienst vorher stoppen." % exc) from exc
    except ble_port.BleError as exc:
        raise FlashError(str(exc)) from exc
    return port


async def _session(spec, baudrates, port_factory, usb_wait, work):
    """Verbinden, Reset, Synchronisieren, Chip pruefen, ``work(stk, info)`` ausfuehren,
    Bootloader verlassen. ``info``: chip, page, limit, bootloader, baud."""
    factory = port_factory or ble_port.BlePort
    started = time.monotonic()
    for baud in baudrates:
        port = await _connect(spec, baud, factory, usb_wait)
        try:
            stk = Stk500(port)
            await stk.flush()
            try:
                await port.control("RESET")
            except ble_port.BleError as exc:
                raise FlashError("Reset: %s" % exc) from exc
            try:
                await stk.sync()
            except NoBootloader:
                continue
            signature = await stk.signature()
            if signature not in CHIPS:
                raise FlashError("unbekannter Chip, Signatur %s" % signature.hex())
            chip, page_size, flash_size = CHIPS[signature]
            info = {"chip": chip, "page": page_size, "baud": baud,
                    "limit": flash_size - BOOT_SIZE.get(baud, 2048),
                    "bootloader": await stk.version()}
            await stk.enter()
            result = await work(stk, info)
            await stk.leave()
            info.update(result)
            info["seconds"] = round(time.monotonic() - started, 1)
            return info
        finally:
            await port.aclose()
    raise FlashError("kein Bootloader gefunden (versucht: %s Baud)"
                     % ", ".join(str(baud) for baud in baudrates))


async def flash(spec: str, image: bytes, baudrates=BAUDRATES, progress=None,
                port_factory=None, usb_wait: float = 10.0) -> dict:
    """``image`` (aus :func:`parse_hex`) auf den Arduino an ``spec`` laden.

    ``progress(schritt, erledigt, gesamt)`` wird fuer "schreiben" und "pruefen"
    aufgerufen. Liefert ``chip``, ``bootloader``, ``baud``, ``bytes``, ``seconds``.
    """
    report = progress or (lambda *_args: None)

    async def work(stk, info):
        if len(image) > info["limit"]:
            raise FlashError(
                "Sketch zu gross: %d Byte, Platz %d Byte (HEX-Datei 'with_bootloader' erwischt?)"
                % (len(image), info["limit"]))
        pages = list(_pages(image, info["page"]))
        for number, (address, data) in enumerate(pages, 1):
            await stk.write_page(address, data)
            report("schreiben", number, len(pages))
        for number, (address, data) in enumerate(pages, 1):
            if await stk.read_page(address, info["page"]) != data:
                raise FlashError("Pruefen: Seite 0x%04x weicht ab" % address)
            report("pruefen", number, len(pages))
        return {"bytes": len(image)}

    return await _session(spec, baudrates, port_factory, usb_wait, work)


async def read(spec: str, baudrates=BAUDRATES, progress=None,
               port_factory=None, usb_wait: float = 10.0) -> dict:
    """Den Sketch aus dem Flash lesen (Sicherung). ``image`` ohne die 0xFF am Ende."""
    report = progress or (lambda *_args: None)

    async def work(stk, info):
        pages = info["limit"] // info["page"]
        image = bytearray()
        for number in range(pages):
            image += await stk.read_page(number * info["page"], info["page"])
            report("lesen", number + 1, pages)
        return {"image": bytes(image).rstrip(b"\xff"), "bytes": len(bytes(image).rstrip(b"\xff"))}

    return await _session(spec, baudrates, port_factory, usb_wait, work)


def run_cli(spec, path: str, baud: int = 0, out=print, save: bool = False) -> int:
    """``flash``-Befehl beider Dienste: HEX-Datei laden (oder mit ``save`` den
    Sketch des Arduinos in die Datei sichern), Fortschritt zeigen."""
    import sys

    if not spec:
        out("flash geht nur mit port = ble://... (BLE-USB-Bruecke); am USB des Pi "
            "mit der Arduino-IDE oder avrdude hochladen")
        return 2
    bauds = (baud,) if baud else BAUDRATES
    shown = {}

    def progress(step, done, total):
        percent = done * 100 // total
        if percent // 10 != shown.get(step, -1) or done == total:
            shown[step] = percent // 10
            sys.stdout.write("\r  %-9s %3d %%" % (step, percent))
            if done == total:
                sys.stdout.write("\n")
            sys.stdout.flush()

    if save:
        out("Sichere den Sketch des Arduinos an ble://%s nach %s ..." % (spec, path))
        try:
            result = asyncio.run(read(spec, bauds, progress))
            with open(path, "w", encoding="ascii") as handle:
                handle.write(to_hex(result["image"]))
        except (FlashError, ble_port.BleError, OSError) as exc:
            out("\nFehler: %s" % exc)
            return 1
        out("Gesichert: %(chip)s, Bootloader %(bootloader)s mit %(baud)d Baud, %(bytes)d Byte in %(seconds)s s"
            % result)
        return 0
    try:
        with open(path, encoding="ascii") as handle:
            image = parse_hex(handle.read())
    except (OSError, UnicodeDecodeError) as exc:
        out("HEX-Datei nicht lesbar: %s" % exc)
        return 2
    except FlashError as exc:
        out(str(exc))
        return 2
    out("Lade %s (%d Byte) auf den Arduino an ble://%s ..." % (path, len(image), spec))
    try:
        result = asyncio.run(flash(spec, image, bauds, progress))
    except (FlashError, ble_port.BleError) as exc:
        out("\nFehler: %s" % exc)
        return 1
    out("Fertig: %(chip)s, Bootloader %(bootloader)s mit %(baud)d Baud, %(bytes)d Byte in %(seconds)s s"
        % result)
    return 0
