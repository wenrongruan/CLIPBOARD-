/// 毫秒时间戳 → 「刚刚 / 5 分钟前 / 3 小时前 / 昨天 / 4 天前 / 11-02 / 2025-11-02」。
///
/// 不依赖 intl：只需要这几档中文相对时间。[now] 可注入，便于测试。
String formatRelativeTime(int millisSinceEpoch, {DateTime? now}) {
  if (millisSinceEpoch <= 0) return '';
  final current = now ?? DateTime.now();
  final then = DateTime.fromMillisecondsSinceEpoch(millisSinceEpoch);
  final diff = current.difference(then);

  // 设备时钟略有偏差时，"未来"的时间当作刚刚，而不是显示负数。
  if (diff.inSeconds < 60) return '刚刚';
  if (diff.inMinutes < 60) return '${diff.inMinutes} 分钟前';
  if (diff.inHours < 24 && current.day == then.day) return '${diff.inHours} 小时前';

  final today = DateTime(current.year, current.month, current.day);
  final thenDay = DateTime(then.year, then.month, then.day);
  final days = today.difference(thenDay).inDays;
  if (days == 1) return '昨天';
  if (days > 1 && days < 7) return '$days 天前';

  String two(int n) => n.toString().padLeft(2, '0');
  if (then.year == current.year) return '${two(then.month)}-${two(then.day)}';
  return '${then.year}-${two(then.month)}-${two(then.day)}';
}
