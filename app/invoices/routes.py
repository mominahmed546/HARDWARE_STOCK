from datetime import date, datetime
from io import BytesIO

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import login_required

from app import app
from app.cogs import list_sold_line_cost_sql, purchase_unit_cost_join, sold_line_cost_sql
from app.db import get_db_connection
from app.wa_api import is_configured as wa_api_configured
from app.wa_api import send_file_bytes as wa_send_file
from app.whatsapp import public_file_url, whatsapp_url
from app.tenancy import next_owner_no, next_table_id, owner_sql, request_user_id
from app.payments import (
    add_invoice_payment,
    clear_invoice_payments,
    delete_invoice_payment,
    ensure_invoice_payments_table,
    invoice_paid_total,
    list_invoice_payments,
    live_previous_balance_sql,
    paid_ratio_sql,
    pay_invoice_remaining,
    normalize_payment_method,
    recalculate_invoice_previous_balances,
    refresh_invoice_settlement,
    remaining_due,
)
from app.perf import pagination_meta, parse_page, parse_page_size
from app.list_pdf import build_tabular_list_pdf, format_money
from app.validators import (
    ValidationErrors,
    clean_date,
    clean_optional_string,
    clean_positive_decimal,
    clean_positive_int,
    clean_select_id,
    clean_phone,
)

invoices_bp = Blueprint("invoices", __name__, url_prefix="/invoices")
_INVOICE_SCHEMA_READY = False

MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def _invoice_list_years(cursor):
    cursor.execute(
        f"""
        SELECT DISTINCT YEAR([Date]) AS InvoiceYear
        FROM Invoices
        WHERE {owner_sql()}
        ORDER BY InvoiceYear DESC
        """
    )
    years = [int(row.InvoiceYear) for row in cursor.fetchall() if row.InvoiceYear]
    current_year = date.today().year
    if current_year not in years:
        years.insert(0, current_year)
    return years or [current_year]


def _invoice_list_period_from_request(years):
    month_raw = request.args.get("month", "", type=str)
    selected_month = None
    if month_raw:
        try:
            selected_month = int(month_raw)
            if selected_month < 1 or selected_month > 12:
                selected_month = None
        except (TypeError, ValueError):
            selected_month = None

    selected_year = request.args.get("year", default=date.today().year, type=int)
    if years and selected_year not in years:
        selected_year = years[0]

    return selected_month, selected_year


def _ensure_previous_balance_column(db, cursor):
    cursor.execute(
        """
        ALTER TABLE Customers
        ADD COLUMN IF NOT EXISTS PreviousBalance NUMERIC(12, 2) DEFAULT 0
        """
    )
    db.commit()


def _ensure_invoice_payment_status_column(db, cursor):
    cursor.execute(
        """
        ALTER TABLE Invoices
        ADD COLUMN IF NOT EXISTS PaymentStatus VARCHAR(20) DEFAULT 'Unpaid'
        """
    )
    cursor.execute(
        """
        UPDATE Invoices
        SET PaymentStatus = 'Unpaid'
        WHERE PaymentStatus IS NULL OR BTRIM(PaymentStatus) = ''
        """
    )
    db.commit()


def _ensure_invoice_previous_balance_column(db, cursor):
    cursor.execute(
        """
        ALTER TABLE Invoices
        ADD COLUMN IF NOT EXISTS PreviousBalance NUMERIC(12, 2) DEFAULT 0
        """
    )
    db.commit()


def _ensure_invoice_settlement_columns(db, cursor):
    cursor.execute(
        """
        ALTER TABLE Invoices
        ADD COLUMN IF NOT EXISTS CashReceived NUMERIC(12, 2) DEFAULT 0
        """
    )
    cursor.execute(
        """
        ALTER TABLE Invoices
        ADD COLUMN IF NOT EXISTS NetBalance NUMERIC(12, 2) DEFAULT 0
        """
    )
    db.commit()


def _ensure_sales_return_tables(db, cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS SalesReturns (
            SalesReturnID SERIAL PRIMARY KEY,
            InvoiceID INTEGER NOT NULL REFERENCES Invoices(InvoiceID) ON DELETE CASCADE,
            ReturnDate TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            TotalAmount NUMERIC(12, 2) NOT NULL,
            Notes VARCHAR(255)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS SalesReturnDetails (
            SalesReturnDetailID SERIAL PRIMARY KEY,
            SalesReturnID INTEGER NOT NULL REFERENCES SalesReturns(SalesReturnID) ON DELETE CASCADE,
            InvoiceDetailID INTEGER,
            ItemID INTEGER NOT NULL REFERENCES Item(ItemID),
            Particulars VARCHAR(255),
            Qty INTEGER NOT NULL,
            Rate NUMERIC(12, 2) NOT NULL,
            LineAmount NUMERIC(12, 2) NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sales_returns_invoice_id
        ON SalesReturns (InvoiceID)
        """
    )
    db.commit()


def _ensure_invoice_schema(db, cursor):
    global _INVOICE_SCHEMA_READY
    if _INVOICE_SCHEMA_READY:
        return
    _ensure_previous_balance_column(db, cursor)
    _ensure_invoice_payment_status_column(db, cursor)
    _ensure_invoice_previous_balance_column(db, cursor)
    _ensure_invoice_settlement_columns(db, cursor)
    _ensure_invoice_date_is_timestamp(db, cursor)
    ensure_invoice_payments_table(db, cursor)
    _ensure_sales_return_tables(db, cursor)
    _INVOICE_SCHEMA_READY = True


def _invoice_settlement(previous_balance, total_amount, paid_amount=0):
    """Cash received is money paid on this invoice; net includes previous balance."""
    previous_balance = float(previous_balance or 0)
    total_amount = float(total_amount or 0)
    paid_amount = float(paid_amount or 0)
    cash_received = paid_amount
    net_balance = previous_balance + total_amount - cash_received
    if net_balance < 0:
        net_balance = 0.0
    return cash_received, net_balance


def _load_invoice_record(cursor, invoice_id):
    prev_sql = live_previous_balance_sql("i")
    cursor.execute(
        f"""
        SELECT
            i.InvoiceID,
            i.CustomerID,
            i.[Date] AS InvoiceDate,
            COALESCE(i.TotalAmount, 0) AS TotalAmount,
            ({prev_sql}) AS PreviousBalance,
            COALESCE(i.PaymentStatus, 'Unpaid') AS PaymentStatus,
            COALESCE(i.CashReceived, 0) AS PaidAmount,
            COALESCE(i.CashReceived, 0) AS CashReceived,
            GREATEST(
                ({prev_sql})
                    + COALESCE(i.TotalAmount, 0)
                    - COALESCE(i.CashReceived, 0),
                0
            ) AS NetBalance,
            GREATEST(COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0), 0) AS RemainingAmount,
            c.CustomerName,
            c.ContactNo
        FROM Invoices i
        JOIN Customers c ON c.CustomerID = i.CustomerID
        WHERE i.InvoiceID = ? AND {owner_sql("i")}
        """,
        (invoice_id,),
    )
    return cursor.fetchone()


def _ensure_invoice_date_is_timestamp(db, cursor):
    """Migrate the date column from DATE to TIMESTAMP WITH TIME ZONE if needed."""
    from app.db import using_sqlite

    if using_sqlite():
        # SQLite has flexible typing; leave the column as-is.
        return
    cursor.execute(
        """
        SELECT data_type FROM information_schema.columns
        WHERE table_name = 'invoices' AND column_name = 'date'
        """
    )
    row = cursor.fetchone()
    if row and str(row[0]).lower() in ("date",):
        cursor.execute(
            "ALTER TABLE invoices ALTER COLUMN date TYPE TIMESTAMP USING date::TIMESTAMP"
        )
        db.commit()


def _validate_invoice_header(form, errors):
    prev_bal_raw = form.get("previous_balance", "0") or "0"
    try:
        prev_bal = float(prev_bal_raw)
        if prev_bal < 0:
            prev_bal = 0.0
    except (ValueError, TypeError):
        prev_bal = 0.0

    return {
        "invoice_date": clean_date(form.get("invoice_date"), "invoice_date", errors, label="Invoice date"),
        "customer_id": clean_select_id(form.get("customer_id"), "customer_id", errors, label="Customer"),
        "previous_balance": prev_bal,
    }


def _invoice_lines_from_form(form):
    item_ids = form.getlist("item_id[]")
    quantities = form.getlist("quantity[]")
    rates = form.getlist("rate[]")

    line_count = max(len(item_ids), len(quantities), len(rates), 1)
    lines = []

    for index in range(line_count):
        lines.append(
            {
                "item_id": item_ids[index] if index < len(item_ids) else "",
                "quantity": quantities[index] if index < len(quantities) else "",
                "rate": rates[index] if index < len(rates) else "",
            }
        )

    return lines


def _default_invoice_lines():
    return [{"item_id": "", "quantity": "1", "rate": "0"}]


def _validate_invoice_lines(form, cursor, errors, extra_stock_by_item=None):
    lines = _invoice_lines_from_form(form)
    valid_lines = []
    requested_qty_by_item = {}
    extra_stock_by_item = extra_stock_by_item or {}

    if not any(line["item_id"] or line["quantity"] or line["rate"] for line in lines):
        errors.add("item_id[]", "At least one item is required.")
        return lines, valid_lines

    for line in lines:
        item_id = line["item_id"]
        quantity = line["quantity"]
        rate = line["rate"]

        if not item_id and not quantity and not rate:
            continue

        if not item_id or not quantity or not rate:
            errors.add("item_id[]", "Each item row must include an item, quantity, and sale rate.")
            break

        item_value = clean_select_id(item_id, "item_id[]", errors, label="Item")
        quantity_value = clean_positive_int(quantity, "quantity[]", errors, min_val=1, label="Quantity")
        rate_value = clean_positive_decimal(rate, "rate[]", errors, label="Sale rate")

        if not errors.valid:
            break

        cursor.execute(
            f"SELECT ItemID, ItemName, Qty FROM Item WHERE ItemID = ? AND {owner_sql()}",
            (item_value,),
        )
        item = cursor.fetchone()

        if not item:
            errors.add("item_id[]", "Selected item was not found.")
            break

        available_qty = int(item.Qty or 0) + int(extra_stock_by_item.get(item_value, 0) or 0)
        requested_qty_by_item[item_value] = requested_qty_by_item.get(item_value, 0) + quantity_value
        if requested_qty_by_item[item_value] > available_qty:
            errors.add("quantity[]", f"Only {available_qty} item(s) are available for {item.ItemName}.")
            break

        valid_lines.append(
            {
                "item_id": item_value,
                "item_name": item.ItemName,
                "quantity": quantity_value,
                "rate": rate_value,
                "total": quantity_value * rate_value,
            }
        )

    if errors.valid and not valid_lines:
        errors.add("item_id[]", "At least one valid item line is required.")

    return lines, valid_lines


def _other_invoices_unpaid_total(cursor, customer_id, exclude_invoice_id=None):
    """Sum of GREATEST(total - paid, 0) across a customer's other invoices.

    This is the same "other invoices" component that gets folded into the
    Previous Balance field shown/edited on the invoice form (see
    _load_invoice_form_data). It must be backed back out before persisting
    whatever the form submits into Customers.PreviousBalance, otherwise every
    invoice created/edited (or "Save Previous Balance" click) that leaves the
    pre-filled default untouched permanently bakes other invoices' remaining
    dues into the customer's baseline - which the ledger and this same
    pre-fill then both add on top of again, compounding with every invoice.
    """
    exclude_filter = ""
    params = [customer_id]
    if exclude_invoice_id is not None:
        exclude_filter = "AND i.InvoiceID <> ?"
        params.append(exclude_invoice_id)

    cursor.execute(
        f"""
        SELECT COALESCE(
            SUM(GREATEST(COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0), 0)),
            0
        ) AS UnpaidTotal
        FROM Invoices i
        WHERE i.CustomerID = ? {exclude_filter} AND {owner_sql("i")}
        """,
        params,
    )
    row = cursor.fetchone()
    return float(row.UnpaidTotal or 0) if row else 0.0


def _legacy_previous_balance(cursor, customer_id, submitted_previous_balance, exclude_invoice_id=None):
    """Back out the "other invoices" component before saving to Customers.

    See _other_invoices_unpaid_total for why this is necessary.
    """
    other_unpaid = _other_invoices_unpaid_total(cursor, customer_id, exclude_invoice_id=exclude_invoice_id)
    return max(float(submitted_previous_balance or 0) - other_unpaid, 0.0)


def _load_invoice_form_data(cursor, extra_item_ids=None, exclude_invoice_id=None):
    unpaid_filter = ""
    unpaid_params = []
    if exclude_invoice_id is not None:
        unpaid_filter = "WHERE i.InvoiceID <> ?"
        unpaid_params.append(exclude_invoice_id)

    cursor.execute(
        f"""
        SELECT
            c.CustomerID,
            c.CustomerName,
            COALESCE(c.PreviousBalance, 0)
                + COALESCE(unpaid.UnpaidTotal, 0) AS PreviousBalance
        FROM Customers c
        LEFT JOIN (
            SELECT
                i.CustomerID,
                SUM(
                    GREATEST(
                        COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0),
                        0
                    )
                ) AS UnpaidTotal
            FROM Invoices i
            {unpaid_filter}
            {"AND" if unpaid_filter else "WHERE"} {owner_sql("i")}
            GROUP BY i.CustomerID
        ) unpaid ON unpaid.CustomerID = c.CustomerID
        WHERE {owner_sql("c")}
        ORDER BY c.CustomerName
        """,
        unpaid_params,
    )
    customers = cursor.fetchall()

    extra_item_ids = [int(item_id) for item_id in (extra_item_ids or []) if item_id]
    if extra_item_ids:
        placeholders = ",".join("?" * len(extra_item_ids))
        cursor.execute(
            f"""
            SELECT ItemID, ItemName, SaleRate, Qty
            FROM Item
            WHERE ({owner_sql()}) AND (Qty > 0 OR ItemID IN ({placeholders}))
            ORDER BY ItemName
            """,
            extra_item_ids,
        )
    else:
        cursor.execute(
            f"""
            SELECT ItemID, ItemName, SaleRate, Qty
            FROM Item
            WHERE Qty > 0 AND {owner_sql()}
            ORDER BY ItemName
            """
        )
    items = cursor.fetchall()

    return customers, items


def _invoice_date_iso(value):
    """Normalize any stored invoice date to YYYY-MM-DD for form/storage use."""
    if not value:
        return date.today().isoformat()
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")

    value = str(value).strip()
    # Handle ISO with T and optional timezone, e.g. 2026-08-17T10:33:44+05:00
    cleaned = value.replace("T", " ")
    if "+" in cleaned[10:] or cleaned.endswith("Z"):
        cleaned = cleaned[:19]
    for date_format in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned[:19], date_format).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return date.today().isoformat()


def _invoice_date_display(value):
    """Show dates as DD/MM/YYYY so the user can type them the same way."""
    iso = _invoice_date_iso(value)
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return date.today().strftime("%d/%m/%Y")


def _invoice_time(value):
    if hasattr(value, "time"):
        return value.time()
    return datetime.now().time()


def _existing_invoice_stock(cursor, invoice_id):
    cursor.execute(
        """
        SELECT ItemID, Qty
        FROM InvoiceDetails
        WHERE InvoiceID = ?
        """,
        (invoice_id,),
    )
    extra_stock_by_item = {}
    extra_item_ids = []
    for row in cursor.fetchall():
        item_id = row.ItemID
        extra_item_ids.append(item_id)
        extra_stock_by_item[item_id] = extra_stock_by_item.get(item_id, 0) + int(row.Qty or 0)
    return extra_stock_by_item, extra_item_ids


def _invoice_lines_from_details(cursor, invoice_id):
    cursor.execute(
        """
        SELECT ItemID, Qty, Rate
        FROM InvoiceDetails
        WHERE InvoiceID = ?
        ORDER BY DetailID
        """,
        (invoice_id,),
    )
    lines = [
        {
            "item_id": str(row.ItemID or ""),
            "quantity": str(row.Qty or 1),
            "rate": str(row.Rate or 0),
        }
        for row in cursor.fetchall()
    ]
    return lines or _default_invoice_lines()


def _invoice_returnable_lines(cursor, invoice_id):
    cursor.execute(
        """
        SELECT DetailID, ItemID, Particulars, Qty, Rate
        FROM InvoiceDetails
        WHERE InvoiceID = ?
        ORDER BY DetailID
        """,
        (invoice_id,),
    )
    return cursor.fetchall()


def _load_in_kind_form_data(cursor):
    cursor.execute(
        f"""
        SELECT
            COALESCE(
                MIN(CASE WHEN i.Qty > 0 THEN i.ItemID END),
                MIN(CASE WHEN i.PurchaseRate > 0 OR i.SaleRate > 0 THEN i.ItemID END),
                MIN(i.ItemID)
            ) AS ItemID,
            MIN(i.ItemName) AS ItemName,
            i.CategoryID,
            c.CategoryName,
            MAX(i.PurchaseRate) AS PurchaseRate,
            MAX(i.SaleRate) AS SaleRate,
            SUM(i.Qty) AS Qty
        FROM Item i
        LEFT JOIN Category c ON i.CategoryID = c.CategoryID
        WHERE {owner_sql("i")}
        GROUP BY LOWER(LTRIM(RTRIM(i.ItemName))), i.CategoryID, c.CategoryName
        ORDER BY MIN(i.ItemName), c.CategoryName
        """
    )
    items = cursor.fetchall()
    cursor.execute(
        f"SELECT CategoryID, CategoryName FROM Category WHERE {owner_sql()} ORDER BY CategoryName"
    )
    categories = cursor.fetchall()
    return items, categories


def _default_in_kind_rows():
    return [
        {
            "item_mode": "existing",
            "item_id": "",
            "item_name": "",
            "category_id": "",
            "quantity": "1",
            "purchase_rate": "0",
            "sale_rate": "0",
        }
    ]


def _in_kind_rows_from_form(form):
    item_modes = form.getlist("item_mode[]")
    item_ids = form.getlist("item_id[]")
    item_names = form.getlist("item_name[]")
    category_ids = form.getlist("category_id[]")
    quantities = form.getlist("quantity[]")
    purchase_rates = form.getlist("purchase_rate[]")
    sale_rates = form.getlist("sale_rate[]")
    row_count = max(
        len(item_modes),
        len(item_ids),
        len(item_names),
        len(category_ids),
        len(quantities),
        len(purchase_rates),
        len(sale_rates),
        1,
    )
    rows = []
    for index in range(row_count):
        rows.append(
            {
                "item_mode": item_modes[index] if index < len(item_modes) else "existing",
                "item_id": item_ids[index] if index < len(item_ids) else "",
                "item_name": item_names[index] if index < len(item_names) else "",
                "category_id": category_ids[index] if index < len(category_ids) else "",
                "quantity": quantities[index] if index < len(quantities) else "",
                "purchase_rate": purchase_rates[index] if index < len(purchase_rates) else "",
                "sale_rate": sale_rates[index] if index < len(sale_rates) else "",
            }
        )
    return rows


def _pdf_escape(value):
    return str(value).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _format_date_dmy(value):
    if not value:
        return ""

    if hasattr(value, "strftime"):
        return value.strftime("%d/%m/%Y")

    value = str(value).strip()
    for date_format in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y"):
        try:
            return datetime.strptime(value[:19], date_format).strftime("%d/%m/%Y")
        except ValueError:
            continue

    return value


def _load_invoice_pdf_details(cursor, invoice_id):
    cursor.execute(
        """
        SELECT Particulars, Qty, Rate, (Qty * Rate) AS TotalAmount
        FROM InvoiceDetails
        WHERE InvoiceID = ?
        """,
        (invoice_id,),
    )
    return cursor.fetchall()


def _send_invoice_pdf(invoice, details, invoice_id, as_attachment=False):
    pdf = _build_invoice_pdf(invoice, details)
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=as_attachment,
        download_name=f"invoice_{invoice_id}.pdf",
    )


def _format_datetime_for_invoice(value):
    if not value:
        return ""

    if hasattr(value, "strftime"):
        return value.strftime("%d/%m/%Y %I:%M:%S %p")

    value = str(value).strip()
    for date_format in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value[:19], date_format)
            return parsed.strftime("%d/%m/%Y %I:%M:%S %p")
        except ValueError:
            continue

    return value


def _wrap_text(text_str, max_chars):
    """Split text_str into lines of at most max_chars characters, breaking on spaces."""
    words = text_str.split()
    lines = []
    current = ""
    for word in words:
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= max_chars:
            current += " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines if lines else [""]


def _build_invoice_pdf(invoice, details):
    commands = []
    details = list(details)

    # A4 portrait: 595 × 842 pt
    receipt_width = 595
    receipt_height = 842
    line_h = 10
    max_name_chars = 42

    def text(x, y, value, size=9, font="F1", color=None):
        if color:
            r, g, b = color
            commands.append(f"{r:.3f} {g:.3f} {b:.3f} rg")
        commands.append(f"BT /{font} {size} Tf {x} {y} Td ({_pdf_escape(value)}) Tj ET")
        if color:
            commands.append("0 0 0 rg")

    def line(x1, y1, x2, y2):
        commands.append(f"0.6 w {x1} {y1} m {x2} {y2} l S")

    def rect(x, y, width, height):
        commands.append(f"0.6 w {x} {y} {width} {height} re S")

    def filled_rect(x, y, width, height, r, g, b):
        commands.append(
            f"{r:.3f} {g:.3f} {b:.3f} rg "
            f"{x} {y} {width} {height} re f "
            f"0 0 0 rg"
        )
        commands.append(f"0.6 w {x} {y} {width} {height} re S")

    def money(value):
        return f"{float(value or 0):,.2f}"

    def text_right(x, y, value, size=9, font="F1", color=None):
        value = str(value)
        approx_width = len(value) * (size * 0.5)
        text(max(2, x - approx_width), y, value, size, font, color=color)

    def text_center(x_center, y, value, size=9, font="F1"):
        value = str(value)
        approx_width = len(value) * (size * 0.5)
        text(max(2, x_center - (approx_width / 2)), y, value, size, font)

    x_left = 14
    x_right = receipt_width - 14
    y = receipt_height - 26

    customer_name = str(invoice.CustomerName or "N/A")
    contact_no = str(getattr(invoice, "ContactNo", "") or "")
    previous_balance = float(getattr(invoice, "PreviousBalance", 0) or 0)

    text_center(receipt_width / 2, y, "EUROGLASS HARDWARE", 14, "F2")
    y -= 12
    text_center(receipt_width / 2, y, "Ph: 0300-5411417", 8, "F1")
    y -= 10
    line(x_left, y, x_right, y)
    y -= 12

    text(x_left, y, "Invoice", 10, "F2")
    text(x_left + 60, y, str(invoice.InvoiceID), 10, "F2")
    text(x_left + 120, y, "DATED", 10, "F2")
    text(x_left + 168, y, _format_datetime_for_invoice(invoice.InvoiceDate), 8, "F1")
    y -= 11
    text(x_left, y, f"Customer: {customer_name}", 10, "F2")
    y -= 10
    if contact_no:
        text(x_left, y, contact_no, 8, "F1")
        y -= 10
    line(x_left, y, x_right, y)
    y -= 12

    table_x = x_left
    table_w = x_right - x_left

    # Column layout: # | PRODUCT NAME | QTY | RATE | TOTAL  (A4 widths)
    col_sr_w = 24
    col_sr_right = table_x + col_sr_w
    col_product_right = col_sr_right + 280
    col_qty_right = col_product_right + 44
    col_rate_right = col_qty_right + 90
    col_total_right = table_x + table_w

    header_y = y
    row_h = 18
    # Light grey header — black text, prints clearly
    filled_rect(table_x, header_y - row_h + 4, table_w, row_h, 0.88, 0.88, 0.88)
    line(col_sr_right,      header_y - row_h + 4, col_sr_right,      header_y + 4)
    line(col_product_right, header_y - row_h + 4, col_product_right, header_y + 4)
    line(col_qty_right,     header_y - row_h + 4, col_qty_right,     header_y + 4)
    line(col_rate_right,    header_y - row_h + 4, col_rate_right,    header_y + 4)
    text_center(table_x + col_sr_w / 2,                                    header_y - 8, "#",            8, "F2")
    text_center(col_sr_right + (col_product_right - col_sr_right) / 2,     header_y - 8, "PRODUCT NAME", 9, "F2")
    text_center(col_product_right + (col_qty_right - col_product_right) / 2, header_y - 8, "QTY",        9, "F2")
    text_center(col_qty_right + (col_rate_right - col_qty_right) / 2,      header_y - 8, "RATE",         9, "F2")
    text_center(col_rate_right + (col_total_right - col_rate_right) / 2,   header_y - 8, "AMOUNT",       9, "F2")
    y = header_y - row_h - 2

    if not details:
        rect(table_x, y - row_h + 4, table_w, row_h)
        text(col_sr_right + 4, y - 8, "No items", 8, "F1")
        y -= row_h
    else:
        for index, detail in enumerate(details, start=1):
            item_name = str(detail.Particulars or "Item")
            name_lines = _wrap_text(item_name, max_name_chars)
            dyn_row_h = max(18, 6 + len(name_lines) * line_h)

            rect(table_x, y - dyn_row_h + 4, table_w, dyn_row_h)
            line(col_sr_right,      y - dyn_row_h + 4, col_sr_right,      y + 4)
            line(col_product_right, y - dyn_row_h + 4, col_product_right, y + 4)
            line(col_qty_right,     y - dyn_row_h + 4, col_qty_right,     y + 4)
            line(col_rate_right,    y - dyn_row_h + 4, col_rate_right,    y + 4)

            mid_y = y - (dyn_row_h / 2) + 2
            text_center(table_x + col_sr_w / 2, mid_y, str(index), 8, "F1")

            text_y = y - 8
            for name_line in name_lines:
                text(col_sr_right + 4, text_y, name_line, 8, "F1")
                text_y -= line_h

            text_right(col_qty_right - 4,  mid_y, str(detail.Qty),          8, "F1")
            text_right(col_rate_right - 4, mid_y, money(detail.Rate),       8, "F1")
            text_right(col_total_right - 4, mid_y, money(detail.TotalAmount), 8, "F1")
            y -= dyn_row_h

    y -= 12
    items_count = len(details)
    total_amount = float(invoice.TotalAmount or 0)
    if hasattr(invoice, "CashReceived") and hasattr(invoice, "NetBalance"):
        cash_received = float(invoice.CashReceived or 0)
        net_balance = float(invoice.NetBalance or 0)
    else:
        paid_amount = float(getattr(invoice, "PaidAmount", 0) or 0)
        cash_received, net_balance = _invoice_settlement(
            previous_balance,
            total_amount,
            paid_amount,
        )

    invoice_due = max(total_amount - cash_received, 0)

    # ── Footer table ─────────────────────────────────────────────────────────
    # Box spans only from col_qty_right to col_total_right (no empty left cells).
    # One divider at col_rate_right separates label from amount.
    # TOTAL and Net Balance: grey fill + bold text (Net Balance in red).
    row_h_footer = 18
    footer_w = col_total_right - col_qty_right
    net_balance_red = (0.86, 0.08, 0.24)  # #dc2626

    def footer_row(label, amount_str, highlight=False, color=None):
        nonlocal y
        bx = col_qty_right           # box starts at RATE column left edge
        if highlight:
            filled_rect(bx, y - row_h_footer + 4, footer_w, row_h_footer,
                        0.88, 0.88, 0.88)
        else:
            rect(bx, y - row_h_footer + 4, footer_w, row_h_footer)
        # Divider between RATE label cell and TOTAL amount cell
        line(col_rate_right, y - row_h_footer + 4, col_rate_right, y + 4)
        mid_y = y - (row_h_footer / 2) + 2
        font = "F2" if highlight else "F1"
        size = 11 if highlight else 10
        text(bx + 4, mid_y - 3, label, size, font, color=color)
        text_right(col_total_right - 4, mid_y - 3, amount_str, size, font, color=color)
        y -= row_h_footer

    footer_row("TOTAL",            money(total_amount),    highlight=True)
    footer_row("Previous Balance", money(previous_balance))
    footer_row("Cash Received",    money(cash_received))
    footer_row("Net Balance",      money(net_balance),     highlight=True, color=net_balance_red)

    # ── Tear-off dotted line ─────────────────────────────────────────────────
    y -= 20
    dash_x = x_left
    seg = 5
    gap = 4
    while dash_x < x_right - seg:
        commands.append(f"0.4 w {dash_x:.1f} {y:.1f} m {dash_x + seg:.1f} {y:.1f} l S")
        dash_x += seg + gap
    pass  # tear-off dotted line only, no text label

    content = "\n".join(commands).encode("latin-1", errors="replace")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 "
        + str(receipt_width).encode("ascii")
        + b" "
        + str(receipt_height).encode("ascii")
        + b"] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
        b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream",
    ]

    pdf = BytesIO()
    pdf.write(b"%PDF-1.4\n")
    offsets = []

    for index, obj in enumerate(objects, start=1):
        offsets.append(pdf.tell())
        pdf.write(f"{index} 0 obj\n".encode("ascii"))
        pdf.write(obj)
        pdf.write(b"\nendobj\n")

    xref_offset = pdf.tell()
    pdf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    pdf.write(b"0000000000 65535 f \n")

    for offset in offsets:
        pdf.write(f"{offset:010d} 00000 n \n".encode("ascii"))

    pdf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode("ascii")
    )
    pdf.seek(0)
    return pdf


@invoices_bp.route("/create", methods=["GET", "POST"])
@login_required
def create_invoice():
    db = get_db_connection(app)
    cursor = db.cursor()
    errors = ValidationErrors()
    form_data = {"invoice_date": date.today().strftime("%d/%m/%Y")}
    invoice_lines = _default_invoice_lines()

    try:
        _ensure_invoice_schema(db, cursor)
        customers, items = _load_invoice_form_data(cursor)

        if request.method == "POST":
            form_data = request.form.to_dict()
            invoice_lines = _invoice_lines_from_form(request.form)
            action = request.form.get("action", "create_invoice")

            if action == "save_previous_balance":
                customer_id = clean_select_id(request.form.get("customer_id"), "customer_id", errors, label="Customer")
                previous_balance = clean_positive_decimal(
                    request.form.get("previous_balance"),
                    "previous_balance",
                    errors,
                    min_val=0,
                    label="Previous balance",
                )

                if not errors.valid:
                    flash(errors.first(), "danger")
                    return render_template(
                        "invoices/form.html",
                        customers=customers,
                        items=items,
                        errors=errors.errors,
                        form_data=form_data,
                        invoice_lines=invoice_lines,
                    )

                legacy_balance = _legacy_previous_balance(cursor, customer_id, previous_balance)
                cursor.execute(
                    f"UPDATE Customers SET PreviousBalance = ? WHERE CustomerID = ? AND {owner_sql()}",
                    (legacy_balance, customer_id),
                )
                recalculate_invoice_previous_balances(cursor, customer_id)
                db.commit()
                flash("Previous balance updated successfully.", "success")

                customers, items = _load_invoice_form_data(cursor)
                return render_template(
                    "invoices/form.html",
                    customers=customers,
                    items=items,
                    errors=errors.errors,
                    form_data=form_data,
                    invoice_lines=invoice_lines,
                )

            data = _validate_invoice_header(request.form, errors)
            invoice_lines, valid_lines = _validate_invoice_lines(request.form, cursor, errors)

            if not errors.valid:
                flash(errors.first(), "danger")
                return render_template(
                    "invoices/form.html",
                    customers=customers,
                    items=items,
                    errors=errors.errors,
                    form_data=form_data,
                    invoice_lines=invoice_lines,
                )

            total = sum(line["total"] for line in valid_lines)

            # Use the date selected on the form, keeping the current time of day
            invoice_datetime = datetime.combine(
                datetime.strptime(data["invoice_date"], "%Y-%m-%d").date(),
                datetime.now().time(),
            )

            # Persist manually entered previous balance so future invoices
            # start from the same user-confirmed opening balance. The
            # submitted value includes other invoices' remaining dues (it's
            # what the form pre-fills), so that part must be backed out
            # before saving - otherwise it gets double-counted forever after
            # by the ledger and by every later invoice's own pre-fill.
            legacy_balance = _legacy_previous_balance(cursor, data["customer_id"], data["previous_balance"])
            cursor.execute(
                f"UPDATE Customers SET PreviousBalance = ? WHERE CustomerID = ? AND {owner_sql()}",
                (legacy_balance, data["customer_id"]),
            )

            # Assign invoice number as MAX(invoice_id)+1 so deleted numbers are reused
            next_id = next_table_id(cursor, "Invoices", "InvoiceID")

            cash_received, net_balance = _invoice_settlement(
                data["previous_balance"], total, 0
            )

            cursor.execute(
                """
                INSERT INTO Invoices (
                    InvoiceID, CustomerID, [Date], TotalAmount, PaymentStatus,
                    PreviousBalance, CashReceived, NetBalance, UserID
                )
                OUTPUT INSERTED.InvoiceID
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_id,
                    data["customer_id"],
                    invoice_datetime,
                    total,
                    "Unpaid",
                    data["previous_balance"],
                    cash_received,
                    net_balance,
                    request_user_id(),
                ),
            )
            invoice_id = int(cursor.fetchone()[0])

            for line in valid_lines:
                cursor.execute(
                    """
                    INSERT INTO InvoiceDetails (InvoiceID, ItemID, Rate, Qty, Particulars)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (invoice_id, line["item_id"], line["rate"], line["quantity"], line["item_name"]),
                )

                cursor.execute(
                    f"""
                    UPDATE Item
                    SET Qty = Qty - ?
                    WHERE ItemID = ? AND {owner_sql()}
                    """,
                    (line["quantity"], line["item_id"]),
                )

            recalculate_invoice_previous_balances(cursor, data["customer_id"])
            db.commit()
            flash("Invoice created successfully.", "success")
            return redirect(url_for("invoices.invoice_pdf", id=invoice_id))

        return render_template(
            "invoices/form.html",
            customers=customers,
            items=items,
            errors=errors.errors,
            form_data=form_data,
            invoice_lines=invoice_lines,
        )

    except Exception as e:
        db.rollback()
        flash(f"Error creating invoice: {str(e)}", "danger")
        return render_template(
            "invoices/form.html",
            customers=[],
            items=[],
            errors=errors.errors,
            form_data=form_data,
            invoice_lines=invoice_lines,
        )

    finally:
        cursor.close()


@invoices_bp.route("/list")
@login_required
def list_invoices():
    db = get_db_connection(app)
    cursor = db.cursor()

    try:
        _ensure_invoice_schema(db, cursor)
        search = request.args.get("search", "")
        years = _invoice_list_years(cursor)
        selected_month, selected_year = _invoice_list_period_from_request(years)
        page = parse_page(request.args.get("page"))
        page_size = parse_page_size(request.args.get("page_size"))

        where_sql = f"WHERE {owner_sql('i')}"
        params = []

        if search:
            where_sql += " AND (CAST(i.InvoiceID AS VARCHAR(20)) LIKE ? OR c.CustomerName LIKE ?)"
            params.extend([f"%{search}%", f"%{search}%"])

        if selected_month:
            month_start = date(selected_year, selected_month, 1)
            month_end = (
                date(selected_year + 1, 1, 1)
                if selected_month == 12
                else date(selected_year, selected_month + 1, 1)
            )
            where_sql += " AND i.[Date] >= ? AND i.[Date] < ?"
            params.extend([month_start, month_end])

        cursor.execute(
            f"""
            SELECT COUNT(*) AS TotalCount
            FROM Invoices i
            JOIN Customers c ON i.CustomerID = c.CustomerID
            {where_sql}
            """,
            params or (),
        )
        total = int(cursor.fetchone().TotalCount or 0)
        pagination = pagination_meta(total, page, page_size)

        # Page of invoices only — CashReceived avoids a global InvoicePayments
        # aggregate; profit/returns are loaded for this page's IDs below.
        cursor.execute(
            f"""
            SELECT
                i.InvoiceID,
                i.[Date] AS InvoiceDate,
                i.TotalAmount,
                COALESCE(i.PaymentStatus, 'Unpaid') AS PaymentStatus,
                COALESCE(i.CashReceived, 0) AS PaidAmount,
                GREATEST(COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0), 0) AS RemainingAmount,
                COALESCE(i.PreviousBalance, 0) AS PreviousBalance,
                c.CustomerName
            FROM Invoices i
            JOIN Customers c ON i.CustomerID = c.CustomerID
            {where_sql}
            ORDER BY i.InvoiceID DESC
            LIMIT ? OFFSET ?
            """,
            list(params) + [pagination["page_size"], pagination["offset"]],
        )
        invoice_rows = cursor.fetchall()
        invoice_ids = [int(row.InvoiceID) for row in invoice_rows]

        returns_by_id = {}
        profit_by_id = {}
        if invoice_ids:
            placeholders = ",".join("?" for _ in invoice_ids)
            cursor.execute(
                f"""
                SELECT
                    InvoiceID,
                    COUNT(*) AS ReturnCount,
                    COALESCE(SUM(TotalAmount), 0) AS ReturnTotal
                FROM SalesReturns
                WHERE InvoiceID IN ({placeholders})
                GROUP BY InvoiceID
                """,
                invoice_ids,
            )
            for row in cursor.fetchall():
                returns_by_id[int(row.InvoiceID)] = row

            # List page: use Item.PurchaseRate only — skip all-history purchase avg join.
            line_cost = list_sold_line_cost_sql("d")
            paid_ratio = paid_ratio_sql("i", None)
            cursor.execute(
                f"""
                SELECT
                    i.InvoiceID,
                    ISNULL(
                        SUM(
                            (COALESCE(d.Qty, 0) * COALESCE(d.Rate, 0) - ({line_cost}))
                            * ({paid_ratio})
                        ),
                        0
                    ) AS Profit
                FROM Invoices i
                LEFT JOIN InvoiceDetails d ON i.InvoiceID = d.InvoiceID
                LEFT JOIN Item it ON d.ItemID = it.ItemID
                WHERE i.InvoiceID IN ({placeholders})
                GROUP BY i.InvoiceID
                """,
                invoice_ids,
            )
            for row in cursor.fetchall():
                profit_by_id[int(row.InvoiceID)] = float(row.Profit or 0)

        invoices = []
        for row in invoice_rows:
            inv_id = int(row.InvoiceID)
            ret = returns_by_id.get(inv_id)
            invoices.append(
                {
                    "InvoiceID": inv_id,
                    "InvoiceDate": row.InvoiceDate,
                    "CustomerName": row.CustomerName,
                    "TotalAmount": row.TotalAmount,
                    "PreviousBalance": float(row.PreviousBalance or 0),
                    "PaidAmount": row.PaidAmount,
                    "RemainingAmount": row.RemainingAmount,
                    "PaymentStatus": row.PaymentStatus,
                    "PaidPercent": _paid_percent(
                        row.TotalAmount, row.PaidAmount, row.PaymentStatus
                    ),
                    "ReturnCount": int(ret.ReturnCount) if ret else 0,
                    "ReturnTotal": float(ret.ReturnTotal) if ret else 0.0,
                    "Profit": profit_by_id.get(inv_id, 0.0),
                }
            )

        return render_template(
            "invoices/list.html",
            invoices=invoices,
            search=search,
            months=MONTHS,
            years=years,
            selected_month=selected_month,
            selected_year=selected_year,
            pagination=pagination,
        )

    except Exception as e:
        flash(f"Error loading invoices: {str(e)}", "danger")
        return redirect(url_for("dashboard.dashboard"))

    finally:
        cursor.close()


def _drawer_balances(db, cursor):
    """Current cash/bank balances, shown so the effect of a receipt is visible."""
    from app.cash.routes import _balance_breakdown
    from app.payments import ensure_cash_accounts, ensure_purchase_payments_table, get_cash_openings

    ensure_cash_accounts(db, cursor)
    ensure_purchase_payments_table(db, cursor)
    cash_opening, bank_opening = get_cash_openings(cursor)
    breakdown = _balance_breakdown(cursor, date.today(), cash_opening, bank_opening)
    return breakdown["cash_in_hand"], breakdown["bank_balance"]


def _outstanding_invoices(cursor, search, pagination_args):
    """Invoices with money still due, newest first, for the drawer receipt page."""
    where_sql = f"WHERE {owner_sql('i')} AND COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0) > 0.005"
    params = []
    if search:
        where_sql += " AND (CAST(i.InvoiceID AS VARCHAR(20)) LIKE ? OR c.CustomerName LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])

    cursor.execute(
        f"""
        SELECT COUNT(*) AS TotalCount
        FROM Invoices i
        JOIN Customers c ON c.CustomerID = i.CustomerID
        {where_sql}
        """,
        params or (),
    )
    total = int(cursor.fetchone().TotalCount or 0)
    pagination = pagination_meta(total, *pagination_args)

    cursor.execute(
        f"""
        SELECT
            i.InvoiceID,
            i.[Date] AS InvoiceDate,
            COALESCE(i.TotalAmount, 0) AS TotalAmount,
            COALESCE(i.CashReceived, 0) AS PaidAmount,
            GREATEST(COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0), 0) AS RemainingAmount,
            COALESCE(i.PaymentStatus, 'Unpaid') AS PaymentStatus,
            c.CustomerName
        FROM Invoices i
        JOIN Customers c ON c.CustomerID = i.CustomerID
        {where_sql}
        ORDER BY i.InvoiceID DESC
        LIMIT ? OFFSET ?
        """,
        list(params) + [pagination["page_size"], pagination["offset"]],
    )
    invoices = [
        {
            "InvoiceID": int(row.InvoiceID),
            "InvoiceDate": row.InvoiceDate,
            "DateISO": _invoice_date_iso(row.InvoiceDate),
            "TotalAmount": float(row.TotalAmount or 0),
            "PaidAmount": float(row.PaidAmount or 0),
            "RemainingAmount": float(row.RemainingAmount or 0),
            "PaymentStatus": row.PaymentStatus,
            "CustomerName": row.CustomerName,
        }
        for row in cursor.fetchall()
    ]
    return invoices, pagination


@invoices_bp.route("/drawer", methods=["GET", "POST"])
@login_required
def drawer_receipts():
    """Add an amount to the cash drawer (or bank) against a specific invoice."""
    db = get_db_connection(app)
    cursor = db.cursor()
    search = request.args.get("search", "")
    page = parse_page(request.args.get("page"))
    page_size = parse_page_size(request.args.get("page_size"))

    try:
        _ensure_invoice_schema(db, cursor)

        if request.method == "POST":
            errors = ValidationErrors()
            invoice_id = clean_select_id(
                request.form.get("invoice_id"), "invoice_id", errors, label="Invoice"
            )
            amount = clean_positive_decimal(
                request.form.get("amount"),
                "amount",
                errors,
                min_val=0.01,
                label="Amount",
            )
            method = normalize_payment_method(request.form.get("payment_method"))
            if method not in {"Cash", "Bank"}:
                method = "Cash"

            if not errors.valid:
                flash(errors.first(), "danger")
                return redirect(url_for("invoices.drawer_receipts", search=search, page=page))

            invoice = _load_invoice_record(cursor, invoice_id)
            if not invoice:
                flash("Invoice not found.", "danger")
                return redirect(url_for("invoices.drawer_receipts", search=search, page=page))

            receipt_date = clean_date(
                request.form.get("payment_date") or _invoice_date_iso(invoice.InvoiceDate),
                "payment_date",
                errors,
                label="Receipt date",
            )
            if not errors.valid:
                flash(errors.first(), "danger")
                return redirect(url_for("invoices.drawer_receipts", search=search, page=page))

            receipt_datetime = datetime.combine(
                datetime.strptime(receipt_date, "%Y-%m-%d").date(),
                datetime.now().time(),
            )
            try:
                result = add_invoice_payment(
                    cursor,
                    invoice,
                    amount,
                    receipt_datetime,
                    "Added to drawer",
                    method,
                )
            except ValueError as e:
                db.rollback()
                flash(str(e), "danger")
                return redirect(url_for("invoices.drawer_receipts", search=search, page=page))

            db.commit()
            destination = "cash drawer" if method == "Cash" else "bank account"
            new_status = (result or {}).get("status", "updated")
            flash(
                f"Added Rs {float(amount):,.2f} to the {destination} against invoice "
                f"#{invoice_id}. That invoice is now {new_status}.",
                "success",
            )
            return redirect(url_for("invoices.drawer_receipts", search=search, page=page))

        invoices, pagination = _outstanding_invoices(cursor, search, (page, page_size))
        cash_in_hand, bank_balance = _drawer_balances(db, cursor)
        return render_template(
            "invoices/drawer.html",
            invoices=invoices,
            search=search,
            pagination=pagination,
            cash_in_hand=cash_in_hand,
            bank_balance=bank_balance,
        )

    except Exception as e:
        db.rollback()
        flash(f"Error loading drawer receipts: {str(e)}", "danger")
        return redirect(url_for("dashboard.dashboard"))

    finally:
        cursor.close()


def _paid_percent(total_amount, paid_amount, status=None):
    """Whole-number share of an invoice that has been received.

    Never rounds a part-paid invoice up to 100% or down to 0%, so the number
    always agrees with the Paid / Due amounts beside it.
    """
    total_amount = float(total_amount or 0)
    paid_amount = float(paid_amount or 0)
    if str(status or "") == "Paid" or (total_amount > 0 and paid_amount >= total_amount):
        return 100
    if total_amount <= 0:
        return 100 if paid_amount > 0 else 0
    if paid_amount <= 0:
        return 0
    return min(99, max(1, int(paid_amount / total_amount * 100)))


def _invoice_list_where_sql(search, selected_month, selected_year):
    where_sql = f"WHERE {owner_sql('i')}"
    params = []

    if search:
        where_sql += " AND (CAST(i.InvoiceID AS VARCHAR(20)) LIKE ? OR c.CustomerName LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])

    if selected_month:
        month_start = date(selected_year, selected_month, 1)
        month_end = (
            date(selected_year + 1, 1, 1)
            if selected_month == 12
            else date(selected_year, selected_month + 1, 1)
        )
        where_sql += " AND i.[Date] >= ? AND i.[Date] < ?"
        params.extend([month_start, month_end])

    return where_sql, params


def _fetch_invoices_for_pdf(cursor, search, selected_month, selected_year):
    where_sql, params = _invoice_list_where_sql(search, selected_month, selected_year)
    cursor.execute(
        f"""
        SELECT
            i.InvoiceID,
            i.[Date] AS InvoiceDate,
            i.TotalAmount,
            COALESCE(i.PaymentStatus, 'Unpaid') AS PaymentStatus,
            COALESCE(i.CashReceived, 0) AS PaidAmount,
            GREATEST(COALESCE(i.TotalAmount, 0) - COALESCE(i.CashReceived, 0), 0) AS RemainingAmount,
            c.CustomerName
        FROM Invoices i
        JOIN Customers c ON i.CustomerID = c.CustomerID
        {where_sql}
        ORDER BY i.InvoiceID DESC
        """,
        params or (),
    )
    invoice_rows = cursor.fetchall()
    invoice_ids = [int(row.InvoiceID) for row in invoice_rows]

    returns_by_id = {}
    profit_by_id = {}
    if invoice_ids:
        placeholders = ",".join("?" for _ in invoice_ids)
        cursor.execute(
            f"""
            SELECT
                InvoiceID,
                COUNT(*) AS ReturnCount,
                COALESCE(SUM(TotalAmount), 0) AS ReturnTotal
            FROM SalesReturns
            WHERE InvoiceID IN ({placeholders})
            GROUP BY InvoiceID
            """,
            invoice_ids,
        )
        for row in cursor.fetchall():
            returns_by_id[int(row.InvoiceID)] = row

        line_cost = sold_line_cost_sql("d")
        paid_ratio = paid_ratio_sql("i", None)
        cursor.execute(
            f"""
            SELECT
                i.InvoiceID,
                ISNULL(
                    SUM(
                        (COALESCE(d.Qty, 0) * COALESCE(d.Rate, 0) - ({line_cost}))
                        * ({paid_ratio})
                    ),
                    0
                ) AS Profit
            FROM Invoices i
            LEFT JOIN InvoiceDetails d ON i.InvoiceID = d.InvoiceID
            LEFT JOIN Item it ON d.ItemID = it.ItemID
            {purchase_unit_cost_join("d")}
            WHERE i.InvoiceID IN ({placeholders})
            GROUP BY i.InvoiceID
            """,
            invoice_ids,
        )
        for row in cursor.fetchall():
            profit_by_id[int(row.InvoiceID)] = float(row.Profit or 0)

    invoices = []
    for row in invoice_rows:
        inv_id = int(row.InvoiceID)
        ret = returns_by_id.get(inv_id)
        invoices.append(
            {
                "InvoiceID": inv_id,
                "InvoiceDate": row.InvoiceDate,
                "CustomerName": row.CustomerName,
                "TotalAmount": float(row.TotalAmount or 0),
                "PaidAmount": float(row.PaidAmount or 0),
                "RemainingAmount": float(row.RemainingAmount or 0),
                "PaymentStatus": row.PaymentStatus,
                "PaidPercent": _paid_percent(
                    row.TotalAmount, row.PaidAmount, row.PaymentStatus
                ),
                "ReturnCount": int(ret.ReturnCount) if ret else 0,
                "ReturnTotal": float(ret.ReturnTotal) if ret else 0.0,
                "Profit": profit_by_id.get(inv_id, 0.0),
            }
        )
    return invoices


def _build_invoices_list_pdf(invoices, subtitle_lines=None):
    columns = [
        {"label": "ID", "width": 34, "get": lambda row, _i: str(row["InvoiceID"])},
        {"label": "DATE", "width": 58, "get": lambda row, _i: _format_date_dmy(row["InvoiceDate"])},
        {"label": "CUSTOMER", "width": 120, "get": lambda row, _i: row["CustomerName"], "wrap": 18},
        {
            "label": "TOTAL",
            "width": 62,
            "get": lambda row, _i: f"Rs {format_money(row['TotalAmount'])}",
            "align": "right",
        },
        {
            "label": "PAID",
            "width": 58,
            "get": lambda row, _i: f"Rs {format_money(row['PaidAmount'])}",
            "align": "right",
        },
        {
            "label": "DUE",
            "width": 58,
            "get": lambda row, _i: f"Rs {format_money(row['RemainingAmount'])}",
            "align": "right",
        },
        {
            "label": "RETURNS",
            "width": 52,
            "get": lambda row, _i: (
                f"{row['ReturnCount']} / Rs {format_money(row['ReturnTotal'])}"
                if row["ReturnCount"]
                else "-"
            ),
        },
        {
            "label": "PROFIT",
            "width": 58,
            "get": lambda row, _i: f"Rs {format_money(row['Profit'])}",
            "align": "right",
        },
        {"label": "STATUS", "width": 45, "get": lambda row, _i: f"{row['PaidPercent']}% paid"},
    ]
    total_amount = sum(row["TotalAmount"] for row in invoices)
    total_paid = sum(row["PaidAmount"] for row in invoices)
    total_due = sum(row["RemainingAmount"] for row in invoices)
    total_profit = sum(row["Profit"] for row in invoices)
    summary_rows = [
        ("TOTAL INVOICES", str(len(invoices))),
        ("TOTAL AMOUNT", f"Rs {format_money(total_amount)}"),
        ("TOTAL PAID", f"Rs {format_money(total_paid)}"),
        ("TOTAL DUE", f"Rs {format_money(total_due)}"),
        ("TOTAL PROFIT", f"Rs {format_money(total_profit)}"),
    ]
    return build_tabular_list_pdf(
        "INVOICES LIST",
        columns,
        invoices,
        subtitle_lines,
        summary_rows,
        summary_value_from_index=-5,
    )


@invoices_bp.route("/list/pdf")
@login_required
def list_invoices_pdf():
    db = get_db_connection(app)
    cursor = db.cursor()
    try:
        _ensure_invoice_schema(db, cursor)
        search = request.args.get("search", "")
        years = _invoice_list_years(cursor)
        selected_month, selected_year = _invoice_list_period_from_request(years)
        invoices = _fetch_invoices_for_pdf(cursor, search, selected_month, selected_year)

        subtitle_lines = [f"Total invoices: {len(invoices)}"]
        if search:
            subtitle_lines.append(f"Search: {search}")
        if selected_month:
            subtitle_lines.append(f"Period: {MONTHS[selected_month - 1]} {selected_year}")

        pdf = _build_invoices_list_pdf(invoices, subtitle_lines)
        filename = f"invoices_list_{date.today().strftime('%Y%m%d')}.pdf"
        return send_file(
            pdf,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )
    except Exception as e:
        app.logger.exception("Error generating invoices PDF")
        flash(f"Error generating invoices PDF: {str(e)}", "danger")
        return redirect(
            url_for(
                "invoices.list_invoices",
                search=request.args.get("search", ""),
                month=request.args.get("month", ""),
                year=request.args.get("year", ""),
            )
        )
    finally:
        cursor.close()


@invoices_bp.route("/<int:id>/pdf")
@login_required
def invoice_pdf(id):
    db = get_db_connection(app)
    cursor = db.cursor()

    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)

        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        details = _load_invoice_pdf_details(cursor, id)
        return _send_invoice_pdf(
            invoice,
            details,
            id,
            as_attachment=request.args.get("download") == "1",
        )

    except Exception as e:
        flash(f"Error generating invoice PDF: {str(e)}", "danger")
        return redirect(url_for("invoices.list_invoices"))

    finally:
        cursor.close()


@invoices_bp.route("/<int:id>/pdf/share")
def invoice_pdf_share(id):
    """Login-free PDF download — served to anyone with the direct URL."""
    db = get_db_connection(app)
    cursor = db.cursor()
    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            abort(404)
        details = _load_invoice_pdf_details(cursor, id)
        return _send_invoice_pdf(invoice, details, id, as_attachment=True)
    finally:
        cursor.close()


@invoices_bp.route("/<int:id>/whatsapp", methods=["GET", "POST"])
@login_required
def invoice_whatsapp(id):
    db = get_db_connection(app)
    cursor = db.cursor()
    errors = ValidationErrors()

    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        entered_number = (
            request.form.get("whatsapp_number") if request.method == "POST" else (invoice.ContactNo or "")
        )
        share_path = url_for("invoices.invoice_pdf_share", id=id)

        if request.method == "POST":
            phone = clean_phone(entered_number, "whatsapp_number", errors, required=True, max_len=20)
            if errors.valid and not whatsapp_url(phone):
                errors.add("whatsapp_number", "Enter a valid WhatsApp mobile number.")
            if errors.valid:
                if wa_api_configured():
                    # Send actual PDF file via WhatsApp Business API
                    details_for_pdf = _load_invoice_pdf_details(cursor, id)
                    pdf_buf = _build_invoice_pdf(invoice, details_for_pdf)
                    pdf_bytes = pdf_buf.read()
                    caption = (
                        f"Invoice #{invoice.InvoiceID} — {invoice.CustomerName}\n"
                        f"Amount: Rs {float(invoice.TotalAmount or 0):,.2f}"
                    )
                    _result, err = wa_send_file(
                        phone, pdf_bytes, "application/pdf",
                        f"invoice_{invoice.InvoiceID}.pdf", caption,
                    )
                    if err:
                        flash(f"WhatsApp send failed: {err}", "danger")
                    else:
                        flash("Invoice PDF sent to WhatsApp.", "success")
                        return redirect(url_for("invoices.list_invoices"))
                else:
                    # Fallback: open wa.me with a download link in the text
                    pdf_link = public_file_url(share_path)
                    message = (
                        f"Invoice #{invoice.InvoiceID} — {invoice.CustomerName}\n"
                        f"Amount: Rs {float(invoice.TotalAmount or 0):,.2f}\n"
                        f"Download PDF: {pdf_link}"
                    )
                    return redirect(whatsapp_url(phone, message))
            else:
                flash(errors.first(), "danger")

        return render_template(
            "invoices/whatsapp.html",
            invoice=invoice,
            share_path=share_path,
            wa_api=wa_api_configured(),
            form_data={"whatsapp_number": entered_number or ""},
            errors=errors.errors,
        )

    except Exception as e:
        flash(f"Error opening WhatsApp invoice: {str(e)}", "danger")
        return redirect(url_for("invoices.list_invoices"))

    finally:
        cursor.close()


@invoices_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
def edit_invoice(id):
    db = get_db_connection(app)
    cursor = db.cursor()
    errors = ValidationErrors()
    form_data = {}
    invoice_lines = _default_invoice_lines()

    try:
        _ensure_invoice_schema(db, cursor)

        cursor.execute(
            f"""
            SELECT
                InvoiceID,
                CustomerID,
                [Date] AS InvoiceDate,
                TotalAmount,
                COALESCE(PaymentStatus, 'Unpaid') AS PaymentStatus,
                COALESCE(PreviousBalance, 0) AS PreviousBalance
            FROM Invoices
            WHERE InvoiceID = ? AND {owner_sql()}
            """,
            (id,),
        )
        invoice = cursor.fetchone()

        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        extra_stock_by_item, extra_item_ids = _existing_invoice_stock(cursor, id)
        customers, items = _load_invoice_form_data(
            cursor,
            extra_item_ids=extra_item_ids,
            exclude_invoice_id=id,
        )

        if request.method == "POST":
            form_data = request.form.to_dict()
            invoice_lines = _invoice_lines_from_form(request.form)
            action = request.form.get("action", "update_invoice")

            if action == "save_previous_balance":
                customer_id = clean_select_id(request.form.get("customer_id"), "customer_id", errors, label="Customer")
                previous_balance = clean_positive_decimal(
                    request.form.get("previous_balance"),
                    "previous_balance",
                    errors,
                    min_val=0,
                    label="Previous balance",
                )

                if not errors.valid:
                    flash(errors.first(), "danger")
                    return render_template(
                        "invoices/form.html",
                        customers=customers,
                        items=items,
                        errors=errors.errors,
                        form_data=form_data,
                        invoice_lines=invoice_lines,
                        is_edit=True,
                        invoice_id=id,
                    )

                legacy_balance = _legacy_previous_balance(
                    cursor, customer_id, previous_balance, exclude_invoice_id=id
                )
                cursor.execute(
                    f"UPDATE Customers SET PreviousBalance = ? WHERE CustomerID = ? AND {owner_sql()}",
                    (legacy_balance, customer_id),
                )
                recalculate_invoice_previous_balances(cursor, customer_id)
                db.commit()
                flash("Previous balance updated successfully.", "success")

                customers, items = _load_invoice_form_data(
                    cursor,
                    extra_item_ids=extra_item_ids,
                    exclude_invoice_id=id,
                )
                return render_template(
                    "invoices/form.html",
                    customers=customers,
                    items=items,
                    errors=errors.errors,
                    form_data=form_data,
                    invoice_lines=invoice_lines,
                    is_edit=True,
                    invoice_id=id,
                )

            data = _validate_invoice_header(request.form, errors)
            invoice_lines, valid_lines = _validate_invoice_lines(
                request.form,
                cursor,
                errors,
                extra_stock_by_item=extra_stock_by_item,
            )

            if not errors.valid:
                flash(errors.first(), "danger")
                return render_template(
                    "invoices/form.html",
                    customers=customers,
                    items=items,
                    errors=errors.errors,
                    form_data=form_data,
                    invoice_lines=invoice_lines,
                    is_edit=True,
                    invoice_id=id,
                )

            total = sum(line["total"] for line in valid_lines)
            invoice_datetime = datetime.combine(
                datetime.strptime(data["invoice_date"], "%Y-%m-%d").date(),
                _invoice_time(invoice.InvoiceDate),
            )

            legacy_balance = _legacy_previous_balance(
                cursor, data["customer_id"], data["previous_balance"], exclude_invoice_id=id
            )
            cursor.execute(
                f"UPDATE Customers SET PreviousBalance = ? WHERE CustomerID = ? AND {owner_sql()}",
                (legacy_balance, data["customer_id"]),
            )

            for item_id, qty in extra_stock_by_item.items():
                cursor.execute(
                    f"""
                    UPDATE Item
                    SET Qty = Qty + ?
                    WHERE ItemID = ? AND {owner_sql()}
                    """,
                    (qty, item_id),
                )

            cursor.execute("DELETE FROM InvoiceDetails WHERE InvoiceID = ?", (id,))
            cursor.execute(
                f"""
                UPDATE Invoices
                SET CustomerID = ?, [Date] = ?, TotalAmount = ?, PreviousBalance = ?
                WHERE InvoiceID = ? AND {owner_sql()}
                """,
                (
                    data["customer_id"],
                    invoice_datetime,
                    total,
                    data["previous_balance"],
                    id,
                ),
            )

            for line in valid_lines:
                cursor.execute(
                    """
                    INSERT INTO InvoiceDetails (InvoiceID, ItemID, Rate, Qty, Particulars)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (id, line["item_id"], line["rate"], line["quantity"], line["item_name"]),
                )
                cursor.execute(
                    f"""
                    UPDATE Item
                    SET Qty = Qty - ?
                    WHERE ItemID = ? AND {owner_sql()}
                    """,
                    (line["quantity"], line["item_id"]),
                )

            refresh_invoice_settlement(cursor, id)
            if int(invoice.CustomerID) != int(data["customer_id"]):
                recalculate_invoice_previous_balances(cursor, int(invoice.CustomerID))
            db.commit()
            flash("Invoice updated successfully.", "success")
            return redirect(url_for("invoices.invoice_pdf", id=id))

        form_data = {
            "invoice_date": _invoice_date_display(invoice.InvoiceDate),
            "customer_id": str(invoice.CustomerID),
            "previous_balance": f"{float(invoice.PreviousBalance or 0):.2f}",
        }
        invoice_lines = _invoice_lines_from_details(cursor, id)

        return render_template(
            "invoices/form.html",
            customers=customers,
            items=items,
            errors=errors.errors,
            form_data=form_data,
            invoice_lines=invoice_lines,
            is_edit=True,
            invoice_id=id,
        )

    except Exception as e:
        db.rollback()
        flash(f"Error updating invoice: {str(e)}", "danger")
        return redirect(url_for("invoices.list_invoices"))

    finally:
        cursor.close()


@invoices_bp.route("/delete/<int:id>", methods=["POST"])
@login_required
def delete_invoice(id):
    db = get_db_connection(app)
    cursor = db.cursor()

    try:
        _ensure_invoice_schema(db, cursor)
        cursor.execute(
            """
            SELECT ItemID, Qty
            FROM InvoiceDetails
            WHERE InvoiceID = ?
            """,
            (id,),
        )
        details = cursor.fetchall()

        cursor.execute(
            f"""
            SELECT
                i.InvoiceID,
                i.CustomerID,
                COALESCE(i.TotalAmount, 0) AS TotalAmount
            FROM Invoices i
            WHERE i.InvoiceID = ? AND {owner_sql("i")}
            """,
            (id,),
        )
        invoice = cursor.fetchone()

        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        # InvoicePayments cascade-deletes with the invoice below, so any
        # payments already made against it are removed too - no separate
        # PreviousBalance adjustment is needed (PreviousBalance is never
        # touched by individual invoice payments in the first place; see
        # app/payments.py).
        for detail in details:
            cursor.execute(
                f"""
                UPDATE Item
                SET Qty = Qty + ?
                WHERE ItemID = ? AND {owner_sql()}
                """,
                (detail.Qty, detail.ItemID),
            )

        cursor.execute("DELETE FROM StockHistory WHERE InvoiceID = ?", (id,))
        cursor.execute("DELETE FROM InvoiceDetails WHERE InvoiceID = ?", (id,))
        cursor.execute(f"DELETE FROM Invoices WHERE InvoiceID = ? AND {owner_sql()}", (id,))

        recalculate_invoice_previous_balances(cursor, int(invoice.CustomerID))
        db.commit()
        flash("Invoice deleted successfully. Stock quantities were restored.", "success")

    except Exception as e:
        db.rollback()
        flash(f"Error deleting invoice: {str(e)}", "danger")

    finally:
        cursor.close()

    return redirect(url_for("invoices.list_invoices"))


@invoices_bp.route("/<int:id>/status", methods=["POST"])
@login_required
def update_invoice_status(id):
    db = get_db_connection(app)
    cursor = db.cursor()
    redirect_to = request.form.get("next") or url_for("invoices.list_invoices")

    try:
        _ensure_invoice_schema(db, cursor)
        target_status = (request.form.get("status") or "").strip()

        if target_status not in {"Paid", "Unpaid"}:
            flash("Invalid payment status.", "danger")
            return redirect(redirect_to)

        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        current_status = (invoice.PaymentStatus or "Unpaid").strip()
        if current_status == target_status:
            flash(f"Invoice #{id} is already marked as {target_status}.", "info")
            return redirect(redirect_to)

        if target_status == "Paid":
            paid_date = datetime.combine(
                datetime.strptime(_invoice_date_iso(invoice.InvoiceDate), "%Y-%m-%d").date(),
                datetime.now().time(),
            )
            pay_invoice_remaining(
                cursor,
                invoice,
                payment_date=paid_date,
                payment_method=request.form.get("payment_method") or "Cash",
            )
            flash(f"Invoice #{id} marked as Paid.", "success")
        else:
            clear_invoice_payments(cursor, invoice)
            flash(f"Invoice #{id} marked as Unpaid. Payments were cleared.", "success")

        db.commit()

    except ValueError as e:
        db.rollback()
        flash(str(e), "danger")
    except Exception as e:
        db.rollback()
        flash(f"Error updating invoice status: {str(e)}", "danger")

    finally:
        cursor.close()

    return redirect(redirect_to)


@invoices_bp.route("/<int:id>/payments", methods=["GET", "POST"])
@login_required
def invoice_payments(id):
    db = get_db_connection(app)
    cursor = db.cursor()
    errors = ValidationErrors()
    form_data = {
        "payment_date": "",
        "amount": "",
        "notes": "",
        "payment_method": "Cash",
    }
    in_kind_rows = _default_in_kind_rows()

    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))
        invoice_date_default = _invoice_date_iso(invoice.InvoiceDate)
        form_data["payment_date"] = invoice_date_default
        in_kind_items, in_kind_categories = _load_in_kind_form_data(cursor)

        paid_amount = invoice_paid_total(cursor, id)
        remaining = remaining_due(invoice.TotalAmount, paid_amount)

        if request.method == "POST":
            form_data = request.form.to_dict()
            in_kind_rows = _in_kind_rows_from_form(request.form)
            payment_date_value = clean_date(
                request.form.get("payment_date") or invoice_date_default,
                "payment_date",
                errors,
                label="Payment date",
            )
            amount = clean_positive_decimal(
                request.form.get("amount"),
                "amount",
                errors,
                min_val=0.01,
                label="Amount received",
            )
            notes = clean_optional_string(
                request.form.get("notes"),
                "notes",
                errors,
                max_len=255,
                label="Notes",
            )
            payment_method = normalize_payment_method(request.form.get("payment_method"))
            if payment_method == "In-Kind" and not (notes or "").strip():
                errors.add("notes", "Notes are required for in-kind adjustment (items received).")
            if payment_method == "In-Kind":
                normalized_rows = []
                expected_amount = 0.0
                for idx, row in enumerate(in_kind_rows, start=1):
                    row_mode = (row.get("item_mode") or "existing").strip()
                    row_item_id = (row.get("item_id") or "").strip()
                    row_item_name = (row.get("item_name") or "").strip()
                    row_category = (row.get("category_id") or "").strip()
                    row_qty = (row.get("quantity") or "").strip()
                    row_prate = (row.get("purchase_rate") or "").strip()
                    row_srate = (row.get("sale_rate") or "").strip()
                    row_has_data = any(
                        [row_item_id, row_item_name, row_category, row_qty, row_prate, row_srate]
                    )
                    if not row_has_data:
                        continue
                    if row_mode not in {"existing", "new"}:
                        errors.add(f"item_mode_{idx}", f"Row {idx}: select existing or new item.")
                        continue
                    quantity = clean_positive_int(
                        row_qty, f"quantity_{idx}", errors, min_val=1, label=f"Row {idx} quantity"
                    )
                    purchase_rate = clean_positive_decimal(
                        row_prate,
                        f"purchase_rate_{idx}",
                        errors,
                        label=f"Row {idx} purchase rate",
                    )
                    sale_rate = clean_positive_decimal(
                        row_srate,
                        f"sale_rate_{idx}",
                        errors,
                        label=f"Row {idx} sale rate",
                    )
                    if not errors.valid:
                        continue
                    normalized_rows.append(
                        {
                            "index": idx,
                            "item_mode": row_mode,
                            "item_id": row_item_id,
                            "item_name": row_item_name,
                            "category_id": row_category,
                            "quantity": quantity,
                            "purchase_rate": purchase_rate,
                            "sale_rate": sale_rate,
                        }
                    )
                    expected_amount += float(quantity) * float(purchase_rate)

                if not normalized_rows and errors.valid:
                    errors.add("in_kind_rows", "Add at least one in-kind item row.")
            else:
                normalized_rows = []
                expected_amount = 0.0

            if not errors.valid:
                flash(errors.first(), "danger")
            else:
                if payment_method == "In-Kind":
                    expected_amount = round(expected_amount, 2)
                    if abs(float(amount) - expected_amount) > 0.005:
                        errors.add(
                            "amount",
                            f"In-kind amount must equal sum of Qty × Purchase Rate (Rs {expected_amount:,.2f}).",
                        )
                        flash(errors.first(), "danger")
                        payments = list_invoice_payments(cursor, id)
                        return render_template(
                            "invoices/payments.html",
                            invoice=invoice,
                            payments=payments,
                            paid_amount=paid_amount,
                            remaining=remaining,
                            errors=errors.errors,
                            form_data=form_data,
                            in_kind_items=in_kind_items,
                            in_kind_categories=in_kind_categories,
                        )

                    for row in normalized_rows:
                        if row["item_mode"] == "existing":
                            item_id = clean_select_id(
                                row["item_id"],
                                f"item_id_{row['index']}",
                                errors,
                                label=f"Row {row['index']} item",
                            )
                            if errors.valid:
                                cursor.execute(
                                    f"SELECT ItemID FROM Item WHERE ItemID = ? AND {owner_sql()}",
                                    (item_id,),
                                )
                                if not cursor.fetchone():
                                    errors.add(
                                        f"item_id_{row['index']}",
                                        f"Row {row['index']}: selected item was not found.",
                                    )
                            if errors.valid:
                                cursor.execute(
                                    f"""
                                    UPDATE Item
                                    SET Qty = Qty + ?, PurchaseRate = ?, SaleRate = ?
                                    WHERE ItemID = ? AND {owner_sql()}
                                    """,
                                    (
                                        row["quantity"],
                                        row["purchase_rate"],
                                        row["sale_rate"],
                                        item_id,
                                    ),
                                )
                        else:
                            item_name = (row["item_name"] or "").strip()
                            category_id = clean_select_id(
                                row["category_id"],
                                f"category_id_{row['index']}",
                                errors,
                                label=f"Row {row['index']} category",
                            )
                            if not item_name:
                                errors.add(
                                    f"item_name_{row['index']}",
                                    f"Row {row['index']}: item name is required.",
                                )
                            if errors.valid:
                                cursor.execute(
                                    f"""
                                    SELECT TOP 1 ItemID
                                    FROM Item
                                    WHERE LOWER(LTRIM(RTRIM(ItemName))) = LOWER(LTRIM(RTRIM(?)))
                                      AND CategoryID = ?
                                      AND {owner_sql()}
                                    ORDER BY Qty DESC, ItemID ASC
                                    """,
                                    (item_name, category_id),
                                )
                                existing_item = cursor.fetchone()
                                if existing_item:
                                    cursor.execute(
                                        f"""
                                        UPDATE Item
                                        SET Qty = Qty + ?, PurchaseRate = ?, SaleRate = ?
                                        WHERE ItemID = ? AND {owner_sql()}
                                        """,
                                        (
                                            row["quantity"],
                                            row["purchase_rate"],
                                            row["sale_rate"],
                                            int(existing_item.ItemID),
                                        ),
                                    )
                                else:
                                    next_item_id = next_table_id(cursor, "Item", "ItemID")
                                    next_item_no = next_owner_no(cursor, "Item", "ItemNo")
                                    cursor.execute(
                                        """
                                        INSERT INTO Item (
                                            ItemID, ItemNo, ItemName, CategoryID, PurchaseRate, SaleRate, Qty, UserID
                                        )
                                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                        """,
                                        (
                                            next_item_id,
                                            next_item_no,
                                            item_name,
                                            category_id,
                                            row["purchase_rate"],
                                            row["sale_rate"],
                                            row["quantity"],
                                            request_user_id(),
                                        ),
                                    )

                if not errors.valid:
                    flash(errors.first(), "danger")
                    payments = list_invoice_payments(cursor, id)
                    return render_template(
                        "invoices/payments.html",
                        invoice=invoice,
                        payments=payments,
                        paid_amount=paid_amount,
                        remaining=remaining,
                        errors=errors.errors,
                        form_data=form_data,
                        in_kind_items=in_kind_items,
                        in_kind_categories=in_kind_categories,
                            in_kind_rows=in_kind_rows,
                    )

                payment_datetime = datetime.combine(
                    datetime.strptime(payment_date_value, "%Y-%m-%d").date(),
                    datetime.now().time(),
                )
                try:
                    result = add_invoice_payment(
                        cursor, invoice, amount, payment_datetime, notes, payment_method
                    )
                except ValueError as e:
                    db.rollback()
                    errors.add("amount", str(e))
                    flash(str(e), "danger")
                    payments = list_invoice_payments(cursor, id)
                    return render_template(
                        "invoices/payments.html",
                        invoice=invoice,
                        payments=payments,
                        paid_amount=paid_amount,
                        remaining=remaining,
                        errors=errors.errors,
                        form_data=form_data,
                        in_kind_items=in_kind_items,
                        in_kind_categories=in_kind_categories,
                        in_kind_rows=in_kind_rows,
                    )
                db.commit()
                new_status = (result or {}).get("status", "updated")
                flash(
                    f"Recorded Rs {amount:,.2f} via {payment_method}. Invoice #{id} is now {new_status}.",
                    "success",
                )
                return redirect(url_for("invoices.invoice_payments", id=id))

        payments = list_invoice_payments(cursor, id)
        return render_template(
            "invoices/payments.html",
            invoice=invoice,
            payments=payments,
            paid_amount=paid_amount,
            remaining=remaining,
            errors=errors.errors,
            form_data=form_data,
            in_kind_items=in_kind_items,
            in_kind_categories=in_kind_categories,
            in_kind_rows=in_kind_rows,
        )

    except ValueError as e:
        db.rollback()
        flash(str(e), "danger")
        return redirect(url_for("invoices.invoice_payments", id=id))
    except Exception as e:
        db.rollback()
        flash(f"Error loading payments: {str(e)}", "danger")
        return redirect(url_for("invoices.list_invoices"))

    finally:
        cursor.close()


@invoices_bp.route("/<int:id>/payments/<int:payment_id>/delete", methods=["POST"])
@login_required
def remove_invoice_payment(id, payment_id):
    db = get_db_connection(app)
    cursor = db.cursor()

    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        delete_invoice_payment(cursor, invoice, payment_id)
        db.commit()
        flash("Payment removed.", "success")

    except ValueError as e:
        db.rollback()
        flash(str(e), "danger")
    except Exception as e:
        db.rollback()
        flash(f"Error removing payment: {str(e)}", "danger")

    finally:
        cursor.close()

    return redirect(url_for("invoices.invoice_payments", id=id))


@invoices_bp.route("/<int:id>/return", methods=["GET", "POST"])
@login_required
def sales_return(id):
    db = get_db_connection(app)
    cursor = db.cursor()
    errors = ValidationErrors()

    try:
        _ensure_invoice_schema(db, cursor)
        invoice = _load_invoice_record(cursor, id)
        if not invoice:
            flash("Invoice not found.", "danger")
            return redirect(url_for("invoices.list_invoices"))

        lines = _invoice_returnable_lines(cursor, id)
        if not lines:
            flash("No invoice items available for return.", "info")
            return redirect(url_for("invoices.list_invoices"))

        if request.method == "POST":
            notes = clean_optional_string(
                request.form.get("notes"),
                "notes",
                errors,
                max_len=255,
                label="Notes",
            )
            return_rows = []
            total_return_amount = 0.0

            for line in lines:
                field_name = f"return_qty_{int(line.DetailID)}"
                raw_qty = (request.form.get(field_name) or "").strip()
                if not raw_qty:
                    continue

                return_qty = clean_positive_int(
                    raw_qty, field_name, errors, min_val=1, label="Return quantity"
                )
                sold_qty = int(line.Qty or 0)
                if return_qty > sold_qty:
                    errors.add(field_name, f"Return qty cannot exceed sold qty ({sold_qty}).")
                    continue

                line_rate = float(line.Rate or 0)
                row_amount = return_qty * line_rate
                return_rows.append((line, return_qty, row_amount))
                total_return_amount += row_amount

            if not return_rows and errors.valid:
                errors.add("return", "Enter at least one return quantity.")

            if not errors.valid:
                flash(errors.first(), "danger")
            else:
                for line, return_qty, _row_amount in return_rows:
                    item_id = int(line.ItemID)
                    remaining_qty = int(line.Qty or 0) - return_qty

                    if remaining_qty > 0:
                        cursor.execute(
                            """
                            UPDATE InvoiceDetails
                            SET Qty = ?
                            WHERE DetailID = ? AND InvoiceID = ?
                            """,
                            (remaining_qty, int(line.DetailID), id),
                        )
                    else:
                        cursor.execute(
                            "DELETE FROM InvoiceDetails WHERE DetailID = ? AND InvoiceID = ?",
                            (int(line.DetailID), id),
                        )

                    cursor.execute(
                        f"""
                        UPDATE Item
                        SET Qty = Qty + ?
                        WHERE ItemID = ? AND {owner_sql()}
                        """,
                        (return_qty, item_id),
                    )

                cursor.execute(
                    """
                    INSERT INTO SalesReturns (InvoiceID, ReturnDate, TotalAmount, Notes)
                    OUTPUT INSERTED.SalesReturnID
                    VALUES (?, ?, ?, ?)
                    """,
                    (id, datetime.now(), total_return_amount, notes or None),
                )
                sales_return_id = int(cursor.fetchone()[0])

                for line, return_qty, row_amount in return_rows:
                    cursor.execute(
                        """
                        INSERT INTO SalesReturnDetails (
                            SalesReturnID, InvoiceDetailID, ItemID, Particulars, Qty, Rate, LineAmount
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sales_return_id,
                            int(line.DetailID),
                            int(line.ItemID),
                            str(line.Particulars or "Item"),
                            int(return_qty),
                            float(line.Rate or 0),
                            float(row_amount),
                        ),
                    )

                new_total = max(float(invoice.TotalAmount or 0) - total_return_amount, 0.0)
                cursor.execute(
                    f"""
                    UPDATE Invoices
                    SET TotalAmount = ?
                    WHERE InvoiceID = ? AND {owner_sql()}
                    """,
                    (new_total, id),
                )
                refresh_invoice_settlement(cursor, id)
                db.commit()
                flash(
                    f"Sales return saved. Rs {total_return_amount:,.2f} adjusted from invoice."
                    + (f" Notes: {notes}" if notes else ""),
                    "success",
                )
                return redirect(url_for("invoices.invoice_payments", id=id))

        return render_template(
            "invoices/return.html",
            invoice=invoice,
            lines=lines,
            errors=errors.errors,
        )

    except Exception as e:
        db.rollback()
        flash(f"Error saving sales return: {str(e)}", "danger")
        return redirect(url_for("invoices.list_invoices"))

    finally:
        cursor.close()
