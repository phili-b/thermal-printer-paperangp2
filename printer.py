"""Paperang P2 transport layer (Windows USBPRINT + Bluetooth LE) and protocol client."""

from __future__ import annotations

import abc
import asyncio
import ctypes
import struct
import sys
import zlib
from ctypes import wintypes
from dataclasses import asdict, dataclass
from enum import IntEnum

from bleak import BleakClient, BleakScanner

WIDTH_PX = 576
BYTES_PER_ROW = WIDTH_PX // 8

STD_CRC_KEY = 0x35769521
DEFAULT_KEY_SEED = 0x11111111

USB_VID_PID_SUBSTR = "vid_4348&pid_5584"
BLE_DEFAULT_NAME = "Paperang_P2"
BLE_NOTIFY_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
BLE_WRITE_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"
BLE_FLOW_UUID = "0000ff03-0000-1000-8000-00805f9b34fb"


class Op(IntEnum):
    PRINT_DATA = 0
    GET_VERSION = 4
    SENT_VERSION = 5
    GET_MODEL = 6
    SENT_MODEL = 7
    GET_SN = 10
    SENT_SN = 11
    GET_STATUS = 12
    SENT_STATUS = 13
    GET_BATTERY = 16
    SENT_BATTERY = 17
    SET_CRC_KEY = 24
    SET_DENSITY = 25
    FEED_LINE = 26
    GET_DENSITY = 28
    SENT_DENSITY = 29


@dataclass(frozen=True)
class Packet:
    op: int
    idx: int
    payload: bytes


@dataclass(frozen=True)
class PrinterInfo:
    transport: str
    model: str
    serial: str
    firmware: str
    battery_pct: int | None
    density_pct: int | None
    status_hex: str

    def to_dict(self) -> dict:
        return asdict(self)


def make_packet(op: int, data: bytes, crc_key: int, idx: int = 0) -> bytes:
    crc = zlib.crc32(data, crc_key) & 0xFFFFFFFF
    return (
        struct.pack("<BBBH", 0x02, op, idx & 0xFF, len(data)) + data + struct.pack("<IB", crc, 0x03)
    )


def parse_packets(raw: bytes) -> list[Packet]:
    packets: list[Packet] = []
    pos = 0
    n = len(raw)
    while pos + 10 <= n:
        if raw[pos] != 0x02:
            pos += 1
            continue
        op, idx, length = struct.unpack_from("<BBH", raw, pos + 1)
        end = pos + 5 + length + 5
        if end > n or raw[end - 1] != 0x03:
            pos += 1
            continue
        payload = raw[pos + 5 : pos + 5 + length]
        packets.append(Packet(op=op, idx=idx, payload=payload))
        pos = end
    return packets


class Transport(abc.ABC):
    name: str
    rows_per_packet: int

    @abc.abstractmethod
    async def open(self) -> None: ...

    @abc.abstractmethod
    async def close(self) -> None: ...

    @abc.abstractmethod
    async def write(self, data: bytes) -> None: ...

    @abc.abstractmethod
    async def request(
        self, data: bytes, expect_op: int | None = None, timeout: float = 2.0
    ) -> Packet | None: ...


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


_GUID_DEVINTERFACE_USBPRINT = _GUID(
    0x28D78FAD,
    0x5A12,
    0x11D1,
    (ctypes.c_ubyte * 8)(0xAE, 0x5B, 0x00, 0x00, 0xF8, 0x03, 0xA8, 0xC2),
)


def find_paperang_usb_path() -> str | None:
    if sys.platform != "win32":
        return None
    setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)
    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    invalid = ctypes.c_void_p(-1).value
    h = setupapi.SetupDiGetClassDevsW(ctypes.byref(_GUID_DEVINTERFACE_USBPRINT), None, None, 0x12)
    if h == invalid:
        return None
    try:
        idx = 0
        cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        while True:
            did = _SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(did)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                h, None, ctypes.byref(_GUID_DEVINTERFACE_USBPRINT), idx, ctypes.byref(did)
            ):
                break
            req = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                h, ctypes.byref(did), None, 0, ctypes.byref(req), None
            )
            buf = ctypes.create_string_buffer(req.value)
            struct.pack_into("<I", buf, 0, cb_size)
            if setupapi.SetupDiGetDeviceInterfaceDetailW(
                h, ctypes.byref(did), buf, req.value, None, None
            ):
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                if USB_VID_PID_SUBSTR in path.lower():
                    return path
            idx += 1
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(h)
    return None


class UsbTransport(Transport):
    name = "usb"
    rows_per_packet = 12  # 864 B (P2 rejects payloads > ~1024 B)

    def __init__(self, device_path: str | None = None) -> None:
        self._path = device_path
        self._handle: int | None = None
        self._k32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        self._k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self._k32.CreateFileW.restype = wintypes.HANDLE
        self._k32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self._k32.WriteFile.restype = wintypes.BOOL
        self._k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self._k32.ReadFile.restype = wintypes.BOOL
        self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32.CloseHandle.restype = wintypes.BOOL

    async def open(self) -> None:
        path = self._path or find_paperang_usb_path()
        if not path:
            raise RuntimeError("Paperang P2 not found on USB (VID_4348&PID_5584).")
        self._path = path
        h = self._k32.CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
        if h == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), f"Failed to open USB printer at {path}")
        self._handle = h

    async def close(self) -> None:
        if self._handle is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None

    def _write_sync(self, data: bytes) -> None:
        assert self._handle is not None
        written = wintypes.DWORD(0)
        if not self._k32.WriteFile(self._handle, data, len(data), ctypes.byref(written), None):
            raise OSError(ctypes.get_last_error(), "USB WriteFile failed")
        if written.value != len(data):
            raise OSError(f"Short USB write: {written.value}/{len(data)}")

    def _read_sync(self, size: int = 256) -> bytes:
        assert self._handle is not None
        buf = ctypes.create_string_buffer(size)
        read = wintypes.DWORD(0)
        if not self._k32.ReadFile(self._handle, buf, size, ctypes.byref(read), None):
            return b""
        return buf.raw[: read.value]

    async def write(self, data: bytes) -> None:
        await asyncio.to_thread(self._write_sync, data)
        await asyncio.sleep(0.04)

    async def request(
        self, data: bytes, expect_op: int | None = None, timeout: float = 2.0
    ) -> Packet | None:
        await asyncio.to_thread(self._write_sync, data)
        deadline = asyncio.get_running_loop().time() + timeout
        buf = bytearray()
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
            chunk = await asyncio.to_thread(self._read_sync)
            if chunk:
                buf.extend(chunk)
                for pkt in parse_packets(bytes(buf)):
                    if expect_op is None or pkt.op == expect_op:
                        return pkt
        return None


class BleTransport(Transport):
    name = "ble"
    rows_per_packet = 12

    def __init__(self, address: str | None = None, scan_timeout: float = 6.0) -> None:
        self._address = address
        self._scan_timeout = scan_timeout
        self._client: BleakClient | None = None
        self._credits = 0
        self._chunk_size = 100
        self._credit_event = asyncio.Event()
        self._rx_queue: asyncio.Queue[Packet] = asyncio.Queue()

    async def _discover_address(self) -> str:
        devices = await BleakScanner.discover(timeout=self._scan_timeout)
        for dev in devices:
            if dev.name and BLE_DEFAULT_NAME.lower() in dev.name.lower():
                return dev.address
        raise RuntimeError(f"Paperang P2 not found via BLE scan ({self._scan_timeout}s).")

    async def open(self) -> None:
        addr = self._address or await self._discover_address()
        self._address = addr
        self._client = BleakClient(addr, timeout=15.0)
        await self._client.connect()

        def on_notify(_sender: object, data: bytearray) -> None:
            for pkt in parse_packets(bytes(data)):
                self._rx_queue.put_nowait(pkt)

        def on_flow(_sender: object, data: bytearray) -> None:
            b = bytes(data)
            if len(b) >= 2 and b[0] == 0x01:
                self._credits += b[1]
                if self._credits > 0:
                    self._credit_event.set()
            elif len(b) >= 3 and b[0] == 0x02:
                self._chunk_size = struct.unpack("<H", b[1:3])[0]

        await self._client.start_notify(BLE_NOTIFY_UUID, on_notify)
        await self._client.start_notify(BLE_FLOW_UUID, on_flow)
        await asyncio.sleep(0.25)
        if self._credits == 0:
            self._credits = 4
            self._credit_event.set()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.disconnect()
            self._client = None

    async def write(self, data: bytes) -> None:
        assert self._client is not None
        max_chunk = min(self._chunk_size, max(20, self._client.mtu_size - 3))
        for off in range(0, len(data), max_chunk):
            while self._credits <= 0:
                self._credit_event.clear()
                await asyncio.wait_for(self._credit_event.wait(), timeout=10.0)
            self._credits -= 1
            await self._client.write_gatt_char(
                BLE_WRITE_UUID, data[off : off + max_chunk], response=False
            )

    async def request(
        self, data: bytes, expect_op: int | None = None, timeout: float = 2.0
    ) -> Packet | None:
        while not self._rx_queue.empty():
            self._rx_queue.get_nowait()
        await self.write(data)
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            try:
                pkt = await asyncio.wait_for(self._rx_queue.get(), timeout=remaining)
            except TimeoutError:
                return None
            if expect_op is None or pkt.op == expect_op:
                return pkt


class PaperangP2:
    def __init__(self, transport: Transport, key_seed: int = DEFAULT_KEY_SEED) -> None:
        self.transport = transport
        self._key_seed = key_seed
        self._active_key = STD_CRC_KEY ^ key_seed
        self._idx = 0

    @classmethod
    def create(cls, mode: str = "auto", ble_address: str | None = None) -> PaperangP2:
        if mode == "usb":
            return cls(UsbTransport())
        if mode == "ble":
            return cls(BleTransport(address=ble_address))
        if mode == "auto":
            usb_path = find_paperang_usb_path()
            if usb_path:
                return cls(UsbTransport(usb_path))
            return cls(BleTransport(address=ble_address))
        raise ValueError(f"Unknown transport mode: {mode!r}")

    def _next_idx(self) -> int:
        idx = self._idx
        self._idx = (self._idx + 1) & 0xFF
        return idx

    async def __aenter__(self) -> PaperangP2:
        await self.transport.open()
        await self.handshake()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.transport.close()

    async def handshake(self) -> None:
        pkt = make_packet(
            Op.SET_CRC_KEY,
            struct.pack("<I", self._key_seed),
            STD_CRC_KEY,
            idx=self._next_idx(),
        )
        reply = await self.transport.request(pkt, expect_op=Op.SET_CRC_KEY, timeout=2.0)
        if reply is None or reply.payload != b"\x00":
            raise RuntimeError(f"CRC key handshake failed: reply={reply}")

    async def get_info(self) -> PrinterInfo:
        async def query(req_op: Op, resp_op: Op) -> bytes:
            pkt = make_packet(req_op, b"\x01", self._active_key, idx=self._next_idx())
            reply = await self.transport.request(pkt, expect_op=resp_op, timeout=2.0)
            return reply.payload if reply else b""

        ver_b = await query(Op.GET_VERSION, Op.SENT_VERSION)
        mod_b = await query(Op.GET_MODEL, Op.SENT_MODEL)
        sn_b = await query(Op.GET_SN, Op.SENT_SN)
        bat_b = await query(Op.GET_BATTERY, Op.SENT_BATTERY)
        den_b = await query(Op.GET_DENSITY, Op.SENT_DENSITY)
        st_b = await query(Op.GET_STATUS, Op.SENT_STATUS)

        firmware = ".".join(str(x) for x in reversed(ver_b)) if ver_b else "unknown"
        return PrinterInfo(
            transport=self.transport.name,
            model=mod_b.decode("ascii", errors="replace") or "unknown",
            serial=sn_b.decode("ascii", errors="replace") or "unknown",
            firmware=firmware,
            battery_pct=bat_b[0] if bat_b else None,
            density_pct=den_b[0] if den_b else None,
            status_hex=st_b.hex() or "unknown",
        )

    async def set_density(self, percent: int) -> None:
        percent = max(0, min(100, int(percent)))
        pkt = make_packet(Op.SET_DENSITY, bytes([percent]), self._active_key, idx=self._next_idx())
        await self.transport.request(pkt, expect_op=Op.SET_DENSITY, timeout=1.5)

    async def feed(self, lines: int = 120) -> None:
        pkt = make_packet(
            Op.FEED_LINE,
            struct.pack("<H", max(1, int(lines))),
            self._active_key,
            idx=self._next_idx(),
        )
        await self.transport.request(pkt, expect_op=Op.FEED_LINE, timeout=2.5)

    async def print_raster(
        self,
        raster: bytes,
        feed_lines: int = 120,
        density: int | None = None,
    ) -> None:
        if density is not None:
            await self.set_density(density)
        bytes_per_pkt = self.transport.rows_per_packet * BYTES_PER_ROW
        for off in range(0, len(raster), bytes_per_pkt):
            pkt = make_packet(
                Op.PRINT_DATA,
                raster[off : off + bytes_per_pkt],
                self._active_key,
                idx=self._next_idx(),
            )
            await self.transport.write(pkt)
        if feed_lines > 0:
            await self.feed(feed_lines)
        await asyncio.sleep(0.5 if self.transport.name == "usb" else 1.5)

    async def print_density_bands(
        self, bands: list[tuple[int, bytes]], feed_lines: int = 120
    ) -> None:
        """Print multiple raster bands each at its own heat density (e.g., calibration ramp)."""
        bytes_per_pkt = self.transport.rows_per_packet * BYTES_PER_ROW
        for density, raster in bands:
            await self.set_density(density)
            for off in range(0, len(raster), bytes_per_pkt):
                pkt = make_packet(
                    Op.PRINT_DATA,
                    raster[off : off + bytes_per_pkt],
                    self._active_key,
                    idx=self._next_idx(),
                )
                await self.transport.write(pkt)
        if feed_lines > 0:
            await self.feed(feed_lines)
        await asyncio.sleep(0.5 if self.transport.name == "usb" else 1.5)
