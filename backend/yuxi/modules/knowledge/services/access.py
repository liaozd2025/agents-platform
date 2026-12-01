"""知识库当前读取权限与调用方选择的交集。"""

from dataclasses import replace
from typing import Any, Literal

from yuxi.modules.identity.models import User
from yuxi.modules.identity.permissions import ResourcePermission, resolve_knowledge_base_permission
from yuxi.modules.knowledge.read_models import KnowledgeBaseSummary
from yuxi.modules.knowledge.services import bases
from yuxi.modules.knowledge.utils.security import redact_sensitive_params


async def visible_knowledge_bases(
    uid: str,
    *,
    selection: Literal["all"] | list[str] = "all",
) -> list[dict[str, Any]]:
    """按当前用户权限解析全部或显式选择的知识库摘要。"""
    if selection != "all" and (
        not isinstance(selection, list) or any(not isinstance(kb_id, str) or not kb_id.strip() for kb_id in selection)
    ):
        raise ValueError('知识库选择必须是"all" 或非空字符串组成的列表')
    if not uid or selection == []:
        return []

    from yuxi.modules.identity.permissions.authorization import build_authorization_context
    from yuxi.modules.identity.repositories.users import UserRepository

    user = await UserRepository().get_by_uid(uid)
    if user is None or user.is_deleted:
        return []
    if getattr(user, "user_kind", "human") == "end_user":
        if not user.app_id or not user.owner_user_id:
            return []
        user = await UserRepository().get_by_id(user.owner_user_id)
        if user is None or user.is_deleted or user.is_login_locked():
            return []
    authorization = build_authorization_context(user)
    if not any(authorization.has_permission(key) for key in ("knowledge_base:read", "knowledge_base:manage")):
        return []

    summaries = await get_knowledge_bases_by_user(user)
    selected_ids = None if selection == "all" else {kb_id.strip() for kb_id in selection}
    return [
        {"kb_id": item.kb_id, "name": item.name, "description": item.description, "kb_type": item.kb_type}
        for item in summaries
        if selected_ids is None or item.kb_id in selected_ids
    ]


async def get_knowledge_bases_by_uid(uid: str) -> list[KnowledgeBaseSummary]:
    """根据 uid 获取知识库列表"""
    from yuxi.modules.identity.repositories.users import UserRepository

    user_repo = UserRepository()
    user: User | None = await user_repo.get_by_uid(uid)
    if not user or user.is_deleted:
        return []
    return await get_knowledge_bases_by_user(user)


async def get_knowledge_bases_by_user(user: User | dict) -> list[KnowledgeBaseSummary]:
    """根据用户权限获取知识库列表"""

    all_knowledge_bases = await bases.get_knowledge_bases()

    filtered_knowledge_bases: list[KnowledgeBaseSummary] = []
    for knowledge_base in all_knowledge_bases:
        permission = resolve_knowledge_base_permission(user, knowledge_base)
        if permission == ResourcePermission.NONE:
            continue
        additional_params = knowledge_base.additional_params
        if permission == ResourcePermission.READ:
            additional_params = redact_sensitive_params(additional_params)
        filtered_knowledge_bases.append(
            replace(
                knowledge_base,
                additional_params=additional_params,
                effective_permission=permission,
            )
        )

    return filtered_knowledge_bases


async def check_accessible(user: dict, kb_id: str) -> bool:
    """根据共享范围和当前身份检查指定知识库是否可读。"""
    from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository

    kb = await KnowledgeBaseRepository().get_by_kb_id(kb_id)
    if kb is None:
        return False

    return resolve_knowledge_base_permission(user, kb) != ResourcePermission.NONE
