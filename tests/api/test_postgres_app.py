"""The whole app on PostgreSQL, through ``TestClient``; and what it does when storage fails.

Tests that need a database ask for ``pg_engine`` (skipped without one). The unreachable
and slow-lookup tests need no database at all."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from llm_gateway.api import chat
from llm_gateway.audit.records import AuditRecord, InMemoryAuditRepository
from llm_gateway.auth.deps import Principal
from llm_gateway.auth.keys import Role, Tenant, generate_key
from llm_gateway.auth.repository import InMemoryKeyRepository, InMemoryTenantRepository
from llm_gateway.config import Settings
from llm_gateway.main import create_app
from llm_gateway.providers.base import ChatMessage, ChatRequest
from llm_gateway.routing.rules import RoutingRule
from llm_gateway.state import AppState
from tests.conftest import MutableClock
from tests.helpers import ADMIN_TOKEN, HI, audit_rows, auth, bootstrap, create_key, find_key_id

WINDOW = {"start": "2026-11-17T00:00:00Z", "end": "2026-11-18T00:00:00Z"}
MARKER = "PASSWORD-MARKER"
UNREACHABLE = f"postgresql+asyncpg://u:{MARKER}@127.0.0.1:1/x_test"


def test_the_quickstart_flow_on_postgres(
    settings: Settings, clock: MutableClock, pg_engine: AsyncEngine
) -> None:
    with TestClient(create_app(settings, clock, engine=pg_engine)) as client:
        tenant, admin = bootstrap(client)
        dev = create_key(client, admin, "developer")
        for _ in range(3):
            assert client.post("/v1/chat", headers=auth(dev), json=HI).status_code == 200

        first = client.get("/v1/audit", headers=auth(admin), params={**WINDOW, "limit": 2})
        assert first.status_code == 200, first.text
        cursor = first.json()["next_cursor"]
        assert len(first.json()["items"]) == 2 and cursor is not None
        rest = client.get(
            "/v1/audit", headers=auth(admin), params={**WINDOW, "limit": 2, "cursor": cursor}
        )
        assert len(rest.json()["items"]) == 1 and rest.json()["next_cursor"] is None

        usage = client.get("/v1/usage", headers=auth(admin), params=WINDOW)
        assert usage.status_code == 200, usage.text
        [model] = usage.json()["by_model"]
        assert model["model"] == "fake-echo" and model["calls"] == 3

        key_id = find_key_id(client, admin, dev)
        assert client.delete(f"/v1/admin/keys/{key_id}", headers=auth(admin)).status_code == 204
        assert client.post("/v1/chat", headers=auth(dev), json=HI).status_code == 401
        assert len(audit_rows(client, tenant)) == 3


def test_data_survives_a_new_app_on_the_same_database(
    settings: Settings, clock: MutableClock, pg_engine: AsyncEngine
) -> None:
    with TestClient(create_app(settings, clock, engine=pg_engine)) as client:
        tenant, admin = bootstrap(client)
        dev = create_key(client, admin, "developer")
        assert client.post("/v1/chat", headers=auth(dev), json=HI).status_code == 200
    with TestClient(create_app(settings, clock, engine=pg_engine)) as client:
        assert client.post("/v1/chat", headers=auth(dev), json=HI).status_code == 200
        assert len(audit_rows(client, tenant)) == 2
        assert client.get("/v1/admin/keys", headers=auth(admin)).status_code == 200


def test_the_owned_engine_is_disposed_on_shutdown(
    clock: MutableClock, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[AsyncEngine] = []
    real = create_app.__globals__["make_engine"]

    def spy(url: str, **kwargs: object) -> AsyncEngine:
        engine: AsyncEngine = real(url, **kwargs)
        built.append(engine)
        return engine

    monkeypatch.setattr("llm_gateway.main.make_engine", spy)
    settings = Settings(_env_file=None, admin_token=ADMIN_TOKEN, database_url=SecretStr(pg_url))
    with TestClient(create_app(settings, clock)) as client:
        [engine] = built
        pool = engine.sync_engine.pool
        bootstrap(client)  # really used: the app's repositories run on this engine
    assert engine.sync_engine.pool is not pool  # dispose() replaces the pool


def test_an_injected_engine_is_left_to_its_owner(
    settings: Settings, clock: MutableClock, pg_engine: AsyncEngine
) -> None:
    pool = pg_engine.sync_engine.pool
    with TestClient(create_app(settings, clock, engine=pg_engine)) as client:
        bootstrap(client)
    assert pg_engine.sync_engine.pool is pool


def test_an_injected_engine_wins_over_the_url(clock: MutableClock, pg_engine: AsyncEngine) -> None:
    settings = Settings(
        _env_file=None, admin_token=ADMIN_TOKEN, database_url=SecretStr(UNREACHABLE)
    )
    with TestClient(create_app(settings, clock, engine=pg_engine)) as client:
        bootstrap(client)  # would be 503 if the unreachable URL were used


def test_unreachable_database_is_503_without_the_password(
    clock: MutableClock, fixed_now: datetime, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = Settings(
        _env_file=None, admin_token=ADMIN_TOKEN, database_url=SecretStr(UNREACHABLE)
    )
    app = create_app(settings, clock)
    bodies: list[str] = []
    with TestClient(app) as client:
        r = client.post(
            "/v1/admin/tenants", json={"name": "x"}, headers={"X-Admin-Token": ADMIN_TOKEN}
        )
        assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
        bodies.append(r.text)

        raw, key = generate_key("t1", Role.DEVELOPER, fixed_now)
        r = client.get("/v1/admin/keys", headers=auth(raw))  # well-formed: looked up
        assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
        bodies.append(r.text)

        # Keys in memory: auth passes, then routing and the audit write hit the database.
        keys = InMemoryKeyRepository()
        asyncio.run(keys.add(key))
        app.state.gateway.keys = keys
        r = client.post("/v1/chat", headers=auth(raw), json=HI)
        assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
        bodies.append(r.text)

    assert all(MARKER not in body and "Traceback" not in body for body in bodies)
    assert MARKER not in caplog.text
    # The handler logs the exception's type name only: never its text, never a traceback.
    handled = [r for r in caplog.records if r.getMessage().startswith("storage unavailable")]
    assert len(handled) == 3
    pattern = r"storage unavailable: \w+( \(SQLSTATE \w+\))?"
    assert all(re.fullmatch(pattern, r.getMessage()) for r in handled)
    # No traceback anywhere: the failed audit write of the chat leg included.
    assert all(r.exc_info is None for r in caplog.records if r.levelno >= logging.ERROR)


class SlowRouting:
    """A routing store that answers far later than the route will wait."""

    async def get(self, tenant_id: str) -> RoutingRule | None:
        await asyncio.sleep(30)
        return None

    async def set(self, tenant_id: str, rule: RoutingRule) -> None: ...

    async def delete(self, tenant_id: str) -> None: ...


def test_a_slow_routing_lookup_is_503_and_audited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat, "ROUTING_LOOKUP_TIMEOUT_S", 0.05)
    tenant, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.routing = SlowRouting()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "routing_unavailable")
    [row] = audit_rows(client, tenant)
    assert (row.status, row.error_code) == ("error", "routing_unavailable")


class BrokenRouting(SlowRouting):
    """A routing store whose database connection drops."""

    async def get(self, tenant_id: str) -> RoutingRule | None:
        raise ConnectionResetError("connection to 10.0.0.5:5432 reset")


def test_a_storage_error_in_chat_is_503_and_audited_with_its_code(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    tenant, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.routing = BrokenRouting()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
    [row] = audit_rows(client, tenant)
    assert (row.status, row.error_code) == ("error", "storage_unavailable")
    assert "10.0.0.5" not in caplog.text and "10.0.0.5" not in r.text


class DriverError(Exception):
    """Stands in for asyncpg's error: SQLAlchemy keeps it as ``orig`` and ``__cause__``,
    and its text carries the row's values (``DETAIL: Key (id)=(...)``)."""

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def driver_failure(kind: type[DBAPIError], sqlstate: str) -> DBAPIError:
    orig = DriverError(f"DETAIL: Key (id)=({MARKER}) already exists", sqlstate)
    try:
        raise kind(f"INSERT INTO t VALUES ('{MARKER}')", {"id": MARKER}, orig) from orig
    except DBAPIError as exc:
        return exc


class FailingAudit(InMemoryAuditRepository):
    async def add(self, record: AuditRecord) -> None:
        raise driver_failure(IntegrityError, "23505")


def test_a_failed_audit_write_logs_no_driver_text(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    # The driver error's text and the SQL carry row values: the log names the type and
    # SQLSTATE only, plus the reconciliation line built from our own fields.
    _, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.audit = FailingAudit()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (500, "audit_unavailable")
    assert MARKER not in caplog.text and MARKER not in r.text
    [line] = [rec for rec in caplog.records if rec.getMessage().startswith("audit write failed")]
    assert "IntegrityError (SQLSTATE 23505)" in line.getMessage()
    assert "status=ok" in line.getMessage() and line.exc_info is None


class DroppingTenants(InMemoryTenantRepository):
    async def add(self, tenant: Tenant) -> None:
        raise driver_failure(OperationalError, "57P01")  # admin_shutdown


def test_a_sqlalchemy_error_is_503_with_only_its_type_and_sqlstate_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    client.app.state.gateway.tenants = DroppingTenants()  # type: ignore[attr-defined]
    r = client.post("/v1/admin/tenants", json={"name": "x"}, headers={"X-Admin-Token": ADMIN_TOKEN})
    assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
    assert MARKER not in caplog.text and MARKER not in r.text
    [line] = [rec for rec in caplog.records if rec.getMessage().startswith("storage unavailable")]
    assert line.getMessage() == "storage unavailable: OperationalError (SQLSTATE 57P01)"
    assert line.exc_info is None


def test_a_tenant_name_with_nul_is_422_and_issues_no_key(client: TestClient) -> None:
    # PostgreSQL text can't hold NUL: the insert would fail after the admin key was
    # written, and a 503 would invite retries that can never succeed.
    r = client.post(
        "/v1/admin/tenants", json={"name": "a\x00b"}, headers={"X-Admin-Token": ADMIN_TOKEN}
    )
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request")
    assert client.app.state.gateway.keys._by_prefix == {}  # type: ignore[attr-defined]


class SwallowingRouting(SlowRouting):
    """Turns the route's deadline into an answer: a mandatory rule."""

    async def get(self, tenant_id: str) -> RoutingRule | None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            return RoutingRule(mode="mandatory", model="fake-echo")
        return None


def test_a_deadline_the_store_swallowed_is_still_routing_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat, "ROUTING_LOOKUP_TIMEOUT_S", 0.05)
    tenant, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.routing = SwallowingRouting()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "routing_unavailable")
    [row] = audit_rows(client, tenant)
    assert (row.status, row.error_code) == ("error", "routing_unavailable")


class ConvertingRouting(SlowRouting):
    """Turns the route's deadline into a connection error, as a driver might."""

    async def get(self, tenant_id: str) -> RoutingRule | None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise ConnectionResetError("cancelled mid-query") from None
        return None


def test_a_deadline_the_store_turned_into_an_error_is_routing_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat, "ROUTING_LOOKUP_TIMEOUT_S", 0.05)
    tenant, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.routing = ConvertingRouting()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "routing_unavailable")
    [row] = audit_rows(client, tenant)
    assert (row.status, row.error_code) == ("error", "routing_unavailable")


class TimingOutRouting(SlowRouting):
    """A store whose own driver timed out: a storage error, not the route's deadline."""

    async def get(self, tenant_id: str) -> RoutingRule | None:
        raise TimeoutError("connect timed out")


def test_a_timeout_raised_by_the_store_is_storage_unavailable(client: TestClient) -> None:
    tenant, admin = bootstrap(client)
    dev = create_key(client, admin, "developer")
    client.app.state.gateway.routing = TimingOutRouting()  # type: ignore[attr-defined]
    r = client.post("/v1/chat", headers=auth(dev), json=HI)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "storage_unavailable")
    [row] = audit_rows(client, tenant)
    assert (row.status, row.error_code) == ("error", "storage_unavailable")


@pytest.mark.parametrize("converts", [False, True], ids=["raises-it", "turns-it-into-an-error"])
async def test_a_cancellation_during_the_lookup_is_audited_as_cancelled(
    settings: Settings, converts: bool
) -> None:
    # Called directly: TestClient can't cancel a request mid-flight. The outer cancellation
    # (client gone, shutdown) must win even when the store turned it into an ordinary error.
    from llm_gateway.api.chat import chat as chat_route

    started = anyio.Event()

    class HangingRouting(SlowRouting):
        async def get(self, tenant_id: str) -> RoutingRule | None:
            started.set()
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                if converts:
                    raise ConnectionResetError("cancelled mid-query") from None
                raise
            return None

    now = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
    state = AppState(settings=settings, clock=lambda: now)
    state.routing = HangingRouting()
    caller = Principal(tenant_id="t1", key_id="k1", key_prefix="p1", role=Role.DEVELOPER)
    body = ChatRequest(messages=[ChatMessage(role="user", content="hi")])
    returned: list[str] = []

    async def run() -> None:
        await chat_route(body, state, caller)
        returned.append("the route swallowed the cancellation")

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        await started.wait()
        tg.cancel_scope.cancel()

    window_end = now + timedelta(minutes=1)
    rows = await state.audit.list_page("t1", now, window_end, limit=10, after=None)
    assert [(r.status, r.error_code) for r in rows] == [("error", "cancelled")]
    assert returned == []
