import 'dart:convert';

import 'package:flutter/services.dart';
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
/// 使用单 key 原子 JSON 读写避免跨进程读写撕裂（兼容旧双 key 自动迁移）；
/// iOS 使用 `first_unlock_this_device` 防止令牌随备份迁移到新设备引发双机互踢；
/// Android 启用 `resetOnError: true` 防止 Keystore 损坏导致启动卡死。
class SecureTokenStore implements TokenStore {
  SecureTokenStore({FlutterSecureStorage? storage})
      : _storage = storage ??
            const FlutterSecureStorage(
              aOptions: AndroidOptions(resetOnError: true),
              iOptions: IOSOptions(
                accessibility: KeychainAccessibility.first_unlock_this_device,
              ),
            );

  static const _pairKey = 'cloud_token_pair_v2';
  static const _accessKey = 'cloud_access_token';
  static const _refreshKey = 'cloud_refresh_token';

  final FlutterSecureStorage _storage;

  @override
  Future<TokenPair?> read() async {
    try {
      final raw = await _storage.read(key: _pairKey);
      if (raw != null && raw.isNotEmpty) {
        final decoded = jsonDecode(raw);
        if (decoded is Map) {
          final access = decoded['access'];
          final refresh = decoded['refresh'];
          if (access is String && access.isNotEmpty) {
            return TokenPair(
              accessToken: access,
              refreshToken: refresh is String ? refresh : '',
            );
          }
        }
      }
      // 兼容旧版双键存储并迁移
      final access = await _storage.read(key: _accessKey);
      final refresh = await _storage.read(key: _refreshKey);
      if (access == null || access.isEmpty) return null;
      return TokenPair(accessToken: access, refreshToken: refresh ?? '');
    } on PlatformException {
      return null;
    } on FormatException {
      return null;
    }
  }

  @override
  Future<void> write(TokenPair tokens) async {
    final encoded = jsonEncode({
      'access': tokens.accessToken,
      'refresh': tokens.refreshToken,
    });
    await _storage.write(key: _pairKey, value: encoded);
    await _storage.delete(key: _accessKey);
    await _storage.delete(key: _refreshKey);
  }

  @override
  Future<void> clear() async {
    try {
      await _storage.delete(key: _pairKey);
      await _storage.delete(key: _accessKey);
      await _storage.delete(key: _refreshKey);
    } on PlatformException {
      // Keystore 重置期间允许静默降级
    }
  }
}
