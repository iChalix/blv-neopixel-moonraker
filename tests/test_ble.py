"""Anschluss ueber die BLE-USB-Bruecke (ESP32-S3), mit nachgebauter Bruecke."""

import asyncio
import os
import tempfile
import unittest
from unittest import mock

from blv_neopixel import ble_port
from blv_neopixel import config as config_module
from blv_neopixel.config import ConfigError, SerialConfig
from blv_neopixel.serial_link import SerialLink, SerialUnavailable

ADDRESS = "AA:BB:CC:DD:EE:02"


class FakeBridge:
    """Nachbau der ESP32-S3-Bruecke; ``rx`` sammelt, was beim Arduino ankommt."""

    def __init__(self, usb=True, baud=57600, mtu=23, slot=1):
        self.usb = usb
        self.baud = baud
        self.mtu_size = mtu
        self.connected = False
        self.connects = 0
        self.notify = {}
        self.rx = []
        self.ctrl = []
        self.stopped = []
        self.uuid_rx, self.uuid_tx, self.uuid_ctrl = ble_port.slot_uuids(slot)
        self.connect_error = None
        self.write_error = None
        self.disconnected_callback = None

    def factory(self, address, disconnected_callback=None, timeout=None):
        self.address = address
        self.disconnected_callback = disconnected_callback
        return self

    async def connect(self):
        self.connects += 1
        if self.connect_error:
            raise self.connect_error
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def start_notify(self, uuid, callback):
        self.notify[uuid] = callback

    async def stop_notify(self, uuid):
        self.stopped.append(uuid)

    async def read_gatt_char(self, uuid):
        assert uuid == self.uuid_ctrl
        return bytearray(self.status())

    async def write_gatt_char(self, uuid, data, response=False):
        if self.write_error:
            raise self.write_error
        data = bytes(data)
        if uuid == self.uuid_ctrl:
            self.ctrl.append(data)
            if data.startswith(b"BAUD "):
                self.baud = int(data[5:])
            self.notify[self.uuid_ctrl](None, bytearray(self.status()))
            return
        assert uuid == self.uuid_rx
        assert len(data) <= self.mtu_size - 3
        self.rx.append(data)

    def status(self):
        if self.usb:
            return b"usb=1 baud=%d vid=1a86 pid=7523 port=2" % self.baud
        return b"usb=0 baud=%d" % self.baud

    def send(self, data):
        self.notify[self.uuid_tx](None, bytearray(data))

    def plug(self, present):
        self.usb = present
        self.notify[self.uuid_ctrl](None, bytearray(self.status()))

    def drop(self):
        self.connected = False
        self.disconnected_callback(self)


class ConfigTest(unittest.TestCase):
    SAMPLE = """
[serial]
port = %s

[heater 0]
object = heater_bed
"""

    def load(self, port):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "neopixel.conf")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self.SAMPLE % port)
            return config_module.load(path)

    def test_ble_port(self):
        cfg = self.load("ble://aa:bb:cc:dd:ee:02")
        self.assertEqual(cfg.serial.ble, ADDRESS)
        self.assertIn("Bluetooth : BLE-USB-Bruecke %s @ 57600 Baud" % ADDRESS, cfg.describe())

    def test_invalid_address(self):
        with self.assertRaises(ConfigError):
            self.load("ble://AA:BB:CC")

    def test_serial_port_is_not_ble(self):
        self.assertIsNone(self.load("/dev/ttyUSB0").serial.ble)


class BlePortTest(unittest.IsolatedAsyncioTestCase):
    async def open(self, bridge, **kwargs):
        port = ble_port.BlePort(ADDRESS, 57600, client_factory=bridge.factory, **kwargs)
        await port.open()
        self.addAsyncCleanup(port.aclose)
        return port

    async def test_baud_and_chunks(self):
        bridge = FakeBridge(baud=9600)
        port = await self.open(bridge)
        self.assertEqual(bridge.ctrl, [b"BAUD 57600"])
        self.assertEqual(port.describe(), "BLE %s, USB Hub-Port 2" % ADDRESS)
        port.write(b"y" * 41)
        await port.drain()
        self.assertEqual([len(chunk) for chunk in bridge.rx], [20, 20, 1])

    async def test_mtu_is_acquired_like_bluez(self):
        # bleak unter BlueZ: mtu_size ist 23, bis _acquire_mtu lief
        bridge = FakeBridge(mtu=247)
        backend = mock.Mock(_mtu_size=None)

        async def acquire():
            backend._mtu_size = 247

        backend._acquire_mtu = acquire
        bridge._backend = backend
        type(bridge).mtu_size = property(lambda self: 247 if backend._mtu_size else 23)
        try:
            port = await self.open(bridge)
            port.write(b"y" * 300)
            await port.drain()
        finally:
            del type(bridge).mtu_size
        self.assertEqual([len(chunk) for chunk in bridge.rx], [244, 56])

    async def test_unplug_and_no_usb(self):
        bridge = FakeBridge()
        port = await self.open(bridge)
        bridge.plug(False)
        self.assertEqual(port.read(64), b"")
        await port.aclose()          # der Dienst schliesst vor dem Neuverbinden (Sperrdatei)
        with self.assertRaises(ble_port.NoUsbDevice):
            await self.open(FakeBridge(usb=False), usb_wait=0.05)


class SerialLinkOverBleTest(unittest.IsolatedAsyncioTestCase):
    def link(self, bridge):
        patcher = mock.patch.object(ble_port, "BleakClient", bridge.factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        link = SerialLink(SerialConfig(port="ble://" + ADDRESS, reset_delay=5.0))
        self.addAsyncCleanup(link.close)
        return link

    async def test_write_and_read(self):
        bridge = FakeBridge()
        link = self.link(bridge)
        started = asyncio.get_running_loop().time()
        self.assertTrue(await link.write_line("<S:P;P:42>\n"))
        # kein reset_delay: die Bruecke setzt den Arduino nicht zurueck
        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        self.assertTrue(link.connected)
        self.assertEqual(b"".join(bridge.rx), b"<S:P;P:42>\n")
        bridge.send(b"REQ\nhallo")
        self.assertEqual(await link.read_lines(), ["REQ"])
        bridge.send(b" welt\n")
        self.assertEqual(await link.read_lines(), ["hallo welt"])
        self.assertEqual(await link.read_lines(), [])

    async def test_reconnects_after_lost_connection(self):
        bridge = FakeBridge()
        link = self.link(bridge)
        self.assertTrue(await link.write_line("a\n"))
        bridge.drop()
        self.assertEqual(await link.read_lines(), [])
        self.assertFalse(link.connected)
        self.assertTrue(await link.write_line("b\n"))
        self.assertEqual(bridge.connects, 2)
        self.assertEqual(b"".join(bridge.rx), b"a\nb\n")

    async def test_backoff_while_bridge_unreachable(self):
        bridge = FakeBridge()
        bridge.connect_error = RuntimeError("Device was not found")
        link = self.link(bridge)
        self.assertFalse(await link.write_line("a\n"))
        self.assertIn("not found", link.last_error)
        self.assertIn("in 5 s", link.last_error)
        # waehrend der Pause kein neuer Versuch
        self.assertFalse(await link.write_line("b\n"))
        self.assertEqual(bridge.connects, 1)
        bridge.connect_error = None
        link._reopen_at = 0.0
        self.assertTrue(await link.write_line("c\n"))
        self.assertEqual(link.last_error, "")

    async def test_backoff_doubles_up_to_the_limit(self):
        bridge = FakeBridge()
        bridge.connect_error = RuntimeError("weg")
        link = self.link(bridge)
        delays = []
        for _ in range(6):
            link._reopen_at = 0.0
            await link.ensure_open()
            delays.append(link.last_error.rsplit("in ", 1)[1])
        self.assertEqual(delays, ["5 s)", "10 s)", "20 s)", "40 s)", "60 s)", "60 s)"])

    async def test_no_arduino_at_the_bridge(self):
        bridge = FakeBridge(usb=False)
        link = self.link(bridge)
        with mock.patch.object(ble_port, "USB_WAIT", 0.05):
            self.assertFalse(await link.write_line("a\n"))
        self.assertIn("kein Arduino", link.last_error)
        self.assertFalse(bridge.connected)

    async def test_write_error_closes_the_link(self):
        bridge = FakeBridge()
        link = self.link(bridge)
        self.assertTrue(await link.write_line("a\n"))
        bridge.write_error = RuntimeError("Not connected")
        self.assertFalse(await link.write_line("b\n"))
        self.assertEqual(link.last_error, "Schreibfehler: Not connected")
        self.assertFalse(link.connected)

    async def test_missing_bleak(self):
        link = SerialLink(SerialConfig(port="ble://" + ADDRESS))
        with mock.patch.object(ble_port, "BleakClient", None):
            with self.assertRaises(SerialUnavailable):
                await link.ensure_open()


if __name__ == "__main__":
    unittest.main()


class SlotTest(unittest.TestCase):
    def test_slot_in_address(self):
        self.assertEqual(ble_port.parse_address("ble://aa:bb:cc:dd:ee:01/2"), "AA:BB:CC:DD:EE:01/2")
        self.assertEqual(ble_port.parse_address("ble://aa:bb:cc:dd:ee:01/1"), "AA:BB:CC:DD:EE:01")
        for bad in ("ble://AA:BB:CC:DD:EE:01/3", "ble://AA:BB:CC:DD:EE:01/0", "ble://AA:BB:CC:DD:EE:01/x"):
            with self.assertRaises(ValueError):
                ble_port.parse_address(bad)
        self.assertEqual(ble_port.split_address("AA:BB:CC:DD:EE:01/2"), ("AA:BB:CC:DD:EE:01", 2))
        self.assertEqual(ble_port.split_address("AA:BB:CC:DD:EE:01"), ("AA:BB:CC:DD:EE:01", 1))

    def test_slot_uuids(self):
        self.assertEqual(ble_port.slot_uuids(1), (ble_port.UUID_RX, ble_port.UUID_TX, ble_port.UUID_CTRL))
        rx, tx, ctrl = ble_port.slot_uuids(2)
        self.assertEqual((rx[:8], tx[:8], ctrl[:8]), ("6e400102", "6e400103", "6e400110"))


class SharedConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_slot_2_uses_its_own_characteristics(self):
        bridge = FakeBridge(slot=2, baud=9600)
        port = ble_port.BlePort("AA:BB:CC:DD:EE:01/2", 57600, client_factory=bridge.factory)
        await port.open()
        self.addAsyncCleanup(port.aclose)
        self.assertEqual(bridge.address, "AA:BB:CC:DD:EE:01")
        self.assertEqual(bridge.ctrl, [b"BAUD 57600"])
        self.assertTrue(port.describe().startswith("BLE AA:BB:CC:DD:EE:01 Slot 2, USB"))
        port.write(b"x" * 5)
        await port.drain()
        self.assertEqual(bridge.rx, [b"x" * 5])

    async def test_slot_is_locked_while_open(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ble_port, "LOCK_DIR", tmp):
            first = ble_port.BlePort(ADDRESS, 57600, client_factory=FakeBridge().factory)
            await first.open()
            second = ble_port.BlePort(ADDRESS, 57600, client_factory=FakeBridge().factory)
            with self.assertRaises(ble_port.SlotBusy):
                await second.open()
            other_slot = ble_port.BlePort(ADDRESS + "/2", 57600, client_factory=FakeBridge(slot=2).factory)
            await other_slot.open()                   # anderer Slot: frei
            await first.aclose()
            await second.open()                       # nach dem Schliessen wieder frei
            await second.aclose()
            await other_slot.aclose()

    async def test_close_keeps_the_link_under_bluez(self):
        # der andere Slot nutzt dieselbe Verbindung: nur freigeben, nicht trennen
        bridge = FakeBridge()
        backend = mock.Mock(_mtu_size=23, _disconnect_monitor_event=asyncio.Event())
        backend._release_bus = mock.AsyncMock()
        bridge._backend = backend
        port = ble_port.BlePort(ADDRESS, 57600, client_factory=bridge.factory)
        await port.open()
        await port.aclose()
        self.assertTrue(bridge.connected)
        self.assertEqual(sorted(bridge.stopped), sorted(ble_port.slot_uuids(1)[1:]))
        self.assertTrue(backend._disconnect_monitor_event.is_set())
        backend._cleanup_all.assert_called_once()
        backend._release_bus.assert_awaited_once()
