"""Agent 对话用例使用的已认证资源作用域。"""

from __future__ import annotations

from dataclasses import dataclass

from yuxi.shared.errors import PermissionDeniedError


@dataclass(frozen=True, slots=True)
class ActorScope:
    """在认证边界固定用户、APP 与凭据来源。"""

    uid: str
    app_id: str | None
    api_key_id: int | None = None
    is_superadmin: bool = False
    can_view_platform_feedback: bool = False

    def require_platform_feedback(self) -> None:
        """仅允许拥有看板权限的产品登录身份跨会话读取反馈。"""
        if not self.can_view_platform_feedback or self.app_id is not None or self.api_key_id is not None:
            raise PermissionDeniedError("查看集中反馈需要产品登录身份与 dashboard:view 权限")
