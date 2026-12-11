"""Sketch hochladen ueber die BLE-USB-Bruecke (STK500v1), mit nachgebautem Bootloader."""

import asyncio
import os
import tempfile
import unittest
from unittest import mock

from blv_neopixel import ble_flash, ble_port

SPEC = "AA:BB:CC:DD:EE:01/2"


def hex_record(address, kind, data=b""):
    raw = bytes([len(data), address >> 8, address & 0xFF, kind]) + data
    return ":" + (raw + bytes([(-sum(raw)) & 0xFF])).hex().upper()


to_hex = ble_flash.to_hex


class FakeNano:
    """Nano mit Bootloader hinter der Bruecke, wie BlePort von aussen."""

    def __init__(self, boot_baud=57600, signature=b"\x1e\x95\x0f", corrupt=False):
        self.boot_baud = boot_baud
        self.signature = signature
        self.corrupt = corrupt
        self.flash = bytearray(b"\xff" * 32768)
        self.opened = []
        self.resets = 0
        self.started_app = False

    def factory(self, spec, baud, usb_wait=None):
        self.spec = spec
        self.baud = baud
        self.in_boot = False
        self.rx = b""
        self.tx = b"sketch laeuft\n"         # Ausgabe des Sketches vor dem Reset
        self.address = 0
        return self

    async def open(self):
        self.opened.append(self.baud)

    async def aclose(self):
        pass

    async def control(self, command):
        assert command == "RESET"
        self.resets += 1
        self.in_boot = self.baud == self.boot_baud

    def write(self, data):
        if not self.in_boot:
            return
        self.rx += bytes(data)
        self._run()

    async def drain(self):
        pass

    def read_nowait(self):
        data, self.tx = self.tx, b""
        return data

    def _reply(self, payload=b""):
        self.tx += b"\x14" + payload + b"\x10"

    def _run(self):
        while self.rx:
            cmd = self.rx[0]
            need = {0x30: 2, 0x75: 2, 0x41: 3, 0x50: 2, 0x51: 2, 0x55: 4}.get(cmd)
            if cmd in (0x64, 0x74):
                if len(self.rx) < 4:
                    return
                size = (self.rx[1] << 8) | self.rx[2]
                need = 5 + (size if cmd == 0x64 else 0)
            if need is None:
                raise AssertionError("unbekannter Befehl %r" % self.rx)
            if len(self.rx) < need:
                return
            frame, self.rx = self.rx[:need], self.rx[need:]
            assert frame[-1] == 0x20, frame
            if cmd == 0x75:
                self._reply(self.signature)
            elif cmd == 0x41:
                self._reply(b"\x01" if frame[1] == 0x81 else b"\x10")
            elif cmd == 0x55:
                self.address = (frame[1] | (frame[2] << 8)) * 2
                self._reply()
            elif cmd == 0x64:
                data = bytearray(frame[4:-1])
                if self.corrupt and self.address == 128:
                    data[5] ^= 0xFF
                self.flash[self.address:self.address + len(data)] = data
                self._reply()
            elif cmd == 0x74:
                size = (frame[1] << 8) | frame[2]
                self._reply(bytes(self.flash[self.address:self.address + size]))
            elif cmd == 0x51:
                self.in_boot = False
                self.started_app = True
                self._reply()
            else:
                self._reply()


class HexTest(unittest.TestCase):
    def test_writer_skips_empty_lines(self):
        text = ble_flash.to_hex(b"\x01" + b"\xff" * 40 + b"\x02")
        self.assertEqual(text.count("\n"), 3)
        self.assertEqual(ble_flash.parse_hex(text), b"\x01" + b"\xff" * 40 + b"\x02")

    def test_roundtrip(self):
        image = bytes(range(256)) * 3 + b"\x01\x02\x03"
        self.assertEqual(ble_flash.parse_hex(to_hex(image)), image)

    def test_gaps_are_filled(self):
        text = hex_record(0, 0, b"\x0c\x94") + "\n" + hex_record(8, 0, b"\xaa") + "\n" + hex_record(0, 1)
        self.assertEqual(ble_flash.parse_hex(text), b"\x0c\x94" + b"\xff" * 6 + b"\xaa")

    def test_extended_address(self):
        text = "\n".join([hex_record(0, 2, b"\x10\x00"), hex_record(4, 0, b"\x55"), hex_record(0, 1)])
        self.assertEqual(len(ble_flash.parse_hex(text)), 0x10000 + 5)

    def test_errors(self):
        good = hex_record(0, 0, b"\x01\x02")
        for bad in (good[:-2] + "00", "x" + good[1:], ":zz", ":0100", hex_record(0, 1)):
            with self.assertRaises(ble_flash.FlashError):
                ble_flash.parse_hex(bad)


class FlashTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in (("SYNC_TRIES", 3), ("SYNC_WAIT", 0.01), ("SYNC_SETTLE", 0.0)):
            patcher = mock.patch.object(ble_flash, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_old_bootloader_after_trying_optiboot(self):
        nano = FakeNano(boot_baud=57600)
        image = bytes((i * 7) & 0xFF for i in range(1000))
        steps = []
        result = await ble_flash.flash(SPEC, image, progress=lambda *a: steps.append(a),
                                       port_factory=nano.factory)
        self.assertEqual(nano.opened, [115200, 57600])
        self.assertEqual(nano.spec, SPEC)
        self.assertEqual(bytes(nano.flash[:1000]), image)
        self.assertEqual(bytes(nano.flash[1000:1024]), b"\xff" * 24)   # Rest der letzten Seite
        self.assertTrue(nano.started_app)
        self.assertEqual((result["chip"], result["bootloader"], result["baud"]), ("ATmega328P", "1.16", 57600))
        self.assertEqual(steps[-1], ("pruefen", 8, 8))
        self.assertIn(("schreiben", 8, 8), steps)

    async def test_optiboot(self):
        nano = FakeNano(boot_baud=115200)
        result = await ble_flash.flash(SPEC, b"\x0c\x94" * 70, port_factory=nano.factory)
        self.assertEqual(nano.opened, [115200])
        self.assertEqual(result["baud"], 115200)

    async def test_no_bootloader(self):
        nano = FakeNano(boot_baud=9600)
        with self.assertRaises(ble_flash.FlashError) as caught:
            await ble_flash.flash(SPEC, b"\x00" * 10, port_factory=nano.factory)
        self.assertIn("kein Bootloader", str(caught.exception))

    async def test_image_with_bootloader_is_refused(self):
        nano = FakeNano()
        with self.assertRaises(ble_flash.FlashError) as caught:
            await ble_flash.flash(SPEC, b"\x00" * 31000, port_factory=nano.factory)
        self.assertIn("zu gross", str(caught.exception))
        self.assertEqual(bytes(nano.flash[:16]), b"\xff" * 16)      # nichts geschrieben

    async def test_unknown_chip(self):
        nano = FakeNano(signature=b"\x1e\x98\x01")
        with self.assertRaises(ble_flash.FlashError):
            await ble_flash.flash(SPEC, b"\x00" * 10, port_factory=nano.factory)

    async def test_verify_catches_bad_page(self):
        nano = FakeNano(corrupt=True)
        with self.assertRaises(ble_flash.FlashError) as caught:
            await ble_flash.flash(SPEC, b"\x11" * 400, port_factory=nano.factory)
        self.assertIn("0x0080", str(caught.exception))
        self.assertFalse(nano.started_app)

    async def test_read_backup(self):
        nano = FakeNano()
        nano.flash[:300] = bytes(range(150)) * 2
        steps = []
        result = await ble_flash.read(SPEC, progress=lambda *a: steps.append(a), port_factory=nano.factory)
        self.assertEqual(result["image"], bytes(range(150)) * 2)
        self.assertEqual(steps[-1], ("lesen", 240, 240))      # 30720 Byte / 128
        self.assertTrue(nano.started_app)

    async def test_busy_slot_hint(self):
        class Busy(FakeNano):
            async def open(self):
                raise ble_port.SlotBusy("BLE AA:BB:CC:DD:EE:01 Slot 2 wird schon benutzt")
        with self.assertRaises(ble_flash.FlashError) as caught:
            await ble_flash.flash(SPEC, b"\x00", port_factory=Busy().factory)
        self.assertIn("Dienst", str(caught.exception))


class CliTest(unittest.TestCase):
    def setUp(self):
        for name, value in (("SYNC_TRIES", 3), ("SYNC_WAIT", 0.01), ("SYNC_SETTLE", 0.0)):
            patcher = mock.patch.object(ble_flash, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_needs_ble_port(self):
        out = []
        self.assertEqual(ble_flash.run_cli(None, "x.hex", out=out.append), 2)
        self.assertIn("ble://", out[0])

    def test_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sketch.hex")
            with open(path, "w") as handle:
                handle.write("kein hex\n")
            out = []
            self.assertEqual(ble_flash.run_cli(SPEC, path, out=out.append), 2)
            self.assertIn("Zeile 1", out[0])

    def test_success(self):
        nano = FakeNano()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sketch.hex")
            with open(path, "w") as handle:
                handle.write(to_hex(b"\x0c\x94" * 100))
            out = []
            with mock.patch.object(ble_port, "BlePort", nano.factory), mock.patch("sys.stdout"):
                self.assertEqual(ble_flash.run_cli(SPEC, path, out=out.append), 0)
            self.assertTrue(out[-1].startswith("Fertig: ATmega328P"), out)

    def test_save_then_flash_back(self):
        nano = FakeNano()
        nano.flash[:200] = b"\x0c\x94" * 100
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sicherung.hex")
            out = []
            with mock.patch.object(ble_port, "BlePort", nano.factory), mock.patch("sys.stdout"):
                self.assertEqual(ble_flash.run_cli(SPEC, path, out=out.append, save=True), 0)
                nano.flash[:200] = b"\x00" * 200
                self.assertEqual(ble_flash.run_cli(SPEC, path, out=out.append), 0)
            self.assertTrue(out[1].startswith("Gesichert: ATmega328P"), out)
            self.assertEqual(bytes(nano.flash[:200]), b"\x0c\x94" * 100)


if __name__ == "__main__":
    unittest.main()
