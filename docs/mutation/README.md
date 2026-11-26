# Mutation testing

Each script deliberately breaks the code in one specific way (a *mutant*), runs the test
suite, restores the file, and reports whether the tests caught it (`killed`) or not
(`SURVIVED`). A surviving mutant means a behaviour no test pins down.

Run one from the repository root, with the project's virtualenv interpreter:

```bash
.venv/bin/python -I docs/mutation/task4.py .        # Windows: .venv\Scripts\python.exe
```

The scripts mutate the files in place under the given root. The virtualenv's editable
install points at this checkout, so to run them against a *copy* of the repository set
`PYTHONPATH=<copy>/src` too; otherwise every mutant reports `SURVIVED` (fails safe, but
misleading).

From Phase 1b-C on, the suite includes PostgreSQL tests: set `LLMGW_TEST_DATABASE_URL` (shell or
`./.env`) to a database whose name ends in `_test`, or those tests skip and their mutants
survive. Files are restored byte for byte (or with LF line endings), so a run on Windows
leaves no CRLF behind.

Every script asserts that each mutation pattern exists and is not a no-op, so a stale
pattern fails loudly instead of reporting a false "killed".

## Results on the current code (2026-11-18)

| Script | Area | Mutants | Killed | Survived |
|---|---|---:|---:|---:|
| `task1.py` | settings, app factory, tooling config | 14 | 14 | 0 |
| `task2.py` | request/response models, fake provider | 28 | 28 | 0 |
| `task3.py` | API keys, hashing, key and tenant repositories | 33 | 33 | 0 |
| `task4.py` | error contract, auth, roles, admin endpoints, body limit | 39 | 39 | 0 |
| `task5.py` | routing rules and endpoints | 25 | 25 | 0 |
| `task6.py` | date-effective pricing, cost | 17 | 17 | 0 |
| `task7.py` | `/v1/chat`, audit writes, cancellation, failure paths | 39 | 38 | 1 |
| `task8.py` | `/v1/audit`, `/v1/usage`, time windows, UTC | 18 | 18 | 0 |
| `task_a1.py` | keyset pagination, cursor codec (Phase 1b-A) | 22 | 22 | 0 |
| `task_a2.py` | usage aggregated by the repository (Phase 1b-A) | 14 | 14 | 0 |
| `task_a3.py` | atomic revoke, last-admin rule (Phase 1b-A) | 13 | 13 | 0 |
| `task_b1.py` | Anthropic provider, error mapping, 400 for rejected requests (Phase 1b-B) | 43 | 43 | 0 |
| `task_b2.py` | provider timeout, its setting, 504 vs 502, late answers (Phase 1b-B) | 20 | 20 | 0 |
| `task_b3.py` | wiring: client built only with a key, closed on shutdown, catalog, prices, default model, quiet SDK logs (Phase 1b-B) | 32 | 32 | 0 |
| `task_c1.py` | PostgreSQL schema and migration, database URL setting, test-database guard (Phase 1b-C) | 19 | 19 | 0 |
| `task_c2.py` | tenant and routing-rule repositories on PostgreSQL: upsert, per-tenant reads, errors without driver context (Phase 1b-C) | 11 | 11 | 0 |
| `task_c3.py` | API keys on PostgreSQL: atomic revoke with an ordered lock, duplicate id vs prefix, tenant isolation, NUL and naive-time guards (Phase 1b-C) | 25 | 25 | 0 |
| `task_c4.py` | audit repository on PostgreSQL: half-open window, keyset cursor, order independent of the plan, exact Decimal sums, NUL refused (Phase 1b-C) | 20 | 20 | 0 |
| `task_c5.py` | PostgreSQL wired into the app: owned vs injected engine, 503 storage_unavailable with type and SQLSTATE only, routing deadline (also when the store swallows or converts it), NUL tenant names (Phase 1b-C, incl. review fixes) | 25 | 25 | 0 |
| `task_c6.py` | audit write survives native cancellation: own task with its own deadline, both shields, pending_writes, bounded shutdown drain that catches late writes, every lost or abandoned write logged once (Phase 1b-C, incl. review fixes) | 20 | 20 | 0 |
| **Total** | | **477** | **476** | **1** |

Some mutants moved when their target moved: `task8.py` had 26 (its aggregation mutants
S01-S08 now live, retargeted, in `task_a2.py`), and `task4.py` had 43 (its last-admin
mutants A08-A10 and A13 now live in `task_a3.py`).

Every script runs pytest, mypy and ruff with its own interpreter (`sys.executable -m ...`), never
`uv run`: in a OneDrive folder `uv run` sometimes fails to rebuild the package, and a
failed environment would otherwise be counted as a killed mutant. Each script also ends
with a baseline run on the restored code, which turns red if the environment broke. All
scripts were re-run this way on 2026-11-26, on the final Phase 1b-C code, for the table
above. Thirteen mutants whose lines C5 and C6 had rewritten were first retargeted with the
same intent (listed in the 1b-C plan's "Outcome and review decisions").

The survivor, `N02` in `task7.py`, is an **equivalent mutant**: it changes the default
`error_code` of a chat outcome, but every exception path sets a code and the success path
clears it, so no behaviour can observe the default. It is kept as defence in depth.

During development the first runs had many more survivors (for example 15 of 33 on the
admin endpoints, including "the secret is never checked"); each one got a test before
the task was committed.
