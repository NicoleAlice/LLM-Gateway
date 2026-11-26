"""PostgreSQL only: the audit order must come from the query, not from the plan.

With the ``(tenant_id, created_at, id)`` index, PostgreSQL returns rows in index order
even if a query forgot part of its ``ORDER BY``, and a small ``GROUP BY`` may come back
sorted by chance. These tests turn the index and sorted aggregation off, so only an
explicit ``ORDER BY`` can produce the expected order."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from llm_gateway.audit.pg import PgAuditRepository
from llm_gateway.audit.records import position_of
from tests.audit.test_records import HOUR, T0, billed

NO_INDEX = ("enable_indexscan", "enable_bitmapscan", "enable_indexonlyscan")


def _planner_off(engine: AsyncEngine, *settings: str) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _set(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        for name in settings:
            cursor.execute(f"SET {name} = off")
        cursor.close()


@pytest.fixture
async def no_index_engine(pg_engine: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    _planner_off(pg_engine, *NO_INDEX)
    yield pg_engine


@pytest.fixture
async def hash_engine(pg_engine: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    _planner_off(pg_engine, *NO_INDEX, "enable_sort")
    yield pg_engine


async def test_ties_are_ordered_by_id_without_the_index(no_index_engine: AsyncEngine) -> None:
    repo = PgAuditRepository(no_index_engine)
    ids = [f"r{i * 17 % 40:02}" for i in range(40)]  # out of id order, same instant
    for record_id in ids:
        await repo.add(billed(record_id, "m", "0.000001"))
    seen: list[str] = []
    after = None
    for _ in range(7):  # 40 rows in pages of 7: six pages, then an empty one
        page = await repo.list_page("t1", T0, T0 + HOUR, limit=7, after=after)
        if not page:
            break
        seen += [r.id for r in page]
        after = position_of(page[-1])
    assert seen == sorted(ids)


async def test_usage_is_ordered_by_model_under_hash_aggregation(
    hash_engine: AsyncEngine,
) -> None:
    repo = PgAuditRepository(hash_engine)
    models = [f"model-{i * 17 % 40:02}" for i in range(40)]  # stored out of order
    for i, model in enumerate(models):
        await repo.add(billed(str(i), model, "0.000001"))
    totals = await repo.usage_by_model("t1", T0, T0 + HOUR)
    assert [t.model for t in totals] == sorted(models)
