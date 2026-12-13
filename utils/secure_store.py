"""
安全凭据存储模块

优先使用 keyring（系统级凭据管理），回退到 DPAPI（Windows）或 base64 混淆。
"""

import base64
import logging
import platform

logger = logging.getLogger(__name__)

_SERVICE_NAME = "SharedClipboard"

# 当前实际使用的凭据存储后端：'keyring' / 'dpapi' / 'base64' / 'unknown'
_active_backend: str = "unknown"


def _set_active_backend(backend: str):
    """设置当前活动后端，首次降级时打一次 warning（闭包去重，无需模块级标志）。"""
    global _active_backend
    if backend == _active_backend:
        return
    _active_backend = backend
    if backend != "keyring":
        _warn_degraded_once(backend)


def can_use_keyring() -> bool:
    """当前环境下 keyring 是否可用（能力探测，与"上次实际用了哪个"解耦）。

    Why 需要：_active_backend 只有在真正发生过一次凭据读写后才会被设置。
    未登录的新用户启动时读到空串直接返回，_active_backend 停留在 "unknown"，
    is_degraded() 因此恒为 False —— "密钥未加密"的托盘警告永远不会在第一时间
    弹出。健康检查应该用本函数判断能力，而不是等一次读写发生过。
    """
    if not _HAS_KEYRING:
        return False
    try:
        # 用一个不存在的探针键做一次轻量读写探测
        keyring.get_password(_SERVICE_NAME, "__sc_probe__")
        return True
    except Exception as exc:
        _log_keyring_error("探测", "__sc_probe__", exc, fallback_level=logging.DEBUG)
        return False


def _make_warn_once():
    """闭包去重：首个降级后端打一次 warning，之后保持沉默。
    Why: 取代原 _backend_warned 全局布尔，把去重状态封闭在函数里。
    """
    warned = False

    def _warn(backend: str):
        nonlocal warned
        if warned:
            return
        logger.warning("凭据存储已降级到 %s，安全等级低于系统钥匙串。", backend)
        warned = True

    return _warn


_warn_degraded_once = _make_warn_once()


def get_active_backend() -> str:
    """返回当前凭据存储后端名称（'keyring' / 'dpapi' / 'base64' / 'unknown'）"""
    return _active_backend


def is_degraded() -> bool:
    """当前凭据存储是否降级（非 keyring；unknown 视为未定，不算降级）。"""
    return _active_backend not in ("keyring", "unknown")


class CredentialDecryptError(Exception):
    """已存在凭据但无法解密（DPAPI 解密失败、base64 损坏等）。
    调用方应将此区别于 "凭据不存在"，通常意味着密钥环或加密 key 发生变化，需提示用户重新登录。"""

# 尝试导入 keyring
try:
    import keyring
    _HAS_KEYRING = True
except ImportError:
    _HAS_KEYRING = False

# 细分 keyring 异常类型：KeyringLocked 属于用户可恢复情形，单独打 warning 提示解锁
try:
    from keyring.errors import KeyringLocked as _KeyringLocked  # type: ignore
except Exception:  # 模块缺失或老版本没有该异常
    _KeyringLocked = None  # type: ignore


def _log_keyring_error(op: str, key: str, exc: Exception, fallback_level: int = logging.WARNING):
    if _KeyringLocked is not None and isinstance(exc, _KeyringLocked):
        logger.warning("Keychain locked, user must unlock（keyring %s '%s'）", op, key)
    else:
        logger.log(fallback_level, "keyring %s '%s' 失败: %s", op, key, exc)

# Windows DPAPI 回退(独立于 keyring,作为 keyring 之外的二级 fallback)
# Why: 原先条件写成 `not _HAS_KEYRING`,exe 里 keyring 可用时 DATA_BLOB 不会被定义,
# 但后面函数签名用 `DATA_BLOB` 作注解导致 NameError,exe 根本启动不了。
_HAS_DPAPI = False
DATA_BLOB = None  # 非 Windows 时占位,让下面函数签名/调用安全
if platform.system() == "Windows":
    try:
        import ctypes
        import ctypes.wintypes

        class DATA_BLOB(ctypes.Structure):  # type: ignore[no-redef]
            _fields_ = [
                ("cbData", ctypes.wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        _crypt32 = ctypes.windll.crypt32
        _kernel32 = ctypes.windll.kernel32
        _HAS_DPAPI = True
    except Exception as e:
        logger.debug(f"DPAPI 不可用: {e}")


def _make_blob(data: bytes) -> "DATA_BLOB":
    """创建 DATA_BLOB，正确处理 ctypes 指针"""
    blob = DATA_BLOB()
    blob.cbData = len(data)
    buf = ctypes.create_string_buffer(data, len(data))
    blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
    blob._keep_alive = buf  # 维持强引用，防止被 GC 提前回收
    return blob


def _dpapi_encrypt(data: str) -> str:
    """使用 Windows DPAPI 加密"""
    raw = data.encode("utf-8")
    blob_in = _make_blob(raw)
    blob_out = DATA_BLOB()
    if _crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        _kernel32.LocalFree(blob_out.pbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    raise RuntimeError("DPAPI CryptProtectData failed")


def _dpapi_decrypt(encoded: str) -> str:
    """使用 Windows DPAPI 解密"""
    raw = base64.b64decode(encoded.removeprefix("dpapi:"))
    blob_in = _make_blob(raw)
    blob_out = DATA_BLOB()
    if _crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        _kernel32.LocalFree(blob_out.pbData)
        return decrypted.decode("utf-8")
    raise RuntimeError("DPAPI CryptUnprotectData failed")


def store_credential(key: str, value: str):
    """安全存储凭据"""
    if not value:
        delete_credential(key)
        return

    if _HAS_KEYRING:
        try:
            keyring.set_password(_SERVICE_NAME, key, value)
            _set_active_backend("keyring")
            # Why 必须清理回落副本：用户可能先在无 keyring 环境登录过，token 以
            # 可逆 base64 留在配置文件里；升级到 keyring 后新 token 进钥匙串，
            # 旧的那份会永久残留 —— 钥匙串一旦失效，读取还会静默回落到这份
            # 过期/失效的旧 token（表现为"莫名其妙用旧身份同步、反复 401"）。
            # _secure_ 前缀键与旧明文键（_read_from_config 的兼容回退）都要清。
            try:
                _write_to_config(key, "")
                _clear_legacy_key(key)
            except Exception as cleanup_exc:
                logger.warning(f"清理配置文件中的旧凭据副本失败: {cleanup_exc}")
            return
        except Exception as e:
            _log_keyring_error("写入", key, e)

    if _HAS_DPAPI:
        try:
            encrypted = _dpapi_encrypt(value)
            _write_to_config(key, encrypted)
            try:
                _clear_legacy_key(key)
            except Exception as cleanup_exc:
                logger.warning(f"清理配置文件中的旧明文凭据失败: {cleanup_exc}")
            _set_active_backend("dpapi")
            return
        except Exception as e:
            logger.warning(f"DPAPI 加密失败，回退到 base64 混淆: {e}")

    # 最后回退：base64 混淆（非真正加密，但防止肉眼直读）
    obfuscated = "b64:" + base64.b64encode(value.encode("utf-8")).decode("ascii")
    _write_to_config(key, obfuscated)
    try:
        _clear_legacy_key(key)
    except Exception as cleanup_exc:
        logger.warning(f"清理配置文件中的旧明文凭据失败: {cleanup_exc}")
    _set_active_backend("base64")


def retrieve_credential(key: str) -> str:
    """读取凭据"""
    if _HAS_KEYRING:
        try:
            value = keyring.get_password(_SERVICE_NAME, key)
            if value is not None:
                _set_active_backend("keyring")
                return value
        except Exception as e:
            _log_keyring_error("读取", key, e)

    # 从配置文件读取（可能是 DPAPI 加密或 base64 混淆的）
    raw = _read_from_config(key)
    if not raw:
        return ""

    # 明文旧数据（兼容迁移）
    if not raw.startswith("dpapi:") and not raw.startswith("b64:"):
        # 自动迁移旧的明文凭据到加密存储
        store_credential(key, raw)
        return raw

    if raw.startswith("dpapi:"):
        if not _HAS_DPAPI:
            raise CredentialDecryptError(f"当前平台不支持 DPAPI 解密凭据: {key}")
        try:
            result = _dpapi_decrypt(raw)
            _set_active_backend("dpapi")
            return result
        except Exception as e:
            logger.error(f"DPAPI 解密凭据 '{key}' 失败: {e}")
            raise CredentialDecryptError(f"DPAPI 解密失败: {key}") from e

    if raw.startswith("b64:"):
        try:
            result = base64.b64decode(raw.removeprefix("b64:")).decode("utf-8")
            logger.warning(
                "凭据 '%s' 仅以 base64 混淆保存在配置文件中（keyring/DPAPI 均不可用），"
                "请尽快在有可用钥匙串的环境下重新登录以完成加密迁移",
                key,
            )
            _set_active_backend("base64")
            return result
        except Exception as e:
            logger.error(f"base64 解码凭据 '{key}' 失败: {e}")
            raise CredentialDecryptError(f"base64 解码失败: {key}") from e

    return raw


def delete_credential(key: str):
    """删除凭据"""
    if _HAS_KEYRING:
        try:
            keyring.delete_password(_SERVICE_NAME, key)
        except Exception as e:
            _log_keyring_error("删除", key, e, fallback_level=logging.DEBUG)
    _write_to_config(key, "")
    _clear_legacy_key(key)


def _write_to_config(key: str, value: str):
    """写入配置文件（用于 DPAPI/base64 回退）"""
    from config import set_raw_setting
    set_raw_setting(f"_secure_{key}", value)


def _clear_legacy_key(key: str):
    """清掉旧明文键。Why: _read_from_config 对无前缀旧键有兼容回退，
    只清 _secure_ 键的话历史明文 token 仍会被读到并继续生效。"""
    from config import set_raw_setting
    set_raw_setting(key, "")


def _read_from_config(key: str) -> str:
    """从配置文件读取"""
    from config import get_raw_setting
    # 先尝试新的 _secure_ 前缀键
    value = get_raw_setting(f"_secure_{key}", "")
    if value:
        return value
    # 兼容旧的明文键名
    return get_raw_setting(key, "")
