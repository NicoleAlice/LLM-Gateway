"""Mutation run for plan 1b-C task C3 (API key repository on PostgreSQL, atomic revoke).

Needs the local test PostgreSQL (LLMGW_TEST_DATABASE_URL in the shell or ./.env).
Files are read and written as bytes so line endings are restored exactly.

Two mutants from the first run were dropped as equivalent once the review fix landed:
counting revoked admins (the ordered lock only returns active admins plus the target,
which is excluded anyway) and re-locking the target separately (it is already locked by
the ordered statement, so the second lock is a no-op)."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
S = ROOT / "src" / "llm_gateway"
AUTH = S / "auth" / "pg.py"
MEM, KEYS = S / "auth" / "repository.py", S / "auth" / "keys.py"

MUTANTS = [
    ('K01 admin keys not locked (no FOR UPDATE)', AUTH, '                .order_by(api_keys.c.id)\n                .with_for_update()\n', '                .order_by(api_keys.c.id)\n'),
    ('K02 target counted as another admin', AUTH, 'active_others = [r for r in rows if r.id != key_id]', 'active_others = list(rows)'),
    ('K03 revoke ignores the tenant', AUTH, 'select(api_keys).where(api_keys.c.id == key_id, api_keys.c.tenant_id == tenant_id)', 'select(api_keys).where(api_keys.c.id == key_id)'),
    ('K04 duplicate errors swapped', AUTH, 'if violated == "uq_api_keys_prefix":', 'if violated == "pk_api_keys":'),
    ('K05 list without id tie-break', AUTH, '.order_by(api_keys.c.created_at, api_keys.c.id)', '.order_by(api_keys.c.created_at)'),
    ('K06 admin lock counts other tenants', AUTH, '                    api_keys.c.tenant_id == tenant_id,\n                    api_keys.c.role == Role.ADMIN.value,\n', '                    api_keys.c.role == Role.ADMIN.value,\n'),
    ('K08 no re-read under the lock (guarded)', AUTH, '            [row] = [r for r in rows if r.id == key_id]\n', '            row = first\n'),
    ('K09 already-revoked check dropped', AUTH, '        if row.revoked_at is not None:\n            return RevokeOutcome.ALREADY_REVOKED', '        if False:\n            return RevokeOutcome.ALREADY_REVOKED'),
    ('K10 keep_one_admin ignored', AUTH, 'guarded = keep_one_admin and first.role', 'guarded = first.role'),
    ('K11 rule applied to every role', AUTH, 'guarded = keep_one_admin and first.role == Role.ADMIN.value', 'guarded = keep_one_admin'),
    ('K12 duplicate raised inside except', AUTH, '            violated = _constraint(exc) or "unknown"\n', '            raise DuplicateKeyPrefixError(key.prefix) from exc\n'),
    ('K13 update hits every key', AUTH, '                update(api_keys)\n                .where(api_keys.c.id == key_id)\n', '                update(api_keys)\n                .where(api_keys.c.tenant_id == tenant_id)\n'),
    ('K14 revoked_at not stored on add', AUTH, '            "revoked_at": key.revoked_at,\n', ''),
    ('K15 get_by_prefix ignores the prefix', AUTH, 'select(api_keys).where(api_keys.c.prefix == prefix)', 'select(api_keys).limit(1)'),
    ('K16 list ignores the tenant', AUTH, '            .where(api_keys.c.tenant_id == tenant_id)\n            .order_by', '            .order_by'),
    ('K17 target locked separately, after the admins (review deadlock)', AUTH, '                    or_(api_keys.c.revoked_at.is_(None), api_keys.c.id == key_id),\n', '                    api_keys.c.revoked_at.is_(None),\n'),
    ('K19 no lock on the unguarded path', AUTH, '            row = (await conn.execute(target.with_for_update())).one()\n            active_others = []', '            row = first\n            active_others = []'),
    ('N01 NUL id reaches the database (revoke)', AUTH, '        if not _storable(tenant_id, key_id):\n            return RevokeOutcome.NOT_FOUND, None\n', ''),
    ('N02 NUL tenant reaches the database (list)', AUTH, '        if not _storable(tenant_id):\n            return []\n', ''),
    ('N03 NUL prefix reaches the database (get)', AUTH, '        if not _storable(prefix):\n            return None\n', ''),
    ('N04 ApiKey accepts NUL', KEYS, '                raise ValueError(f"ApiKey.{name} must not contain NUL")', '                pass'),
    ('T01 ApiKey accepts naive timestamps', KEYS, '                raise ValueError("ApiKey timestamps must be timezone-aware")', '                pass'),
    ('T02 PG revoke accepts a naive time', AUTH, '        require_aware(now)\n', ''),
    ('T03 memory revoke accepts a naive time', MEM, '        require_aware(now)\n', ''),
    ('D01 memory checks the prefix before the id', MEM, '        if key.id in self._prefix_by_id:\n            # Would leave the older key active but unreachable by revoke(id).\n            raise ValueError(f"duplicate key id {key.id}")\n        if key.prefix in self._by_prefix:\n            raise DuplicateKeyPrefixError(key.prefix)\n', '        if key.prefix in self._by_prefix:\n            raise DuplicateKeyPrefixError(key.prefix)\n        if key.id in self._prefix_by_id:\n            raise ValueError(f"duplicate key id {key.id}")\n'),
]

CMD = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:warnings", "-p", "no:cacheprovider"]
results = []
for mid, path, old, new in MUTANTS:
    original = path.read_bytes()
    text = original.decode("utf-8")
    assert text.count(old) == 1, f"{mid}: pattern not found exactly once"
    assert old != new, f"{mid}: no-op"
    path.write_bytes(text.replace(old, new).encode("utf-8"))
    try:
        rc = subprocess.run(CMD, cwd=ROOT, capture_output=True, timeout=600).returncode
    finally:
        path.write_bytes(original)
    results.append(mid)
    print(f"{mid}\t{'killed' if rc else 'SURVIVED'}", flush=True)
rc = subprocess.run(CMD, cwd=ROOT, capture_output=True).returncode
print("baseline after restore:", "green" if rc == 0 else "RED")
