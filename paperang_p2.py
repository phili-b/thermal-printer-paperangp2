# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "bleak>=0.22",
#   "numpy>=1.26",
#   "pillow>=10.0",
# ]
# ///
"""Paperang P2 thermal printer client supporting both USB (Windows USBPRINT) and Bluetooth LE.

Usage:
    uv run paperang_p2.py info
    uv run paperang_p2.py --transport usb info
    uv run paperang_p2.py --transport ble info
    uv run paperang_p2.py image photo.jpg --dither atkinson --gamma 1.22
    uv run paperang_p2.py text "Hello, Paperang P2!" --font-size 36 --center --border
    uv run paperang_p2.py feed --lines 120
"""

from __future__ import annotations

import abc
import argparse
import asyncio
import ctypes
import struct
import sys
import textwrap
import zlib
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

import numpy as np
from bleak import BleakClient, BleakScanner
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

# ---------------------------------------------------------------------------
# Protocol constants & framing
# ---------------------------------------------------------------------------

WIDTH_PX = 576  # Paperang P2: 300 DPI, 576 px wide (72 bytes/row)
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


def make_packet(op: int, data: bytes, crc_key: int, idx: int = 0) -> bytes:
    crc = zlib.crc32(data, crc_key) & 0xFFFFFFFF
    return (
        struct.pack("<BBBH", 0x02, op, idx & 0xFF, len(data)) + data + struct.pack("<IB", crc, 0x03)
    )


def parse_packets(raw: bytes) -> list[Packet]:
    """Extract all complete 0x02..0x03 frames from a byte buffer."""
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


# ---------------------------------------------------------------------------
# Transports (USB & BLE)
# ---------------------------------------------------------------------------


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


# --- Windows USBPRINT transport ---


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
    0x28D78FAD, 0x5A12, 0x11D1, (ctypes.c_ubyte * 8)(0xAE, 0x5B, 0x00, 0x00, 0xF8, 0x03, 0xA8, 0xC2)
)


def find_paperang_usb_path() -> str | None:
    """Return the Windows USBPRINT device interface path for Paperang P2, or None."""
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
    rows_per_packet = 12  # 864 bytes; Paperang P2 rejects payloads > ~1024B with error 0x02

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


# --- Bluetooth LE transport ---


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
        # Drain stale notifications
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


# ---------------------------------------------------------------------------
# High-level Paperang P2 client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrinterInfo:
    transport: str
    model: str
    serial: str
    firmware: str
    battery_pct: int | None
    density_pct: int | None
    status_hex: str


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
            Op.SET_CRC_KEY, struct.pack("<I", self._key_seed), STD_CRC_KEY, idx=self._next_idx()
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
        percent = max(0, min(100, percent))
        pkt = make_packet(Op.SET_DENSITY, bytes([percent]), self._active_key, idx=self._next_idx())
        await self.transport.request(pkt, expect_op=Op.SET_DENSITY, timeout=1.5)

    async def feed(self, lines: int = 120) -> None:
        pkt = make_packet(
            Op.FEED_LINE, struct.pack("<H", max(1, lines)), self._active_key, idx=self._next_idx()
        )
        await self.transport.request(pkt, expect_op=Op.FEED_LINE, timeout=2.5)

    async def print_raster(self, raster: bytes, feed_lines: int = 120) -> None:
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


# ---------------------------------------------------------------------------
# Image & text rendering
# ---------------------------------------------------------------------------


def atkinson_dither(gray: np.ndarray) -> np.ndarray:
    """Atkinson dithering on float32 2D array in [0, 255]. Returns uint8 (0=black, 255=white)."""
    h, w = gray.shape
    buf = gray.astype(np.float32).copy()
    out = np.zeros((h, w), dtype=np.uint8)
    for y in range(h):
        row = buf[y]
        for x in range(w):
            old = row[x]
            new = 255.0 if old >= 128.0 else 0.0
            out[y, x] = 255 if new > 0 else 0
            err = (old - new) / 8.0
            if x + 1 < w:
                row[x + 1] += err
            if x + 2 < w:
                row[x + 2] += err
            if y + 1 < h:
                if x - 1 >= 0:
                    buf[y + 1, x - 1] += err
                buf[y + 1, x] += err
                if x + 1 < w:
                    buf[y + 1, x + 1] += err
            if y + 2 < h:
                buf[y + 2, x] += err
    return out


def image_to_raster(
    img: Image.Image,
    *,
    dither: str = "atkinson",
    gamma: float = 1.22,
    contrast: float = 1.10,
    sharpness: float = 1.35,
    preview_path: Path | None = None,
) -> tuple[bytes, int]:
    """Convert any PIL Image into 576px-wide Paperang P2 raster bytes (1=black, MSB first)."""
    gray = img.convert("L")
    new_h = max(1, int(round(gray.height * (WIDTH_PX / gray.width))))
    gray = gray.resize((WIDTH_PX, new_h), Image.Resampling.LANCZOS)

    if dither != "threshold":
        gray = ImageOps.autocontrast(gray, cutoff=1)
        if sharpness != 1.0:
            gray = ImageEnhance.Sharpness(gray).enhance(sharpness)
        if contrast != 1.0:
            gray = ImageEnhance.Contrast(gray).enhance(contrast)

    arr = np.asarray(gray, dtype=np.float32) / 255.0
    if gamma != 1.0:
        arr = np.power(np.clip(arr, 0.0, 1.0), 1.0 / gamma)
    arr *= 255.0

    if dither == "atkinson":
        bw = atkinson_dither(arr)
    elif dither == "floyd":
        pil_bw = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="L").convert("1")
        bw = np.asarray(pil_bw, dtype=np.uint8) * 255
    elif dither == "threshold":
        bw = np.where(arr >= 128.0, 255, 0).astype(np.uint8)
    else:
        raise ValueError(f"Unknown dither mode: {dither!r}")

    if preview_path is not None:
        Image.fromarray(bw, mode="L").save(preview_path)

    black_bits = (bw == 0).astype(np.uint8)
    packed = np.packbits(black_bits, axis=1, bitorder="big")
    return packed.tobytes(), new_h


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/consolab.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/seguibd.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/consola.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def render_text_image(
    text: str,
    *,
    font_size: int = 32,
    bold: bool = False,
    center: bool = False,
    border: bool = False,
) -> Image.Image:
    font = _load_font(font_size, bold=bold)
    pad = 24 if border else 12
    max_w = WIDTH_PX - 2 * pad

    # Approximate character wrap based on average character width
    sample_w = max(1, font.getlength("M") if hasattr(font, "getlength") else font_size * 0.6)
    cols = max(8, int(max_w / sample_w))

    lines: list[str] = []
    for para in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(para, width=cols) or [""])

    line_h = int(font_size * 1.35)
    height = max(60, 2 * pad + line_h * len(lines))
    img = Image.new("1", (WIDTH_PX, height), 1)
    draw = ImageDraw.Draw(img)

    if border:
        draw.rectangle([6, 6, WIDTH_PX - 7, height - 7], outline=0, width=4)

    y = pad
    for line in lines:
        if center:
            draw.text((WIDTH_PX // 2, y + line_h // 2), line, fill=0, font=font, anchor="mm")
        else:
            draw.text((pad, y), line, fill=0, font=font)
        y += line_h
    return img


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Paperang P2 thermal printer CLI (USB + Bluetooth LE)")
    p.add_argument(
        "-t",
        "--transport",
        choices=["auto", "usb", "ble"],
        default="auto",
        help="Connection transport (default: auto = USB if plugged in, else BLE)",
    )
    p.add_argument("--ble-address", default=None, help="Explicit BLE MAC address (skips BLE scan)")
    p.add_argument("--density", type=int, default=None, help="Set print heat density (0-100)")

    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="Query printer model, serial, firmware, battery, and density")

    p_img = sub.add_parser("image", help="Print an image file")
    p_img.add_argument("path", type=Path, help="Path to image file")
    p_img.add_argument("--dither", choices=["atkinson", "floyd", "threshold"], default="atkinson")
    p_img.add_argument(
        "--gamma", type=float, default=1.22, help="Midtone gamma lift (default: 1.22)"
    )
    p_img.add_argument("--contrast", type=float, default=1.10)
    p_img.add_argument("--sharpness", type=float, default=1.35)
    p_img.add_argument("--feed", type=int, default=140, help="Lines to feed after printing")
    p_img.add_argument("--preview", type=Path, default=None, help="Save 1-bit dithered preview PNG")
    p_img.add_argument("--dry-run", action="store_true", help="Render/dither only without printing")

    p_txt = sub.add_parser("text", help="Print text")
    p_txt.add_argument("text", help="Text to print (use \\n for newlines)")
    p_txt.add_argument("--font-size", type=int, default=32)
    p_txt.add_argument("--bold", action="store_true")
    p_txt.add_argument("--center", action="store_true")
    p_txt.add_argument("--border", action="store_true")
    p_txt.add_argument("--feed", type=int, default=120)

    p_feed = sub.add_parser("feed", help="Feed blank paper")
    p_feed.add_argument("--lines", type=int, default=120)

    return p


async def run_cli(args: argparse.Namespace) -> None:
    if args.cmd == "image":
        img = Image.open(args.path)
        raster, height = image_to_raster(
            img,
            dither=args.dither,
            gamma=args.gamma,
            contrast=args.contrast,
            sharpness=args.sharpness,
            preview_path=args.preview,
        )
        if args.dry_run:
            print(f"Dry run: {WIDTH_PX}x{height} ({len(raster)} bytes)")
            return

        async with PaperangP2.create(args.transport, ble_address=args.ble_address) as printer:
            if args.density is not None:
                await printer.set_density(args.density)
            await printer.print_raster(raster, feed_lines=args.feed)
            print(
                f"Printed {args.path.name} ({WIDTH_PX}x{height}) "
                f"via {printer.transport.name.upper()}"
            )
        return

    async with PaperangP2.create(args.transport, ble_address=args.ble_address) as printer:
        if args.density is not None:
            await printer.set_density(args.density)

        if args.cmd == "info":
            info = await printer.get_info()
            print(f"Transport : {info.transport.upper()}")
            print(f"Model     : {info.model}")
            print(f"Serial    : {info.serial}")
            print(f"Firmware  : {info.firmware}")
            print(f"Battery   : {info.battery_pct}%")
            print(f"Density   : {info.density_pct}%")
            print(f"Status    : 0x{info.status_hex}")
        elif args.cmd == "text":
            img = render_text_image(
                args.text.replace("\\n", "\n"),
                font_size=args.font_size,
                bold=args.bold,
                center=args.center,
                border=args.border,
            )
            raster, height = image_to_raster(
                img, dither="threshold", gamma=1.0, contrast=1.0, sharpness=1.0
            )
            await printer.print_raster(raster, feed_lines=args.feed)
            print(f"Printed text ({WIDTH_PX}x{height}) via {printer.transport.name.upper()}")
        elif args.cmd == "feed":
            await printer.feed(args.lines)
            print(f"Fed {args.lines} lines via {printer.transport.name.upper()}")


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(run_cli(args))


if __name__ == "__main__":
    main()
