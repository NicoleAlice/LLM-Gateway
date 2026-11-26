# LLM Gateway

[![CI](https://github.com/NicoleAlice/LLM-Gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/NicoleAlice/LLM-Gateway/actions/workflows/ci.yml)

A multi-tenant gateway that sits between applications and LLM providers and controls **who can call which model, what each call costs, and what happened on every call**.

> **Status:** Phase 1 is complete: keys, roles, routing, date-effective billing, `/v1/chat` and an audit row for every chat attempt, stored in PostgreSQL (or in memory, with no setup), behind 511 tests. Set `LLMGW_ANTHROPIC_API_KEY` and `/v1/chat` routes to Claude (Opus 5.5 by default, Sonnet 5.5 on request) through the official SDK; without a key it runs on a built-in fake provider. The tests never touch the LLM provider's network. Next: quotas, streaming and observability. See the [roadmap](#roadmap).

## Features

| | Status |
|---|---|
| **Tenants and API keys**: hashed keys, roles (`admin`, `developer`, `viewer`), instant revocation | ✅ |
| **Model routing**: per-tenant `preferred` / `mandatory` model rules | ✅ |
| **`POST /v1/chat`**: routed, priced and audited; Claude when a key is set, a fake provider otherwise | ✅ |
| **Audit trail**: one row per attempt, failures included (model, provider, tokens, cost, latency) | ✅ |
| **Usage-based billing**: date-effective prices; only answered calls are billed | ✅ |
| **One error contract** for every response, including 404, 413, 422 and 500 | ✅ |
| **Anthropic provider** (official SDK): `claude-opus-5-5` and `claude-sonnet-5-5`; caller errors are 400, upstream failures 502, refusals billed and flagged, no prompt or upstream text in errors or logs | ✅ |
| **Provider timeout**: a call with no answer after `LLMGW_PROVIDER_TIMEOUT_S` (default 120 s) is cut off with 504, audited, not billed | ✅ |
| **PostgreSQL storage** (SQLAlchemy Core + asyncpg, Alembic migrations) when `LLMGW_DATABASE_URL` is set; in memory otherwise | ✅ |
| **Storage failures** answered with 503 `storage_unavailable`, with no SQL, values or password in the body or the logs | ✅ |
| **Audit rows survive shutdown**: a request cancelled by the server's shutdown timeout still stores its row | ✅ |
| **Keyset pagination** for `/v1/audit` (`limit`, opaque `cursor`) | ✅ |
| Quotas and budgets, SSE streaming, OpenTelemetry, Prometheus | planned (Phase 2) |
| Docker Compose, Helm chart | planned (Phase 3) |

## Architecture

```mermaid
flowchart LR
    client["Client app"] -->|"Bearer llmgw_..."| limit["Body size limit"]
    limit --> auth["Auth + role check"]
    auth --> route["Routing rule"]
    route --> price["Price on the call's date"]
    price --> provider["LLM provider"]
    provider --> bill["Cost"]
    bill --> audit[("Audit trail")]
    audit --> read["GET /v1/audit, GET /v1/usage"]
```

The model and its price are resolved **before** the provider is called, so a call the gateway couldn't bill is never made. Domain logic lives in small pure modules (`auth/keys.py`, `routing/rules.py`, `billing/pricing.py`); the routes in `api/` only translate between HTTP and those modules. Storage (tenants, keys, routing rules, audit) sits behind async `Protocol`s with two implementations, in memory and PostgreSQL, chosen once at startup; the routes don't know which one runs. Every repository test runs against both, with the same expectations. The schema comes only from Alembic migrations, never from the app, and `alembic check` keeps it in step with the code.

## Quickstart

Needs [uv](https://docs.astral.sh/uv/). Start the server in one terminal:

```bash
uv sync
export LLMGW_ADMIN_TOKEN="dev-admin-token-123"   # at least 16 characters
uv run uvicorn --factory llm_gateway.main:create_app
```

Then, in another terminal (same `LLMGW_ADMIN_TOKEN`):

```bash
BASE=http://127.0.0.1:8000

# 1. Create a tenant with the deployment's admin token; you get its first admin key
ADMIN_KEY=$(curl -s -X POST "$BASE/v1/admin/tenants" \
  -H "X-Admin-Token: $LLMGW_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "acme"}' | sed -E 's/.*"admin_key":"([^"]+)".*/\1/')

# 2. A developer key (calls models) and a viewer key (reads usage)
DEV_KEY=$(curl -s -X POST "$BASE/v1/admin/keys" -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" -d '{"role": "developer"}' \
  | sed -E 's/.*"key":"([^"]+)".*/\1/')
VIEWER=$(curl -s -X POST "$BASE/v1/admin/keys" -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" -d '{"role": "viewer"}')
VIEWER_KEY=$(echo "$VIEWER" | sed -E 's/.*"key":"([^"]+)".*/\1/')
VIEWER_ID=$(echo "$VIEWER" | sed -E 's/.*"key_id":"([^"]+)".*/\1/')

# 3. Chat: answered by the built-in fake provider (no LLM account needed)
curl -s -X POST "$BASE/v1/chat" -H "Authorization: Bearer $DEV_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "hello gateway"}]}'; echo

# 4. What it cost, read from the audit trail (write offsets as Z, or + as %2B)
TODAY=$(date -u +%Y-%m-%d)
USAGE="$BASE/v1/usage?start=${TODAY}T00:00:00Z&end=${TODAY}T23:59:59Z"
curl -s "$USAGE" -H "Authorization: Bearer $VIEWER_KEY"; echo

# 5. Revocation is instant: the next request with that key is rejected
curl -s -o /dev/null -X DELETE "$BASE/v1/admin/keys/$VIEWER_ID" -H "Authorization: Bearer $ADMIN_KEY"
curl -s "$USAGE" -H "Authorization: Bearer $VIEWER_KEY"; echo
```

Output (from a real run):

```text
{"provider":"fake","model":"fake-echo","content":"echo: hello gateway","usage":{"input_tokens":2,"output_tokens":3},"stop_reason":"end_turn","cost_usd":"0.000008"}
{"total_cost_usd":"0.000008","by_model":[{"model":"fake-echo","calls":1,"input_tokens":2,"output_tokens":3,"cost_usd":"0.000008"}]}
{"error":{"code":"invalid_api_key","message":"invalid or missing API key"}}
```

The fake provider counts words as tokens and is priced at $1 / $2 per million input / output tokens: 2 × $1 + 3 × $2 = $8 per million, so `0.000008`.

<details>
<summary>PowerShell version</summary>

```powershell
# Server: $env:LLMGW_ADMIN_TOKEN = "dev-admin-token-123"; uv run uvicorn --factory llm_gateway.main:create_app
$Base = "http://127.0.0.1:8000"
$tenant = Invoke-RestMethod -Method Post "$Base/v1/admin/tenants" `
  -Headers @{ "X-Admin-Token" = $env:LLMGW_ADMIN_TOKEN } -ContentType "application/json" -Body '{"name": "acme"}'
$admin = @{ Authorization = "Bearer $($tenant.admin_key)" }
$devKey = (Invoke-RestMethod -Method Post "$Base/v1/admin/keys" -Headers $admin `
  -ContentType "application/json" -Body '{"role": "developer"}').key
$viewer = Invoke-RestMethod -Method Post "$Base/v1/admin/keys" -Headers $admin `
  -ContentType "application/json" -Body '{"role": "viewer"}'

Invoke-RestMethod -Method Post "$Base/v1/chat" -Headers @{ Authorization = "Bearer $devKey" } `
  -ContentType "application/json" -Body '{"messages": [{"role": "user", "content": "hello gateway"}]}'

$today = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd")
Invoke-RestMethod "$Base/v1/usage?start=${today}T00:00:00Z&end=${today}T23:59:59Z" `
  -Headers @{ Authorization = "Bearer $($viewer.key)" } | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Delete "$Base/v1/admin/keys/$($viewer.key_id)" -Headers $admin
# The revoked viewer key now gets 401 invalid_api_key.
```

</details>

**Using Claude.** Start the server with an Anthropic API key as well:

```bash
export LLMGW_ANTHROPIC_API_KEY="sk-ant-..."   # PowerShell: $env:LLMGW_ANTHROPIC_API_KEY = "sk-ant-..."
uv run uvicorn --factory llm_gateway.main:create_app
```

Calls then go to `claude-opus-5-5` unless the request (or the tenant's routing rule) names `claude-sonnet-5-5` or `fake-echo`; set `LLMGW_DEFAULT_MODEL` to change the default. They are billed at $4 / $20 (Opus) and $2 / $10 (Sonnet) per million input / output tokens, prices effective 2026-11-03. Real calls cost real money.

**Using PostgreSQL.** Without `LLMGW_DATABASE_URL` everything is kept in memory and lost on restart. To keep it, point the gateway at a PostgreSQL 17 database (the repository's `docker-compose.yml` starts one, or use any local install), create the schema once, then start the server as before:

```bash
docker compose up -d   # optional: a local PostgreSQL on 127.0.0.1:5432
export LLMGW_DATABASE_URL="postgresql+asyncpg://llmgw:llmgw@localhost:5432/llmgw"
uv run alembic upgrade head   # creates or updates the schema; the app never does
uv run uvicorn --factory llm_gateway.main:create_app
```

The same requests then give the same answers, and the data survives a restart (checked against a local PostgreSQL 17: the requests above, a server restart, the usage read again, then the revocation). If the database is unreachable, requests get 503 `storage_unavailable`, and the logs name only the error's type and SQLSTATE.

Interactive API docs are at `http://127.0.0.1:8000/docs`.

## API

| Endpoint | Who | What |
|---|---|---|
| `POST /v1/admin/tenants` | deployment admin token (`X-Admin-Token`) | Create a tenant and its first admin key |
| `POST /v1/admin/keys` · `GET` · `DELETE /v1/admin/keys/{id}` | tenant `admin` | Create, list (never shows secrets) and revoke keys |
| `GET` · `PUT` · `DELETE /v1/admin/routing` | tenant `admin` | The tenant's routing rule |
| `POST /v1/chat` | `developer` | Routed, priced, audited chat completion |
| `GET /v1/audit?start=&end=&limit=&cursor=` | `viewer`, `admin` | Every attempt in a `[start, end)` window (max 366 days), oldest first, as `{"items": [...], "next_cursor": ...}`; `limit` 1-1000 (default 100). Rows in the same instant come back in an arbitrary but stable order. Pages never repeat a row, but a row is timestamped when its call starts and stored when it ends, so a walk can miss a slow call that finished after it passed that timestamp: for a complete export, use a window that ended longer ago than the provider timeout (`LLMGW_PROVIDER_TIMEOUT_S`, default 120 s) plus the routing lookup bound (5 s) plus the audit write timeout (5 s), as long as the provider, the routing store and the audit store stop when cancelled |
| `GET /v1/usage?start=&end=` | `viewer`, `admin` | Billed calls grouped by model, with totals |

Every error has the same shape: `{"error": {"code": "...", "message": "..."}}`. Codes a client may retry: 503 `storage_unavailable` (the database failed), 503 `routing_unavailable` (the tenant's routing rule could not be read within 5 s), 503 `pricing_unavailable`, 502 `provider_error` and 504 `provider_timeout`.

## Design decisions

**Only answered calls are billed.** A call's audit row starts as a failure and becomes billable only as the very last step, after the provider answered and the response was built. A failure anywhere before that (unknown model, missing price, provider error, a crash while building the response) is recorded with cost 0. An early version marked the call billable before building the response; a review reproduced a request that returned 500 but was billed in full, and that ordering is now pinned by a test. A call cut off by the provider timeout (504 `provider_timeout`) is recorded with cost 0 too, because the gateway never saw its usage. The provider may still have finished and charged it: the tenant is never billed for an answer it didn't get, and those provider-side charges are invisible to the gateway. The same holds for calls cancelled mid-flight (`cancelled`) and for connection drops or read timeouts after the request was sent (`provider_error`), so rows with those three codes are the ones to reconcile against the provider's own usage report. If an answer does arrive after the deadline fired, it is returned and billed, never reported as a free timeout.

**Provider errors are classified, never echoed.** When Anthropic says the request itself is invalid (HTTP 400/422), the caller gets 400 `provider_rejected_request`; anything else (rate limit, overload, 5xx, auth, network, an unparseable answer) is 502 `provider_error`. Neither is billed. Upstream error messages can quote the prompt, so only the exception's type name reaches a log line, and the gateway's errors are raised with no exception chained behind them, so an error tracker can't pick up the upstream text either. A refusal is an answer: it comes back with `stop_reason: "refusal"` and is billed for the tokens the provider charged.

**One audit row per chat attempt.** Every `/v1/chat` request that passes authentication and validation writes one row, in `finally`. Writing the row never masks the original error. If a row can't be written, it is logged with a reconciliation line (id, tenant, model, tokens and cost, no prompt), and an *answered* call **fails closed** (500 `audit_unavailable`, answer not returned). The only unaudited path is a clock that itself fails.

**The row survives cancellation, including the server's shutdown.** The write runs in its own task with its own 5 s deadline, and the request waits for it through two shields: anyio's, so a cancelled task group lets the row be stored before the request unwinds, and `asyncio.shield`, because uvicorn's shutdown timeout cancels request tasks natively, which goes through anyio's shield. That second case lost the row before; a test now cancels a request natively mid-write and checks the row is stored. The task's own outcome decides what the client hears: a write that finished counts as written however close to the deadline, and one that timed out was stopped inside its task before the client hears "not recorded". On shutdown the app waits for writes still running, including ones that start while it waits, before it closes the database. A write that outlives all of that is cancelled and logged as "may or may not be stored, check its id", so nobody re-adds a row that did land.

**PostgreSQL behaves exactly like memory.** The repository tests run on both backends with the same expectations. Text that is sorted or compared uses `COLLATE "C"`, so pages come back in Python's order (`"Zeta"` before `"alpha"`) rather than a locale's; a test turns the index and sorted aggregation off to prove the order comes from the `ORDER BY`, not from the query plan. Costs are unscaled `NUMERIC` and come back as exact `Decimal`. Timestamps are `TIMESTAMPTZ`. PostgreSQL text can't hold a NUL byte, so input that could carry one into a row (a tenant name, a chat `model`) is refused with 422 up front instead of failing as a 503 that a retry would never fix.

**Revoking the last admin key is one locking transaction.** "Is this the tenant's last active admin key?" and the revoke must happen together, or two admins revoking each other at the same moment both succeed and lock the tenant out. PostgreSQL locks the target key and the tenant's active admin keys with one `SELECT … FOR UPDATE` in a fixed order (by id), so concurrent revokes queue instead of deadlocking, then re-checks under the lock. A test revokes two admin keys concurrently, 20 times on fresh data: every round ends with exactly one revoked and one kept. `api_keys.tenant_id` has **no** foreign key on purpose: a tenant's first admin key is written before the tenant row, so a crash between the two leaves an orphan key that was never shown to anyone, rather than a tenant with no admin. Audit rows have no foreign keys either: they are the bill and must outlive what they point at.

**Storage failures are 503, and logged without data.** When the database is down or misbehaving, the client gets 503 `storage_unavailable`. The log line carries the exception's type name and PostgreSQL's SQLSTATE only: driver messages can carry row values (`DETAIL: Key (id)=(…)`) or the server address, and a traceback would chain the driver error back in. The database URL's password never appears in a body, a log line or a `repr`. The routing lookup in `/v1/chat` has its own 5 s deadline (503 `routing_unavailable`, audited), so a hung store can't hold a request until the client gives up.

**Prices are resolved by the call's date.** Each model has a history of prices with an `effective_from` date; a call is billed at the price in force on its own (UTC) date, so a price change mid-month bills each call correctly. One clock reading per request sets both the price date and the audit timestamp. Money is `Decimal` end to end, never `float`, rounded to a micro-dollar with `ROUND_HALF_UP`. A model with no price today is refused (503) **before** the provider is called.

**API keys: SHA-256, bound to a public prefix.** A key looks like `llmgw_<12-hex prefix>_<43-char secret>`. The prefix is public (it shows in lists and the audit trail); only `sha256("<prefix>:<secret>")` is stored, compared in constant time. SHA-256 rather than bcrypt because the secret is 256 random bits, not a human password, so a slow hash adds cost on every request and no security. Binding the prefix into the hash stops a stolen hash being moved to another key's row. The whole key is validated by a strict pattern before anything is hashed, so malformed input never reaches the crypto.

**Revocation is instant.** Keys are looked up on every request; there is no cache, so a revoked key fails on its very next request. A request already in flight when the key is revoked still completes. A key cache would need either a short TTL or a revocation broadcast. A tenant's last active admin key can't be revoked, so a tenant can't lock itself out.

**Fail closed on configuration problems, and say whose fault it is.** An unknown model is a 400 `unknown_model`. A routing rule that points at a model no longer in the catalog is a 400 `routing_rule_invalid`, so the developer knows the tenant's configuration is broken, not their request, and the audit row records the model the rule chose. A mandatory rule is never silently bypassed.

**Nothing secret leaves in an error.** Every API-key failure returns the same 401 (`invalid_api_key`), whatever went wrong. Validation errors (422) list field paths only. Pydantic's own error details include the raw input, which could be a prompt or a key, so they are never serialized. Provider failures are logged by exception type only, because upstream messages can echo the prompt.

**Bodies are size-limited before authentication.** FastAPI decodes a JSON body before it runs auth dependencies, so without a limit an anonymous caller could make the server buffer any amount. A pure-ASGI middleware refuses bodies over 1 MiB (413), by `Content-Length` without reading them, or by counting bytes as they stream.

## How it was built and tested

- **Test-first, task by task**, from a written plan ([docs/superpowers/plans/](docs/superpowers/plans/2026-11-17-phase-1-core.md)).
- **Mutation testing** on every task: the code is deliberately broken in 477 specific ways (accept revoked keys, bill failed calls, skip the secret check, drop a cancellation shield, revoke without the row lock, order pages by a locale, log the database password…) to prove the tests catch each one. On the current code 476 are caught; the remaining one is a documented equivalent mutant (a default value no code path can observe). The scripts and results are in [docs/mutation/](docs/mutation/README.md).
- **An independent adversarial review** of every security- or concurrency-relevant change, then a fix and a test for each finding. In Phase 1b the reviews found, among others, a deadlock between concurrent revokes, a driver error that leaked row values into the logs, and an audit row that was stored yet reported to the client as not recorded.
- **CI** on every push to `main` and every pull request: `ruff check`, `ruff format --check`, `mypy` (strict) and `pytest` with coverage, against a PostgreSQL 17 service container. CI sets `LLMGW_REQUIRE_POSTGRES=1`, so the run fails, rather than quietly skipping, if the database tests can't run.

```bash
uv run pytest              # 511 tests; the PostgreSQL ones need LLMGW_TEST_DATABASE_URL (a database named *_test)
uv run mypy                # strict
uv run ruff check . && uv run ruff format --check .
```

**One opt-in live test** sends a real request to Claude through the whole gateway and checks the answer, the token usage, the billed cost and the audit row. It costs real money (under $0.001 per run), so it is excluded by default, never runs in CI, and runs only with both variables set:

```bash
LLMGW_LIVE_TESTS=1 LLMGW_ANTHROPIC_API_KEY=sk-ant-... uv run pytest -m live
```

## Roadmap

- [x] **Phase 1a: core, in memory**: tenants, API keys, RBAC, revocation, routing rules, `/v1/chat`, audit, date-effective billing, fake provider
- [x] **Phase 1b: persistence and a real provider**: PostgreSQL + Alembic behind the same repository contracts, keyset pagination for `/v1/audit`, usage aggregated by the database, an atomic last-admin revoke, the Anthropic provider with a provider timeout, audit rows that survive shutdown, an opt-in live test
- [ ] **Phase 2: FinOps and operations**: quotas and budgets, SSE streaming, OpenTelemetry traces, Prometheus metrics, rate limiting
- [ ] **Phase 3: deployment**: Dockerfile, Docker Compose, Helm chart tested on `kind`

## Tech stack

Python 3.12 · FastAPI · Pydantic v2 · anyio · SQLAlchemy 2 (Core, async) · asyncpg · Alembic · PostgreSQL 17 · Anthropic Python SDK · pytest · uv · ruff · mypy (strict) · GitHub Actions.
