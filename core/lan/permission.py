"""macOS 系统权限检查的短时缓存。"""
import time

# 每次预检要 4–7 ms：输入权限原先每 200 ms 在主线程查两次，录屏权限每帧查一次。
# 代价是撤销权限后最多晚这么久才停止；锁屏、会话切换仍逐次检查，不受影响。
RECHECK_SEC = 3.0


class CachedGrant:
    """只缓存「已授权」；未授权时每次都重查，用户刚授权即可生效。"""

    def __init__(self, check):
        self._check = check
        self._granted_at = None

    def __call__(self) -> bool:
        now = time.monotonic()
        if self._granted_at is None or now - self._granted_at >= RECHECK_SEC:
            self._granted_at = now if self._check() else None
        return self._granted_at is not None
