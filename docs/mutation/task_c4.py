"""Mutation run for plan 1b-C task C4 (audit repository on PostgreSQL).

Needs the local test PostgreSQL (LLMGW_TEST_DATABASE_URL in the shell or ./.env).
Files are read and written as bytes so line endings are restored exactly."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
S = ROOT / "src" / "llm_gateway"
PG = S / "audit" / "pg.py"
REC = S / "audit" / "records.py"
BASE = S / "providers" / "base.py"

CURSOR = "tuple_(audit.c.created_at, audit.c.id) > tuple_(after.created_at, after.record_id)"
ORDER = ".order_by(audit.c.created_at, audit.c.id)"

MUTANTS = [
    ("A01 cursor >= instead of >", PG, CURSOR, CURSOR.replace(" > ", " >= ")),
    ("A02 end <= instead of <", PG, "audit.c.created_at < end", "audit.c.created_at <= end"),
    ("A03 start > instead of >=", PG, "audit.c.created_at >= start", "audit.c.created_at > start"),
    ("A04 no tenant filter", PG, "            audit.c.tenant_id == tenant_id,\n", ""),
    ("A05 usage counts error rows", PG, ', audit.c.status == "ok")', ")"),
    ("A06 page ordered by id only", PG, ORDER, ".order_by(audit.c.id)"),
    ("A07 page ordered by time only", PG, ORDER, ".order_by(audit.c.created_at)"),
    (
        "A08 cost summed as float",
        PG,
        "                cost_usd=row.cost_usd,\n            )\n            for row",
        "                cost_usd=float(row.cost_usd),\n            )\n            for row",
    ),
    (
        "A09 cost read back as float",
        PG,
        "        cost_usd=row.cost_usd,\n        status=",
        "        cost_usd=float(row.cost_usd),\n        status=",
    ),
    (
        "A10 token sums left as Decimal",
        PG,
        "input_tokens=int(row.input_tokens)",
        "input_tokens=row.input_tokens",
    ),
    (
        "A11 cursor ignored",
        PG,
        "        if after is not None:\n            # A row",
        "        if False:\n            # A row",
    ),
    ("A12 no limit", PG, ".limit(limit)", ""),
    ("A13 cursor compares time only", PG, CURSOR, "audit.c.created_at > after.created_at"),
    ("A14 usage not ordered by model", PG, "            .order_by(audit.c.model)\n", ""),
    (
        "A15 error_code not stored",
        PG,
        "values = {column.name: getattr(record, column.name) for column in audit.columns}",
        "values = {c.name: getattr(record, c.name) for c in audit.columns if c.name != 'error_code'}",
    ),
    (
        "A16 calls counts every row in the window",
        PG,
        "func.count().label",
        "func.count(audit.c.error_code).label",
    ),
    (
        "N01 AuditRecord accepts NUL in text fields",
        REC,
        '                raise ValueError(f"AuditRecord.{name} must not contain NUL")',
        "                pass",
    ),
    (
        "N02 AuditRecord accepts NUL in error_code",
        REC,
        '            raise ValueError("AuditRecord.error_code must not contain NUL")',
        "            pass",
    ),
    ("N03 AuditRecord skips the model field", REC, '"provider", "model")', '"provider")'),
    (
        "N04 chat accepts NUL in the model",
        BASE,
        '        raise ValueError("model must not contain NUL")',
        "        pass",
    ),
]

CMD = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:warnings", "-p", "no:cacheprovider"]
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
    print(f"{mid}\t{'killed' if rc else 'SURVIVED'}", flush=True)
rc = subprocess.run(CMD, cwd=ROOT, capture_output=True).returncode
print("baseline after restore:", "green" if rc == 0 else "RED")
