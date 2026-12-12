"""One input owner at a time. All callbacks and native calls run on the GUI thread."""
import time

OPPOSITE = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
CTRL = {162, 163}
ALT = {164, 165}
META = {91, 92}
MODIFIERS = CTRL | ALT | META | {160, 161}


def crossing(bounds, edge, x, y, dx, dy):
    left, top, right, bottom = bounds
    if ((edge == "right" and x >= right and dx > 0) or
            (edge == "left" and x <= left and dx < 0)):
        return min(1., max(0., (y - top) / max(1, bottom - top)))
    if ((edge == "bottom" and y >= bottom and dy > 0) or
            (edge == "top" and y <= top and dy < 0)):
        return min(1., max(0., (x - left) / max(1, right - left)))
    return None


def landing(bounds, edge, ratio):
    left, top, right, bottom = bounds
    if edge in ("left", "right"):
        return (left + 4 if edge == "left" else right - 4, round(top + ratio * (bottom - top)))
    return (round(left + ratio * (right - left)), top + 4 if edge == "top" else bottom - 4)


def integer(n, low, high):
    return type(n) is int and low <= n <= high


class Control:
    def __init__(self, options, native, send, changed):
        self.controller = options.lan_controller
        self.edge = options.lan_edge if options.lan_edge in OPPOSITE else "right"
        self.native = native
        self.send = send
        self.changed = changed
        self.mouse = self.keyboard = self.active = False
        self.held = set()
        self.swallowed = set()
        self.buttons = set()
        self.keys = set()
        self.cooldown = 0
        self.other_mac = False
        self.local_drag = set()
        self.wait_for_copy = False
        self.paste_requested = False
        self.return_blocked = False
        self.paste_guard = None
        self._bounds_time = 0

    def bounds(self):
        now = time.monotonic()
        if now >= self._bounds_time:
            self._bounds = self.native.bounds()
            self._bounds_time = now + 1
        return self._bounds

    def negotiate(self, mouse, keyboard, mac):
        self.mouse, self.keyboard, self.other_mac = mouse, keyboard, mac

    def capture(self, kind, *args):
        """Return True to suppress this physical event locally."""
        if self.paste_requested and (kind == "scroll" or (kind == "button" and args[1])
                                     or (kind == "key" and args[1] and args[0] not in self.swallowed)):
            self.paste_requested = False
            self.send(["paste_cancelled"])
        if kind == "key":
            key, down = args
            if key in MODIFIERS:
                if down:
                    self.held.add(key)
                else:
                    self.held.discard(key)
            if key in self.swallowed:
                if not down:
                    self.swallowed.discard(key)
                return True
            if (self.controller and not self.active and (self.wait_for_copy or self.return_blocked) and down
                    and key == 86 and self.held & (META if self.native.mac else CTRL)):
                self.swallowed.add(key)
                if self.return_blocked:
                    self.send(["clip_error"])
                else:
                    self.focus = self.native.focus()
                    self.paste_requested = True
                return True
            if down and self.held & CTRL and self.held & ALT:
                if (key == 27 and self.active) or (key == 32 and self.controller and (self.mouse or self.keyboard)):
                    self.swallowed.add(key)
                    if self.active:
                        self.release()
                    elif key == 32:
                        self.enter(.5)
                    return True
        if not self.controller:
            # The person at the receiving computer always has priority.
            if self.active and kind in ("key", "button") and args[1]:
                self.release()
            return False
        if not self.active:
            if kind == "button":
                (self.local_drag.add if args[1] else self.local_drag.discard)(args[0])
            if (kind == "move" and self.mouse and not self.local_drag and not self.held
                    and time.monotonic() >= self.cooldown):
                ratio = crossing(self.bounds(), self.edge, *args)
                if ratio is not None:
                    self.enter(ratio)
                    return True
            return False
        if kind == "key":
            if not self.keyboard:
                return False
            if not down and key not in self.keys:
                # Modifier held before switching must still be released locally.
                return False
            (self.keys.add if down else self.keys.discard)(key)
            if key:
                self.send(["key", key, down])
        elif self.mouse:
            if kind == "move":
                dx, dy = args[2:]
                if dx or dy:
                    self.send(["move", dx, dy])
            else:
                self.send([kind, *args])
        else:
            return False
        return True

    def enter(self, ratio):
        if not self.controller or self.active or not (self.mouse or self.keyboard):
            return
        self.wait_for_copy = self.paste_requested = self.return_blocked = False
        if self.mouse:
            self.native.pin()
        self.active = True
        self.send(["enter", OPPOSITE[self.edge], ratio])
        self.changed()

    def release(self, notify=True, ratio=.5):
        if not self.active:
            return
        self.active = False
        self.paste_guard = None
        self.cooldown = time.monotonic() + .35
        if notify:
            self.send(["leave", ratio])
        if self.controller:
            if self.mouse:
                self.native.unpin(landing(self.bounds(), self.edge, ratio))
        else:
            for held, release in ((self.keys, self.native.key), (self.buttons, self.native.button)):
                for code in held:
                    try:
                        release(code, False)
                    except OSError:
                        # Continue releasing the others even if the desktop is locked.
                        continue
        self.keys.clear()
        self.buttons.clear()
        self.changed()

    def receive(self, msg):
        kind, *args = msg
        if kind in ("enter", "leave"):
            ratio = args[-1]
            if type(ratio) not in (float, int) or not 0 <= ratio <= 1:
                raise ValueError("Invalid edge position")
            if kind == "leave":
                self.release(False, ratio)
            elif not self.controller and not self.active and (self.mouse or self.keyboard):
                edge, ratio = args
                if edge not in OPPOSITE:
                    raise ValueError("Invalid edge")
                self.edge = edge
                if self.mouse:
                    self.point = landing(self.bounds(), edge, ratio)
                    self.native.move(*self.point)
                self.active = True
                self.changed()
            return
        if self.controller or not self.active:
            return
        if kind == "paste_wait" and self.keyboard:
            # Snapshot the actual destination on the receiving machine.
            self.paste_guard = self.native.focus() or False
        elif kind == "paste_cancel":
            self.paste_guard = None
        elif kind == "key" and self.keyboard:
            key, down = args
            if not integer(key, 8, 254) or type(down) is not bool:
                raise ValueError("Invalid key")
            if key == 86 and self.paste_guard is not None:
                if not down:
                    self.paste_guard = None
                    if key not in self.keys:
                        return
                elif not self.paste_guard or self.paste_guard != self.native.focus():
                    self.paste_guard = False
                    self.send(["paste_cancelled"])
                    return
            if self.native.mac != self.other_mac:
                key = {162: 91, 163: 92, 91: 162, 92: 163}.get(key, key)
            (self.keys.add if down else self.keys.discard)(key)
            self.native.key(key, down)
        elif kind == "button" and self.mouse:
            button, down = args
            if not integer(button, 0, 2) or type(down) is not bool:
                raise ValueError("Invalid button")
            (self.buttons.add if down else self.buttons.discard)(button)
            self.native.button(button, down)
        elif self.mouse and kind in ("move", "scroll"):
            dx, dy = args
            if not all(integer(value, -32768, 32767) for value in args):
                raise ValueError("Invalid delta")
            if kind == "scroll":
                self.native.scroll(dx, dy)
                return
            x, y = self.point
            bounds = self.bounds()
            ratio = crossing(bounds, self.edge, x + dx, y + dy, dx, dy)
            if ratio is not None and not self.buttons:
                self.release(ratio=ratio)
                return
            left, top, right, bottom = bounds
            self.point = min(right, max(left, x + dx)), min(bottom, max(top, y + dy))
            self.native.move(*self.point)


def backend():
    import sys
    if sys.platform == "darwin":
        from .mac import Mac
        return Mac()
    if sys.platform == "win32":
        from .windows import Windows
        return Windows()
    raise RuntimeError("Unsupported platform")
