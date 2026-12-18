"""Cross-platform LAN screen enumeration and raw BGRA frame capture."""
from __future__ import annotations

import ctypes as c
from dataclasses import dataclass
import logging
import sys
from typing import Optional

from .permission import CachedGrant

logger = logging.getLogger(__name__)


class ScreenPermissionError(PermissionError):
    """Raised when OS screen recording permission is missing."""


class ScreenLockedError(RuntimeError):
    """Raised when the desktop is locked or on a secure desktop (UAC/lock screen)."""


@dataclass(frozen=True)
class DisplayInfo:
    """Display geometry in the OS input coordinate space (points on macOS, virtual px on Windows)."""
    id: str
    name: str
    left: int
    top: int
    width: int
    height: int
    primary: bool = False

    @property
    def bounds(self) -> tuple[int, int, int, int]:
        return (
            self.left,
            self.top,
            self.left + max(1, self.width) - 1,
            self.top + max(1, self.height) - 1,
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name[:64],
            "left": int(self.left),
            "top": int(self.top),
            "width": int(self.width),
            "height": int(self.height),
            "primary": bool(self.primary),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DisplayInfo":
        if not isinstance(data, dict):
            raise ValueError("Invalid display info")
        did = data.get("id")
        name = data.get("name", "")
        left = data.get("left")
        top = data.get("top")
        width = data.get("width")
        height = data.get("height")
        primary = data.get("primary", False)
        if (
            not isinstance(did, str)
            or not 0 < len(did) <= 64
            or not isinstance(name, str)
            or type(primary) is not bool
            or not all(type(v) is int for v in (left, top, width, height))
            or not (-100_000 <= left <= 100_000 and -100_000 <= top <= 100_000)
            or not (64 <= width <= 32_768 and 64 <= height <= 32_768)
        ):
            raise ValueError("Invalid display geometry")
        safe_name = "".join(ch for ch in name[:64] if ch.isprintable())
        return cls(
            id=did,
            name=safe_name or did,
            left=left,
            top=top,
            width=width,
            height=height,
            primary=primary,
        )


@dataclass
class CapturedFrame:
    """Raw BGRA frame captured from one display."""
    width: int
    height: int
    stride: int
    data: bytes | bytearray | memoryview
    display: DisplayInfo


def has_screen_permission() -> bool:
    """Return False if macOS Screen Recording permission is not granted."""
    if sys.platform != "darwin":
        return True
    try:
        import Quartz as q
        return bool(q.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def request_screen_permission() -> bool:
    """Prompt macOS Screen Recording TCC dialog if never decided."""
    if sys.platform != "darwin":
        return True
    try:
        import Quartz as q
        return bool(q.CGRequestScreenCaptureAccess())
    except Exception:
        return False


def select_display(displays: list[DisplayInfo], display_id: str = "") -> Optional[DisplayInfo]:
    if not displays:
        return None
    if display_id:
        for d in displays:
            if d.id == display_id:
                return d
    for d in displays:
        if d.primary:
            return d
    return displays[0]


# ---------------------------------------------------------------------------
# macOS Quartz screen capture
# ---------------------------------------------------------------------------

def _list_displays_mac() -> list[DisplayInfo]:
    import Quartz as q

    err, ids, count = q.CGGetActiveDisplayList(32, None, None)
    if err != 0 or not count:
        return []
    result: list[DisplayInfo] = []
    for idx, did in enumerate(ids[:count]):
        rect = q.CGDisplayBounds(did)
        primary = bool(q.CGDisplayIsMain(did))
        w = max(1, int(round(rect.size.width)))
        h = max(1, int(round(rect.size.height)))
        result.append(
            DisplayInfo(
                id=str(int(did)),
                name=f"Display {idx + 1}",
                left=int(round(rect.origin.x)),
                top=int(round(rect.origin.y)),
                width=w,
                height=h,
                primary=primary,
            )
        )
    result.sort(key=lambda d: (not d.primary, d.left, d.top))
    return result


def _is_native_bgra_mac(cg_image) -> bool:
    import Quartz as q

    bpp = int(q.CGImageGetBitsPerPixel(cg_image))
    bpc = int(q.CGImageGetBitsPerComponent(cg_image))
    info = int(q.CGImageGetBitmapInfo(cg_image))
    if bpp != 32 or bpc != 8 or (info & int(q.kCGBitmapFloatComponents)):
        return False
    byte_order = info & int(q.kCGBitmapByteOrderMask)
    alpha_info = info & int(q.kCGBitmapAlphaInfoMask)
    return byte_order == int(q.kCGBitmapByteOrder32Little) and alpha_info in (
        int(q.kCGImageAlphaPremultipliedFirst),
        int(q.kCGImageAlphaFirst),
        int(q.kCGImageAlphaNoneSkipFirst),
    )


def _convert_cgimage_to_bgra_mac(cg_image, width: int, height: int) -> tuple[bytes, int]:
    import Quartz as q

    stride = width * 4
    buf = bytearray(stride * height)
    cs = q.CGColorSpaceCreateDeviceRGB()
    ctx = q.CGBitmapContextCreate(
        buf,
        width,
        height,
        8,
        stride,
        cs,
        int(q.kCGBitmapByteOrder32Little) | int(q.kCGImageAlphaPremultipliedFirst),
    )
    if ctx is None:
        raise RuntimeError("CGBitmapContextCreate failed")
    q.CGContextSetBlendMode(ctx, q.kCGBlendModeCopy)
    q.CGContextDrawImage(ctx, q.CGRectMake(0, 0, width, height), cg_image)
    return bytes(buf), stride


class MacScreenCapturer:
    """Capture a macOS display via Quartz CGDisplayCreateImage."""

    def __init__(self) -> None:
        self._screen_granted = CachedGrant(has_screen_permission)

    def list_displays(self) -> list[DisplayInfo]:
        return _list_displays_mac()

    def _check_session(self) -> None:
        import Quartz as q

        session = q.CGSessionCopyCurrentDictionary()
        if (
            not session
            or not session.get("kCGSSessionOnConsoleKey", True)
            or session.get("CGSSessionScreenIsLocked", False)
        ):
            raise ScreenLockedError("macOS session locked")
        if not self._screen_granted():
            raise ScreenPermissionError("Screen Recording permission required")

    def capture(self, display_id: str = "") -> CapturedFrame:
        import Quartz as q

        self._check_session()
        displays = self.list_displays()
        target = select_display(displays, display_id)
        if target is None:
            raise RuntimeError("No active display")
        cg_image = q.CGDisplayCreateImage(int(target.id))
        if cg_image is None:
            if not q.CGPreflightScreenCaptureAccess():
                raise ScreenPermissionError("Screen Recording permission required")
            raise RuntimeError("CGDisplayCreateImage failed")
        width = int(q.CGImageGetWidth(cg_image))
        height = int(q.CGImageGetHeight(cg_image))
        if width <= 0 or height <= 0:
            raise RuntimeError("Invalid CGImage dimensions")
        if _is_native_bgra_mac(cg_image):
            stride = int(q.CGImageGetBytesPerRow(cg_image))
            provider = q.CGImageGetDataProvider(cg_image)
            if provider is None or stride < width * 4:
                raise RuntimeError("Invalid CGImage buffer")
            cf_data = q.CGDataProviderCopyData(provider)
            if cf_data is None:
                raise RuntimeError("CGDataProviderCopyData failed")
            raw = bytes(cf_data)
            if len(raw) < stride * height:
                raise RuntimeError("Truncated CGImage buffer")
        else:
            raw, stride = _convert_cgimage_to_bgra_mac(cg_image, width, height)
        return CapturedFrame(width=width, height=height, stride=stride, data=raw, display=target)

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Windows GDI BitBlt screen capture (ctypes, zero extra dependencies)
# ---------------------------------------------------------------------------

_WIN32_CACHE = None


def _win32_apis():
    """Lazily initialize and cache Win32 user32/gdi32 function bindings."""
    global _WIN32_CACHE
    if _WIN32_CACHE is not None:
        return _WIN32_CACHE

    from ctypes import wintypes as w

    user = c.WinDLL("user32", use_last_error=True)
    gdi = c.WinDLL("gdi32", use_last_error=True)

    user.OpenInputDesktop.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    user.OpenInputDesktop.restype = w.HANDLE
    user.CloseDesktop.argtypes = [w.HANDLE]
    user.GetUserObjectInformationW.argtypes = [
        w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPDWORD,
    ]
    user.GetDC.argtypes = [w.HWND]
    user.GetDC.restype = w.HDC
    user.ReleaseDC.argtypes = [w.HWND, w.HDC]

    class MONITORINFOEXW(c.Structure):
        _fields_ = [
            ("cbSize", w.DWORD),
            ("rcMonitor", w.RECT),
            ("rcWork", w.RECT),
            ("dwFlags", w.DWORD),
            ("szDevice", w.WCHAR * 32),
        ]

    MONITORENUMPROC = c.WINFUNCTYPE(w.BOOL, w.HMONITOR, w.HDC, c.POINTER(w.RECT), w.LPARAM)
    user.EnumDisplayMonitors.argtypes = [w.HDC, c.POINTER(w.RECT), MONITORENUMPROC, w.LPARAM]
    user.EnumDisplayMonitors.restype = w.BOOL
    user.GetMonitorInfoW.argtypes = [w.HMONITOR, c.POINTER(MONITORINFOEXW)]
    user.GetMonitorInfoW.restype = w.BOOL

    class BITMAPINFOHEADER(c.Structure):
        _fields_ = [
            ("biSize", w.DWORD),
            ("biWidth", w.LONG),
            ("biHeight", w.LONG),
            ("biPlanes", w.WORD),
            ("biBitCount", w.WORD),
            ("biCompression", w.DWORD),
            ("biSizeImage", w.DWORD),
            ("biXPelsPerMeter", w.LONG),
            ("biYPelsPerMeter", w.LONG),
            ("biClrUsed", w.DWORD),
            ("biClrImportant", w.DWORD),
        ]

    gdi.CreateCompatibleDC.argtypes = [w.HDC]
    gdi.CreateCompatibleDC.restype = w.HDC
    gdi.CreateCompatibleBitmap.argtypes = [w.HDC, c.c_int, c.c_int]
    gdi.CreateCompatibleBitmap.restype = w.HBITMAP
    gdi.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
    gdi.SelectObject.restype = w.HGDIOBJ
    gdi.BitBlt.argtypes = [
        w.HDC, c.c_int, c.c_int, c.c_int, c.c_int,
        w.HDC, c.c_int, c.c_int, w.DWORD,
    ]
    gdi.BitBlt.restype = w.BOOL
    gdi.DeleteObject.argtypes = [w.HGDIOBJ]
    gdi.DeleteDC.argtypes = [w.HDC]
    gdi.GetDIBits.argtypes = [
        w.HDC, w.HBITMAP, w.UINT, w.UINT,
        w.LPVOID, c.POINTER(BITMAPINFOHEADER), w.UINT,
    ]
    gdi.GetDIBits.restype = c.c_int

    _WIN32_CACHE = (user, gdi, MONITORINFOEXW, MONITORENUMPROC, BITMAPINFOHEADER)
    return _WIN32_CACHE


def _windows_desktop_available() -> bool:
    from ctypes import wintypes as w

    user = _win32_apis()[0]
    handle = user.OpenInputDesktop(0, False, 1)
    if not handle:
        return False
    try:
        buf = c.create_unicode_buffer(256)
        size = w.DWORD()
        return bool(
            user.GetUserObjectInformationW(handle, 2, buf, c.sizeof(buf), c.byref(size))
            and buf.value.lower() == "default"
        )
    finally:
        user.CloseDesktop(handle)


def _list_displays_windows() -> list[DisplayInfo]:
    user, _, MONITORINFOEXW, MONITORENUMPROC, _ = _win32_apis()
    found: list[DisplayInfo] = []

    def _cb(hmon, _hdc, _lprect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = c.sizeof(MONITORINFOEXW)
        if user.GetMonitorInfoW(hmon, c.byref(info)):
            r = info.rcMonitor
            w_px = max(1, int(r.right - r.left))
            h_px = max(1, int(r.bottom - r.top))
            primary = bool(info.dwFlags & 1)
            dev = info.szDevice or f"DISPLAY{len(found) + 1}"
            found.append(
                DisplayInfo(
                    id=dev,
                    name=f"Display {len(found) + 1}",
                    left=int(r.left),
                    top=int(r.top),
                    width=w_px,
                    height=h_px,
                    primary=primary,
                )
            )
        return True

    user.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
    found.sort(key=lambda d: (not d.primary, d.left, d.top))
    return found


class WindowsScreenCapturer:
    """Reusable Win32 GDI BitBlt capturer for a single display."""

    SRCCOPY = 0x00CC0020
    CAPTUREBLT = 0x40000000
    DIB_RGB_COLORS = 0

    def __init__(self) -> None:
        self._user, self._gdi, _, _, self._BITMAPINFOHEADER = _win32_apis()
        self._screen_dc = None
        self._mem_dc = None
        self._bitmap = None
        self._old_obj = None
        self._buf = None
        self._size: tuple[int, int] = (0, 0)

    def list_displays(self) -> list[DisplayInfo]:
        return _list_displays_windows()

    def _ensure_surface(self, screen_dc, width: int, height: int) -> None:
        if self._size == (width, height) and self._mem_dc and self._bitmap:
            return
        self.close()
        mem_dc = self._gdi.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            raise RuntimeError("CreateCompatibleDC failed")
        bitmap = self._gdi.CreateCompatibleBitmap(screen_dc, width, height)
        if not bitmap:
            self._gdi.DeleteDC(mem_dc)
            raise RuntimeError("CreateCompatibleBitmap failed")
        old_obj = self._gdi.SelectObject(mem_dc, bitmap)
        # Win32 HGDI_ERROR is (HGDIOBJ)-1 (all bits set)
        if not old_obj or old_obj in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            self._gdi.DeleteObject(bitmap)
            self._gdi.DeleteDC(mem_dc)
            raise RuntimeError("SelectObject failed")
        self._mem_dc = mem_dc
        self._bitmap = bitmap
        self._old_obj = old_obj
        self._buf = (c.c_ubyte * (width * height * 4))()
        self._size = (width, height)

    def capture(self, display_id: str = "") -> CapturedFrame:
        if not _windows_desktop_available():
            self.close()
            raise ScreenLockedError("Windows desktop locked or UAC active")
        displays = self.list_displays()
        target = select_display(displays, display_id)
        if target is None:
            raise RuntimeError("No active display")
        w, h = target.width, target.height
        user = getattr(self, "_user", None)
        if user is not None:
            screen_dc = user.GetDC(None)
            if not screen_dc:
                raise RuntimeError("GetDC failed")
            try:
                self._ensure_surface(screen_dc, w, h)
                ok = self._gdi.BitBlt(
                    self._mem_dc, 0, 0, w, h,
                    screen_dc, target.left, target.top,
                    self.SRCCOPY | self.CAPTUREBLT,
                )
            finally:
                user.ReleaseDC(None, screen_dc)
        else:
            self._ensure_surface(w, h)
            ok = self._gdi.BitBlt(
                self._mem_dc, 0, 0, w, h,
                self._screen_dc, target.left, target.top,
                self.SRCCOPY | self.CAPTUREBLT,
            )
        if not ok:
            self.close()
            raise RuntimeError("BitBlt failed")
        bmi = self._BITMAPINFOHEADER()
        bmi.biSize = c.sizeof(self._BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down BGRA
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        # Win32 GetDIBits requires the bitmap not to be selected into a DC.
        self._gdi.SelectObject(self._mem_dc, self._old_obj)
        try:
            lines = self._gdi.GetDIBits(
                self._mem_dc, self._bitmap, 0, h,
                self._buf, c.byref(bmi), self.DIB_RGB_COLORS,
            )
        finally:
            self._gdi.SelectObject(self._mem_dc, self._bitmap)
        if lines != h:
            self.close()
            raise RuntimeError("GetDIBits failed")
        return CapturedFrame(
            width=w,
            height=h,
            stride=w * 4,
            data=bytes(self._buf),
            display=target,
        )

    def close(self) -> None:
        if self._mem_dc and self._old_obj:
            self._gdi.SelectObject(self._mem_dc, self._old_obj)
            self._old_obj = None
        if self._bitmap:
            self._gdi.DeleteObject(self._bitmap)
            self._bitmap = None
        if self._mem_dc:
            self._gdi.DeleteDC(self._mem_dc)
            self._mem_dc = None
        if self._screen_dc:
            self._user.ReleaseDC(None, self._screen_dc)
            self._screen_dc = None
        self._buf = None
        self._size = (0, 0)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def list_displays() -> list[DisplayInfo]:
    if sys.platform == "darwin":
        return _list_displays_mac()
    if sys.platform == "win32":
        return _list_displays_windows()
    return []


def create_capturer():
    if sys.platform == "darwin":
        return MacScreenCapturer()
    if sys.platform == "win32":
        return WindowsScreenCapturer()
    raise RuntimeError("Unsupported platform")
