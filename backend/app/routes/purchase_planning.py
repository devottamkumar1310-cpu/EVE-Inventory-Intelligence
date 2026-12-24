"""Manager-authorized purchase planning and manual purchase order ledger."""
from collections import defaultdict
from datetime import datetime, timezone, timedelta, date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import func, text
from sqlalchemy.orm import Session, joinedload

from app.core.security import get_current_user_and_tenant, require_workspace_role
from app.core.rate_limiter import rate_limit
from app.database import get_db
from app.models.inventory import InventoryItem, SalesRecord
from app.models.purchase_order import PurchaseOrder
from app.models.organization import Organization
from app.fashion.inventory_math import daily_series_by_product, velocity, replenishment
from app.fashion.purchase_planning import allocate_budget, change_order

router = APIRouter(prefix="/api/inventory/purchasing", tags=["purchasing"])


class BudgetRequest(BaseModel):
    budget: float = Field(gt=0, le=1_000_000_000, allow_inf_nan=False)


class DraftRequest(BudgetRequest):
    request_id: UUID


class TransitionRequest(BaseModel):
    action: Literal["ordered", "cancel", "receive"]
    supplier: str | None = Field(default=None, max_length=255)
    expected_date: date | None = None
    receipts: dict[str, StrictInt] | None = None


def lock_workspace(db, org_id):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                   {"key": f"eve-purchasing:{org_id}"})


def serialize(order):
    return {"id": str(order.id), "supplier": order.supplier, "status": order.status,
            "expected_date": order.expected_date, "lines": order.lines,
            "created_at": order.created_at, "updated_at": order.updated_at}


def build_plan(db, org_id, budget):
    today = datetime.now(timezone.utc).date()
    rows = db.query(SalesRecord.product_id, SalesRecord.date, func.sum(SalesRecord.quantity)).filter(
        SalesRecord.organization_id == org_id, SalesRecord.date >= today - timedelta(days=90),
        SalesRecord.date < today
    ).group_by(SalesRecord.product_id, SalesRecord.date).all()
    histories = daily_series_by_product(rows, today)
    inbound = defaultdict(int)
    active = db.query(PurchaseOrder).filter(PurchaseOrder.organization_id == org_id,
        PurchaseOrder.status.in_(["draft", "ordered", "partial"])).all()
    # Reserve draft quantities too to prevent repeatedly creating identical
    # drafts; founders may cancel them to release the reservation.
    for order in active:
        for line in order.lines:
            inbound[line["product_id"]] += max(0, line["quantity"] - line["received_qty"])
    items = db.query(InventoryItem).options(joinedload(InventoryItem.product)).filter(
        InventoryItem.organization_id == org_id).all()
    candidates = []
    for item in items:
        product = item.product
        if product is None or item.stock_on_hand is None or item.stock_on_hand < 0:
            continue
        history = histories.get(product.id, [])[-30:]
        if len(history) < 7 or not any(history):
            continue
        stats = velocity(history)
        _, _, qty = replenishment(stats["avg"], stats["std_dev"], item.lead_time_days, item.stock_on_hand)
        if not qty:
            continue
        pid = str(product.id)
        candidates.append({"product_id": pid, "sku": product.sku, "name": product.name,
                           "supplier": (product.supplier_name or "Unassigned").strip()[:255] or "Unassigned",
                           "unit_cost": product.unit_cost, "selling_price": product.selling_price,
                           "suggested_qty": qty, "inbound_qty": inbound[pid],
                           "history_days": len(history)})
    plan = allocate_budget(candidates, budget)
    plan["note"] = "Single accounting currency only; planned/draft and confirmed inbound are reserved. No supplier MOQ, freight, tax, or delivery guarantee assumed."
    return plan


@router.post("/plan")
def plan(body: BudgetRequest, db: Session = Depends(get_db),
         ctx: dict = Depends(get_current_user_and_tenant),
         _role=Depends(require_workspace_role("manager")),
         _limit=Depends(rate_limit(requests=20, window_seconds=60))):
    return build_plan(db, ctx["organization_id"], body.budget)


@router.get("/orders")
def list_orders(db: Session = Depends(get_db), ctx: dict = Depends(get_current_user_and_tenant),
                _role=Depends(require_workspace_role("manager"))):
    orders = db.query(PurchaseOrder).filter(PurchaseOrder.organization_id == ctx["organization_id"]).order_by(
        PurchaseOrder.created_at.desc()).limit(100).all()
    return [serialize(order) for order in orders]


@router.post("/orders")
def create_drafts(body: DraftRequest, db: Session = Depends(get_db),
                  ctx: dict = Depends(get_current_user_and_tenant),
                  _role=Depends(require_workspace_role("manager")),
                  _limit=Depends(rate_limit(requests=10, window_seconds=60))):
    org = ctx["organization_id"]
    lock_workspace(db, org)
    workspace = db.query(Organization).filter(Organization.id == org).first()
    if not workspace or workspace.scenario_type is not None:
        raise HTTPException(409, "Use a merchant workspace to save purchase orders; demos support preview only.")
    previous = db.query(PurchaseOrder).filter(PurchaseOrder.organization_id == org,
        PurchaseOrder.request_id == body.request_id).all()
    if previous:
        return [serialize(row) for row in previous]
    # Recalculate inside the write transaction; don't trust client-supplied quantities or prices.
    result = build_plan(db, org, body.budget)
    groups = defaultdict(list)
    for line in result["lines"]:
        if line["quantity"] > 0:
            groups[line["supplier"]].append({k: line[k] for k in
                ("product_id", "sku", "name", "unit_cost", "quantity", "purchase_outlay") } | {"received_qty": 0})
    drafts = []
    for supplier, lines in groups.items():
        order = PurchaseOrder(organization_id=org, request_id=body.request_id, supplier_key=supplier, supplier=supplier,
                              status="draft", lines=lines)
        db.add(order)
        drafts.append(order)
    db.commit()
    return [serialize(row) for row in drafts]


@router.patch("/orders/{order_id}")
def transition(order_id: UUID, body: TransitionRequest, db: Session = Depends(get_db),
               ctx: dict = Depends(get_current_user_and_tenant),
               _role=Depends(require_workspace_role("manager")),
               _limit=Depends(rate_limit(requests=30, window_seconds=60))):
    org = ctx["organization_id"]
    lock_workspace(db, org)
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id,
        PurchaseOrder.organization_id == org).with_for_update().first()
    if not order:
        raise HTTPException(404, "Purchase order not found")
    try:
        if body.action == "ordered" and order.status == "draft":
            supplier = (body.supplier or order.supplier).strip()
            if not supplier or supplier == "Unassigned":
                raise ValueError("Assign a real supplier before marking ordered")
            if body.expected_date is None:
                raise ValueError("Enter the confirmed expected delivery date")
            order.supplier = supplier
            order.expected_date = body.expected_date
        order.status, order.lines = change_order(order.status, order.lines, body.action, body.receipts)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    return serialize(order)


class RecoveryRequest(BaseModel):
    discount_percent: float = Field(ge=0, le=90, allow_inf_nan=False)
    sellthrough_percent: float = Field(ge=0, le=100, allow_inf_nan=False)


@router.post("/recovery")
def recovery(body: RecoveryRequest, db: Session = Depends(get_db),
             ctx: dict = Depends(get_current_user_and_tenant),
             _role=Depends(require_workspace_role("manager")),
             _limit=Depends(rate_limit(requests=20, window_seconds=60))):
    from app.fashion.purchase_planning import clearance_scenario
    org = ctx["organization_id"]
    today = datetime.now(timezone.utc).date()
    rows = db.query(SalesRecord.product_id, SalesRecord.date, func.sum(SalesRecord.quantity)).filter(
        SalesRecord.organization_id == org, SalesRecord.date >= today - timedelta(days=90),
        SalesRecord.date < today
    ).group_by(SalesRecord.product_id, SalesRecord.date).all()
    histories = daily_series_by_product(rows, today)
    items = db.query(InventoryItem).options(joinedload(InventoryItem.product)).filter(
        InventoryItem.organization_id == org, InventoryItem.stock_on_hand > 0).all()
    result = []
    unknown_history = 0
    for item in items:
        product = item.product
        if not product:
            continue
        recent = histories.get(product.id, [])[-30:]
        if len(recent) < 30:
            unknown_history += 1
            continue
        if any(recent):
            continue
        scenario = clearance_scenario(item.stock_on_hand, product.unit_cost, product.selling_price,
                                      body.discount_percent, body.sellthrough_percent)
        result.append({"sku": product.sku, "name": product.name, "stock": item.stock_on_hand,
                       **scenario})
    return {"lines": result, "unknown_history_count": unknown_history,
            "note": "Scenario only; assumes selected sell-through, excludes fees and taxes, and does not change prices or inventory."}
