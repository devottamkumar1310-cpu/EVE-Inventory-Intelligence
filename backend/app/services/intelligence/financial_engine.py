import uuid
from app.core.orchestrator.base_engine import BaseEngine, EngineContext, EngineOutput
from app.models.product import Product
from app.fashion.inventory_math import financial_exposure

class FinancialEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "financial_engine"

    async def execute(self, context: EngineContext) -> EngineOutput:
        try:
            avg_daily_sales = context.parameters.get("forecast_value", context.avg_daily_sales or 0.0)
            lead_time = context.lead_time_days
            stock = context.stock_on_hand
            
            unit_cost = context.parameters.get("unit_cost_override")
            selling_price = context.parameters.get("selling_price_override")
            if ("unit_cost_override" not in context.parameters or "selling_price_override" not in context.parameters) and context.db and context.organization_id:
                org_id = context.organization_id
                if isinstance(org_id, str):
                    org_id = uuid.UUID(org_id)
                product = context.db.query(Product).filter(
                    Product.organization_id == org_id,
                    Product.sku == context.sku
                ).first()
                if product:
                    unit_cost = context.parameters.get("unit_cost_override", product.unit_cost)
                    selling_price = context.parameters.get("selling_price_override", product.selling_price)

            exposure = financial_exposure(
                context.parameters.get("adjusted_forecast", avg_daily_sales),
                lead_time, stock, unit_cost, selling_price
            )
            unavailable = [key for key, value in exposure.items() if value is None]

            return EngineOutput(
                engine_name=self.name,
                success=True,
                # Preserve the legacy numeric contract; consumers must treat missing
                # amounts as excluded from totals, not measured zero.
                data={**{key: value if value is not None else 0.0 for key, value in exposure.items()},
                      "unavailable_metrics": unavailable}
            )
        except Exception as e:
            return EngineOutput(
                engine_name=self.name,
                success=False,
                errors=[str(e)]
            )
