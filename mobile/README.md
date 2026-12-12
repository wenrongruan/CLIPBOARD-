# 共享剪贴板移动端

iOS 和 Android 客户端使用 Flutter 开发。登录后可以查找云端历史、复制文本或验证码、收藏条目和管理设备。默认服务地址在 `lib/app/app.dart` 中配置。

在 `mobile/` 目录运行以下命令。

```bash
flutter pub get
flutter analyze
flutter test
flutter run
```

`flutter run` 需要连接设备或启动模拟器。使用 `flutter build apk --debug` 构建 Android 调试包。构建 iOS 应用需要 macOS 和 Xcode。

桌面端和移动端共用 `test/fixtures/hash_vectors.json` 验证内容去重。更新步骤见[项目说明](../README.md#移动端)。
