import '../auth/token_store.dart';
import '../models/cloud_item.dart';
import 'api_client.dart';
import 'cloud_api_error.dart';

/// 账号与设备接口。对应桌面端 `core/cloud/auth_client.py` 里的认证/设备部分。
///
/// 订阅、积分、AI 生图等接口不在移动端 v1 范围内。
class AuthApi {
  AuthApi(this._client);

  final ApiClient _client;

  Future<Map<String, dynamic>> register(
    String email,
    String password, {
    String? displayName,
  }) async {
    final data = await _client.requestJson(
      'POST',
      '/api/v1/auth/register',
      authRequired: false,
      jsonBody: {
        'email': email,
        'password': password,
        'device_id': _client.deviceId,
        if (displayName != null && displayName.isNotEmpty) 'name': displayName,
      },
    );
    await _saveTokensFrom(data);
    return data;
  }

  Future<Map<String, dynamic>> login(String email, String password) async {
    final data = await _client.requestJson(
      'POST',
      '/api/v1/auth/login',
      authRequired: false,
      jsonBody: {
        'email': email,
        'password': password,
        'device_id': _client.deviceId,
      },
    );
    await _saveTokensFrom(data);
    return data;
  }

  Future<Map<String, dynamic>> accountDeletion({String? receipt}) =>
      _client.requestJson(
        receipt == null ? 'GET' : 'POST',
        '/api/v1/account-deletion',
        jsonBody: receipt == null ? null : {'confirmed': true, 'receipt': receipt},
      );

  /// 退出登录。服务端失败时仍清除本地令牌（与桌面端一致）。
  Future<void> logout() async {
    try {
      await _client.send('POST', '/api/v1/auth/logout');
    } on CloudApiError {
      // 忽略：本地登出不应被服务端状态阻塞。
    }
    await _client.clearTokens();
  }

  /// 当前账号信息：`{id, email, display_name, created_at}`。
  Future<Map<String, dynamic>> me() => _client.requestJson('GET', '/api/v1/auth/me');

  /// 注册当前设备。免费档超过设备数上限会得到 403 且 [CloudApiError.isDeviceLimitReached]。
  Future<CloudDevice> registerDevice({
    required String deviceName,
    required String platform,
  }) async {
    final data = await _client.requestJson(
      'POST',
      '/api/v1/devices',
      jsonBody: {
        'device_id': _client.deviceId,
        'device_name': deviceName,
        'platform': platform,
      },
      replayOn401: true,
    );
    final raw = data['device'];
    if (raw is Map) {
      return CloudDevice.fromJson(raw.cast<String, dynamic>());
    }
    return CloudDevice(
      deviceId: _client.deviceId,
      deviceName: deviceName,
      platform: platform,
      lastSeenAt: '',
    );
  }

  Future<List<CloudDevice>> listDevices() async {
    final data = await _client.requestJson('GET', '/api/v1/devices');
    final raw = data['devices'];
    if (raw is! List) return const [];
    return [
      for (final e in raw)
        if (e is Map<String, dynamic>) CloudDevice.fromJson(e),
    ];
  }

  /// 移除设备。服务端会同时撤销该设备的 refresh token，
  /// 所以移除**本机**等同于退出登录，调用方需要据此处理。
  Future<void> removeDevice(String deviceId) async {
    await _client.send(
      'DELETE',
      '/api/v1/devices/${Uri.encodeComponent(deviceId)}',
      replayOn401: true,
    );
  }

  Future<void> _saveTokensFrom(Map<String, dynamic> data) async {
    final access = data['token'] ?? data['access_token'];
    final refresh = data['refresh_token'];
    if (access is String && access.isNotEmpty && refresh is String && refresh.isNotEmpty) {
      await _client.setTokens(TokenPair(accessToken: access, refreshToken: refresh));
      return;
    }
    throw const CloudApiError('登录成功但服务端未返回有效 token，请重试');
  }
}
