from datetime import datetime
import uuid
from sqlalchemy import Column, UUID, String, DateTime, Date, JSON, ForeignKey, UniqueConstraint
from app.database import Base


class PurchaseOrder(Base):
    """Manual supplier order ledger. Receipts do not mutate Shopify stock."""
    __tablename__ = "purchase_orders"
    __table_args__ = (UniqueConstraint("organization_id", "request_id", "supplier_key", name="uq_purchase_plan_request_supplier"),)
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    request_id = Column(UUID(as_uuid=True), nullable=False)
    supplier_key = Column(String(255), nullable=False)
    supplier = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="draft", index=True)
    expected_date = Column(Date, nullable=True)
    lines = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
