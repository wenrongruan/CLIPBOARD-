import 'dart:async';

import 'package:flutter/foundation.dart';

import '../../data/api/clipboard_api.dart';
import '../../data/api/cloud_api_error.dart';
import '../../data/api/error_messages.dart';
import '../../data/models/cloud_item.dart';

/// 历史列表：分页、服务端搜索、收藏/删除（乐观更新，失败回滚）。
///
/// 列表直接用服务端 `GET /clipboard/items`（含本机上传的条目，且支持 `search`），
/// 而不是 `/clipboard/sync`——后者会排除本机条目，只适合做增量同步。
class HistoryController extends ChangeNotifier {
  HistoryController({
    required this.api,
    this.pageSize = 20,
    this.searchDebounce = const Duration(milliseconds: 350),
  });

  final ClipboardApi api;
  final int pageSize;
  final Duration searchDebounce;

  List<CloudItem> _items = const [];
  bool _loading = false;
  bool _loadingMore = false;
  bool _hasMore = false;
  int _page = 0;
  String _query = '';
  String? _error;
  String? _loadMoreError;
  final Set<int> _starringIds = {};
  bool _disposed = false;

  /// 每次发起「重新加载」就自增。晚到的旧响应对不上当前代数就丢弃，
  /// 否则快速输入搜索词时，慢的旧请求会覆盖掉新结果。
  int _generation = 0;
  Timer? _debounce;

  List<CloudItem> get items => _items;
  bool get loading => _loading;
  bool get loadingMore => _loadingMore;
  bool get hasMore => _hasMore;
  String get query => _query;
  String? get error => _error;
  String? get loadMoreError => _loadMoreError;
  bool get isSearching => _query.isNotEmpty;

  /// 只有服务端明确确认同一条个人记录才清空发送草稿。
  Future<String?> sendText(NewClipboardItem item) async {
    if (_disposed || (item.textContent ?? '').trim().isEmpty) return '请输入文本';
    try {
      final rows = await api.batchCreate([item]);
      if (rows.length != 1 || rows.single.id <= 0 || !rows.single.isText ||
          rows.single.spaceId != null || rows.single.contentHash != item.contentHash) {
        return '云端未确认保存，请检查容量后重试';
      }
      return null;
    } on CloudApiError catch (e) {
      return describeApiError(e);
    }
  }

  /// 下拉刷新 / 首次加载：从第一页重来。
  Future<void> refresh() async {
    final generation = ++_generation;
    _loading = true;
    _loadingMore = false;
    _error = null;
    _loadMoreError = null;
    _safeNotify();
    try {
      final page = await api.listItems(page: 1, perPage: pageSize, search: _query);
      if (generation != _generation) return;
      _items = page.items;
      _page = 1;
      _hasMore = page.hasMore;
    } on CloudApiError catch (e) {
      if (generation != _generation) return;
      _error = describeApiError(e);
    } finally {
      if (generation == _generation) {
        _loading = false;
        _safeNotify();
      }
    }
  }

  Future<void> loadMore() async {
    if (_loading || _loadingMore || !_hasMore) return;
    final generation = _generation;
    _loadingMore = true;
    _loadMoreError = null;
    _safeNotify();
    try {
      final page = await api.listItems(page: _page + 1, perPage: pageSize, search: _query);
      if (generation != _generation) return;
      // 翻页期间若有新条目插入，相邻两页会出现重复 id，按 id 去重。
      final seen = {for (final i in _items) i.id};
      _items = [..._items, ...page.items.where((i) => seen.add(i.id))];
      final advanced = page.page > _page;
      _page = advanced ? page.page : _page + 1;
      _hasMore = advanced && page.items.isNotEmpty && page.hasMore;
    } on CloudApiError catch (e) {
      if (generation != _generation) return;
      _loadMoreError = describeApiError(e);
      _error = _loadMoreError;
    } finally {
      if (generation == _generation) {
        _loadingMore = false;
        _safeNotify();
      }
    }
  }

  /// 搜索词变化：防抖后重新加载。清空搜索词则立即恢复完整列表。
  void setQuery(String value) {
    final q = value.trim();
    if (q == _query) return;
    _query = q;
    _generation++;
    _loadingMore = false;
    _hasMore = false;
    _loadMoreError = null;
    _debounce?.cancel();
    if (q.isEmpty) {
      refresh();
      return;
    }
    _safeNotify();
    _debounce = Timer(searchDebounce, refresh);
  }

  /// 发送明确目标状态，兼容仅支持切换的旧服务端。失败时回滚本地状态，
  /// 否则界面和服务端会相反。返回 null 表示成功，否则为中文错误提示。
  Future<String?> toggleStar(CloudItem item) async {
    if (_starringIds.contains(item.id)) return null;
    final index = _items.indexWhere((i) => i.id == item.id);
    if (index < 0) return null;
    _starringIds.add(item.id);
    final originalStar = _items[index].isStarred;
    _replaceAt(index, _copyWith(_items[index], isStarred: !originalStar));
    try {
      await api.toggleStar(item.id, desired: !originalStar);
      return null;
    } on CloudApiError catch (e) {
      final now = _items.indexWhere((i) => i.id == item.id);
      if (now >= 0) {
        _replaceAt(now, _copyWith(_items[now], isStarred: originalStar));
      }
      return describeApiError(e);
    } finally {
      _starringIds.remove(item.id);
    }
  }

  /// 只调用服务端删除，**不**改本地列表。成功返回 null，失败返回中文提示。
  ///
  /// 和 [removeLocal] 拆开是为了配合 `Dismissible`：它在 `confirmDismiss` 异步返回前
  /// 如果列表数据已被改掉、组件已销毁，会触发 "dismissed widget still in tree" 一类的崩溃。
  /// 删除不做乐观更新：不可撤销，服务端失败时条目应当还在。
  Future<String?> deleteOnServer(CloudItem item) async {
    try {
      await api.deleteItem(item.id);
      return null;
    } on CloudApiError catch (e) {
      // 404 说明别的设备已经删掉了，对用户来说目标已达成，当成功处理。
      return e.statusCode == 404 ? null : describeApiError(e);
    }
  }

  void removeLocal(int id) {
    _items = [for (final i in _items) if (i.id != id) i];
    _safeNotify();
  }

  /// 删除并移除（长按菜单走这条路径）。
  Future<String?> delete(CloudItem item) async {
    final error = await deleteOnServer(item);
    if (error == null) removeLocal(item.id);
    return error;
  }

  void _replaceAt(int index, CloudItem item) {
    final next = [..._items];
    next[index] = item;
    _items = next;
    _safeNotify();
  }

  CloudItem _copyWith(CloudItem i, {bool? isStarred}) => CloudItem(
        id: i.id,
        type: i.type,
        contentHash: i.contentHash,
        preview: i.preview,
        deviceId: i.deviceId,
        deviceName: i.deviceName,
        createdAt: i.createdAt,
        isStarred: isStarred ?? i.isStarred,
        hasImage: i.hasImage,
        textContent: i.textContent,
        imageUrl: i.imageUrl,
        spaceId: i.spaceId,
        sourceApp: i.sourceApp,
        sourceTitle: i.sourceTitle,
        tags: i.tags,
      );

  void _safeNotify() {
    if (!_disposed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _debounce?.cancel();
    super.dispose();
  }
}
