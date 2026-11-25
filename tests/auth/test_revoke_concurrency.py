"""Two revokes racing for a tenant's last two admin keys: exactly one may win.

On PostgreSQL the check ("is there another active admin?") and the write run in one
transaction that locks the admin keys; without the lock both revokes see the other key
still active and the tenant is left with no admin. Memory runs the same test as a
baseline (it is atomic because nothing awaits between check and write)."""

import asyncio
from datetime import datetime, timedelta
from typing import Any, cast

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from llm_gateway.auth.keys import ApiKey, Role, generate_key
from llm_gateway.auth.pg import PgKeyRepository
from llm_gateway.auth.repository import RevokeOutcome
from tests.contracts import Repos

ROUNDS = 20


async def test_concurrent_revokes_of_the_last_two_admins_leave_one(
    repos: Repos, fixed_now: datetime
) -> None:
    for round_ in range(ROUNDS):
        tenant = f"t{round_}"
        keys = [generate_key(tenant, Role.ADMIN, fixed_now)[1] for _ in range(2)]
        for key in keys:
            await repos.keys.add(key)
        results = await asyncio.gather(
            *(repos.keys.revoke(tenant, key.id, fixed_now) for key in keys)
        )
        outcomes = sorted(outcome.value for outcome, _ in results)
        assert outcomes == [RevokeOutcome.LAST_ADMIN.value, RevokeOutcome.REVOKED.value], round_
        active = [k for k in await repos.keys.list_for_tenant(tenant) if k.is_active]
        assert len(active) == 1, round_
        # The key each call returned is the key as stored afterwards.
        for outcome, returned in results:
            assert returned is not None
            assert returned.is_active == (outcome is RevokeOutcome.LAST_ADMIN)


async def test_concurrent_revokes_of_one_key_revoke_it_once(
    repos: Repos, fixed_now: datetime
) -> None:
    for round_ in range(ROUNDS):
        tenant = f"t{round_}"
        _, spare = generate_key(tenant, Role.ADMIN, fixed_now)
        _, target = generate_key(tenant, Role.ADMIN, fixed_now)
        for key in (spare, target):
            await repos.keys.add(key)
        results = await asyncio.gather(
            *(repos.keys.revoke(tenant, target.id, fixed_now) for _ in range(3))
        )
        outcomes = sorted(outcome.value for outcome, _ in results)
        assert outcomes == [
            RevokeOutcome.ALREADY_REVOKED.value,
            RevokeOutcome.ALREADY_REVOKED.value,
            RevokeOutcome.REVOKED.value,
        ], round_
        stored = await repos.keys.get_by_prefix(spare.prefix)
        assert stored is not None and stored.is_active, round_


@pytest.mark.parametrize(
    ("role", "keep_one_admin"), [(Role.VIEWER, True), (Role.DEVELOPER, True), (Role.ADMIN, False)]
)
async def test_concurrent_unguarded_revokes_of_one_key_revoke_it_once(
    repos: Repos, fixed_now: datetime, role: Role, keep_one_admin: bool
) -> None:
    # The path without the admin rule still locks the key: otherwise every caller would
    # see it active, all would report REVOKED and the last one would move revoked_at.
    for round_ in range(ROUNDS):
        tenant = f"t{round_}"
        _, target = generate_key(tenant, role, fixed_now)
        await repos.keys.add(target)
        times = [fixed_now + timedelta(seconds=n) for n in range(3)]
        results = await asyncio.gather(
            *(repos.keys.revoke(tenant, target.id, t, keep_one_admin=keep_one_admin) for t in times)
        )
        outcomes = sorted(outcome.value for outcome, _ in results)
        assert outcomes == [
            RevokeOutcome.ALREADY_REVOKED.value,
            RevokeOutcome.ALREADY_REVOKED.value,
            RevokeOutcome.REVOKED.value,
        ], round_
        [winner] = [key for outcome, key in results if outcome is RevokeOutcome.REVOKED]
        stored = await repos.keys.get_by_prefix(target.prefix)
        assert winner is not None and stored is not None
        assert stored.revoked_at == winner.revoked_at, round_
        assert all(key == stored for _, key in results), round_


class _PauseAfterFirstRead:
    """Wraps a connection: lets the first statement through, then waits for a gate."""

    def __init__(self, conn: AsyncConnection, paused: asyncio.Event, gate: asyncio.Event):
        self._conn, self._paused, self._gate, self._calls = conn, paused, gate, 0
        self.pid = 0

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._calls += 1
        if self._calls == 1:
            self.pid = (await self._conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        if self._calls == 2:
            self._paused.set()
            await self._gate.wait()
        return await self._conn.execute(statement, *args, **kwargs)


class _ObservedRepo(PgKeyRepository):
    """``PgKeyRepository`` whose revoke reports its session id and can pause after its
    first read (when ``gate`` is cleared)."""

    def __init__(self, engine: AsyncEngine, *, pause: bool) -> None:
        super().__init__(engine)
        self.started, self.paused, self.gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
        if not pause:
            self.gate.set()
        self.conn: _PauseAfterFirstRead | None = None

    async def revoke(
        self, tenant_id: str, key_id: str, now: datetime, *, keep_one_admin: bool = True
    ) -> tuple[RevokeOutcome, ApiKey | None]:
        async with self._engine.begin() as conn:
            self.conn = _PauseAfterFirstRead(conn, self.paused, self.gate)
            await self.conn.execute(text("SELECT 1"))  # takes the session id
            self.started.set()
            wrapped = cast(AsyncConnection, self.conn)
            return await self._revoke(wrapped, tenant_id, key_id, now, keep_one_admin)

    @property
    def pid(self) -> int:
        assert self.conn is not None
        return self.conn.pid


async def _until_waiting(conn: asyncpg.Connection, pid: int) -> None:
    """Return once session ``pid`` is blocked on a lock."""
    for _ in range(1000):
        waiting = await conn.fetchval(
            "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = $1", pid
        )
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"session {pid} never waited on a lock")


# Which session PostgreSQL wakes first varies, so the scenario runs a few times; the old
# lock order deadlocked in about two runs out of three.
@pytest.mark.parametrize("attempt", range(5))
async def test_a_target_revoked_mid_call_does_not_deadlock(
    pg_engine: AsyncEngine, pg_url: str, fixed_now: datetime, attempt: int
) -> None:
    """Found in review. Admins X < Y < Z. revoke(X) reads X as active, then X is revoked
    by someone else while another session queues on X's row. If revoke(X) then locked the
    other admins and only afterwards X itself, it would hold Y while revoke(Y) holds X:
    a deadlock. Every lock must be taken in id order, the target's included."""
    repo = PgKeyRepository(pg_engine)
    revoke_y_repo = _ObservedRepo(pg_engine, pause=False)
    revoke_x_repo = _ObservedRepo(pg_engine, pause=True)
    x, y, z = sorted(
        (generate_key("t1", Role.ADMIN, fixed_now)[1] for _ in range(3)), key=lambda k: k.id
    )
    for key in (x, y, z):
        await repo.add(key)
    dsn = pg_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    revoker, queued, watcher = [await asyncpg.connect(dsn) for _ in range(3)]
    try:
        revoker_tx, queued_tx = revoker.transaction(), queued.transaction()
        await revoker_tx.start()
        await revoker.execute("UPDATE api_keys SET revoked_at = now() WHERE id = $1", x.id)
        await queued_tx.start()
        queued_pid = await queued.fetchval("SELECT pg_backend_pid()")
        queued_lock = asyncio.create_task(
            queued.execute("SELECT 1 FROM api_keys WHERE id = $1 FOR UPDATE", x.id)
        )
        await _until_waiting(watcher, queued_pid)
        revoke_y = asyncio.create_task(revoke_y_repo.revoke("t1", y.id, fixed_now))
        await revoke_y_repo.started.wait()
        await _until_waiting(watcher, revoke_y_repo.pid)
        revoke_x = asyncio.create_task(revoke_x_repo.revoke("t1", x.id, fixed_now))
        await revoke_x_repo.paused.wait()  # revoke(X) has read X as still active
        await revoker_tx.commit()  # X is revoked; `queued` (or revoke(Y)) gets X's lock
        await queued_lock
        revoke_x_repo.gate.set()
        # revoke(X) now waits for X behind `queued`. revoke(Y) may be waiting too, or may
        # have finished already: that depends on which session PostgreSQL woke first.
        await _until_waiting(watcher, revoke_x_repo.pid)
        await queued_tx.commit()
        outcome_x, _ = await revoke_x
        outcome_y, _ = await revoke_y
    finally:
        for conn in (revoker, queued, watcher):
            await conn.close(timeout=5)

    assert outcome_x is RevokeOutcome.ALREADY_REVOKED
    assert outcome_y is RevokeOutcome.REVOKED
    assert [k.id for k in await repo.list_for_tenant("t1") if k.is_active] == [z.id]
