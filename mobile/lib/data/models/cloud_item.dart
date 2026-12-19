import '../../core/content_hash.dart';

enum ItemType { text, image, unknown }

ItemType _parseType(Object? raw) {
  switch (raw) {
    case 'TEXT':
    case 'text':
      return ItemType.text;
    case 'IMAGE':
    case 'image':
      return ItemType.image;
    default:
      return ItemType.unknown;
  }
}

/// MySQL 的 BIGINT/TINYINT 经 PDO 可能以数字或数字字符串返回，两种都要接受。
int _asInt(Object? v, [int fallback = 0]) {
  if (v is int) return v;
  if (v is num) return v.toInt();
  if (v is String) return int.tryParse(v) ?? fallback;
  if (v is bool) return v ? 1 : 0;
  return fallback;
}

String _asString(Object? v) => v == null ? '' : '$v';

/// 服务端返回的剪贴板条目（`/clipboard/sync`、`/clipboard/items`、`/clipboard/batch`）。
class CloudItem {
  const CloudItem({
    required this.id,
    required this.type,
    required this.contentHash,
    required this.preview,
    required this.deviceId,
    required this.deviceName,
    required this.createdAt,
    required this.isStarred,
    required this.hasImage,
    this.textContent,
    this.imageUrl,
    this.spaceId,
    this.sourceApp = '',
    this.sourceTitle = '',
    this.tags = const [],
  });

  /// 服务端自增 id，同时是同步游标。
  final int id;
  final ItemType type;
  final String? textContent;
  final String contentHash;
  final String preview;
  final String deviceId;
  final String deviceName;

  /// 毫秒时间戳（与桌面端 `created_at` 一致）。
  final int createdAt;
  final bool isStarred;
  final bool hasImage;

  /// 仅当请求带 `include_image_urls=1` 且条目有图时返回；presigned，1 小时过期。
  final String? imageUrl;
  final String? spaceId;
  final String sourceApp;
  final String sourceTitle;
  final List<String> tags;

  bool get isText => type == ItemType.text;
  bool get isImage => type == ItemType.image;

  factory CloudItem.fromJson(Map<String, dynamic> json) {
    final tags = json['tags'];
    final text = json['text_content'];
    final image = json['image_url'];
    final space = json['space_id'];
    return CloudItem(
      id: _asInt(json['id']),
      type: _parseType(json['content_type']),
      textContent: text == null ? null : '$text',
      contentHash: _asString(json['content_hash']),
      preview: _asString(json['preview']),
      deviceId: _asString(json['device_id']),
      deviceName: _asString(json['device_name']),
      createdAt: _asInt(json['created_at']),
      isStarred: _asInt(json['is_starred']) != 0,
      hasImage: json['has_image'] == true || _asInt(json['has_image']) != 0,
      imageUrl: image == null || '$image'.isEmpty ? null : '$image',
      spaceId: space == null || '$space'.isEmpty ? null : '$space',
      sourceApp: _asString(json['source_app']),
      sourceTitle: _asString(json['source_title']),
      tags: tags is List ? [for (final t in tags) '$t'] : const [],
    );
  }

  /// 解析条目数组，丢弃无法识别的类型（比如未来新增的类型），避免整页同步被一条坏数据拖垮。
  static List<CloudItem> parseList(Object? raw) {
    if (raw is! List) return const [];
    return [
      for (final e in raw)
        if (e is Map<String, dynamic>) CloudItem.fromJson(e),
    ].where((i) => i.type != ItemType.unknown && i.id > 0).toList();
  }
}

/// 待上传的新条目，字段与桌面端 `cloud_sync_service.do_push` 组装的 payload 一致。
class NewClipboardItem {
  const NewClipboardItem._({
    required this.type,
    required this.textContent,
    required this.contentHash,
    required this.preview,
    required this.deviceId,
    required this.deviceName,
    required this.createdAt,
  });

  final ItemType type;
  final String? textContent;
  final String contentHash;
  final String preview;
  final String deviceId;
  final String deviceName;
  final int createdAt;

  factory NewClipboardItem.text({
    required String text,
    required String deviceId,
    required String deviceName,
    int? createdAtMs,
  }) {
    return NewClipboardItem._(
      type: ItemType.text,
      textContent: text,
      contentHash: computeContentHash(text),
      preview: displayPreview(text),
      deviceId: deviceId,
      deviceName: deviceName,
      createdAt: createdAtMs ?? DateTime.now().millisecondsSinceEpoch,
    );
  }

  /// 图片条目：哈希对**原始字节**计算（与桌面端一致），上传前再压缩；
  /// 图片本体不走 batch，创建条目后单独 `POST /clipboard/{id}/image`。
  factory NewClipboardItem.image({
    required List<int> originalBytes,
    required String deviceId,
    required String deviceName,
    int? createdAtMs,
  }) {
    return NewClipboardItem._(
      type: ItemType.image,
      textContent: null,
      contentHash: computeContentHash(originalBytes),
      preview: imagePreview,
      deviceId: deviceId,
      deviceName: deviceName,
      createdAt: createdAtMs ?? DateTime.now().millisecondsSinceEpoch,
    );
  }

  Map<String, dynamic> toJson() => {
        'content_type': type == ItemType.image ? 'image' : 'text',
        'text_content': textContent,
        'content_hash': contentHash,
        'preview': preview,
        'device_id': deviceId,
        'device_name': deviceName,
        'created_at': createdAt,
        'is_starred': false,
      };
}

/// `GET /clipboard/{id}/image-url` 的返回：原图 + 400px 缩略图，均为 presigned。
class ImageUrls {
  const ImageUrls({required this.url, required this.thumbnailUrl});

  final String url;
  final String thumbnailUrl;
}

/// `GET /devices` 的一项。
class CloudDevice {
  const CloudDevice({
    required this.deviceId,
    required this.deviceName,
    required this.platform,
    required this.lastSeenAt,
  });

  final String deviceId;
  final String deviceName;
  final String platform;
  final String lastSeenAt;

  factory CloudDevice.fromJson(Map<String, dynamic> json) => CloudDevice(
        deviceId: _asString(json['device_id']),
        deviceName: _asString(json['device_name']),
        platform: _asString(json['platform']),
        lastSeenAt: _asString(json['last_seen_at']),
      );
}
