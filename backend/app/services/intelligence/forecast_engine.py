import logging
import uuid
from datetime import datetime, timezone, timedelta
from app.fashion.inventory_math import daily_series_by_product
from typing import List
from app.core.orchestrator.base_engine import BaseEngine, EngineContext, EngineOutput
from app.models.inventory import SalesRecord
from app.models.product import Product

logger = logging.getLogger("eve.intelligence.forecast_engine")

class ForecastEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "forecast_engine"

    @staticmethod
    def weighted_moving_average(sales: List[float], window: int = 3) -> float:
        """Weighted Moving Average favoring recent periods."""
        if not sales:
            return 0.0
        n = len(sales)
        actual_window = min(n, window)
        subset = sales[-actual_window:]
        
        weights = [float(i) for i in range(1, actual_window + 1)]
        total_weight = sum(weights)
        
        weighted_sum = sum(s * w for s, w in zip(subset, weights))
        return weighted_sum / total_weight

    @staticmethod
    def exponential_smoothing(sales: List[float], alpha: float = 0.3) -> float:
        """Standard Exponential Smoothing forecast for the next period."""
        if not sales:
            return 0.0
        forecast = sales[0]
        for s in sales[1:]:
            forecast = alpha * s + (1.0 - alpha) * forecast
        return forecast

    @staticmethod
    def croston_method(sales: List[float], alpha: float = 0.1) -> float:
        """Croston's Method for intermittent/sparse demand forecasting."""
        first_pos_idx = -1
        for idx, s in enumerate(sales):
            if s > 0:
                first_pos_idx = idx
                break
        
        if first_pos_idx == -1:
            return 0.0

        z = float(sales[first_pos_idx])  # Estimated demand level
        p = float(first_pos_idx + 1)     # Estimated demand interval
        q = 1                            # Periods since last positive demand

        for s in sales[first_pos_idx + 1:]:
            if s > 0:
                z = alpha * s + (1.0 - alpha) * z
                p = alpha * q + (1.0 - alpha) * p
                q = 1
            else:
                q += 1
        
        if p == 0:
            return 0.0
        return z / p

    async def execute(self, context: EngineContext) -> EngineOutput:
        try:
            sales_series: List[float] = []
            
            # Check for direct parameter override (useful for tests)
            if "sales_series_override" in context.parameters:
                sales_series = [float(x) for x in context.parameters["sales_series_override"]]
            # 1. Retrieve data from database if session is provided
            elif context.db and context.organization_id:
                org_id = context.organization_id
                if isinstance(org_id, str):
                    org_id = uuid.UUID(org_id)
                
                # Fetch product
                product = context.db.query(Product).filter(
                    Product.organization_id == org_id,
                    Product.sku == context.sku
                ).first()
                
                if product:
                    today = datetime.now(timezone.utc).date()
                    records = context.db.query(SalesRecord.product_id, SalesRecord.date, SalesRecord.quantity).filter(
                        SalesRecord.organization_id == org_id,
                        SalesRecord.product_id == product.id,
                        SalesRecord.date >= today - timedelta(days=90),
                        SalesRecord.date < today,
                    ).all()
                    sales_series = daily_series_by_product(records, today).get(product.id, [])

            if not sales_series:
                # Never invent historical observations from a scalar estimate.
                return EngineOutput(
                    engine_name=self.name, success=False,
                    errors=["Insufficient observed daily sales history."],
                    confidence_weight=0.0,
                )

            n = len(sales_series)
            zeros_ratio = sales_series.count(0.0) / n if n > 0 else 0.0
            
            baseline_demand = sum(sales_series) / n
            trend_duration_days = 0
            # Detect sustained spikes on dense daily history only. On intermittent
            # history an IQR of zero would erase legitimate isolated sales.
            if n >= 8 and zeros_ratio < 0.3:
                sorted_values = sorted(sales_series)
                q1, q3 = sorted_values[n // 4], sorted_values[n * 3 // 4]
                fence = q3 + 1.5 * (q3 - q1)
                baseline_demand = q3
                for value in reversed(sales_series):
                    if value <= fence:
                        break
                    trend_duration_days += 1
                if trend_duration_days < 2:
                    trend_duration_days = 0
                raw = sales_series
                sales_series = [
                    min(value, fence) if value > fence and not (
                        (i > 0 and raw[i - 1] > fence) or
                        (i + 1 < n and raw[i + 1] > fence)
                    ) else value
                    for i, value in enumerate(raw)
                ]

            # Selection Rules
            if n < 5:
                selected_model = "weighted_moving_average"
                forecast_val = self.weighted_moving_average(sales_series, window=3)
                confidence = 0.50
            elif zeros_ratio >= 0.3:
                selected_model = "intermittent_recent_daily_mean"
                recent = sales_series[-30:]
                forecast_val = sum(recent) / len(recent)
                confidence = 0.50
            else:
                selected_model = "exponential_smoothing"
                forecast_val = self.exponential_smoothing(sales_series, alpha=0.3)
                confidence = 0.65 if n >= 20 else 0.50

            # Compute supporting metrics
            supporting_metrics = {
                "dataset_length": n,
                "zeros_ratio": round(zeros_ratio, 2),
                "mean_demand": round(sum(sales_series) / n, 2) if n > 0 else 0.0,
                "max_demand": max(sales_series) if sales_series else 0.0,
                "min_demand": min(sales_series) if sales_series else 0.0,
                "baseline_demand": baseline_demand,
                "trend_duration_days": trend_duration_days
            }

            return EngineOutput(
                engine_name=self.name,
                success=True,
                data={
                    "forecast_value": float(round(forecast_val, 3)),
                    "forecast_confidence": confidence,
                    "selected_model": selected_model,
                    "supporting_metrics": supporting_metrics
                },
                confidence_weight=confidence
            )
            
        except Exception as e:
            logger.error(f"Error in ForecastEngine: {str(e)}")
            return EngineOutput(
                engine_name=self.name,
                success=False,
                errors=[str(e)],
                confidence_weight=0.0
            )
