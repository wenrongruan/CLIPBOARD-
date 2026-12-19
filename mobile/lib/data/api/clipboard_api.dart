import 'dart:typed_data';

import '../models/cloud_item.dart';
import 'api_client.dart';
import 'cloud_api_error.dart';

/// 一页同步结果。
class SyncPage {
  const SyncPage({required this.items, required this.hasMore});

  final List<CloudItem> items;
  final bool hasMore;
}

/// 一页历史列表。
class ItemsPage {
  const ItemsPage({
    required this.items,
    required this.total,
    required this.page,
    required this.perPage,
  });

  final List<CloudItem> items;
  final int total;
  final int page;
  final int perPage;

  bool get hasMore => perPage > 0 && page * perPage < total;
}

int _parseInt(Object? raw, int fallback) {
  if (raw is int) return raw;
  if (raw is num) return raw.toInt();
  if (raw is String) return int.tryParse(raw.trim()) ?? fallback;
  return fallback;
}

/// 剪贴板条目接口。对应桌面端 `core/cloud/sync_client.py`。
///
/// 仅个人空间：请求不带 `space_id`（团队空间不在移动端 v1 范围内）。
class ClipboardApi {
  ClipboardApi(this._client);

  final ApiClient _client;

  /// 批量创建条目，返回服务端条目（含服务端 `id`）。
  ///
  /// 服务端按 (用户, 空间, content_hash) 去重：命中已有内容时回填既有行的 id，
  /// 所以这个接口是**幂等**的，可以安全地在 401 刷新令牌后重放。
  Future<List<CloudItem>> batchCreate(List<NewClipboardItem> items) async {
    final data = await _client.requestJson(
      'POST',
      '/api/v1/clipboard/batch',
      jsonBody: {'items': [for (final i in items) i.toJson()]},
      replayOn401: true,
    );
    return CloudItem.parseList(data['items']);
  }

  /// 增量拉取。服务端会**排除** [deviceId] 自己上传的条目，
  /// 所以本机推送成功后必须自己把条目写进本地缓存（桌面端同理）。
  Future<SyncPage> sync({
    required int sinceId,
    required String deviceId,
    int limit = 100,
  }) async {
    final data = await _client.requestJson(
      'GET',
      '/api/v1/clipboard/sync',
      query: {
        'since_id': sinceId,
        'device_id': deviceId,
        'limit': limit,
        'include_image_urls': 1,
      },
    );
    return SyncPage(
      items: CloudItem.parseList(data['items']),
      hasMore: data['has_more'] == true,
    );
  }

  /// 分页历史（含本机条目），支持服务端搜索。注意：**不带图片 URL**，
  /// 图片需要再调 [imageUrls]。
  Future<ItemsPage> listItems({
    int page = 1,
    int perPage = 20,
    String search = '',
  }) async {
    final data = await _client.requestJson(
      'GET',
      '/api/v1/clipboard/items',
      query: {
        'page': page,
        'per_page': perPage,
        if (search.trim().isNotEmpty) 'search': search.trim(),
      },
    );
    return ItemsPage(
      items: CloudItem.parseList(data['items']),
      total: _parseInt(data['total'], 0),
      page: _parseInt(data['page'], page),
      perPage: _parseInt(data['per_page'], perPage),
    );
  }

  Future<void> deleteItem(int id) async {
    await _client.send('DELETE', '/api/v1/clipboard/$id', replayOn401: true);
  }

  Future<void> toggleStar(int id, {bool? desired}) async {
    final result = await _client.requestJson(
      'PUT', '/api/v1/clipboard/$id/star',
      jsonBody: desired == null ? null : {'is_starred': desired},
    );
    if (desired != null && result.containsKey('is_starred') &&
        result['is_starred'] != desired && result['is_starred'] != (desired ? 1 : 0)) {
      throw const CloudApiError('收藏状态未确认，请刷新后重试');
    }
  }

  /// 上传图片本体（条目需已通过 [batchCreate] 创建）。服务端上限 10MB，
  /// 调用方应先按桌面端 `compress_for_cloud` 的规格压缩（长边 ≤2048、JPEG q85）。
  Future<void> uploadImage(int id, Uint8List bytes) async {
    await _client.send(
      'POST',
      '/api/v1/clipboard/$id/image',
      bodyBytes: bytes,
      headers: const {'Content-Type': 'application/octet-stream'},
    );
  }

  /// 取图片的 presigned URL（原图 + 缩略图，1 小时过期，不要持久化 URL 本身）。
  Future<ImageUrls> imageUrls(int id) async {
    final data = await _client.requestJson('GET', '/api/v1/clipboard/$id/image-url');
    final url = data['url'];
    if (url is! String || url.isEmpty) {
      throw const CloudApiError('服务端未返回图片地址');
    }
    final thumb = data['thumbnail_url'];
    return ImageUrls(url: url, thumbnailUrl: thumb is String && thumb.isNotEmpty ? thumb : url);
  }

  Future<List<int>?> downloadImage(String url) => _client.downloadImageBytes(url);
}
