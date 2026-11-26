"""Mutation run for plan 1b-C task C5 (PostgreSQL wired into the app, storage errors).

Needs the local test PostgreSQL (LLMGW_TEST_DATABASE_URL in the shell or ./.env).
Files are read and written as bytes so line endings are restored exactly."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
S = ROOT / "src" / "llm_gateway"
MAIN, STATE = S / "main.py", S / "state.py"
CHAT, ERRORS = S / "api" / "chat.py", S / "api" / "errors.py"
ADMIN = S / "api" / "admin.py"

MUTANTS = [
    ("E01 the URL is ignored", MAIN,
     "    if engine is None and settings.database_url is not None:\n",
     "    if False:\n"),
    ("E02 the owned engine is not disposed", MAIN,
     "                    await owned_engine.dispose()\n",
     "                    pass\n"),
    ("E03 an injected engine is disposed", MAIN,
     "                    if owned_engine is not None:\n                        await owned_engine.dispose()\n",
     "                    if engine is not None:\n                        await engine.dispose()\n"),
    ("E04 the URL wins over an injected engine", MAIN,
     "    if engine is None and settings.database_url is not None:\n",
     "    if settings.database_url is not None:\n"),
    ("E05 no repositories swapped in", MAIN,
     "        use_postgres(state, engine)\n", "        pass\n"),
    ("E06 tenants stay in memory", STATE,
     "    state.tenants = PgTenantRepository(engine)\n", ""),
    ("E07 keys stay in memory", STATE,
     "    state.keys = PgKeyRepository(engine)\n", ""),
    ("E08 routing stays in memory", STATE,
     "    state.routing = PgRoutingRuleRepository(engine)\n", ""),
    ("E09 audit stays in memory", STATE,
     "    state.audit = PgAuditRepository(engine)\n", ""),
    ("R01 the lookup has no deadline", CHAT,
     "anyio.move_on_after(ROUTING_LOOKUP_TIMEOUT_S) as lookup",
     "anyio.move_on_after(None) as lookup"),
    ("R02 a timed-out lookup is not reported", CHAT,
     "    if lookup.cancel_called:\n",
     "    if False:\n"),
    ("R03 storage errors audited as internal_error", CHAT,
     '        return "storage_unavailable"  # the same code',
     '        return "internal_error"  # the same code'),
    ("H01 the handler logs str(exc)", ERRORS,
     'logger.error("storage unavailable: %s", describe_error(exc))',
     'logger.error("storage unavailable: %s", exc)'),
    ("H02 the handler logs a traceback", ERRORS,
     'logger.error("storage unavailable: %s", describe_error(exc))',
     'logger.exception("storage unavailable: %s", describe_error(exc))'),
    ("H03 the handler returns 500", ERRORS,
     'error_response(503, "storage_unavailable"',
     'error_response(500, "storage_unavailable"'),
    ("H04 OSError is not a storage error", ERRORS,
     "(SQLAlchemyError, OSError)", "(SQLAlchemyError,)"),
    ("H05 SQLAlchemyError is not a storage error", ERRORS,
     "(SQLAlchemyError, OSError)", "(OSError,)"),
    # Added after the independent review.
    ("R04 deadline checked by cancelled_caught (store swallowed it)", CHAT,
     "    if lookup.cancel_called:\n", "    if lookup.cancelled_caught:\n"),
    ("R05 store errors escape before the deadline check", CHAT,
     "        except Exception as exc:\n            lookup_error = exc\n",
     "        except ZeroDivisionError as exc:\n            lookup_error = exc\n"),
    ("R06 store errors dropped", CHAT,
     "    if lookup_error is not None:\n        raise lookup_error\n", ""),
    ("R07 outer cancellation hidden by a converted error", CHAT,
     "    await anyio.lowlevel.checkpoint_if_cancelled()\n    if lookup.cancel_called:\n",
     "    if lookup.cancel_called:\n"),
    ("L01 failed audit write logs a traceback", CHAT,
     'logger.error("audit write failed (%s): %s"', 'logger.exception("audit write failed (%s): %s"'),
    ("L02 failed audit write logs the driver text", CHAT,
     "describe_error(exc), _reconcile(record))", "exc, _reconcile(record))"),
    ("L03 no SQLSTATE in the description", ERRORS,
     'return f"{name} (SQLSTATE {sqlstate})" if isinstance(sqlstate, str) else name',
     "return name"),
    ("N01 a tenant name may contain NUL", ADMIN,
     '        raise ValueError("name must not contain NUL")', "        pass"),
]

CMD = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:warnings", "-p", "no:cacheprovider"]
for mid, path, old, new in MUTANTS:
    original = path.read_bytes()
    text = original.decode("utf-8")
    assert text.count(old) == 1, f"{mid}: pattern not found exactly once"
    assert old != new, f"{mid}: no-op"
    path.write_bytes(text.replace(old, new).encode("utf-8"))
    try:
        result = subprocess.run(CMD, cwd=ROOT, capture_output=True, timeout=900)
        verdict = "killed" if result.returncode else "SURVIVED"
    except subprocess.TimeoutExpired:
        verdict = "killed (timeout)"
    finally:
        path.write_bytes(original)
    print(f"{mid}\t{verdict}", flush=True)
rc = subprocess.run(CMD, cwd=ROOT, capture_output=True).returncode
print("baseline after restore:", "green" if rc == 0 else "RED")
