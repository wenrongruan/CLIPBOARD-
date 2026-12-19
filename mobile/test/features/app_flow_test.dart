import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:mobile/app/app.dart';
import 'package:mobile/data/auth/token_store.dart';
import 'package:mobile/features/auth/session_controller.dart';
import 'package:mobile/features/history/history_controller.dart';
import 'package:mobile/features/history/history_screen.dart';

import '../support/stub_server.dart';

Future<void> signIn(WidgetTester tester, {String password = 'password123'}) async {
  await tester.enterText(find.widgetWithText(TextFormField, '邮箱'), 'me@example.com');
  await tester.enterText(find.widgetWithText(TextFormField, '密码'), password);
  await tester.tap(find.widgetWithText(FilledButton, '登录'));
  await tester.pumpAndSettle();
}

/// 是否出现了任何付费引导文案。v1 不允许出现（App Store 3.1.1/3.1.3、Play 结算政策）。
bool hasPaymentSteering(WidgetTester tester) {
  const banned = ['升级', '购买', '订阅', '付费', '价格', 'upgrade', 'purchase', 'subscribe'];
  final texts = tester.widgetList<Text>(find.byType(Text)).map((t) => t.data ?? '').join('\n').toLowerCase();
  return banned.any(texts.contains);
}

void main() {
  group('登录', () {
    testWidgets('空表单：提示必填，且不发任何网络请求', (tester) async {
      final server = StubServer();
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();

      await tester.tap(find.widgetWithText(FilledButton, '登录'));
      await tester.pumpAndSettle();
      expect(find.text('请输入邮箱'), findsOneWidget);
      expect(find.text('请输入密码'), findsOneWidget);
      expect(server.requests, isEmpty);
    });

    testWidgets('邮箱格式不对 / 注册时密码按字节数少于 8：本地拦截', (tester) async {
      final server = StubServer();
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();

      await tester.enterText(find.widgetWithText(TextFormField, '邮箱'), 'not-an-email');
      await tester.tap(find.widgetWithText(FilledButton, '登录'));
      await tester.pumpAndSettle();
      expect(find.text('邮箱格式不正确'), findsOneWidget);

      // 切到注册：服务端按 strlen（字节）校验，3 个汉字 = 9 字节，应当通过；"abc" = 3 字节，应当拦截。
      await tester.tap(find.text('没有账号？注册'));
      await tester.pumpAndSettle();
      await tester.enterText(find.widgetWithText(TextFormField, '邮箱'), 'me@example.com');
      await tester.enterText(find.widgetWithText(TextFormField, '密码'), 'abc');
      await tester.tap(find.widgetWithText(FilledButton, '注册并登录'));
      await tester.pumpAndSettle();
      expect(find.text('密码至少需要 8 位'), findsOneWidget);
      expect(server.requests, isEmpty);
    });

    testWidgets('密码错误：显示中文提示，仍停留在登录页，不保存令牌', (tester) async {
      final server = StubServer()..loginStatus = 401;
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      await signIn(tester);

      expect(find.text('邮箱或密码错误'), findsOneWidget);
      expect(find.byType(HistoryScreen), findsNothing);
      expect(await services.api.isAuthenticated, isFalse);
    });

    testWidgets('注册重复邮箱：显示「该邮箱已注册」', (tester) async {
      final server = StubServer()..registerStatus = 409;
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();

      await tester.tap(find.text('没有账号？注册'));
      await tester.pumpAndSettle();
      await tester.enterText(find.widgetWithText(TextFormField, '邮箱'), 'me@example.com');
      await tester.enterText(find.widgetWithText(TextFormField, '密码'), 'password123');
      await tester.tap(find.widgetWithText(FilledButton, '注册并登录'));
      await tester.pumpAndSettle();
      expect(find.text('该邮箱已注册，请直接登录'), findsOneWidget);
    });

    testWidgets('登录成功：进入历史页，并以 ios 平台注册本机设备', (tester) async {
      final server = StubServer(items: [textItem(1, '你好，世界')]);
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      await signIn(tester);

      expect(find.byType(HistoryScreen), findsOneWidget);
      expect(find.text('你好，世界'), findsOneWidget);
      final device = server.where('POST', '/api/v1/devices').single;
      expect(bodyOf(device), contains('"platform":"ios"'));
      expect(bodyOf(device), contains('"device_id":"dev-test"'));
      expect(services.session.deviceStatus.name, 'registered');
    });

    testWidgets('设备数超限：账号已登录成功，保持登录并给出可操作的提示，且没有付费引导', (tester) async {
      final server = StubServer(items: [textItem(1, 'hello')])..deviceStatus = 403;
      final services = await buildServices(server);
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      await signIn(tester);

      expect(find.byType(HistoryScreen), findsOneWidget, reason: '超限不是登录失败');
      expect(find.textContaining('设备数量达到上限'), findsOneWidget);
      expect(find.text('设备管理'), findsOneWidget);
      expect(hasPaymentSteering(tester), isFalse, reason: '服务端原文含 upgrade your plan，绝不能原样展示');
    });
  });

  group('会话恢复', () {
    testWidgets('启动时已有令牌：直接进入历史页', (tester) async {
      final server = StubServer(items: [textItem(1, 'cached')]);
      final services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'acc-1', refreshToken: 'ref-1'),
      );
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      expect(find.byType(HistoryScreen), findsOneWidget);
      expect(find.text('cached'), findsOneWidget);
    });

    testWidgets('启动时断网：保持登录（令牌还在），不能把用户踢回登录页', (tester) async {
      final server = StubServer()..offline = true;
      final services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'acc-1', refreshToken: 'ref-1'),
      );
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      expect(find.byType(HistoryScreen), findsOneWidget);
      expect(find.text('无法连接到云端服务器，请检查网络'), findsOneWidget);
      expect(await services.api.isAuthenticated, isTrue);
    });

    testWidgets('离线启动：不弹设备注册横幅；恢复联网后点重试，自动补注册本机设备', (tester) async {
      final server = StubServer(items: [textItem(1, 'later')])..offline = true;
      final services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'acc-1', refreshToken: 'ref-1'),
      );
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();

      // 纯网络失败用户无事可做：只有列表那一条错误提示，没有「设备管理」横幅。
      expect(find.byType(MaterialBanner), findsNothing);
      expect(find.text('无法连接到云端服务器，请检查网络'), findsOneWidget);
      expect(services.session.deviceStatus, DeviceStatus.unknown);

      server.offline = false;
      await tester.tap(find.widgetWithText(FilledButton, '重试'));
      await tester.pumpAndSettle();

      expect(find.text('later'), findsOneWidget);
      expect(services.session.deviceStatus, DeviceStatus.registered);
      expect(server.where('POST', '/api/v1/devices'), isNotEmpty);
    });

    testWidgets('令牌和刷新令牌都已失效：回到登录页并清除本地令牌', (tester) async {
      final server = StubServer()
        ..rejectAccessToken = true
        ..refreshStatus = 401;
      final services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'expired', refreshToken: 'dead'),
      );
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      expect(find.byType(HistoryScreen), findsNothing);
      expect(find.widgetWithText(FilledButton, '登录'), findsOneWidget);
      expect(await services.api.isAuthenticated, isFalse);
    });

    testWidgets('退出登录：回到登录页，令牌清除，上一个账号的列表不残留', (tester) async {
      final server = StubServer(items: [textItem(1, '上一个账号的内容')]);
      final services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'acc-1', refreshToken: 'ref-1'),
      );
      await tester.pumpWidget(SharedClipboardApp(services: services));
      await tester.pumpAndSettle();
      expect(find.text('上一个账号的内容'), findsOneWidget);

      await tester.tap(find.byTooltip('更多'));
      await tester.pumpAndSettle();
      await tester.tap(find.textContaining('退出登录'));
      await tester.pumpAndSettle();

      expect(find.widgetWithText(FilledButton, '登录'), findsOneWidget);
      expect(find.text('上一个账号的内容'), findsNothing);
      expect(await services.api.isAuthenticated, isFalse);
    });
  });

  group('历史页', () {
    late StubServer server;
    late AppServices services;
    late HistoryController history;
    final copied = <String>[];
    var haptics = 0;

    Future<void> pumpHistory(WidgetTester tester, List<Map<String, dynamic>> items) async {
      copied.clear();
      haptics = 0;
      server = StubServer(items: items);
      services = await buildServices(
        server,
        tokens: const TokenPair(accessToken: 'acc-1', refreshToken: 'ref-1'),
      );
      history = HistoryController(api: services.clipboard, searchDebounce: const Duration(milliseconds: 50));
      await tester.pumpWidget(MaterialApp(
        home: HistoryScreen(
          session: services.session,
          history: history,
          onOpenDevices: () {},
          writeClipboard: (text) async => copied.add(text),
          haptic: () async => haptics++,
        ),
      ));
      await tester.pumpAndSettle();
    }

    testWidgets('手动发送必须确认，缺失回执保留草稿，重试成功后刷新', (tester) async {
      await pumpHistory(tester, []);
      await tester.tap(find.byTooltip('发送文本到云端'));
      await tester.pumpAndSettle();
      await tester.enterText(find.descendant(of: find.byType(AlertDialog), matching: find.byType(TextField)), '云端样本');
      expect(server.requests.where((r) => r.url.path.endsWith('/batch')), isEmpty);
      server.acknowledgeUpload = false;
      await tester.tap(find.text('确认发送'));
      await tester.pumpAndSettle();
      expect(find.textContaining('云端未确认'), findsOneWidget);
      expect(find.text('云端样本'), findsOneWidget);
      server.acknowledgeUpload = true;
      await tester.tap(find.text('确认发送'));
      await tester.pumpAndSettle();
      expect(find.byType(AlertDialog), findsNothing);
      expect(history.items.single.textContent, '云端样本');
    });

    testWidgets('点击条目：复制完整文本、触感反馈、提示「已复制」', (tester) async {
      await pumpHistory(tester, [textItem(1, '第一行\n第二行 完整内容')]);
      await tester.tap(find.textContaining('第一行'));
      await tester.pumpAndSettle();
      expect(copied, ['第一行\n第二行 完整内容']);
      expect(haptics, 1);
      expect(find.text('已复制'), findsOneWidget);
    });

    testWidgets('超长文本：列表只排版开头一段且不切断 emoji，复制仍是全文', (tester) async {
      final text = '${'a' * 1999}😀${'b' * 50000}';
      await pumpHistory(tester, [textItem(1, text)]);
      expect(tester.widget<Text>(find.textContaining('aaa')).data, 'a' * 1999);
      await tester.tap(find.textContaining('aaa'));
      await tester.pumpAndSettle();
      expect(copied, [text]);
    });

    testWidgets('验证码短信：出现「复制验证码」按钮，点击只复制数字', (tester) async {
      await pumpHistory(tester, [textItem(1, '【某某】您的验证码是 123456，5分钟内有效')]);
      expect(find.text('复制验证码 123456'), findsOneWidget);
      await tester.tap(find.text('复制验证码 123456'));
      await tester.pumpAndSettle();
      expect(copied, ['123456']);
      expect(find.text('已复制验证码'), findsOneWidget);
    });

    testWidgets('普通文本没有验证码按钮', (tester) async {
      await pumpHistory(tester, [textItem(1, '我的手机号 13800138000')]);
      expect(find.textContaining('复制验证码'), findsNothing);
    });

    testWidgets('图片条目：显示占位，点击提示暂不支持复制，不会写入空剪贴板', (tester) async {
      await pumpHistory(tester, [
        {...textItem(1, ''), 'content_type': 'image', 'text_content': null, 'preview': '[图片]', 'has_image': true},
      ]);
      expect(find.text('[图片]'), findsOneWidget);
      await tester.tap(find.text('[图片]'));
      await tester.pumpAndSettle();
      expect(copied, isEmpty);
      expect(find.text('暂不支持复制图片'), findsOneWidget);
    });

    testWidgets('空状态与搜索无结果使用不同文案', (tester) async {
      await pumpHistory(tester, []);
      expect(find.textContaining('在电脑上复制点什么'), findsOneWidget);

      server.items = [textItem(1, 'apple')];
      await tester.enterText(find.byType(SearchBar), 'zzz');
      await tester.pump(const Duration(milliseconds: 100));
      await tester.pumpAndSettle();
      expect(find.text('没有找到相关内容'), findsOneWidget);
    });

    testWidgets('搜索：防抖后带 search 参数请求，只显示匹配项', (tester) async {
      await pumpHistory(tester, [textItem(1, 'apple pie'), textItem(2, 'banana')]);
      await tester.enterText(find.byType(SearchBar), 'apple');
      await tester.pump(const Duration(milliseconds: 100));
      await tester.pumpAndSettle();
      expect(find.text('apple pie'), findsOneWidget);
      expect(find.text('banana'), findsNothing);
      expect(server.requests.last.url.queryParameters['search'], 'apple');
    });

    testWidgets('长按 → 删除 → 确认：调用服务端并从列表移除', (tester) async {
      await pumpHistory(tester, [textItem(1, 'keep'), textItem(2, 'remove me')]);
      await tester.longPress(find.text('remove me'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('删除'));
      await tester.pumpAndSettle();
      expect(find.text('删除这条内容？'), findsOneWidget);
      await tester.tap(find.widgetWithText(TextButton, '删除'));
      await tester.pumpAndSettle();

      expect(server.where('DELETE', '/api/v1/clipboard/2'), hasLength(1));
      expect(find.text('remove me'), findsNothing);
      expect(find.text('keep'), findsOneWidget);
    });

    testWidgets('删除时点取消：不调用服务端，条目还在', (tester) async {
      await pumpHistory(tester, [textItem(1, 'keep me')]);
      await tester.longPress(find.text('keep me'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('删除'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();
      expect(server.where('DELETE', '/api/v1/clipboard/1'), isEmpty);
      expect(find.text('keep me'), findsOneWidget);
    });

    testWidgets('删除失败：条目保留并提示', (tester) async {
      await pumpHistory(tester, [textItem(1, 'stubborn')]);
      server.deleteStatus = 500;
      await tester.longPress(find.text('stubborn'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('删除'));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(TextButton, '删除'));
      await tester.pumpAndSettle();
      expect(find.text('stubborn'), findsOneWidget);
      expect(find.text('服务器暂时不可用，请稍后重试'), findsOneWidget);
    });

    testWidgets('右滑复制：复制后条目仍在列表里', (tester) async {
      await pumpHistory(tester, [textItem(1, 'swipe copy')]);
      await tester.drag(find.text('swipe copy'), const Offset(500, 0));
      await tester.pumpAndSettle();
      expect(copied, ['swipe copy']);
      expect(find.text('swipe copy'), findsOneWidget);
    });

    testWidgets('左滑删除：确认后条目消失（Dismissible 不报「仍在树中」）', (tester) async {
      await pumpHistory(tester, [textItem(1, 'gone soon'), textItem(2, 'stay')]);
      await tester.drag(find.text('gone soon'), const Offset(-500, 0));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(TextButton, '删除'));
      await tester.pumpAndSettle();
      expect(find.text('gone soon'), findsNothing);
      expect(find.text('stay'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('长按 → 收藏：显示星标；服务端失败时回滚并提示', (tester) async {
      await pumpHistory(tester, [textItem(1, 'star me')]);
      await tester.longPress(find.text('star me'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('收藏'));
      await tester.pumpAndSettle();
      expect(find.byIcon(Icons.star), findsOneWidget);

      server.starStatus = 500;
      await tester.longPress(find.text('star me'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('取消收藏'));
      await tester.pumpAndSettle();
      expect(find.byIcon(Icons.star), findsOneWidget, reason: '失败后回滚：仍是已收藏');
      expect(find.text('服务器暂时不可用，请稍后重试'), findsOneWidget);
    });
  });
}
