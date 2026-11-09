import 'package:flutter_secure_storage/flutter_secure_storage.dart';

/// access / refresh 令牌对。
class TokenPair {
  const TokenPair({required this.accessToken, required this.refreshToken});

  final String accessToken;
  final String refreshToken;

  @override
  bool operator ==(Object other) =>
      other is TokenPair &&
      other.accessToken == accessToken &&
      other.refreshToken == refreshToken;

  @override
  int get hashCode => Object.hash(accessToken, refreshToken);
}

/// 令牌存储抽象。对应桌面端 `utils/secure_store.py`。
///
/// 重要：服务端 refresh token **单次使用**（换一次即作废）。分享扩展、Android
/// 入口等独立进程会共用这份存储，所以 [read] 必须每次都读存储本身而不是缓存，
/// ApiClient 据此识别"别的进程已经刷新过"，避免把用户误踢下线。
abstract class TokenStore {
  Future<TokenPair?> read();
  Future<void> write(TokenPair tokens);
  Future<void> clear();
}

/// 内存实现，仅用于测试。
class MemoryTokenStore implements TokenStore {
  MemoryTokenStore([this._tokens]);

  TokenPair? _tokens;

  @override
  Future<TokenPair?> read() async => _tokens;

  @override
  Future<void> write(TokenPair tokens) async => _tokens = tokens;

  @override
  Future<void> clear() async => _tokens = null;
}

/// 系统安全存储实现：iOS Keychain / Android Keystore 加密存储，不落明文。
///
/// iOS 使用 `first_unlock`：设备首次解锁后即可读取，这样分享扩展等后台入口
/// 在锁屏后也能上传；比 `unlocked` 略宽，但令牌仍受 Keychain 加密保护。
class SecureTokenStore implements TokenStore {
  SecureTokenStore({FlutterSecureStorage? storage})
      : _storage = storage ??
            const FlutterSecureStorage(
              iOptions: IOSOptions(
                accessibility: KeychainAccessibility.first_unlock,
              ),
            );

  static const _accessKey = 'cloud_access_token';
  static const _refreshKey = 'cloud_refresh_token';

  final FlutterSecureStorage _storage;

  @override
  Future<TokenPair?> read() async {
    final access = await _storage.read(key: _accessKey);
    final refresh = await _storage.read(key: _refreshKey);
    if (access == null || access.isEmpty) return null;
    return TokenPair(accessToken: access, refreshToken: refresh ?? '');
  }

  @override
  Future<void> write(TokenPair tokens) async {
    await _storage.write(key: _accessKey, value: tokens.accessToken);
    await _storage.write(key: _refreshKey, value: tokens.refreshToken);
  }

  @override
  Future<void> clear() async {
    await _storage.delete(key: _accessKey);
    await _storage.delete(key: _refreshKey);
  }
}
