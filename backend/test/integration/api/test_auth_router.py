"""
Integration tests for authentication-related API routes.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import yuxi.modules.identity.services.login_limits as login_limiter
from test.integration.api.helpers import delete_department_by_id, delete_user_by_id
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.schema import require_current_schema
from yuxi.infrastructure.redis import close_async_redis_client, create_async_redis_client, get_async_redis_client
from yuxi.modules.identity.models import (
    ROOT_DEPARTMENT_ID,
    Department,
    Role,
    RoleDefaultDepartment,
    RolePermission,
    SecurityAudit,
    User,
    UserRoleAssignment,
)
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.system.models import OperationLog
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest_asyncio.fixture
async def user_management_test_users(test_client):
    """创建不依赖外部凭据的用户管理测试账号。"""

    pg_manager.initialize()
    await pg_manager.async_engine.dispose()
    await require_current_schema(pg_manager)

    suffix = uuid.uuid4().hex[:10]
    password = f"Pw!{uuid.uuid4().hex}"
    async with pg_manager.get_async_session_context() as session:
        root = await session.get(Department, ROOT_DEPARTMENT_ID)
        assert root is not None, "用户管理集成测试需要现有集团根节点"
        roles = {role.code: role for role in (await session.scalars(select(Role).where(Role.code.in_(("superadmin", "user"))))).all()}
        users = [
            User(
                username=f"pytest-user-admin-{suffix}",
                display_name="用户列表管理员",
                uid=f"pytest_user_admin_{suffix}",
                password_hash=AuthUtils.hash_password(password),
                department_id=root.id,
            ),
            User(
                username=f"pytest-user-standard-{suffix}",
                uid=f"pytest_user_standard_{suffix}",
                password_hash=AuthUtils.hash_password(password),
                department_id=root.id,
            ),
        ]
        session.add_all(users)
        await session.flush()
        session.add_all(
            [
                UserRoleAssignment(user=users[0], role=roles["superadmin"], scope_mode="inherit"),
                UserRoleAssignment(user=users[1], role=roles["user"], scope_mode="inherit"),
            ]
        )
        user_ids = [user.id for user in users]

    headers = []
    for user in users:
        response = await test_client.post("/api/auth/token", data={"username": user.uid, "password": password})
        assert response.status_code == 200, response.text
        headers.append({"Authorization": f"Bearer {response.json()['access_token']}"})

    try:
        yield {
            "admin_headers": headers[0],
            "standard_headers": headers[1],
            "admin_username": users[0].username,
            "password": password,
            # 用主键定位本用例创建的管理员，避免列表中同名账号干扰断言。
            "admin_id": users[0].id,
        }
    finally:
        async with pg_manager.get_async_session_context() as session:
            await session.execute(delete(SecurityAudit).where(SecurityAudit.actor_user_id.in_(user_ids)))
            await session.execute(delete(OperationLog).where(OperationLog.user_id.in_(user_ids)))
            await session.execute(delete(User).where(User.id.in_(user_ids)))
        await pg_manager.async_engine.dispose()


@pytest.fixture()
async def isolated_redis_client():
    """把进程内共享 Redis 客户端绑定到当前用例的 loop，结束后关闭。

    集成套件跨用例共享 pytest 进程内的 Redis 单例；若其在上一个用例的 loop
    中创建、本用例 loop 中复用会报 "attached to a different loop"。先关闭再
    重建，保证本用例拿到绑定当前 loop 的新客户端。
    """
    await close_async_redis_client()
    client = await get_async_redis_client()
    yield client
    await close_async_redis_client()


async def _expire_login_lock(user_id: int) -> None:
    """用一次性引擎把用户锁定截止时间改到过去。

    不复用 pg_manager 的共享引擎：其连接池绑定在别的 loop 上，
    跨用例事件循环复用会报 "attached to a different loop"。
    """
    engine = create_async_engine(os.environ["POSTGRES_URL"])
    try:
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as session:
            await session.execute(update(User).where(User.id == user_id).values(login_locked_until=utc_now() - timedelta(seconds=1)))
            await session.commit()
    finally:
        await engine.dispose()


async def _clear_login_failure_keys():
    # 每个用例的事件循环不同，不复用共享单例客户端
    redis = await create_async_redis_client()
    try:
        keys = [key async for key in redis.scan_iter(match="yuxi:login-failure:*")]
        if keys:
            await redis.delete(*keys)
    finally:
        await redis.aclose()


@pytest_asyncio.fixture(autouse=True)
async def _reset_login_rate_limits(test_client):
    """清理 Redis 登录失败计数，避免用例间通过共享 Redis 相互影响。"""
    await _clear_login_failure_keys()
    yield
    await _clear_login_failure_keys()
    # 一次成功登录会清空内存中间件在同一 IP 上的滑动窗口计数，
    # 避免失败密集的用例把同 IP 的后续用例顶到中间件限速。
    username = os.getenv("TEST_USERNAME")
    password = os.getenv("TEST_PASSWORD")
    if username and password:
        await test_client.post("/api/auth/token", data={"username": username, "password": password})


async def _require_superadmin(test_client, headers):
    response = await test_client.get("/api/auth/me", headers=headers)
    assert response.status_code == 200, response.text
    if "superadmin" not in {role["code"] for role in response.json()["roles"]}:
        pytest.fail("This test requires TEST_USERNAME to be a superadmin account.")


async def _create_department_with_admin(test_client, headers, label: str) -> dict:
    suffix = uuid.uuid4().hex[:8]
    admin_uid = f"adm{label}_{suffix}"
    admin_password = f"Pw!{suffix}"
    response = await test_client.post(
        "/api/departments",
        json={
            "name": f"pytest_{label}_{suffix}",
            "description": "pytest managed department",
            "admin_uid": admin_uid,
            "admin_password": admin_password,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text

    login_response = await test_client.post(
        "/api/auth/token",
        data={"username": admin_uid, "password": admin_password},
    )
    assert login_response.status_code == 200, login_response.text

    login_payload = login_response.json()
    return {
        "department": response.json(),
        "admin_id": login_payload["user_id"],
        "admin_headers": {"Authorization": f"Bearer {login_payload['access_token']}"},
    }


async def _create_department(test_client, headers, label: str, parent_id: int) -> dict:
    """在指定父节点下创建一个测试组织节点。"""

    response = await test_client.post(
        "/api/departments",
        json={
            "name": f"pytest_{label}_{uuid.uuid4().hex[:8]}",
            "description": "pytest managed department",
            "parent_id": parent_id,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_custom_user(
    test_client,
    department_id: int,
    *,
    permission_keys: tuple[str, ...],
    scope_type: str = "selected_organizations_and_descendants",
) -> dict:
    """创建具有指定权限和数据范围的测试用户。"""

    suffix = uuid.uuid4().hex[:10]
    password = f"Pw!{uuid.uuid4().hex}"
    async with pg_manager.get_async_session_context() as session:
        role = Role(
            code=f"pytest_user_scope_{suffix}",
            name="用户权限测试角色",
            description="",
            is_builtin=False,
            is_active=True,
            default_scope_type=scope_type,
            permissions=[RolePermission(permission_key=key) for key in permission_keys],
            default_departments=(
                [RoleDefaultDepartment(department_id=department_id)] if scope_type == "selected_organizations_and_descendants" else []
            ),
        )
        user = User(
            username=f"pytest-user-scope-{suffix}",
            uid=f"pytest_user_scope_{suffix}",
            password_hash=AuthUtils.hash_password(password),
            department_id=department_id,
        )
        session.add_all([role, user])
        await session.flush()
        session.add(UserRoleAssignment(user=user, role=role, scope_mode="inherit"))
        user_id = user.id
        role_id = role.id

    response = await test_client.post("/api/auth/token", data={"username": user.uid, "password": password})
    assert response.status_code == 200, response.text
    login_payload = response.json()
    assert "role" not in login_payload
    assert [item["code"] for item in login_payload["roles"]] == [role.code]
    assert set(login_payload["effective_permissions"]) == {"agent:use", *permission_keys}
    return {
        "user_id": user_id,
        "role_id": role_id,
        "headers": {"Authorization": f"Bearer {login_payload['access_token']}"},
    }


async def _cleanup_custom_user(user_id: int, role_id: int) -> None:
    """清理自定义角色及其用户。"""

    async with pg_manager.get_async_session_context() as session:
        await session.execute(delete(SecurityAudit).where(SecurityAudit.actor_user_id == user_id))
        await session.execute(delete(OperationLog).where(OperationLog.user_id == user_id))
        await session.execute(delete(User).where(User.id == user_id))
        await session.execute(delete(Role).where(Role.id == role_id))


async def _create_user(
    test_client,
    headers,
    label: str,
    role_code: str = "user",
    department_id: int | None = None,
) -> dict:
    suffix = uuid.uuid4().hex[:8]
    payload = {
        "username": f"u{label}_{suffix}",
        "password": f"Pw!{suffix}",
    }
    if role_code != "user":
        overview = await test_client.get("/api/roles/overview", headers=headers)
        assert overview.status_code == 200, overview.text
        role = next(item for item in overview.json()["roles"] if item["code"] == role_code)
        payload["role_assignments"] = [{"role_id": role["id"], "scope_mode": "inherit"}]
    if department_id is not None:
        payload["department_id"] = department_id

    response = await test_client.post("/api/auth/users", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _listed_user_ids(test_client, headers):
    """读取所有可见页，在已有大量用户的库中也检查完整的授权范围。"""
    ids = set()
    skip = 0
    while True:
        response = await test_client.get("/api/auth/users", params={"skip": skip, "limit": 100}, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        ids.update(item["id"] for item in page)
        skip += len(page)
        if skip >= int(response.headers["X-Total-Count"]):
            return ids
        assert page, "分页提前结束"


async def _cleanup_user(test_client, headers, user_id: int) -> None:
    response = await test_client.delete(f"/api/auth/users/{user_id}", headers=headers)
    assert response.status_code in {200, 404}, response.text


async def _cleanup_department(test_client, headers, department_id: int) -> None:
    response = await test_client.delete(f"/api/departments/{department_id}", headers=headers)
    assert response.status_code in {200, 404}, response.text


async def test_login_with_invalid_credentials(test_client):
    response = await test_client.post("/api/auth/token", data={"username": "invalid", "password": "invalid"})
    assert response.status_code == 401
    assert "detail" in response.json()


async def test_login_with_username_identifier(test_client, user_management_test_users):
    """旧 OA 同步账号保存在 username 后，必须可用于独立账号密码登录。"""

    response = await test_client.post(
        "/api/auth/token",
        data={
            "username": user_management_test_users["admin_username"],
            "password": user_management_test_users["password"],
        },
    )
    assert response.status_code == 200, response.text


async def test_user_is_locked_after_repeated_failed_logins(test_client, standard_user):
    uid = standard_user["user"]["uid"]

    for attempt in range(1, 5):
        response = await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})
        assert response.status_code == 401, response.text
        assert response.json()["detail"] == "用户名或密码错误"

    locked_response = await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})
    assert locked_response.status_code == 423, locked_response.text
    assert "X-Lock-Remaining" in locked_response.headers
    assert "账户已被锁定" in locked_response.json()["detail"]

    still_locked_response = await test_client.post(
        "/api/auth/token",
        data={"username": uid, "password": standard_user["password"]},
    )
    assert still_locked_response.status_code == 423, still_locked_response.text
    assert "X-Lock-Remaining" in still_locked_response.headers
    assert "登录被锁定" in still_locked_response.json()["detail"]


async def test_login_rate_limit_blocks_repeated_failures_per_ip_and_account(test_client, isolated_redis_client):
    # 测试进程连 localhost:5050，服务端看到的来源 IP 是 127.0.0.1
    identifier = f"nouser_{uuid.uuid4().hex[:8]}"
    for _ in range(login_limiter.LOGIN_FAILURE_IP_ACCOUNT_MAX - 1):
        await login_limiter.record_login_failure("127.0.0.1", identifier)

    failure_response = await test_client.post(
        "/api/auth/token",
        data={"username": identifier, "password": "wrong-password"},
    )
    assert failure_response.status_code == 401, failure_response.text

    # 第 10 次失败后，同 IP+账号组合进入滑动窗口限速
    blocked_response = await test_client.post(
        "/api/auth/token",
        data={"username": identifier, "password": "wrong-password"},
    )
    assert blocked_response.status_code == 429, blocked_response.text
    assert int(blocked_response.headers["Retry-After"]) >= 1
    assert "过于频繁" in blocked_response.json()["detail"]


async def test_expired_lock_resets_failure_count_before_next_failure(test_client, standard_user):
    uid = standard_user["user"]["uid"]

    for _ in range(4):
        response = await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})
        assert response.status_code == 401, response.text
    # 第 5 次失败触发账号锁定
    locked_response = await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})
    assert locked_response.status_code == 423, locked_response.text

    # 把锁定截止时间改到过去，模拟锁定到期
    await _expire_login_lock(standard_user["user"]["id"])

    # 锁定过期后首次失败应是普通 401，而不是失败计数残留导致的立即再锁定
    wrong_response = await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})
    assert wrong_response.status_code == 401, wrong_response.text

    # 正确密码可正常登录
    success_response = await test_client.post(
        "/api/auth/token",
        data={"username": uid, "password": standard_user["password"]},
    )
    assert success_response.status_code == 200, success_response.text


async def test_admin_can_login_and_fetch_profile(test_client, admin_headers):
    profile_response = await test_client.get("/api/auth/me", headers=admin_headers)
    assert profile_response.status_code == 200
    data = profile_response.json()
    assert data["username"]
    assert data["id"]
    assert data["roles"]
    assert "role:read" in data["effective_permissions"]


async def test_profile_requires_authentication(test_client):
    response = await test_client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.json()["detail"] == "请登录后再访问"


async def test_standard_user_can_change_own_password(test_client, user_management_test_users):
    """普通用户自助改密：原密码校验、拒绝与原密码相同、改密后新旧密码登录结果互换。

    这是「普通用户在页面上改自己密码」的接口契约：只有 user 角色的账号也必须能用，
    因此本用例刻意使用 standard_headers（普通用户），而不是管理员令牌。
    """

    standard_headers = user_management_test_users["standard_headers"]
    password = user_management_test_users["password"]

    me_response = await test_client.get("/api/auth/me", headers=standard_headers)
    assert me_response.status_code == 200, me_response.text
    me = me_response.json()
    login_identifier = me["uid"]
    user_id = me["id"]

    new_password = f"New{uuid.uuid4().hex[:10]}!"

    # 未登录不能改密
    anonymous = await test_client.put(
        "/api/auth/password",
        json={"old_password": password, "new_password": new_password},
    )
    assert anonymous.status_code == 401

    # 原密码错误 → 400，且此时密码未发生任何变化
    wrong_old = await test_client.put(
        "/api/auth/password",
        headers=standard_headers,
        json={"old_password": f"wrong-{password}", "new_password": new_password},
    )
    assert wrong_old.status_code == 400, wrong_old.text
    assert wrong_old.json()["detail"] == "原密码不正确"

    # 新密码与原密码相同 → 400，避免用户误以为改过
    same_password = await test_client.put(
        "/api/auth/password",
        headers=standard_headers,
        json={"old_password": password, "new_password": password},
    )
    assert same_password.status_code == 400, same_password.text
    assert same_password.json()["detail"] == "新密码不能与原密码相同"

    # 新密码不足 8 位 → 422，与管理员设密的下限保持一致
    too_short = await test_client.put(
        "/api/auth/password",
        headers=standard_headers,
        json={"old_password": password, "new_password": "short"},
    )
    assert too_short.status_code == 422, too_short.text

    # 预置登录失败计数，用于验证改密成功后会一并清零
    async with pg_manager.get_async_session_context() as session:
        await session.execute(update(User).where(User.id == user_id).values(login_failed_count=3))
        await session.commit()

    changed = await test_client.put(
        "/api/auth/password",
        headers=standard_headers,
        json={"old_password": password, "new_password": new_password},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["message"] == "密码修改成功"

    # 真 HTTP 复核：旧密码失效、新密码可用（只看接口返回值不算证据）
    old_login = await test_client.post("/api/auth/token", data={"username": login_identifier, "password": password})
    assert old_login.status_code == 401, old_login.text
    new_login = await test_client.post("/api/auth/token", data={"username": login_identifier, "password": new_password})
    assert new_login.status_code == 200, new_login.text

    # 失败计数已清零；并写入「密码已更新」操作日志（批量运维判断「是否改过密码」依赖该文案）
    async with pg_manager.get_async_session_context() as session:
        refreshed = await session.get(User, user_id)
        assert refreshed is not None
        assert refreshed.login_failed_count == 0
        logs = (await session.scalars(select(OperationLog).where(OperationLog.user_id == user_id))).all()
    assert any("密码已更新" in (log.details or "") for log in logs)


async def test_admin_can_create_and_delete_user(test_client, admin_headers):
    suffix = uuid.uuid4().hex[:8]
    payload = {
        "username": f"rtu_{suffix}",
        "password": "routerTest123!",
    }
    create_response = await test_client.post("/api/auth/users", json=payload, headers=admin_headers)
    assert create_response.status_code == 200, create_response.text

    created_user = create_response.json()
    assert created_user["username"] == payload["username"]
    assert "role" not in created_user
    assert [role["code"] for role in created_user["roles"]] == ["user"]

    delete_response = await test_client.delete(f"/api/auth/users/{created_user['id']}", headers=admin_headers)
    assert delete_response.status_code == 200, delete_response.text
    delete_payload = delete_response.json()
    assert delete_payload["success"] is True
    assert delete_payload["message"] == "用户已删除"

    assert created_user["id"] not in await _listed_user_ids(test_client, admin_headers)


async def test_admin_can_create_user_with_explicit_default_role(test_client, admin_headers):
    """显式提交默认普通用户角色时，创建流程不能触发异步懒加载异常。"""

    overview_response = await test_client.get("/api/roles/overview", headers=admin_headers)
    assert overview_response.status_code == 200, overview_response.text
    user_role = next(item for item in overview_response.json()["roles"] if item["code"] == "user")
    suffix = uuid.uuid4().hex[:8]
    payload = {
        "username": f"explicit_{suffix}",
        "password": "routerTest123!",
        "role_assignments": [{"role_id": user_role["id"], "scope_mode": "inherit"}],
    }

    create_response = await test_client.post("/api/auth/users", json=payload, headers=admin_headers)
    assert create_response.status_code == 200, create_response.text
    created_user = create_response.json()
    assert [role["code"] for role in created_user["roles"]] == ["user"]

    delete_response = await test_client.delete(f"/api/auth/users/{created_user['id']}", headers=admin_headers)
    assert delete_response.status_code == 200, delete_response.text


async def test_admin_user_page_filters_before_pagination_and_excludes_deleted(test_client, admin_headers):
    suffix = uuid.uuid4().hex[:8]
    created_users = []
    try:
        for index in range(3):
            response = await test_client.post(
                "/api/auth/users",
                json={
                    "username": f"paged_{suffix}_{index}",
                    "password": "routerTest123!",
                },
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            created_users.append(response.json())

        delete_response = await test_client.delete(f"/api/auth/users/{created_users[1]['id']}", headers=admin_headers)
        assert delete_response.status_code == 200, delete_response.text

        page_response = await test_client.get(
            "/api/auth/users/page",
            params={"search": f"paged_{suffix}", "offset": 1, "limit": 1, "role": "user"},
            headers=admin_headers,
        )
        assert page_response.status_code == 200, page_response.text
        page = page_response.json()
        assert page["total"] == 2
        assert page["limit"] == 1
        assert page["offset"] == 1
        assert [item["id"] for item in page["items"]] == [created_users[2]["id"]]
        assert created_users[1]["id"] not in {item["id"] for item in page["items"]}
    finally:
        for user in created_users:
            await test_client.delete(f"/api/auth/users/{user['id']}", headers=admin_headers)


async def test_user_list_returns_display_name(test_client, user_management_test_users):
    """用户列表必须返回已同步的展示姓名，供管理界面区分同类账号。"""

    # 当前集成库可能已有大量迁移用户，避免默认分页遗漏本用例新建的账号。
    response = await test_client.get(
        "/api/auth/users",
        params={"keyword": user_management_test_users["admin_username"]},
        headers=user_management_test_users["admin_headers"],
    )

    assert response.status_code == 200, response.text
    listed_user = next(item for item in response.json() if item["id"] == user_management_test_users["admin_id"])
    assert listed_user["display_name"] == "用户列表管理员"


async def test_user_list_paginates_and_returns_filtered_total(test_client, user_management_test_users):
    """用户列表只返回目标页，并在响应头提供筛选后的总数。"""

    keyword = user_management_test_users["admin_username"]
    response = await test_client.get(
        f"/api/auth/users?skip=0&limit=1&keyword={keyword}",
        headers=user_management_test_users["admin_headers"],
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-total-count"] == "1"
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == user_management_test_users["admin_id"]

    # 请求超出唯一匹配项的下一页时仍保留总数，但不返回重复或额外数据。
    next_page = await test_client.get(
        f"/api/auth/users?skip=1&limit=1&keyword={keyword}",
        headers=user_management_test_users["admin_headers"],
    )
    assert next_page.status_code == 200, next_page.text
    assert next_page.headers["x-total-count"] == "1"
    assert next_page.json() == []


async def test_admin_password_mutations_reject_passwords_shorter_than_eight_characters(test_client, admin_headers, standard_user):
    create_response = await test_client.post(
        "/api/auth/users",
        json={"username": f"weak_{uuid.uuid4().hex[:8]}", "password": "short"},
        headers=admin_headers,
    )
    assert create_response.status_code == 422, create_response.text
    assert create_response.json()["detail"][0]["loc"] == ["body", "password"]

    update_response = await test_client.put(
        f"/api/auth/users/{standard_user['user']['id']}",
        json={"password": "short"},
        headers=admin_headers,
    )
    assert update_response.status_code == 422, update_response.text
    assert update_response.json()["detail"][0]["loc"] == ["body", "password"]


async def test_user_management_follows_authorized_organization_subtree(test_client, user_management_test_users):
    """用户管理应覆盖授权子树、隔离兄弟组织并保留直属查询。"""

    admin_headers = user_management_test_users["admin_headers"]

    user_ids: list[int] = []
    admin_ids: list[int] = []
    department_ids: list[int] = []
    custom_reader = None
    self_updater = None

    try:
        dept_a = await _create_department_with_admin(test_client, admin_headers, "a")
        dept_b = await _create_department_with_admin(test_client, admin_headers, "b")
        department_a = dept_a["department"]
        department_b = dept_b["department"]
        child_department = await _create_department(test_client, admin_headers, "a_child", department_a["id"])
        department_ids.extend([child_department["id"], department_a["id"], department_b["id"]])
        admin_ids.extend([dept_a["admin_id"], dept_b["admin_id"]])

        user_a = await _create_user(test_client, dept_a["admin_headers"], "a")
        user_ids.append(user_a["id"])
        backup_admin = await _create_user(
            test_client,
            admin_headers,
            "a_admin",
            role_code="admin",
            department_id=department_a["id"],
        )
        user_ids.append(backup_admin["id"])
        child_user = await _create_user(
            test_client,
            dept_a["admin_headers"],
            "a_child",
            department_id=child_department["id"],
        )
        user_ids.append(child_user["id"])
        user_b = await _create_user(test_client, dept_b["admin_headers"], "b")
        user_ids.append(user_b["id"])
        superadmin_created_user = await _create_user(test_client, admin_headers, "s", department_id=department_b["id"])
        user_ids.append(superadmin_created_user["id"])
        custom_reader = await _create_custom_user(
            test_client,
            department_a["id"],
            permission_keys=("user:read", "department:read"),
        )
        self_updater = await _create_custom_user(
            test_client,
            department_a["id"],
            permission_keys=("user:update",),
            scope_type="self",
        )

        assert user_a["department_id"] == department_a["id"]
        assert child_user["department_id"] == child_department["id"]
        assert superadmin_created_user["department_id"] == department_b["id"]

        forbidden_create = await test_client.post(
            "/api/auth/users",
            json={
                "username": f"ux_{uuid.uuid4().hex[:8]}",
                "password": "routerTest123!",
                "department_id": department_b["id"],
            },
            headers=dept_a["admin_headers"],
        )
        assert forbidden_create.status_code == 404, forbidden_create.text

        list_response = await test_client.get("/api/auth/users", headers=dept_a["admin_headers"])
        assert list_response.status_code == 200, list_response.text
        listed_users = list_response.json()
        listed_user_ids = {user["id"] for user in listed_users}
        assert user_a["id"] in listed_user_ids
        assert child_user["id"] in listed_user_ids
        assert user_b["id"] not in listed_user_ids

        subtree_response = await test_client.get(
            f"/api/auth/users?department_id={department_a['id']}&limit=100",
            headers=dept_a["admin_headers"],
        )
        assert subtree_response.status_code == 200, subtree_response.text
        subtree_ids = {user["id"] for user in subtree_response.json()}
        assert {user_a["id"], child_user["id"]}.issubset(subtree_ids)
        assert user_b["id"] not in subtree_ids

        direct_response = await test_client.get(
            f"/api/auth/users?department_id={department_a['id']}&direct=true&limit=100",
            headers=dept_a["admin_headers"],
        )
        assert direct_response.status_code == 200, direct_response.text
        direct_ids = {user["id"] for user in direct_response.json()}
        assert user_a["id"] in direct_ids
        assert child_user["id"] not in direct_ids

        page_response = await test_client.get(
            "/api/auth/users/page",
            params={"department_id": department_a["id"], "limit": 100},
            headers=dept_a["admin_headers"],
        )
        assert page_response.status_code == 200, page_response.text
        paged_user_ids = {user["id"] for user in page_response.json()["items"]}
        assert {user_a["id"], child_user["id"]}.issubset(paged_user_ids)
        assert user_b["id"] not in paged_user_ids

        options_response = await test_client.get(
            f"/api/auth/users/access-options?department_id={department_a['id']}",
            headers=dept_a["admin_headers"],
        )
        assert options_response.status_code == 200, options_response.text
        access_options = options_response.json()
        option_uids = {user["uid"] for user in access_options}
        assert user_a["uid"] in option_uids
        assert child_user["uid"] in option_uids
        assert user_b["uid"] not in option_uids

        out_of_scope_list = await test_client.get(
            f"/api/auth/users?department_id={department_b['id']}",
            headers=dept_a["admin_headers"],
        )
        assert out_of_scope_list.status_code == 404, out_of_scope_list.text
        out_of_scope_options = await test_client.get(
            f"/api/auth/users/access-options?department_id={department_b['id']}",
            headers=dept_a["admin_headers"],
        )
        assert out_of_scope_options.status_code == 404, out_of_scope_options.text

        custom_list = await test_client.get("/api/auth/users?limit=100", headers=custom_reader["headers"])
        assert custom_list.status_code == 200, custom_list.text
        custom_user_ids = {user["id"] for user in custom_list.json()}
        assert {user_a["id"], child_user["id"], custom_reader["user_id"]}.issubset(custom_user_ids)
        assert user_b["id"] not in custom_user_ids

        custom_tree = await test_client.get("/api/departments", headers=custom_reader["headers"])
        assert custom_tree.status_code == 200, custom_tree.text
        custom_department_ids = {department["id"] for department in custom_tree.json()}
        assert {department_a["parent_id"], department_a["id"], child_department["id"]}.issubset(custom_department_ids)
        assert department_b["id"] not in custom_department_ids

        custom_create = await test_client.post(
            "/api/auth/users",
            json={"username": f"readonly_{uuid.uuid4().hex[:8]}", "password": "routerTest123!"},
            headers=custom_reader["headers"],
        )
        assert custom_create.status_code == 403, custom_create.text

        self_update = await test_client.put(
            f"/api/auth/users/{self_updater['user_id']}",
            json={"username": f"self_{uuid.uuid4().hex[:8]}"},
            headers=self_updater["headers"],
        )
        assert self_update.status_code == 200, self_update.text
        self_move_outside_scope = await test_client.put(
            f"/api/auth/users/{self_updater['user_id']}",
            json={"department_id": department_b["id"]},
            headers=self_updater["headers"],
        )
        assert self_move_outside_scope.status_code == 404, self_move_outside_scope.text

        tree_response = await test_client.get("/api/departments", headers=dept_a["admin_headers"])
        assert tree_response.status_code == 200, tree_response.text
        tree = {department["id"]: department for department in tree_response.json()}
        assert {department_a["parent_id"], department_a["id"], child_department["id"]}.issubset(tree)
        assert department_b["id"] not in tree
        assert tree[department_a["id"]]["user_count"] == 5
        assert tree[child_department["id"]]["user_count"] == 1

        new_child = await _create_department(test_client, admin_headers, "a_new", department_a["id"])
        department_ids.insert(0, new_child["id"])
        refreshed_tree = await test_client.get("/api/departments", headers=dept_a["admin_headers"])
        assert refreshed_tree.status_code == 200, refreshed_tree.text
        assert new_child["id"] in {department["id"] for department in refreshed_tree.json()}

        # 遍历全部可见页，避免既有 OA 用户把测试用户挤出首页。
        superadmin_user_ids = await _listed_user_ids(test_client, admin_headers)
        assert user_a["id"] in superadmin_user_ids
        assert child_user["id"] in superadmin_user_ids
        assert user_b["id"] in superadmin_user_ids

        child_read = await test_client.get(f"/api/auth/users/{child_user['id']}", headers=dept_a["admin_headers"])
        assert child_read.status_code == 200, child_read.text

        cross_read = await test_client.get(f"/api/auth/users/{user_b['id']}", headers=dept_a["admin_headers"])
        assert cross_read.status_code == 404, cross_read.text

        cross_update = await test_client.put(
            f"/api/auth/users/{user_b['id']}",
            json={"username": f"ub_{uuid.uuid4().hex[:8]}"},
            headers=dept_a["admin_headers"],
        )
        assert cross_update.status_code == 404, cross_update.text

        child_update = await test_client.put(
            f"/api/auth/users/{child_user['id']}",
            json={"username": f"child_{uuid.uuid4().hex[:8]}"},
            headers=dept_a["admin_headers"],
        )
        assert child_update.status_code == 200, child_update.text

        move_within_scope = await test_client.put(
            f"/api/auth/users/{user_a['id']}",
            json={"department_id": child_department["id"]},
            headers=dept_a["admin_headers"],
        )
        assert move_within_scope.status_code == 200, move_within_scope.text
        assert move_within_scope.json()["department_id"] == child_department["id"]

        move_outside_scope = await test_client.put(
            f"/api/auth/users/{user_a['id']}",
            json={"department_id": department_b["id"]},
            headers=dept_a["admin_headers"],
        )
        assert move_outside_scope.status_code == 404, move_outside_scope.text

        role_escalation = await test_client.put(f"/api/auth/users/{user_a['id']}", json={"role": "admin"}, headers=dept_a["admin_headers"])
        assert role_escalation.status_code == 422, role_escalation.text

        cross_delete = await test_client.delete(f"/api/auth/users/{user_b['id']}", headers=dept_a["admin_headers"])
        assert cross_delete.status_code == 404, cross_delete.text

        child_delete = await test_client.delete(f"/api/auth/users/{child_user['id']}", headers=dept_a["admin_headers"])
        assert child_delete.status_code == 200, child_delete.text
        user_ids.remove(child_user["id"])

        missing_user_permission = await test_client.get("/api/auth/users", headers=user_management_test_users["standard_headers"])
        assert missing_user_permission.status_code == 403, missing_user_permission.text
        missing_department_permission = await test_client.get("/api/departments", headers=user_management_test_users["standard_headers"])
        assert missing_department_permission.status_code == 403, missing_department_permission.text

        move_admin_with_backup = await test_client.put(
            f"/api/auth/users/{dept_a['admin_id']}",
            json={"department_id": child_department["id"]},
            headers=admin_headers,
        )
        assert move_admin_with_backup.status_code == 200, move_admin_with_backup.text
    finally:
        if custom_reader is not None:
            await _cleanup_custom_user(custom_reader["user_id"], custom_reader["role_id"])
        if self_updater is not None:
            await _cleanup_custom_user(self_updater["user_id"], self_updater["role_id"])
        for user_id in user_ids:
            await _cleanup_user(test_client, admin_headers, user_id)
        for admin_id in admin_ids:
            await _cleanup_user(test_client, admin_headers, admin_id)
        for department_id in department_ids:
            await _cleanup_department(test_client, admin_headers, department_id)


async def test_role_delegation_requires_atomic_permissions_and_scope(test_client, user_management_test_users):
    """非超级管理员只能在同一授权分配完整覆盖时转授角色。"""

    super_headers = user_management_test_users["admin_headers"]
    suffix = uuid.uuid4().hex[:8]
    password = f"Pw!{uuid.uuid4().hex}"
    user_ids: list[int] = []
    role_ids: list[int] = []
    department_ids: list[int] = []

    try:
        dept_a = await _create_department_with_admin(test_client, super_headers, "da")
        dept_b = await _create_department_with_admin(test_client, super_headers, "db")
        department_a = dept_a["department"]
        department_b = dept_b["department"]
        department_ids.extend([department_a["id"], department_b["id"]])
        user_ids.extend([dept_a["admin_id"], dept_b["admin_id"]])

        target_a = await _create_user(test_client, dept_a["admin_headers"], "da")
        target_b = await _create_user(test_client, dept_b["admin_headers"], "db")
        user_ids.extend([target_a["id"], target_b["id"]])

        async with pg_manager.get_async_session_context() as session:
            role_definitions = [
                (
                    f"pytest_delegate_legal_{suffix}",
                    "合法转授角色",
                    "organization_and_descendants",
                    ["user:read"],
                    [],
                ),
                (
                    f"pytest_delegate_high_{suffix}",
                    "超功能权限角色",
                    "self",
                    ["api_key:manage_all"],
                    [],
                ),
                (
                    f"pytest_delegate_wide_{suffix}",
                    "超数据范围角色",
                    "all",
                    ["user:read"],
                    [],
                ),
                (
                    f"pytest_delegate_assign_{suffix}",
                    "仅转授权限角色",
                    "selected_organizations_and_descendants",
                    ["user:role_assign"],
                    [department_a["id"]],
                ),
                (
                    f"pytest_delegate_none_{suffix}",
                    "无范围转授角色",
                    "none",
                    ["user:role_assign", "user:read"],
                    [],
                ),
                (
                    f"pytest_delegate_target_{suffix}",
                    "无范围目标角色",
                    "none",
                    ["user:read"],
                    [],
                ),
            ]
            roles = []
            for code, name, scope_type, permission_keys, default_department_ids in role_definitions:
                role = Role(
                    code=code,
                    name=name,
                    description="",
                    is_builtin=False,
                    is_active=True,
                    default_scope_type=scope_type,
                    permissions=[RolePermission(permission_key=key) for key in permission_keys],
                    default_departments=[RoleDefaultDepartment(department_id=department_id) for department_id in default_department_ids],
                )
                session.add(role)
                roles.append(role)
            await session.flush()
            role_ids.extend(role.id for role in roles)

            split_actor = User(
                username=f"pytest-delegate-split-{suffix}",
                uid=f"pytest_delegate_split_{suffix}",
                password_hash=AuthUtils.hash_password(password),
                department_id=department_a["id"],
            )
            session.add(split_actor)
            await session.flush()
            session.add_all(
                [
                    UserRoleAssignment(user=split_actor, role=roles[3], scope_mode="inherit"),
                    UserRoleAssignment(user=split_actor, role=roles[4], scope_mode="inherit"),
                ]
            )
            split_actor_id = split_actor.id
            user_ids.append(split_actor_id)

        login_response = await test_client.post(
            "/api/auth/token",
            data={"username": f"pytest_delegate_split_{suffix}", "password": password},
        )
        assert login_response.status_code == 200, login_response.text
        split_headers = {"Authorization": f"Bearer {login_response.json()['access_token']}"}

        super_overview = await test_client.get("/api/roles/overview", headers=super_headers)
        assert super_overview.status_code == 200, super_overview.text
        builtin_roles = {role["code"]: role for role in super_overview.json()["roles"]}
        legal_role_id, high_role_id, wide_role_id = role_ids[:3]

        overview_response = await test_client.get(
            f"/api/roles/overview?target_user_id={target_a['id']}",
            headers=dept_a["admin_headers"],
        )
        assert overview_response.status_code == 200, overview_response.text
        assignable_roles = {role["id"]: role for role in overview_response.json()["roles"]}
        assert legal_role_id in assignable_roles
        assert high_role_id not in assignable_roles
        assert builtin_roles["superadmin"]["id"] not in assignable_roles
        assert assignable_roles[wide_role_id]["assignment_constraints"]["can_inherit"] is False
        assert department_a["id"] in assignable_roles[wide_role_id]["assignment_constraints"]["override_department_ids"]

        legal_grant = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": legal_role_id, "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert legal_grant.status_code == 200, legal_grant.text

        legal_revoke = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": builtin_roles["user"]["id"], "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert legal_revoke.status_code == 200, legal_revoke.text

        cross_scope = await test_client.put(
            f"/api/auth/users/{target_b['id']}",
            json={"role_assignments": [{"role_id": legal_role_id, "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert cross_scope.status_code == 404, cross_scope.text

        super_cross_grant = await test_client.put(
            f"/api/auth/users/{target_b['id']}",
            json={"role_assignments": [{"role_id": legal_role_id, "scope_mode": "inherit"}]},
            headers=super_headers,
        )
        assert super_cross_grant.status_code == 200, super_cross_grant.text
        cross_revoke = await test_client.put(
            f"/api/auth/users/{target_b['id']}",
            json={"role_assignments": [{"role_id": builtin_roles["user"]["id"], "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert cross_revoke.status_code == 404, cross_revoke.text

        high_permission = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": high_role_id, "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert high_permission.status_code == 403, high_permission.text

        wide_scope = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": wide_role_id, "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert wide_scope.status_code == 403, wide_scope.text

        narrowed_scope = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={
                "role_assignments": [
                    {
                        "role_id": wide_role_id,
                        "scope_mode": "override",
                        "override_scope_type": "selected_organizations_and_descendants",
                        "override_department_ids": [department_a["id"]],
                    }
                ]
            },
            headers=dept_a["admin_headers"],
        )
        assert narrowed_scope.status_code == 200, narrowed_scope.text

        superadmin_grant = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={
                "reason": "越权测试",
                "role_assignments": [{"role_id": builtin_roles["superadmin"]["id"], "scope_mode": "inherit"}],
            },
            headers=dept_a["admin_headers"],
        )
        assert superadmin_grant.status_code == 403, superadmin_grant.text

        atomic_split = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": legal_role_id, "scope_mode": "inherit"}]},
            headers=split_headers,
        )
        assert atomic_split.status_code == 403, atomic_split.text

        atomic_target_split = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": role_ids[5], "scope_mode": "inherit"}]},
            headers=split_headers,
        )
        assert atomic_target_split.status_code == 403, atomic_target_split.text

        super_grant = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={
                "reason": "测试超级管理员撤销保护",
                "role_assignments": [{"role_id": builtin_roles["superadmin"]["id"], "scope_mode": "inherit"}],
            },
            headers=super_headers,
        )
        assert super_grant.status_code == 200, super_grant.text
        super_revoke = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={"role_assignments": [{"role_id": legal_role_id, "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert super_revoke.status_code == 403, super_revoke.text
        super_restore = await test_client.put(
            f"/api/auth/users/{target_a['id']}",
            json={
                "reason": "恢复测试用户角色",
                "role_assignments": [{"role_id": builtin_roles["user"]["id"], "scope_mode": "inherit"}],
            },
            headers=super_headers,
        )
        assert super_restore.status_code == 200, super_restore.text

        async with pg_manager.get_async_session_context() as session:
            audits = list(
                (
                    await session.scalars(
                        select(SecurityAudit).where(
                            SecurityAudit.target_type == "user",
                            SecurityAudit.target_id == target_a["id"],
                        )
                    )
                ).all()
            )
            assert len(audits) >= 3
            assert all(audit.before_value != audit.after_value for audit in audits)
    finally:
        async with pg_manager.get_async_session_context() as session:
            if user_ids:
                await session.execute(
                    delete(SecurityAudit).where(
                        (SecurityAudit.actor_user_id.in_(user_ids))
                        | ((SecurityAudit.target_type == "user") & SecurityAudit.target_id.in_(user_ids))
                    )
                )
                await session.execute(delete(OperationLog).where(OperationLog.user_id.in_(user_ids)))
                await session.execute(delete(User).where(User.id.in_(user_ids)))
            if role_ids:
                await session.execute(delete(Role).where(Role.id.in_(role_ids)))
        for department_id in department_ids:
            await _cleanup_department(test_client, super_headers, department_id)


async def test_invalid_token_is_rejected(test_client):
    headers = {"Authorization": "Bearer not-a-real-token"}
    response = await test_client.get("/api/auth/me", headers=headers)
    assert response.status_code == 401


async def test_deleted_user_token_is_rejected(test_client, admin_headers, standard_user):
    user_id = standard_user["user"]["id"]

    delete_response = await test_client.delete(f"/api/auth/users/{user_id}", headers=admin_headers)
    assert delete_response.status_code == 200, delete_response.text

    profile_response = await test_client.get("/api/auth/me", headers=standard_user["headers"])
    assert profile_response.status_code == 401


async def test_locked_user_token_is_rejected(test_client, standard_user):
    uid = standard_user["user"]["uid"]

    for _ in range(5):
        await test_client.post("/api/auth/token", data={"username": uid, "password": "wrong-password"})

    profile_response = await test_client.get("/api/auth/me", headers=standard_user["headers"])
    assert profile_response.status_code == 423
    assert "X-Lock-Remaining" in profile_response.headers


async def test_admin_user_page_accepts_multi_select_role_and_department_filters(test_client, admin_headers):
    """恢复单值相等过滤时，表头多选筛选必须在真实 HTTP 链路上失败。"""
    await _require_superadmin(test_client, admin_headers)

    created_users = []
    department_ids: list[int] = []
    admin_ids: list[int] = []
    try:
        dept_a = await _create_department_with_admin(test_client, admin_headers, "m1")
        dept_b = await _create_department_with_admin(test_client, admin_headers, "m2")
        admin_ids = [dept_a["admin_id"], dept_b["admin_id"]]
        department_ids = [dept_a["department"]["id"], dept_b["department"]["id"]]

        for label in ("u1", "u2"):
            response = await test_client.post(
                "/api/auth/users",
                json={
                    "username": f"mu_{uuid.uuid4().hex[:8]}_{label}",
                    "password": "routerTest123!",
                    "department_id": dept_b["department"]["id"],
                },
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            created_users.append(response.json())

        # 超管视角：角色与部门多选同时生效。
        multi_response = await test_client.get(
            "/api/auth/users/page",
            params={
                "roles": "admin,user",
                "department_ids": f"{dept_a['department']['id']},{dept_b['department']['id']}",
                "limit": 100,
            },
            headers=admin_headers,
        )
        assert multi_response.status_code == 200, multi_response.text
        multi_page = multi_response.json()
        assert {item["id"] for item in multi_page["items"]} == {
            dept_a["admin_id"],
            dept_b["admin_id"],
            created_users[0]["id"],
            created_users[1]["id"],
        }

        single_role_response = await test_client.get(
            "/api/auth/users/page",
            params={"roles": "admin", "limit": 100},
            headers=admin_headers,
        )
        assert single_role_response.status_code == 200, single_role_response.text
        single_role_ids = {item["id"] for item in single_role_response.json()["items"]}
        assert dept_a["admin_id"] in single_role_ids
        assert {created_users[0]["id"], created_users[1]["id"]}.isdisjoint(single_role_ids)

        # 显式指定兄弟部门时，整次查询必须拒绝。
        dept_view_response = await test_client.get(
            "/api/auth/users/page",
            params={
                "roles": "admin,user",
                "department_ids": str(dept_b["department"]["id"]),
                "limit": 100,
            },
            headers=dept_a["admin_headers"],
        )
        assert dept_view_response.status_code == 404, dept_view_response.text
        assert str(created_users[0]["uid"]) not in dept_view_response.text
    finally:
        for user in created_users:
            await test_client.delete(f"/api/auth/users/{user['id']}", headers=admin_headers)
        for admin_id in admin_ids:
            await delete_user_by_id(test_client, admin_headers, admin_id)
        for department_id in department_ids:
            await delete_department_by_id(test_client, admin_headers, department_id)


async def test_department_admin_is_limited_to_own_department_users(test_client, admin_headers):
    await _require_superadmin(test_client, admin_headers)

    user_ids: list[int] = []
    admin_ids: list[int] = []
    department_ids: list[int] = []

    try:
        dept_a = await _create_department_with_admin(test_client, admin_headers, "a")
        dept_b = await _create_department_with_admin(test_client, admin_headers, "b")
        department_a = dept_a["department"]
        department_b = dept_b["department"]
        department_ids.extend([department_a["id"], department_b["id"]])
        admin_ids.extend([dept_a["admin_id"], dept_b["admin_id"]])

        user_a = await _create_user(test_client, dept_a["admin_headers"], "a")
        user_b = await _create_user(test_client, dept_b["admin_headers"], "b")
        superadmin_created_user = await _create_user(test_client, admin_headers, "s", department_id=department_b["id"])
        user_ids.extend([user_a["id"], user_b["id"], superadmin_created_user["id"]])

        assert user_a["department_id"] == department_a["id"]
        assert superadmin_created_user["department_id"] == department_b["id"]

        forbidden_create = await test_client.post(
            "/api/auth/users",
            json={
                "username": f"ux_{uuid.uuid4().hex[:8]}",
                "password": "routerTest123!",
                "department_id": department_b["id"],
            },
            headers=dept_a["admin_headers"],
        )
        assert forbidden_create.status_code == 404, forbidden_create.text

        list_response = await test_client.get("/api/auth/users", headers=dept_a["admin_headers"])
        assert list_response.status_code == 200, list_response.text
        listed_users = list_response.json()
        listed_user_ids = {user["id"] for user in listed_users}
        assert user_a["id"] in listed_user_ids
        assert user_b["id"] not in listed_user_ids
        assert all(user["department_id"] == department_a["id"] for user in listed_users)

        page_response = await test_client.get(
            "/api/auth/users/page",
            params={"department_id": department_b["id"], "limit": 100},
            headers=dept_a["admin_headers"],
        )
        assert page_response.status_code == 404, page_response.text

        options_response = await test_client.get("/api/auth/users/access-options", headers=dept_a["admin_headers"])
        assert options_response.status_code == 200, options_response.text
        access_options = options_response.json()
        option_uids = {user["uid"] for user in access_options}
        assert user_a["uid"] in option_uids
        assert user_b["uid"] not in option_uids
        assert all(set(user) == {"uid", "username", "display_name", "department_id", "department_name"} for user in access_options)

        backfill = await test_client.get(
            "/api/auth/users/access-options",
            params={"limit": 0, "include_uids": f"{user_a['uid']},{user_b['uid']}"},
            headers=dept_a["admin_headers"],
        )
        assert backfill.status_code == 200, backfill.text
        assert [row["uid"] for row in backfill.json()] == [user_a["uid"]]
        superadmin_user_ids = await _listed_user_ids(test_client, admin_headers)
        assert user_a["id"] in superadmin_user_ids
        assert user_b["id"] in superadmin_user_ids

        own_read = await test_client.get(f"/api/auth/users/{user_a['id']}", headers=dept_a["admin_headers"])
        assert own_read.status_code == 200, own_read.text

        cross_read = await test_client.get(f"/api/auth/users/{user_b['id']}", headers=dept_a["admin_headers"])
        assert cross_read.status_code == 404, cross_read.text

        cross_update = await test_client.put(
            f"/api/auth/users/{user_b['id']}",
            json={"username": f"ub_{uuid.uuid4().hex[:8]}"},
            headers=dept_a["admin_headers"],
        )
        assert cross_update.status_code == 404, cross_update.text

        overview = await test_client.get("/api/roles/overview", headers=admin_headers)
        assert overview.status_code == 200
        super_role = next(role for role in overview.json()["roles"] if role["code"] == "superadmin")
        role_escalation = await test_client.put(
            f"/api/auth/users/{user_a['id']}",
            json={"role_assignments": [{"role_id": super_role["id"], "scope_mode": "inherit"}]},
            headers=dept_a["admin_headers"],
        )
        assert role_escalation.status_code == 403, role_escalation.text
        read_back = await test_client.get(f"/api/auth/users/{user_a['id']}", headers=admin_headers)
        assert [role["code"] for role in read_back.json()["roles"]] == ["user"]

        cross_delete = await test_client.delete(f"/api/auth/users/{user_b['id']}", headers=dept_a["admin_headers"])
        assert cross_delete.status_code == 404, cross_delete.text

        own_delete = await test_client.delete(f"/api/auth/users/{user_a['id']}", headers=dept_a["admin_headers"])
        assert own_delete.status_code == 200, own_delete.text
        user_ids.remove(user_a["id"])
    finally:
        for user_id in user_ids:
            await delete_user_by_id(test_client, admin_headers, user_id)
        for admin_id in admin_ids:
            await delete_user_by_id(test_client, admin_headers, admin_id)
        for department_id in department_ids:
            await delete_department_by_id(test_client, admin_headers, department_id)


async def test_user_access_options_search_and_selected_backfill(test_client, admin_headers):
    """access-options 支持服务端搜索，并用 include_uids 回填已选用户（修大表上限搜不到）。"""
    token = uuid.uuid4().hex[:8]
    created = []
    try:
        for label in ("alpha", "beta"):
            response = await test_client.post(
                "/api/auth/users",
                json={"username": f"opt_{token}_{label}", "password": "routerTest123!"},
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            created.append(response.json())
        alpha, beta = created

        # 命中 token 的用户都返回
        both = await test_client.get("/api/auth/users/access-options", params={"search": token}, headers=admin_headers)
        assert both.status_code == 200, both.text
        both_uids = {user["uid"] for user in both.json()}
        assert {alpha["uid"], beta["uid"]} <= both_uids

        # 搜索收窄到单个用户
        narrowed = await test_client.get("/api/auth/users/access-options", params={"search": f"opt_{token}_alpha"}, headers=admin_headers)
        narrowed_uids = {user["uid"] for user in narrowed.json()}
        assert alpha["uid"] in narrowed_uids
        assert beta["uid"] not in narrowed_uids

        # 不匹配搜索词但被 include_uids 指定 → 仍随结果返回，避免翻页后选中项丢失
        backfill = await test_client.get(
            "/api/auth/users/access-options",
            params={"search": "opt_nonexistent_zzz", "include_uids": f" {beta['uid']} , ,opt_ghost_zzz "},
            headers=admin_headers,
        )
        assert backfill.status_code == 200, backfill.text
        backfill_uids = {user["uid"] for user in backfill.json()}
        assert beta["uid"] in backfill_uids
        assert alpha["uid"] not in backfill_uids

        # 无搜索词首屏：已选用户落在前 limit 条之外也要被补回（limit=1 模拟万级用户首页）
        first_page = await test_client.get(
            "/api/auth/users/access-options",
            params={"limit": 1, "include_uids": beta["uid"]},
            headers=admin_headers,
        )
        assert first_page.status_code == 200, first_page.text
        first_page_uids = {user["uid"] for user in first_page.json()}
        assert beta["uid"] in first_page_uids
        # 首屏基础分页仍只有 1 条 + 回填至多 1 条，不放大成全量
        assert len(first_page_uids) <= 2

        # 只解析历史授权，不填候选页；角色只过滤新候选，不隐藏已降级的授权对象。
        selected_only = await test_client.get(
            "/api/auth/users/access-options",
            params={"limit": 0, "include_uids": f"{beta['uid']},opt_ghost_zzz", "roles": "admin,superadmin"},
            headers=admin_headers,
        )
        assert selected_only.status_code == 200, selected_only.text
        assert [user["uid"] for user in selected_only.json()] == [beta["uid"]]

        # roles 白名单在服务端先筛选：无搜索词首屏也只返回管理员，非管理员绝不出现
        overview = await test_client.get("/api/roles/overview", headers=admin_headers)
        assert overview.status_code == 200
        admin_id = next(item["id"] for item in overview.json()["roles"] if item["code"] == "admin")
        admin_user = await test_client.post(
            "/api/auth/users",
            json={
                "username": f"opt_{token}_root",
                "password": "routerTest123!",
                "role_assignments": [{"role_id": admin_id, "scope_mode": "inherit"}],
            },
            headers=admin_headers,
        )
        assert admin_user.status_code == 200, admin_user.text
        created.append(admin_user.json())
        admins_only = await test_client.get("/api/auth/users/access-options", params={"roles": "admin,superadmin"}, headers=admin_headers)
        assert admins_only.status_code == 200, admins_only.text
        admin_uids = {user["uid"] for user in admins_only.json()}
        assert admin_user.json()["uid"] in admin_uids
        assert alpha["uid"] not in admin_uids and beta["uid"] not in admin_uids

        bad_roles = await test_client.get("/api/auth/users/access-options", params={"roles": "ghost"}, headers=admin_headers)
        assert bad_roles.status_code == 200, bad_roles.text
        assert bad_roles.json() == []
    finally:
        for user in created:
            await test_client.delete(f"/api/auth/users/{user['id']}", headers=admin_headers)
