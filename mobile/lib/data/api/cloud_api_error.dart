/// 云端接口异常。对应桌面端 `core/cloud/http.py:CloudAPIError`。
///
/// [statusCode] 为 0 表示网络层错误（超时/断网），此时没有服务端响应。
/// [payload] 保存服务端返回的原始 JSON，调用方可读取 `error` 之外的字段，
/// 例如设备数超限时的 `max_devices` / `current`。
class CloudApiError implements Exception {
  const CloudApiError(
    this.message, {
    this.statusCode = 0,
    this.payload = const <String, dynamic>{},
  });

  final String message;
  final int statusCode;
  final Map<String, dynamic> payload;

  bool get isNetworkError => statusCode == 0;
  bool get isUnauthorized => statusCode == 401;

  /// 免费档设备数超限：`POST /devices` 返回 403 且带 `max_devices`。
  bool get isDeviceLimitReached =>
      statusCode == 403 && payload.containsKey('max_devices');

  @override
  String toString() => 'CloudApiError($statusCode): $message';
}
