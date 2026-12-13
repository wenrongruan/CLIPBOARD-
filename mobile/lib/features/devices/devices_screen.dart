import 'package:flutter/material.dart';

import '../../data/api/auth_api.dart';
import '../../data/api/cloud_api_error.dart';
import '../../data/api/error_messages.dart';
import '../../data/models/cloud_item.dart';
import '../auth/session_controller.dart';

/// 设备管理：查看已登录设备、移除不用的设备（免费档只有 2 个名额）。
class DevicesScreen extends StatefulWidget {
  const DevicesScreen({super.key, required this.session, required this.auth});

  final SessionController session;
  final AuthApi auth;

  @override
  State<DevicesScreen> createState() => _DevicesScreenState();
}

class _DevicesScreenState extends State<DevicesScreen> {
  List<CloudDevice> _devices = const [];
  final Set<String> _removingIds = {};
  bool _loading = true;
  String? _error;

  String get _currentId => widget.session.device.deviceId;

  @override
  void initState() {
    super.initState();
    _load(initial: true);
  }

  Future<void> _load({bool initial = false}) async {
    if (initial || _devices.isEmpty) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final devices = await widget.auth.listDevices();
      if (mounted) {
        setState(() {
          _devices = devices;
          _error = null;
        });
      }
    } on CloudApiError catch (e) {
      if (mounted) {
        if (_devices.isEmpty) {
          setState(() => _error = describeApiError(e));
        } else {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text(describeApiError(e))),
          );
        }
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _remove(CloudDevice device) async {
    if (_removingIds.contains(device.deviceId)) return;
    final isCurrent = device.deviceId == _currentId;
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(isCurrent ? '移除本机？' : '移除「${device.deviceName}」？'),
        content: Text(isCurrent
            ? '移除本机会退出登录，之后需要重新登录。'
            : '该设备会被退出登录，之后需要重新登录才能同步。'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('取消')),
          TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('移除')),
        ],
      ),
    );
    if (ok != true || !mounted) return;

    setState(() => _removingIds.add(device.deviceId));
    try {
      try {
        await widget.auth.removeDevice(device.deviceId);
      } on CloudApiError catch (e) {
        // 404 = 已经被别处移除，目标已达成。
        if (e.statusCode != 404) {
          if (mounted) {
            ScaffoldMessenger.of(context)
                .showSnackBar(SnackBar(content: Text(describeApiError(e))));
          }
          return;
        }
      }
      if (!mounted) return;

      if (isCurrent) {
        // 服务端已撤销本机的 refresh token，直接清本地会话并交由根监听弹出路由回登录页。
        await widget.session.clearLocalSession();
        return;
      }
      // 腾出了名额：如果本机之前因为超限没注册上，自动补注册。
      if (widget.session.deviceStatus != DeviceStatus.registered) {
        await widget.session.registerDevice();
      }
      await _load();
    } finally {
      if (mounted) setState(() => _removingIds.remove(device.deviceId));
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('设备管理')),
      body: _loading
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Text(_error!),
                      const SizedBox(height: 12),
                      FilledButton(onPressed: () => _load(initial: true), child: const Text('重试')),
                    ],
                  ),
                )
              : RefreshIndicator(
                  onRefresh: _load,
                  child: _devices.isEmpty
                      ? ListView(
                          physics: const AlwaysScrollableScrollPhysics(),
                          children: const [
                            SizedBox(
                              height: 320,
                              child: Center(child: Text('暂无已登录设备')),
                            ),
                          ],
                        )
                      : ListView.separated(
                          physics: const AlwaysScrollableScrollPhysics(),
                          itemCount: _devices.length,
                          separatorBuilder: (_, _) => const Divider(height: 1),
                          itemBuilder: (context, index) {
                            final d = _devices[index];
                            final isCurrent = d.deviceId == _currentId;
                            final busy = _removingIds.contains(d.deviceId);
                            return ListTile(
                              leading: Icon(_iconFor(d.platform)),
                              title: Text(isCurrent ? '${d.deviceName}（本机）' : d.deviceName),
                              subtitle: Text('${d.platform} · 最近活跃 ${d.lastSeenAt}'),
                              trailing: IconButton(
                                tooltip: '移除',
                                icon: Icon(Icons.remove_circle_outline,
                                    color: theme.colorScheme.error),
                                onPressed: busy ? null : () => _remove(d),
                              ),
                            );
                          },
                        ),
                ),
    );
  }

  IconData _iconFor(String platform) {
    switch (platform.toLowerCase()) {
      case 'ios':
      case 'android':
        return Icons.smartphone;
      default:
        return Icons.computer;
    }
  }
}
