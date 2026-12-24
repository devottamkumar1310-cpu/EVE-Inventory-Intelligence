import logging
import math
import uuid
from app.core.orchestrator.base_engine import BaseEngine, EngineContext, EngineOutput
from app.models.product import Product
from app.models.inventory import SalesRecord
from app.fashion.inventory_math import daily_series_by_product, replenishment, velocity
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("eve.intelligence.optimization_engine")

class OptimizationEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "optimization_engine"

    async def execute(self, context: EngineContext) -> EngineOutput:
        try:
            avg_sales = context.parameters.get("forecast_value", context.avg_daily_sales)
            if avg_sales is None:
                avg_sales = context.avg_daily_sales

            lead_time = max(0, context.lead_time_days)
            
            # Trend Confidence Scaling
            trend_duration_days = context.parameters.get("trend_duration_days", 0)
            baseline_demand = context.parameters.get("baseline_demand", avg_sales)
            
            trend_confidence = 1.0
            adjusted_forecast = avg_sales
            if trend_duration_days > 0:
                trend_confidence = min(1.0, trend_duration_days / 14.0)
                adjusted_forecast = (baseline_demand * (1.0 - trend_confidence)) + (avg_sales * trend_confidence)
            
            effective_avg_sales = adjusted_forecast
            
            # 1. Estimate demand standard deviation
            sales_std_dev = 0.0
            size_distribution = None
            
            if "sales_series_override" in context.parameters:
                sales_series = [float(x) for x in context.parameters["sales_series_override"]]
                n = len(sales_series)
                if n > 1:
                    mean = sum(sales_series) / n
                    variance = sum((x - mean) ** 2 for x in sales_series) / n
                    sales_std_dev = variance ** 0.5
            elif context.db and context.organization_id:
                org_id = context.organization_id
                if isinstance(org_id, str):
                    org_id = uuid.UUID(org_id)
                
                product = context.db.query(Product).filter(
                    Product.organization_id == org_id,
                    Product.sku == context.sku
                ).first()
                
                if product:
                    
                    if product.size_curve and isinstance(product.size_curve, dict):
                        total_ratio = sum(product.size_curve.values())
                        if total_ratio > 0:
                            size_distribution = {k: v / total_ratio for k, v in product.size_curve.items()}
                    
                    today = datetime.now(timezone.utc).date()
                    records = context.db.query(SalesRecord.product_id, SalesRecord.date, SalesRecord.quantity).filter(
                        SalesRecord.organization_id == org_id,
                        SalesRecord.product_id == product.id,
                        SalesRecord.date >= today - timedelta(days=90),
                        SalesRecord.date < today,
                    ).all()
                    quantities = daily_series_by_product(records, today).get(product.id, [])
                    sales_std_dev = velocity(quantities)["std_dev"]

            safety_stock, reorder_point, reorder_quantity = replenishment(
                effective_avg_sales, sales_std_dev, lead_time, context.stock_on_hand
            )

            output_data = {
                "reorder_quantity": float(reorder_quantity),
                "safety_stock": float(safety_stock),
                "reorder_point": float(reorder_point),
                "trend_confidence": float(trend_confidence),
                "adjusted_forecast": float(adjusted_forecast)
            }
            if size_distribution:
                output_data["size_distribution"] = {k: math.ceil(reorder_quantity * v) for k, v in size_distribution.items()}

            return EngineOutput(
                engine_name=self.name,
                success=True,
                data=output_data,
                confidence_weight=0.95
            )
            
        except Exception as e:
            logger.error(f"Error in OptimizationEngine: {str(e)}")
            return EngineOutput(
                engine_name=self.name,
                success=False,
                errors=[str(e)],
                confidence_weight=0.0
            )
