from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from llm_gateway.audit.records import (
    AuditPosition,
    AuditRecord,
    ModelTotals,
    position_of,
)
from tests.contracts import Repos

T0 = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def rec(record_id: str, tenant: str, at: datetime) -> AuditRecord:
    return AuditRecord(
        id=record_id,
        tenant_id=tenant,
        key_id="k",
        key_prefix="p",
        provider="fake",
        model="fake-echo",
        input_tokens=1,
        output_tokens=2,
        cost_usd=Decimal("0.000005"),
        status="ok",
        error_code=None,
        latency_ms=0,
        created_at=at,
    )


async def test_window_is_half_open_and_per_tenant(repos: Repos) -> None:
    repo = repos.audit
    for record in (
        rec("before", "t1", T0 - timedelta(microseconds=1)),
        rec("start", "t1", T0),
        rec("inside", "t1", T0 + timedelta(minutes=30)),
        rec("end", "t1", T0 + timedelta(hours=1)),
        rec("other-tenant", "t2", T0 + timedelta(minutes=5)),
    ):
        await repo.add(record)
    rows = await repo.list_page("t1", T0, T0 + timedelta(hours=1), limit=100, after=None)
    assert [r.id for r in rows] == ["start", "inside"]


def billed(
    record_id: str,
    model: str,
    cost: str,
    *,
    tenant: str = "t1",
    at: datetime = T0,
    status: str = "ok",
    tokens: tuple[int, int] = (1, 2),
) -> AuditRecord:
    return replace(
        rec(record_id, tenant, at),
        model=model,
        cost_usd=Decimal(cost),
        status=status,  # type: ignore[arg-type]
        error_code=None if status == "ok" else "provider_error",
        input_tokens=tokens[0],
        output_tokens=tokens[1],
    )


async def test_usage_by_model_counts_only_ok_and_sums_exactly(repos: Repos) -> None:
    repo = repos.audit
    for record in (
        billed("1", "a", "0.000001"),
        billed("2", "a", "0.000001"),
        billed("3", "a", "0.000001"),
        billed("4", "a", "0.000000", status="error", tokens=(0, 0)),
        billed("5", "b", "0.000001"),
    ):
        await repo.add(record)
    assert await repo.usage_by_model("t1", T0, T0 + HOUR) == [
        ModelTotals("a", 3, 3, 6, Decimal("0.000003")),
        ModelTotals("b", 1, 1, 2, Decimal("0.000001")),
    ]


async def test_usage_by_model_is_per_tenant_and_windowed(repos: Repos) -> None:
    repo = repos.audit
    for record in (
        billed("in", "a", "0.000002"),
        billed("other-tenant", "a", "9.000000", tenant="t2"),
        billed("too-early", "a", "9.000000", at=T0 - timedelta(microseconds=1)),
        billed("at-end", "a", "9.000000", at=T0 + HOUR),
    ):
        await repo.add(record)
    assert await repo.usage_by_model("t1", T0, T0 + HOUR) == [
        ModelTotals("a", 1, 1, 2, Decimal("0.000002"))
    ]
    assert await repo.usage_by_model("t3", T0, T0 + HOUR) == []


async def test_usage_by_model_sorts_models_and_never_goes_through_float(repos: Repos) -> None:
    repo = repos.audit
    for record_id, model in (("1", "zeta"), ("2", "alpha"), ("3", "mid")):
        await repo.add(billed(record_id, model, "0.000001"))
    totals = await repo.usage_by_model("t1", T0, T0 + HOUR)
    assert [t.model for t in totals] == ["alpha", "mid", "zeta"]
    # 0.1 + 0.2 in float is 0.30000000000000004: Decimal sums must stay exact.
    await repo.add(billed("4", "m", "0.100000", tenant="t2"))
    await repo.add(billed("5", "m", "0.200000", tenant="t2"))
    [m] = await repo.usage_by_model("t2", T0, T0 + HOUR)
    assert m.cost_usd == Decimal("0.300000")


async def test_pages_split_ties_without_skipping_or_repeating(repos: Repos) -> None:
    repo = repos.audit
    for i in range(5):  # five rows with the SAME created_at
        await repo.add(rec(f"r{i}", "t1", T0))
    first = await repo.list_page("t1", T0, T0 + HOUR, limit=2, after=None)
    second = await repo.list_page("t1", T0, T0 + HOUR, limit=2, after=position_of(first[-1]))
    third = await repo.list_page("t1", T0, T0 + HOUR, limit=2, after=position_of(second[-1]))
    assert [r.id for r in first + second + third] == ["r0", "r1", "r2", "r3", "r4"]
    assert await repo.list_page("t1", T0, T0 + HOUR, limit=2, after=position_of(third[-1])) == []


async def test_ties_are_ordered_by_id_not_by_insertion(repos: Repos) -> None:
    repo = repos.audit
    for record_id in ("c", "a", "b"):
        await repo.add(rec(record_id, "t1", T0))
    rows = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    assert [r.id for r in rows] == ["a", "b", "c"]


async def test_page_order_is_time_first(repos: Repos) -> None:
    repo = repos.audit
    await repo.add(rec("a-late", "t1", T0 + timedelta(minutes=1)))
    await repo.add(rec("z-early", "t1", T0))
    rows = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    assert [r.id for r in rows] == ["z-early", "a-late"]


async def test_page_respects_tenant_window_and_cursor_together(repos: Repos) -> None:
    repo = repos.audit
    await repo.add(rec("before", "t1", T0 - timedelta(seconds=1)))
    await repo.add(rec("a", "t1", T0))
    await repo.add(rec("other", "t2", T0))
    await repo.add(rec("b", "t1", T0 + timedelta(minutes=5)))
    await repo.add(rec("after-end", "t1", T0 + HOUR))
    # A position far before the window must not widen it.
    ancient = AuditPosition(T0 - timedelta(days=30), "")
    rows = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=ancient)
    assert [r.id for r in rows] == ["a", "b"]


async def test_limit_caps_the_page(repos: Repos) -> None:
    repo = repos.audit
    for i in range(4):
        await repo.add(rec(str(i), "t1", T0))
    assert len(await repo.list_page("t1", T0, T0 + HOUR, limit=3, after=None)) == 3


async def test_a_slow_row_behind_the_cursor_is_missed_but_never_repeated(repos: Repos) -> None:
    # Documented limitation: a row is timestamped when its request starts and stored when
    # it ends, so it can land behind a walk that already moved on.
    repo = repos.audit
    await repo.add(rec("fast", "t1", T0 + timedelta(minutes=10)))
    page = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    cursor = position_of(page[-1])
    await repo.add(rec("slow", "t1", T0 + timedelta(minutes=5)))  # started earlier, stored later
    assert await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=cursor) == []
    # A fresh walk sees both.
    fresh = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    assert [r.id for r in fresh] == ["slow", "fast"]


async def test_order_matches_python_on_mixed_case_models_and_ids(repos: Repos) -> None:
    # A locale collation would put "alpha" before "Zeta"; Python's sorted puts it after.
    repo = repos.audit
    models = ["Zeta", "alpha", "_x"]
    ids = ["B", "a", "_c", "A", "b", "Z"]
    for i, record_id in enumerate(ids):
        await repo.add(billed(record_id, models[i % 3], "0.000001"))
    first = await repo.list_page("t1", T0, T0 + HOUR, limit=4, after=None)
    rest = await repo.list_page("t1", T0, T0 + HOUR, limit=4, after=position_of(first[-1]))
    assert [r.id for r in first + rest] == sorted(ids)
    totals = await repo.usage_by_model("t1", T0, T0 + HOUR)
    assert [t.model for t in totals] == sorted(models)


async def test_cost_round_trips_exactly(repos: Repos) -> None:
    repo = repos.audit
    await repo.add(billed("tiny", "a", "0.000001"))
    await repo.add(billed("huge", "b", "123456789.123456"))
    rows = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    assert {r.id: r.cost_usd for r in rows} == {
        "huge": Decimal("123456789.123456"),
        "tiny": Decimal("0.000001"),
    }
    assert all(type(r.cost_usd) is Decimal for r in rows)
    for i in range(1000):
        await repo.add(billed(f"m{i:04}", "micro", "0.000001", tenant="t2"))
    [micro] = await repo.usage_by_model("t2", T0, T0 + HOUR)
    assert micro == ModelTotals("micro", 1000, 1000, 2000, Decimal("0.001000"))
    assert type(micro.cost_usd) is Decimal
    assert type(micro.calls) is int
    assert type(micro.input_tokens) is int and type(micro.output_tokens) is int


async def test_non_utc_timestamps_round_trip_as_the_same_instant(repos: Repos) -> None:
    repo = repos.audit
    brt = timezone(timedelta(hours=-3))
    local = (T0 + timedelta(minutes=10)).astimezone(brt)
    await repo.add(rec("brt", "t1", local))
    await repo.add(rec("utc", "t1", T0 + timedelta(minutes=20)))
    [row, _] = await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None)
    assert row.id == "brt"
    assert row.created_at == local and row.created_at.utcoffset() is not None
    # A window and a cursor given in another zone mean the same instants.
    start, end = T0.astimezone(brt), (T0 + HOUR).astimezone(brt)
    after = AuditPosition(local, "brt")
    rows = await repo.list_page("t1", start, end, limit=10, after=after)
    assert [r.id for r in rows] == ["utc"]


async def test_usage_of_an_empty_window_is_empty(repos: Repos) -> None:
    repo = repos.audit
    await repo.add(billed("old", "a", "0.000001", at=T0 - HOUR))
    await repo.add(billed("failed", "a", "0.000000", status="error"))
    assert await repo.usage_by_model("t1", T0 - 2 * HOUR, T0 - HOUR) == []
    assert await repo.usage_by_model("t1", T0, T0 + HOUR) == []  # only an error row
    assert await repo.list_page("t1", T0 - 2 * HOUR, T0 - HOUR, limit=10, after=None) == []


@pytest.mark.parametrize("field", ["id", "tenant_id", "key_id", "key_prefix", "provider", "model"])
def test_audit_record_refuses_nul(field: str) -> None:
    # PostgreSQL text can't hold NUL: such a row would fail to store, and chat fails closed.
    with pytest.raises(ValueError, match="NUL"):
        replace(rec("r", "t1", T0), **{field: "a\x00b"})


def test_audit_record_refuses_nul_in_the_error_code() -> None:
    with pytest.raises(ValueError, match="NUL"):
        replace(rec("r", "t1", T0), status="error", error_code="bad\x00code")


async def test_every_field_round_trips(repos: Repos) -> None:
    repo = repos.audit
    ok = replace(
        billed("ok", "fake-echo", "0.000123", tokens=(7, 11)),
        key_id="key-1",
        key_prefix="gw_abc",
        latency_ms=42,
    )
    failed = replace(
        billed("failed", "unknown-model", "0", status="error", tokens=(0, 0)),
        provider="",
        error_code="unknown_model",
        created_at=T0 + timedelta(seconds=1),
        latency_ms=3,
    )
    await repo.add(ok)
    await repo.add(failed)
    assert await repo.list_page("t1", T0, T0 + HOUR, limit=10, after=None) == [ok, failed]
