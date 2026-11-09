import 'dart:convert';

import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:mobile/data/api/api_client.dart';
import 'package:mobile/data/auth/token_store.dart';

/// 构造一个带 `exp` 的假 JWT（签名无所谓，客户端只读 payload 里的 exp）。
String fakeJwt(DateTime exp) {
  String enc(Map<String, Object?> m) =>
      base64Url.encode(utf8.encode(jsonEncode(m))).replaceAll('=', '');
  return '${enc({'alg': 'HS256', 'typ': 'JWT'})}'
      '.${enc({'exp': exp.millisecondsSinceEpoch ~/ 1000})}.sig';
}

http.Response jsonResponse(int status, Object body) => http.Response(
      jsonEncode(body),
      status,
      headers: {'content-type': 'application/json; charset=utf-8'},
    );

/// 把 [ApiClient] 接到内存令牌存储和 MockClient 上，并记录所有发出的请求。
class Harness {
  Harness({
    TokenPair? tokens = const TokenPair(accessToken: 'old', refreshToken: 'r-old'),
    required Future<http.Response> Function(http.Request request) handler,
    DateTime Function()? now,
    this.deviceId = 'dev-123',
  }) : store = MemoryTokenStore(tokens) {
    client = ApiClient(
      baseUrl: 'https://www.jlike.com/',
      tokenStore: store,
      deviceId: deviceId,
      httpClient: MockClient((request) async {
        requests.add(request);
        return handler(request);
      }),
      requestTimeout: const Duration(seconds: 2),
      onSessionExpired: () => sessionExpiredCount++,
      now: now,
    );
  }

  final MemoryTokenStore store;
  final String deviceId;
  final List<http.Request> requests = [];
  late final ApiClient client;
  int sessionExpiredCount = 0;

  Iterable<http.Request> pathRequests(String path) =>
      requests.where((r) => r.url.path == path);

  int get refreshCalls => pathRequests('/api/v1/auth/refresh').length;
}
