import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:mobile/app/app.dart';
import 'package:mobile/app/device_identity.dart';
import 'package:mobile/data/auth/token_store.dart';

import 'harness.dart';

Map<String, dynamic> textItem(int id, String text, {String device = 'MacBook', int? createdAt, bool starred = false}) => {
      'id': id,
      'content_type': 'text',
      'text_content': text,
      'content_hash': 'h$id',
      'preview': text,
      'device_id': 'd-mac',
      'device_name': device,
      'created_at': createdAt ?? DateTime.now().millisecondsSinceEpoch,
      'is_starred': starred ? 1 : 0,
      'has_image': false,
      'tags': <String>[],
    };

/// 模拟 jlike.com 的剪贴板/账号/设备接口，行为对齐真实服务端（分页、服务端搜索、403 设备超限等）。
class StubServer {
  StubServer({List<Map<String, dynamic>>? items}) : items = items ?? [];

  List<Map<String, dynamic>> items;
  final List<http.Request> requests = [];

  bool acknowledgeUpload = true;
  int loginStatus = 200;
  int registerStatus = 200;
  int deviceStatus = 200;
  int deleteStatus = 200;
  int starStatus = 200;
  int meStatus = 200;
  int refreshStatus = 200;
  int itemsStatus = 200;
  bool offline = false;

  /// 为 true 时，所有带 `Bearer expired` 的请求都返回 401（模拟令牌失效）。
  bool rejectAccessToken = false;

  Iterable<http.Request> where(String method, String path) =>
      requests.where((r) => r.method == method && r.url.path == path);

  Future<http.Response> handle(http.Request r) async {
    requests.add(r);
    if (offline) throw const SocketException('offline');
    final path = r.url.path;
    final key = '${r.method} $path';

    if (rejectAccessToken && r.headers['Authorization'] != null && path != '/api/v1/auth/refresh') {
      return jsonResponse(401, {'success': false, 'error': 'Invalid token'});
    }

    switch (key) {
      case 'POST /api/v1/auth/login':
        if (loginStatus != 200) {
          return jsonResponse(loginStatus, {'success': false, 'error': 'Invalid email or password'});
        }
        return jsonResponse(200, {'success': true, 'token': 'acc-1', 'refresh_token': 'ref-1'});
      case 'POST /api/v1/auth/register':
        if (registerStatus == 409) {
          return jsonResponse(409, {'success': false, 'error': 'Email already registered'});
        }
        return jsonResponse(200, {'success': true, 'token': 'acc-1', 'refresh_token': 'ref-1'});
      case 'POST /api/v1/auth/refresh':
        if (refreshStatus != 200) return jsonResponse(refreshStatus, {'success': false, 'error': 'Invalid refresh token'});
        return jsonResponse(200, {'success': true, 'token': 'acc-2', 'refresh_token': 'ref-2'});
      case 'POST /api/v1/auth/logout':
        return jsonResponse(200, {'success': true});
      case 'GET /api/v1/auth/me':
        if (meStatus != 200) return jsonResponse(meStatus, {'success': false, 'error': 'nope'});
        return jsonResponse(200, {'success': true, 'id': 'u1', 'email': 'me@example.com', 'display_name': 'me'});
      case 'POST /api/v1/devices':
        if (deviceStatus == 403) {
          return jsonResponse(403, {
            'success': false,
            'error': 'Device limit reached. Please upgrade your plan.',
            'max_devices': 2,
            'current': 2,
          });
        }
        return jsonResponse(200, {
          'success': true,
          'device': {'device_id': 'x', 'device_name': 'x', 'platform': 'ios', 'last_seen_at': 'x'},
        });
      case 'GET /api/v1/devices':
        return jsonResponse(200, {
          'success': true,
          'devices': [
            {'device_id': 'dev-test', 'device_name': 'iPhone 15', 'platform': 'ios', 'last_seen_at': '2026-11-10 10:00:00'},
            {'device_id': 'd-mac', 'device_name': 'MacBook', 'platform': 'macOS', 'last_seen_at': '2026-11-10 09:00:00'},
          ],
        });
      case 'POST /api/v1/clipboard/batch':
        final row = Map<String, dynamic>.from(jsonDecode(r.body)['items'].single);
        row['id'] = items.length + 1;
        if (acknowledgeUpload) items.insert(0, row);
        return jsonResponse(200, {'success': true, 'items': [if (acknowledgeUpload) row]});
      case 'GET /api/v1/clipboard/items':
        if (itemsStatus != 200) return jsonResponse(itemsStatus, {'success': false, 'error': 'boom'});
        return _items(r);
    }

    final idMatch = RegExp(r'^/api/v1/clipboard/(\d+)$').firstMatch(path);
    if (idMatch != null && r.method == 'DELETE') {
      if (deleteStatus != 200) return jsonResponse(deleteStatus, {'success': false, 'error': 'boom'});
      items.removeWhere((i) => i['id'] == int.parse(idMatch.group(1)!));
      return jsonResponse(200, {'success': true});
    }
    if (RegExp(r'^/api/v1/clipboard/\d+/star$').hasMatch(path) && r.method == 'PUT') {
      if (starStatus != 200) return jsonResponse(starStatus, {'success': false, 'error': 'boom'});
      return jsonResponse(200, {'success': true});
    }
    return jsonResponse(404, {'success': false, 'error': 'Not found: $key'});
  }

  http.Response _items(http.Request r) {
    final q = r.url.queryParameters;
    final page = int.parse(q['page'] ?? '1');
    final perPage = int.parse(q['per_page'] ?? '20');
    final search = (q['search'] ?? '').toLowerCase();
    final filtered = search.isEmpty
        ? items
        : items.where((i) => ('${i['text_content']}').toLowerCase().contains(search)).toList();
    final start = (page - 1) * perPage;
    final slice = filtered.skip(start).take(perPage).toList();
    return jsonResponse(200, {
      'success': true,
      'items': slice,
      'total': filtered.length,
      'page': page,
      'per_page': perPage,
    });
  }
}

/// 把 [AppServices] 接到 [StubServer] 上（内存令牌 + 固定设备身份）。
Future<AppServices> buildServices(
  StubServer server, {
  TokenPair? tokens,
}) {
  return AppServices.create(
    tokenStore: MemoryTokenStore(tokens),
    deviceOverride: const DeviceIdentity(deviceId: 'dev-test', deviceName: 'iPhone 15', platform: 'ios'),
    httpClient: MockClient(server.handle),
  );
}

String bodyOf(http.Request r) => utf8.decode(r.bodyBytes);
