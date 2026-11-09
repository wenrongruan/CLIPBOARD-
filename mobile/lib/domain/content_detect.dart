/// 条目内容识别，用于在列表上给出「一键复制验证码」之类的快捷操作。
enum ContentKind { plain, verificationCode, url }

class DetectedContent {
  const DetectedContent(this.kind, {this.value});

  final ContentKind kind;

  /// 验证码本身（仅 [ContentKind.verificationCode]）或链接（[ContentKind.url]）。
  final String? value;

  static const plain = DetectedContent(ContentKind.plain);
}

// 验证码短信的常见关键词。必须同时出现关键词，否则手机号、年份、金额、订单号
// 都会被误判成验证码，给用户一个错误的「复制验证码」按钮比没有按钮更糟。
final _codeKeywords = RegExp(
  r'验证码|校验码|动态码|安全码|确认码|口令|verification|verify|one[- ]?time|otp|passcode|security code|\bcode\b',
  caseSensitive: false,
);

// 4–8 位、前后都不是数字的数字串。
final _digitRun = RegExp(r'(?<!\d)\d{4,8}(?!\d)');

final _singleUrl = RegExp(r'^https?://[^\s]+$', caseSensitive: false);

/// 验证码短信通常很短；超长文本里出现关键词和数字大概率只是巧合。
const _maxCodeTextLength = 200;

DetectedContent detectContent(String? text) {
  final t = (text ?? '').trim();
  if (t.isEmpty) return DetectedContent.plain;

  if (_singleUrl.hasMatch(t)) {
    return DetectedContent(ContentKind.url, value: t);
  }

  if (t.length <= _maxCodeTextLength && _codeKeywords.hasMatch(t)) {
    final matches = _digitRun.allMatches(t).toList();
    // 只有一个候选才认：出现多个数字串时无法确定哪个是验证码，宁可不提示。
    if (matches.length == 1) {
      return DetectedContent(ContentKind.verificationCode, value: matches.single.group(0));
    }
  }
  return DetectedContent.plain;
}
