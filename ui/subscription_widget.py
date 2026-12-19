"""订阅状态组件 — 嵌入设置对话框的「云端同步」选项卡"""

import logging
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from config import IS_APPSTORE_BUILD
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QGroupBox,
    QFormLayout,
    QProgressBar,
    QMessageBox,
)

from config import PRICING_URL
from core.cloud_api import CloudAPIClient, CloudAPIError
from PySide6.QtCore import Signal as QtSignal
from ui.styles import theme_style

logger = logging.getLogger(__name__)


class SubscriptionWidget(QWidget):
    """订阅状态组件，显示当前套餐、用量和管理按钮"""

    _logout_result = QtSignal(object)
    _deletion_result = QtSignal(object)
    logout_completed = QtSignal()  # 退出登录完成信号
    _subscription_loaded = QtSignal(object)  # 后台线程加载完成信号

    def __init__(self, cloud_api: CloudAPIClient, parent=None, before_auth_change=None):
        super().__init__(parent)
        self.cloud_api = cloud_api
        self._before_auth_change = before_auth_change
        self._auth_changing = False
        self._executor: ThreadPoolExecutor | None = None
        self._logout_result.connect(self._on_logout_result)
        self._deletion_result.connect(self._on_deletion_result)
        self._subscription_loaded.connect(self._on_subscription_loaded)
        self._setup_ui()
        self._load_subscription()

    def cleanup(self):
        """释放后台线程池（供父对话框关闭或视图切换时显式调用）。"""
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def closeEvent(self, event):
        self.cleanup()
        super().closeEvent(event)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(0, 0, 0, 0)

        # Keep account and quota panels aligned with the shared surface tokens.
        _group_style = theme_style(
            "QGroupBox{color:$text;font-weight:600;border:1px solid $border;"
            "border-radius:6px;margin-top:10px;padding:8px 10px 10px 10px;}"
            "QGroupBox::title{subcontrol-origin:margin;left:10px;padding:0 4px;}"
            "QGroupBox QLabel{color:$secondary;background:transparent;}"
        )

        # ===== 账户信息组 =====
        account_group = QGroupBox("账户信息")
        account_group.setStyleSheet(_group_style)
        account_layout = QFormLayout(account_group)
        account_layout.setSpacing(10)
        account_layout.setLabelAlignment(Qt.AlignLeft)

        from config import settings
        email = settings().cloud_user_email

        self.email_label = QLabel(email or "未登录")
        self.email_label.setStyleSheet(theme_style("color: $text;"))
        account_layout.addRow("邮箱:", self.email_label)

        self.plan_label = QLabel("加载中...")
        self.plan_label.setStyleSheet(theme_style("color: $accent; font-weight: bold;"))
        account_layout.addRow("当前套餐:", self.plan_label)

        self.status_label = QLabel("--")
        self.status_label.setStyleSheet(theme_style("color: $secondary;"))
        account_layout.addRow("状态:", self.status_label)

        layout.addWidget(account_group)

        # ===== 用量信息组 =====
        usage_group = QGroupBox("用量")
        usage_group.setStyleSheet(_group_style)
        usage_layout = QVBoxLayout(usage_group)
        usage_layout.setSpacing(10)

        # 条目用量
        items_layout = QHBoxLayout()
        items_layout.setSpacing(8)
        self.items_label = QLabel("剪贴板条目:")
        self.items_label.setStyleSheet(theme_style("color: $text;"))
        items_layout.addWidget(self.items_label)
        self.items_count_label = QLabel("-- / --")
        self.items_count_label.setStyleSheet(theme_style("color: $secondary;"))
        items_layout.addWidget(self.items_count_label)
        items_layout.addStretch()
        usage_layout.addLayout(items_layout)

        # 用量进度条
        self.usage_progress = QProgressBar()
        self.usage_progress.setRange(0, 100)
        self.usage_progress.setValue(0)
        self.usage_progress.setTextVisible(False)
        self.usage_progress.setFixedHeight(8)
        self.usage_progress.setStyleSheet(theme_style("""
            QProgressBar {
                background-color: $border;
                border: none;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: $accent;
                border-radius: 4px;
            }
        """))
        usage_layout.addWidget(self.usage_progress)

        # 设备数
        self.devices_label = QLabel("已注册设备: --")
        self.devices_label.setStyleSheet(theme_style("color: $secondary; font-size: 12px;"))
        usage_layout.addWidget(self.devices_label)

        # 文件存储（付费功能，未启用时显示「需要升级」）
        files_layout = QHBoxLayout()
        files_layout.setSpacing(8)
        files_caption = QLabel("文件存储:")
        files_caption.setStyleSheet(theme_style("color: $text;"))
        files_layout.addWidget(files_caption)
        self.files_count_label = QLabel("-- / --")
        self.files_count_label.setStyleSheet(theme_style("color: $secondary;"))
        files_layout.addWidget(self.files_count_label)
        files_layout.addStretch()
        usage_layout.addLayout(files_layout)

        self.files_usage_progress = QProgressBar()
        self.files_usage_progress.setRange(0, 100)
        self.files_usage_progress.setValue(0)
        self.files_usage_progress.setTextVisible(False)
        self.files_usage_progress.setFixedHeight(8)
        self.files_usage_progress.setStyleSheet(theme_style("""
            QProgressBar {background-color:$border;border:none;border-radius:4px;}
            QProgressBar::chunk {background-color:$accent;border-radius:4px;}
        """))
        usage_layout.addWidget(self.files_usage_progress)

        layout.addWidget(usage_group)

        # ===== 操作按钮 =====
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)

        self.upgrade_btn = QPushButton("升级套餐")
        self.upgrade_btn.setObjectName("okButton")
        self.upgrade_btn.clicked.connect(self._open_pricing)
        btn_layout.addWidget(self.upgrade_btn)

        self.manage_btn = QPushButton("管理账户")
        self.manage_btn.clicked.connect(self._open_account)
        btn_layout.addWidget(self.manage_btn)
        self.manage_btn.setVisible(not IS_APPSTORE_BUILD)
        self.upgrade_btn.setVisible(not IS_APPSTORE_BUILD)
        self.delete_btn = QPushButton("注销账号")
        self.delete_btn.clicked.connect(self._request_deletion)
        btn_layout.addWidget(self.delete_btn)

        self.logout_btn = QPushButton("退出登录")
        self.logout_btn.setStyleSheet(theme_style("""
            QPushButton {
                background-color: $border;
                border: 1px solid $danger;
                border-radius: 6px;
                padding: 4px 8px;
                color: $danger;
            }
            QPushButton:hover {
                background-color: $danger_soft;
            }
        """))
        self.logout_btn.clicked.connect(self._do_logout)
        btn_layout.addWidget(self.logout_btn)

        layout.addLayout(btn_layout)

        # 刷新按钮
        refresh_layout = QHBoxLayout()
        refresh_layout.addStretch()
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setFixedWidth(80)
        self.refresh_btn.clicked.connect(self._load_subscription)
        refresh_layout.addWidget(self.refresh_btn)
        layout.addLayout(refresh_layout)

        layout.addStretch()

    def _reset_to_logged_out(self):
        """重置 UI 到未登录状态"""
        self.email_label.setText("未登录")
        self.plan_label.setText("未登录")
        self.status_label.setText("--")
        self.items_count_label.setText("-- / --")
        self.usage_progress.setValue(0)
        self.devices_label.setText("已注册设备: --")

    def _load_subscription(self):
        if self._auth_changing:
            return
        """加载订阅信息（HTTP 请求在后台线程执行）"""
        if not self.cloud_api.is_authenticated:
            self._reset_to_logged_out()
            return

        # 先用本地 EntitlementService 兜底展示，避免 HTTP 未返回前出现"空白套餐"
        self._fill_from_local_entitlement()

        self.plan_label.setText(self.plan_label.text() + "（刷新中...）")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1)

        future = self._executor.submit(self._fetch_subscription)

        def _emit_loaded(fut):
            try:
                from shiboken6 import isValid
                if isValid(self):
                    self._subscription_loaded.emit(fut)
            except RuntimeError:
                pass

        future.add_done_callback(_emit_loaded)

    def _fill_from_local_entitlement(self):
        """在云端响应到达前，先展示本地缓存的套餐/配额，避免空白。"""
        try:
            from core.entitlement_service import get_entitlement_service, Plan
            ent = get_entitlement_service().current()
            plan_name_map = {
                Plan.FREE: "免费版",
                Plan.BASIC: "Basic",
                Plan.SUPER: "Super",
                Plan.ULTIMATE: "Ultimate",
                Plan.TEAM: "Team",
            }
            self.plan_label.setText(plan_name_map.get(ent.plan, str(ent.plan.value)))
            status_map = {"active": "有效", "expired": "已过期", "cancelled": "已取消",
                           "trial": "试用中", "inactive": "未激活"}
            self.status_label.setText(status_map.get(ent.status, ent.status or "--"))
            if ent.files_quota_bytes > 0:
                self.files_count_label.setText(
                    f"已用 {self._fmt_bytes(ent.files_used_bytes)} / {self._fmt_bytes(ent.files_quota_bytes)}"
                )
                pct = min(100, int(ent.files_used_bytes * 100 / max(1, ent.files_quota_bytes)))
                self.files_usage_progress.setValue(pct)
            else:
                self.files_count_label.setText("仅 Basic / Super / Ultimate / Team 可用")
        except Exception as e:
            logger.debug(f"本地 entitlement 预填失败: {e}")

    @staticmethod
    def _fmt_bytes(n: int) -> str:
        if n <= 0:
            return "0"
        if n >= (1 << 30):
            return f"{n / (1 << 30):.2f} GB"
        return f"{n / (1 << 20):.1f} MB"

    def _fetch_subscription(self) -> dict:
        """在后台线程中获取订阅信息"""
        return self.cloud_api.get_subscription()

    def _on_subscription_loaded(self, future):
        """订阅信息加载完成回调（主线程）"""
        try:
            sub = future.result()

            # 套餐信息 — 兼容扁平和嵌套两种响应格式
            plan = sub.get("plan", "free")
            if isinstance(plan, dict):
                plan_name = plan.get("name", "免费版")
                max_items = plan.get("max_items", 30)
                max_devices = plan.get("max_devices", 2)
            else:
                plan_name_map = {
                    "free": "免费版",
                    "basic": "Basic",
                    "super": "Super",
                    "ultimate": "Ultimate",
                    "team": "Team",
                }
                plan_name = plan_name_map.get(plan, str(plan))
                max_items = sub.get("max_records", 30)
                max_devices = sub.get("max_devices", 2)

            self.plan_label.setText(plan_name)

            status = sub.get("status", "active")
            status_map = {
                "active": "有效",
                "expired": "已过期",
                "cancelled": "已取消",
                "trial": "试用中",
            }
            self.status_label.setText(status_map.get(status, status))

            # 用量 — 兼容扁平和嵌套格式
            usage = sub.get("usage")
            if isinstance(usage, dict) and usage:
                items_count = usage.get("items_count", 0)
                devices_count = usage.get("devices_count", 0)
            else:
                items_count = sub.get("used_records", 0)
                devices_count = sub.get("used_devices", 0)

            self.items_count_label.setText(f"已用 {items_count}/{max_items} 条")

            if max_items > 0:
                percentage = min(int(items_count / max_items * 100), 100)
                self.usage_progress.setValue(percentage)

                # 用量高时变红
                chunk_color = "danger" if percentage >= 80 else "accent"
                self.usage_progress.setStyleSheet(theme_style(f"""
                    QProgressBar {{ background-color: $border; border: none; border-radius: 4px; }}
                    QProgressBar::chunk {{ background-color: ${chunk_color}; border-radius: 4px; }}
                """))

            # 设备数
            self.devices_label.setText(f"已注册设备: {devices_count}/{max_devices}")

            # 文件存储用量（如果服务端下发，则展示；否则通过 EntitlementService 兜底）
            files_block = sub.get("files") if isinstance(sub.get("files"), dict) else {}
            files_used = int(files_block.get("used_bytes") or sub.get("files_used_bytes") or 0)
            files_quota = int(
                files_block.get("quota_bytes") or sub.get("files_quota_bytes") or 0
            )
            if files_quota == 0:
                try:
                    from core.entitlement_service import get_entitlement_service
                    ent = get_entitlement_service().current()
                    files_used = ent.files_used_bytes
                    files_quota = ent.files_quota_bytes
                except Exception:
                    pass

            if files_quota > 0:
                self.files_count_label.setText(f"已用 {self._fmt_bytes(files_used)} / {self._fmt_bytes(files_quota)}")
                pct = min(100, int(files_used * 100 / max(1, files_quota)))
                self.files_usage_progress.setValue(pct)
                color = "accent" if pct < 80 else ("warning" if pct < 95 else "danger")
                self.files_usage_progress.setStyleSheet(
                    theme_style(f"QProgressBar{{background-color:$border;border:none;border-radius:4px;}}"
                    f"QProgressBar::chunk{{background-color:${color};border-radius:4px;}}")
                )
            else:
                self.files_count_label.setText("仅 Basic / Super / Ultimate / Team 可用")
                self.files_usage_progress.setValue(0)

        except CloudAPIError as e:
            # 云端刷新失败但已有本地 entitlement 展示，只提示状态行
            logger.warning(f"加载订阅信息失败: {e}")
            self.status_label.setText(f"云端刷新失败: {e}")
            # 把"(刷新中...)"后缀去掉
            self.plan_label.setText(self.plan_label.text().replace("（刷新中...）", ""))
        except Exception as e:
            logger.error(f"加载订阅信息异常: {e}")
            self.status_label.setText(f"云端异常: {e}")
            self.plan_label.setText(self.plan_label.text().replace("（刷新中...）", ""))

    def _open_pricing(self):
        """打开套餐页面"""
        if not IS_APPSTORE_BUILD:
            QDesktopServices.openUrl(QUrl(PRICING_URL))

    def _open_account(self):
        """打开账户管理页面"""
        if not IS_APPSTORE_BUILD:
            QDesktopServices.openUrl(QUrl("https://www.jlike.com/account.html"))

    def _request_deletion(self):
        self._deletion_session = self.cloud_api.session_generation
        self._auth_changing = True
        self.setEnabled(False)
        self._query_deletion(None)

    def _query_deletion(self, receipt):
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1)
        job = self._executor.submit(self.cloud_api.auth.account_deletion, receipt)
        job.add_done_callback(self._deletion_result.emit)

    def _on_deletion_result(self, job):
        try:
            data = job.result()
            if self.cloud_api.session_generation != self._deletion_session:
                raise ValueError()
            if data.get("state") == "available":
                days, receipt = data.get("maxDays"), data.get("receipt")
                if type(days) is not int or not 1 <= days <= 30 or not isinstance(receipt, str) or not receipt:
                    raise ValueError()
                reply = QMessageBox.warning(
                    self, "注销 JLike 账号",
                    f"将永久删除整个 JLike 账号及关联云端数据，影响所有共用该账号的应用。"
                    f"请先备份。申请将在 {days} 天内处理。此设备将退出登录，本机历史保留。\n\n确认申请注销吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if reply == QMessageBox.Yes and self.cloud_api.session_generation == self._deletion_session:
                    self._query_deletion(receipt)
                    return
            elif data.get("state") == "pending" and type(data.get("dueAt")) is int and data["dueAt"] > 0:
                date = datetime.fromtimestamp(data["dueAt"]).date()
                QMessageBox.information(self, "注销申请已受理", f"尚未删除。预计处理期限为 {date}。可再次登录查看进度。")
                if self._before_auth_change is None:
                    self._finish_deletion()
                else:
                    self._before_auth_change(self._finish_deletion)
                return
            else:
                raise ValueError()
        except Exception:
            QMessageBox.warning(self, "注销账号", "未能确认申请状态，请稍后重新查询。仍无法办理请联系 rwr@qq.com。")
        self._auth_changing = False
        self.setEnabled(True)

    def _finish_deletion(self):
        self._auth_changing = False
        self.setEnabled(True)
        if self.cloud_api.session_generation == self._deletion_session:
            self.cloud_api.clear_local_session()
            self._reset_to_logged_out()
            self.logout_completed.emit()

    def _do_logout(self):
        """退出登录"""
        reply = QMessageBox.question(
            self,
            "退出登录",
            "确定要退出云端账户吗？\n退出后将停止云端同步。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._auth_changing = True
        self.setEnabled(False)
        if self._before_auth_change is not None:
            self._before_auth_change(self._finish_logout)
        else:
            self._finish_logout()

    def _finish_logout(self):
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1)
        self._executor.submit(self.cloud_api.logout).add_done_callback(self._logout_result.emit)

    def _on_logout_result(self, job):
        self.setEnabled(True)
        try:
            job.result()
        except Exception as e:
            # 服务端登出失败时不能静默清本地，否则用户以为已撤销但 token 仍有效
            logger.warning(f"退出登录异常: {e}")
            force_reply = QMessageBox.question(
                self,
                "服务端未确认退出",
                (
                    "服务端未确认退出，可能因网络问题。\n"
                    "如担心账号安全，请前往 jlike.com 手动撤销会话。\n\n"
                    "是否仍在本地清除登录态？"
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if force_reply != QMessageBox.Yes:
                self._auth_changing = False
                return
            try:
                if hasattr(self.cloud_api, "clear_local_session"):
                    self.cloud_api.clear_local_session()
                else:
                    from config import set_cloud_access_token, set_cloud_refresh_token, update_settings
                    self.cloud_api.set_tokens("", "")
                    set_cloud_access_token("")
                    set_cloud_refresh_token("")
                    update_settings(cloud_user_email="")
            except Exception as clear_err:
                logger.warning(f"强制清除本地登录态异常: {clear_err}")
            self._reset_to_logged_out()
            self._auth_changing = False
            self.logout_completed.emit()
            QMessageBox.information(
                self,
                "提示",
                "已在本地清除登录态，但服务端会话可能仍有效，请自行到 jlike.com 撤销。",
            )
            return

        self._reset_to_logged_out()
        self._auth_changing = False
        self.logout_completed.emit()

        QMessageBox.information(self, "提示", "已退出此设备的云端账户。")
