"""SpacesClient：团队空间（space）+ 分享链接（share-link）接口。

个人空间（None）不调用这些接口。团队空间的响应以 dict 透传给 SpaceService。
"""

from __future__ import annotations

import logging
from typing import Optional, TYPE_CHECKING

import httpx

from core.cloud.http import CloudAPIError, quote_path_segment, requires_plugin_permission

if TYPE_CHECKING:  # pragma: no cover
    from core.cloud_api import CloudAPIClient

logger = logging.getLogger(__name__)


class SpacesClient:
    """团队空间 + 分享链接。"""

    def __init__(self, facade: "CloudAPIClient"):
        self._facade = facade
        self._http = facade._http

    # ========== Space（团队空间）接口 ==========

    @requires_plugin_permission("network")
    def list_spaces(self) -> list:
        """列出当前用户参与的所有 space（个人空间不在此列表内）。"""
        response = self._facade._request("GET", "/api/v1/spaces")
        data = response.json()
        # 服务端可能返回 {"spaces": [...]} 或直接数组；两种都兼容
        if isinstance(data, dict):
            return data.get("spaces", data.get("items", []))
        return data if isinstance(data, list) else []

    def create_space(self, name: str, type_: str) -> dict:
        """创建 space。type_ 常见值：'team' / 'personal'（后者一般由服务端隐式创建）。"""
        payload = {"name": name, "type": type_}
        response = self._facade._request("POST", "/api/v1/spaces", json=payload)
        return response.json()

    def update_space(self, space_id: str, name: str) -> dict:
        """改名。服务端只允许 owner 操作。"""
        sid = quote_path_segment(space_id, "space_id")
        response = self._facade._request(
            "PATCH", f"/api/v1/spaces/{sid}", json={"name": name},
        )
        return response.json()

    def delete_space(self, space_id: str) -> None:
        """删除 space（owner 操作，连带清除成员关系）。"""
        sid = quote_path_segment(space_id, "space_id")
        self._facade._request("DELETE", f"/api/v1/spaces/{sid}")

    @requires_plugin_permission("network")
    def list_space_members(self, space_id: str) -> list:
        """返回 space 成员列表。"""
        sid = quote_path_segment(space_id, "space_id")
        response = self._facade._request("GET", f"/api/v1/spaces/{sid}/members")
        data = response.json()
        if isinstance(data, dict):
            return data.get("members", data.get("items", []))
        return data if isinstance(data, list) else []

    def invite_space_member(self, space_id: str, email: str, role: str) -> dict:
        """邀请成员。返回结构：
        - {status:'added', member:{...}, invitation_url?:str}
        - {status:'invite_pending', invitation_url:str, token:str, email:str}
        - {status:'already_member', ...}
        """
        sid = quote_path_segment(space_id, "space_id")
        payload = {"email": email, "role": role}
        response = self._facade._request(
            "POST", f"/api/v1/spaces/{sid}/members", json=payload,
        )
        return response.json()

    def remove_space_member(self, space_id: str, user_id: str) -> None:
        """将成员移出 space（owner 操作）。"""
        sid = quote_path_segment(space_id, "space_id")
        uid = quote_path_segment(user_id, "user_id")
        self._facade._request("DELETE", f"/api/v1/spaces/{sid}/members/{uid}")

    def leave_space(self, space_id: str) -> None:
        """当前用户主动退出 space。owner 需先转让或删除。"""
        sid = quote_path_segment(space_id, "space_id")
        self._facade._request("POST", f"/api/v1/spaces/{sid}/leave")

    # ========== Invitations（邀请，v3.5） ==========

    @requires_plugin_permission("network")
    def list_space_invitations(self, space_id: str) -> list:
        """列出某 space 的 pending 邀请（owner/editor 可见）。"""
        sid = quote_path_segment(space_id, "space_id")
        response = self._facade._request(
            "GET", f"/api/v1/spaces/{sid}/invitations",
        )
        data = response.json()
        if isinstance(data, dict):
            return data.get("invitations", data.get("items", []))
        return data if isinstance(data, list) else []

    def revoke_space_invitation(self, space_id: str, token: str) -> None:
        """撤销 pending 邀请。"""
        sid = quote_path_segment(space_id, "space_id")
        tok = quote_path_segment(token, "token")
        self._facade._request(
            "DELETE", f"/api/v1/spaces/{sid}/invitations/{tok}",
        )

    @requires_plugin_permission("network")
    def list_incoming_invitations(self) -> list:
        """列出发给当前登录用户邮箱的 pending 邀请。"""
        response = self._facade._request(
            "GET", "/api/v1/invitations/incoming",
        )
        data = response.json()
        if isinstance(data, dict):
            return data.get("invitations", data.get("items", []))
        return data if isinstance(data, list) else []

    def accept_invitation(self, token: str) -> dict:
        """接受邀请。要求 Email 与邀请收件 Email 一致。"""
        tok = quote_path_segment(token, "token")
        response = self._facade._request(
            "POST", f"/api/v1/invitations/{tok}/accept",
        )
        return response.json()

    # ========== Share Link（分享链接）接口 ==========

    @requires_plugin_permission("network")
    def list_share_links(self) -> list:
        """列出当前用户创建的分享链接。"""
        response = self._facade._request("GET", "/api/v1/share-links")
        data = response.json()
        if isinstance(data, dict):
            return data.get("share_links", data.get("items", []))
        return data if isinstance(data, list) else []

    def create_share_link(
        self, space_id: Optional[str], item_ids: list, expires_in_seconds: int,
    ) -> dict:
        """创建分享链接。
        space_id=None 表示分享个人空间条目（与服务端约定一致时可省略字段）。
        """
        payload: dict = {
            "item_ids": list(item_ids),
            "expires_in_seconds": int(expires_in_seconds),
        }
        if space_id:
            payload["space_id"] = space_id
        response = self._facade._request("POST", "/api/v1/share-links", json=payload)
        return response.json()

    def revoke_share_link(self, share_id: str) -> None:
        """吊销分享链接。"""
        sid = quote_path_segment(share_id, "share_id")
        self._facade._request("DELETE", f"/api/v1/share-links/{sid}")

    def view_share_link(self, token: str) -> dict:
        """公开只读视图——不鉴权。
        故意不走 _request（它会强制加 Authorization）；直接用底层 httpx client。
        """
        tok = quote_path_segment(token, "token")
        try:
            with self._http.connection() as client:
                resp = client.get(f"/api/v1/share-links/view/{tok}")
        except httpx.TimeoutException:
            raise CloudAPIError("请求超时，请检查网络连接")
        except httpx.ConnectError:
            raise CloudAPIError("无法连接到云端服务器，请检查网络")
        except httpx.HTTPError as e:
            raise CloudAPIError(f"网络请求失败: {e}")
        if resp.status_code >= 400:
            try:
                error_data = resp.json() or {}
                msg = error_data.get("error", error_data.get("detail", f"服务器错误 ({resp.status_code})"))
            except Exception:
                error_data, msg = {}, f"服务器错误 ({resp.status_code})"
            raise CloudAPIError(msg, resp.status_code, error_data)
        return resp.json()
