import 'cloud_api_error.dart';

/// 把服务端错误翻译成面向用户的中文提示。
///
/// 服务端的 `error` 字段是英文且面向开发者（如 `Invalid email or password`），
/// 不能直接展示。网络层错误（statusCode == 0）的文案本身已经是中文，原样返回。
///
/// 合规：设备超限的文案**不提「升级」「购买」**——v1 不出现任何付费引导，
/// 以避开 App Store 3.1.1/3.1.3 与 Google Play 结算政策（见方案「合规与文案」）。
String describeApiError(CloudApiError e) {
  if (e.isNetworkError) return e.message;

  final msg = e.message.toLowerCase();
  switch (e.statusCode) {
    case 400:
      if (msg.contains('invalid email')) return '邮箱格式不正确';
      if (msg.contains('at least 8')) return '密码至少需要 8 位';
      if (msg.contains('required')) return '请填写邮箱和密码';
      return '请求有误，请检查输入后重试';
    case 401:
      if (msg.contains('invalid email or password')) return '邮箱或密码错误';
      return '登录已失效，请重新登录';
    case 402:
      return '当前账号暂不可执行此操作，请稍后再试';
    case 403:
      if (e.isDeviceLimitReached) {
        final max = e.payload['max_devices'];
        final limit = max == null ? '' : '（上限 $max 台）';
        return '已登录设备数量达到上限$limit，请先在「设备管理」里移除不用的设备';
      }
      return '没有权限执行该操作';
    case 404:
      return '内容不存在或已被删除';
    case 409:
      if (msg.contains('already registered')) return '该邮箱已注册，请直接登录';
      return '操作冲突，请刷新后重试';
    case 413:
      return '内容太大，无法上传';
    case 422:
      return '提交的数据格式有误，请检查后重试';
    case 429:
      if (msg.contains('15 minutes')) return '尝试次数过多，请 15 分钟后再试';
      return '操作太频繁，请稍后再试';
  }
  if (e.statusCode >= 500) return '服务器暂时不可用，请稍后重试';
  return '请求失败，请稍后重试';
}
