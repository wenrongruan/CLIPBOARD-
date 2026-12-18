"""Quartz tap on the main run loop. Do not convert events to NSEvent on a worker."""
import time

import Quartz as q

from .permission import CachedGrant

TAG = 0x53434C41
# macOS hardware key code -> platform-neutral Windows virtual key.
VK = dict(enumerate([
    65, 83, 68, 70, 72, 71, 90, 88, 67, 86, 226, 66, 81, 87, 69, 82,
    89, 84, 49, 50, 51, 52, 54, 53, 187, 57, 55, 189, 56, 48, 221, 79,
    85, 219, 73, 80, 13, 76, 74, 222, 75, 186, 220, 188, 191, 78, 77,
    190, 9, 32, 192, 8, 0, 27, 92, 91, 160, 20, 164, 162, 161, 165, 163,
]))
VK.update({65: 110, 67: 106, 69: 107, 71: 144, 75: 111, 76: 13, 78: 109,
           82: 96, 83: 97, 84: 98, 85: 99, 86: 100, 87: 101, 88: 102,
           89: 103, 91: 104, 92: 105, 114: 45, 115: 36, 116: 33, 117: 46,
           119: 35, 121: 34, 123: 37, 124: 39, 125: 40, 126: 38})
VK.update({code: 112 + i for i, code in enumerate(
    [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111, 105, 107, 113])})
HARDWARE = {v: k for k, v in VK.items() if v}
HARDWARE[13] = 36
FLAGS = {91: q.kCGEventFlagMaskCommand, 92: q.kCGEventFlagMaskCommand,
         162: q.kCGEventFlagMaskControl, 163: q.kCGEventFlagMaskControl,
         160: q.kCGEventFlagMaskShift, 161: q.kCGEventFlagMaskShift,
         164: q.kCGEventFlagMaskAlternate, 165: q.kCGEventFlagMaskAlternate,
         20: q.kCGEventFlagMaskAlphaShift}
# NX_DEVICE*KEYMASK in IOKit/hidsystem/IOLLEvent.h. The high bits in
# FLAGS alone stay set when just one of the two physical keys is released.
SIDE_FLAGS = {162: 0x01, 163: 0x2000, 160: 0x02, 161: 0x04,
              91: 0x08, 92: 0x10, 164: 0x20, 165: 0x40}
DOWN = [q.kCGEventLeftMouseDown, q.kCGEventRightMouseDown, q.kCGEventOtherMouseDown]
UP = [q.kCGEventLeftMouseUp, q.kCGEventRightMouseUp, q.kCGEventOtherMouseUp]
DRAG = [q.kCGEventLeftMouseDragged, q.kCGEventRightMouseDragged, q.kCGEventOtherMouseDragged]
KEYS = [q.kCGEventKeyDown, q.kCGEventKeyUp, q.kCGEventFlagsChanged]
MOVE = [q.kCGEventMouseMoved, *DRAG]


class Mac:
    mac = True

    def __init__(self):
        self.tap = None
        self.pinned = False
        self.buttons = set()
        self.mods = set()
        self.physical_mods = set()
        self.last_click = None
        self.pointer = None
        self._input_granted = CachedGrant(
            lambda: q.CGPreflightListenEventAccess() and q.CGPreflightPostEventAccess())

    def available(self):
        session = q.CGSessionCopyCurrentDictionary()
        return bool(session and session.get("kCGSSessionOnConsoleKey", True)
                    and not session.get("CGSSessionScreenIsLocked", False)
                    and self._input_granted()
                    and (self.tap is None or q.CGEventTapIsEnabled(self.tap)))

    def start(self, capture, failed):
        if not self.available():
            raise PermissionError
        self.capture, self.failed = capture, failed
        mask = sum(1 << t for t in DOWN + UP + MOVE + KEYS + [q.kCGEventScrollWheel])
        tap = q.CGEventTapCreate(q.kCGSessionEventTap, q.kCGHeadInsertEventTap,
                                 q.kCGEventTapOptionDefault, mask, self._callback, None)
        if tap is None:
            raise PermissionError
        self.tap = tap
        self.source = q.CFMachPortCreateRunLoopSource(None, tap, 0)
        q.CFRunLoopAddSource(q.CFRunLoopGetMain(), self.source, q.kCFRunLoopCommonModes)
        q.CGEventTapEnable(tap, True)

    def stop(self):
        self.physical_mods.clear()
        if self.pinned:
            try:
                self.unpin(self.position())
            except Exception:
                self.pinned = False
                try:
                    q.CGAssociateMouseAndMouseCursorPosition(True)
                except Exception:
                    pass
        if self.tap is not None:
            try:
                q.CGEventTapEnable(self.tap, False)
                q.CFRunLoopRemoveSource(q.CFRunLoopGetMain(), self.source, q.kCFRunLoopCommonModes)
                q.CFMachPortInvalidate(self.tap)
            finally:
                self.tap = self.source = None

    def _modifier_down(self, key, flags):
        down = bool(flags & FLAGS.get(key, 0))
        if key in SIDE_FLAGS:
            other = key + 1 if key in (91, 160, 162, 164) else key - 1
            if flags & (SIDE_FLAGS[key] | SIDE_FLAGS[other]):
                down = bool(flags & SIDE_FLAGS[key])
            elif down:
                # Some keyboards only emit the combined flag. FlagsChanged
                # identifies the side that transitioned, even in that case.
                down = key not in self.physical_mods
            (self.physical_mods.add if down else self.physical_mods.discard)(key)
        return down

    def _callback(self, proxy, kind, event, ref):
        try:
            if kind in (q.kCGEventTapDisabledByTimeout, q.kCGEventTapDisabledByUserInput):
                self.failed()
                return event
            def field(key):
                return q.CGEventGetIntegerValueField(event, key)

            if field(q.kCGEventSourceUserData) == TAG:
                return event
            if kind in KEYS:
                code = field(q.kCGKeyboardEventKeycode)
                key = VK.get(code, 0)
                down = kind == q.kCGEventKeyDown
                if kind == q.kCGEventFlagsChanged:
                    down = self._modifier_down(key, q.CGEventGetFlags(event))
                block = self.capture("key", key, down)
            elif kind in MOVE:
                point = q.CGEventGetLocation(event)
                block = self.capture("move", round(point.x), round(point.y),
                                     field(q.kCGMouseEventDeltaX), field(q.kCGMouseEventDeltaY))
            elif kind in DOWN + UP:
                block = self.capture("button", (DOWN if kind in DOWN else UP).index(kind), kind in DOWN)
            elif kind == q.kCGEventScrollWheel:
                block = self.capture("scroll", field(q.kCGScrollWheelEventPointDeltaAxis2),
                                     field(q.kCGScrollWheelEventPointDeltaAxis1))
            else:
                return event
            if block:
                return None
        except Exception:
            self.failed()
        return event

    def bounds(self):
        err, ids, count = q.CGGetActiveDisplayList(32, None, None)
        if err != 0 or not count:
            return getattr(self, "_last_bounds", (0, 0, 0, 0))
        rect = q.CGDisplayBounds(ids[0])
        for display in ids[1:count]:
            rect = q.CGRectUnion(rect, q.CGDisplayBounds(display))
        x, y = int(rect.origin.x), int(rect.origin.y)
        self._last_bounds = (x, y, x + int(rect.size.width) - 1, y + int(rect.size.height) - 1)
        return self._last_bounds

    def position(self):
        point = q.CGEventGetLocation(q.CGEventCreate(None))
        return round(point.x), round(point.y)

    def pin(self):
        if q.CGAssociateMouseAndMouseCursorPosition(False):
            raise PermissionError
        self.pinned = True
        q.CGDisplayHideCursor(q.CGMainDisplayID())

    def unpin(self, point):
        if self.pinned:
            q.CGAssociateMouseAndMouseCursorPosition(True)
            q.CGDisplayShowCursor(q.CGMainDisplayID())
            self.pinned = False
            q.CGWarpMouseCursorPosition(point)

    def _post(self, event):
        flags = 0
        for key in self.mods:
            flags |= FLAGS[key]
        q.CGEventSetFlags(event, flags)
        q.CGEventSetIntegerValueField(event, q.kCGEventSourceUserData, TAG)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def move(self, x, y):
        self.pointer = (x, y)
        button = min(self.buttons, default=0)
        kind = DRAG[button] if self.buttons else q.kCGEventMouseMoved
        self._post(q.CGEventCreateMouseEvent(None, kind, (x, y), button))

    def button(self, button, down):
        (self.buttons.add if down else self.buttons.discard)(button)
        kind = (DOWN if down else UP)[button]
        pos = self.pointer or self.position()
        event = q.CGEventCreateMouseEvent(None, kind, pos, button)
        now = time.monotonic()
        if down:
            last = self.last_click
            count = 2 if last and last[:2] == (button, pos) and now - last[2] < .45 else 1
            self.last_click = (button, pos, now, count)
        if self.last_click:
            q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, self.last_click[3])
        self._post(event)

    def scroll(self, dx, dy):
        self._post(q.CGEventCreateScrollWheelEvent(None, q.kCGScrollEventUnitPixel, 2, dy, dx))

    def focus(self):
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return None
        pid = app.processIdentifier()
        windows = q.CGWindowListCopyWindowInfo(
            q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
            q.kCGNullWindowID)
        for window in windows or ():
            if window.get(q.kCGWindowOwnerPID) == pid and window.get(q.kCGWindowLayer) == 0:
                return pid, window.get(q.kCGWindowNumber)
        return None

    def paste(self):
        self.mods.add(91)
        try:
            self.key(86, True)
            self.key(86, False)
        finally:
            self.mods.discard(91)

    def key(self, key, down):
        if key in HARDWARE:
            if key in FLAGS:
                (self.mods.add if down else self.mods.discard)(key)
            self._post(q.CGEventCreateKeyboardEvent(None, HARDWARE[key], down))
