import 'package:flutter/foundation.dart';

import '../../app/device_identity.dart';
import '../../data/api/api_client.dart';
import '../../data/api/auth_api.dart';
import '../../data/api/cloud_api_error.dart';
import '../../data/api/error_messages.dart';

enum SessionStatus { starting, signedOut, signedIn }

/// 本机设备在云端的注册状态。
enum DeviceStatus { unknown, registered, limitReached, failed }

/// 登录会话：启动检查、登录/注册/退出、设备注册。
class SessionController extends ChangeNotifier {
  SessionController({
    required this.api,
    required this.auth,
    required this.device,
  });

  final ApiClient api;
  final AuthApi auth;
  final DeviceIdentity device;

  SessionStatus _status = SessionStatus.starting;
  int _sessionEpoch = 0;
  String? _email;
  DeviceStatus _deviceStatus = DeviceStatus.unknown;
  String? _deviceMessage;

  SessionStatus get status => _status;
  String? get email => _email;
  DeviceStatus get deviceStatus => _deviceStatus;

  /// 设备注册失败/超限时给用户看的说明；注册成功时为 null。
  String? get deviceMessage => _deviceMessage;

  /// 启动时恢复会话。网络不可用时**不**登出：令牌还在，用户应当能离线打开 App。
  Future<void> start() async {
    if (!await api.isAuthenticated) {
      _set(SessionStatus.signedOut);
      return;
    }
    final epoch = _sessionEpoch;
    try {
      final me = await auth.me();
      if (epoch != _sessionEpoch) return;
      final rawEmail = me['email'];
      _email = rawEmail is String ? rawEmail : null;
    } on CloudApiError catch (e) {
      if (epoch != _sessionEpoch) return;
      if (e.isUnauthorized) {
        await api.clearTokens();
        _set(SessionStatus.signedOut);
        return;
      }
      // 网络/服务端暂时不可用：保持登录。
    }
    if (epoch != _sessionEpoch) return;
    _set(SessionStatus.signedIn);
    await registerDevice();
  }

  /// 登录。失败时抛出带中文提示的 [SessionException]。
  Future<void> login(String email, String password) =>
      _authenticate(() => auth.login(email.trim(), password), email.trim());

  Future<void> register(String email, String password) =>
      _authenticate(() => auth.register(email.trim(), password), email.trim());

  Future<void> _authenticate(
    Future<Map<String, dynamic>> Function() action,
    String email,
  ) async {
    try {
      await action();
    } on CloudApiError catch (e) {
      throw SessionException(describeApiError(e));
    }
    _sessionEpoch++;
    _email = email;
    _set(SessionStatus.signedIn);
    await registerDevice();
  }

  /// 注册本机设备。超限不是登录失败：保持登录，让用户去「设备管理」腾位置后重试。
  Future<void> registerDevice() async {
    final epoch = _sessionEpoch;
    try {
      await auth.registerDevice(
        deviceName: device.deviceName,
        platform: device.platform,
      );
      if (epoch != _sessionEpoch || _status != SessionStatus.signedIn) return;
      _deviceStatus = DeviceStatus.registered;
      _deviceMessage = null;
    } on CloudApiError catch (e) {
      if (epoch != _sessionEpoch || _status != SessionStatus.signedIn) return;
      if (e.isNetworkError) {
        // 单纯没网：用户无事可做，不弹横幅（否则离线启动会和列表的错误提示重复，
        // 还带着毫无意义的「设备管理」按钮）。保持 unknown，联网后第一次刷新成功会补注册。
        _deviceStatus = DeviceStatus.unknown;
        _deviceMessage = null;
      } else {
        _deviceStatus = e.isDeviceLimitReached ? DeviceStatus.limitReached : DeviceStatus.failed;
        _deviceMessage = describeApiError(e);
      }
    }
    notifyListeners();
  }

  Future<void> logout() async {
    _sessionEpoch++;
    await auth.logout();
    _email = null;
    _deviceStatus = DeviceStatus.unknown;
    _deviceMessage = null;
    _set(SessionStatus.signedOut);
  }

  /// 仅清除本地会话（如本机已被服务端移除撤销 refresh token 时使用，避免再阻塞等 /logout）。
  Future<void> clearLocalSession() async {
    _sessionEpoch++;
    await api.clearTokens();
    _email = null;
    _deviceStatus = DeviceStatus.unknown;
    _deviceMessage = null;
    _set(SessionStatus.signedOut);
  }

  /// [ApiClient] 在 refresh 被服务端拒绝、本地登录态已清除时回调。
  void handleSessionExpired() {
    _sessionEpoch++;
    _email = null;
    _deviceStatus = DeviceStatus.unknown;
    _deviceMessage = null;
    _set(SessionStatus.signedOut);
  }

  void _set(SessionStatus status) {
    _status = status;
    notifyListeners();
  }
}

/// 面向用户的错误（`message` 已是中文，可直接展示）。
class SessionException implements Exception {
  const SessionException(this.message);
  final String message;

  @override
  String toString() => message;
}
