/// presigned 存储 URL 校验，对应桌面端 `HttpClient._validate_storage_url`。
///
/// 只放行 https：presigned URL 的查询串里带签名与 AccessKeyId，明文 http 等于把
/// "有效期内的任意读写权限"交给链路上的任何人。域名按「等于或以 `.域名` 结尾」匹配，
/// 因此 `bucket.oss-cn-shanghai.aliyuncs.com` 可以通过，而
/// `oss-cn-shanghai.aliyuncs.com.evil.com`、`evil-aliyuncs.com` 不行。
class StorageUrlValidator {
  const StorageUrlValidator._();

  /// 允许下载图片的域名白名单（与桌面端 `_ALLOWED_DOWNLOAD_DOMAINS` 一致）。
  /// 注意不要写成 `aliyuncs.com` 这种公共父域：任何租户都能注册其子域。
  static const Set<String> allowedDownloadDomains = {
    'www.jlike.com',
    's3.amazonaws.com',
    's3.us-east-1.amazonaws.com',
    'storage.googleapis.com',
    'oss-cn-hangzhou.aliyuncs.com',
    'oss-cn-shanghai.aliyuncs.com',
    'oss-cn-beijing.aliyuncs.com',
    'oss-cn-shenzhen.aliyuncs.com',
  };

  static bool isAllowed(
    String url, {
    required String apiHost,
    Set<String> domains = allowedDownloadDomains,
  }) {
    final Uri uri;
    try {
      uri = Uri.parse(url);
    } on FormatException {
      return false;
    }
    if (uri.scheme.toLowerCase() != 'https') return false;
    if (uri.userInfo.isNotEmpty) return false;
    if (uri.hasPort && uri.port != 443) return false;
    var host = uri.host.toLowerCase();
    while (host.endsWith('.')) {
      host = host.substring(0, host.length - 1);
    }
    if (host.isEmpty) return false;
    final normalizedApi = apiHost.toLowerCase().replaceAll(RegExp(r'\.+$'), '');
    final allowed = <String>{
      for (final d in domains)
        if (d.isNotEmpty) d.toLowerCase().replaceAll(RegExp(r'\.+$'), ''),
      if (normalizedApi.isNotEmpty) normalizedApi,
    };
    return allowed.any((d) => host == d || host.endsWith('.$d'));
  }
}
