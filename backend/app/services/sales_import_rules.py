"""Classify incoming daily aggregates without guessing transaction identity."""


def snapshot_decision(existing_qty, existing_revenue, incoming_qty, incoming_revenue):
    if existing_qty is None:
        return "insert"
    if existing_qty == incoming_qty and abs(existing_revenue - incoming_revenue) <= 0.01:
        return "unchanged"
    return "conflict"


def validate_master_rows(df):
    import datetime
    import math
    import pandas as pd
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
