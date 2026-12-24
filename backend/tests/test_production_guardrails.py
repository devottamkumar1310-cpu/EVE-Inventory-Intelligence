"""Offline regression tests. No credentials, provider requests, or cloud database."""
import asyncio
import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import database
from app.config import settings
from app.core import ai_runtime as runtime
from app.models.ai_usage import AIUsageLog
from app.models.billing import StripeWebhookEvent
from app.services.billing.stripe_service import claim_webhook_event, close_webhook_event
from app.services.gemini_service import _extract_gemini_usage
import app.models  # register relationship models


@pytest.fixture
def sessions(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    # Only the tables used by these offline tests are required.
    for table in ("organizations", "profiles", "ai_usage_logs", "stripe_webhook_events"):
        database.Base.metadata.tables[table].create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(settings, "ENV", "testing")
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    monkeypatch.setattr(settings, "AI_DAILY_CAP_USD", 0.1)
    monkeypatch.setattr(settings, "AI_MONTHLY_CAP_USD", 1.0)
    monkeypatch.setattr(settings, "AI_MIN_CALL_RESERVATION_USD", 0.02)
    monkeypatch.setattr(settings, "AI_MAX_OUTPUT_TOKENS", 100)
    monkeypatch.setattr(settings, "AI_KILL_SWITCH", False)
    yield factory
    engine.dispose()


def request():
    return runtime.AIRequest("google", "gemini-3.6-flash", "regression", prompt="Test")


def test_token_usage_includes_thoughts_and_avoids_double_counting_cache():
    usage = _extract_gemini_usage(SimpleNamespace(usage_metadata=SimpleNamespace(
        prompt_token_count=1000, cached_content_token_count=400,
        tool_use_prompt_token_count=20, candidates_token_count=100, thoughts_token_count=50,
    )))
    assert (usage.input_tokens, usage.cached_tokens, usage.output_tokens) == (620, 400, 150)


def test_reservations_count_immediately_and_settle(sessions, monkeypatch):
    monkeypatch.setattr(settings, "AI_DAILY_CAP_USD", 0.025)
    first, second = request(), request()
    runtime.reserve_budget(first)
    assert runtime.get_global_daily_spend() == Decimal("0.020000")
    with pytest.raises(runtime.AIBudgetExceededError):
        runtime.reserve_budget(second)
    usage = runtime.Usage(input_tokens=1000, output_tokens=100)
    runtime.record_usage(first, runtime.AIResult(None, usage, Decimal("0.005"), 1))
    assert runtime.get_global_daily_spend() == Decimal("0.005000")
    runtime.reserve_budget(second)
    assert runtime.get_global_daily_spend() == Decimal("0.025000")


def test_uncertain_timeout_keeps_reservation_and_is_not_retried(sessions, monkeypatch):
    monkeypatch.setattr(settings, "AI_MAX_RETRIES", 3)
    calls = 0
    async def invoke():
        nonlocal calls
        calls += 1
        raise asyncio.TimeoutError()
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(runtime.ai_execute(request(), invoke, lambda x: runtime.Usage()))
    assert calls == 1
    with sessions() as db:
        row = db.query(AIUsageLog).one()
        assert row.status == "timeout"
        assert row.cost_usd == Decimal("0.020000")


def test_monthly_cap_blocks_even_when_daily_cap_has_room(sessions, monkeypatch):
    monkeypatch.setattr(settings, "AI_MONTHLY_CAP_USD", 0.025)
    runtime.reserve_budget(request())
    with pytest.raises(runtime.AIBudgetExceededError):
        runtime.reserve_budget(request())


def test_kill_switch_prevents_provider_invocation(sessions, monkeypatch):
    monkeypatch.setattr(settings, "AI_KILL_SWITCH", True)
    async def invoke():
        pytest.fail("Provider must not be invoked")
    with pytest.raises(runtime.AIBudgetExceededError):
        asyncio.run(runtime.ai_execute(request(), invoke, lambda x: runtime.Usage()))


def test_missing_usage_table_fails_closed(sessions):
    AIUsageLog.__table__.drop(sessions.kw["bind"])
    assert runtime.get_global_daily_spend() is None
    with pytest.raises(runtime.AIBudgetExceededError):
        runtime.reserve_budget(request())


def test_stripe_failed_event_can_retry_but_processed_event_is_duplicate(sessions):
    with sessions() as db:
        db.add(StripeWebhookEvent(stripe_event_id="evt_test", event_type="test",
                                  status="failed", received_at=dt.datetime.now(dt.timezone.utc)))
        db.commit()
        record = claim_webhook_event(db, "evt_test", "test")
        assert record is not None and record.status == "received"
        close_webhook_event(db, record, "processed")
    with sessions() as db:
        assert claim_webhook_event(db, "evt_test", "test") is None
        assert db.query(StripeWebhookEvent).count() == 1


def test_stripe_new_event_can_be_retried_after_rollback(sessions):
    with sessions() as db:
        assert claim_webhook_event(db, "evt_new", "test") is not None
        db.rollback()
    with sessions() as db:
        record = claim_webhook_event(db, "evt_new", "test")
        assert record is not None
        close_webhook_event(db, record, "processed")


def test_missing_gemini_usage_is_unknown_not_fabricated():
    assert _extract_gemini_usage(SimpleNamespace()) == runtime.Usage()


def test_production_without_key_does_not_enter_mock_mode(monkeypatch):
    from app.services.gemini_service import GeminiService
    monkeypatch.setattr(settings, "ENV", "production")
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_MOCK_MODE", True)
    client = GeminiService()
    assert client.mock_mode is False
    assert client.client is None


def test_rate_limits_are_independent_per_dependency(monkeypatch):
    from app.core.rate_limiter import rate_limit
    from fastapi import HTTPException
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    a, b = rate_limit(1, 60), rate_limit(1, 60)
    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    async def run():
        await a(req)
        await b(req)
        with pytest.raises(HTTPException) as exc:
            await a(req)
        assert exc.value.status_code == 429
        assert exc.value.headers["Retry-After"]
    asyncio.run(run())


def test_sdk_config_disables_automatic_paid_continuation():
    from app.services.gemini_service import GeminiService
    config = GeminiService._generation_config(max_output_tokens=123)
    assert config.max_output_tokens == 123
    if hasattr(config, "automatic_continuation"):
        assert config.automatic_continuation is False
