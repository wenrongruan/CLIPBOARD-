import 'package:flutter/material.dart';
import 'package:url_launcher/url_launcher.dart';

import 'session_controller.dart';

const privacyUrl = 'https://www.jlike.com/clipboard/privacy.html';

Future<void> openPrivacy(BuildContext context) async {
  try {
    if (await launchUrl(
      Uri.parse(privacyUrl),
      mode: LaunchMode.externalApplication,
    )) {
      return;
    }
  } catch (_) {
    // A device may have no configured browser.
  }
  if (context.mounted) {
    ScaffoldMessenger.of(context)
        .showSnackBar(const SnackBar(content: SelectableText(privacyUrl)));
  }
}

Future<void> requestDeletion(
  BuildContext context,
  SessionController session,
) async {
  final epoch = session.epoch;
  bool active() => context.mounted && session.epoch == epoch;
  Future<bool> prompt(String message, {bool confirm = false}) async =>
      await showDialog<bool>(
        context: context,
        barrierDismissible: !confirm,
        builder: (dialog) => AlertDialog(
          title: const Text('注销 JLike 账号'),
          content: Text(message),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(dialog, false),
              child: Text(confirm ? '取消' : '知道了'),
            ),
            if (confirm)
              TextButton(
                onPressed: () => Navigator.pop(dialog, true),
                child: const Text('确认申请注销'),
              ),
          ],
        ),
      ) ??
      false;

  try {
    var data = await session.auth.accountDeletion();
    if (!active()) return;
    if (data['state'] == 'available') {
      final receipt = data['receipt'];
      final days = data['maxDays'];
      if (receipt is! String ||
          receipt.isEmpty ||
          days is! int ||
          days < 1 ||
          days > 30) {
        throw const FormatException();
      }
      if (!await prompt(
            '这将永久删除整个 JLike 账号及其关联云端数据，影响所有共用该账号的应用。请先备份。'
            '申请将在 $days 天内处理，本机将退出登录。确定继续吗？',
            confirm: true,
          ) ||
          !active()) {
        return;
      }
      data = await session.auth.accountDeletion(receipt: receipt);
      if (!active()) return;
    }
    final due = data['dueAt'];
    if (data['state'] != 'pending' || due is! int || due <= 0) {
      throw const FormatException();
    }
    final date = DateTime.fromMillisecondsSinceEpoch(due * 1000)
        .toLocal()
        .toString()
        .split(' ')
        .first;
    await prompt('申请已受理，尚未删除。预计处理期限为 $date。可再次登录查看进度。');
    if (active()) await session.clearLocalSession();
  } catch (_) {
    if (active()) await prompt('未能确认申请状态。请稍后重新查询。仍无法办理请联系 rwr@qq.com。');
  }
}
