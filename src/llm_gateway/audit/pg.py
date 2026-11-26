"""PostgreSQL storage for audit records (``AuditRepository``)."""

from datetime import datetime
from typing import Any, cast

from sqlalchemy import Row, func, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine

from llm_gateway.audit.records import AuditPosition, AuditRecord, AuditStatus, ModelTotals
from llm_gateway.db.schema import audit_records as audit


def _record(row: Row[Any]) -> AuditRecord:
    return AuditRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        key_id=row.key_id,
        key_prefix=row.key_prefix,
        provider=row.provider,
        model=row.model,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cost_usd=row.cost_usd,
        status=cast(AuditStatus, row.status),
        error_code=row.error_code,
        latency_ms=row.latency_ms,
        created_at=row.created_at,
    )


class PgAuditRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, record: AuditRecord) -> None:
        values = {column.name: getattr(record, column.name) for column in audit.columns}
        async with self._engine.begin() as conn:
            await conn.execute(insert(audit).values(**values))

    def _window(self, tenant_id: str, start: datetime, end: datetime) -> list[Any]:
        return [
            audit.c.tenant_id == tenant_id,
            audit.c.created_at >= start,
            audit.c.created_at < end,
        ]

    async def list_page(
        self,
        tenant_id: str,
        start: datetime,
        end: datetime,
        *,
        limit: int,
        after: AuditPosition | None,
    ) -> list[AuditRecord]:
        conditions = self._window(tenant_id, start, end)
        if after is not None:
            # A row comparison, so the (tenant_id, created_at, id) index serves the seek.
            conditions.append(
                tuple_(audit.c.created_at, audit.c.id) > tuple_(after.created_at, after.record_id)
            )
        query = (
            select(audit).where(*conditions).order_by(audit.c.created_at, audit.c.id).limit(limit)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [_record(row) for row in rows]

    async def usage_by_model(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> list[ModelTotals]:
        query = (
            select(
                audit.c.model,
                func.count().label("calls"),
                func.sum(audit.c.input_tokens).label("input_tokens"),
                func.sum(audit.c.output_tokens).label("output_tokens"),
                func.sum(audit.c.cost_usd).label("cost_usd"),
            )
            .where(*self._window(tenant_id, start, end), audit.c.status == "ok")
            .group_by(audit.c.model)
            .order_by(audit.c.model)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        # SUM over BIGINT is NUMERIC in PostgreSQL (a Decimal here): tokens go back to int.
        # SUM over NUMERIC is already an exact Decimal, never a float.
        return [
            ModelTotals(
                model=row.model,
                calls=row.calls,
                input_tokens=int(row.input_tokens),
                output_tokens=int(row.output_tokens),
                cost_usd=row.cost_usd,
            )
            for row in rows
        ]
