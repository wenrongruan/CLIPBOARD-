import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:mobile/data/api/api_client.dart';
import 'package:mobile/data/api/clipboard_api.dart';
import 'package:mobile/data/auth/token_store.dart';
import 'package:mobile/features/history/history_controller.dart';

import '../support/stub_server.dart';

HistoryController controllerFor(
  StubServer server, {
  int pageSize = 20,
  Duration debounce = const Duration(milliseconds: 10),
}) {
  final client = ApiClient(
    baseUrl: 'https://www.jlike.com',
    tokenStore: MemoryTokenStore(const TokenPair(accessToken: 'a', refreshToken: 'r')),
    deviceId: 'dev-test',
    httpClient: MockClient(server.handle),
  );
  return HistoryController(api: ClipboardApi(client), pageSize: pageSize, searchDebounce: debounce);
}

List<Map<String, dynamic>> many(int n) => [for (var i = n; i >= 1; i--) textItem(i, 'item $i')];

void main() {
  group('分页', () {
    test('refresh 加载第一页；loadMore 追加后续页并在没有更多时停止', () async {
      final server = StubServer(items: many(45));
      final c = controllerFor(server);
      await c.refresh();
      expect(c.items.length, 20);
      expect(c.hasMore, isTrue);

      await c.loadMore();
      expect(c.items.length, 40);
      await c.loadMore();
      expect(c.items.length, 45);
      expect(c.hasMore, isFalse);

      final before = server.requests.length;
      await c.loadMore(); // 没有更多：不应再发请求
      expect(server.requests.length, before);
    });

    test('翻页期间有新条目插入导致相邻页重叠：按 id 去重，不出现重复行', () async {
      final server = StubServer(items: many(30));
      final c = controllerFor(server, pageSize: 10);
      await c.refresh();
      // 第一页返回之后、翻页之前，服务端新增了 3 条：整体后移，第二页会与第一页末尾重叠。
      server.items = [textItem(103, 'new 3'), textItem(102, 'new 2'), textItem(101, 'new 1'), ...server.items];
      await c.loadMore();
      final ids = c.items.map((i) => i.id).toList();
      expect(ids.toSet().length, ids.length, reason: '不应有重复 id');
    });

    test('首次加载失败：给出中文错误且列表为空；重试可恢复', () async {
      final server = StubServer(items: many(3))..itemsStatus = 500;
      final c = controllerFor(server);
      await c.refresh();
      expect(c.items, isEmpty);
      expect(c.error, '服务器暂时不可用，请稍后重试');

      server.itemsStatus = 200;
      await c.refresh();
      expect(c.error, isNull);
      expect(c.items.length, 3);
    });

    test('断网：错误文案直接是中文网络提示', () async {
      final server = StubServer(items: many(3))..offline = true;
      final c = controllerFor(server);
      await c.refresh();
      expect(c.error, '无法连接到云端服务器，请检查网络');
    });
  });

  group('搜索', () {
    test('防抖：连续输入只发一次带最终搜索词的请求', () async {
      final server = StubServer(items: many(10));
      final c = controllerFor(server, debounce: const Duration(milliseconds: 30));
      await c.refresh();
      server.requests.clear();

      c.setQuery('i');
      c.setQuery('it');
      c.setQuery('item 7');
      await Future<void>.delayed(const Duration(milliseconds: 120));

      final searches = server.where('GET', '/api/v1/clipboard/items').toList();
      expect(searches.length, 1);
      expect(searches.single.url.queryParameters['search'], 'item 7');
      expect(c.items.map((i) => i.textContent), ['item 7']);
    });

    test('防抖等待期间触发 loadMore：不能拿旧页码配新搜索词发请求（会把两次结果拼在一起）', () async {
      final server = StubServer(items: many(45));
      final c = controllerFor(server, debounce: const Duration(milliseconds: 50));
      await c.refresh();
      expect(c.hasMore, isTrue);
      server.requests.clear();

      c.setQuery('item 1'); // 进入防抖等待：此刻列表还是旧搜索词的结果
      await c.loadMore(); // 用户恰好滚到底

      expect(server.requests, isEmpty, reason: '防抖窗口内不应翻页');
      await Future<void>.delayed(const Duration(milliseconds: 120));
      // 防抖结束后只应有「新搜索词第 1 页」这一个请求，且结果里只有匹配项
      final searches = server.where('GET', '/api/v1/clipboard/items').toList();
      expect(searches.single.url.queryParameters['page'], '1');
      expect(c.items.every((i) => i.textContent!.contains('item 1')), isTrue);
    });

    test('清空搜索词立即恢复完整列表，不等防抖', () async {
      final server = StubServer(items: many(10));
      final c = controllerFor(server, debounce: const Duration(seconds: 5));
      await c.refresh();
      c.setQuery('item 7');
      c.setQuery('');
      await Future<void>.delayed(const Duration(milliseconds: 50));
      expect(c.items.length, 10);
      expect(c.isSearching, isFalse);
    });

    test('竞态：慢的旧搜索响应晚到，不能覆盖新搜索的结果', () async {
      // 用手动控制的 completer 让「旧搜索」的响应晚于「新搜索」到达。
      final gates = <String, Completer<void>>{};
      final server = StubServer(items: many(20));
      final client = ApiClient(
        baseUrl: 'https://www.jlike.com',
        tokenStore: MemoryTokenStore(const TokenPair(accessToken: 'a', refreshToken: 'r')),
        deviceId: 'd',
        httpClient: MockClient((r) async {
          final search = r.url.queryParameters['search'] ?? '';
          final gate = gates[search];
          if (gate != null) await gate.future;
          return server.handle(r);
        }),
      );
      final c = HistoryController(
        api: ClipboardApi(client),
        searchDebounce: const Duration(milliseconds: 1),
      );

      gates['item 1'] = Completer<void>(); // 旧搜索：被卡住
      c.setQuery('item 1');
      await Future<void>.delayed(const Duration(milliseconds: 20)); // 防抖触发，请求已发出并卡住

      c.setQuery('item 2'); // 新搜索：立刻返回
      await Future<void>.delayed(const Duration(milliseconds: 40));
      final afterNew = c.items.map((i) => i.textContent).toList();
      expect(afterNew, isNotEmpty);
      expect(afterNew.every((t) => t!.contains('item 2')), isTrue);

      gates['item 1']!.complete(); // 旧响应现在才到
      await Future<void>.delayed(const Duration(milliseconds: 40));
      expect(
        c.items.map((i) => i.textContent).every((t) => t!.contains('item 2')),
        isTrue,
        reason: '旧搜索的晚到响应不应覆盖新结果',
      );
    });
  });

  group('收藏与删除', () {
    test('收藏：乐观更新，服务端成功后保持', () async {
      final server = StubServer(items: many(3));
      final c = controllerFor(server);
      await c.refresh();
      final target = c.items.first;
      final error = await c.toggleStar(target);
      expect(error, isNull);
      expect(c.items.first.isStarred, isTrue);
      expect(server.where('PUT', '/api/v1/clipboard/${target.id}/star'), hasLength(1));
    });

    test('收藏失败：回滚到原状态并返回中文提示（服务端是「切换」语义，不回滚会和服务端相反）', () async {
      final server = StubServer(items: many(3))..starStatus = 500;
      final c = controllerFor(server);
      await c.refresh();
      final target = c.items.first;

      final listener = <bool>[];
      c.addListener(() => listener.add(c.items.first.isStarred));
      final error = await c.toggleStar(target);

      expect(error, '服务器暂时不可用，请稍后重试');
      expect(c.items.first.isStarred, isFalse);
      expect(listener, [true, false], reason: '先乐观置为已收藏，失败后回滚');
    });

    test('删除：服务端成功才移除；失败时条目保留（删除不可撤销，不做乐观删除）', () async {
      final server = StubServer(items: many(3))..deleteStatus = 500;
      final c = controllerFor(server);
      await c.refresh();
      final target = c.items.first;

      expect(await c.delete(target), isNotNull);
      expect(c.items.length, 3);

      server.deleteStatus = 200;
      expect(await c.delete(target), isNull);
      expect(c.items.length, 2);
      expect(c.items.any((i) => i.id == target.id), isFalse);
    });

    test('删除遇到 404（别的设备已删）：当成功处理并移除', () async {
      final server = StubServer(items: many(3));
      final c = controllerFor(server);
      await c.refresh();
      final target = c.items.first;
      server.deleteStatus = 404;
      expect(await c.delete(target), isNull);
      expect(c.items.any((i) => i.id == target.id), isFalse);
    });

    test('deleteOnServer 不改本地列表，removeLocal 才改（配合 Dismissible）', () async {
      final server = StubServer(items: many(3));
      final c = controllerFor(server);
      await c.refresh();
      final target = c.items.first;
      expect(await c.deleteOnServer(target), isNull);
      expect(c.items.length, 3);
      c.removeLocal(target.id);
      expect(c.items.length, 2);
    });
  });

  test('dispose 之后晚到的响应不会再通知监听者（不抛异常）', () async {
    final gate = Completer<void>();
    final server = StubServer(items: many(3));
    final client = ApiClient(
      baseUrl: 'https://www.jlike.com',
      tokenStore: MemoryTokenStore(const TokenPair(accessToken: 'a', refreshToken: 'r')),
      deviceId: 'd',
      httpClient: MockClient((http.Request r) async {
        await gate.future;
        return server.handle(r);
      }),
    );
    final c = HistoryController(api: ClipboardApi(client));
    final pending = c.refresh();
    c.dispose();
    gate.complete();
    await pending; // 不应抛 "used after being disposed"
  });
}
