"""团队管理 Tab（v3.4）：仅在 Team / Super / Ultimate 档位可用。"""

import logging

from config import IS_APPSTORE_BUILD
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from config import PRICING_URL
from ui.styles import theme_style

logger = logging.getLogger(__name__)


class TeamTab(QWidget):
    """对应旧 SettingsDialog._build_team_tab。"""

    def __init__(
        self,
        ctx=None,
        parent=None,
        space_service=None,
        entitlement_service=None,
        cloud_api=None,
        **_legacy_kwargs,
    ):
        super().__init__(parent)
        self.ctx = ctx
        self._space_service = space_service
        self._entitlement_service = entitlement_service
        self._cloud_api = cloud_api
        if ctx is not None:
            if self._space_service is None:
                self._space_service = getattr(ctx, "space_service", None)
            if self._entitlement_service is None:
                self._entitlement_service = getattr(ctx, "entitlement_service", None)
            if self._cloud_api is None:
                self._cloud_api = getattr(ctx, "cloud_api", None)
        # Why: entitlement_service 是惰性单例。设置页可能在用户登录、文件同步栈
        # 建好之前就被打开，此时 ctx.entitlement_service 仍是 None。退化到全局
        # 单例，保证团队 tab 总能拿到与主程序一致的实例并订阅其档位变更。
        if self._entitlement_service is None:
            try:
                from core.entitlement_service import get_entitlement_service
                repo = getattr(ctx, "repository", None) if ctx is not None else None
                self._entitlement_service = get_entitlement_service(repository=repo)
            except Exception:
                logger.debug("退化获取 entitlement_service 失败", exc_info=True)
                self._entitlement_service = None

        self._team_space_list = None
        self._team_member_list = None
        self._team_enabled = False
        self._body = None

        # 根布局只建一次；闸门视图（_body）由 _rebuild 整体替换。
        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(0, 0, 0, 0)
        self._root_layout.setSpacing(0)

        # 订阅档位变化：用户登录 / 升级导致档位刷新后，团队 tab 自动重渲染，
        # 不再卡在登录前写入的 free 缓存上。
        if self._entitlement_service is not None:
            try:
                self._entitlement_service.entitlement_changed.connect(
                    self._on_entitlement_changed
                )
            except Exception:
                logger.debug("订阅 entitlement_changed 失败", exc_info=True)

        self._rebuild()
        # 构造时若已登录，主动刷新一次档位。否则用户在已登录状态下打开设置，
        # 团队 tab 只会读到本地可能过期的缓存（如登录前写入的 free 兜底值）。
        self._maybe_refresh_entitlement()

    # ---- 对外接口 ----

    def set_cloud_api(self, cloud_api) -> None:
        """供 SettingsDialog 在用户于云端 tab 登录后调用：接上新 client 并刷新档位。

        Why: 用户在设置对话框内的云端 tab 登录时，团队 tab 早已构造完毕。
        若不在这里触发档位刷新，团队 tab 会一直停留在登录前的 free 档位，
        误显示"升级到 Team 档位"。
        """
        self._cloud_api = cloud_api
        self._maybe_refresh_entitlement()
        if cloud_api is None:
            self._rebuild()

    def cleanup(self) -> None:
        """断开对单例 entitlement_service 的订阅，防止设置对话框关闭后悬挂回调。"""
        if self._entitlement_service is not None:
            try:
                self._entitlement_service.entitlement_changed.disconnect(
                    self._on_entitlement_changed
                )
            except (RuntimeError, TypeError):
                pass

    # ---- 档位刷新 ----

    def _maybe_refresh_entitlement(self) -> None:
        """已登录时后台刷新会员档位；结果经 entitlement_changed 触发重渲染。

        覆盖两种场景：
        - 构造时用户已登录，但本地缓存是过期档位（如登录前写入的 free 兜底值）；
        - 用户在设置对话框内的云端 tab 登录后，由 set_cloud_api 接上新 client。
        """
        ent = self._entitlement_service
        cloud_api = self._resolve_cloud_api()
        if ent is None or cloud_api is None:
            return
        if not getattr(cloud_api, "is_authenticated", False):
            return
        try:
            ent.set_cloud_api(cloud_api)
            ent.refresh_async()
        except Exception:
            logger.debug("触发档位刷新失败", exc_info=True)

    # ---- 档位变化 → 重渲染 ----

    def _on_entitlement_changed(self, *_args) -> None:
        self._rebuild()

    def _rebuild(self) -> None:
        """整体替换闸门视图，使其反映当前会员档位。"""
        if self._body is not None:
            self._root_layout.removeWidget(self._body)
            self._body.deleteLater()
            self._body = None
        self._team_space_list = None
        self._team_member_list = None
        self._body = QWidget(self)
        self._root_layout.addWidget(self._body)
        self._team_enabled = self._build_body(self._body)
        if self._team_enabled:
            self._refresh_team_spaces()

    def _build_body(self, container: QWidget) -> bool:
        layout = QVBoxLayout(container)
        layout.setSpacing(10)
        layout.setContentsMargins(12, 12, 12, 12)

        desc = QLabel(
            "团队空间是可选协作增强；未启用或不可用时，本地剪贴板历史、搜索、收藏和热键仍可正常使用。"
        )
        desc.setWordWrap(True)
        desc.setStyleSheet(theme_style("color:$secondary;font-size:12px;padding:0 0 6px 0;"))
        layout.addWidget(desc)

        ent = None
        if self._entitlement_service is not None:
            try:
                ent = self._entitlement_service.current()
            except Exception:
                ent = None
        plan_val = ""
        if ent is not None and ent.plan is not None:
            plan_val = getattr(ent.plan, "value", str(ent.plan))

        team_enabled = plan_val in ("team", "super", "ultimate")

        if not team_enabled:
            tip = QLabel("当前账号未启用团队功能。" if IS_APPSTORE_BUILD else "升级到 Team 档位（或 Super / Ultimate）以解锁团队功能。")
            tip.setWordWrap(True)
            tip.setStyleSheet(theme_style("color:$secondary;padding:16px;"))
            layout.addWidget(tip)
            upgrade_btn = QPushButton("查看套餐")
            upgrade_btn.clicked.connect(self._open_pricing_page)
            upgrade_btn.setVisible(not IS_APPSTORE_BUILD)
            layout.addWidget(upgrade_btn)
            layout.addStretch()
            return False

        # 上半区：team 空间列表 + 新建按钮
        spaces_label = QLabel("团队空间")
        spaces_label.setStyleSheet(theme_style("color:$secondary;font-size:11px;font-weight:600;"))
        layout.addWidget(spaces_label)

        self._team_space_list = QListWidget()
        self._team_space_list.itemSelectionChanged.connect(self._on_team_space_selected)
        layout.addWidget(self._team_space_list, 1)

        space_btn_row = QHBoxLayout()
        new_space_btn = QPushButton("新建空间")
        new_space_btn.clicked.connect(self._on_team_new_space)
        space_btn_row.addWidget(new_space_btn)
        invite_btn = QPushButton("邀请成员")
        invite_btn.clicked.connect(self._on_team_invite_member)
        space_btn_row.addWidget(invite_btn)
        space_btn_row.addStretch()
        layout.addLayout(space_btn_row)

        # 下半区：成员列表
        members_label = QLabel("成员")
        members_label.setStyleSheet(theme_style("color:$secondary;font-size:11px;font-weight:600;"))
        layout.addWidget(members_label)

        self._team_member_list = QListWidget()
        layout.addWidget(self._team_member_list, 1)
        return True

    def _refresh_team_spaces(self):
        if self._team_space_list is None:
            return
        self._team_space_list.clear()
        if self._space_service is None:
            return
        try:
            spaces = self._space_service.list_spaces()
        except Exception as exc:
            logger.debug(f"list_spaces 失败: {exc}")
            spaces = []
        for sp in spaces:
            label = f"{sp.name or sp.id[:8]}  ({sp.type})"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, sp.id)
            self._team_space_list.addItem(item)

    def _on_team_space_selected(self):
        if self._team_member_list is None:
            return
        self._team_member_list.clear()
        item = self._team_space_list.currentItem()
        if item is None or self._space_service is None:
            return
        space_id = item.data(Qt.UserRole)
        try:
            members = self._space_service.list_members(space_id)
        except Exception as exc:
            logger.debug(f"list_members 失败: {exc}")
            members = []
        for m in members:
            self._team_member_list.addItem(f"{m.user_id}  [{m.role}]")

    def _on_team_new_space(self):
        cloud_api = self._resolve_cloud_api()
        if cloud_api is None:
            QMessageBox.warning(self, "提示", "未登录或云端服务不可用，请先登录。")
            return
        name, ok = QInputDialog.getText(self, "新建团队空间", "空间名称：")
        if not ok or not name.strip():
            return
        try:
            self._create_team_space(cloud_api, name.strip())
        except Exception as exc:
            QMessageBox.warning(self, "创建失败", str(exc))
            return
        self._refresh_team_spaces()

    def _create_team_space(self, cloud_api, name: str) -> dict:
        """在后端创建 team 空间，再把后端返回的空间落本地。

        Why: 团队空间必须先在后端注册，邀请成员等云端操作才认得它。
        旧实现只调 space_service.create_space() 写本地库，后端不知情，
        导致邀请成员报"服务器错误 (404)"。
        """
        remote = cloud_api.create_space(name=name, type_="team")
        # 后端 SpaceController::createSpace 返回 {"success":true,"space":{...}}
        space = remote.get("space") if isinstance(remote, dict) else None
        if not isinstance(space, dict):
            # 兼容后端未来可能直接返回扁平结构
            space = remote if isinstance(remote, dict) and remote.get("id") else None
        if not space or not space.get("id"):
            raise RuntimeError("后端创建空间未返回有效数据")
        if self._space_service is not None:
            self._space_service.upsert_from_remote(space)
        return space

    def _resolve_cloud_api(self):
        """每次使用前重新解析 cloud_api。

        Why: 构造 team_tab 时 ctx.cloud_api 可能还是 None（用户尚未登录），
        之后用户在云端 tab 登录会把 client 写回 ctx.cloud_api，
        缓存的 self._cloud_api 永远拿不到。
        """
        if self._cloud_api is not None:
            return self._cloud_api
        if self.ctx is not None:
            return getattr(self.ctx, "cloud_api", None)
        return None

    def _on_team_invite_member(self):
        if self._team_space_list is None:
            return
        item = self._team_space_list.currentItem()
        if item is None:
            QMessageBox.information(self, "提示", "请先选择一个团队空间。")
            return
        cloud_api = self._resolve_cloud_api()
        if cloud_api is None:
            QMessageBox.warning(self, "邀请失败", "未登录或云端服务不可用，请先登录。")
            return
        space_id = item.data(Qt.UserRole)
        email, ok = QInputDialog.getText(self, "邀请成员", "邀请成员邮箱：")
        if not ok or not email.strip():
            return
        role, ok = QInputDialog.getItem(
            self, "邀请角色", "成员权限：", ["editor", "viewer"], 0, False,
        )
        if not ok:
            return
        try:
            resp = cloud_api.invite_space_member(
                space_id=space_id, email=email.strip(), role=role,
            )
        except Exception as exc:
            QMessageBox.warning(self, "邀请失败", str(exc))
            return

        status = (resp or {}).get("status") or ""
        invite_url = (resp or {}).get("invitation_url") or ""
        if status == "invite_pending":
            self._show_invite_link(
                f"{email} 尚未注册，请把邀请链接复制并转发给对方：",
                invite_url,
            )
        elif status == "added":
            if invite_url:
                self._show_invite_link(
                    f"已把 {email} 加入空间。可把链接发给对方让 ta 通过链接进入：",
                    invite_url,
                )
            else:
                QMessageBox.information(self, "邀请成功", f"已邀请 {email} 加入空间。")
        else:
            QMessageBox.information(self, "邀请", resp.get("message") or "请求已提交。")
        self._on_team_space_selected()

    def _show_invite_link(self, prompt: str, url: str):
        if not url:
            QMessageBox.information(self, "邀请", prompt)
            return
        box = QMessageBox(self)
        box.setWindowTitle("邀请链接")
        box.setText(prompt)
        box.setInformativeText(url)
        copy_btn = box.addButton("复制链接", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is copy_btn:
            try:
                QGuiApplication.clipboard().setText(url)
            except Exception as exc:
                logger.debug(f"复制邀请链接失败: {exc}")

    def _open_pricing_page(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if not IS_APPSTORE_BUILD:
            QDesktopServices.openUrl(QUrl(PRICING_URL))
