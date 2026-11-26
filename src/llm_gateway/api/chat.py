"""``POST /v1/chat``: route, price, call the provider, and audit every attempt.

Order matters: the model and its price are resolved *before* the provider is called,
so a call we couldn't bill is never made. Exactly one audit row is written per request
that passed auth and validation, after the outcome is known, shielded from cancellation.

Audit policy: if the row for an *answered* call can't be written, the request fails
closed (500 ``audit_unavailable``) and the log line carries what's needed to reconcile
the bill. On a request that already failed, an audit failure is logged and the
original error still reaches the client.
"""

import asyncio
import logging
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import UTC, date
from decimal import Decimal
from time import perf_counter
from typing import Annotated

import anyio
import anyio.lowlevel
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from llm_gateway.api.errors import STORAGE_ERRORS, ApiError, describe_error
from llm_gateway.audit.records import AuditRecord, AuditStatus
from llm_gateway.auth.deps import Principal, require_role
from llm_gateway.auth.keys import Role
from llm_gateway.billing.pricing import MICRO_USD, NoPriceError, cost
from llm_gateway.providers.base import ChatRequest, ChatResponse, ProviderRejectedRequest, Usage
from llm_gateway.routing.rules import RoutingRule, UnknownModelError, resolve_model
from llm_gateway.state import AppState, get_state

logger = logging.getLogger("llm_gateway.chat")
router = APIRouter(prefix="/v1", tags=["chat"])

ZERO_COST = Decimal(0).quantize(MICRO_USD)
AUDIT_WRITE_TIMEOUT_S = 5.0  # a hung audit store must not hold a cancelled request forever
# A hung routing store must not hold a request (and its connection) until the client
# gives up. It also bounds how late a row can land behind an audit export: see the README.
ROUTING_LOOKUP_TIMEOUT_S = 5.0
DRAIN_UNWIND_S = 1.0  # at shutdown, how long an abandoned write gets to unwind


class ChatResult(BaseModel):
    """The provider's answer plus what it cost."""

    provider: str
    model: str
    content: str
    usage: Usage
    stop_reason: str  # "refusal" means the model declined; the tokens are still billed
    cost_usd: str


@dataclass
class _Outcome:
    """What the audit row will say. It starts as a failure and only the last step of a
    fully successful call turns it into "ok", so nothing half-done is ever billed."""

    provider: str = ""
    model: str = ""
    usage: Usage = field(default_factory=lambda: Usage(input_tokens=0, output_tokens=0))
    cost_usd: Decimal = ZERO_COST
    status: AuditStatus = "error"
    error_code: str | None = "internal_error"


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, ApiError):
        return exc.code
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, STORAGE_ERRORS):
        return "storage_unavailable"  # the same code the client gets (see errors.py)
    return "internal_error"


@router.post("/chat")
async def chat(
    body: ChatRequest,
    state: Annotated[AppState, Depends(get_state)],
    caller: Annotated[Principal, Depends(require_role(Role.DEVELOPER))],
) -> ChatResult:
    # Before the try: without a valid timestamp there is no row to write. A clock that
    # raises or is naive is a 500 with no audit row; that is the one unaudited path.
    reading = state.clock()  # one timestamp for routing, pricing and the audit row
    if reading.tzinfo is None:
        raise RuntimeError("the clock must return timezone-aware datetimes")
    now = reading.astimezone(UTC)  # rows are stored and priced on the UTC calendar
    started = perf_counter()
    outcome = _Outcome(model=body.model or state.settings.default_model)
    failure: BaseException | None = None
    try:
        return await _answer(body, state, caller, now.date(), outcome)
    except BaseException as exc:
        failure = exc
        outcome.error_code = _error_code(exc)
        raise
    finally:
        record = AuditRecord(
            id=uuid.uuid4().hex,
            tenant_id=caller.tenant_id,
            key_id=caller.key_id,
            key_prefix=caller.key_prefix,
            provider=outcome.provider,
            model=outcome.model,
            input_tokens=outcome.usage.input_tokens,
            output_tokens=outcome.usage.output_tokens,
            cost_usd=outcome.cost_usd,
            status=outcome.status,
            error_code=outcome.error_code,
            latency_ms=int((perf_counter() - started) * 1000),
            created_at=now,
        )
        written = await _write_audit(state, record)
        if not written and failure is None:
            # Fail closed: never hand out an answer the bill doesn't know about.
            raise ApiError(500, "audit_unavailable", "the request could not be recorded")


class _AuditWriteTimedOut(Exception):
    """The write's own deadline fired (not a TimeoutError the store raised itself)."""


async def _bounded_add(state: AppState, record: AuditRecord) -> None:
    # The deadline lives in the write task itself, so it holds even after the caller
    # stopped waiting (native cancel), and the task's own outcome is the only verdict:
    # a write that finished is "written", however close to the deadline.
    timeout = asyncio.timeout(AUDIT_WRITE_TIMEOUT_S)
    try:
        async with timeout:
            await state.audit.add(record)
    except TimeoutError:
        if timeout.expired():
            raise _AuditWriteTimedOut from None
        raise


async def _write_audit(state: AppState, record: AuditRecord) -> bool:
    """Write the row; returns whether it was stored. Raises only ``CancelledError``.

    The write runs in its own task, bounded by ``AUDIT_WRITE_TIMEOUT_S`` and held in
    ``state.pending_writes``:
    - anyio cancellation (a cancelled task group) is held off by the shielded scope, so
      the row is stored before the request unwinds;
    - a native ``task.cancel()`` (uvicorn's graceful-shutdown timeout) goes through any
      anyio shield, but only interrupts *our* wait: ``asyncio.shield`` keeps the write
      task running (still bounded), and the lifespan waits for it before closing storage.
    A write that times out is cancelled inside its task, so the caller is told "not
    recorded" only once the write has stopped."""
    # Named after the row, so a write abandoned at shutdown can still be reconciled.
    write = asyncio.create_task(_bounded_add(state, record), name=_reconcile(record))
    state.pending_writes.add(write)
    # Registered before asyncio.shield's own callback: an outcome is logged before this
    # function resumes, and also when nobody awaits the task any more.
    write.add_done_callback(lambda task: _write_done(state, task, record))
    try:
        with anyio.CancelScope(shield=True):  # no deadline here: the write has its own
            await asyncio.shield(write)
    except asyncio.CancelledError:
        raise  # native cancel: the write goes on in its task (see the docstring)
    except Exception:
        return False  # logged by _write_done
    return True


# Writes the shutdown drain cancelled: it logs them itself, with its own wording.
_abandoned: "weakref.WeakSet[asyncio.Task[None]]" = weakref.WeakSet()


async def drain_audit_writes(state: AppState) -> None:
    """At shutdown, before storage closes: wait for the writes still running, including
    ones that start while it waits (requests still unwinding). Each write ends itself
    within ``AUDIT_WRITE_TIMEOUT_S``, so the wait is that plus ``DRAIN_UNWIND_S`` in all;
    a write still running then ignored its own deadline, and is cancelled and logged with
    its reconciliation line."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + AUDIT_WRITE_TIMEOUT_S + DRAIN_UNWIND_S
    while state.pending_writes and (remaining := deadline - loop.time()) > 0:
        await asyncio.wait(set(state.pending_writes), timeout=remaining)
    unfinished = set(state.pending_writes)
    for task in unfinished:
        _abandoned.add(task)
        logger.error(
            "audit write unfinished at shutdown, cancelled; the row may or may not be "
            "stored, check its id before adding it: %s",
            task.get_name(),
        )
        task.cancel()
    if unfinished:
        # Let them unwind before storage closes; bounded, a write may ignore its cancel.
        await asyncio.wait(unfinished, timeout=DRAIN_UNWIND_S)


def _write_done(state: AppState, task: "asyncio.Task[None]", record: AuditRecord) -> None:
    state.pending_writes.discard(task)
    if task in _abandoned:
        return  # the drain logged it, whatever the task did with the cancel
    if task.cancelled():  # e.g. the event loop's teardown cancelled it
        logger.error(
            "audit write cancelled; the row may or may not be stored: %s", _reconcile(record)
        )
        return
    exc = task.exception()
    if isinstance(exc, _AuditWriteTimedOut):
        logger.error("audit write timed out: %s", _reconcile(record))
    elif exc is not None:
        # No traceback: it would chain the driver error, whose text carries row values.
        logger.error("audit write failed (%s): %s", describe_error(exc), _reconcile(record))


def _reconcile(record: AuditRecord) -> str:
    # Enough to rebuild the bill by hand; no prompt content, no secrets.
    return (
        f"id={record.id} tenant={record.tenant_id} key={record.key_prefix} "
        f"model={record.model} status={record.status} code={record.error_code} "
        f"in={record.input_tokens} out={record.output_tokens} cost={record.cost_usd}"
    )


async def _answer(
    body: ChatRequest, state: AppState, caller: Principal, today: date, outcome: _Outcome
) -> ChatResult:
    rule: RoutingRule | None = None
    lookup_error: Exception | None = None
    with anyio.move_on_after(ROUTING_LOOKUP_TIMEOUT_S) as lookup:
        try:
            rule = await state.routing.get(caller.tenant_id)
        except Exception as exc:
            lookup_error = exc
    # As for the provider below: an outer cancellation the store turned into an error
    # must not hide behind it.
    await anyio.lowlevel.checkpoint_if_cancelled()
    if lookup.cancel_called:
        # Our deadline fired: whatever the store then did (returned a rule anyway, or turned
        # the cancellation into an error), its answer is not trusted. A TimeoutError the
        # store raised on its own is a storage error instead (503 storage_unavailable).
        logger.warning("routing lookup timed out after %g s", ROUTING_LOOKUP_TIMEOUT_S)
        raise ApiError(503, "routing_unavailable", "the routing rules could not be read in time")
    if lookup_error is not None:
        raise lookup_error
    try:
        provider_name, model = resolve_model(
            rule, body.model, state.settings.default_model, state.catalog
        )
    except UnknownModelError as exc:
        outcome.model = exc.model
        if exc.from_rule:
            raise ApiError(
                400,
                "routing_rule_invalid",
                "this tenant's routing rule names a model that is no longer available",
            ) from None
        raise ApiError(400, "unknown_model", "model is not available") from None
    outcome.model = model

    provider = state.providers.get(provider_name)
    if provider is None:  # catalog names a provider this deployment doesn't run
        raise ApiError(400, "unknown_model", "model is not available")

    try:
        price = state.prices.price_for(model, today)
    except NoPriceError:
        raise ApiError(503, "pricing_unavailable", "this model has no price today") from None

    outcome.provider = provider_name
    timeout_s = state.settings.provider_timeout_s
    answered = False
    error: type[Exception] | None = None  # the type only: its text may echo the prompt
    try:
        # Our own deadline, told apart from a TimeoutError the provider raises itself.
        with anyio.move_on_after(timeout_s) as deadline:
            raw = await provider.chat(body, model)
            # Re-validate: a buggy provider must not bill negative tokens or return junk.
            answer = ChatResponse.model_validate(raw.model_dump())
            answered = True
    except Exception as exc:
        error = type(exc)
    # A provider that turned an *outer* cancellation (client gone, shutdown) into an
    # ordinary error must not hide it: re-raise it here, so it is audited as "cancelled".
    await anyio.lowlevel.checkpoint_if_cancelled()
    # Each ApiError is raised outside the except block, so the provider's exception (and
    # whatever upstream text it holds) is not attached as __context__.
    if not answered and deadline.cancel_called:
        # The deadline fired, whether the call then ended in a cancellation or in some
        # other error the cancellation caused. Not billed: we never saw the usage. The
        # provider may still have completed and charged the call; rows with this code
        # are the ones to reconcile against its own usage report.
        logger.warning(
            "provider %s timed out for model %s after %g s", provider_name, model, timeout_s
        )
        raise ApiError(504, "provider_timeout", "the model provider did not answer in time")
    if error is not None and issubclass(error, ProviderRejectedRequest):
        # The provider says the request itself is invalid: the caller can fix it, so 400.
        logger.warning(
            "provider %s rejected a request for model %s: %s", provider_name, model, error.__name__
        )
        raise ApiError(400, "provider_rejected_request", "the model provider rejected the request")
    if error is not None:
        logger.warning("provider %s failed for model %s: %s", provider_name, model, error.__name__)
        raise ApiError(502, "provider_error", "the model provider failed to answer")

    amount = cost(answer.usage, price)
    result = ChatResult(
        provider=answer.provider,
        model=answer.model,
        content=answer.content,
        usage=answer.usage,
        stop_reason=answer.stop_reason,
        cost_usd=str(amount),
    )
    # Last step, after everything that could fail: only now is the call billable.
    outcome.usage, outcome.cost_usd = answer.usage, amount
    outcome.status, outcome.error_code = "ok", None
    return result
