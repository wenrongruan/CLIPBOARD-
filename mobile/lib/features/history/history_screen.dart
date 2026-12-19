import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../data/models/cloud_item.dart';
import '../../domain/content_detect.dart';
import '../../domain/time_format.dart';
import '../auth/account_privacy.dart';
import '../auth/session_controller.dart';
import 'history_controller.dart';
import 'send_text_dialog.dart';

typedef ClipboardWriter = Future<void> Function(String text);
typedef HapticCallback = Future<void> Function();

Future<void> _defaultWrite(String text) => Clipboard.setData(ClipboardData(text: text));
Future<void> _defaultHaptic() => HapticFeedback.lightImpact();

/// 列表只显示 3 行，但排版引擎会处理整段文本（20 万字约 110ms，滚动时掉帧），所以先截断。
/// 上限远大于任何屏幕 3 行能容纳的字数，显示效果不变。
const _maxTileChars = 2000;

String _tileText(String text) {
  if (text.length <= _maxTileChars) return text;
  // 不从代理对中间切开，否则 emoji 会变成乱码。
  final splitsPair = (text.codeUnitAt(_maxTileChars - 1) & 0xFC00) == 0xD800;
  return text.substring(0, splitsPair ? _maxTileChars - 1 : _maxTileChars);
}

class HistoryScreen extends StatefulWidget {
  const HistoryScreen({
    super.key,
    required this.session,
    required this.history,
    required this.onOpenDevices,
    this.writeClipboard = _defaultWrite,
    this.haptic = _defaultHaptic,
  });

  final SessionController session;
  final HistoryController history;
  final VoidCallback onOpenDevices;
  final ClipboardWriter writeClipboard;
  final HapticCallback haptic;

  @override
  State<HistoryScreen> createState() => _HistoryScreenState();
}

class _HistoryScreenState extends State<HistoryScreen> {
  final _scroll = ScrollController();
  final _search = TextEditingController();

  HistoryController get _history => widget.history;

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_maybeLoadMore);
    _refresh();
  }

  /// 刷新列表；如果本机还没注册成功（比如启动时离线），刷新成功说明网络恢复了，顺手补注册。
  Future<void> _refresh() async {
    await _history.refresh();
    if (!mounted) return;
    if (_history.error == null && widget.session.deviceStatus == DeviceStatus.unknown) {
      await widget.session.registerDevice();
    }
  }

  @override
  void dispose() {
    _scroll.dispose();
    _search.dispose();
    super.dispose();
  }

  void _maybeLoadMore() {
    if (_history.loadMoreError != null) return;
    if (_scroll.position.extentAfter < 400) _history.loadMore();
  }

  void _toast(String message) {
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(message), duration: const Duration(seconds: 2)));
  }

  /// 复制到系统剪贴板，并给出触感 + 提示。复制是这个 App 最高频的动作，反馈必须即时。
  Future<void> _copy(String text, {String label = '已复制'}) async {
    try {
      await widget.writeClipboard(text);
      await widget.haptic();
      if (mounted) _toast(label);
    } catch (_) {
      if (mounted) _toast('复制失败，请稍后重试');
    }
  }

  Future<void> _copyItem(CloudItem item) async {
    if (item.isImage) {
      _toast('暂不支持复制图片');
      return;
    }
    await _copy(item.textContent ?? item.preview);
  }

  Future<void> _sendText() async {
    final sent = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (_) => SendTextDialog(session: widget.session, history: _history),
    );
    if (sent == true && mounted) {
      _toast('已保存到个人云端');
      await _refresh();
    }
  }

  Future<bool> _confirmDelete() async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('删除这条内容？'),
        content: const Text('将同时从云端和你的其他设备上删除，无法恢复。'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('取消')),
          TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('删除')),
        ],
      ),
    );
    return ok ?? false;
  }

  Future<void> _showActions(CloudItem item) async {
    final action = await showModalBottomSheet<String>(
      context: context,
      showDragHandle: true,
      builder: (context) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (item.isText)
              ListTile(
                leading: const Icon(Icons.copy),
                title: const Text('复制'),
                onTap: () => Navigator.pop(context, 'copy'),
              ),
            ListTile(
              leading: Icon(item.isStarred ? Icons.star : Icons.star_border),
              title: Text(item.isStarred ? '取消收藏' : '收藏'),
              onTap: () => Navigator.pop(context, 'star'),
            ),
            ListTile(
              leading: const Icon(Icons.delete_outline),
              title: const Text('删除'),
              onTap: () => Navigator.pop(context, 'delete'),
            ),
          ],
        ),
      ),
    );
    if (!mounted || action == null) return;
    switch (action) {
      case 'copy':
        await _copyItem(item);
      case 'star':
        final error = await _history.toggleStar(item);
        if (error != null && mounted) _toast(error);
      case 'delete':
        if (await _confirmDelete()) {
          final error = await _history.delete(item);
          if (error != null && mounted) _toast(error);
        }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('共享剪贴板'),
        actions: [
          IconButton(
            icon: const Icon(Icons.cloud_upload_outlined),
            tooltip: '发送文本到云端',
            onPressed: _sendText,
          ),
          PopupMenuButton<String>(
            tooltip: '更多',
            onSelected: (value) async {
              if (value == 'devices') widget.onOpenDevices();
              if (value == 'privacy') await openPrivacy(context);
              if (value == 'deleteAccount' && context.mounted) {
                await requestDeletion(context, widget.session);
              }
              if (value == 'logout') await widget.session.logout();
            },
            itemBuilder: (context) => [
              const PopupMenuItem(value: 'devices', child: Text('设备管理')),
              const PopupMenuItem(value: 'privacy', child: Text('隐私政策')),
              const PopupMenuItem(value: 'deleteAccount', child: Text('注销账号')),
              PopupMenuItem(value: 'logout', child: Text('退出登录${_emailSuffix()}')),
            ],
          ),
        ],
        bottom: PreferredSize(
          preferredSize: const Size.fromHeight(56),
          child: Padding(
            padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
            child: SearchBar(
              controller: _search,
              hintText: '搜索',
              leading: const Icon(Icons.search),
              elevation: const WidgetStatePropertyAll(0),
              onChanged: _history.setQuery,
              trailing: [
                ListenableBuilder(
                  listenable: _search,
                  builder: (context, _) => _search.text.isEmpty
                      ? const SizedBox.shrink()
                      : IconButton(
                          tooltip: '清除搜索',
                          icon: const Icon(Icons.close),
                          onPressed: () {
                            _search.clear();
                            _history.setQuery('');
                          },
                        ),
                ),
              ],
            ),
          ),
        ),
      ),
      body: ListenableBuilder(
        listenable: Listenable.merge([_history, widget.session]),
        builder: (context, _) => Column(
          children: [
            _deviceBanner(),
            Expanded(child: _body()),
          ],
        ),
      ),
    );
  }

  String _emailSuffix() {
    final email = widget.session.email;
    return email == null ? '' : '（$email）';
  }

  Widget _deviceBanner() {
    final status = widget.session.deviceStatus;
    if (status != DeviceStatus.limitReached && status != DeviceStatus.failed) {
      return const SizedBox.shrink();
    }
    return MaterialBanner(
      content: Text(widget.session.deviceMessage ?? '本设备尚未注册'),
      leading: const Icon(Icons.devices_other),
      actions: [
        TextButton(onPressed: widget.onOpenDevices, child: const Text('设备管理')),
        TextButton(onPressed: widget.session.registerDevice, child: const Text('重试')),
      ],
    );
  }

  Widget _body() {
    final items = _history.items;

    if (_history.loading && items.isEmpty) {
      return const Center(child: CircularProgressIndicator());
    }
    if (_history.error != null && items.isEmpty) {
      return _Message(
        icon: Icons.cloud_off,
        text: _history.error!,
        action: FilledButton(onPressed: _refresh, child: const Text('重试')),
      );
    }
    if (items.isEmpty) {
      return RefreshIndicator(
        onRefresh: _refresh,
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          children: [
            SizedBox(
              height: 320,
              child: _Message(
                icon: _history.isSearching ? Icons.search_off : Icons.content_paste_off,
                text: _history.isSearching ? '没有找到相关内容' : '还没有内容\n在电脑上复制点什么，这里就会出现',
              ),
            ),
          ],
        ),
      );
    }

    final showFooter = _history.loadingMore || _history.loadMoreError != null;
    return RefreshIndicator(
      onRefresh: _refresh,
      child: ListView.builder(
        controller: _scroll,
        physics: const AlwaysScrollableScrollPhysics(),
        itemCount: items.length + (showFooter ? 1 : 0),
        itemBuilder: (context, index) {
          if (index >= items.length) {
            if (_history.loadMoreError != null) {
              return Padding(
                padding: const EdgeInsets.all(12),
                child: Center(
                  child: TextButton(
                    onPressed: _history.loadMore,
                    child: Text('${_history.loadMoreError!}，点击重试'),
                  ),
                ),
              );
            }
            return const Padding(
              padding: EdgeInsets.all(16),
              child: Center(child: CircularProgressIndicator(strokeWidth: 2)),
            );
          }
          return _tile(items[index]);
        },
      ),
    );
  }

  Widget _tile(CloudItem item) {
    final detected = item.isText ? detectContent(item.textContent) : DetectedContent.plain;
    final theme = Theme.of(context);

    return Dismissible(
      key: ValueKey(item.id),
      // 右滑复制、左滑删除。右滑只复制，不移除条目，所以 confirmDismiss 返回 false。
      background: _swipeBackground(Icons.copy, '复制', Alignment.centerLeft, theme.colorScheme.primaryContainer),
      secondaryBackground:
          _swipeBackground(Icons.delete_outline, '删除', Alignment.centerRight, theme.colorScheme.errorContainer),
      confirmDismiss: (direction) async {
        if (direction == DismissDirection.startToEnd) {
          await _copyItem(item);
          return false;
        }
        if (!await _confirmDelete()) return false;
        final error = await _history.deleteOnServer(item);
        if (error != null) {
          if (mounted) _toast(error);
          return false;
        }
        return true;
      },
      onDismissed: (_) => _history.removeLocal(item.id),
      child: InkWell(
        onTap: () => _copyItem(item),
        onLongPress: () => _showActions(item),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Padding(
                padding: const EdgeInsets.only(top: 2, right: 12),
                child: Icon(
                  item.isImage ? Icons.image_outlined : Icons.notes,
                  color: theme.colorScheme.onSurfaceVariant,
                ),
              ),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      item.isImage ? '[图片]' : _tileText(item.textContent ?? item.preview),
                      maxLines: 3,
                      overflow: TextOverflow.ellipsis,
                      style: theme.textTheme.bodyLarge,
                    ),
                    const SizedBox(height: 4),
                    Text(
                      [item.deviceName, formatRelativeTime(item.createdAt)]
                          .where((s) => s.isNotEmpty)
                          .join(' · '),
                      style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant),
                    ),
                    if (detected.kind == ContentKind.verificationCode) ...[
                      const SizedBox(height: 8),
                      FilledButton.tonalIcon(
                        onPressed: () => _copy(detected.value!, label: '已复制验证码'),
                        icon: const Icon(Icons.pin_outlined, size: 18),
                        label: Text('复制验证码 ${detected.value}'),
                      ),
                    ],
                  ],
                ),
              ),
              if (item.isStarred)
                Padding(
                  padding: const EdgeInsets.only(left: 8, top: 2),
                  child: Icon(Icons.star, size: 18, color: theme.colorScheme.tertiary, semanticLabel: '已收藏'),
                ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _swipeBackground(IconData icon, String label, Alignment alignment, Color color) {
    return Container(
      color: color,
      alignment: alignment,
      padding: const EdgeInsets.symmetric(horizontal: 24),
      child: Icon(icon, semanticLabel: label),
    );
  }
}

class _Message extends StatelessWidget {
  const _Message({required this.icon, required this.text, this.action});

  final IconData icon;
  final String text;
  final Widget? action;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, size: 48, color: theme.colorScheme.onSurfaceVariant),
            const SizedBox(height: 12),
            Text(text, textAlign: TextAlign.center, style: theme.textTheme.bodyLarge),
            if (action != null) ...[const SizedBox(height: 16), action!],
          ],
        ),
      ),
    );
  }
}
