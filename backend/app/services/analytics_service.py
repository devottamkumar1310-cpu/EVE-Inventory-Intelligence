# ==============================================================================
# PURPOSE: Business logic service layer for Fashion Intelligence analytics.
# DATA FLOW: Reads Product, InventoryItem, and SalesRecord databases -> processes math ->
#            returns structured dictionaries corresponding to dashboards and report templates.
# EXTENSION POINTS: Add cache mechanisms, support machine learning regression forecasts.
# ARCHITECTURAL DECISION:
# - Decouples SQL queries and statistical calculations from API controllers.
# - Promotes unit testability by allowing database injection.
# ==============================================================================

import logging
import datetime
from typing import Dict, Any
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.dependency_container import container

from app.models.product import Product
from app.models.inventory import InventoryItem, SalesRecord
from app.fashion.sell_through import calculate_sell_through_rate
from app.fashion.dead_stock import detect_dead_stock
from app.fashion.demand_forecast import calculate_replenishment_metrics
from app.fashion.inventory_math import daily_series_by_product, velocity, positive_money
import asyncio
import concurrent.futures
from app.core.orchestrator.orchestrator import IntelligenceOrchestrator
from app.core.orchestrator.base_engine import EngineContext
from app.services.intelligence.forecast_engine import ForecastEngine
from app.services.intelligence.optimization_engine import OptimizationEngine
from app.services.intelligence.confidence_engine import ConfidenceEngine
from app.services.intelligence.classification_engine import ClassificationEngine
from app.services.intelligence.anomaly_engine import AnomalyEngine
from app.services.intelligence.financial_engine import FinancialEngine
from app.services.intelligence.business_health_engine import BusinessHealthEngine
from app.services.intelligence.action_engine import ActionEngine
from app.services.intelligence.executive_summary_engine import ExecutiveSummaryEngine

logger = logging.getLogger("eve.services.analytics_service")

def run_async_as_sync(coro):
    """Event-loop-safe helper to run async coroutines synchronously."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(asyncio.run, coro)
            return future.result()
    else:
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)


class AnalyticsService:
    """
    Service layer containing core fashion intelligence retrieval logic.
    """

    @classmethod
    def calculate_sales_velocities(cls, db: Session, organization_id: int) -> Dict[str, Dict[str, float]]:
        """
        Calculates average daily sales velocity and standard deviation for all active products.
        """
        import uuid
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        series = cls.get_daily_sales_series(db, organization_id)
        # Preserve the public SKU-keyed interface for existing callers.
        products = db.query(Product.id, Product.sku).filter(
            Product.organization_id == organization_id
        ).all()
        return {sku: velocity(series[pid]) for pid, sku in products if pid in series}

    @staticmethod
    def get_daily_sales_series(db, organization_id):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        rows = db.query(
            SalesRecord.product_id, SalesRecord.date, func.sum(SalesRecord.quantity)
        ).filter(
            SalesRecord.organization_id == organization_id,
            SalesRecord.date >= today - datetime.timedelta(days=90),
            SalesRecord.date < today
        ).group_by(SalesRecord.product_id, SalesRecord.date).all()
        return daily_series_by_product(rows, today)

    @classmethod
    def get_inventory_analysis(cls, db: Session, organization_id: int) -> Dict[str, Any]:
        """
        Runs the full inventory health analysis for an organization.
        """
        import uuid
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)

        # Request-scoped memoisation. This analysis runs an 8-engine pipeline per
        # SKU and measured 15.4s / 79 queries for 18 SKUs against production. A
        # single deterministic chat turn calls it at least twice (executive board
        # fallback, then the formatter), so without this the same work is paid for
        # twice per request. The Session is created per request by get_db(), which
        # is what scopes this cache; it never outlives the request.
        cache_key = ("inventory_analysis", str(organization_id))
        request_cache = getattr(db, "_eve_request_cache", None)
        if request_cache is None:
            request_cache = {}
            try:
                setattr(db, "_eve_request_cache", request_cache)
            except Exception:
                request_cache = None
        if request_cache is not None and cache_key in request_cache:
            logger.info(f"Inventory analysis cache hit for Org: {organization_id}")
            return request_cache[cache_key]

        from app.services.data_quality_service import DataQualityService
        DataQualityService.check_and_block_if_corrupted(db, organization_id)

        logger.info(f"Running inventory health analysis for Org: {organization_id}...")
        
        # 1. Fetch products and current inventory
        items = db.query(InventoryItem).options(joinedload(InventoryItem.product))\
                  .filter(InventoryItem.organization_id == organization_id).all()
                  
        sales_series_map = cls.get_daily_sales_series(db, organization_id)
        velocities = {pid: velocity(series) for pid, series in sales_series_map.items()}
        
        sku_analyses = []
        out_of_stock_count = 0
        low_stock_count = 0
        dead_stock_count = 0
        total_risk_score = 0.0
        total_reorder_cost = 0.0
        
        # Fetch sales quantities for Sell Through Calculations (past 30 days) in bulk
        today_utc = datetime.datetime.now(datetime.timezone.utc).date()
        thirty_days_ago = today_utc - datetime.timedelta(days=30)
        thirty_day_sales = db.query(SalesRecord.product_id, func.sum(SalesRecord.quantity), func.sum(SalesRecord.revenue))\
                             .filter(SalesRecord.organization_id == organization_id)\
                             .filter(SalesRecord.date >= thirty_days_ago, SalesRecord.date < today_utc)\
                             .group_by(SalesRecord.product_id).all()
        sales_qty_map = {row[0]: int(row[1]) for row in thirty_day_sales if row[1] is not None}
        # Calculate ABC revenue classifications in bulk (A: top 80% revenue, B: next 15%, C: remaining 5%)
        revenue_map = {row[0]: max(0.0, float(row[2] or 0.0)) for row in thirty_day_sales}
        sku_revenue_map = {}
        for item in items:
            prod = item.product
            if prod is None:
                continue
            revenue_30 = revenue_map.get(prod.id, 0.0)
            sku_revenue_map[prod.id] = revenue_30

        sorted_skus = sorted(sku_revenue_map.keys(), key=lambda s: sku_revenue_map[s], reverse=True)
        total_rev_30 = sum(sku_revenue_map.values())
        
        abc_classifications = {}
        cumulative_rev = 0.0
        for s in sorted_skus:
            rev = sku_revenue_map[s]
            if total_rev_30 <= 0.001:
                abc_classifications[s] = "C"
            else:
                ratio = cumulative_rev / total_rev_30
                if ratio < 0.80:
                    abc_classifications[s] = "A"
                elif ratio < 0.95:
                    abc_classifications[s] = "B"
                else:
                    abc_classifications[s] = "C"
            cumulative_rev += rev

        valid_items = []
        for item in items:
            product = item.product
            if not product or not product.sku or not product.name or item.stock_on_hand is None or item.stock_on_hand < 0:
                continue
            valid_items.append(item)

        # Fetched ONCE for the whole org rather than once per item. AnomalyEngine
        # matches every invoice's line items against its SKU, and the invoice set
        # is identical across all items in this call — profiling at 1,200 SKUs
        # showed this was the single largest contributor to a ~4,800-query,
        # ~10s run (invoices, at whole-org scope, were being re-fetched from
        # scratch for every SKU). See "invoices_override" below.
        from app.models.document import ProcessedDocument
        all_invoices = db.query(ProcessedDocument).filter(
            ProcessedDocument.organization_id == organization_id,
            ProcessedDocument.document_type == "Invoice",
            ProcessedDocument.status == "success"
        ).all()

        # 1b. Run orchestrator in batch for maximum performance and alignment
        async def run_inventory_orchestration_batch():
            orchestrator = IntelligenceOrchestrator()
            orchestrator.register_engine(ForecastEngine())
            orchestrator.register_engine(OptimizationEngine())
            orchestrator.register_engine(ConfidenceEngine())
            orchestrator.register_engine(ClassificationEngine())
            orchestrator.register_engine(AnomalyEngine())
            orchestrator.register_engine(FinancialEngine())
            orchestrator.register_engine(ActionEngine())
            orchestrator.register_engine(ExecutiveSummaryEngine())
            
            tasks = []
            for item in valid_items:
                product = item.product
                vel_info = velocities.get(product.id, {"avg": 0.0, "std_dev": 0.0})
                sku_sales = sales_series_map.get(product.id, [])
                context = EngineContext(
                    sku=product.sku,
                    stock_on_hand=item.stock_on_hand,
                    lead_time_days=item.lead_time_days,
                    avg_daily_sales=vel_info["avg"],
                    db=db,
                    organization_id=organization_id,
                    parameters={
                        "sales_series_override": sku_sales,
                        "unit_cost_override": product.unit_cost or 0.0,
                        # Same idea as the two overrides above: the caller already
                        # has this in memory from the bulk `items` fetch, so engines
                        # that would otherwise re-query Product/ProcessedDocument
                        # per SKU can use it directly. Each engine still falls back
                        # to its original query when an override key is absent, so
                        # any OTHER caller of these engines is unaffected.
                        "selling_price_override": product.selling_price or 0.0,
                        "invoices_override": all_invoices,
                        "abc_classifications": {product.sku: abc_classifications.get(product.id, "C")}
                    }
                )
                tasks.append(orchestrator.run_pipeline(context))
            return await asyncio.gather(*tasks, return_exceptions=True)

        batch_results = run_async_as_sync(run_inventory_orchestration_batch())

        # 2. Iterate products to compile metrics
        for item, pipeline_res in zip(valid_items, batch_results):
            product = item.product
            sku = product.sku
            
            # Fetch velocity parameters
            vel_info = velocities.get(product.id, {"avg": 0.0, "std_dev": 0.0})
            avg_daily_sales = vel_info["avg"]
            std_dev = vel_info["std_dev"]
            
            # Extract orchestrator results with failover
            if isinstance(pipeline_res, Exception) or not isinstance(pipeline_res, dict):
                logger.error(f"Orchestrator failed for {sku}, using fallback metrics. Error: {pipeline_res}")
                metrics = calculate_replenishment_metrics(
                    avg_daily_sales=avg_daily_sales,
                    sales_std_dev=std_dev,
                    lead_time_days=item.lead_time_days,
                    stock_on_hand=item.stock_on_hand
                )
                confidence_score = 0.50
                reasoning = ["Calculated using legacy fallback rules."]
                signals = ["Fallback triggered"]
                priority_score = 50
                inventory_class = "HEALTHY"
                abc_class = "B"
                revenue_at_risk = 0.0
                margin_at_risk = 0.0
                working_capital_locked = item.stock_on_hand * (product.unit_cost or 0.0)
                is_dead = len(sales_series_map.get(product.id, [])) >= 30 and detect_dead_stock(item.stock_on_hand, avg_daily_sales)
                
                trace_data = {
                    "current_inventory": item.stock_on_hand,
                    "historical_demand": sales_series_map.get(product.id, []),
                    "forecast_demand": [0.0] * 30,
                    "trend_confidence": 0.5,
                    "lead_time": item.lead_time_days,
                    "safety_stock": 0,
                    "reorder_point": 0,
                    "eoq_adjustment": 0,
                    "revenue_at_risk": 0.0,
                    "unit_cost": product.unit_cost or 0.0,
                    "selling_price": product.selling_price or 0.0,
                    "avg_daily_sales": avg_daily_sales
                }
                
                data_quality_warnings = ["Fallback triggered: Missing data for full orchestration."]
                confidence_label = "Low (50%)"
            else:
                opt_out = pipeline_res.get("engine_outputs", {}).get("optimization_engine", {})
                safety_stock = opt_out.get("data", {}).get("safety_stock", int(avg_daily_sales * item.lead_time_days * 0.5))
                reorder_point = opt_out.get("data", {}).get("reorder_point", int(avg_daily_sales * item.lead_time_days * 1.5))
                reorder_qty = pipeline_res.get("recommended_quantity", 0.0)
                
                trend_confidence = opt_out.get("data", {}).get("trend_confidence", 1.0)
                adjusted_forecast = opt_out.get("data", {}).get("adjusted_forecast", avg_daily_sales)
                
                # Predict stockout days using optimized forecast (or adjusted forecast)
                forecast_out = pipeline_res.get("engine_outputs", {}).get("forecast_engine", {})
                forecast_val = forecast_out.get("data", {}).get("forecast_value", avg_daily_sales)
                if adjusted_forecast <= 0.001:
                    days_until_stockout = 999.0
                else:
                    days_until_stockout = max(0.0, float(item.stock_on_hand) / adjusted_forecast)
                    
                # Stockout risk score calculation matching legacy expectations
                lead_time = item.lead_time_days
                if item.stock_on_hand <= 0 or days_until_stockout <= 0:
                    risk_score = 100.0
                elif days_until_stockout >= lead_time * 2:
                    risk_score = 10.0
                else:
                    ratio = days_until_stockout / lead_time
                    if ratio < 1.0:
                        risk_score = 50.0 + (1.0 - ratio) * 50.0
                    else:
                        risk_score = 50.0 * (2.0 - ratio)
                risk_score = max(0.0, min(100.0, round(risk_score, 1)))

                metrics = {
                    "safety_stock": int(safety_stock),
                    "reorder_point": int(reorder_point),
                    "recommended_reorder_qty": int(reorder_qty),
                    "days_until_stockout": round(days_until_stockout, 1),
                    "stockout_risk_score": risk_score,
                    "size_distribution": opt_out.get("data", {}).get("size_distribution")
                }
                
                trace_data = {
                    "current_inventory": item.stock_on_hand,
                    "historical_demand": sales_series_map.get(product.id, []),
                    "forecast_demand": [float(adjusted_forecast)] * 30,
                    "trend_confidence": float(trend_confidence),
                    "lead_time": item.lead_time_days,
                    "safety_stock": int(safety_stock),
                    "reorder_point": int(reorder_point),
                    "eoq_adjustment": int(reorder_qty),
                    "revenue_at_risk": 0.0, # Will be populated later
                    "unit_cost": product.unit_cost or 0.0,
                    "selling_price": product.selling_price or 0.0,
                    "avg_daily_sales": avg_daily_sales
                }
                
                data_quality_warnings = []
                confidence_score = pipeline_res.get("confidence_score", 75.0)
                if confidence_score >= 80:
                    confidence_label = f"High ({int(confidence_score)}%)"
                elif confidence_score >= 60:
                    confidence_label = f"Medium ({int(confidence_score)}%)"
                else:
                    confidence_label = f"Low ({int(confidence_score)}%)"
                    data_quality_warnings.append("Low confidence forecast")
                reasoning = pipeline_res.get("reasoning", [])
                signals = pipeline_res.get("supporting_signals", [])
                
                if trend_confidence < 1.0:
                    pct = int(trend_confidence * 100)
                    msg = f"Viral Trend Detected (Low Confidence: {pct}%). Reorder scaled down to prevent bulk over-ordering until trend confirms."
                    if msg not in reasoning:
                        reasoning.insert(0, msg)
                    signals.append(f"Adjusted forecast: {adjusted_forecast:.1f} (Raw: {forecast_val:.1f})")
                
                if not product.unit_cost or product.unit_cost <= 0:
                    msg = "Missing Unit Cost: Cost-based totals exclude this item until its COGS is supplied."
                    if msg not in reasoning:
                        reasoning.append(msg)
                    signals.append("Missing COGS Data")
                    data_quality_warnings.append("Missing COGS Data")
                    
                if not sales_series_map.get(product.id):
                    data_quality_warnings.append("No observed sales history in the last 90 completed days")
                elif len(sales_series_map[product.id]) < 30:
                    data_quality_warnings.append("Less than 30 completed days since first observed sale")
                if not product.selling_price or product.selling_price <= 0:
                    data_quality_warnings.append("Missing selling price; revenue exposure unavailable")
                
                # Pull Phase 2 Prioritization metrics
                priority_score = pipeline_res.get("priority_score", 50)
                inventory_class = pipeline_res.get("inventory_class", "HEALTHY")
                abc_class = pipeline_res.get("abc_class", "B")
                revenue_at_risk = pipeline_res.get("revenue_at_risk", 0.0)
                margin_at_risk = pipeline_res.get("margin_at_risk", 0.0)
                working_capital_locked = pipeline_res.get("working_capital_locked", 0.0)
                is_dead = (inventory_class == "DEAD_STOCK")
                
                trace_data["revenue_at_risk"] = revenue_at_risk
            
            if not product.unit_cost or product.unit_cost <= 0:
                if "Missing COGS Data" not in data_quality_warnings:
                    data_quality_warnings.append("Missing COGS Data")
            if not product.selling_price or product.selling_price <= 0:
                if "Missing selling price; revenue exposure unavailable" not in data_quality_warnings:
                    data_quality_warnings.append("Missing selling price; revenue exposure unavailable")
            # Record the observed velocity, but do NOT overwrite safety_stock/reorder_point here:
            # those are founder-configured thresholds that /api/inventory/alerts (the canonical
            # low-stock/reorder source used by Inventory Intelligence, Dashboard, and Finance)
            # reads directly. This function used to silently rewrite them with its own formula
            # (avg_daily_sales * lead_time_days * 1.5/0.5) on every AI chat call or daily brief,
            # which meant simply asking EVE a question could change what counts as "low stock"
            # elsewhere in the app. Compute-and-report only; no write-back of those two fields.
            item.avg_daily_sales = avg_daily_sales

            # Get cached sales quantity
            units_sold = sales_qty_map.get(product.id, 0)
                           
            str_rate = calculate_sell_through_rate(units_sold, item.stock_on_hand)
            
            # Count aggregations
            if item.stock_on_hand <= 0:
                out_of_stock_count += 1
            elif item.stock_on_hand <= metrics["reorder_point"]:
                low_stock_count += 1
                
            if is_dead:
                dead_stock_count += 1
                
            total_risk_score += metrics["stockout_risk_score"]
            
            # Reorder cost = unit_cost * recommended_reorder_qty if below ROP
            reorder_qty = 0
            if item.stock_on_hand <= metrics["reorder_point"]:
                reorder_qty = metrics["recommended_reorder_qty"]
                total_reorder_cost += max(0.0, product.unit_cost or 0.0) * reorder_qty
                
            sku_analyses.append({
                "sku": sku,
                "product_id": str(product.id),
                "name": product.name,
                "category": product.category,
                "size": getattr(product, 'size', None),
                "color": getattr(product, 'color', None),
                "stock_on_hand": item.stock_on_hand,
                "safety_stock": metrics["safety_stock"],
                "reorder_point": metrics["reorder_point"],
                "reorder_quantity": reorder_qty,
                "lead_time_days": item.lead_time_days,
                "avg_daily_sales": avg_daily_sales,
                "days_until_stockout": metrics["days_until_stockout"],
                "stockout_risk_score": metrics["stockout_risk_score"],
                "is_dead_stock": is_dead,
                "sell_through_rate": str_rate,
                "confidence_score": confidence_score,
                
                # Prioritization fields
                "priority_score": priority_score,
                "inventory_class": inventory_class,
                "abc_class": abc_class,
                "revenue_at_risk": revenue_at_risk,
                "margin_at_risk": margin_at_risk,
                "working_capital_locked": working_capital_locked,
                
                "trace_data": trace_data,
                "data_quality_warnings": data_quality_warnings,
                "confidence_label": confidence_label,
                
                "explainability": {
                    "method": "EVE Multi-Engine Orchestrator (Forecast + Optimization + Confidence + Prioritization)",
                    "factors": reasoning + signals
                },
                "provenance": {
                    "source": "AnalyticsService.get_inventory_analysis",
                    "calculated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
                }
            })

        # --- Variant Aggregation Logic ---
        aggregated_analyses = {}
        product_by_id = {str(item.product_id): item.product for item in valid_items}
        for analysis in sku_analyses:
            source_product = product_by_id.get(analysis["product_id"])
            parent_id = source_product.parent_product_id if source_product else None
            group_key = ("parent", parent_id) if parent_id else ("product", analysis["product_id"])
            
            if group_key not in aggregated_analyses:
                aggregated_analyses[group_key] = analysis.copy()
                if parent_id:
                    aggregated_analyses[group_key]["name"] = f"{analysis['name'].split(' - ')[0]}"
                    aggregated_analyses[group_key]["sku"] = parent_id
            else:
                existing = aggregated_analyses[group_key]
                existing["stock_on_hand"] += analysis["stock_on_hand"]
                existing["safety_stock"] += analysis["safety_stock"]
                existing["reorder_point"] += analysis["reorder_point"]
                existing["reorder_quantity"] += analysis["reorder_quantity"]
                existing["avg_daily_sales"] += analysis["avg_daily_sales"]
                
                if analysis["stockout_risk_score"] > existing["stockout_risk_score"]:
                    existing["stockout_risk_score"] = analysis["stockout_risk_score"]
                    existing["days_until_stockout"] = analysis["days_until_stockout"]
                
                # Aggregate trace_data
                if "trace_data" in existing and "trace_data" in analysis:
                    existing_trace = existing["trace_data"]
                    new_trace = analysis["trace_data"]
                    existing_trace["current_inventory"] += new_trace["current_inventory"]
                    existing_trace["safety_stock"] += new_trace["safety_stock"]
                    existing_trace["reorder_point"] += new_trace["reorder_point"]
                    existing_trace["eoq_adjustment"] += new_trace["eoq_adjustment"]
                    existing_trace["revenue_at_risk"] += new_trace["revenue_at_risk"]
                    
                    # Element-wise addition for historical demand arrays
                    hist1 = existing_trace["historical_demand"]
                    hist2 = new_trace["historical_demand"]
                    max_len_hist = max(len(hist1), len(hist2))
                    summed_hist = []
                    for i in range(max_len_hist):
                        j1, j2 = i - (max_len_hist - len(hist1)), i - (max_len_hist - len(hist2))
                        val1 = hist1[j1] if j1 >= 0 else 0.0
                        val2 = hist2[j2] if j2 >= 0 else 0.0
                        summed_hist.append(val1 + val2)
                    existing_trace["historical_demand"] = summed_hist
                    
                    # Element-wise addition for forecast demand arrays
                    fore1 = existing_trace["forecast_demand"]
                    fore2 = new_trace["forecast_demand"]
                    max_len_fore = max(len(fore1), len(fore2))
                    summed_fore = []
                    for i in range(max_len_fore):
                        val1 = fore1[i] if i < len(fore1) else 0.0
                        val2 = fore2[i] if i < len(fore2) else 0.0
                        summed_fore.append(val1 + val2)
                    existing_trace["forecast_demand"] = summed_fore
                    
                    # Keep minimum trend confidence as safe bound
                    existing_trace["trend_confidence"] = min(existing_trace["trend_confidence"], new_trace["trend_confidence"])
                    # Lead time should ideally be the same, max is safer
                    existing_trace["lead_time"] = max(existing_trace["lead_time"], new_trace["lead_time"])
                    
                if analysis["priority_score"] > existing["priority_score"]:
                    existing["priority_score"] = analysis["priority_score"]
                
                existing["revenue_at_risk"] += analysis["revenue_at_risk"]
                existing["margin_at_risk"] += analysis["margin_at_risk"]
                existing["working_capital_locked"] += analysis["working_capital_locked"]
                existing["data_quality_warnings"] = list(dict.fromkeys(existing["data_quality_warnings"] + analysis["data_quality_warnings"]))
                
                if analysis["is_dead_stock"] and not existing["is_dead_stock"]:
                    existing["is_dead_stock"] = True
            
            # Track sales by size for the group
            if analysis.get("size"):
                if "sales_by_size" not in aggregated_analyses[group_key]:
                    aggregated_analyses[group_key]["sales_by_size"] = {}
                
                # Fetch recent sales for this specific SKU (analysis["sku"])
                sku_sales = sales_qty_map.get(uuid.UUID(analysis["product_id"]), 0)
                by_size = aggregated_analyses[group_key]["sales_by_size"]
                by_size[analysis["size"]] = by_size.get(analysis["size"], 0) + sku_sales
                
        # Perform size curve analysis on aggregated groups
        try:
            from app.fashion.size_curve import analyze_size_curve_deviation
            for group_key, existing in aggregated_analyses.items():
                if "sales_by_size" in existing and existing["sales_by_size"]:
                    # Assume equal distribution for current curve if unknown, or infer from current inventory
                    sales_by_size = existing["sales_by_size"]
                    total = sum(sales_by_size.values()) or 1
                    current_curve = {size: count/total for size, count in sales_by_size.items()}
                    
                    size_analysis = analyze_size_curve_deviation(
                        current_curve=current_curve,
                        sales_by_size=sales_by_size
                    )
                    
                    if "trace_data" in existing:
                        existing["trace_data"]["size_curve_analysis"] = size_analysis.get("recommended_curve", {})
                        
                        if size_analysis.get("deviation_detected"):
                            existing["explainability"]["factors"].insert(0, f"Size Curve Deviation Detected: {size_analysis.get('reasons')}")
        except ImportError:
            logger.warning("Fashion intelligence module not available, skipping size curve analysis.")
                    
        sku_analyses = list(aggregated_analyses.values())
        # --------------------------------

        db.commit() # Commit updated points

        avg_risk = total_risk_score / len(items) if items else 0.0
        
        # Compile catalog aggregates for BusinessHealthEngine
        successful_results = [res for res in batch_results if isinstance(res, dict) and not isinstance(res, Exception)]
        healthy_skus = sum(1 for res in successful_results if res.get("inventory_class") in ["HEALTHY", "SLOW_MOVING"])
        dead_capital = sum(res.get("working_capital_locked", 0.0) for res in successful_results if res.get("inventory_class") == "DEAD_STOCK")
        total_capital = sum(res.get("working_capital_locked", 0.0) for res in successful_results)
        anomalous_skus = sum(1 for res in successful_results if res.get("anomalies"))
        
        business_health_score = None
        business_health_grade = "N/A"
        if len(items) > 0:
            business_health_score = 80
            business_health_grade = "B"
            try:
                health_eng = BusinessHealthEngine()
                health_context = EngineContext(
                    sku="ORGANIZATION_HEALTH",
                    stock_on_hand=0,
                    lead_time_days=0,
                    avg_daily_sales=0.0,
                    parameters={
                        "catalog_total_skus": len(items),
                        "catalog_healthy_skus": healthy_skus,
                        "catalog_avg_stockout_risk": avg_risk,
                        "catalog_dead_capital": dead_capital,
                        "catalog_total_capital": total_capital,
                        "catalog_anomalous_skus": anomalous_skus
                    }
                )
                health_output = run_async_as_sync(health_eng.execute(health_context))
                if health_output.success:
                    business_health_score = health_output.data.get("health_score", 80)
                    business_health_grade = health_output.data.get("health_grade", "B")
            except Exception as e:
                logger.error(f"Failed to calculate catalog health score: {e}")

        # Compile Top Risks (Top 5 ranked by priority descending, then impact descending)
        all_risks = [res["risk"] for res in successful_results if res.get("risk")]
        top_risks = sorted(all_risks, key=lambda r: (r["priority"], r["impact"]), reverse=True)[:5]
        
        # Compile Top Opportunities (Top 5 ranked by dollar value descending)
        all_opportunities = []
        for res in successful_results:
            all_opportunities.extend(res.get("opportunities", []))
        top_opportunities = sorted(all_opportunities, key=lambda o: o.get("value", 0.0), reverse=True)[:5]
        
        # Compile Top Actions (Top 5 recommended actions derived from highest priority items)
        sorted_results = sorted(successful_results, key=lambda r: r.get("priority_score", 50), reverse=True)
        top_actions = []
        for res in sorted_results:
            for action in res.get("actions", []):
                if action not in top_actions and "Monitor sales velocity" not in action:
                    top_actions.append(action)
                    if len(top_actions) >= 5:
                        break
            if len(top_actions) >= 5:
                break
        if not top_actions:
            top_actions = ["No urgent actions needed. Maintain current strategy."]

        analysis = {
            "organization_id": organization_id,
            "total_skus": len(items),
            "out_of_stock_skus": out_of_stock_count,
            "low_stock_skus": low_stock_count,
            "dead_stock_skus": dead_stock_count,
            "average_risk_score": round(avg_risk, 1),
            "estimated_reorder_cost": round(total_reorder_cost, 2),
            "reorder_cost_missing_skus": sum(1 for row in sku_analyses if row["reorder_quantity"] > 0 and "Missing COGS Data" in row["data_quality_warnings"]),

            # Prioritization outputs
            "business_health_score": business_health_score,
            "business_health_grade": business_health_grade,
            "top_risks": top_risks,
            "top_opportunities": top_opportunities,
            "top_actions": top_actions,

            "items_at_risk": sku_analyses
        }
        if request_cache is not None:
            request_cache[cache_key] = analysis
        return analysis

    @classmethod
    def get_pricing_analysis(cls, db: Session, organization_id: int) -> Dict[str, Any]:
        """
        Runs pricing margin analysis and dynamic price suggestions.
        """
        import uuid
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        from app.services.data_quality_service import DataQualityService
        DataQualityService.check_and_block_if_corrupted(db, organization_id)

        logger.info(f"Running pricing adjustments analysis for Org: {organization_id}...")
        
        items = db.query(InventoryItem).options(joinedload(InventoryItem.product))\
                  .filter(InventoryItem.organization_id == organization_id).all()
                  
        # Bulk fetch average unit prices
        avg_prices = db.query(SalesRecord.product_id, func.avg(SalesRecord.unit_price))\
                       .filter(SalesRecord.organization_id == organization_id)\
                       .group_by(SalesRecord.product_id).all()
        avg_price_map = {row[0]: float(row[1]) for row in avg_prices if row[1] is not None}

        # Bulk fetch sales quantities for past 30 days
        today_utc = datetime.datetime.now(datetime.timezone.utc).date()
        thirty_days_ago = today_utc - datetime.timedelta(days=30)
        thirty_day_sales = db.query(SalesRecord.product_id, func.sum(SalesRecord.quantity))\
                             .filter(SalesRecord.organization_id == organization_id)\
                             .filter(SalesRecord.date >= thirty_days_ago, SalesRecord.date < today_utc)\
                             .group_by(SalesRecord.product_id).all()
        sales_qty_map = {row[0]: int(row[1]) for row in thirty_day_sales if row[1] is not None}
        
        sales_series_map = cls.get_daily_sales_series(db, organization_id)

        recommendations = []
        missing_financial_data_count = 0
        total_profit_impact = 0.0
        total_revenue_impact = 0.0
        current_margin_sum = 0.0
        recommended_margin_sum = 0.0
        
        # 1b. Run orchestrator in batch for pricing calculations
        async def run_pricing_orchestration_batch():
            orchestrator = IntelligenceOrchestrator()
            orchestrator.register_engine(ForecastEngine())
            orchestrator.register_engine(OptimizationEngine())
            orchestrator.register_engine(ConfidenceEngine())
            
            tasks = []
            for item in items:
                sku_sales = sales_series_map.get(item.product_id, [])
                context = EngineContext(
                    sku=item.product.sku,
                    stock_on_hand=item.stock_on_hand,
                    lead_time_days=item.lead_time_days,
                    avg_daily_sales=velocity(sku_sales)["avg"],
                    db=db,
                    organization_id=organization_id,
                    parameters={
                        "sales_series_override": sku_sales,
                        "unit_cost_override": item.product.unit_cost or 0.0
                    }
                )
                tasks.append(orchestrator.run_pipeline(context))
            return await asyncio.gather(*tasks, return_exceptions=True)

        batch_results = run_async_as_sync(run_pricing_orchestration_batch())
        
        for item, pipeline_res in zip(items, batch_results):
            product = item.product
            
            # Use cached average price
            current_price = positive_money(avg_price_map.get(product.id)) or positive_money(product.selling_price)
            
            # Define margin: (price - cost) / price
            unit_cost = positive_money(product.unit_cost)
            if current_price is None or unit_cost is None:
                missing_financial_data_count += 1
                continue
            if current_price > 0:
                current_margin = (current_price - unit_cost) / current_price
            else:
                current_margin = 0.0
                
            # Compute elasticity score (mock standard: higher for luxury categories, lower for basics)
            elasticity = 1.2 # Basics
            if product.category.lower() in ["outerwear", "dresses"]:
                elasticity = 1.8 # Higher price sensitivity
                
            # suggestion engine logic:
            # - If item has high stockout risk (low stock), increase price by 5-15% (price skimming)
            # - If item is dead stock (slow velocity), reduce price by 15-30% (markdown clearance)
            # - Otherwise suggest a minor margin-optimizing change (e.g. target 60% margin)
            
            if isinstance(pipeline_res, Exception) or not isinstance(pipeline_res, dict):
                stockout_risk_score = 0.0
            else:
                forecast_out = pipeline_res.get("engine_outputs", {}).get("forecast_engine", {})
                forecast_val = forecast_out.get("data", {}).get("forecast_value", item.avg_daily_sales or 0.0)
                if forecast_val <= 0.001:
                    days_until_stockout = 999.0
                else:
                    days_until_stockout = max(0.0, float(item.stock_on_hand) / forecast_val)
                    
                lead_time = item.lead_time_days
                if item.stock_on_hand <= 0 or days_until_stockout <= 0:
                    stockout_risk_score = 100.0
                elif days_until_stockout >= lead_time * 2:
                    stockout_risk_score = 10.0
                else:
                    ratio = days_until_stockout / lead_time
                    if ratio < 1.0:
                        stockout_risk_score = 50.0 + (1.0 - ratio) * 50.0
                    else:
                        stockout_risk_score = 50.0 * (2.0 - ratio)
            
            price_change_pct = 0.0
            reason = "Price is optimal."
            
            if item.stock_on_hand <= 0:
                price_change_pct = 0.0
                reason = "Out of stock. Hold price."
            elif stockout_risk_score >= 70.0:
                price_change_pct = 0.10 # 10% increase to slow runout rate
                reason = "High stockout risk. Increasing price to slow velocity and capture margin."
            elif len(sales_series_map.get(product.id, [])) >= 30 and detect_dead_stock(item.stock_on_hand, velocity(sales_series_map[product.id])["avg"]):
                price_change_pct = -0.20 # 20% markdown clearance
                reason = "Dead stock detected. Mark down 20% to clear warehouse space."
            else:
                # Target standard gross margin (e.g. 65%)
                target_margin = 0.65
                target_price = unit_cost / (1.0 - target_margin) if unit_cost > 0 else current_price
                price_change_pct = (target_price - current_price) / current_price
                # Cap suggestions between -5% and +15%
                price_change_pct = max(-0.05, min(0.15, price_change_pct))
                reason = "Optimizing price to reach target 65% gross margin."

            recommended_price = round(current_price * (1.0 + price_change_pct), 2)
            
            # Re-calculate suggested margin
            if recommended_price > 0:
                rec_margin = (recommended_price - unit_cost) / recommended_price
            else:
                rec_margin = 0.0

            # Get cached sales quantity
            units_sold = sales_qty_map.get(product.id, 0)
            
            # Quantity change = - Price Change % * Elasticity Coefficient
            qty_change_pct = -price_change_pct * elasticity
            projected_qty_sold = min(float(item.stock_on_hand), max(0.0, units_sold * (1.0 + qty_change_pct)))
            
            # Revenue impact = (Rec Price * Rec Qty) - (Curr Price * Curr Qty)
            curr_rev = current_price * units_sold
            proj_rev = recommended_price * projected_qty_sold
            rev_impact = proj_rev - curr_rev
            
            # Profit impact = (Margin Dollars * Qty) delta
            curr_prof = (current_price - unit_cost) * units_sold
            proj_prof = (recommended_price - unit_cost) * projected_qty_sold
            prof_impact = proj_prof - curr_prof
            
            total_profit_impact += prof_impact
            total_revenue_impact += rev_impact
            current_margin_sum += current_margin
            recommended_margin_sum += rec_margin
            
            confidence = 0.35  # elasticity is an assumption, not a fitted model
            recommendations.append({
                "sku": product.sku,
                "name": product.name,
                "unit_cost": round(unit_cost, 2),
                "current_price": round(current_price, 2),
                "recommended_price": round(recommended_price, 2),
                "current_margin": round(current_margin * 100.0, 2),
                "recommended_margin": round(rec_margin * 100.0, 2),
                "price_change_percentage": round(price_change_pct * 100.0, 2),
                "elasticity_score": elasticity,
                "projected_volume_change_pct": round(qty_change_pct * 100.0, 2),
                "projected_revenue_impact": round(rev_impact, 2),
                "projected_profit_impact": round(prof_impact, 2),
                "recommendation_reason": reason,
                "confidence_score": confidence,
                "explainability": {
                    "method": "Scenario estimate using assumed price elasticity (not a fitted forecast)",
                    "factors": [
                        f"Assumed price elasticity: {elasticity}",
                        f"Projected volume change: {qty_change_pct * 100.0:.1f}%",
                        f"Unit cost: ${unit_cost:.2f}",
                        f"Stockout risk factor: {stockout_risk_score:.1f}%"
                    ]
                },
                "provenance": {
                    "source": "AnalyticsService.get_pricing_analysis",
                    "calculated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
                }
            })

        n_items = len(recommendations)
        avg_curr_m = (current_margin_sum / n_items) * 100.0 if n_items else 0.0
        avg_rec_m = (recommended_margin_sum / n_items) * 100.0 if n_items else 0.0

        return {
            "organization_id": organization_id,
            "average_current_margin": round(avg_curr_m, 2),
            "average_recommended_margin": round(avg_rec_m, 2),
            "estimated_revenue_impact": round(total_revenue_impact, 2),
            "estimated_profit_impact": round(total_profit_impact, 2),
            "excluded_missing_financial_data": missing_financial_data_count,
            "recommendations": recommendations
        }

    @classmethod
    def calculate_revenue_forecast(cls, db: Session, organization_id: Any) -> float:
        """
        Projects next 30 days of sales revenue using Exponential Smoothing run-rate.
        """
        from app.models.inventory import SalesRecord
        from app.services.forecasting_engine import ForecastingEngine
        
        thirty_days_ago = datetime.date.today() - datetime.timedelta(days=30)
        daily_revs = db.query(
            SalesRecord.date,
            func.sum(SalesRecord.revenue).label("daily_rev")
        ).filter(SalesRecord.organization_id == organization_id)\
         .filter(SalesRecord.date >= thirty_days_ago)\
         .group_by(SalesRecord.date)\
         .order_by(SalesRecord.date).all()
         
        revs = [float(row[1]) for row in daily_revs if row[1] is not None]
        forecast_res = ForecastingEngine.forecast_next_30_days(revs, method="exponential_smoothing")
        return forecast_res["forecasted_quantity"]

    @classmethod
    def get_dashboard_metrics(cls, db: Session, organization_id: int) -> Dict[str, Any]:
        """
        Aggregates all key metrics for the Phase 3 Dashboard API.
        Enforces a Single Source of Truth by reading explicitly from RecommendationTrace.
        """
        import uuid
        if isinstance(organization_id, str):
            organization_id = uuid.UUID(organization_id)
        from app.services.data_quality_service import DataQualityService
        DataQualityService.check_and_block_if_corrupted(db, organization_id)

        logger.info(f"Generating aligned dashboard metrics for Org: {organization_id}...")

        inventory_analysis = cls.get_inventory_analysis(db, organization_id)
        pricing_analysis = cls.get_pricing_analysis(db, organization_id)

        from app.models.recommendation_trace import RecommendationTrace
        traces = db.query(RecommendationTrace).filter(
            RecommendationTrace.organization_id == organization_id
        ).all()

        dead_stock_items = []
        stockout_predictions = []
        reorder_recommendations = []
        pricing_recommendations = []

        def _first_number(value, default=0.0):
            import re
            if isinstance(value, (int, float)):
                return float(value)
            match = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?", str(value or ""))
            return float(match.group(0).replace(",", "")) if match else default

        for trace in traces:
            metrics = trace.supporting_metrics or {}
            snapshot = trace.evidence_snapshot or {}
            observation = snapshot.get("observation", {}) if isinstance(snapshot, dict) else {}

            sku = metrics.get("sku") or metrics.get("SKU") or (trace.related_skus or ["UNKNOWN"])[0]
            name = metrics.get("name") or observation.get("product") or f"Product {sku}"
            confidence = trace.confidence_score * 100 if trace.confidence_score <= 1.0 else trace.confidence_score

            if trace.recommendation_type == "dead_stock":
                stock = _first_number(observation.get("current_inventory") or metrics.get("current_inventory"))
                dead_stock_items.append({
                    "sku": sku,
                    "name": name,
                    "stock_on_hand": int(stock),
                    "estimated_value": round(float(trace.estimated_financial_impact or 0.0), 2),
                    "business_impact": snapshot.get("business_impact"),
                    "financial_impact": snapshot.get("financial_impact"),
                    "recommended_action": snapshot.get("recommended_action"),
                })

            elif trace.recommendation_type == "low_stock":
                days_until_stockout = _first_number(observation.get("inventory_remaining_days"), 0.0)
                reorder_qty = _first_number(observation.get("recommended_reorder") or observation.get("reorder_quantity"), 0.0)
                stockout_predictions.append({
                    "sku": sku,
                    "name": name,
                    "days_until_stockout": days_until_stockout,
                    "confidence_score": confidence,
                    "explainability": trace.reasoning_chain,
                    "provenance": trace.source_datasets,
                    "estimated_revenue_at_risk": round(float(trace.estimated_financial_impact or 0.0), 2),
                    "business_impact": snapshot.get("business_impact"),
                    "financial_impact": snapshot.get("financial_impact"),
                    "recommended_action": snapshot.get("recommended_action"),
                })

                reorder_recommendations.append({
                    "sku": sku,
                    "name": name,
                    "recommended_reorder": int(reorder_qty),
                    "confidence_score": confidence,
                    "explainability": trace.reasoning_chain,
                    "provenance": trace.source_datasets,
                    "business_impact": snapshot.get("business_impact"),
                    "financial_impact": snapshot.get("financial_impact"),
                    "recommended_action": snapshot.get("recommended_action"),
                })

            elif trace.recommendation_type in ["margin", "optimization"]:
                pricing_recommendations.append({
                    "sku": sku,
                    "name": name,
                    "current_price": _first_number(observation.get("selling_price"), 0.0),
                    "recommended_price": _first_number(observation.get("selling_price"), 0.0),
                    "current_margin_percent": 0,
                    "reason": trace.action,
                    "confidence_score": confidence,
                    "explainability": trace.reasoning_chain,
                    "provenance": trace.source_datasets,
                    "business_impact": snapshot.get("business_impact"),
                    "financial_impact": snapshot.get("financial_impact"),
                    "recommended_action": snapshot.get("recommended_action"),
                })

        # Dynamic Capital reserve & risk metrics calculations
        from app.services.simulation_engine import SimulationEngine
        cf = SimulationEngine.simulate_cash_flow_forecast(30, organization_id, db)
        
        inventory_capital_requirements = cf.get("required_working_capital", 0.0)
        required_capital = cf.get("required_capital", 0.0)
        available_capital = cf.get("available_capital", 50000.0)
        capital_gap = cf.get("capital_gap", 0.0)
        
        # Calculate revenue forecast
        revenue_forecast = cls.calculate_revenue_forecast(db, organization_id)
        
        # Calculate risk engine scores
        stockout_risk = inventory_analysis["average_risk_score"]
        
        total_skus = inventory_analysis.get("total_skus", 0)
        dead_skus = inventory_analysis.get("dead_stock_skus", 0)
        inventory_risk_val = (dead_skus / total_skus * 100.0) if total_skus > 0 else 0.0
        
        cash_risk_val = (capital_gap / required_capital * 100.0) if required_capital > 0 else 0.0
        
        total_pricing_recs = len(pricing_recommendations)
        neg_margin_count = sum(1 for rec in pricing_recommendations if rec.get("current_margin_percent", 0.0) < 0.0)
        margin_risk_val = (neg_margin_count / total_pricing_recs * 100.0) if total_pricing_recs > 0 else 0.0
        
        def _get_risk_label(val: float) -> str:
            """
            Threshold classification logic:
            - Low: < 25.0%
            - Medium: 25.0% - 49.9%
            - High: 50.0% - 74.9%
            - Critical: >= 75.0%
            """
            if val >= 75.0:
                return "Critical"
            elif val >= 50.0:
                return "High"
            elif val >= 25.0:
                return "Medium"
            else:
                return "Low"

        risk_forecast = {
            "stockout_risk": f"{stockout_risk:.1f}%",
            "stockout_risk_label": _get_risk_label(stockout_risk),
            "cash_risk": f"{cash_risk_val:.1f}%",
            "cash_risk_label": _get_risk_label(cash_risk_val),
            "inventory_risk": f"{inventory_risk_val:.1f}%",
            "inventory_risk_label": _get_risk_label(inventory_risk_val),
            "margin_risk": f"{margin_risk_val:.1f}%",
            "margin_risk_label": _get_risk_label(margin_risk_val)
        }

        return {
            "inventory_risk_score": inventory_analysis["average_risk_score"],
            "dead_stock_items": dead_stock_items,
            "stockout_predictions": stockout_predictions,
            "reorder_recommendations": reorder_recommendations,
            "pricing_recommendations": pricing_recommendations,
            "estimated_profit_impact": pricing_analysis["estimated_profit_impact"],
            "inventory_capital_requirements": inventory_capital_requirements,
            "revenue_forecast": revenue_forecast,
            "risk_forecast": risk_forecast,
            "required_capital": required_capital,
            "available_capital": available_capital,
            "capital_gap": capital_gap
        }


# Register AnalyticsService inside Container
container.register_singleton("analytics_service", AnalyticsService)
