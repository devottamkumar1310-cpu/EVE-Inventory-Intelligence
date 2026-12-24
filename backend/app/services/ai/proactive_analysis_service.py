import logging
import uuid
import asyncio
import datetime
from collections import Counter
from sqlalchemy.orm import Session
from app.database import SessionLocal
from sqlalchemy import text
from app.models.organization import Organization
from app.models.recommendation_trace import RecommendationTrace

logger = logging.getLogger("eve.services.ai.proactive_analysis")

# A founder's first AI run must never surface a provider stack trace, an
# SQLAlchemy repr or a raw HTTP body. Those read as "this product is broken"
# even when the cause is transient, and this text lands during the first two
# minutes of a trial. Every message says the same three things: what happened,
# that their inventory data is safe, and what to do next.
_GENERIC_FAILURE = (
    "EVE couldn't finish analysing your data. Your inventory numbers are "
    "unaffected — try running the analysis again."
)


def _friendly_error(exc: Exception) -> str:
    """Maps an exception to merchant-readable text. The raw error stays in logs."""
    try:
        from app.core.ai_runtime import AIBudgetExceededError
        if isinstance(exc, AIBudgetExceededError):
            if getattr(exc, "reason", "") == "daily_cap":
                return (
                    "EVE has reached today's analysis limit. Your upload is saved "
                    "and your inventory numbers are ready — analysis resumes tomorrow."
                )
            return (
                "AI analysis is paused at the moment. Your upload is saved and your "
                "inventory numbers are unaffected."
            )
    except Exception:  # pragma: no cover - import guard only
        pass

    name = type(exc).__name__.lower()
    text = str(exc).lower()

    if "timeout" in name or "timeout" in text or "timed out" in text:
        return (
            "The analysis took too long and stopped. Your inventory numbers are "
            "unaffected — try running it again."
        )
    if "connection" in name or "network" in name or "unavailable" in text:
        return (
            "EVE couldn't reach the analysis service. Your upload is saved — "
            "try again in a moment."
        )
    return _GENERIC_FAILURE


class ProactiveAnalysisService:
    @staticmethod
    def _update_status(
        db: Session,
        org_id: uuid.UUID,
        status: str,
        step: int,
        error: str = None,
        rec_count: int = 0,
        primary_type: str = None,
    ):
        org = db.query(Organization).filter(Organization.id == org_id).first()
        if org:
            org.analysis_status = {
                "status": status,
                "step": step,
                "error": error,
                "recommendations_count": rec_count,
                # Dominant recommendation_type of this run, so the client can send
                # the user to the surface where the result is actionable rather
                # than to the audit trail. None when the run produced nothing.
                "primary_type": primary_type,
            }
            db.commit()

    @staticmethod
    async def generate_baseline_recommendations_async(org_id: uuid.UUID, user_id: uuid.UUID = None):
        """
        Background task to perform initial business intelligence analysis.
        To be used with FastAPI BackgroundTasks which natively supports async functions.
        """
        logger.info(f"[PROACTIVE ANALYSIS] Starting background analysis for Org {org_id}")
        
        db = SessionLocal()
        try:
            ProactiveAnalysisService._update_status(db, org_id, "in_progress", 1)
            # The baseline is intentionally deterministic. Gemini is reserved
            # for explicit chat/analysis, rather than automatically billed on uploads.
            # Import lazily to avoid the inventory route's existing service import cycle.
            from app.routes.inventory import get_inventory_alerts

            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": f"eve-alerts:{org_id}"})

            alerts = get_inventory_alerts(db=db, token_context={"organization_id": org_id})
            existing = db.query(RecommendationTrace).filter(
                RecommendationTrace.organization_id == org_id,
                RecommendationTrace.source_agent == "InventoryRules",
            ).order_by(RecommendationTrace.created_at.desc()).limit(2000).all()
            latest = {}
            for trace in existing:
                if trace.related_skus:
                    latest.setdefault((trace.recommendation_type, trace.related_skus[0]), trace)
            generated_types = []
            for kind, rows in (("low_stock", alerts.get("low_stock", [])),
                               ("dead_stock", alerts.get("dead_stock", []))):
                for row in rows[:100]:
                    sku = row["sku"]
                    if kind == "low_stock":
                        qty = row.get("recommended_order_qty", 0)
                        if qty <= 0:
                            continue
                        metrics = {key: row.get(key) for key in
                                   ("stock_on_hand", "avg_daily_sales", "lead_time_days", "reorder_point",
                                    "recommended_order_qty", "revenue_at_risk", "sales_history_days")}
                        action = f"Review purchasing {qty} units of {sku}."
                        impact = row.get("revenue_at_risk")
                        rule = "Net inventory coverage requirement; lead-time exposure is not guaranteed lost sales."
                        confidence = 0.50 if (row.get("sales_history_days") or 0) >= 30 else 0.25
                    else:
                        metrics = {key: row.get(key) for key in
                                   ("stock_on_hand", "estimated_value", "days_since_last_sale", "unit_cost_known")}
                        action = f"Review a clearance or transfer scenario for {sku}."
                        impact = None  # inventory cost is not money recovered
                        rule = "No positive net sales over an observed 30-day period; check stock and data completeness."
                        confidence = 0.50
                    previous = latest.get((kind, sku))
                    if previous is not None and previous.supporting_metrics == metrics:
                        continue
                    trace_id = uuid.uuid4()
                    db.add(RecommendationTrace(
                        id=trace_id, organization_id=org_id,
                        recommendation_id=f"RULE-{trace_id.hex}",
                        recommendation_type=kind, action=action,
                        validation_status="SYSTEM_GENERATED", status="Generated",
                        confidence_score=confidence, source_datasets=["InventoryItem", "SalesRecord", "Product"],
                        supporting_metrics=metrics, evidence_snapshot=dict(metrics),
                        reasoning_chain=[rule, "Review before executing. Confidence is a heuristic data-quality score."],
                        related_skus=[sku], priority="High" if kind == "low_stock" else "Medium",
                        estimated_financial_impact=impact,
                        source_agent="InventoryRules", trigger_type="SYSTEM_ALERT",
                        triggered_by_user_id=user_id, created_from_query=False,
                        llm_provider=None, llm_model=None,
                    ))
                    generated_types.append(kind)
            db.commit()
            count = len(generated_types)
            primary_type = Counter(generated_types).most_common(1)[0][0] if generated_types else None

            ProactiveAnalysisService._update_status(
                db, org_id, "completed", 4, rec_count=count, primary_type=primary_type
            )
            logger.info(f"[PROACTIVE ANALYSIS] Successfully generated baseline recommendations for Org {org_id}")
            
        except Exception as e:
            # Raw detail to the log, merchant-readable text to the status the UI
            # renders. str(e) previously went straight to a toast description.
            logger.error(f"[PROACTIVE ANALYSIS] Failed to generate recommendations: {e}", exc_info=True)
            db.rollback()
            ProactiveAnalysisService._update_status(
                db, org_id, "failed", 0, error=_friendly_error(e)
            )
        finally:
            db.close()

    @staticmethod
    def generate_baseline_recommendations_sync(org_id: uuid.UUID, user_id: uuid.UUID = None):
        """
        Wrapper to run the async task from sync context if needed.
        """
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(ProactiveAnalysisService.generate_baseline_recommendations_async(org_id, user_id))
        except RuntimeError:
            asyncio.run(ProactiveAnalysisService.generate_baseline_recommendations_async(org_id, user_id))
