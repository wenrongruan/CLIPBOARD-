import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:http/http.dart' as http;
import 'package:http/io_client.dart';

import '../auth/token_store.dart';
import 'cloud_api_error.dart';
import 'storage_url_validator.dart';

/// 云端 HTTP 底盘。对应桌面端 `core/cloud/http.py:HttpClient`。
///
/// 负责：Bearer 鉴权、令牌刷新、错误映射、presigned URL 下载。关键语义与桌面端一致：
///
/// * 服务端 refresh token **单次使用**。并发请求同时撞 401 时只允许发出**一次**刷新
///   （单飞），其余等待同一个结果，绝不拿已被消费的旧 refresh token 再换一次。
/// * 401 后只对 GET/HEAD 自动重放；POST/PATCH/DELETE 不重放，避免重复副作用。
///   幂等的写接口（如 `clipboard/batch`，服务端按 content_hash 去重）可显式
///   传 `replayOn401: true`。
/// * 刷新失败只有在服务端明确返回 401/403 时才清登录态；网络错误保留令牌以便重试。
///
/// 手机端额外多一条（桌面端是单进程，没有这个问题）：分享扩展、Android 入口是
/// **独立进程**，会共用同一份 [TokenStore]。它们刷新后主进程手里的 refresh token 就
/// 作废了，所以刷新前、以及刷新被拒后都要重读存储——存储里若已经是更新的令牌，
/// 直接采用，而不是误判成"登录失效"把用户踢下线。
class ApiClient {
  ApiClient({
    required String baseUrl,
    required TokenStore tokenStore,
    required this.deviceId,
    http.Client? httpClient,
    this.requestTimeout = const Duration(seconds: 15),
    this.refreshLeeway = const Duration(seconds: 30),
    this.onSessionExpired,
    DateTime Function()? now,
  })  : _baseUrl = baseUrl.replaceAll(RegExp(r'/+$'), ''),
        _store = tokenStore,
        _http = httpClient ??
            IOClient(
              HttpClient()..connectionTimeout = const Duration(seconds: 8),
            ),
        _now = now ?? DateTime.now;

  final String _baseUrl;
  final TokenStore _store;
  final http.Client _http;
  final DateTime Function() _now;

  final String deviceId;
  final Duration requestTimeout;

  /// access token 距离过期不足该时长时，先刷新再发请求。
  final Duration refreshLeeway;

  /// refresh 被服务端拒绝、本地登录态已清除时回调，UI 据此回到登录页。
  final void Function()? onSessionExpired;

  TokenPair? _tokens;
  bool _loaded = false;
  Future<void>? _loadInFlight;
  int _tokenEpoch = 0;
  Future<_RefreshOutcome>? _refreshInFlight;

  String get baseUrl => _baseUrl;
  String get apiHost => Uri.parse(_baseUrl).host;

  // ========== 令牌状态 ==========

  Future<void> _ensureLoaded() {
    if (_loaded) return Future.value();
    return _loadInFlight ??= _doLoad().whenComplete(() => _loadInFlight = null);
  }

  Future<void> _doLoad() async {
    final epoch = _tokenEpoch;
    final stored = await _store.read();
    if (epoch == _tokenEpoch) {
      _tokens = stored;
      _loaded = true;
    }
  }

  Future<bool> get isAuthenticated async {
    await _ensureLoaded();
    return (_tokens?.accessToken ?? '').isNotEmpty;
  }

  /// 登录/注册成功后保存令牌。
  Future<void> setTokens(TokenPair tokens) async {
    _tokenEpoch++;
    _tokens = tokens;
    _loaded = true;
    await _store.write(tokens);
  }

  Future<void> clearTokens() async {
    _tokenEpoch++;
    _tokens = null;
    _loaded = true;
    await _store.clear();
  }

  // ========== 统一请求 ==========

  /// 发请求并把 >=400 映射为 [CloudApiError]。成功返回原始响应。
  Future<http.Response> send(
    String method,
    String path, {
    Map<String, Object?>? query,
    Object? jsonBody,
    List<int>? bodyBytes,
    Map<String, String>? headers,
    bool authRequired = true,
    bool replayOn401 = false,
  }) async {
    final epoch = _tokenEpoch;
    void checkSession() {
      if (authRequired && epoch != _tokenEpoch) {
        throw const CloudApiError('会话已变更，旧请求已取消', statusCode: 401);
      }
    }

    final upper = method.toUpperCase();
    final isLogout = path == '/api/v1/auth/logout';
    if (authRequired) {
      await _ensureLoaded();
      if ((_tokens?.accessToken ?? '').isEmpty) {
        throw const CloudApiError('未登录，请先登录云端账户', statusCode: 401);
      }
      // 快过期就先刷新（登出接口跳过预刷新，避免退出前反向换新 token）。
      if (!isLogout && _accessTokenExpiringSoon()) {
        await refreshTokens();
        if ((_tokens?.accessToken ?? '').isEmpty) {
          throw const CloudApiError('登录已失效，请重新登录', statusCode: 401);
        }
      }
    }

    checkSession();
    // 空请求体会让旧版服务端撤销该账号所有设备，必须明确传入本机会话。
    if (isLogout) {
      final refresh = _tokens?.refreshToken;
      if (refresh == null || refresh.isEmpty) {
        throw const CloudApiError('当前设备已退出登录');
      }
      jsonBody = {'refresh_token': refresh};
    }
    Future<http.Response> dispatch() => _dispatch(
          upper,
          path,
          query: query,
          jsonBody: jsonBody,
          bodyBytes: bodyBytes,
          headers: headers,
          authRequired: authRequired,
        );

    final sentToken = authRequired ? _tokens?.accessToken : null;
    late http.Response response;
    try {
      response = await dispatch();
    } on _RouteUnavailable {
      // Wi-Fi 路由可能在系统授权后才建立。只重试一次读取，避免重复写入。
      if (upper != 'GET' && upper != 'HEAD') rethrow;
      await Future<void>.delayed(const Duration(milliseconds: 600));
      checkSession();
      response = await dispatch();
    }
    checkSession();

    final canReplay = upper == 'GET' || upper == 'HEAD' || replayOn401;
    if (response.statusCode == 401 && authRequired && canReplay && !isLogout) {
      final outcome = await _refreshTokensOutcome(failedAccessToken: sentToken);
      checkSession();
      if (outcome.refreshed) {
        response = await dispatch();
        checkSession();
      } else if (outcome.transientError != null) {
        // 刷新遭遇网络故障或 5xx：抛瞬时错误而非旧 401，防止冷启动误清合法 refresh_token。
        throw outcome.transientError!;
      }
    }

    if (response.statusCode >= 400) {
      throw _toError(response);
    }
    return response;
  }

  /// 发请求并把响应体解析为 JSON 对象；空响应体返回空 Map。
  Future<Map<String, dynamic>> requestJson(
    String method,
    String path, {
    Map<String, Object?>? query,
    Object? jsonBody,
    List<int>? bodyBytes,
    Map<String, String>? headers,
    bool authRequired = true,
    bool replayOn401 = false,
  }) async {
    final response = await send(
      method,
      path,
      query: query,
      jsonBody: jsonBody,
      bodyBytes: bodyBytes,
      headers: headers,
      authRequired: authRequired,
      replayOn401: replayOn401,
    );
    return decodeJsonObject(response);
  }

  Future<http.Response> _dispatch(
    String method,
    String path, {
    Map<String, Object?>? query,
    Object? jsonBody,
    List<int>? bodyBytes,
    Map<String, String>? headers,
    required bool authRequired,
  }) async {
    var uri = Uri.parse('$_baseUrl$path');
    if (query != null && query.isNotEmpty) {
      uri = uri.replace(queryParameters: {
        for (final e in query.entries)
          if (e.value != null) e.key: '${e.value}',
      });
    }

    final request = http.Request(method, uri);
    request.headers.addAll(headers ?? const {});
    final token = _tokens?.accessToken ?? '';
    if (authRequired && token.isNotEmpty) {
      request.headers['Authorization'] = 'Bearer $token';
    }
    if (jsonBody != null) {
      request.headers['Content-Type'] = 'application/json';
      request.bodyBytes = utf8.encode(jsonEncode(jsonBody));
    } else if (bodyBytes != null) {
      request.bodyBytes = bodyBytes;
    }

    return _sendMapped(request);
  }

  /// 发出请求并读完响应体，把各种网络异常统一映射为 [CloudApiError]（不检查状态码）。
  Future<http.Response> _sendMapped(http.Request request) async {
    try {
      final streamed = await _http.send(request).timeout(requestTimeout);
      return await http.Response.fromStream(streamed).timeout(requestTimeout);
    } on TimeoutException {
      throw const CloudApiError('请求超时，请检查网络连接');
    } on SocketException catch (error) {
      if ((Platform.isIOS || Platform.isMacOS) && error.osError?.errorCode == 65) {
        final host = request.url.host;
        final bytes = InternetAddress.tryParse(host)?.rawAddress;
        final local = host.endsWith('.local') ||
            (bytes != null && bytes.length == 4 &&
             (bytes[0] == 10 || (bytes[0] == 192 && bytes[1] == 168) ||
              (bytes[0] == 172 && bytes[1] >= 16 && bytes[1] <= 31)));
        throw _RouteUnavailable(local
            ? '请连接与服务器相同的 Wi-Fi，并在系统设置中允许本应用访问无线局域网和本地网络，再重试'
            : '当前网络无法到达云端，请检查网络连接和本应用的无线数据权限，再重试');
      }
      throw const CloudApiError('无法连接到云端服务器，请检查网络');
    } on http.ClientException catch (e) {
      throw CloudApiError('网络请求失败: ${e.message}');
    } on HandshakeException catch (e) {
      throw CloudApiError('安全连接失败: ${e.message}');
    }
  }

  CloudApiError _toError(http.Response response) {
    var message = '服务器错误 (${response.statusCode})';
    var payload = <String, dynamic>{};
    try {
      final decoded = jsonDecode(utf8.decode(response.bodyBytes, allowMalformed: true));
      if (decoded is Map<String, dynamic>) {
        payload = decoded;
        final raw = decoded['error'] ?? decoded['detail'];
        if (raw != null) message = '$raw';
      }
    } catch (_) {
      // 非 JSON 响应体（例如网关的 HTML 502 页）：保留默认文案。
    }
    return CloudApiError(message, statusCode: response.statusCode, payload: payload);
  }

  static Map<String, dynamic> decodeJsonObject(http.Response response) {
    if (response.bodyBytes.isEmpty) return <String, dynamic>{};
    try {
      final decoded = jsonDecode(utf8.decode(response.bodyBytes, allowMalformed: true));
      if (decoded is Map<String, dynamic>) return decoded;
    } on FormatException {
      // 网关或 Captive Portal 返回非 JSON 200 HTML
    }
    throw const CloudApiError('服务端响应格式异常');
  }

  // ========== 令牌刷新 ==========

  /// 刷新令牌，成功返回 true。并发调用共享同一次刷新（单飞）。
  Future<bool> refreshTokens({String? failedAccessToken}) async {
    final outcome = await _refreshTokensOutcome(failedAccessToken: failedAccessToken);
    return outcome.refreshed;
  }

  Future<_RefreshOutcome> _refreshTokensOutcome({String? failedAccessToken}) {
    final inflight = _refreshInFlight;
    if (inflight != null) return inflight;
    return _refreshInFlight = _doRefresh(failedAccessToken: failedAccessToken)
        .whenComplete(() => _refreshInFlight = null);
  }

  Future<_RefreshOutcome> _doRefresh({String? failedAccessToken}) async {
    await _ensureLoaded();
    final epochBefore = _tokenEpoch;
    final current = _tokens;
    if (current == null || current.refreshToken.isEmpty) {
      return const _RefreshOutcome.failed();
    }
    // 错峰并发 401 双检：若当前内存里的 accessToken 已经不同于触发 401 的旧 token，
    // 说明其他并发请求已刷新成功，直接复用而不再重复消耗单次 refresh token。
    if (failedAccessToken != null &&
        failedAccessToken.isNotEmpty &&
        current.accessToken.isNotEmpty &&
        current.accessToken != failedAccessToken) {
      return const _RefreshOutcome.refreshed();
    }

    // 别的进程（分享扩展/Android 入口）可能已经刷新并写回存储：
    // 此时我们手里的 refresh token 已被服务端作废，再拿去换必然 401。
    final stored = await _store.read();
    if (_tokenEpoch != epochBefore) return const _RefreshOutcome.failed();
    if (stored != null && stored.refreshToken != current.refreshToken) {
      _tokens = stored;
      return const _RefreshOutcome.refreshed();
    }

    final http.Response response;
    try {
      final request = http.Request('POST', Uri.parse('$_baseUrl/api/v1/auth/refresh'))
        ..headers['Content-Type'] = 'application/json'
        ..bodyBytes = utf8.encode(jsonEncode({
          'refresh_token': current.refreshToken,
          'device_id': deviceId,
        }));
      response = await _sendMapped(request);
    } on CloudApiError catch (e) {
      return _RefreshOutcome.transient(e);
    } catch (_) {
      return const _RefreshOutcome.transient(CloudApiError('网络连接异常，请稍后重试'));
    }

    // 等待刷新期间若发生登出或切换账号，必须丢弃旧结果，避免登出复活/跨账号覆盖。
    if (_tokenEpoch != epochBefore) {
      return const _RefreshOutcome.failed();
    }

    if (response.statusCode == 200) {
      try {
        final data = decodeJsonObject(response);
        final rawAccess = data['token'] ?? data['access_token'];
        final rawRefresh = data['refresh_token'];
        final access = rawAccess is String && rawAccess.isNotEmpty ? rawAccess : null;
        final refresh = rawRefresh is String && rawRefresh.isNotEmpty
            ? rawRefresh
            : current.refreshToken;
        if (access == null || refresh.isEmpty) {
          return const _RefreshOutcome.failed();
        }
        final fresh = TokenPair(accessToken: access, refreshToken: refresh);
        if (_tokenEpoch != epochBefore) return const _RefreshOutcome.failed();
        _tokens = fresh;
        await _store.write(fresh);
        return const _RefreshOutcome.refreshed();
      } catch (_) {
        return const _RefreshOutcome.failed();
      }
    }

    if (response.statusCode == 401 || response.statusCode == 403) {
      // 被拒前再读一次存储：可能就在我们发请求的这段时间里，别的进程刚刚换成功了。
      final latest = await _store.read();
      if (_tokenEpoch != epochBefore) return const _RefreshOutcome.failed();
      if (latest != null && latest.refreshToken != current.refreshToken) {
        _tokens = latest;
        return const _RefreshOutcome.refreshed();
      }
      _tokenEpoch++;
      _tokens = null;
      await _store.clear();
      onSessionExpired?.call();
      return const _RefreshOutcome.failed();
    }

    if (response.statusCode >= 500) {
      return _RefreshOutcome.transient(_toError(response));
    }
    return const _RefreshOutcome.failed();
  }

  bool _accessTokenExpiringSoon() {
    final token = _tokens?.accessToken ?? '';
    final exp = _jwtExpiry(token);
    if (exp == null) return false; // 解析不了就走 401 路径兜底
    return exp.difference(_now()) <= refreshLeeway;
  }

  static DateTime? _jwtExpiry(String token) {
    final parts = token.split('.');
    if (parts.length != 3) return null;
    try {
      final payload = utf8.decode(base64Url.decode(base64Url.normalize(parts[1])));
      final map = jsonDecode(payload);
      final exp = map is Map ? map['exp'] : null;
      if (exp is! num) return null;
      return DateTime.fromMillisecondsSinceEpoch(exp.toInt() * 1000, isUtc: true);
    } catch (_) {
      return null;
    }
  }

  // ========== presigned URL 下载 ==========

  /// 下载 presigned URL 指向的图片字节。
  ///
  /// 不带 Authorization（签名已在 URL 里，带上反而会让 OSS 报错），
  /// 只允许 https + 白名单域名，且限制大小（默认 20MB，与桌面端一致）。
  /// 校验不通过或响应不是图片时返回 null。
  Future<List<int>?> downloadImageBytes(
    String url, {
    int maxBytes = 20 * 1024 * 1024,
  }) async {
    if (!StorageUrlValidator.isAllowed(url, apiHost: apiHost)) return null;
    try {
      final request = http.Request('GET', Uri.parse(url))
        ..followRedirects = false;
      final streamed = await _http.send(request).timeout(const Duration(seconds: 30));
      if (streamed.statusCode != 200) return null;
      final cl = streamed.contentLength;
      if (cl != null && cl > maxBytes) return null;
      final rawCt = streamed.headers['content-type'] ?? '';
      final contentType = rawCt.split(';').first.trim().toLowerCase();
      if (!contentType.startsWith('image/') && contentType != 'application/octet-stream') {
        return null;
      }
      final builder = BytesBuilder(copy: false);
      await for (final chunk in streamed.stream.timeout(const Duration(seconds: 30))) {
        builder.add(chunk);
        if (builder.length > maxBytes) return null;
      }
      return builder.takeBytes();
    } on TimeoutException {
      return null;
    } on IOException {
      // 含 SocketException、HandshakeException
      return null;
    } on http.ClientException {
      return null;
    }
  }

  void close() => _http.close();
}

class _RefreshOutcome {
  const _RefreshOutcome._({required this.refreshed, this.transientError});
  const _RefreshOutcome.refreshed() : this._(refreshed: true);
  const _RefreshOutcome.failed() : this._(refreshed: false);
  const _RefreshOutcome.transient(CloudApiError err)
      : this._(refreshed: false, transientError: err);

  final bool refreshed;
  final CloudApiError? transientError;
}


class _RouteUnavailable extends CloudApiError {
  const _RouteUnavailable(super.message);
}
