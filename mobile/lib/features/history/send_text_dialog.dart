import 'package:flutter/material.dart';

import '../../data/models/cloud_item.dart';
import '../auth/session_controller.dart';
import 'history_controller.dart';

class SendTextDialog extends StatefulWidget {
  const SendTextDialog({
    super.key,
    required this.session,
    required this.history,
  });

  final SessionController session;
  final HistoryController history;

  @override
  State<SendTextDialog> createState() => _SendTextDialogState();
}

class _SendTextDialogState extends State<SendTextDialog> {
  final draft = TextEditingController();
  late final int epoch;
  bool busy = false;
  String? error;

  @override
  void initState() {
    super.initState();
    epoch = widget.session.epoch;
  }

  @override
  void dispose() {
    draft.dispose();
    super.dispose();
  }

  Future<void> send() async {
    if (busy || epoch != widget.session.epoch) return;
    final device = widget.session.device;
    setState(() => busy = true);
    final result = await widget.history.sendText(
      NewClipboardItem.text(
        text: draft.text,
        deviceId: device.deviceId,
        deviceName: device.deviceName,
      ),
    );
    if (!mounted) return;
    if (epoch != widget.session.epoch || result == null) {
      Navigator.pop(context, epoch == widget.session.epoch && result == null);
      return;
    }
    setState(() {
      busy = false;
      error = result;
    });
  }

  @override
  Widget build(BuildContext context) => PopScope(
    canPop: !busy,
    child: AlertDialog(
      scrollable: true,
      title: const Text('发送到个人云端'),
      content: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          const Text('仅发送下方文本、时间和设备信息。同一账号的其他设备可读取。'),
          const SizedBox(height: 12),
          TextField(
            autofocus: true,
            controller: draft,
            enabled: !busy,
            minLines: 3,
            maxLines: 6,
            decoration: InputDecoration(
              hintText: '输入或粘贴文本',
              errorText: error,
              errorMaxLines: 3,
              border: const OutlineInputBorder(),
            ),
          ),
        ],
      ),
      actions: [
        TextButton(
          onPressed: busy ? null : () => Navigator.pop(context),
          child: const Text('取消'),
        ),
        FilledButton(
          onPressed: busy ? null : send,
          child: Text(busy ? '发送中…' : '确认发送'),
        ),
      ],
    ),
  );
}
