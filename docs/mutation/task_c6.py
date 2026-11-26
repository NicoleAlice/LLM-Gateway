"""Mutation run for plan 1b-C task C6 (an audit write survives native cancellation).

Needs the local test PostgreSQL (LLMGW_TEST_DATABASE_URL in the shell or ./.env).
Files are read and written as bytes so line endings are restored exactly. A mutant that
makes the suite hang past the timeout counts as killed: a hang is a failure."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
S = ROOT / "src" / "llm_gateway"
CHAT, MAIN = S / "api" / "chat.py", S / "main.py"

MUTANTS = [
    # From the plan.
    ("W01 no asyncio.shield", CHAT,
     "            await asyncio.shield(write)\n", "            await write\n"),
    ("W02 no deadline on the write (no cancel on timeout)", CHAT,
     "        async with timeout:\n            await state.audit.add(record)\n",
     "        await state.audit.add(record)\n"),
    ("W03 the task is not kept in pending_writes", CHAT,
     "    state.pending_writes.add(write)\n", ""),
    ("W04 no drain", MAIN,
     "                await chat.drain_audit_writes(state)\n", "                pass\n"),
    ("W05 the drain has no deadline", CHAT,
     "    while state.pending_writes and (remaining := deadline - loop.time()) > 0:\n"
     "        await asyncio.wait(set(state.pending_writes), timeout=remaining)\n",
     "    while state.pending_writes:\n"
     "        await asyncio.wait(set(state.pending_writes))\n"),
    # Added for the rest of the change and the review fixes.
    ("W06 no anyio shield (anyio cancellation)", CHAT,
     "        with anyio.CancelScope(shield=True):", "        with anyio.CancelScope():"),
    ("W07 abandoned writes are not cancelled", CHAT,
     "        task.cancel()\n", ""),
    ("W08 the unwind wait is unbounded", CHAT,
     "await asyncio.wait(unfinished, timeout=DRAIN_UNWIND_S)", "await asyncio.wait(unfinished)"),
    ("W09 a finished task stays in pending_writes", CHAT,
     "    state.pending_writes.discard(task)\n", ""),
    ("W10 a failed write is not logged", CHAT,
     '        logger.error("audit write failed (%s): %s", describe_error(exc), _reconcile(record))',
     "        pass"),
    ("W11 a failed write logs a traceback", CHAT,
     'logger.error("audit write failed (%s): %s"', 'logger.exception("audit write failed (%s): %s"'),
    ("W12 an abandoned write is not logged", CHAT,
     '            "audit write unfinished at shutdown, cancelled; the row may or may not be "',
     '            "audit write abandoned at shutdown"'),
    ("W13 the task is not named after its row", CHAT,
     "asyncio.create_task(_bounded_add(state, record), name=_reconcile(record))",
     "asyncio.create_task(_bounded_add(state, record))"),
    ("W14 a failure counts as written", CHAT,
     "    except Exception:\n        return False  # logged by _write_done",
     "    except Exception:\n        return True  # logged by _write_done"),
    ("W15 a timeout is not logged as one", CHAT,
     '        logger.error("audit write timed out: %s", _reconcile(record))\n', "        pass\n"),
    ("W16 the drain snapshots once (misses writes that start while it waits)", CHAT,
     "    while state.pending_writes and (remaining := deadline - loop.time()) > 0:\n"
     "        await asyncio.wait(set(state.pending_writes), timeout=remaining)\n",
     "    if state.pending_writes:\n"
     "        await asyncio.wait(set(state.pending_writes), timeout=deadline - loop.time())\n"),
    ("W17 the drain waits no longer than a write's own deadline", CHAT,
     "deadline = loop.time() + AUDIT_WRITE_TIMEOUT_S + DRAIN_UNWIND_S",
     "deadline = loop.time() + AUDIT_WRITE_TIMEOUT_S"),
    ("W18 a foreign cancel is not logged", CHAT,
     '            "audit write cancelled; the row may or may not be stored: %s", _reconcile(record)\n',
     '            "%s", ""\n'),
    ("W19 an abandoned write is logged twice", CHAT,
     "    if task in _abandoned:\n        return  # the drain logged it",
     "    if False:\n        return  # the drain logged it"),
    ("W20 our own deadline is not told apart from the store's TimeoutError", CHAT,
     "        if timeout.expired():\n            raise _AuditWriteTimedOut from None\n", ""),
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
