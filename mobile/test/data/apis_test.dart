import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:mobile/core/content_hash.dart';
import 'package:mobile/data/api/auth_api.dart';
import 'package:mobile/data/api/clipboard_api.dart';
import 'package:mobile/data/api/cloud_api_error.dart';
import 'package:mobile/data/api/storage_url_validator.dart';
import 'package:mobile/data/auth/token_store.dart';
import 'package:mobile/data/models/cloud_item.dart';

import '../support/harness.dart';

void main() {
  group('AuthApi', () {
    test('注销须用本人回执确认，凭据不放进 URL', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {
        'state': r.method == 'GET' ? 'available' : 'pending',
        'receipt': 'test-receipt',
      }));
      final auth = AuthApi(h.client);
      final status = await auth.accountDeletion();
      expect(h.requests.single.method, 'GET');
      final result = await auth.accountDeletion(receipt: status['receipt']);
      expect(result['state'], 'pending');
      expect(h.requests.last.url.path, '/api/v1/account-deletion');
      expect(h.requests.last.url.query, isEmpty);
      expect(h.requests.last.method, 'POST');
      expect(jsonDecode(h.requests.last.body), {'confirmed': true, 'receipt': 'test-receipt'});
    });

    test('login：请求体带 device_id；兼容 token 与 access_token 两种键', () async {
      for (final key in ['token', 'access_token']) {
        final h = Harness(
          tokens: null,
          handler: (r) async => jsonResponse(200, {key: 'A', 'refresh_token': 'R', 'success': true}),
        );
        await AuthApi(h.client).login('a@b.com', 'pw');
        expect(jsonDecode(h.requests.single.body), {
          'email': 'a@b.com',
          'password': 'pw',
          'device_id': 'dev-123',
        });
        expect(await h.store.read(), const TokenPair(accessToken: 'A', refreshToken: 'R'));
      }
    });

    test('login 响应缺 token：报错且不保存任何令牌', () async {
      final h = Harness(tokens: null, handler: (r) async => jsonResponse(200, {'success': true}));
      await expectLater(
        AuthApi(h.client).login('a@b.com', 'pw'),
        throwsA(isA<CloudApiError>().having((e) => e.message, 'message', contains('未返回有效 token'))),
      );
      expect(await h.store.read(), isNull);
    });

    test('register：displayName 为空时不发 name 字段', () async {
      final h = Harness(
        tokens: null,
        handler: (r) async => jsonResponse(200, {'token': 'A', 'refresh_token': 'R'}),
      );
      await AuthApi(h.client).register('a@b.com', 'pw');
      expect((jsonDecode(h.requests.single.body) as Map).containsKey('name'), isFalse);
    });

    test('logout：服务端失败也要清除本地令牌', () async {
      final h = Harness(handler: (r) async => jsonResponse(500, {'error': 'boom'}));
      await AuthApi(h.client).logout();
      expect(jsonDecode(h.requests.single.body), {'refresh_token': 'r-old'});
      expect(await h.store.read(), isNull);
    });

    test('registerDevice：免费档超限得到 403 + max_devices', () async {
      final h = Harness(
        handler: (r) async => jsonResponse(403, {
          'success': false,
          'error': 'Device limit reached. Please upgrade your plan.',
          'max_devices': 2,
          'current': 2,
        }),
      );
      await expectLater(
        AuthApi(h.client).registerDevice(deviceName: 'iPhone', platform: 'ios'),
        throwsA(isA<CloudApiError>()
            .having((e) => e.isDeviceLimitReached, 'isDeviceLimitReached', isTrue)
            .having((e) => e.payload['current'], 'current', 2)),
      );
    });

    test('registerDevice / listDevices / removeDevice 的路径与响应解析', () async {
      final h = Harness(handler: (r) async {
        if (r.method == 'GET') {
          return jsonResponse(200, {
            'devices': [
              {'device_id': 'a', 'device_name': 'Mac', 'platform': 'macOS', 'last_seen_at': '2026-11-10 10:00:00'},
            ],
          });
        }
        if (r.method == 'POST') {
          return jsonResponse(200, {
            'device': {'device_id': 'dev-123', 'device_name': 'iPhone', 'platform': 'ios', 'last_seen_at': 'x'},
          });
        }
        return jsonResponse(200, {'success': true});
      });
      final api = AuthApi(h.client);
      final device = await api.registerDevice(deviceName: 'iPhone', platform: 'ios');
      expect(device.deviceId, 'dev-123');
      expect(jsonDecode(h.requests.last.body), {
        'device_id': 'dev-123',
        'device_name': 'iPhone',
        'platform': 'ios',
      });
      expect((await api.listDevices()).single.deviceName, 'Mac');
      await api.removeDevice('we ird/id');
      expect(h.requests.last.url.path, '/api/v1/devices/we%20ird%2Fid');
      expect(h.requests.last.method, 'DELETE');
    });
  });

  group('ClipboardApi', () {
    test('batchCreate：payload 字段与桌面端 do_push 一致，响应解析出服务端 id', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {
            'success': true,
            'created_count': 1,
            'items': [
              {
                'id': '42', // MySQL 经 PDO 可能返回数字字符串
                'content_type': 'text',
                'content_hash': computeContentHash('hi'),
                'created_at': '1760000000000',
                'is_starred': '0',
              },
            ],
          }));
      final item = NewClipboardItem.text(
        text: 'hi',
        deviceId: 'dev-123',
        deviceName: 'iPhone',
        createdAtMs: 1760000000000,
      );
      final created = await ClipboardApi(h.client).batchCreate([item]);

      expect(jsonDecode(h.requests.single.body), {
        'items': [
          {
            'content_type': 'text',
            'text_content': 'hi',
            'content_hash': computeContentHash('hi'),
            'preview': 'hi',
            'device_id': 'dev-123',
            'device_name': 'iPhone',
            'created_at': 1760000000000,
            'is_starred': false,
          },
        ],
      });
      expect(created.single.id, 42);
      expect(created.single.createdAt, 1760000000000);
    });

    test('batchCreate 是幂等写：令牌过期的那次 401 会刷新后重放，而不是丢内容', () async {
      var first = true;
      final h = Harness(handler: (r) async {
        if (r.url.path == '/api/v1/auth/refresh') {
          return jsonResponse(200, {'token': 'new', 'refresh_token': 'r-new'});
        }
        if (first) {
          first = false;
          return jsonResponse(401, {'error': 'expired'});
        }
        return jsonResponse(200, {'items': []});
      });
      await ClipboardApi(h.client).batchCreate([
        NewClipboardItem.text(text: 'x', deviceId: 'd', deviceName: 'n'),
      ]);
      expect(h.requests.map((r) => r.url.path), [
        '/api/v1/clipboard/batch',
        '/api/v1/auth/refresh',
        '/api/v1/clipboard/batch',
      ]);
    });

    test('图片条目：哈希对原始字节计算，预览固定为 [图片]，text_content 为 null', () {
      final bytes = Uint8List.fromList(List.generate(64, (i) => i));
      final json = NewClipboardItem.image(
        originalBytes: bytes,
        deviceId: 'd',
        deviceName: 'n',
      ).toJson();
      expect(json['content_type'], 'image');
      expect(json['text_content'], isNull);
      expect(json['preview'], '[图片]');
      expect(json['content_hash'], computeContentHash(bytes));
    });

    test('sync：只带个人空间所需参数（无 space_id），并请求图片 URL', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {
            'items': [
              {'id': 7, 'content_type': 'image', 'has_image': true, 'image_url': 'https://x/y.jpg', 'is_starred': 1},
              {'id': 8, 'content_type': 'video', 'content_hash': 'future-type'}, // 未知类型要被丢弃
              {'id': 9, 'content_type': 'text', 'text_content': '你好', 'tags': ['a', 'b']},
            ],
            'has_more': true,
          }));
      final page = await ClipboardApi(h.client).sync(sinceId: 5, deviceId: 'dev-123');
      expect(h.requests.single.url.queryParameters, {
        'since_id': '5',
        'device_id': 'dev-123',
        'limit': '100',
        'include_image_urls': '1',
      });
      expect(page.hasMore, isTrue);
      expect(page.items.map((i) => i.id), [7, 9]);
      expect(page.items.first.isImage, isTrue);
      expect(page.items.first.isStarred, isTrue);
      expect(page.items.first.imageUrl, 'https://x/y.jpg');
      expect(page.items.last.tags, ['a', 'b']);
    });

    test('listItems：搜索词去空白，空搜索不带 search 参数；hasMore 由 total 推算', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {
            'items': [],
            'total': 45,
            'page': 2,
            'per_page': 20,
          }));
      final api = ClipboardApi(h.client);
      var page = await api.listItems(page: 2, search: '  hello ');
      expect(h.requests.last.url.queryParameters, {'page': '2', 'per_page': '20', 'search': 'hello'});
      expect(page.hasMore, isTrue); // 2*20 < 45
      page = await api.listItems(search: '   ');
      expect(h.requests.last.url.queryParameters.containsKey('search'), isFalse);
    });

    test('uploadImage：原始字节 + octet-stream；imageUrls 缺缩略图时退回原图', () async {
      final h = Harness(handler: (r) async {
        if (r.url.path.endsWith('/image-url')) {
          return jsonResponse(200, {'url': 'https://www.jlike.com/o.jpg'});
        }
        return jsonResponse(200, {'success': true});
      });
      final api = ClipboardApi(h.client);
      await api.uploadImage(7, Uint8List.fromList([1, 2, 3]));
      expect(h.requests.single.bodyBytes, [1, 2, 3]);
      expect(h.requests.single.headers['Content-Type'], 'application/octet-stream');
      expect(h.requests.single.url.path, '/api/v1/clipboard/7/image');

      final urls = await api.imageUrls(7);
      expect(urls.thumbnailUrl, urls.url);
    });

    test('deleteItem / toggleStar 使用正确的方法与路径', () async {
      final h = Harness(handler: (r) async => jsonResponse(200, {'success': true}));
      final api = ClipboardApi(h.client);
      await api.deleteItem(3);
      await api.toggleStar(3);
      expect(h.requests.map((r) => '${r.method} ${r.url.path}'), [
        'DELETE /api/v1/clipboard/3',
        'PUT /api/v1/clipboard/3/star',
      ]);
    });
  });

  group('presigned 图片下载', () {
    http.Response image(List<int> body, {String type = 'image/jpeg'}) =>
        http.Response.bytes(body, 200, headers: {'content-type': type});

    test('白名单 https 域名可下载，且不带 Authorization', () async {
      final h = Harness(handler: (r) async => image([1, 2, 3]));
      final bytes = await h.client.downloadImageBytes('https://sharedclipboard.oss-cn-shanghai.aliyuncs.com/k.jpg?Signature=x');
      expect(bytes, [1, 2, 3]);
      expect(h.requests.single.headers.containsKey('Authorization'), isFalse);
    });

    test('http / 陌生域名 / 伪造后缀域名：一律拒绝，且根本不发请求', () async {
      final h = Harness(handler: (r) async => image([1]));
      for (final bad in [
        'http://www.jlike.com/a.jpg',
        'https://evil.com/a.jpg',
        'https://oss-cn-shanghai.aliyuncs.com.evil.com/a.jpg',
        'https://evil-aliyuncs.com/a.jpg',
        'https://aliyuncs.com/a.jpg',
        'not a url',
      ]) {
        expect(await h.client.downloadImageBytes(bad), isNull, reason: bad);
      }
      expect(h.requests, isEmpty);
    });

    test('Content-Type 不是图片 → null；超过大小上限 → null', () async {
      var h = Harness(handler: (r) async => image([1], type: 'text/html'));
      expect(await h.client.downloadImageBytes('https://www.jlike.com/a'), isNull);
      h = Harness(handler: (r) async => image(List.filled(100, 7)));
      expect(await h.client.downloadImageBytes('https://www.jlike.com/a', maxBytes: 50), isNull);
    });

    test('非 200 → null', () async {
      final h = Harness(handler: (r) async => http.Response('', 403));
      expect(await h.client.downloadImageBytes('https://www.jlike.com/a'), isNull);
    });

    test('StorageUrlValidator：API 自身域名也放行', () {
      expect(StorageUrlValidator.isAllowed('https://api.example.org/x', apiHost: 'api.example.org'), isTrue);
      expect(StorageUrlValidator.isAllowed('https://x.example.org/x', apiHost: 'api.example.org'), isFalse);
    });
  });

  group('CloudItem 解析的容错', () {
    test('数字/数字字符串/布尔混用都能解析，缺字段给默认值', () {
      final item = CloudItem.fromJson({
        'id': '12',
        'content_type': 'text',
        'created_at': 1760000000000,
        'is_starred': true,
        'has_image': 0,
      });
      expect(item.id, 12);
      expect(item.isStarred, isTrue);
      expect(item.hasImage, isFalse);
      expect(item.preview, '');
      expect(item.tags, isEmpty);
      expect(item.spaceId, isNull);
    });

    test('parseList 容忍非数组、非对象元素与 id 无效的条目', () {
      expect(CloudItem.parseList(null), isEmpty);
      expect(CloudItem.parseList('x'), isEmpty);
      expect(
        CloudItem.parseList([
          1,
          null,
          {'id': 0, 'content_type': 'text'},
          {'id': 5, 'content_type': 'text'},
        ]).map((i) => i.id),
        [5],
      );
    });
  });
}
