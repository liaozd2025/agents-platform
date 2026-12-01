"""候选结果和已选用户回填均经过企业组织可见性查询。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from yuxi.modules.identity.services import management


async def test_backfill_uses_same_visibility_and_keeps_page_count(monkeypatch):
    def row(uid):
        return SimpleNamespace(uid=uid, username=uid, display_name=uid, department_id=1), "部门"

    query = AsyncMock(side_effect=[([row("first")], 9), ([row("old")], 1)])
    monkeypatch.setattr(management, "list_authorized_users_page", query)
    auth = object()
    rows, total = await management.read_user_access_options(
        authorization=auth,
        keyword="alice",
        roles=["admin"],
        department_id=1,
        include_uids=["first", "old", "outside"],
        limit=1,
        db=object(),
    )
    page, backfill = query.await_args_list
    assert page.args == backfill.args == (auth, "user:read")
    assert page.kwargs["department_id"] == backfill.kwargs["department_id"] == 1
    assert page.kwargs["keyword"] == "alice" and page.kwargs["roles"] == ["admin"]
    assert backfill.kwargs["uids"] == ["old", "outside"]
    assert [row["uid"] for row in rows] == ["first", "old"]
    assert total == 9
