"""Windows low-level hooks dispatched by Qt's main message pump."""
import ctypes as c
from ctypes import wintypes as w

user = c.WinDLL("user32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)
kernel.GetModuleHandleW.restype = w.HMODULE
TAG = 0x53434C41
HOOK = c.WINFUNCTYPE(c.c_ssize_t, c.c_int, w.WPARAM, w.LPARAM)
user.SetWindowsHookExW.argtypes = [c.c_int, HOOK, w.HINSTANCE, w.DWORD]
user.SetWindowsHookExW.restype = w.HANDLE
user.CallNextHookEx.argtypes = [w.HANDLE, c.c_int, w.WPARAM, w.LPARAM]
user.CallNextHookEx.restype = c.c_ssize_t
user.UnhookWindowsHookEx.argtypes = [w.HANDLE]
user.OpenInputDesktop.restype = w.HANDLE
user.GetForegroundWindow.restype = w.HWND
user.CloseDesktop.argtypes = [w.HANDLE]
user.GetUserObjectInformationW.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPDWORD]


class MouseHook(c.Structure):
    _fields_ = [("point", w.POINT), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class KeyHook(c.Structure):
    _fields_ = [("vk", w.DWORD), ("scan", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class Mouse(c.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class Key(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class Payload(c.Union):
    _fields_ = [("mouse", Mouse), ("keyboard", Key)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("payload", Payload)]


def post(payload):
    event = Input(isinstance(payload, Key), Payload(**(
        {"keyboard": payload} if isinstance(payload, Key) else {"mouse": payload})))
    if user.SendInput(1, c.byref(event), c.sizeof(event)) != 1:
        raise PermissionError


class Windows:
    mac = False

    def __init__(self):
        self.hooks = []
        self.pinned = False

    def available(self):
        # Never inject into the lock screen, UAC or a non-interactive desktop.
        handle = user.OpenInputDesktop(0, False, 1)
        if not handle:
            return False
        try:
            buf = c.create_unicode_buffer(256)
            size = w.DWORD()
            return bool(user.GetUserObjectInformationW(handle, 2, buf, c.sizeof(buf), c.byref(size))
                        and buf.value.lower() == "default")
        finally:
            user.CloseDesktop(handle)

    def start(self, capture, failed):
        if not self.available():
            raise PermissionError
        self.capture, self.failed = capture, failed
        self.callback = HOOK(self._callback)
        for kind in (13, 14):
            handle = user.SetWindowsHookExW(kind, self.callback, kernel.GetModuleHandleW(None), 0)
            if not handle:
                self.stop()
                raise PermissionError
            self.hooks.append(handle)

    def stop(self):
        for handle in self.hooks:
            try:
                user.UnhookWindowsHookEx(handle)
            except Exception:
                pass
        self.hooks.clear()
        if self.pinned:
            try:
                self.unpin(self.position())
            except Exception:
                self.pinned = False
                try:
                    user.ShowCursor(True)
                except Exception:
                    pass

    def _callback(self, code, msg, addr):
        try:
            if code == 0 and self._event(msg, addr):
                return 1
        except Exception:
            self.failed()
        return user.CallNextHookEx(None, code, msg, addr)

    def _event(self, msg, addr):
        if msg in (0x100, 0x101, 0x104, 0x105):
            data = KeyHook.from_address(addr)
            if not data.flags & 0x10:
                return self.capture("key", data.vk, msg in (0x100, 0x104))
            return False
        data = MouseHook.from_address(addr)
        if data.flags & 1:
            return False
        if msg == 0x200:
            x, y = self.position()
            a, b = data.point.x, data.point.y
            return self.capture("move", a, b, a - x, b - y)
        if msg in (0x20A, 0x20E):
            delta = round(c.c_short(data.data >> 16).value / 3)
            return self.capture("scroll", delta if msg == 0x20E else 0, delta if msg == 0x20A else 0)
        buttons = {0x201: 0, 0x202: 0, 0x204: 1, 0x205: 1, 0x207: 2, 0x208: 2}
        if msg in buttons:
            return self.capture("button", buttons[msg], msg in (0x201, 0x204, 0x207))
        return False

    def bounds(self):
        x, y, width, height = (user.GetSystemMetrics(i) for i in range(76, 80))
        return x, y, x + width - 1, y + height - 1

    def position(self):
        point = w.POINT()
        if not user.GetCursorPos(c.byref(point)):
            raise PermissionError
        return point.x, point.y

    def pin(self):
        l, t, r, b = self.bounds()
        self.move((l + r) // 2, (t + b) // 2)
        self.pinned = True
        user.ShowCursor(False)

    def unpin(self, point):
        if self.pinned:
            self.pinned = False
            user.ShowCursor(True)
            self.move(*point)

    def move(self, x, y):
        left, top, right, bottom = self.bounds()
        x = round((x - left) * 65535 / max(1, right - left))
        y = round((y - top) * 65535 / max(1, bottom - top))
        post(Mouse(x, y, 0, 0xC001, 0, TAG))

    def button(self, button, down):
        post(Mouse(0, 0, 0, (2 if down else 4) << (button * 2), 0, TAG))

    def scroll(self, dx, dy):
        for delta, flag in ((dx, 0x1000), (dy, 0x800)):
            if delta:
                post(Mouse(0, 0, delta * 3, flag, 0, TAG))

    def focus(self):
        return user.GetForegroundWindow()

    def paste(self):
        held = user.GetAsyncKeyState(17) & 0x8000
        if not held:
            self.key(162, True)
        try:
            self.key(86, True)
            self.key(86, False)
        finally:
            if not held:
                self.key(162, False)

    def key(self, key, down):
        extended = key in (91, 92, 163, 165, 111, 45, 46) or 33 <= key <= 40
        post(Key(key, user.MapVirtualKeyW(key, 0), int(extended) | (0 if down else 2), 0, TAG))
