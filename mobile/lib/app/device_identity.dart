import 'dart:math';

import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

/// 本机在云端的身份：`device_id` / 展示名 / 平台。
class DeviceIdentity {
  const DeviceIdentity({
    required this.deviceId,
    required this.deviceName,
    required this.platform,
  });

  final String deviceId;
  final String deviceName;

  /// `ios` / `android`，对应后端 `devices.platform`。
  final String platform;
}

/// 生成与桌面端同形态的设备 ID：16 位小写十六进制（桌面端是 `uuid4().hex[:16]`）。
String generateDeviceId([Random? random]) {
  final r = random ?? Random.secure();
  return List.generate(16, (_) => r.nextInt(16).toRadixString(16)).join();
}

/// `device_id` 的持久化。
///
/// 存在系统安全存储里而不是 SharedPreferences：iOS 的 Keychain 在卸载重装后仍保留，
/// 重装不会白白多占一个设备名额（免费档只有 2 个）。
abstract class DeviceIdStore {
  Future<String> getOrCreate();
}

class SecureDeviceIdStore implements DeviceIdStore {
  SecureDeviceIdStore({FlutterSecureStorage? storage})
      : _storage = storage ??
            const FlutterSecureStorage(
              aOptions: AndroidOptions(resetOnError: true),
              iOptions: IOSOptions(
                accessibility: KeychainAccessibility.first_unlock_this_device,
              ),
            );

  static const _key = 'device_id';
  final FlutterSecureStorage _storage;

  @override
  Future<String> getOrCreate() async {
    try {
      final existing = await _storage.read(key: _key);
      if (existing != null && existing.isNotEmpty) return existing;
      final created = generateDeviceId();
      await _storage.write(key: _key, value: created);
      return created;
    } on PlatformException {
      return generateDeviceId();
    }
  }
}

/// 测试用。
class MemoryDeviceIdStore implements DeviceIdStore {
  MemoryDeviceIdStore([this._id]);
  String? _id;

  @override
  Future<String> getOrCreate() async => _id ??= generateDeviceId();
}
