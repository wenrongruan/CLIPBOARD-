import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/core/content_hash.dart';

/// 与桌面端的去重契约：对照数据由 `scripts/gen_hash_vectors.py` 用
/// `utils/hash_utils.py` 生成，这里逐条核对 Dart 实现的输出。
void main() {
  final fixture = jsonDecode(
    File('test/fixtures/hash_vectors.json').readAsStringSync(),
  ) as Map<String, dynamic>;
  final vectors = (fixture['vectors'] as List).cast<Map<String, dynamic>>();

  group('computeContentHash 与桌面端逐条一致', () {
    test('对照数据非空', () {
      expect(vectors, isNotEmpty);
    });

    for (final v in vectors) {
      test(v['name'] as String, () {
        final Object input;
        switch (v['kind']) {
          case 'text':
            input = v['text'] as String;
          case 'text_repeat':
            input = (v['unit'] as String) * (v['repeat'] as int);
          case 'bytes':
            input = base64Decode(v['base64'] as String);
          default:
            fail('未知样本类型: ${v['kind']}');
        }
        expect(computeContentHash(input), v['expected']);
      });
    }
  });

  group('哈希的几条硬约束', () {
    test('NFC 与 NFD 不能被归一化成同一个哈希', () {
      expect(
        computeContentHash('café'),
        isNot(computeContentHash('café')),
      );
    });

    test('换行与首尾空白都参与哈希', () {
      expect(computeContentHash('a\r\nb'), isNot(computeContentHash('a\nb')));
      expect(computeContentHash('a '), isNot(computeContentHash('a')));
    });

    test('输出固定为 32 位小写十六进制', () {
      expect(computeContentHash('x'), matches(RegExp(r'^[0-9a-f]{32}$')));
    });

    test('不支持的类型会报错而不是静默算错', () {
      expect(() => computeContentHash(42), throwsArgumentError);
    });
  });

  group('displayPreview 对齐桌面端 get_display_preview', () {
    test('换行变空格并去首尾空白', () {
      expect(displayPreview('  a\nb  '), 'a b');
    });

    test('恰好 100 个字符不截断，101 个才截断并加省略号', () {
      expect(displayPreview('a' * 100), 'a' * 100);
      expect(displayPreview('a' * 101), '${'a' * 100}...');
    });

    test('按码点截断：不会把 emoji 劈成两半', () {
      // 99 个 a + 1 个 emoji（2 个 UTF-16 码元）+ 多余字符
      final text = '${'a' * 99}👍🏽bc';
      final preview = displayPreview(text);
      // 第 100 个字符是 👍，🏽（肤色修饰符）是第 101 个字符，被截掉
      expect(preview, '${'a' * 99}👍...');
      // 结果必须是合法字符串：重新编码解码不丢字符
      expect(utf8.decode(utf8.encode(preview)), preview);
    });

    test('只替换 \\n，\\r 保留（与桌面端一致）', () {
      expect(displayPreview('a\r\nb'), 'a\r b');
    });
  });
}
