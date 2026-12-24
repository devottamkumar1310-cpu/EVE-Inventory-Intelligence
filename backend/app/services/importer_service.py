import logging
import datetime
import math
import pandas as pd
from typing import List, Dict, Any, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from collections import defaultdict
from app.services.sales_import_rules import snapshot_decision
from app.models.product import Product
from app.models.inventory import InventoryItem, SalesRecord
from app.models.supplier import Supplier

logger = logging.getLogger("eve.services.importer_service")

# Import variant detection
try:
    from app.fashion.variant_detector import detect_variants
except ImportError:
    detect_variants = None

class ImporterService:
    """
    Extensible service for validating, transforming, and importing business datasets
    into EVE's tenant-scoped database structure. Designed to evolve into a user-facing
    import module.
    """

    @staticmethod
    def lock_sales_workspace(db, org_id):
        # Same key as Shopify's snapshot writer: protect checks and inserts.
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                       {"key": f"eve-shopify:{org_id}"})

    @classmethod
    def persist_sales_snapshots(cls, db, org_id, sales_records):
        """One daily aggregate per product. Reject ambiguous overlaps atomically.

        Without a transaction/order ID, an overlapping CSV cannot be proven
        additive. Identical daily quantities/revenue are treated as a replay;
        different totals require explicit reconciliation rather than lost data.
        """
        aggregates = defaultdict(lambda: [0, 0.0])
        for record in sales_records:
            total = aggregates[(record.product_id, record.date)]
            total[0] += record.quantity
            total[1] += record.revenue
        if not aggregates:
            return []
        db.flush()
        ids = list({pid for pid, _ in aggregates})
        days = {day for _, day in aggregates}
        existing = {}
        for start in range(0, len(ids), 500):
            rows = db.query(SalesRecord.product_id, SalesRecord.date, func.sum(SalesRecord.quantity),
                            func.sum(SalesRecord.revenue)).filter(
                SalesRecord.organization_id == org_id,
                SalesRecord.product_id.in_(ids[start:start + 500]),
                SalesRecord.date >= min(days), SalesRecord.date <= max(days),
            ).group_by(SalesRecord.product_id, SalesRecord.date).all()
            existing.update({(pid, day): (qty, revenue) for pid, day, qty, revenue in rows})
        errors = []
        inserts = []
        for (pid, day), (qty, revenue) in aggregates.items():
            old_qty, old_revenue = existing.get((pid, day), (None, 0.0))
            decision = snapshot_decision(old_qty, old_revenue, qty, revenue)
            if decision == "conflict":
                errors.append({"row": 0, "column": "date", "value": day.isoformat(),
                               "message": f"Sales overlap for product {pid}: existing {old_qty} units; file {qty}. Reconcile the full day before importing."})
            elif decision == "insert":
                inserts.append(SalesRecord(organization_id=org_id, product_id=pid, date=day,
                    quantity=qty, revenue=round(revenue, 2), unit_price=round(revenue / qty, 2) if qty else 0))
        if errors:
            db.rollback()
            return errors
        db.add_all(inserts)
        return []

    @staticmethod
    def validate_schema(df: pd.DataFrame, required_fields: List[str]) -> Tuple[bool, List[str]]:
        """
        Validates that a DataFrame contains the required header fields (case-insensitive).
        Returns (is_valid, missing_fields).
        """
        df.columns = [c.strip().lower() for c in df.columns]
        missing = [f for f in required_fields if f not in df.columns]
        return len(missing) == 0, missing

    # Shopify's native exports use their own header vocabulary. Merchants
    # download these straight from Shopify admin and upload them to us, so
    # they must import without the merchant editing a single cell.
    #
    # Covers both:
    #   - Products export  (Handle, Title, Variant SKU, Variant Inventory Qty, ...)
    #   - Inventory export (Handle, Title, SKU, Available, On hand, ...)
    SHOPIFY_COLUMN_ALIASES = {
        # Identity
        "variant_sku": "sku",
        "sku": "sku",
        "variant_barcode": "barcode",
        # Naming
        "title": "name",
        "product_title": "name",
        "item_name": "name",
        "product_name": "name",
        "product": "name",
        # Category
        "type": "category",
        "product_type": "category",
        "product_category": "category",
        # Quantity — Shopify uses several depending on which report you export
        "variant_inventory_qty": "quantity",
        "available": "quantity",
        "on_hand": "quantity",
        "stock_on_hand": "quantity",
        "inventory_quantity": "quantity",
        "stock": "quantity",
        "qty": "quantity",
        # Money
        "variant_price": "selling_price",
        "price": "selling_price",
        "selling_price": "selling_price",
        "cost_per_item": "unit_cost",
        "variant_cost": "unit_cost",
        "cost": "unit_cost",
        "unit_cost": "unit_cost",
        # Supplier
        "vendor": "supplier",
        "supplier_name": "supplier",
        # Sales
        "sales_qty": "sales_quantity",
        "sold_qty": "sales_quantity",
        "qty_sold": "sales_quantity",
        "units_sold": "sales_quantity",
    }

    @classmethod
    def normalize_shopify_export(cls, df: pd.DataFrame) -> pd.DataFrame:
        """
        Rewrites a native Shopify CSV export into EVE's canonical column names.

        Beyond renaming, this handles two Shopify quirks that would otherwise
        silently corrupt an import:

        1. Grouped rows — in a products export only the FIRST row of each
           `handle` carries Title/Vendor/Type. Every subsequent variant row
           leaves them blank. Forward-filling within the handle group is what
           stops 80% of a catalogue importing with an empty product name.

        2. Variant identity — a bare title like "Classic Tee" repeats across
           every size/colour. We append the Option values so the fashion
           variant detector can actually see "Classic Tee — M / Black".

        Safe to run on non-Shopify files: unknown columns pass through
        untouched and missing columns are simply skipped.
        """
        # Canonical header form: lowercase, underscores, no punctuation noise
        # ("Body (HTML)" -> "body_html", "Variant Inventory Qty" -> "variant_inventory_qty")
        def _clean(col: str) -> str:
            cleaned = str(col).strip().lower()
            for ch in ("(", ")", "[", "]", ":", "/"):
                cleaned = cleaned.replace(ch, " ")
            return "_".join(cleaned.split())

        df.columns = [_clean(c) for c in df.columns]

        is_shopify_export = "handle" in df.columns or "variant_sku" in df.columns

        # 1. Forward-fill product-level fields down each handle group.
        if is_shopify_export and "handle" in df.columns:
            group_fields = [f for f in ("title", "vendor", "type", "product_category") if f in df.columns]
            if group_fields:
                df[group_fields] = df.groupby("handle")[group_fields].ffill()

        # 2. Build a variant-aware display name before `title` is renamed.
        option_value_cols = [
            c for c in ("option1_value", "option2_value", "option3_value") if c in df.columns
        ]
        if is_shopify_export and "title" in df.columns and option_value_cols:
            def _compose_name(row) -> str:
                base = str(row.get("title") or "").strip()
                parts = [
                    str(row[c]).strip()
                    for c in option_value_cols
                    if pd.notna(row.get(c)) and str(row[c]).strip() not in ("", "Default Title")
                ]
                return f"{base} — {' / '.join(parts)}" if base and parts else base

            df["title"] = df.apply(_compose_name, axis=1)

        # 3a. Resolve the Type/Product Category collision in favour of `type`.
        #     For fashion, Shopify's "Type" (Tops, Outerwear) is the useful
        #     signal; "Product Category" is their broad taxonomy ("Apparel"),
        #     which is too coarse to segment a catalogue by. Keep the taxonomy
        #     under a non-colliding name rather than discarding it.
        if "type" in df.columns and "product_category" in df.columns:
            df = df.rename(columns={"product_category": "product_taxonomy"})

        # 3b. Rename to canonical names.
        #    Several source headers can map to the same target (Shopify ships
        #    both "Type" and "Product Category"). Only the first match wins —
        #    renaming both would produce a duplicate column, and df["category"]
        #    would then return a DataFrame instead of a Series downstream.
        claimed = {c for c in df.columns if c in cls.SHOPIFY_COLUMN_ALIASES.values()}
        rename_map = {}
        for col in df.columns:
            target = cls.SHOPIFY_COLUMN_ALIASES.get(col)
            if not target or target == col or target in claimed:
                continue
            rename_map[col] = target
            claimed.add(target)
        if rename_map:
            df = df.rename(columns=rename_map)

        # 4. Fall back to `handle` for SKU when a merchant exports without SKUs.
        #    An unidentifiable row is worse than a synthetic-but-stable id.
        if "sku" not in df.columns and "handle" in df.columns:
            df["sku"] = df["handle"].astype(str)
        elif "sku" in df.columns and "handle" in df.columns:
            missing_sku = df["sku"].isna() | (df["sku"].astype(str).str.strip().isin(["", "nan"]))
            if missing_sku.any():
                suffix = df.groupby("handle").cumcount().astype(str)
                df.loc[missing_sku, "sku"] = (
                    df.loc[missing_sku, "handle"].astype(str) + "-" + suffix[missing_sku]
                )

        # 5. Drop Shopify's image-only continuation rows — they repeat a handle
        #    with no variant data and would import as phantom zero-stock SKUs.
        if is_shopify_export and "image_src" in df.columns and "quantity" in df.columns:
            phantom = df["quantity"].isna() & df.get("selling_price", pd.Series(index=df.index)).isna()
            if phantom.any():
                df = df[~phantom].copy()

        if is_shopify_export:
            logger.info(
                f"Shopify export detected — normalized {len(rename_map)} columns, {len(df)} rows retained."
            )

        return df

    @classmethod
    def import_inventory(cls, db: Session, org_id: Any, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Ingests product catalog and current stock levels with strict validation.
        Required: sku, name
        Optional: category, stock_on_hand/quantity/stock, lead_time_days
        """
        import uuid
        if isinstance(org_id, str):
            try:
                org_id = uuid.UUID(org_id)
            except ValueError:
                pass
        # Accept native Shopify exports here too — a merchant who picks the
        # "inventory" upload should not hit a different parser than "master".
        df = cls.normalize_shopify_export(df)

        # 1. Missing columns validation
        is_valid, missing = cls.validate_schema(df, ["sku", "name"])
        if not is_valid:
            return {
                "status": "error",
                "total_rows": len(df),
                "valid_rows": 0,
                "invalid_rows": len(df),
                "duplicate_rows": 0,
                "missing_columns": missing,
                "errors": [{"row": 0, "column": "headers", "value": None, "message": f"Missing required columns: {missing}"}]
            }

        errors = []
        total_rows = len(df)
        df = df.reset_index(drop=True)
        
        # 2. Duplicate rows validation (check duplicate SKUs in the CSV file itself)
        duplicate_rows_count = 0
        if "sku" in df.columns:
            normalized_skus = df["sku"].astype("string").str.strip()
            duplicates = normalized_skus.duplicated(keep=False)
            duplicate_rows_count = normalized_skus.duplicated(keep="first").sum()
            
        for index, row in df.iterrows():
            row_num = index + 1
            
            # Check SKU duplicate
            if "sku" in df.columns and duplicates.iloc[index]:
                errors.append({
                    "row": row_num,
                    "column": "sku",
                    "value": str(row.get("sku")),
                    "message": "Duplicate SKU value in import file."
                })
                continue
                
            # SKU and Name validations
            sku_val = row.get("sku")
            if pd.isna(sku_val) or str(sku_val).strip() == "":
                errors.append({"row": row_num, "column": "sku", "value": None, "message": "SKU cannot be empty."})
                continue
            
            name_val = row.get("name")
            if pd.isna(name_val) or str(name_val).strip() == "":
                errors.append({"row": row_num, "column": "name", "value": None, "message": "Product Name cannot be empty."})
                continue

            # Stock level validations
            for alias in ["stock_on_hand", "quantity", "stock"]:
                if alias in df.columns:
                    stock_val = row[alias]
                    if pd.isna(stock_val):
                        errors.append({"row": row_num, "column": alias, "value": None, "message": "Stock level cannot be empty."})
                    else:
                        try:
                            val = float(stock_val)
                            if not math.isfinite(val) or not val.is_integer():
                                raise ValueError("not a whole number")
                            if val < 0:
                                errors.append({"row": row_num, "column": alias, "value": str(stock_val), "message": "Stock level cannot be negative."})
                        except (ValueError, TypeError):
                            errors.append({"row": row_num, "column": alias, "value": str(stock_val), "message": "Stock level must be a valid integer."})
                    break
            
            # Lead time validations
            if "lead_time_days" in df.columns:
                lt_val = row["lead_time_days"]
                if not pd.isna(lt_val):
                    try:
                        val = float(lt_val)
                        if not math.isfinite(val) or not val.is_integer():
                            raise ValueError("not a whole number")
                        if val < 0:
                            errors.append({"row": row_num, "column": "lead_time_days", "value": str(lt_val), "message": "Lead time cannot be negative."})
                    except (ValueError, TypeError):
                        errors.append({"row": row_num, "column": "lead_time_days", "value": str(lt_val), "message": "Lead time must be a valid integer."})

        if "reorder_point" in df.columns:
            for index, raw in df["reorder_point"].items():
                if not pd.isna(raw):
                    try:
                        value = float(raw)
                        if not math.isfinite(value) or value < 0 or not value.is_integer():
                            raise ValueError()
                    except (TypeError, ValueError):
                        errors.append({"row": index + 1, "column": "reorder_point", "value": str(raw), "message": "Reorder point must be a nonnegative whole number."})

        if errors:
            return {
                "status": "error",
                "total_rows": total_rows,
                "valid_rows": total_rows - len({e["row"] for e in errors}),
                "invalid_rows": len({e["row"] for e in errors}),
                "duplicate_rows": int(duplicate_rows_count),
                "missing_columns": [],
                "errors": errors
            }

        # Pass 2: Upsert records
        cls.lock_sales_workspace(db, org_id)
        products_cache = {p.sku: p for p in db.query(Product).filter(Product.organization_id == org_id).all()}
        existing_items = db.query(InventoryItem).filter(InventoryItem.organization_id == org_id).all()
        inventory_cache = {item.product_id: item for item in existing_items}
        
        success_count = 0
        for index, row in df.iterrows():
            sku = str(row["sku"]).strip()
            name = str(row["name"]).strip()
            category = str(row.get("category", "General")).strip()
            
            stock = None
            for alias in ["stock_on_hand", "quantity", "stock"]:
                if alias in df.columns:
                    stock = int(float(row[alias]))
                    break
                    
            lead_time = int(float(row["lead_time_days"])) if "lead_time_days" in df.columns and not pd.isna(row["lead_time_days"]) else None
            
            product = products_cache.get(sku)
            if not product:
                product = Product(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    sku=sku,
                    name=name,
                    category=category,
                    selling_price=0.0,
                    unit_cost=0.0
                )
                db.add(product)
                products_cache[sku] = product
            else:
                product.name = name
                product.category = category
            
            # Apply explicit CSV columns for variant fields if present
            if "size" in df.columns and not pd.isna(row.get("size")):
                product.size = str(row["size"]).strip()
            if "color" in df.columns and not pd.isna(row.get("color")):
                product.color = str(row["color"]).strip()
            if "parent_product_id" in df.columns and not pd.isna(row.get("parent_product_id")):
                product.parent_product_id = str(row["parent_product_id"]).strip()
                
            inventory_item = inventory_cache.get(product.id)
            if not inventory_item:
                inventory_item = InventoryItem(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    product_id=product.id
                )
                db.add(inventory_item)
                inventory_cache[product.id] = inventory_item
                
            if stock is not None:
                inventory_item.stock_on_hand = stock
            if lead_time is not None:
                inventory_item.lead_time_days = lead_time
            if "reorder_point" in df.columns and not pd.isna(row.get("reorder_point")):
                inventory_item.reorder_point = int(float(row["reorder_point"]))
            elif inventory_item.reorder_point is None and stock is not None:
                inventory_item.reorder_point = max(5, int(stock * 0.1))
            success_count += 1
            
        db.flush()
        
        # Auto-detect variants from product names (if no explicit columns provided)
        has_explicit_variants = "parent_product_id" in df.columns
        if not has_explicit_variants and detect_variants:
            product_list = [{"sku": str(r["sku"]).strip(), "name": str(r["name"]).strip()} for _, r in df.iterrows()]
            detection = detect_variants(product_list)
            for group in detection.variant_groups:
                for variant in group.variants:
                    prod = products_cache.get(variant.sku)
                    if prod and not prod.parent_product_id:
                        prod.parent_product_id = variant.parent_product_id
                        if variant.size and not prod.size:
                            prod.size = variant.size
                        if variant.color and not prod.color:
                            prod.color = variant.color
        
        db.commit()
        return {
            "status": "success",
            "processed_count": success_count,
            "total_rows": total_rows,
            "valid_rows": total_rows,
            "invalid_rows": 0,
            "duplicate_rows": int(duplicate_rows_count),
            "missing_columns": [],
            "errors": []
        }


    @classmethod
    def import_sales(cls, db: Session, org_id: Any, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Ingests order sales logs with strict validation.
        Required: sku, date, quantity/qty
        Optional: unit_price/price, revenue/sales
        """
        import uuid
        if isinstance(org_id, str):
            try:
                org_id = uuid.UUID(org_id)
            except ValueError:
                pass
        list(df.columns)
        df.columns = [c.strip().lower() for c in df.columns]
        
        # 1. Schema check
        is_valid, missing = cls.validate_schema(df, ["sku", "date"])
        if not is_valid:
            return {
                "status": "error",
                "total_rows": len(df),
                "valid_rows": 0,
                "invalid_rows": len(df),
                "duplicate_rows": 0,
                "missing_columns": missing,
                "errors": [{"row": 0, "column": "headers", "value": None, "message": f"Missing required columns: {missing}"}]
            }

        # Check quantity column is present
        qty_cols = [c for c in ["quantity", "qty"] if c in df.columns]
        if not qty_cols:
            return {
                "status": "error",
                "total_rows": len(df),
                "valid_rows": 0,
                "invalid_rows": len(df),
                "duplicate_rows": 0,
                "missing_columns": ["quantity/qty"],
                "errors": [{"row": 0, "column": "headers", "value": None, "message": "Missing quantity or qty column."}]
            }
        qty_col = qty_cols[0]

        errors = []
        total_rows = len(df)
        df = df.reset_index(drop=True)
        
        # Check duplicate rows (exact duplicate order lines in CSV)
        duplicate_rows_count = df.duplicated().sum()
        
        # Pass 1: Validations
        parsed_dates = {}
        for index, row in df.iterrows():
            row_num = index + 1
            
            sku_val = row.get("sku")
            if pd.isna(sku_val) or str(sku_val).strip() == "":
                errors.append({"row": row_num, "column": "sku", "value": None, "message": "SKU cannot be empty."})
                continue
                
            date_val = row.get("date")
            if pd.isna(date_val) or str(date_val).strip() == "":
                errors.append({"row": row_num, "column": "date", "value": None, "message": "Date cannot be empty."})
                continue
                
            # Date validation
            date_str = str(date_val).strip()
            parsed_date = None
            for date_fmt in ["%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y", "%d/%m/%Y"]:
                try:
                    parsed_date = datetime.datetime.strptime(date_str, date_fmt).date()
                    break
                except ValueError:
                    continue
            if parsed_date is None:
                errors.append({"row": row_num, "column": "date", "value": date_str, "message": f"Unable to parse date: '{date_str}'."})
            elif parsed_date > datetime.date.today():
                errors.append({"row": row_num, "column": "date", "value": date_str, "message": "Sales dates cannot be in the future."})
            else:
                parsed_dates[index] = parsed_date
            
            # Quantity validation
            qty_val = row[qty_col]
            if pd.isna(qty_val):
                errors.append({"row": row_num, "column": qty_col, "value": None, "message": "Quantity cannot be empty."})
            else:
                try:
                    val = float(qty_val)
                    if not math.isfinite(val) or not val.is_integer():
                        raise ValueError("not a whole number")
                    if val < 0:
                        errors.append({"row": row_num, "column": qty_col, "value": str(qty_val), "message": "Quantity cannot be negative."})
                except (ValueError, TypeError):
                    errors.append({"row": row_num, "column": qty_col, "value": str(qty_val), "message": "Quantity must be an integer."})

            # Unit Price validation (if exists)
            for alias in ["unit_price", "price", "selling_price"]:
                if alias in df.columns:
                    p_val = row[alias]
                    if not pd.isna(p_val):
                        try:
                            val = float(p_val)
                            if not math.isfinite(val):
                                raise ValueError("not finite")
                            if val < 0:
                                errors.append({"row": row_num, "column": alias, "value": str(p_val), "message": "Price cannot be negative."})
                        except (ValueError, TypeError):
                            errors.append({"row": row_num, "column": alias, "value": str(p_val), "message": "Price must be a valid float value."})
                    break

            # Revenue validation (if exists)
            for alias in ["revenue", "sales"]:
                if alias in df.columns:
                    r_val = row[alias]
                    if not pd.isna(r_val):
                        try:
                            val = float(r_val)
                            if not math.isfinite(val):
                                raise ValueError("not finite")
                            if val < 0:
                                errors.append({"row": row_num, "column": alias, "value": str(r_val), "message": "Revenue cannot be negative."})
                        except (ValueError, TypeError):
                            errors.append({"row": row_num, "column": alias, "value": str(r_val), "message": "Revenue must be a valid float value."})
                    break

        if errors:
            return {
                "status": "error",
                "total_rows": total_rows,
                "valid_rows": total_rows - len({e["row"] for e in errors}),
                "invalid_rows": len({e["row"] for e in errors}),
                "duplicate_rows": int(duplicate_rows_count),
                "missing_columns": [],
                "errors": errors
            }

        # Pass 2: Save to DB
        cls.lock_sales_workspace(db, org_id)
        products_cache = {p.sku: p for p in db.query(Product).filter(Product.organization_id == org_id).all()}
        sales_to_add = []
        success_count = 0
        
        for index, row in df.iterrows():
            sku = str(row["sku"]).strip()
            date_val = parsed_dates[index]
            quantity = int(float(row[qty_col]))
            
            product = products_cache.get(sku)
            if not product:
                product = Product(
                    id=uuid.uuid4(),
                    organization_id=org_id,
                    sku=sku,
                    name=f"Product {sku}",
                    category="General",
                    selling_price=0.0,
                    unit_cost=0.0
                )
                db.add(product)
                products_cache[sku] = product
                
            price = product.selling_price
            for alias in ["unit_price", "price", "selling_price"]:
                if alias in df.columns:
                    if not pd.isna(row[alias]):
                        price = float(row[alias])
                        break
                        
            revenue = quantity * price
            for alias in ["revenue", "sales"]:
                if alias in df.columns:
                    if not pd.isna(row[alias]):
                        revenue = float(row[alias])
                        break
                        
            sales_record = SalesRecord(
                organization_id=org_id,
                product_id=product.id,
                date=date_val,
                quantity=quantity,
                unit_price=price,
                revenue=revenue
            )
            sales_to_add.append(sales_record)
            success_count += 1
            
        overlap_errors = cls.persist_sales_snapshots(db, org_id, sales_to_add)
        if overlap_errors:
            return {"status": "error", "total_rows": total_rows, "valid_rows": 0,
                    "invalid_rows": total_rows, "duplicate_rows": 0, "missing_columns": [], "errors": overlap_errors}
        db.commit()
        return {
            "status": "success",
            "processed_count": success_count,
            "total_rows": total_rows,
            "valid_rows": total_rows,
            "invalid_rows": 0,
            "duplicate_rows": int(duplicate_rows_count),
            "missing_columns": [],
            "errors": []
        }

    @classmethod
    def import_costs(cls, db: Session, org_id: Any, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Ingests supplier and product cost profiles with strict validation.
        Required: sku
        Optional: unit_cost/cost, selling_price/price, supplier_name/supplier
        """
        import uuid
        if isinstance(org_id, str):
            try:
                org_id = uuid.UUID(org_id)
            except ValueError:
                pass
        list(df.columns)
        df.columns = [c.strip().lower() for c in df.columns]
        
        # 1. Schema Check
        is_valid, missing = cls.validate_schema(df, ["sku"])
        if not is_valid:
            return {
                "status": "error",
                "total_rows": len(df),
                "valid_rows": 0,
                "invalid_rows": len(df),
                "duplicate_rows": 0,
                "missing_columns": missing,
                "errors": [{"row": 0, "column": "headers", "value": None, "message": f"Missing required columns: {missing}"}]
            }

        # Check at least one cost field is present
        cost_cols = [c for c in ["unit_cost", "cost"] if c in df.columns]
        if not cost_cols:
            return {
                "status": "error",
                "total_rows": len(df),
                "valid_rows": 0,
                "invalid_rows": len(df),
                "duplicate_rows": 0,
                "missing_columns": ["unit_cost/cost"],
                "errors": [{"row": 0, "column": "headers", "value": None, "message": "Missing unit_cost or cost column."}]
            }
        cost_col = cost_cols[0]

        errors = []
        total_rows = len(df)
        df = df.reset_index(drop=True)
        
        # Check duplicate rows
        duplicate_rows_count = 0
        if "sku" in df.columns:
            normalized_skus = df["sku"].astype("string").str.strip()
            duplicates = normalized_skus.duplicated(keep=False)
            duplicate_rows_count = normalized_skus.duplicated(keep="first").sum()

        for index, row in df.iterrows():
            row_num = index + 1
            
            # Check SKU duplicate
            if "sku" in df.columns and duplicates.iloc[index]:
                errors.append({
                    "row": row_num,
                    "column": "sku",
                    "value": str(row.get("sku")),
                    "message": "Duplicate SKU value in import file."
                })
                continue
                
            sku_val = row.get("sku")
            if pd.isna(sku_val) or str(sku_val).strip() == "":
                errors.append({"row": row_num, "column": "sku", "value": None, "message": "SKU cannot be empty."})
                continue
                
            # Cost validation
            c_val = row[cost_col]
            if pd.isna(c_val):
                errors.append({"row": row_num, "column": cost_col, "value": None, "message": "Cost value cannot be empty."})
            else:
                try:
                    val = float(c_val)
                    if not math.isfinite(val):
                        raise ValueError("not finite")
                    if val < 0:
                        errors.append({"row": row_num, "column": cost_col, "value": str(c_val), "message": "Unit cost cannot be negative."})
                except (ValueError, TypeError):
                    errors.append({"row": row_num, "column": cost_col, "value": str(c_val), "message": "Unit cost must be a valid float value."})

            # Selling Price validation (if exists)
            for alias in ["selling_price", "price"]:
                if alias in df.columns:
                    sp_val = row[alias]
                    if not pd.isna(sp_val):
                        try:
                            val = float(sp_val)
                            if not math.isfinite(val):
                                raise ValueError("not finite")
                            if val < 0:
                                errors.append({"row": row_num, "column": alias, "value": str(sp_val), "message": "Selling price cannot be negative."})
                        except (ValueError, TypeError):
                            errors.append({"row": row_num, "column": alias, "value": str(sp_val), "message": "Selling price must be a valid float value."})
                    break

            # Supplier name validation (if exists)
            for alias in ["supplier_name", "supplier", "vendor"]:
                if alias in df.columns:
                    s_val = row[alias]
                    if not pd.isna(s_val) and str(s_val).strip() == "":
                        errors.append({"row": row_num, "column": alias, "value": "", "message": "Supplier name cannot be empty."})
                    break

        if errors:
            return {
                "status": "error",
                "total_rows": total_rows,
                "valid_rows": total_rows - len({e["row"] for e in errors}),
                "invalid_rows": len({e["row"] for e in errors}),
                "duplicate_rows": int(duplicate_rows_count),
                "missing_columns": [],
                "errors": errors
            }

        # Pass 2: Save to DB
        cls.lock_sales_workspace(db, org_id)
        products_cache = {p.sku: p for p in db.query(Product).filter(Product.organization_id == org_id).all()}
        suppliers_cache = {s.name: s for s in db.query(Supplier).filter(Supplier.organization_id == org_id).all()}
        success_count = 0
        
        for index, row in df.iterrows():
            sku = str(row["sku"]).strip()
            unit_cost = float(row[cost_col])
            
            selling_price = 0.0
            for alias in ["selling_price", "price"]:
                if alias in df.columns:
                    if not pd.isna(row[alias]):
                        selling_price = float(row[alias])
                        break
                        
            supplier_name = "Default Supplier"
            for alias in ["supplier_name", "supplier", "vendor"]:
                if alias in df.columns:
                    if not pd.isna(row[alias]):
                        supplier_name = str(row[alias]).strip()
                        break
                        
            product = products_cache.get(sku)
            if not product:
                product = Product(
                    organization_id=org_id,
                    sku=sku,
                    name=f"Product {sku}",
                    category="General"
                )
                db.add(product)
                db.flush()
                products_cache[sku] = product
                
            product.unit_cost = unit_cost
            if selling_price > 0:
                product.selling_price = selling_price
            product.supplier_name = supplier_name
            
            supplier = suppliers_cache.get(supplier_name)
            if not supplier:
                supplier = Supplier(
                    organization_id=org_id,
                    name=supplier_name,
                    location="Domestic",
                    lead_time_days=15,
                    minimum_order_qty=50,
                    reliability_score=0.95
                )
                db.add(supplier)
                db.flush()
                suppliers_cache[supplier_name] = supplier
                
            success_count += 1
            
        db.commit()
        return {
            "status": "success",
            "processed_count": success_count,
            "total_rows": total_rows,
            "valid_rows": total_rows,
            "invalid_rows": 0,
            "duplicate_rows": int(duplicate_rows_count),
            "missing_columns": [],
            "errors": []
        }

    @staticmethod
    def validate_master_rows(df):
        errors = []
        if "sku" not in df.columns:
            return [{"row": 0, "column": "sku", "value": None, "message": "Missing SKU column."}]
        for index, row in df.reset_index(drop=True).iterrows():
            sku = row.get("sku")
            if pd.isna(sku) or not str(sku).strip():
                errors.append({"row": index + 1, "column": "sku", "value": None, "message": "SKU cannot be empty."})
            for field in ("quantity", "sales_quantity", "unit_cost", "selling_price", "revenue", "lead_time_days", "reorder_point"):
                raw = row.get(field)
                if raw is None or pd.isna(raw):
                    continue
                try:
                    value = float(raw)
                    if not math.isfinite(value) or value < 0 or (field in ("quantity", "sales_quantity", "lead_time_days", "reorder_point") and not value.is_integer()):
                        raise ValueError()
                except (ValueError, TypeError):
                    errors.append({"row": index + 1, "column": field, "value": str(raw), "message": "Invalid nonnegative numeric value."})
            raw_date = row.get("date")
            if not pd.isna(row.get("sales_quantity")) and (raw_date is None or pd.isna(raw_date)):
                errors.append({"row": index + 1, "column": "date", "value": None, "message": "Sales quantity requires a date."})
            if raw_date is not None and not pd.isna(raw_date):
                parsed = pd.to_datetime(raw_date, errors="coerce")
                if pd.isna(parsed) or parsed.date() > datetime.date.today():
                    errors.append({"row": index + 1, "column": "date", "value": str(raw_date), "message": "Invalid or future sales date."})
                if "sales_quantity" not in df.columns or pd.isna(row.get("sales_quantity")):
                    errors.append({"row": index + 1, "column": "sales_quantity", "value": None, "message": "Dated sales require a separate sales_quantity column; stock quantity is not sales."})
        return errors

    @classmethod
    def import_master(cls, db: Session, org_id: Any, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Unified ingestion: parses sku, name, quantity, cost, price, date, supplier.
        """
        import uuid
        if isinstance(org_id, str):
            try:
                org_id = uuid.UUID(org_id)
            except ValueError:
                pass
        
        # Handles both EVE's own template and native Shopify exports, which is
        # the flow the product actually instructs merchants to use.
        df = cls.normalize_shopify_export(df)

        is_valid, missing = cls.validate_schema(df, ["sku"])
        if not is_valid:
            return {
                "status": "error", "total_rows": len(df), "valid_rows": 0, "invalid_rows": len(df),
                "duplicate_rows": 0, "missing_columns": missing,
                "errors": [{"row": 0, "column": "headers", "value": None, "message": f"Missing required columns: {missing}"}]
            }

        validation_errors = cls.validate_master_rows(df)
        if validation_errors:
            invalid = len({error["row"] for error in validation_errors})
            return {"status": "error", "total_rows": len(df), "valid_rows": max(0, len(df) - invalid),
                    "invalid_rows": invalid, "duplicate_rows": 0, "missing_columns": [], "errors": validation_errors}
        total_rows = len(df)
        df = df.reset_index(drop=True)
        
        cls.lock_sales_workspace(db, org_id)
        products_cache = {p.sku: p for p in db.query(Product).filter(Product.organization_id == org_id).all()}
        existing_items = db.query(InventoryItem).filter(InventoryItem.organization_id == org_id).all()
        inventory_cache = {item.product_id: item for item in existing_items}
        {s.name: s for s in db.query(Supplier).filter(Supplier.organization_id == org_id).all()}
        
        sales_to_add = []
        success_count = 0
        
        for index, row in df.iterrows():
            sku = str(row.get("sku")).strip()
            if not sku or sku == "nan": continue
            
            # Upsert Product
            product = products_cache.get(sku)
            if not product:
                product = Product(
                    id=uuid.uuid4(), organization_id=org_id, sku=sku,
                    name=str(row.get("name", f"Product {sku}")).strip() or f"Product {sku}",
                    category=str(row.get("category", "General")).strip() or "General",
                    selling_price=0.0, unit_cost=0.0
                )
                db.add(product)
                db.flush()
                products_cache[sku] = product
            else:
                if "name" in df.columns and not pd.isna(row["name"]): product.name = str(row["name"]).strip()
                if "category" in df.columns and not pd.isna(row["category"]): product.category = str(row["category"]).strip()
            
            if "unit_cost" in df.columns and not pd.isna(row["unit_cost"]): product.unit_cost = float(row["unit_cost"])
            if "selling_price" in df.columns and not pd.isna(row["selling_price"]): product.selling_price = float(row["selling_price"])
            if "supplier_name" in df.columns and not pd.isna(row["supplier_name"]): product.supplier_name = str(row["supplier_name"]).strip()
            
            # Apply explicit CSV columns for variant fields
            if "size" in df.columns and not pd.isna(row.get("size", float("nan"))): product.size = str(row["size"]).strip()
            if "color" in df.columns and not pd.isna(row.get("color", float("nan"))): product.color = str(row["color"]).strip()
            if "parent_product_id" in df.columns and not pd.isna(row.get("parent_product_id", float("nan"))): product.parent_product_id = str(row["parent_product_id"]).strip()
            
            # Upsert Inventory Item
            inventory_item = inventory_cache.get(product.id)
            if not inventory_item and "quantity" in df.columns and not pd.isna(row["quantity"]):
                inventory_item = InventoryItem(id=uuid.uuid4(), organization_id=org_id, product_id=product.id)
                db.add(inventory_item)
                inventory_cache[product.id] = inventory_item
            
            if "quantity" in df.columns and not pd.isna(row["quantity"]):
                inventory_item.stock_on_hand = int(float(row["quantity"]))
                if inventory_item.reorder_point is None:
                    inventory_item.reorder_point = max(5, int(inventory_item.stock_on_hand * 0.1))
                
            if inventory_item and "lead_time_days" in df.columns and not pd.isna(row.get("lead_time_days")):
                inventory_item.lead_time_days = int(float(row["lead_time_days"]))
            if inventory_item and "reorder_point" in df.columns and not pd.isna(row.get("reorder_point")):
                inventory_item.reorder_point = int(float(row["reorder_point"]))

            # Sales Record
            if "date" in df.columns and "sales_quantity" in df.columns:
                date_val = row.get("date")
                if not pd.isna(date_val):
                    try:
                        parsed_date = pd.to_datetime(date_val).date()
                        
                        sales_qty_col = "sales_quantity" if "sales_quantity" in df.columns else "quantity"
                        sqty = int(float(row[sales_qty_col]))
                        if sqty >= 0:
                            rev = sqty * product.selling_price
                            if "revenue" in df.columns and not pd.isna(row["revenue"]):
                                rev = float(row["revenue"])
                            sales_record = SalesRecord(
                                organization_id=org_id, product_id=product.id,
                                date=parsed_date, quantity=sqty,
                                unit_price=product.selling_price, revenue=rev
                            )
                            sales_to_add.append(sales_record)
                    except (ValueError, TypeError, AttributeError):
                        db.rollback()
                        raise ValueError(f"Invalid sales data on row {index + 1}")
            
            success_count += 1
            
        overlap_errors = cls.persist_sales_snapshots(db, org_id, sales_to_add)
        if overlap_errors:
            return {"status": "error", "total_rows": total_rows, "valid_rows": 0,
                    "invalid_rows": total_rows, "duplicate_rows": 0, "missing_columns": [], "errors": overlap_errors}
        
        db.flush()
        
        # Auto-detect variants from product names (if no explicit columns provided)
        has_explicit_variants = "parent_product_id" in df.columns
        if not has_explicit_variants and detect_variants:
            product_list = []
            for _, r in df.iterrows():
                sku_val = str(r.get("sku", "")).strip()
                name_val = str(r.get("name", f"Product {sku_val}")).strip()
                if sku_val and sku_val != "nan":
                    product_list.append({"sku": sku_val, "name": name_val})
            if product_list:
                detection = detect_variants(product_list)
                for group in detection.variant_groups:
                    for variant in group.variants:
                        prod = products_cache.get(variant.sku)
                        if prod and not prod.parent_product_id:
                            prod.parent_product_id = variant.parent_product_id
                            if variant.size and not prod.size:
                                prod.size = variant.size
                            if variant.color and not prod.color:
                                prod.color = variant.color
            
        db.commit()
        return {
            "status": "success", "processed_count": success_count, "total_rows": total_rows,
            "valid_rows": total_rows, "invalid_rows": 0, "duplicate_rows": 0,
            "missing_columns": [], "errors": []
        }
