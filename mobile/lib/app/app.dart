import 'dart:io';

import 'package:device_info_plus/device_info_plus.dart';
import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

import '../data/api/api_client.dart';
import '../data/api/auth_api.dart';
import '../data/api/clipboard_api.dart';
import '../data/auth/token_store.dart';
import '../features/auth/login_screen.dart';
import '../features/auth/session_controller.dart';
import '../features/devices/devices_screen.dart';
import '../features/history/history_controller.dart';
import '../features/history/history_screen.dart';
import 'device_identity.dart';

const defaultBaseUrl = 'https://www.jlike.com';

/// 组合根：把 API 客户端、会话、本机身份接在一起。测试里可以替换其中任何一环。
class AppServices {
  AppServices._({
    required this.api,
    required this.auth,
    required this.clipboard,
    required this.session,
  });

  final ApiClient api;
  final AuthApi auth;
  final ClipboardApi clipboard;
  final SessionController session;

  static Future<AppServices> create({
    String baseUrl = defaultBaseUrl,
    TokenStore? tokenStore,
    DeviceIdStore? deviceIdStore,
    DeviceIdentity? deviceOverride,
    http.Client? httpClient,
  }) async {
    final device = deviceOverride ??
        DeviceIdentity(
          deviceId: await (deviceIdStore ?? SecureDeviceIdStore()).getOrCreate(),
          deviceName: await _detectDeviceName(),
          platform: Platform.isIOS ? 'ios' : 'android',
        );

    // ApiClient 需要在刷新被拒时通知会话，而会话又依赖 ApiClient，用闭包打破循环。
    late final SessionController session;
    final api = ApiClient(
      baseUrl: baseUrl,
      tokenStore: tokenStore ?? SecureTokenStore(),
      deviceId: device.deviceId,
      httpClient: httpClient,
      onSessionExpired: () => session.handleSessionExpired(),
    );
    final auth = AuthApi(api);
    session = SessionController(api: api, auth: auth, device: device);
    return AppServices._(api: api, auth: auth, clipboard: ClipboardApi(api), session: session);
  }

  static Future<String> _detectDeviceName() async {
    try {
      final info = DeviceInfoPlugin();
      if (Platform.isIOS) {
        final ios = await info.iosInfo;
        // iOS 16+ 的 `name` 在没有特殊授权时只会返回泛称，用机型更有区分度。
        return ios.modelName.isNotEmpty ? ios.modelName : ios.name;
      }
      final android = await info.androidInfo;
      return '${android.manufacturer} ${android.model}'.trim();
    } catch (_) {
      return Platform.isIOS ? 'iPhone' : 'Android';
    }
  }
}

class SharedClipboardApp extends StatelessWidget {
  const SharedClipboardApp({super.key, required this.services});

  final AppServices services;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: '共享剪贴板',
      theme: ThemeData(colorSchemeSeed: Colors.indigo, useMaterial3: true),
      darkTheme: ThemeData(
        colorSchemeSeed: Colors.indigo,
        brightness: Brightness.dark,
        useMaterial3: true,
      ),
      home: _Root(services: services),
    );
  }
}

class _Root extends StatefulWidget {
  const _Root({required this.services});

  final AppServices services;

  @override
  State<_Root> createState() => _RootState();
}

class _RootState extends State<_Root> {
  HistoryController? _history;

  @override
  void initState() {
    super.initState();
    widget.services.session.addListener(_onSessionChanged);
    widget.services.session.start();
  }

  @override
  void dispose() {
    widget.services.session.removeListener(_onSessionChanged);
    _history?.dispose();
    super.dispose();
  }

  void _onSessionChanged() {
    if (widget.services.session.status == SessionStatus.signedOut) {
      final stale = _history;
      _history = null;
      if (stale != null) {
        WidgetsBinding.instance.addPostFrameCallback((_) => stale.dispose());
      }
      if (mounted) {
        Navigator.of(context).popUntil((route) => route.isFirst);
      }
    }
  }

  void _openDevices() {
    Navigator.of(context).push(MaterialPageRoute<void>(
      builder: (_) => DevicesScreen(session: widget.services.session, auth: widget.services.auth),
    ));
  }

  @override
  Widget build(BuildContext context) {
    final session = widget.services.session;
    return ListenableBuilder(
      listenable: session,
      builder: (context, _) {
        switch (session.status) {
          case SessionStatus.starting:
            return const Scaffold(body: Center(child: CircularProgressIndicator()));
          case SessionStatus.signedOut:
            return LoginScreen(session: session);
          case SessionStatus.signedIn:
            final history = _history ??= HistoryController(api: widget.services.clipboard);
            return HistoryScreen(
              key: ValueKey(history),
              session: session,
              history: history,
              onOpenDevices: _openDevices,
            );
        }
      },
    );
  }
}
