"""PostgreSQL storage for tenants and API keys (``TenantRepository``, ``KeyRepository``)."""

from datetime import datetime
from typing import Any

from sqlalchemy import Row, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from llm_gateway.auth.keys import ApiKey, Role, Tenant
from llm_gateway.auth.repository import DuplicateKeyPrefixError, RevokeOutcome, require_aware
from llm_gateway.db.schema import api_keys, tenants


def _constraint(exc: IntegrityError) -> str | None:
    # asyncpg keeps the violated constraint's name on the driver error SQLAlchemy wraps.
    return getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)


class PgTenantRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, tenant: Tenant) -> None:
        duplicate = False
        try:
            async with self._engine.begin() as conn:
                await conn.execute(insert(tenants).values(id=tenant.id, name=tenant.name))
        except IntegrityError:  # the primary key is the table's only constraint
            duplicate = True
        # Raised here, not inside the except: the driver error stays out of __context__.
        if duplicate:
            raise ValueError(f"duplicate tenant id {tenant.id}")

    async def get(self, tenant_id: str) -> Tenant | None:
        query = select(tenants.c.id, tenants.c.name).where(tenants.c.id == tenant_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(query)).one_or_none()
        return None if row is None else Tenant(id=row.id, name=row.name)


def _storable(*values: str) -> bool:
    # PostgreSQL text can't hold NUL: such an id can't exist, so a lookup is a plain miss
    # instead of a driver error (whose message would carry the SQL).
    return not any("\x00" in value for value in values)


def _key(row: Row[Any]) -> ApiKey:
    return ApiKey(
        id=row.id,
        tenant_id=row.tenant_id,
        role=Role(row.role),
        prefix=row.prefix,
        secret_hash=row.secret_hash,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


class PgKeyRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, key: ApiKey) -> None:
        values = {
            "id": key.id,
            "tenant_id": key.tenant_id,
            "role": key.role.value,
            "prefix": key.prefix,
            "secret_hash": key.secret_hash,
            "created_at": key.created_at,
            "revoked_at": key.revoked_at,
        }
        violated: str | None = None
        try:
            async with self._engine.begin() as conn:
                await conn.execute(insert(api_keys).values(**values))
        except IntegrityError as exc:
            violated = _constraint(exc) or "unknown"
        if violated == "uq_api_keys_prefix":
            raise DuplicateKeyPrefixError(key.prefix)
        if violated == "pk_api_keys":
            raise ValueError(f"duplicate key id {key.id}")
        if violated is not None:
            raise ValueError(f"key {key.id} violates {violated}")

    async def get_by_prefix(self, prefix: str) -> ApiKey | None:
        if not _storable(prefix):
            return None
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(select(api_keys).where(api_keys.c.prefix == prefix))
            ).one_or_none()
        return None if row is None else _key(row)

    async def list_for_tenant(self, tenant_id: str) -> list[ApiKey]:
        if not _storable(tenant_id):
            return []
        query = (
            select(api_keys)
            .where(api_keys.c.tenant_id == tenant_id)
            .order_by(api_keys.c.created_at, api_keys.c.id)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [_key(row) for row in rows]

    async def revoke(
        self, tenant_id: str, key_id: str, now: datetime, *, keep_one_admin: bool = True
    ) -> tuple[RevokeOutcome, ApiKey | None]:
        require_aware(now)
        if not _storable(tenant_id, key_id):
            return RevokeOutcome.NOT_FOUND, None
        async with self._engine.begin() as conn:
            return await self._revoke(conn, tenant_id, key_id, now, keep_one_admin)

    async def _revoke(
        self,
        conn: AsyncConnection,
        tenant_id: str,
        key_id: str,
        now: datetime,
        keep_one_admin: bool,
    ) -> tuple[RevokeOutcome, ApiKey | None]:
        target = select(api_keys).where(api_keys.c.id == key_id, api_keys.c.tenant_id == tenant_id)
        first = (await conn.execute(target)).one_or_none()
        if first is None:
            return RevokeOutcome.NOT_FOUND, None
        guarded = keep_one_admin and first.role == Role.ADMIN.value
        if guarded:
            # One statement locks the tenant's active admin keys AND the target (even if
            # it was revoked meanwhile), all in id order. Every guarded revoke takes its
            # locks in the same order, so two of them queue instead of deadlocking; a
            # separate lock on the target, taken afterwards, would break that order.
            locking = (
                select(api_keys)
                .where(
                    api_keys.c.tenant_id == tenant_id,
                    api_keys.c.role == Role.ADMIN.value,
                    or_(api_keys.c.revoked_at.is_(None), api_keys.c.id == key_id),
                )
                .order_by(api_keys.c.id)
                .with_for_update()
            )
            rows = (await conn.execute(locking)).all()
            # Roles never change, so the target is among them (re-read under the lock).
            [row] = [r for r in rows if r.id == key_id]
            # Every other row matched `revoked_at IS NULL`: they are the other active admins.
            active_others = [r for r in rows if r.id != key_id]
        else:
            row = (await conn.execute(target.with_for_update())).one()
            active_others = []
        if row.revoked_at is not None:
            return RevokeOutcome.ALREADY_REVOKED, _key(row)
        if guarded and not active_others:
            return RevokeOutcome.LAST_ADMIN, _key(row)
        revoked = (
            await conn.execute(
                update(api_keys)
                .where(api_keys.c.id == key_id)
                .values(revoked_at=now)
                .returning(*api_keys.c)
            )
        ).one()
        return RevokeOutcome.REVOKED, _key(revoked)
