# ==============================================================================
# PURPOSE: The single execution pipeline for every AI provider call in EVE.
#
# WHY THIS SHAPE:
#   The runtime OWNS invocation rather than wrapping it. A context manager could
#   observe a call but never retry it, time it out, or skip it — which rules out
#   retry, timeout, caching, model routing and provider fallback. Passing the
#   provider call in as `invoke` keeps all of those available as future edits to
#   ai_execute() alone, with no change to any business logic.
#
# PROVIDER-AGNOSTIC:
#   Everything here is neutral except PRICING. Adding OpenAI/Anthropic/OCR means
#   a pricing entry plus a thin invoke+extract pair — not a new pipeline.
#
# NOT BUILT YET (deliberate — see the marked insertion points below):
#   caching, model routing, fallback providers, prompt versioning, A/B testing.
#   The shape admits them; none are speculatively implemented.
# ==============================================================================

from __future__ import annotations

import asyncio
import datetime
import threading
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_UP
from typing import Any, Awaitable, Callable, Optional, Tuple

from app.config import settings

logger = logging.getLogger("eve.core.ai_runtime")


# ---------------------------------------------------------------------------
# Pricing — the ONLY provider-specific concern in this module.
# USD per 1,000,000 tokens. Keep in code (version-controlled, auditable, no
# admin UI needed); promote to a table only when prices must change without a
# deploy.
# ---------------------------------------------------------------------------
PRICING: dict[Tuple[str, str], Tuple[Decimal, Decimal, Decimal]] = {
    # (provider, model): (input_per_mtok, output_per_mtok, cached_input_per_mtok)
    #
    # Rates are the published paid-tier prices at ai.google.dev/gemini-api/docs/pricing.
    #
    # gemini-3.6-flash is EVE's current model. Its price RISES on 2027-01-01 to
    # $1.50 / $7.50 — see PRICING_2027 below. That is a 2x step, so anything that
    # reasons about margin must model both.
    ("google", "gemini-3.6-flash"):      (Decimal("0.75"), Decimal("3.75"), Decimal("0.075")),
    ("google", "gemini-3.5-flash"):      (Decimal("1.50"), Decimal("9.00"), Decimal("0.15")),
    ("google", "gemini-3.1-flash-lite"): (Decimal("0.10"), Decimal("0.40"), Decimal("0.025")),
    # Retired 2026-10-16, kept ONLY so historical AIUsageLog rows written before
    # the migration still cost out correctly in reports. Do not call these.
    ("google", "gemini-2.5-flash"):      (Decimal("0.30"), Decimal("2.50"), Decimal("0.075")),
    ("google", "gemini-2.5-flash-lite"): (Decimal("0.10"), Decimal("0.40"), Decimal("0.025")),
    ("google", "gemini-2.5-pro"):        (Decimal("1.25"), Decimal("10.00"), Decimal("0.31")),
    ("google", "gemini-2.0-flash"):      (Decimal("0.10"), Decimal("0.40"), Decimal("0.025")),
}

# Announced price change effective 2027-01-01. Held separately rather than
# swapped in on the date, because billing history must keep costing out at the
# rate that actually applied when the call was made.
PRICING_2027: dict[Tuple[str, str], Tuple[Decimal, Decimal, Decimal]] = {
    ("google", "gemini-3.6-flash"): (Decimal("1.50"), Decimal("7.50"), Decimal("0.15")),
}

# An unknown model must NOT cost zero. Silent $0 for a model someone added last
# week is precisely how a surprise bill happens — so price it pessimistically
# and shout about it.
FALLBACK_PRICE = (Decimal("2.00"), Decimal("15.00"), Decimal("0.50"))


class AIBudgetExceededError(Exception):
    """Raised when a call is refused by the kill switch or the spend cap."""
    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason  # "kill_switch" | "daily_cap"


@dataclass
class AIRequest:
    """Provider-neutral description of one AI call."""
    provider: str
    model: str
    feature: str
    prompt: str = ""
    timeout: float = 30.0
    retries: int = 3
    # Escape hatch so callers never need this dataclass widened for one-offs.
    metadata: dict = field(default_factory=dict)
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


@dataclass
class AIResult:
    raw: Any
    usage: Usage
    cost_usd: Decimal
    latency_ms: int
    retry_count: int = 0
    cache_hit: bool = False
    status: str = "success"


def estimate_cost(provider: str, model: str, usage: Usage) -> Decimal:
    """Cost in USD for a completed call, computed at write time."""
    key = (provider, model)
    price = (PRICING_2027.get(key) if datetime.datetime.now(datetime.timezone.utc).date() >= datetime.date(2027, 1, 1) else None) or PRICING.get(key)
    if price is None:
        logger.warning(
            f"No pricing for {provider}/{model} — charging fallback rate. "
            f"Add it to PRICING in ai_runtime.py."
        )
        price = FALLBACK_PRICE

    input_rate, output_rate, cached_rate = price
    million = Decimal("1000000")
    # Usage.input_tokens excludes cached tokens; the Gemini adapter normalizes this.
    return (
        (Decimal(usage.input_tokens) * input_rate / million)
        + (Decimal(usage.output_tokens) * output_rate / million)
        + (Decimal(usage.cached_tokens) * cached_rate / million)
    ).quantize(Decimal("0.000001"))


# ---------------------------------------------------------------------------
# Budget enforcement
# ---------------------------------------------------------------------------

def _today_start():
    import datetime
    now = datetime.datetime.utcnow()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


_local_budget_lock = threading.Lock()
_BUDGET_LOCK_ID = 742650381  # stable PostgreSQL transaction advisory lock


def _month_start():
    return _today_start().replace(day=1)


def get_global_daily_spend() -> Optional[Decimal]:
    """Includes pending/uncertain reservations; unknown spend is never zero."""
    try:
        from app.database import SessionLocal
        from app.models.ai_usage import AIUsageLog
        from sqlalchemy import func
        with SessionLocal() as db:
            total = db.query(func.coalesce(func.sum(AIUsageLog.cost_usd), 0)).filter(
                AIUsageLog.created_at >= _today_start()
            ).scalar()
            return Decimal(str(total or 0))
    except Exception:
        logger.exception("Could not determine daily AI spend")
        return None


def check_budget(req: AIRequest) -> None:
    """Compatibility read-only preflight. Provider calls must use reserve_budget."""
    if settings.AI_KILL_SWITCH:
        raise AIBudgetExceededError("AI processing is currently disabled.", reason="kill_switch")
    spend = get_global_daily_spend()
    cap = Decimal(str(settings.AI_DAILY_CAP_USD))
    if spend is None or (cap > 0 and spend >= cap):
        raise AIBudgetExceededError("AI processing is paused while usage is verified.", reason="daily_cap")


def reservation_cost(req: AIRequest) -> Decimal:
    # UTF-8 bytes are a deliberately conservative token estimate for text.
    # The adapter adds system instructions and tool/schema declarations. Allow
    # extra framing and reasoning headroom; actual provider bills can differ.
    input_estimate = len(req.prompt.encode("utf-8")) + int(req.metadata.get("context_bytes", 0)) + 1024
    output_estimate = settings.AI_MAX_OUTPUT_TOKENS * 2
    estimate = estimate_cost(req.provider, req.model, Usage(input_estimate, output_estimate))
    return max(estimate, Decimal(str(settings.AI_MIN_CALL_RESERVATION_USD))).quantize(
        Decimal("0.000001"), rounding=ROUND_UP
    )


def reserve_budget(req: AIRequest) -> None:
    """Atomically reserve estimated spend across workers before provider I/O.

    Uses an existing AIUsageLog row, so deployment needs no new table. A crash
    leaves its reservation charged for the day/month rather than allowing free
    retries. SQLite is supported only for single-process local testing.
    """
    if settings.AI_KILL_SWITCH:
        _record_blocked(req, "blocked_kill")
        raise AIBudgetExceededError("AI processing is currently disabled.", reason="kill_switch")
    try:
        from app.database import SessionLocal
        from app.models.ai_usage import AIUsageLog
        from app.core.telemetry import get_telemetry
        from app.core.ai_budget import daily_cap_for_org
        from sqlalchemy import func, text

        ctx = get_telemetry()
        org_id = ctx.get("organization_id")
        amount = reservation_cost(req)
        with _local_budget_lock, SessionLocal() as db:
            dialect = db.get_bind().dialect.name
            if dialect == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BUDGET_LOCK_ID})
            elif settings.is_production or dialect != "sqlite":
                raise RuntimeError("AI budget requires PostgreSQL in production")

            def spent_since(start, org=None):
                query = db.query(func.coalesce(func.sum(AIUsageLog.cost_usd), 0)).filter(
                    AIUsageLog.created_at >= start
                )
                if org is not None:
                    query = query.filter(AIUsageLog.organization_id == org)
                return Decimal(str(query.scalar() or 0))

            limits = [
                (Decimal(str(settings.AI_DAILY_CAP_USD)), _today_start(), None),
                (Decimal(str(settings.AI_MONTHLY_CAP_USD)), _month_start(), None),
            ]
            if org_id is not None:
                limits.append((Decimal(str(daily_cap_for_org(db, org_id))), _today_start(), org_id))
            for cap, start, org in limits:
                if cap > 0 and spent_since(start, org) + amount > cap:
                    raise AIBudgetExceededError("AI usage limit reached. Try again later.", reason="budget_cap")

            row_id = uuid.uuid4()
            db.add(AIUsageLog(
                id=row_id, organization_id=org_id, user_id=ctx.get("user_id"),
                feature=req.feature, provider=req.provider, model=req.model,
                cost_usd=amount, status="reserved", request_id=req.request_id,
            ))
            db.commit()
            req.metadata["_reservation_id"] = row_id
    except AIBudgetExceededError:
        _record_blocked(req, "blocked_quota")
        raise
    except Exception as exc:
        logger.exception("AI budget reservation failed")
        raise AIBudgetExceededError("AI processing is paused while usage is verified.", reason="budget_unavailable") from exc


def _record_blocked(req: AIRequest, status: str) -> None:
    """Refusals are logged too — a silent block is an invisible outage."""
    record_usage(
        req,
        AIResult(raw=None, usage=Usage(), cost_usd=Decimal("0"),
                 latency_ms=0, status=status),
    )


# ---------------------------------------------------------------------------
# Usage recording
# ---------------------------------------------------------------------------

def record_usage(req: AIRequest, result: AIResult) -> None:
    """
    Settle a reserved row, or append non-provider telemetry. If settlement fails,
    the existing reservation remains charged conservatively.
    Scope (org/user) is read from the existing telemetry ContextVar, so callers
    do not thread organization_id through their signatures.
    """
    try:
        from app.database import SessionLocal
        from app.models.ai_usage import AIUsageLog
        from app.core.telemetry import get_telemetry, record_tokens

        ctx = get_telemetry()
        org_id = ctx.get("organization_id")
        user_id = ctx.get("user_id")
        feature = req.feature or ctx.get("feature") or "unknown"

        db = SessionLocal()
        try:
            reservation_id = req.metadata.pop("_reservation_id", None)
            row = db.get(AIUsageLog, reservation_id) if reservation_id else None
            if reservation_id and row is None:
                raise RuntimeError("AI reservation missing during settlement")
            cost = result.cost_usd
            status = result.status
            # For failed/cancelled calls or missing usage, billing is uncertain.
            # Retain the reserved amount instead of reporting a false zero.
            if row is not None and (status != "success" or not (
                result.usage.input_tokens or result.usage.output_tokens or result.usage.cached_tokens
            )):
                cost = max(cost, Decimal(str(row.cost_usd)))
                if status == "success":
                    status = "usage_unknown"
            if row is None:
                row = AIUsageLog(
                    organization_id=org_id, user_id=user_id, feature=feature,
                    provider=req.provider, model=req.model, request_id=req.request_id,
                )
                db.add(row)
            row.input_tokens = result.usage.input_tokens
            row.output_tokens = result.usage.output_tokens
            row.cached_tokens = result.usage.cached_tokens
            row.latency_ms = result.latency_ms
            row.cost_usd = cost
            row.status = status
            row.error_code = status if status != "success" else None
            row.retry_count = result.retry_count
            row.cache_hit = result.cache_hit
            db.commit()
        finally:
            db.close()

        # Keep the existing in-request telemetry working — the agent response
        # schemas and /observability routes still read from it.
        record_tokens(
            result.usage.input_tokens + result.usage.cached_tokens,
            result.usage.output_tokens,
            float(cost),
            agent_name=req.metadata.get("agent_name"),
        )
    except Exception as e:
        logger.error(f"Failed to record AI usage (continuing anyway): {e}")


# ---------------------------------------------------------------------------
# The execution pipeline
# ---------------------------------------------------------------------------

async def ai_execute(
    req: AIRequest,
    invoke: Callable[[], Awaitable[Any]],
    extract_usage: Callable[[Any], Usage],
    is_fatal: Optional[Callable[[Exception], bool]] = None,
) -> AIResult:
    """
    Execute one AI call with budget enforcement, retry, timeout and accounting.

    invoke:         async callable performing the provider request
    extract_usage:  provider-specific mapping from raw response -> Usage
    is_fatal:       optional predicate; True means do not retry (bad key, quota)
    """
    # → prompt versioning / A/B prompt selection goes here
    # → inbound safety filtering goes here
    # → model routing goes here (choose req.model before the budget check)

    # → cache lookup goes here: on hit, record_usage(cache_hit=True) and return
    #   without ever calling invoke()

    started = time.time()
    attempts = max(1, min(req.retries, settings.AI_MAX_RETRIES))
    backoff = 1.0
    last_error: Optional[Exception] = None

    for attempt in range(attempts):
        reserve_budget(req)
        try:
            raw = await asyncio.wait_for(invoke(), timeout=req.timeout)
            usage = extract_usage(raw)
            result = AIResult(
                raw=raw,
                usage=usage,
                cost_usd=estimate_cost(req.provider, req.model, usage),
                latency_ms=int((time.time() - started) * 1000),
                retry_count=attempt,
                status="success",
            )
            # → outbound safety filtering goes here
            # → cache write goes here
            record_usage(req, result)
            return result

        except asyncio.CancelledError:
            record_usage(req, AIResult(None, Usage(), Decimal("0"), 0, attempt, status="cancelled"))
            raise
        except Exception as e:
            last_error = e
            status = "timeout" if isinstance(e, asyncio.TimeoutError) else "error"
            record_usage(req, AIResult(None, Usage(), Decimal("0"),
                                       int((time.time() - started) * 1000), attempt, status=status))
            logger.warning("[%s] provider call failed (%s)", req.feature, type(e).__name__)
            # A timeout can still be billed remotely. Do not retry it.
            if isinstance(e, asyncio.TimeoutError) or (is_fatal and is_fatal(e)):
                break
            if attempt < attempts - 1:
                await asyncio.sleep(backoff)
                backoff *= 2.0

    raise last_error if last_error else RuntimeError("AI call failed with no error captured")
