from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import yuxi.api.routers.system as system_router
from yuxi.api.dependencies.auth import get_authorization_context, get_db
from yuxi.api.routers.system import system

pytestmark = pytest.mark.unit


def test_discovery_endpoint_is_public(monkeypatch):
    monkeypatch.setattr("yuxi.api.routers.system.get_version", lambda: "0.7.1.dev0")

    app = FastAPI()
    app.include_router(system, prefix="/api")
    response = TestClient(app).get("/api/system/discovery")

    assert response.status_code == 200
    payload = response.json()
    assert payload["name"] == "Yuxi"
    assert payload["version"] == "0.7.1.dev0"
    assert payload["api_prefix"] == "/api"
    assert payload["capabilities"]["features"]["knowledge"] is True
    assert payload["capabilities"]["cli"]["browser_login"] is True
    assert payload["capabilities"]["cli"]["api_key_auth"] is True
    assert payload["capabilities"]["cli"]["agent_list"] is True
    assert payload["capabilities"]["cli"]["agent_show"] is True
    assert "kb_upload" not in payload["capabilities"]["cli"]
    assert payload["endpoints"]["cli_auth_sessions"] == "/api/auth/cli/sessions"
    assert payload["endpoints"]["readiness"] == "/api/system/ready"


def test_readiness_endpoint_returns_structured_503(monkeypatch):
    async def fake_readiness(*, startup_complete: bool, startup_components):
        assert startup_complete is False
        assert startup_components is None
        return {
            "status": "not_ready",
            "checks": {
                "startup": {"status": "error", "code": "not_complete"},
                "postgres": {"status": "ok"},
                "redis": {"status": "ok"},
            },
        }

    monkeypatch.setattr(system_router, "get_readiness", fake_readiness)
    monkeypatch.setattr(system_router, "get_version", lambda: "0.7.2.dev0")
    app = FastAPI()
    app.include_router(system, prefix="/api")

    response = TestClient(app).get("/api/system/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["version"] == "0.7.2.dev0"


def test_serialize_system_config_includes_field_metadata():
    result = system_router._serialize_system_config({"default_model": "test-provider:latest"})

    assert result["default_model"] == "test-provider:latest"
    assert result["_config_items"]["default_model"]["type"] == "model"


@pytest.mark.asyncio
async def test_brand_info_uses_packaged_template_outside_project_directory(monkeypatch, tmp_path):
    """品牌模板从包内读取，不依赖 API 进程的工作目录。"""
    monkeypatch.delenv("YUXI_BRAND_FILE_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(system_router, "get_version", lambda: "0.7.3")

    config = await system_router.load_info_config()

    assert set(config) == {"branding", "footer", "organization"}
    assert config["branding"] == {
        "name": "语析",
        "logo": "/favicon.svg",
        "title": "让知识，成为行动。",
        "login_bg": "",
    }
    assert config["footer"]["copyright"].endswith("v0.7.3")


@pytest.mark.asyncio
async def test_web_provider_guard_normalizes_before_lookup(monkeypatch):
    """带空白的默认供应商不能绕过凭据检查。"""
    from yuxi.modules.extensions.options import WEB_PROVIDER_OPTIONS

    class FakeOption:
        def __init__(self, key: str):
            self.key = key

        async def get(self, db=None):
            return {"api_key": self.key}

    monkeypatch.setitem(WEB_PROVIDER_OPTIONS, "tavily", FakeOption(""))
    with pytest.raises(ValueError, match="API Key"):
        await system_router._ensure_web_provider_configured(None, {"web_search_provider": " tavily "})

    monkeypatch.setitem(WEB_PROVIDER_OPTIONS, "tavily", FakeOption("configured"))
    assert await system_router._ensure_web_provider_configured(None, {"web_search_provider": " tavily "}) is None


def test_generic_option_endpoint_rejects_system_options():
    """system_options 只能经专用系统配置入口写入。"""
    app = FastAPI()
    app.include_router(system, prefix="/api")

    async def fake_db():
        return None

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_authorization_context] = lambda: SimpleNamespace(
        user=SimpleNamespace(username="admin"), has_permission=lambda key: key == "system_config:manage"
    )
    response = TestClient(app).put(
        "/api/system/config/options/system_options",
        json={"value": {"web_search_provider": "tavily"}},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("permission,api_key,expected", [(True, False, 200), (False, False, 403), (True, True, 403)])
async def test_feedback_routes_use_dashboard_permission_and_product_identity(permission, api_key, expected):
    """真实路由、服务及仓储按自定义角色授权，Trace 与集中反馈共用边界。"""
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from test.support.sqlite import create_utc_sqlite_engine
    from yuxi.api.dependencies.auth import get_required_user
    from yuxi.api.errors import domain_error_handler
    from yuxi.api.routers.agents.tracing import trace_router
    from yuxi.infrastructure.postgres.models import load_models
    from yuxi.shared.errors import DomainError

    role = SimpleNamespace(
        code="feedback-reader",
        is_active=True,
        default_scope_type="all",
        default_departments=[],
        permissions=[SimpleNamespace(permission_key="dashboard:view")] if permission else [],
    )
    app = FastAPI()
    app.include_router(system)
    app.include_router(trace_router)
    app.add_exception_handler(DomainError, domain_error_handler)

    async def actor(request: Request):
        """只替换凭据解析，保留正式授权依赖。"""
        if api_key:
            request.state.api_key = SimpleNamespace(id=7)
        return SimpleNamespace(
            id=1, uid="reviewer", department_id=None, role_assignments=[SimpleNamespace(role=role, scope_mode="inherit")]
        )

    engine = create_utc_sqlite_engine()
    sessions = async_sessionmaker(engine)

    async def db():
        """使用真实 SQL 执行反馈读取。"""
        async with sessions() as session:
            yield session

    app.dependency_overrides.update({get_db: db, get_required_user: actor})
    try:
        business, _ = load_models()
        async with engine.begin() as conn:
            await conn.run_sync(business.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for suffix, payload in (("", {"items": [], "has_more": False, "last_id": None}), ("/agents", {"agents": []})):
                response = await client.get("/system/agent-feedback" + suffix)
                assert response.status_code == expected
                if expected == 200:
                    assert response.json() == payload
            trace = await client.get("/system/agent-feedback/missing/langfuse")
            assert trace.status_code == (404 if expected == 200 else 403)
            assert (await client.get("/agent/threads/missing/turns/missing/langfuse")).status_code == 403
    finally:
        await engine.dispose()
