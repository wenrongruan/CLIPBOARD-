import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:mobile/data/api/clipboard_api.dart';
import 'package:mobile/data/api/cloud_api_error.dart';
import 'package:mobile/data/api/error_messages.dart';
import 'package:mobile/data/api/storage_url_validator.dart';
import 'package:mobile/data/auth/token_store.dart';

import '../support/harness.dart';

void main() {
  group('Apple 网络路由恢复', () {
    const noRoute = SocketException('No route to host', osError: OSError('unreachable', 65));

    test('Wi-Fi 恢复后只读请求重试一次', () async {
      var calls = 0;
      final h = Harness(handler: (_) async {
        if (++calls == 1) throw noRoute;
        return jsonResponse(200, {'ok': true});
      });
      final result = await h.client.requestJson('GET', '/api/v1/auth/me');
      expect(result['ok'], isTrue);
      expect(calls, 2);
    });

    test('路由持续不可用时停止重试，保留令牌并提示检查无线数据权限', () async {
      final h = Harness(handler: (_) async => throw noRoute);
      await expectLater(
        h.client.send('GET', '/api/v1/clipboard/sync'),
        throwsA(isA<CloudApiError>().having((e) => e.message, 'message', contains('无线数据权限'))),
      );
      expect(h.requests, hasLength(2));
      expect(await h.client.isAuthenticated, isTrue);
    });

    test('注销和标记为可重放的批量写入都不因错误 65 重试', () async {
      final h = Harness(handler: (_) async => throw noRoute);
      for (final path in ['/api/v1/account-deletion', '/api/v1/clipboard/batch']) {
        await expectLater(
          h.client.send('POST', path, replayOn401: true),
          throwsA(isA<CloudApiError>()),
        );
      }
      expect(h.requests, hasLength(2));
    });

    test('切换账号取消等待中的请求', () async {
      final called = Completer<void>();
      final h = Harness(handler: (_) async {
        if (!called.isCompleted) called.complete();
        throw noRoute;
      });
      final pending = h.client.send('GET', '/api/v1/clipboard/sync');
      await called.future;
      await h.client.setTokens(const TokenPair(accessToken: 'new', refreshToken: 'new-r'));
      await expectLater(
        pending,
        throwsA(isA<CloudApiError>().having((e) => e.statusCode, 'code', 401)),
      );
      expect(h.requests, hasLength(1));
    });
  }, skip: !Platform.isIOS && !Platform.isMacOS);

  group('基础请求', () {
    test('切号后的旧请求即使返回 401 也不能重放到新账号', () async {
      final called = Completer<void>();
      final reply = Completer<http.Response>();
      final h = Harness(handler: (r) {
        called.complete();
        return reply.future;
      });
      final pending = h.client.send('POST', '/api/v1/clipboard/batch', replayOn401: true);
      await called.future;
      await h.client.setTokens(const TokenPair(accessToken: 'new', refreshToken: 'second'));
      reply.complete(jsonResponse(401, {'error': 'expired'}));
      await expectLater(pending, throwsA(isA<CloudApiError>()));
      expect(h.requests, hasLength(1));
    });

    test('GET 带 Bearer，并拼好 baseUrl（去掉末尾斜杠）与查询参数', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {'success': true, 'ok': 1}));
      final data = await h.client.requestJson('GET', '/api/v1/x', query: {'a': 1, 'b': null, 'c': 'z'});
      expect(data['ok'], 1);
      final req = h.requests.single;
      expect(req.url.toString(), 'https://www.jlike.com/api/v1/x?a=1&c=z');
      expect(req.headers['Authorization'], 'Bearer old');
    });

    test('authRequired=false 不带 Authorization', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {}));
      await h.client.requestJson('POST', '/api/v1/auth/login', authRequired: false, jsonBody: {'a': 1});
      expect(h.requests.single.headers.containsKey('Authorization'), isFalse);
      expect(h.requests.single.headers['Content-Type'], 'application/json');
    });

    test('未登录：直接抛 401，不发任何请求', () async {
      final h = Harness(tokens: null, handler: (r) async => jsonResponse(200, {}));
      await expectLater(
        h.client.send('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>().having((e) => e.statusCode, 'statusCode', 401)),
      );
      expect(h.requests, isEmpty);
    });

    test('空响应体解析为空 Map', () async {
      final h = Harness(handler: (r) async => http.Response('', 200));
      expect(await h.client.requestJson('GET', '/api/v1/x'), isEmpty);
    });
  });

  group('错误映射（对齐桌面端 _request）', () {
    Future<CloudApiError> failWith(http.Response response) async {
      final h = Harness(handler: (r) async => response);
      try {
        await h.client.send('GET', '/api/v1/x');
      } on CloudApiError catch (e) {
        return e;
      }
      fail('应该抛出 CloudApiError');
    }

    test('优先取 error 字段，并保留完整 payload', () async {
      final e = await failWith(jsonResponse(403, {
        'success': false,
        'error': '设备数量已达上限',
        'max_devices': 2,
        'current': 2,
      }));
      expect(e.message, '设备数量已达上限');
      expect(e.statusCode, 403);
      expect(e.payload['max_devices'], 2);
      expect(e.isDeviceLimitReached, isTrue);
    });

    test('没有 error 时退回 detail', () async {
      final e = await failWith(jsonResponse(422, {'detail': '参数错误'}));
      expect(e.message, '参数错误');
    });

    test('都没有时用「服务器错误 (状态码)」', () async {
      final e = await failWith(jsonResponse(500, {'success': false}));
      expect(e.message, '服务器错误 (500)');
    });

    test('非 JSON 响应体（网关 HTML 502）不会崩溃', () async {
      final e = await failWith(http.Response('<html>Bad Gateway</html>', 502));
      expect(e.message, '服务器错误 (502)');
      expect(e.payload, isEmpty);
    });

    test('超时 → 请求超时；断网 → 无法连接；均为网络错误(statusCode=0)', () async {
      var h = Harness(handler: (r) async => throw TimeoutException('t'));
      await expectLater(
        h.client.send('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>()
            .having((e) => e.message, 'message', '请求超时，请检查网络连接')
            .having((e) => e.isNetworkError, 'isNetworkError', isTrue)),
      );
      h = Harness(handler: (r) async => throw const SocketException('down'));
      await expectLater(
        h.client.send('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>().having((e) => e.message, 'message', '无法连接到云端服务器，请检查网络')),
      );
    });
  });

  group('401 与令牌刷新', () {
    /// 旧 access 一律 401；刷新后换成 new / r-new。
    Future<http.Response> Function(http.Request) rotatingServer(List<String> log) {
      return (r) async {
        log.add('${r.method} ${r.url.path}');
        if (r.url.path == '/api/v1/auth/refresh') {
          return jsonResponse(200, {'token': 'new', 'refresh_token': 'r-new'});
        }
        if (r.headers['Authorization'] == 'Bearer old') {
          return jsonResponse(401, {'success': false, 'error': 'expired'});
        }
        return jsonResponse(200, {'success': true, 'n': 1});
      };
    }

    test('GET 撞 401：刷新一次后重放成功，新令牌写回存储', () async {
      final log = <String>[];
      final h = Harness(handler: rotatingServer(log));
      final data = await h.client.requestJson('GET', '/api/v1/x');
      expect(data['n'], 1);
      expect(log, ['GET /api/v1/x', 'POST /api/v1/auth/refresh', 'GET /api/v1/x']);
      expect(await h.store.read(), const TokenPair(accessToken: 'new', refreshToken: 'r-new'));

      final refreshBody = jsonDecode(h.pathRequests('/api/v1/auth/refresh').single.body) as Map;
      expect(refreshBody, {'refresh_token': 'r-old', 'device_id': 'dev-123'});
      expect(h.requests.last.headers['Authorization'], 'Bearer new');
    });

    test('POST 撞 401：不刷新、不重放，直接把 401 交给调用方', () async {
      final log = <String>[];
      final h = Harness(handler: rotatingServer(log));
      await expectLater(
        h.client.send('POST', '/api/v1/clipboard/star', jsonBody: {'x': 1}),
        throwsA(isA<CloudApiError>().having((e) => e.statusCode, 'statusCode', 401)),
      );
      expect(log, ['POST /api/v1/clipboard/star']);
    });

    test('replayOn401 的幂等 POST（如 clipboard/batch）：刷新后重放', () async {
      final log = <String>[];
      final h = Harness(handler: rotatingServer(log));
      final data = await h.client.requestJson(
        'POST',
        '/api/v1/clipboard/batch',
        jsonBody: {'items': []},
        replayOn401: true,
      );
      expect(data['n'], 1);
      expect(log, [
        'POST /api/v1/clipboard/batch',
        'POST /api/v1/auth/refresh',
        'POST /api/v1/clipboard/batch',
      ]);
    });

    test('单飞：5 个并发 GET 同时撞 401，只发出 1 次刷新', () async {
      // 服务端 refresh token 单次使用：第二次拿旧 token 去换会 401 并误清登录态。
      var refreshed = false;
      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') {
          await Future<void>.delayed(const Duration(milliseconds: 50));
          if (refreshed) return jsonResponse(401, {'error': 'refresh token 已被使用'});
          refreshed = true;
          return jsonResponse(200, {'token': 'new', 'refresh_token': 'r-new'});
        }
        if (r.headers['Authorization'] == 'Bearer old') {
          return jsonResponse(401, {'error': 'expired'});
        }
        return jsonResponse(200, {'ok': true});
      });

      final results = await Future.wait([
        for (var i = 0; i < 5; i++) h.client.requestJson('GET', '/api/v1/x$i'),
      ]);
      expect(results.every((m) => m['ok'] == true), isTrue);
      expect(h.refreshCalls, 1);
      expect(h.sessionExpiredCount, 0);
      expect((await h.store.read())!.refreshToken, 'r-new');
    });

    test('刷新被服务端 401 拒绝：清登录态并通知 UI，请求最终报 401', () async {
      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') return jsonResponse(401, {'error': 'invalid'});
        return jsonResponse(401, {'error': 'expired'});
      });
      await expectLater(
        h.client.send('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>().having((e) => e.statusCode, 'statusCode', 401)),
      );
      expect(await h.store.read(), isNull);
      expect(h.sessionExpiredCount, 1);
      expect(await h.client.isAuthenticated, isFalse);
    });

    test('刷新时网络失败：保留本地令牌，不触发登出', () async {
      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') throw const SocketException('offline');
        return jsonResponse(401, {'error': 'expired'});
      });
      await expectLater(h.client.send('GET', '/api/v1/x'), throwsA(isA<CloudApiError>()));
      expect(await h.store.read(), const TokenPair(accessToken: 'old', refreshToken: 'r-old'));
      expect(h.sessionExpiredCount, 0);
    });

    test('刷新返回 5xx：保留令牌，不当成登录失效', () async {
      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') return jsonResponse(503, {'error': 'busy'});
        return jsonResponse(401, {'error': 'expired'});
      });
      await expectLater(h.client.send('GET', '/api/v1/x'), throwsA(isA<CloudApiError>()));
      expect((await h.store.read())!.refreshToken, 'r-old');
      expect(h.sessionExpiredCount, 0);
    });
  });

  group('多进程共用令牌（分享扩展 / Android 入口）', () {
    test('别的进程已刷新：存储里的新令牌直接采用，不再消费旧 refresh token', () async {
      final h = Harness(handler: (r) async {
        if (r.headers['Authorization'] == 'Bearer old') return jsonResponse(401, {'error': 'expired'});
        return jsonResponse(200, {'ok': true});
      });
      await h.client.isAuthenticated; // 先把 old/r-old 载入内存
      // 模拟另一个进程刚刚刷新并写回了存储
      await h.store.write(const TokenPair(accessToken: 'other', refreshToken: 'r-other'));

      final data = await h.client.requestJson('GET', '/api/v1/x');
      expect(data['ok'], true);
      expect(h.refreshCalls, 0, reason: '不能拿已被别的进程消费的旧 refresh token 去换');
      expect(h.requests.last.headers['Authorization'], 'Bearer other');
    });

    test('刷新被 401 拒绝，但存储里已经是别的进程写入的新令牌：采用它，不登出', () async {
      late final Harness h;
      h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') {
          // 就在我们发请求的这段时间里，另一个进程换成功并写回了存储；
          // 服务端因此把我们手里的旧 refresh token 判为无效。
          await h.store.write(const TokenPair(accessToken: 'other', refreshToken: 'r-other'));
          return jsonResponse(401, {'error': '已被使用'});
        }
        if (r.headers['Authorization'] == 'Bearer old') return jsonResponse(401, {'error': 'expired'});
        return jsonResponse(200, {'ok': true});
      });
      final data = await h.client.requestJson('GET', '/api/v1/x');
      expect(data['ok'], true);
      expect(h.sessionExpiredCount, 0);
      expect((await h.store.read())!.refreshToken, 'r-other');
    });
  });

  group('JWT 快过期时先刷新', () {
    final now = DateTime.utc(2026, 11, 10, 12);

    test('access token 剩余不足 30 秒：POST 发出前先刷新，不会发出注定 401 的请求', () async {
      final soon = fakeJwt(now.add(const Duration(seconds: 10)));
      final h = Harness(
        tokens: TokenPair(accessToken: soon, refreshToken: 'r-old'),
        now: () => now,
        handler: (r) async {
          if (r.url.path == '/api/v1/auth/refresh') {
            return jsonResponse(200, {'token': 'fresh', 'refresh_token': 'r-new'});
          }
          return jsonResponse(200, {'ok': true});
        },
      );
      await h.client.requestJson('POST', '/api/v1/clipboard/star', jsonBody: {});
      expect(h.requests.map((r) => r.url.path), ['/api/v1/auth/refresh', '/api/v1/clipboard/star']);
      expect(h.requests.last.headers['Authorization'], 'Bearer fresh');
    });

    test('剩余时间充足：不刷新', () async {
      final fine = fakeJwt(now.add(const Duration(minutes: 10)));
      final h = Harness(
        tokens: TokenPair(accessToken: fine, refreshToken: 'r-old'),
        now: () => now,
        handler: (r) async => jsonResponse(200, {'ok': true}),
      );
      await h.client.requestJson('GET', '/api/v1/x');
      expect(h.refreshCalls, 0);
    });

    test('不是 JWT（解析不了 exp）：不预刷新，仍走 401 兜底', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {'ok': true}));
      await h.client.requestJson('GET', '/api/v1/x');
      expect(h.refreshCalls, 0);
    });
  });

  group('2026-12-13 审查回归', () {
    test('错峰 401：前一个请求已完成刷新后，后到达的旧 401 直接复用新令牌不再重复刷新', () async {
      final slowStarted = Completer<void>();
      final releaseSlow = Completer<void>();
      var callIdx = 0;

      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') {
          return jsonResponse(200, {'token': 'new', 'refresh_token': 'r-new'});
        }
        if (r.headers['Authorization'] == 'Bearer old') {
          final current = callIdx++;
          if (current == 1) {
            slowStarted.complete();
            await releaseSlow.future;
          }
          return jsonResponse(401, {'error': 'expired'});
        }
        return jsonResponse(200, {'ok': true});
      });

      final f1 = h.client.requestJson('GET', '/api/v1/a');
      final f2 = h.client.requestJson('GET', '/api/v1/b');
      await slowStarted.future;
      expect((await f1)['ok'], true);
      releaseSlow.complete();
      expect((await f2)['ok'], true);
      expect(h.refreshCalls, 1);
    });

    test('刷新进行中登出：新令牌不会复活并写回存储', () async {
      final refreshEntered = Completer<void>();
      final releaseRefresh = Completer<void>();

      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') {
          refreshEntered.complete();
          await releaseRefresh.future;
          return jsonResponse(200, {'token': 'zombie', 'refresh_token': 'r-zombie'});
        }
        return jsonResponse(401, {'error': 'expired'});
      });

      final pending = h.client.send('GET', '/api/v1/x');
      await refreshEntered.future;
      await h.client.clearTokens();
      releaseRefresh.complete();

      await expectLater(pending, throwsA(isA<CloudApiError>()));
      expect(await h.store.read(), isNull);
    });

    test('冷启动预刷新遇网络错误：保留令牌并抛出网络错误，不触发登出', () async {
      final expired = fakeJwt(DateTime.utc(2020, 1, 1));
      final h = Harness(
        tokens: TokenPair(accessToken: expired, refreshToken: 'r-old'),
        handler: (r) async {
          if (r.url.path == '/api/v1/auth/refresh') {
            throw const SocketException('offline');
          }
          throw const SocketException('offline');
        },
      );
      await expectLater(
        h.client.requestJson('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>().having((e) => e.isNetworkError, 'isNetworkError', isTrue)),
      );
      expect((await h.store.read())?.refreshToken, 'r-old');
      expect(h.sessionExpiredCount, 0);
    });

    test('200 返回非 JSON HTML：decodeJsonObject 抛出 CloudApiError 而不是 FormatException', () async {
      final h = Harness(handler: (r) async => http.Response('<html>portal</html>', 200));
      await expectLater(
        h.client.requestJson('GET', '/api/v1/x'),
        throwsA(isA<CloudApiError>()),
      );
    });

    test('ClipboardApi.listItems 兼容 PDO 字符串数字字段', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {
        'items': [],
        'total': '45',
        'page': '2',
        'per_page': '20',
      }));
      final api = ClipboardApi(h.client);
      final page = await api.listItems(page: 2, perPage: 20);
      expect(page.total, 45);
      expect(page.page, 2);
      expect(page.perPage, 20);
      expect(page.hasMore, isTrue);
    });

    test('error_messages 对 402 和未知状态码返回中性中文且不含付费引导', () {
      const e402 = CloudApiError('Please upgrade subscription', statusCode: 402);
      final msg402 = describeApiError(e402);
      expect(msg402, isNot(contains('upgrade')));
      expect(msg402, isNot(contains('付费')));
      expect(msg402, isNot(contains('订阅')));

      const e418 = CloudApiError('raw internal stacktrace', statusCode: 418);
      final msg418 = describeApiError(e418);
      expect(msg418, isNot(contains('stacktrace')));
    });

    test('StorageUrlValidator 拒绝空 apiHost、userinfo 与非 443 端口', () {
      expect(StorageUrlValidator.isAllowed('https://evil.com/a.png', apiHost: ''), isFalse);
      expect(StorageUrlValidator.isAllowed('https://u:p@www.jlike.com/a.png', apiHost: 'www.jlike.com'), isFalse);
      expect(StorageUrlValidator.isAllowed('https://www.jlike.com:8443/a.png', apiHost: 'www.jlike.com'), isFalse);
      expect(
        StorageUrlValidator.isAllowed('https://bucket.oss-cn-hangzhou.aliyuncs.com/a.png', apiHost: 'www.jlike.com'),
        isTrue,
      );
    });
  });
}
