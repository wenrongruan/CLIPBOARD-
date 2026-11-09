import 'dart:convert';

import 'package:crypto/crypto.dart';

/// 内容哈希：`sha256(原始字节).hex` 的前 32 位。
///
/// 必须与桌面端 `utils/hash_utils.py:compute_content_hash` 逐字节一致——服务端按
/// (用户, 空间, content_hash) 唯一键去重，两端算法一旦不同，同一段内容就会各存一份。
/// 跨端对照数据见 `test/fixtures/hash_vectors.json`（由 `scripts/gen_hash_vectors.py` 生成）。
///
/// 约束（桌面端同样遵守）：
/// - 文本先按 UTF-8 编码（Dart 字符串是 UTF-16，emoji 是代理对，不能直接按码元处理）
/// - 不做任何 Unicode 归一化、不 trim、不改换行
String computeContentHash(Object data) {
  final List<int> bytes;
  if (data is String) {
    bytes = utf8.encode(data);
  } else if (data is List<int>) {
    bytes = data;
  } else {
    throw ArgumentError.value(data, 'data', '只支持 String 或字节数组');
  }
  return sha256.convert(bytes).toString().substring(0, 32);
}

/// 条目预览，对应桌面端 `TextClipboardItem.get_display_preview`：
/// 换行替换成空格、去首尾空白，超过 [maxLength] 个**字符**则截断并追加 `...`。
///
/// 按 Unicode 码点截断（Python 的切片语义），而不是 UTF-16 码元，
/// 否则会把 emoji 劈成两半，产生非法字符串。
String displayPreview(String text, {int maxLength = 100}) {
  final cleaned = text.replaceAll('\n', ' ').trim();
  final runes = cleaned.runes;
  if (runes.length > maxLength) {
    return '${String.fromCharCodes(runes.take(maxLength))}...';
  }
  return cleaned;
}

/// 图片条目的固定预览文案（桌面端 `ImageClipboardItem.get_display_preview`）。
const String imagePreview = '[图片]';
