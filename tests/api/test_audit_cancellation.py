"""An audit row survives a native ``task.cancel()`` (uvicorn's graceful-shutdown timeout).

anyio's shielded scope only stops anyio's own cancellation; a native cancel lands at
whatever ``await`` the task is blocked on. These tests call the route directly, because
TestClient can't cancel a request mid-flight, and block the audit write on an event."""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta

import pytest

from llm_gateway.api import chat
from llm_gateway.api.chat import chat as chat_route
from llm_gateway.api.errors import ApiError
from llm_gateway.audit.records import AuditRecord, InMemoryAuditRepository
from llm_gateway.auth.deps import Principal
from llm_gateway.auth.keys import Role
from llm_gateway.config import Settings
from llm_gateway.main import create_app
from llm_gateway.providers.base import ChatMessage, ChatRequest
from llm_gateway.state import AppState

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
CALLER = Principal(tenant_id="t1", key_id="k1", key_prefix="p1", role=Role.DEVELOPER)
BODY = ChatRequest(messages=[ChatMessage(role="user", content="hi")])


class BlockedAudit(InMemoryAuditRepository):
    """``add`` waits until released, then stores the row."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def add(self, record: AuditRecord) -> None:
        self.entered.set()
        await self.release.wait()
        await super().add(record)


async def wait_entered(audit: BlockedAudit) -> None:
    # Bounded: if the code under test never reaches the store, fail instead of hanging.
    async with asyncio.timeout(5):
        await audit.entered.wait()


async def rows(state: AppState) -> list[AuditRecord]:
    return await state.audit.list_page("t1", NOW, NOW + timedelta(minutes=1), limit=10, after=None)


async def settle() -> None:
    for _ in range(20):  # let detached tasks and their callbacks run
        await asyncio.sleep(0)


def blocked_state(settings: Settings) -> tuple[AppState, BlockedAudit]:
    state = AppState(settings=settings, clock=lambda: NOW)
    audit = BlockedAudit()
    state.audit = audit
    return state, audit


async def test_a_native_cancel_during_the_write_still_stores_the_row(settings: Settings) -> None:
    state, audit = blocked_state(settings)
    request = asyncio.create_task(chat_route(BODY, state, CALLER))
    await wait_entered(audit)
    request.cancel()  # native, as uvicorn does: not an anyio cancel scope
    with pytest.raises(asyncio.CancelledError):
        await request
    audit.release.set()
    await settle()
    assert [(r.status, r.error_code) for r in await rows(state)] == [("ok", None)]


async def test_a_timed_out_write_never_lands_later(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.05)
    state, audit = blocked_state(settings)
    async with asyncio.timeout(5):  # without the write's deadline this would wait forever
        with pytest.raises(ApiError) as excinfo:
            await chat_route(BODY, state, CALLER)
    assert excinfo.value.code == "audit_unavailable"  # the caller is told: not recorded
    audit.release.set()
    await settle()
    assert await rows(state) == []  # ...so the row must not appear afterwards
    assert any(r.getMessage().startswith("audit write timed out") for r in caplog.records)


async def test_a_finished_write_leaves_no_pending_task(settings: Settings) -> None:
    state = AppState(settings=settings, clock=lambda: NOW)
    await chat_route(BODY, state, CALLER)
    await settle()
    assert state.pending_writes == set()
    assert len(await rows(state)) == 1


async def test_a_failed_detached_write_is_logged_with_its_reconciliation_line(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    class FailingAfterRelease(BlockedAudit):
        async def add(self, record: AuditRecord) -> None:
            self.entered.set()
            await self.release.wait()
            raise ConnectionResetError("10.0.0.5:5432 reset")

    state = AppState(settings=settings, clock=lambda: NOW)
    audit = FailingAfterRelease()
    state.audit = audit
    request = asyncio.create_task(chat_route(BODY, state, CALLER))
    await wait_entered(audit)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    audit.release.set()
    await settle()
    [line] = [r for r in caplog.records if r.getMessage().startswith("audit write failed")]
    assert "ConnectionResetError" in line.getMessage() and "status=ok" in line.getMessage()
    assert "10.0.0.5" not in caplog.text and line.exc_info is None
    assert state.pending_writes == set()


async def test_shutdown_waits_for_a_pending_write(settings: Settings) -> None:
    app = create_app(settings, clock=lambda: NOW)
    state: AppState = app.state.gateway
    audit = BlockedAudit()
    state.audit = audit
    async with asyncio.timeout(5):
        async with app.router.lifespan_context(app):
            request = asyncio.create_task(chat_route(BODY, state, CALLER))
            await wait_entered(audit)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            asyncio.get_running_loop().call_later(0.05, audit.release.set)
        # The lifespan returned only after the write finished.
        assert [r.status for r in await rows(state)] == ["ok"]
        assert state.pending_writes == set()


async def test_a_detached_write_still_ends_at_its_own_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # After a native cancel nobody waits for the write any more: its deadline must live
    # in the write itself, or a hung store holds the task (and a connection) until
    # shutdown, and a row could land long after the README's export bound.
    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.05)
    state, audit = blocked_state(settings)  # never released
    request = asyncio.create_task(chat_route(BODY, state, CALLER))
    await wait_entered(audit)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    async with asyncio.timeout(5):
        while state.pending_writes:
            await asyncio.sleep(0.01)
    [line] = [r for r in caplog.records if r.getMessage().startswith("audit write timed out")]
    assert "tenant=t1" in line.getMessage() and "status=ok" in line.getMessage()
    audit.release.set()
    await settle()
    assert await rows(state) == []  # cancelled at its deadline: it never lands later


async def test_shutdown_lets_a_stuck_write_end_at_its_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.1)
    app = create_app(settings, clock=lambda: NOW)
    state: AppState = app.state.gateway
    audit = BlockedAudit()  # never released
    state.audit = audit
    async with asyncio.timeout(5):  # the drain is bounded: this must not hang
        async with app.router.lifespan_context(app):
            request = asyncio.create_task(chat_route(BODY, state, CALLER))
            await wait_entered(audit)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    messages = [r.getMessage() for r in caplog.records]
    [line] = [m for m in messages if m.startswith("audit write timed out")]
    assert "tenant=t1" in line and "status=ok" in line
    assert not any("unfinished at shutdown" in m for m in messages)  # ended by itself
    assert state.pending_writes == set()


async def test_shutdown_gives_a_timed_out_write_time_to_unwind(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A driver needs a moment to clean up after its deadline's cancel. The drain waits a
    # write's deadline plus DRAIN_UNWIND_S, so a write that times out right at shutdown
    # still ends by itself (logged as timed out) instead of being abandoned.
    class SlowUnwind(BlockedAudit):
        async def add(self, record: AuditRecord) -> None:
            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.3)  # cleanup, well inside DRAIN_UNWIND_S
                raise

    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.1)
    app = create_app(settings, clock=lambda: NOW)
    state: AppState = app.state.gateway
    audit = SlowUnwind()  # never released
    state.audit = audit
    async with asyncio.timeout(5):
        async with app.router.lifespan_context(app):
            request = asyncio.create_task(chat_route(BODY, state, CALLER))
            await wait_entered(audit)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit write")]
    assert len(logged) == 1 and logged[0].startswith("audit write timed out")  # not abandoned
    assert state.pending_writes == set()


async def test_the_drain_waits_for_writes_that_start_while_it_waits(settings: Settings) -> None:
    # Requests still unwinding at shutdown reach their audit write after the drain began.
    state = AppState(settings=settings, clock=lambda: NOW)
    gates = [asyncio.Event(), asyncio.Event()]
    entered: list[int] = []

    class Gated(InMemoryAuditRepository):
        async def add(self, record: AuditRecord) -> None:
            n = len(entered)
            entered.append(n)
            await gates[n].wait()
            await super().add(record)

    state.audit = Gated()
    first = asyncio.create_task(chat_route(BODY, state, CALLER))
    await settle()
    first.cancel()
    drain = asyncio.create_task(chat.drain_audit_writes(state))
    await settle()
    second = asyncio.create_task(chat_route(BODY, state, CALLER))  # starts during the drain
    await settle()
    second.cancel()
    gates[0].set()
    await settle()
    assert not drain.done()  # the second write is still running: keep waiting
    gates[1].set()
    async with asyncio.timeout(5):
        await drain
    assert len(await rows(state)) == 2
    for request in (first, second):
        with pytest.raises(asyncio.CancelledError):
            await request


async def test_a_write_cancelled_by_someone_else_is_logged(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    # E.g. the event loop's teardown cancelling what is left after the lifespan.
    state, audit = blocked_state(settings)
    request = asyncio.create_task(chat_route(BODY, state, CALLER))
    await wait_entered(audit)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    [write] = state.pending_writes
    write.cancel()
    await settle()
    [line] = [r for r in caplog.records if r.getMessage().startswith("audit write cancelled")]
    assert "may or may not be stored" in line.getMessage() and "tenant=t1" in line.getMessage()


async def test_an_anyio_cancel_stores_the_row_before_the_request_ends(
    settings: Settings,
) -> None:
    # anyio's cancellation (a cancelled task group) is held off: when the request is
    # over, its row is already stored, not merely still on its way.
    import anyio

    state, audit = blocked_state(settings)
    asyncio.get_running_loop().call_later(0.05, audit.release.set)
    async with anyio.create_task_group() as tg:
        tg.start_soon(chat_route, BODY, state, CALLER)
        await wait_entered(audit)
        tg.cancel_scope.cancel()
    assert [r.status for r in await rows(state)] == ["ok"]


async def test_shutdown_is_bounded_even_if_a_write_ignores_its_cancel(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Stubborn(BlockedAudit):
        async def add(self, record: AuditRecord) -> None:
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue  # ignores every cancel until released

    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(chat, "DRAIN_UNWIND_S", 0.1)
    app = create_app(settings, clock=lambda: NOW)
    state: AppState = app.state.gateway
    audit = Stubborn()
    state.audit = audit
    try:
        async with asyncio.timeout(5):  # both waits of the drain are bounded
            async with app.router.lifespan_context(app):
                request = asyncio.create_task(chat_route(BODY, state, CALLER))
                await wait_entered(audit)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
        # Logged once, and worded so nobody re-adds a row that may have been stored.
        lines = [
            r.getMessage() for r in caplog.records if "unfinished at shutdown" in r.getMessage()
        ]
        assert len(lines) == 1
        assert "may or may not be stored, check its id" in lines[0] and "tenant=t1" in lines[0]
    finally:
        audit.release.set()  # let the stubborn task end so the test leaves nothing behind
        await settle()
    assert not any(
        r.getMessage().startswith("audit write")
        for r in caplog.records
        if "unfinished at shutdown" not in r.getMessage()
    )


async def test_shutdown_cancels_a_write_that_outlived_its_deadline_and_logs_it_once(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A store that swallows its own deadline's cancel but honours the next one: only the
    # drain's cancel ends it, before storage closes, and it is logged once, by the drain.
    class SwallowsOnce(BlockedAudit):
        async def add(self, record: AuditRecord) -> None:
            self.entered.set()
            with contextlib.suppress(asyncio.CancelledError):  # its own deadline: ignored
                await self.release.wait()
            await self.release.wait()  # the drain's cancel ends this one

    monkeypatch.setattr(chat, "AUDIT_WRITE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(chat, "DRAIN_UNWIND_S", 0.05)
    app = create_app(settings, clock=lambda: NOW)
    state: AppState = app.state.gateway
    audit = SwallowsOnce()  # never released
    state.audit = audit
    async with asyncio.timeout(5):
        async with app.router.lifespan_context(app):
            request = asyncio.create_task(chat_route(BODY, state, CALLER))
            await wait_entered(audit)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    assert state.pending_writes == set()  # ended by the drain, not left running
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit write")]
    assert len(logged) == 1 and "unfinished at shutdown" in logged[0]
    assert await rows(state) == []
