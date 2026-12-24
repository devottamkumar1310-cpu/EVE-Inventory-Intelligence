"""No-network SQLite integration checks for the new purchase ledger."""
from datetime import datetime, timezone, timedelta, date
from uuid import uuid4, UUID
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
import app.models
from app.models.organization import Organization
from app.models.inventory import InventoryItem, SalesRecord
from app.models.product import Product
from app.routes.purchase_planning import DraftRequest, TransitionRequest, create_drafts, transition, list_orders


@pytest.fixture
def workspace():
    engine = create_engine("sqlite:///:memory:")
    for table in ("organizations", "products", "inventory_items", "sales_records", "purchase_orders"):
        Base.metadata.tables[table].create(engine)
    session = sessionmaker(bind=engine)
    with session() as db:
        org, other, product = uuid4(), uuid4(), uuid4()
        db.add_all([Organization(id=org, name="One", slug="one"),
                    Organization(id=other, name="Two", slug="two")])
        db.flush()
        db.add(Product(id=product, organization_id=org, sku="TEE", name="Shirt",
                       category="Tops", unit_cost=10, selling_price=20, supplier_name="Supplier"))
        db.flush()
        db.add(InventoryItem(organization_id=org, product_id=product,
                             stock_on_hand=1, lead_time_days=10))
        today = datetime.now(timezone.utc).date()
        for day in range(1, 31):
            db.add(SalesRecord(organization_id=org, product_id=product,
                               date=today - timedelta(days=day), quantity=3,
                               unit_price=20, revenue=60))
        db.commit()
        yield db, org, other, product
    engine.dispose()


def test_draft_is_idempotent_and_tenant_scoped(workspace):
    db, org, other, _ = workspace
    ctx = {"organization_id": org}
    body = DraftRequest(budget=100, request_id=uuid4())
    rows = create_drafts(body, db=db, ctx=ctx)
    assert len(rows) == 1
    assert rows[0]["lines"][0]["quantity"] == 10
    assert create_drafts(body, db=db, ctx=ctx)[0]["id"] == rows[0]["id"]
    assert list_orders(db=db, ctx={"organization_id": other}) == []
    with pytest.raises(HTTPException) as exc:
        transition(UUID(rows[0]["id"]), TransitionRequest(action="cancel"),
                   db=db, ctx={"organization_id": other})
    assert exc.value.status_code == 404


def test_receipts_do_not_mutate_stock(workspace):
    db, org, _, product = workspace
    ctx = {"organization_id": org}
    row = create_drafts(DraftRequest(budget=100, request_id=uuid4()), db=db, ctx=ctx)[0]
    key = UUID(row["id"])
    row = transition(key, TransitionRequest(action="ordered", expected_date=date.today() + timedelta(days=10)), db=db, ctx=ctx)
    assert row["status"] == "ordered"
    row = transition(key, TransitionRequest(action="receive", receipts={str(product): 4}), db=db, ctx=ctx)
    assert row["status"] == "partial"
    row = transition(key, TransitionRequest(action="receive", receipts={str(product): 10}), db=db, ctx=ctx)
    assert row["status"] == "received"
    assert db.query(InventoryItem).filter_by(product_id=product).one().stock_on_hand == 1
