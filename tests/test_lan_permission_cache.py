"""权限预检缓存：只缓存已授权，3 秒后重查；锁屏等检查不受缓存影响。"""

import sys

import pytest

from core.lan import permission


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(permission.time, "monotonic", lambda: now[0])
    return now


def test_grant_is_cached_and_revocation_seen_within_three_seconds(clock):
    state = {"granted": True, "calls": 0}

    def check():
        state["calls"] += 1
        return state["granted"]

    granted = permission.CachedGrant(check)
    assert granted() and granted()
    state["granted"] = False
    clock[0] += 2.9
    assert granted() and state["calls"] == 1
    clock[0] += 0.1
    assert not granted()
    # 未授权不缓存：重新授权后立即生效。
    state["granted"] = True
    assert granted()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Quartz")
def test_session_lock_is_still_checked_every_time(clock, monkeypatch):
    from core.lan import mac, screen

    session = {"kCGSSessionOnConsoleKey": True}
    calls = []
    monkeypatch.setattr(mac.q, "CGSessionCopyCurrentDictionary", lambda: session)
    for name in ("CGPreflightListenEventAccess", "CGPreflightPostEventAccess",
                 "CGPreflightScreenCaptureAccess"):
        monkeypatch.setattr(mac.q, name, lambda name=name: calls.append(name) or True)

    native = mac.Mac()
    capturer = screen.MacScreenCapturer()
    for _ in range(5):
        assert native.available()
        capturer._check_session()
    assert len(calls) == 3

    session["CGSSessionScreenIsLocked"] = True
    assert not native.available()
    with pytest.raises(screen.ScreenLockedError):
        capturer._check_session()
