import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/domain/content_detect.dart';
import 'package:mobile/domain/time_format.dart';

void main() {
  group('detectContent：验证码', () {
    String? code(String text) {
      final d = detectContent(text);
      return d.kind == ContentKind.verificationCode ? d.value : null;
    }

    test('典型短信', () {
      expect(code('【某某】您的验证码是 123456，5分钟内有效，请勿泄露。'), '123456');
      expect(code('Your verification code is 8842. Do not share it.'), '8842');
      expect(code('G-482913 is your Google verification code'), '482913');
      expect(code('Your OTP: 7391'), '7391');
    });

    test('没有关键词的数字不是验证码（手机号/金额/年份不能误判）', () {
      expect(code('我的手机号 13800138000'), isNull);
      expect(code('订单金额 12345 元'), isNull);
      expect(code('2026'), isNull);
      expect(code('123456'), isNull);
    });

    test('有关键词但数字串不止一个：宁可不提示', () {
      expect(code('验证码 123456，订单号 998877'), isNull);
    });

    test('有关键词但没有 4–8 位数字：不提示；超过 8 位的长数字串不算', () {
      expect(code('请输入验证码'), isNull);
      expect(code('验证码 123'), isNull);
      expect(code('验证码 123456789'), isNull);
    });

    test('超长文本里的巧合不算', () {
      expect(code('${'x' * 300} 验证码 123456'), isNull);
    });

    test('空/空白', () {
      expect(detectContent(null).kind, ContentKind.plain);
      expect(detectContent('   ').kind, ContentKind.plain);
    });
  });

  group('detectContent：链接', () {
    test('整段就是一个链接才算', () {
      final d = detectContent('  https://www.jlike.com/a?b=1#c ');
      expect(d.kind, ContentKind.url);
      expect(d.value, 'https://www.jlike.com/a?b=1#c');
    });

    test('文字里夹着链接、或带空格的不算', () {
      expect(detectContent('看这个 https://a.com').kind, ContentKind.plain);
      expect(detectContent('https://a.com 和 https://b.com').kind, ContentKind.plain);
      expect(detectContent('ftp://a.com').kind, ContentKind.plain);
    });
  });

  group('formatRelativeTime', () {
    final now = DateTime(2026, 11, 10, 15, 30);
    String fmt(DateTime t) => formatRelativeTime(t.millisecondsSinceEpoch, now: now);

    test('分钟/小时/昨天/几天前', () {
      expect(fmt(now.subtract(const Duration(seconds: 20))), '刚刚');
      expect(fmt(now.subtract(const Duration(minutes: 5))), '5 分钟前');
      expect(fmt(now.subtract(const Duration(hours: 3))), '3 小时前');
      expect(fmt(DateTime(2026, 11, 9, 23, 0)), '昨天');
      expect(fmt(DateTime(2026, 11, 6, 9, 0)), '4 天前');
    });

    test('更早：同年 MM-DD，跨年带年份', () {
      expect(fmt(DateTime(2026, 10, 2, 9, 0)), '10-02');
      expect(fmt(DateTime(2025, 12, 31, 9, 0)), '2025-12-31');
    });

    test('时钟偏差的未来时间显示「刚刚」，无效时间返回空串', () {
      expect(fmt(now.add(const Duration(minutes: 3))), '刚刚');
      expect(formatRelativeTime(0, now: now), '');
    });
  });
}
