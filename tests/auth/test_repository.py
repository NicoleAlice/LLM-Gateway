import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from llm_gateway.auth.keys import Role, Tenant, generate_key
from llm_gateway.auth.repository import (
    DuplicateKeyPrefixError,
    KeyRepository,
    RevokeOutcome,
)
from tests.contracts import Repos


async def test_revoke_is_scoped_and_idempotent(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    _, key = generate_key("t1", Role.DEVELOPER, fixed_now)
    await repo.add(key)
    assert await repo.revoke("t2", key.id, fixed_now) == (RevokeOutcome.NOT_FOUND, None)
    stored = await repo.get_by_prefix(key.prefix)
    assert stored is not None and stored.is_active
    outcome, revoked = await repo.revoke("t1", key.id, fixed_now)
    assert outcome is RevokeOutcome.REVOKED
    assert revoked is not None and revoked.revoked_at == fixed_now
    later = fixed_now + timedelta(hours=1)
    outcome, again = await repo.revoke("t1", key.id, later)
    assert outcome is RevokeOutcome.ALREADY_REVOKED
    assert again is not None and again.revoked_at == fixed_now


async def test_duplicate_prefix_is_rejected(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    _, first = generate_key("t1", Role.ADMIN, fixed_now)
    await repo.add(first)
    with pytest.raises(DuplicateKeyPrefixError) as excinfo:
        await repo.add(dataclasses.replace(first, id="other", tenant_id="t2"))
    assert excinfo.value.__context__ is None and excinfo.value.__cause__ is None
    stored = await repo.get_by_prefix(first.prefix)
    assert stored is not None and stored.id == first.id


async def test_duplicate_id_is_rejected(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    _, first = generate_key("t1", Role.ADMIN, fixed_now)
    _, second = generate_key("t1", Role.ADMIN, fixed_now)
    await repo.add(first)
    with pytest.raises(ValueError, match="duplicate key id") as excinfo:
        await repo.add(dataclasses.replace(second, id=first.id))
    assert not isinstance(excinfo.value, DuplicateKeyPrefixError)
    assert excinfo.value.__context__ is None and excinfo.value.__cause__ is None
    _, revoked = await repo.revoke("t1", first.id, fixed_now, keep_one_admin=False)
    assert revoked is not None and revoked.prefix == first.prefix


async def test_equal_timestamps_are_ordered_by_id(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    keys = [generate_key("t1", Role.VIEWER, fixed_now)[1] for _ in range(5)]
    for key in keys:
        await repo.add(key)
    assert [k.id for k in await repo.list_for_tenant("t1")] == sorted(k.id for k in keys)


async def test_duplicate_tenant_is_rejected(repos: Repos) -> None:
    repo = repos.tenants
    await repo.add(Tenant(id="t1", name="acme"))
    with pytest.raises(ValueError, match="duplicate tenant id") as excinfo:
        await repo.add(Tenant(id="t1", name="other"))
    # Raised outside the driver's except: no database error (or its SQL) travels with it.
    assert excinfo.value.__context__ is None and excinfo.value.__cause__ is None
    assert await repo.get("t1") == Tenant(id="t1", name="acme")


@pytest.mark.parametrize("name", ["Ação & Cia — 東京 🚀", "x" * 100, "a'; DROP TABLE tenants; --"])
async def test_tenant_names_round_trip_unchanged(repos: Repos, name: str) -> None:
    await repos.tenants.add(Tenant(id="t1", name=name))
    assert await repos.tenants.get("t1") == Tenant(id="t1", name=name)


async def test_revoke_unknown_key_is_not_found(repos: Repos, fixed_now: datetime) -> None:
    result = await repos.keys.revoke("t1", "no-such-id", fixed_now)
    assert result == (RevokeOutcome.NOT_FOUND, None)


async def admins(repo: KeyRepository, now: datetime, count: int) -> list[str]:
    ids = []
    for _ in range(count):
        _, key = generate_key("t1", Role.ADMIN, now)
        await repo.add(key)
        ids.append(key.id)
    return ids


async def test_the_only_active_admin_key_cannot_be_revoked(
    repos: Repos, fixed_now: datetime
) -> None:
    repo = repos.keys
    [only] = await admins(repo, fixed_now, 1)
    outcome, key = await repo.revoke("t1", only, fixed_now)
    assert outcome is RevokeOutcome.LAST_ADMIN
    assert key is not None and key.is_active
    [listed] = await repo.list_for_tenant("t1")
    assert listed.is_active  # nothing was written


async def test_with_two_admins_one_can_go_then_the_other_cannot(
    repos: Repos, fixed_now: datetime
) -> None:
    repo = repos.keys
    first, second = await admins(repo, fixed_now, 2)
    assert (await repo.revoke("t1", first, fixed_now))[0] is RevokeOutcome.REVOKED
    assert (await repo.revoke("t1", second, fixed_now))[0] is RevokeOutcome.LAST_ADMIN


async def test_revoked_admins_do_not_count(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    first, second, third = await admins(repo, fixed_now, 3)
    await repo.revoke("t1", first, fixed_now)
    await repo.revoke("t1", second, fixed_now)
    assert (await repo.revoke("t1", third, fixed_now))[0] is RevokeOutcome.LAST_ADMIN


async def test_admins_of_other_tenants_do_not_count(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    [mine] = await admins(repo, fixed_now, 1)
    _, foreign = generate_key("t2", Role.ADMIN, fixed_now)
    await repo.add(foreign)
    assert (await repo.revoke("t1", mine, fixed_now))[0] is RevokeOutcome.LAST_ADMIN


async def test_non_admin_keys_are_not_held_back(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    await admins(repo, fixed_now, 1)
    _, viewer = generate_key("t1", Role.VIEWER, fixed_now)
    await repo.add(viewer)
    assert (await repo.revoke("t1", viewer.id, fixed_now))[0] is RevokeOutcome.REVOKED


async def test_already_revoked_admin_is_reported_as_such(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    first, _ = await admins(repo, fixed_now, 2)
    await repo.revoke("t1", first, fixed_now)
    assert (await repo.revoke("t1", first, fixed_now))[0] is RevokeOutcome.ALREADY_REVOKED


async def test_rule_can_be_turned_off(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    [only] = await admins(repo, fixed_now, 1)
    outcome, key = await repo.revoke("t1", only, fixed_now, keep_one_admin=False)
    assert outcome is RevokeOutcome.REVOKED and key is not None and not key.is_active


async def test_list_is_per_tenant_and_oldest_first(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    later = fixed_now + timedelta(minutes=5)
    _, newer = generate_key("t1", Role.VIEWER, later)
    _, older = generate_key("t1", Role.ADMIN, fixed_now)
    _, other = generate_key("t2", Role.ADMIN, fixed_now)
    for key in (newer, older, other):
        await repo.add(key)
    assert [k.id for k in await repo.list_for_tenant("t1")] == [older.id, newer.id]
    assert [k.id for k in await repo.list_for_tenant("t2")] == [other.id]
    assert await repo.list_for_tenant("t3") == []


async def test_list_includes_revoked_keys(repos: Repos, fixed_now: datetime) -> None:
    repo = repos.keys
    _, key = generate_key("t1", Role.VIEWER, fixed_now)
    await repo.add(key)
    await repo.revoke("t1", key.id, fixed_now)
    [listed] = await repo.list_for_tenant("t1")
    assert listed.revoked_at == fixed_now


async def test_tenant_repository_roundtrip(repos: Repos) -> None:
    repo = repos.tenants
    await repo.add(Tenant(id="t1", name="acme"))
    assert await repo.get("t1") == Tenant(id="t1", name="acme")
    assert await repo.get("t2") is None


async def test_mixed_case_ids_with_equal_timestamps_sort_like_python(
    repos: Repos, fixed_now: datetime
) -> None:
    # COLLATE "C": byte order, so "B" < "Z" < "a", exactly as Python sorts strings.
    ids = ["a", "Z", "B", "b"]
    for key_id in ids:
        _, key = generate_key("t1", Role.VIEWER, fixed_now)
        await repos.keys.add(dataclasses.replace(key, id=key_id))
    assert [k.id for k in await repos.keys.list_for_tenant("t1")] == sorted(ids)


async def test_non_utc_timestamps_round_trip_as_the_same_instant(repos: Repos) -> None:
    sao_paulo = timezone(timedelta(hours=-3))
    created = datetime(2026, 11, 17, 23, 30, tzinfo=sao_paulo)  # 02:30 UTC the next day
    _, key = generate_key("t1", Role.VIEWER, created)
    await repos.keys.add(key)
    revoked_at = datetime(2026, 11, 18, 9, 0, tzinfo=timezone(timedelta(hours=9)))
    await repos.keys.revoke("t1", key.id, revoked_at)
    stored = await repos.keys.get_by_prefix(key.prefix)
    assert stored is not None
    assert stored.created_at == created and stored.revoked_at == revoked_at
    assert stored.created_at.utcoffset() is not None  # still timezone-aware


async def test_keys_round_trip_every_field(repos: Repos, fixed_now: datetime) -> None:
    for role in Role:
        _, key = generate_key("t1", role, fixed_now)
        await repos.keys.add(key)
        assert await repos.keys.get_by_prefix(key.prefix) == key
    _, imported = generate_key("t1", Role.VIEWER, fixed_now)
    imported = dataclasses.replace(imported, revoked_at=fixed_now + timedelta(minutes=1))
    await repos.keys.add(imported)  # a key stored already revoked stays revoked
    assert await repos.keys.get_by_prefix(imported.prefix) == imported
    assert await repos.keys.get_by_prefix("000000000000") is None


async def test_a_foreign_key_id_is_not_revoked_even_with_admin_rule_off(
    repos: Repos, fixed_now: datetime
) -> None:
    _, foreign = generate_key("t2", Role.ADMIN, fixed_now)
    await repos.keys.add(foreign)
    result = await repos.keys.revoke("t1", foreign.id, fixed_now, keep_one_admin=False)
    assert result == (RevokeOutcome.NOT_FOUND, None)
    stored = await repos.keys.get_by_prefix(foreign.prefix)
    assert stored is not None and stored.is_active


async def test_same_id_and_prefix_is_a_duplicate_id_not_a_retry(
    repos: Repos, fixed_now: datetime
) -> None:
    # Re-adding the very same key is a bug; reporting it as a prefix collision would make
    # the caller silently retry with a fresh key. Both stores answer the same.
    _, key = generate_key("t1", Role.ADMIN, fixed_now)
    await repos.keys.add(key)
    with pytest.raises(ValueError, match="duplicate key id") as excinfo:
        await repos.keys.add(key)
    assert not isinstance(excinfo.value, DuplicateKeyPrefixError)


async def test_lookups_with_a_nul_byte_are_plain_misses(repos: Repos, fixed_now: datetime) -> None:
    # A path like DELETE /keys/a%00b arrives as "a\x00b". No stored key can contain NUL,
    # so it is "not found" on every store, never a database error.
    await admins(repos.keys, fixed_now, 2)
    assert await repos.keys.revoke("t1", "a\x00b", fixed_now) == (RevokeOutcome.NOT_FOUND, None)
    assert await repos.keys.revoke("t\x00", "a", fixed_now) == (RevokeOutcome.NOT_FOUND, None)
    assert await repos.keys.list_for_tenant("t1\x00") == []
    assert await repos.keys.get_by_prefix("\x00" * 12) is None


@pytest.mark.parametrize("field", ["id", "tenant_id", "prefix", "secret_hash"])
def test_a_key_with_a_nul_byte_is_refused(fixed_now: datetime, field: str) -> None:
    _, key = generate_key("t1", Role.VIEWER, fixed_now)
    with pytest.raises(ValueError, match="must not contain NUL"):
        dataclasses.replace(key, **{field: "a\x00b"})


@pytest.mark.parametrize("field", ["created_at", "revoked_at"])
def test_a_key_with_a_naive_timestamp_is_refused(fixed_now: datetime, field: str) -> None:
    _, key = generate_key("t1", Role.VIEWER, fixed_now)
    with pytest.raises(ValueError, match="timezone-aware"):
        dataclasses.replace(key, **{field: fixed_now.replace(tzinfo=None)})


async def test_a_naive_revoke_time_is_refused_and_nothing_changes(
    repos: Repos, fixed_now: datetime
) -> None:
    _, key = generate_key("t1", Role.VIEWER, fixed_now)
    await repos.keys.add(key)
    naive = fixed_now.replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone-aware"):
        await repos.keys.revoke("t1", key.id, naive)
    # Refused before any lookup: the same error whether or not the key exists.
    with pytest.raises(ValueError, match="timezone-aware"):
        await repos.keys.revoke("t1", "no-such-id", naive)
    stored = await repos.keys.get_by_prefix(key.prefix)
    assert stored is not None and stored.is_active
