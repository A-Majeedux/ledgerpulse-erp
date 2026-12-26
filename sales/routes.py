from datetime import date, timedelta
from decimal import Decimal
from flask import Blueprint, render_template, request, redirect, url_for, abort, flash
from core.db import get_conn
from core import audit
from core.context import current_organization_id, require_organization
from core.docmenu import build_menu
from core.searchbar import read_search, search_filters, and_clauses, describe, suggest
from auth.services import require_permission, current_user_id
from accounting.services import create_journal_entry, post_journal_entry, UnbalancedEntryError
from sales.schema import UOM_CHOICES
from sales import credit_notes
from organizations.routes import ORG_COLUMNS
from sales.services import (clean_date, delete_draft_invoice, duplicate_invoice,
                            give_invoice_a_number, replace_invoice, reset_invoice_to_draft)
from core.money import to_decimal, money_round
from customers.services import credit_status, format_amount

bp = Blueprint("sales", __name__, url_prefix="/sales")


def _get_account_id_by_code(cursor, org_id, code):
    cursor.execute(
        "SELECT account_id FROM chart_of_accounts WHERE organization_id = %s AND code = %s",
        (org_id, code)
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _get_revenue_accounts(org_id):
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT account_id, code, name FROM chart_of_accounts
        WHERE organization_id = %s AND account_type = 'Revenue' AND is_active = TRUE
        ORDER BY code
    """, (org_id,))
    accounts = cursor.fetchall()
    cursor.close()
    conn.close()
    return accounts


def _get_active_products(org_id):
    conn = get_conn()
    cursor = conn.cursor()
    # On hand rides along with each product: the invoice form shows it beside
    # the name and warns when more is being sold than is on the shelf.
    cursor.execute("""
        SELECT p.product_id, p.name, p.unit, p.default_account_id, coa.name as account_name,
               COALESCE(p.on_hand, 0)
        FROM products p
        LEFT JOIN chart_of_accounts coa ON coa.account_id = p.default_account_id
        WHERE p.organization_id = %s AND p.is_active = TRUE
        ORDER BY p.name
    """, (org_id,))
    products = cursor.fetchall()
    cursor.close()
    conn.close()
    return products


def _get_active_sales_tax_rates(org_id):
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT sales_tax_rate_id, label, rate_percent FROM sales_tax_rates
        WHERE organization_id = %s AND is_active = TRUE
        ORDER BY rate_percent DESC
    """, (org_id,))
    rates = cursor.fetchall()
    cursor.close()
    conn.close()
    return rates


def _get_active_customers(org_id):
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT customer_id, name, nature_of_supply FROM customers
        WHERE organization_id = %s AND is_active = TRUE
        ORDER BY name
    """, (org_id,))
    customers = cursor.fetchall()
    cursor.close()
    conn.close()
    return customers


# ---------------------------------------------------------------------
# Product Master
# ---------------------------------------------------------------------
@bp.route("/products")
@require_organization
@require_permission("sales.view")
def products_list():
    """The products screen as cards, with the search box on top and the two
    figures his own screen shows on every card: Price and On hand."""
    org_id = current_organization_id()
    q = (request.args.get("q") or "").strip()
    conn = get_conn()
    cursor = conn.cursor()
    low_only = request.args.get("low") == "1"
    sql = """
        SELECT p.product_id, p.name, p.unit, coa.code, coa.name, p.is_active,
               COALESCE(p.sales_price, 0), COALESCE(p.on_hand, 0), p.last_landed_cost,
               COALESCE(p.reorder_level, 0)
        FROM products p
        LEFT JOIN chart_of_accounts coa ON coa.account_id = p.default_account_id
        WHERE p.organization_id = %s
    """
    params = [org_id]
    if low_only:
        # A product nobody set a level for is not "low" - it is unmanaged.
        sql += " AND COALESCE(p.reorder_level, 0) > 0 AND COALESCE(p.on_hand, 0) <= p.reorder_level"
    if q:
        sql += """ AND (p.name ILIKE %s OR p.unit ILIKE %s
                        OR coa.code ILIKE %s OR coa.name ILIKE %s)"""
        like = f"%{q}%"
        params.extend([like, like, like, like])
    sql += " ORDER BY p.name"
    cursor.execute(sql, tuple(params))
    products = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM products WHERE organization_id = %s", (org_id,))
    total_products = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM products WHERE organization_id = %s "
                   "AND COALESCE(reorder_level, 0) > 0 AND COALESCE(on_hand, 0) <= reorder_level",
                   (org_id,))
    low_count = cursor.fetchone()[0]
    cursor.close()
    conn.close()
    return render_template(
        "sales/products_list.html",
        products=products,
        q=q,
        total_products=total_products,
        low_count=low_count,
        low_only=low_only,
    )


@bp.route("/products/<int:product_id>/stock")
@require_organization
@require_permission("sales.view")
def product_stock(product_id):
    """One product's stock: what came in, what went out, and what is left.

    On hand used to be a figure typed on the product form that nothing moved.
    It is now the sum of the movements below - a purchase bill brings goods in
    at their landed cost, a posted invoice takes them out at the average cost -
    so this page is where the number can be argued with.
    """
    from core import stock

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT product_id, name, unit, COALESCE(on_hand, 0), COALESCE(last_landed_cost, 0),
               COALESCE(sales_price, 0), COALESCE(is_active, TRUE)
        FROM products WHERE product_id = %s AND organization_id = %s
    """, (product_id, org_id))
    product = cursor.fetchone()
    if not product:
        cursor.close()
        conn.close()
        abort(404)

    rows = stock.history(cursor, org_id, product_id)
    quantity, value = stock.balance(cursor, org_id, product_id)
    average = stock.average_cost(cursor, org_id, product_id)
    cursor.close()
    conn.close()

    return render_template("sales/product_stock.html", product=product, rows=rows,
                           quantity=quantity, value=value, average=average,
                           typed_on_hand=to_decimal(product[3]), no_movements=not rows)


def _product_price_and_stock(form):
    """Read the Price and On hand boxes. A figure that is not a number is
    refused before anything is written, with a message saying which one."""
    from decimal import InvalidOperation
    values = {}
    for field, label in (("sales_price", "Price"), ("on_hand", "On hand"),
                         ("reorder_level", "Reorder level")):
        raw = (form.get(field) or "").strip()
        if raw == "":
            values[field] = Decimal("0")
            continue
        try:
            number = Decimal(raw.replace(",", ""))
        except (InvalidOperation, ValueError):
            raise ValueError(f"{label} must be a number (for example 1250.50).")
        if number < 0:
            raise ValueError(f"{label} cannot be less than zero.")
        values[field] = number
    return values


@bp.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def edit_product(product_id):
    """Price, On hand, name, unit, revenue account and Active - all of it on
    the product itself. Nothing about an invoice already written changes."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT product_id, name, unit, default_account_id, is_active,
               COALESCE(sales_price, 0), COALESCE(on_hand, 0), COALESCE(reorder_level, 0)
        FROM products
        WHERE product_id = %s AND organization_id = %s
    """, (product_id, org_id))
    product = cursor.fetchone()
    if not product:
        cursor.close()
        conn.close()
        abort(404)

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            cursor.close()
            conn.close()
            return render_template(
                "sales/edit_product.html",
                product=product,
                uom_choices=UOM_CHOICES,
                accounts=_get_revenue_accounts(org_id),
                error="The product needs a name.",
            )
        try:
            figures = _product_price_and_stock(request.form)
        except ValueError as error:
            cursor.close()
            conn.close()
            return render_template(
                "sales/edit_product.html",
                product=product,
                uom_choices=UOM_CHOICES,
                accounts=_get_revenue_accounts(org_id),
                error=str(error),
            )
        default_acc = request.form.get("default_account_id") or None
        if default_acc:
            cursor.execute(
                "SELECT 1 FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s",
                (int(default_acc), org_id))
            if not cursor.fetchone():
                cursor.close()
                conn.close()
                abort(400)
        cursor.execute("""
            UPDATE products
            SET name = %s, unit = %s, default_account_id = %s,
                sales_price = %s, on_hand = %s, is_active = %s, reorder_level = %s
            WHERE product_id = %s AND organization_id = %s
        """, (
            name,
            request.form.get("unit", "Units"),
            int(default_acc) if default_acc else None,
            figures["sales_price"],
            figures["on_hand"],
            request.form.get("is_active") == "on",
            figures["reorder_level"],
            product_id,
            org_id,
        ))
        conn.commit()
        cursor.close()
        conn.close()
        return redirect(url_for("sales.products_list"))

    cursor.close()
    conn.close()
    return render_template(
        "sales/edit_product.html",
        product=product,
        uom_choices=UOM_CHOICES,
        accounts=_get_revenue_accounts(org_id),
        error=None,
    )


@bp.route("/products/new", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def new_product():
    org_id = current_organization_id()
    if request.method == "POST":
        conn = get_conn()
        cursor = conn.cursor()
        default_acc = request.form.get("default_account_id") or None
        if default_acc:
            cursor.execute("SELECT 1 FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s", (int(default_acc), org_id))
            if not cursor.fetchone():
                conn.rollback()
                cursor.close()
                conn.close()
                abort(400)
        else:
            default_acc = _get_account_id_by_code(cursor, org_id, "4000")

        try:
            figures = _product_price_and_stock(request.form)
        except ValueError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return render_template(
                "sales/new_product.html",
                uom_choices=UOM_CHOICES,
                accounts=_get_revenue_accounts(org_id),
                error=str(error),
            )

        cursor.execute("""
            INSERT INTO products (organization_id, name, unit, default_account_id,
                                  sales_price, on_hand, reorder_level)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            org_id,
            request.form["name"].strip(),
            request.form.get("unit", "Units"),
            default_acc,
            figures["sales_price"],
            figures["on_hand"],
            figures["reorder_level"],
        ))
        conn.commit()
        cursor.close()
        conn.close()
        return redirect(url_for("sales.products_list"))

    return render_template(
        "sales/new_product.html",
        uom_choices=UOM_CHOICES,
        accounts=_get_revenue_accounts(org_id),
        error=None,
    )


# ---------------------------------------------------------------------
# Sales Tax Rates Master
# ---------------------------------------------------------------------
@bp.route("/tax-rates")
@require_organization
@require_permission("sales.view")
def sales_tax_rates_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT sales_tax_rate_id, label, rate_percent, is_active
        FROM sales_tax_rates
        WHERE organization_id = %s
        ORDER BY rate_percent DESC
    """, (org_id,))
    rates = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("sales/sales_tax_rates_list.html", rates=rates)


@bp.route("/tax-rates/new", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def new_sales_tax_rate():
    org_id = current_organization_id()
    if request.method == "POST":
        conn = get_conn()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO sales_tax_rates (organization_id, label, rate_percent)
            VALUES (%s, %s, %s)
        """, (
            org_id,
            request.form["label"].strip(),
            to_decimal(request.form["rate_percent"]),
        ))
        conn.commit()
        cursor.close()
        conn.close()
        return redirect(url_for("sales.sales_tax_rates_list"))

    return render_template("sales/new_sales_tax_rate.html")


@bp.route("/tax-rates/<int:tax_rate_id>/toggle", methods=["POST"])
@require_organization
@require_permission("sales.create")
def toggle_sales_tax_rate(tax_rate_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM sales_tax_rates WHERE sales_tax_rate_id = %s AND organization_id = %s",
        (tax_rate_id, org_id)
    )
    if not cursor.fetchone():
        cursor.close()
        conn.close()
        abort(404)

    cursor.execute("""
        UPDATE sales_tax_rates SET is_active = NOT is_active
        WHERE sales_tax_rate_id = %s AND organization_id = %s
    """, (tax_rate_id, org_id))
    conn.commit()
    cursor.close()
    conn.close()
    return redirect(url_for("sales.sales_tax_rates_list"))


# ---------------------------------------------------------------------
# Sales Invoices
# ---------------------------------------------------------------------
@bp.route("/invoices")
@require_organization
@require_permission("sales.view")
def sales_invoices_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    # The search bar: a number, a customer, a label on a line, the letter of
    # credit reference, a status, a month, or a range of dates.
    search = read_search(request)
    clauses, params = search_filters(
        search,
        text_columns=["si.invoice_no", "si.lc_reference", "c.name", "sil.label"],
        status_column="si.status",
        date_column="si.invoice_date",
        partner_column="c.name",
        account_column="sil.account_id",
    )
    # Accounts are needed twice: to filter by expense head, and to name the head
    # the list is filtered to in the sentence under the bar.
    accounts = _filter_accounts(cursor, org_id)
    search.description = describe(search, accounts)
    # Suggested from what is already in the books: the numbers, the customers and
    # the labels this company has used.
    suggestions = {
        "q": suggest(cursor, [
            ("SELECT invoice_no FROM sales_invoices WHERE organization_id = %s AND invoice_no IS NOT NULL "
             "ORDER BY sales_invoice_id DESC LIMIT 40", (org_id,)),
            ("SELECT name FROM customers WHERE organization_id = %s ORDER BY customer_id DESC LIMIT 40", (org_id,)),
            ("SELECT DISTINCT sil.label FROM sales_invoice_lines sil "
             "JOIN sales_invoices si ON si.sales_invoice_id = sil.sales_invoice_id "
             "WHERE si.organization_id = %s AND sil.label IS NOT NULL LIMIT 40", (org_id,)),
        ]),
        "partner": suggest(cursor, [
            ("SELECT name FROM customers WHERE organization_id = %s ORDER BY name LIMIT 60", (org_id,)),
        ]),
    }
    cursor.execute("""
        SELECT si.sales_invoice_id, c.name, si.invoice_date, si.due_date, si.status,
               COALESCE(SUM(sil.total), 0) AS total, si.invoice_no, si.lc_reference,
               COALESCE(si.paid_amount, 0) AS paid, c.phone, poster.user_name
        FROM sales_invoices si
        JOIN customers c ON c.customer_id = si.customer_id
        LEFT JOIN sales_invoice_lines sil ON sil.sales_invoice_id = si.sales_invoice_id
        /* who posted it, from the document's own diary (core/audit.py) */
        LEFT JOIN LATERAL (
            SELECT th.user_name FROM transaction_history th
            WHERE th.organization_id = si.organization_id
              AND th.subject_type = 'SalesInvoice'
              AND th.subject_id = si.sales_invoice_id
              AND th.action = 'Posted'
            ORDER BY th.happened_at DESC, th.history_id DESC LIMIT 1
        ) poster ON TRUE
        WHERE si.organization_id = %s
    """ + and_clauses(clauses) + """
        GROUP BY si.sales_invoice_id, c.name, si.invoice_no, si.lc_reference, si.paid_amount,
                 c.phone, poster.user_name
        ORDER BY si.invoice_date DESC, si.sales_invoice_id DESC
    """, [org_id] + params)
    invoices = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("sales/sales_invoices_list.html", invoices=invoices,
                           search=search, accounts=accounts, suggestions=suggestions)


@bp.route("/invoices/new", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def new_sales_invoice():
    org_id = current_organization_id()
    if request.method == "POST":
        customer_id = int(request.form["customer_id"])
        product_ids = request.form.getlist("product_id[]")
        labels = request.form.getlist("label[]")
        account_ids = request.form.getlist("account_id[]")
        units = request.form.getlist("unit[]")
        quantities = request.form.getlist("quantity[]")
        rates = request.form.getlist("rate[]")
        discount_percents = request.form.getlist("discount_percent[]")
        tax_rate_ids = request.form.getlist("sales_tax_rate_id[]")

        # The Delivery Date box. A date that is not a date stops the invoice
        # before it is saved, and the message says what to correct.
        # (A letter of credit is a purchase reference - imports - so a sales
        # invoice neither asks for one nor stores one. The column stays in the
        # table so invoices entered earlier keep their history.)
        try:
            delivery_date = clean_date(request.form.get("delivery_date"))
        except ValueError as error:
            return render_template(
                "sales/new_sales_invoice.html",
                customers=_get_active_customers(org_id),
                products=_get_active_products(org_id),
                accounts=_get_revenue_accounts(org_id),
                tax_rates=_get_active_sales_tax_rates(org_id),
                uom_choices=UOM_CHOICES,
                error=str(error),
                today=date.today().isoformat(),
            )

        conn = get_conn()
        cursor = conn.cursor()

        cursor.execute("SELECT 1 FROM customers WHERE customer_id = %s AND organization_id = %s", (customer_id, org_id))
        if not cursor.fetchone():
            conn.rollback()
            cursor.close()
            conn.close()
            abort(400)
        for p_id in product_ids:
            if p_id:
                cursor.execute("SELECT 1 FROM products WHERE product_id = %s AND organization_id = %s", (int(p_id), org_id))
                if not cursor.fetchone():
                    conn.rollback()
                    cursor.close()
                    conn.close()
                    abort(400)
        for a_id in account_ids:
            if a_id:
                cursor.execute("SELECT 1 FROM chart_of_accounts WHERE account_id = %s AND organization_id = %s", (int(a_id), org_id))
                if not cursor.fetchone():
                    conn.rollback()
                    cursor.close()
                    conn.close()
                    abort(400)
        for t_id in tax_rate_ids:
            if t_id:
                cursor.execute("SELECT 1 FROM sales_tax_rates WHERE sales_tax_rate_id = %s AND organization_id = %s", (int(t_id), org_id))
                if not cursor.fetchone():
                    conn.rollback()
                    cursor.close()
                    conn.close()
                    abort(400)

        # Retention: a percentage of the whole document, held back until the
        # customer accepts. Read before anything is written, so a figure that is
        # not a percentage comes back with a message instead of a half-saved invoice.
        from core import retention as retention_rules
        try:
            retention_percent = retention_rules.read_percent(request.form.get("retention_percent"))
        except ValueError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return render_template("sales/new_sales_invoice.html",
                                   customers=_get_active_customers(org_id),
                                   products=_get_active_products(org_id),
                                   accounts=_get_revenue_accounts(org_id),
                                   tax_rates=_get_active_sales_tax_rates(org_id),
                                   uom_choices=UOM_CHOICES, error=str(error),
                                   today=date.today().isoformat(), form=request.form)

        # The due date the customer was given. If nobody typed one, his card's
        # payment terms fill it in here as well as on the screen, so an invoice
        # saved with the warning turned off in the browser still has a due date.
        due_date = request.form.get("due_date") or None
        payment_terms = request.form.get("payment_terms", "").strip() or None
        if due_date is None:
            cursor.execute("SELECT payment_terms_days FROM customers WHERE customer_id = %s AND organization_id = %s",
                           (customer_id, org_id))
            terms_row = cursor.fetchone()
            days = terms_row[0] if terms_row else None
            if days:
                due_date = (date.fromisoformat(request.form["invoice_date"]) + timedelta(days=int(days))).isoformat()
                payment_terms = payment_terms or f"{int(days)} days"

        cursor.execute("""
            INSERT INTO sales_invoices
                (organization_id, customer_id, invoice_date, due_date, payment_terms, journal_name,
                 delivery_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING sales_invoice_id
        """, (
            org_id,
            customer_id,
            request.form["invoice_date"],
            due_date,
            payment_terms,
            request.form.get("journal_name", "Customer Invoices").strip(),
            delivery_date,
        ))
        sales_invoice_id = cursor.fetchone()[0]
        # The invoice's own number: given here, and never changed afterwards
        # (sales/services.py).
        invoice_no = give_invoice_a_number(cursor, org_id, sales_invoice_id, request.form["invoice_date"])

        # Fetch tax rates for lookups
        cursor.execute("SELECT sales_tax_rate_id, rate_percent FROM sales_tax_rates WHERE organization_id = %s", (org_id,))
        tax_map = dict(cursor.fetchall())

        net_revenue_by_account = {}
        total_tax = to_decimal(0)
        invoice_grand_total = to_decimal(0)

        for i in range(len(product_ids)):
            if not product_ids[i]:
                continue

            pid = int(product_ids[i])
            qty = to_decimal(quantities[i] or 1)
            rate = to_decimal(rates[i] or 0)
            disc_pct = to_decimal(discount_percents[i] or 0)
            gross = qty * rate
            disc_amt = money_round(gross * (disc_pct / Decimal("100")))
            net = money_round(gross - disc_amt)

            tax_id = int(tax_rate_ids[i]) if tax_rate_ids[i] else None
            tax_pct = to_decimal(tax_map.get(tax_id, 0)) if tax_id else to_decimal(0)
            tax_amt = money_round(net * (tax_pct / Decimal("100")))
            line_tot = money_round(net + tax_amt)

            acc_id = int(account_ids[i])
            net_revenue_by_account[acc_id] = net_revenue_by_account.get(acc_id, to_decimal(0)) + net
            total_tax += tax_amt
            invoice_grand_total += line_tot

            cursor.execute("""
                INSERT INTO sales_invoice_lines
                    (sales_invoice_id, product_id, label, account_id, unit,
                     quantity, rate, discount_percent, discount_amount,
                     sales_tax_rate_id, tax_amount, total, line_order)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                sales_invoice_id, pid, labels[i].strip() or None, acc_id,
                units[i], qty, rate, disc_pct, disc_amt,
                tax_id, tax_amt, line_tot, i,
            ))

        cursor.execute("SELECT name FROM customers WHERE customer_id = %s", (customer_id,))
        customer_name = cursor.fetchone()[0]
        trade_receivables_id = _get_account_id_by_code(cursor, org_id, "1100")
        output_tax_id = _get_account_id_by_code(cursor, org_id, "2200")

        # What the customer holds back, and therefore what we may collect now.
        retention_amount = retention_rules.amount_for(invoice_grand_total, retention_percent)
        collectable = money_round(invoice_grand_total - retention_amount)
        cursor.execute("""
            UPDATE sales_invoices
            SET retention_percent = %s, retention_amount = %s, retention_held = %s
            WHERE sales_invoice_id = %s
        """, (retention_percent, retention_amount, retention_amount, sales_invoice_id))

        # Double-entry posting setup:
        # Dr Trade Receivables (what is collectable now)
        # Dr Retention Receivable (what the customer holds back, when there is any)
        # Cr Sales Revenue per account (Net of discount)
        # Cr Output Tax Payable (Sales Tax)
        je_lines = [{
            "account_id": trade_receivables_id,
            "partner_name": customer_name,
            "label": f"Customer Invoice {invoice_no} - {customer_name}",
            "debit": collectable,
            "credit": 0,
        }]
        if retention_amount > 0:
            je_lines.append({
                "account_id": retention_rules.retention_receivable_id(cursor, org_id),
                "partner_name": customer_name,
                "label": f"Retention {retention_percent:g}% held - Invoice {invoice_no}",
                "debit": retention_amount,
                "credit": 0,
            })

        for acc_id, rev_amt in net_revenue_by_account.items():
            if rev_amt > 0:
                je_lines.append({
                    "account_id": acc_id,
                    "partner_name": customer_name,
                    "label": f"Sales - {customer_name}",
                    "debit": 0,
                    "credit": rev_amt,
                })

        if total_tax > 0:
            je_lines.append({
                "account_id": output_tax_id,
                "partner_name": customer_name,
                "label": f"Output Sales Tax - {customer_name}",
                "debit": 0,
                "credit": total_tax,
            })

        try:
            journal_header_id = create_journal_entry(
                cursor,
                organization_id=org_id,
                reference=f"Invoice {invoice_no} - {customer_name}",
                accounting_date=request.form["invoice_date"],
                journal_name=request.form.get("journal_name", "Customer Invoices").strip(),
                lines=je_lines,
                source_type="SalesInvoice",
                source_id=sales_invoice_id,
                auto_post=False,
            )
            cursor.execute(
                "UPDATE sales_invoices SET journal_header_id = %s WHERE sales_invoice_id = %s",
                (journal_header_id, sales_invoice_id)
            )
            conn.commit()
        except UnbalancedEntryError as error:
            conn.rollback()
            cursor.close()
            conn.close()
            return render_template(
                "sales/new_sales_invoice.html",
                customers=_get_active_customers(org_id),
                products=_get_active_products(org_id),
                accounts=_get_revenue_accounts(org_id),
                tax_rates=_get_active_sales_tax_rates(org_id),
                uom_choices=UOM_CHOICES,
                error=str(error),
                today=date.today().isoformat(),
            )

        cursor.close()
        conn.close()
        return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))

    return render_template(
        "sales/new_sales_invoice.html",
        customers=_get_active_customers(org_id),
        products=_get_active_products(org_id),
        accounts=_get_revenue_accounts(org_id),
        tax_rates=_get_active_sales_tax_rates(org_id),
        uom_choices=UOM_CHOICES,
        error=None,
        today=date.today().isoformat(),
    )


def _invoice_trail(org_id, customer_name, customer_id, journal_header_id, invoice_no, receipts_applied):
    """The chips under an invoice's title: who it is for, its journal entry, and
    every receipt that has been matched to it."""
    chips = [{"icon": "i-customers", "label": customer_name, "meta": "Customer",
              "url": url_for("customers.customer_view", customer_id=customer_id)},
             {"icon": "i-ledger", "label": "Statement", "meta": "account",
              "url": url_for("customers.customer_statement", customer_id=customer_id)}]
    if journal_header_id:
        chips.append({"icon": "i-journal", "label": "Journal entry", "meta": "#%s" % journal_header_id,
                      "url": url_for("accounting.journal_entry_detail",
                                     journal_header_id=journal_header_id)})
    for receipt in receipts_applied:
        chips.append({"icon": "i-receipt", "label": receipt["voucher_no"] or ("Receipt #%s" % receipt["id"]),
                      "meta": "receipt · {:,.2f}".format(to_decimal(receipt["amount"] or 0)),
                      "url": url_for("customers.customer_receipt_detail",
                                     customer_receipt_id=receipt["id"])})
    return chips


def _filter_accounts(cursor, org_id):
    """The accounts a list may be filtered to: (id, 'code · name')."""
    cursor.execute("""
        SELECT account_id, code || ' · ' || name FROM chart_of_accounts
        WHERE organization_id = %s AND is_active = TRUE ORDER BY code
    """, (org_id,))
    return cursor.fetchall()


@bp.route("/invoices/<int:sales_invoice_id>")
@require_organization
@require_permission("sales.view")
def sales_invoice_detail(sales_invoice_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT si.sales_invoice_id, c.name, si.invoice_date, si.due_date,
               si.status, si.journal_header_id, si.payment_terms,
               si.invoice_no, si.lc_reference, si.delivery_date, c.ntn, c.address, c.city,
               si.journal_name, header.accounting_date, COALESCE(si.paid_amount, 0),
               c.strn, c.province, c.phone, c.email, c.customer_no, c.nature_of_supply, c.cnic,
               c.registration_type,
               COALESCE(si.retention_percent, 0), COALESCE(si.retention_amount, 0),
               COALESCE(si.retention_held, 0), si.retention_released_at, si.retention_released_by
        FROM sales_invoices si
        JOIN customers c ON c.customer_id = si.customer_id
        LEFT JOIN journal_headers header ON header.journal_header_id = si.journal_header_id
        WHERE si.sales_invoice_id = %s AND si.organization_id = %s
    """, (sales_invoice_id, org_id))
    invoice = cursor.fetchone()
    if not invoice:
        cursor.close()
        conn.close()
        abort(404)

    cursor.execute("""
        SELECT p.name, sil.label, coa.code, coa.name, sil.unit,
               sil.quantity, sil.rate, sil.discount_percent, sil.discount_amount,
               str.label, sil.tax_amount, sil.total
        FROM sales_invoice_lines sil
        JOIN products p ON p.product_id = sil.product_id
        JOIN chart_of_accounts coa ON coa.account_id = sil.account_id
        LEFT JOIN sales_tax_rates str ON str.sales_tax_rate_id = sil.sales_tax_rate_id
        WHERE sil.sales_invoice_id = %s
        ORDER BY sil.line_order
    """, (sales_invoice_id,))
    lines = cursor.fetchall()

    # What this invoice did to stock, once it was posted.
    cursor.execute("""
        SELECT p.name, p.unit, sm.quantity, COALESCE(sm.unit_cost, 0), COALESCE(sm.value, 0),
               COALESCE(p.on_hand, 0)
        FROM stock_movements sm JOIN products p ON p.product_id = sm.product_id
        WHERE sm.organization_id = %s AND sm.source_type = 'SalesInvoice' AND sm.source_id = %s
        ORDER BY sm.stock_movement_id
    """, (org_id, sales_invoice_id))
    stock_moves = cursor.fetchall()
    cursor.close()
    conn.close()

    total_gross = sum((to_decimal(l[5]) * to_decimal(l[6]) for l in lines), to_decimal(0))
    total_discount = sum((to_decimal(l[8]) for l in lines), to_decimal(0))
    total_tax = sum((to_decimal(l[10]) for l in lines), to_decimal(0))
    grand_total = sum((to_decimal(l[11]) for l in lines), to_decimal(0))

    # The tax, added up tax rate by tax rate, the way the paper breaks it down
    # (Sage's "VAT Breakdown"): what was taxed, at what rate, and how much.
    tax_breakdown = []
    by_rate = {}
    for line in lines:
        label = line[9] or "No tax"
        taxed = to_decimal(line[11]) - to_decimal(line[10])       # the line, less its tax
        entry = by_rate.setdefault(label, {"taxed": to_decimal(0), "tax": to_decimal(0)})
        entry["taxed"] += taxed
        entry["tax"] += to_decimal(line[10])
    for label, figures in by_rate.items():
        if figures["tax"] <= 0:
            continue
        tax_breakdown.append({
            "label": label,
            "taxed": money_round(figures["taxed"]),
            "tax": money_round(figures["tax"]),
        })

    # What the customer receipts have already been applied to this invoice
    # (customers/services.py keeps the allocation rows; paid_amount is their
    # total on the invoice itself).
    paid_amount = money_round(to_decimal(invoice[15] or 0))
    # What the customer is holding back is not due yet, so it is not in what we
    # chase - but the invoice total is still the whole thing.
    from core import retention as retention_rules

    # (columns are numbered from the SELECT above: registration_type is 23)
    retention = {
        "percent": to_decimal(invoice[24] or 0),
        "percent_text": retention_rules.percent_text(invoice[24]),
        "amount": money_round(to_decimal(invoice[25] or 0)),
        "held": money_round(to_decimal(invoice[26] or 0)),
        "released_at": invoice[27],
        "released_by_id": invoice[28],
    }
    if invoice[28]:
        conn = get_conn()
        cursor = conn.cursor()
        retention["released_by"] = retention_rules.released_by_name(cursor, invoice[28])
        cursor.close()
        conn.close()
    else:
        retention["released_by"] = None
    still_due = money_round(grand_total - retention["held"] - paid_amount)

    # On a draft, what the credit limit says about it - the page then offers the
    # "save anyway" tick instead of a Post button that quietly does nothing.
    credit = None
    conn = get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT customer_id, invoice_no, journal_header_id FROM sales_invoices "
                       "WHERE sales_invoice_id = %s AND organization_id = %s", (sales_invoice_id, org_id))
        customer_id, invoice_no, journal_header_id = cursor.fetchone()
        if invoice[4] != "Posted":
            credit = credit_status(cursor, org_id, customer_id, extra=grand_total)

        # The money already matched to this invoice, each one a link to the
        # receipt itself - so "which receipt paid this?" is one click, not a
        # walk through a list.
        cursor.execute("""
            SELECT receipt.customer_receipt_id, receipt.voucher_no, receipt.receipt_date,
                   allocation.allocated_amount
            FROM customer_receipt_allocations allocation
            JOIN customer_receipts receipt ON receipt.customer_receipt_id = allocation.customer_receipt_id
            WHERE allocation.sales_invoice_id = %s
            ORDER BY receipt.receipt_date, receipt.customer_receipt_id
        """, (sales_invoice_id,))
        receipts_applied = [{"id": row[0], "voucher_no": row[1], "date": row[2], "amount": row[3]}
                            for row in cursor.fetchall()]

        # And the receipts of this customer that still have money unapplied, so
        # one of them can be matched to this invoice from here.
        cursor.execute("""
            SELECT receipt.customer_receipt_id, receipt.voucher_no, receipt.receipt_date, receipt.amount,
                   COALESCE((SELECT SUM(a.allocated_amount) FROM customer_receipt_allocations a
                             WHERE a.customer_receipt_id = receipt.customer_receipt_id), 0) AS applied,
                   COALESCE(receipt.is_advance, FALSE)
            FROM customer_receipts receipt
            WHERE receipt.organization_id = %s AND receipt.customer_id = %s
              AND COALESCE(receipt.status, 'Posted') <> 'Draft'
            ORDER BY COALESCE(receipt.is_advance, FALSE) DESC,
                     receipt.receipt_date, receipt.customer_receipt_id
        """, (org_id, customer_id))
        unapplied_receipts = []
        for row in cursor.fetchall():
            left = money_round(to_decimal(row[3] or 0) - to_decimal(row[4] or 0))
            if left > 0:
                # An advance is offered first: that is the money that was set
                # aside for exactly this - settling an invoice that arrived later.
                unapplied_receipts.append({"id": row[0], "voucher_no": row[1], "date": row[2],
                                           "left": left, "is_advance": bool(row[5])})
    finally:
        cursor.close()
        conn.close()

    return render_template(
        "sales/sales_invoice_detail.html",
        history=audit.history(org_id, "SalesInvoice", sales_invoice_id),
        invoice=invoice,
        lines=lines,
        total_gross=total_gross,
        total_discount=total_discount,
        total_tax=total_tax,
        grand_total=grand_total,
        paid_amount=paid_amount,
        still_due=still_due,
        credit=credit,
        tax_breakdown=tax_breakdown,
        customer_id=customer_id,
        over_limit=(credit["over"] if credit else False),
        refused_over_limit=bool(request.args.get("over_limit")),
        receipts_applied=receipts_applied,
        stock_moves=stock_moves,
        unapplied_receipts=unapplied_receipts,
        retention=retention,
        menu=build_menu("sales_invoice", sales_invoice_id, status=invoice[4],
                        user_id=current_user_id(), organization_id=org_id,
                        extra={"no_retention_held": retention["held"] <= 0}),
        trail=_invoice_trail(org_id, invoice[1], customer_id, journal_header_id, invoice_no, receipts_applied),
    )


@bp.route("/invoices/<int:sales_invoice_id>/release-retention", methods=["POST"])
@require_organization
@require_permission("sales.post")
def release_invoice_retention(sales_invoice_id):
    """Let go of the money the customer was holding back.

    A separate event with its own entry and its own stamp: Trade Receivables up,
    Retention Receivable down. From that moment the amount is collectable and it
    ages like any other debt.
    """
    from core import retention as retention_rules

    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        result = retention_rules.release_customer_retention(
            cursor, org_id, sales_invoice_id, user_id=current_user_id())
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
    cursor.close()
    conn.close()
    flash(f"Retention of {result['amount']:,.2f} released. {result['customer_name']} now owes it "
          f"as ordinary debt, and it will age like the rest.", "success")
    return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))


@bp.route("/invoices/<int:sales_invoice_id>/apply-receipt", methods=["POST"])
@require_organization
@require_permission("sales.post")
def apply_receipt_to_invoice(sales_invoice_id):
    """Match an existing receipt of this customer to this invoice.

    The same check the receipt screen makes runs here (customers.services), so
    an amount bigger than the invoice still owes, or bigger than the receipt has
    left, is refused with the reason instead of saved.
    """
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT customer_id, status FROM sales_invoices "
                       "WHERE sales_invoice_id = %s AND organization_id = %s", (sales_invoice_id, org_id))
        row = cursor.fetchone()
        if not row:
            abort(404)
        customer_id, status = row
        if (status or "").lower() != "posted":
            flash("A draft invoice cannot take money yet - post it first.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
        try:
            receipt_id = int(request.form.get("customer_receipt_id") or 0)
            amount = to_decimal(request.form.get("amount") or 0)
        except (TypeError, ValueError):
            flash("Choose a receipt and type an amount.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
        if not receipt_id or amount <= 0:
            flash("Choose a receipt and type an amount bigger than zero.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))

        cursor.execute("SELECT customer_id, amount, voucher_no, status FROM customer_receipts "
                       "WHERE customer_receipt_id = %s AND organization_id = %s", (receipt_id, org_id))
        receipt = cursor.fetchone()
        if not receipt:
            abort(404)
        if (receipt[3] or "").strip().lower() == "draft":
            flash(f"{receipt[2] or 'That receipt'} is a draft, so its money is not in the books yet. "
                  f"Post it first, then match it.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
        if int(receipt[0]) != int(customer_id):
            flash("That receipt belongs to another customer.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))

        from customers.services import apply_receipt_to_invoices
        try:
            apply_receipt_to_invoices(cursor, org_id, receipt_id, customer_id, receipt[1],
                                      [(sales_invoice_id, amount)])
        except ValueError as error:
            conn.rollback()
            flash(str(error), "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
        conn.commit()
        flash(f"{format_amount(amount)} of {(receipt[2] or 'the receipt')} is now matched to this invoice.", "success")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))


@bp.route("/invoices/<int:sales_invoice_id>/edit", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def edit_sales_invoice(sales_invoice_id):
    """Correct a draft invoice, in the same form that writes a new one.

    The invoice keeps its number; its lines, its wording and its draft journal
    entry are written again from what is on the form.
    """
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT invoice_no, status FROM sales_invoices "
                       "WHERE sales_invoice_id = %s AND organization_id = %s", (sales_invoice_id, org_id))
        found = cursor.fetchone()
        if not found:
            abort(404)
        invoice_no, status = found

        def page(**kwargs):
            return render_template(
                "sales/new_sales_invoice.html",
                customers=_get_active_customers(org_id),
                products=_get_active_products(org_id),
                accounts=_get_revenue_accounts(org_id),
                tax_rates=_get_active_sales_tax_rates(org_id),
                uom_choices=UOM_CHOICES, today=date.today().isoformat(),
                draft={"id": sales_invoice_id, "invoice_no": invoice_no}, **kwargs)

        # Only a draft is corrected here; a posted invoice is reset to a draft
        # first, on purpose, from its own page.
        if (status or "").lower() != "draft":
            flash(f"{invoice_no or 'That invoice'} is posted. Reset it to a draft before changing it.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
        cursor.execute("SELECT COUNT(*) FROM customer_receipt_allocations WHERE sales_invoice_id = %s",
                       (sales_invoice_id,))
        if cursor.fetchone()[0]:
            flash("A receipt is matched to this invoice, so it cannot be changed. Unmatch it first.", "error")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))

        if request.method == "POST":
            product_ids = request.form.getlist("product_id[]")
            labels = request.form.getlist("label[]")
            account_ids = request.form.getlist("account_id[]")
            units = request.form.getlist("unit[]")
            quantities = request.form.getlist("quantity[]")
            rates = request.form.getlist("rate[]")
            discounts = request.form.getlist("discount_percent[]")
            tax_ids = request.form.getlist("sales_tax_rate_id[]")

            lines = []
            for index, product_id in enumerate(product_ids):
                if not product_id:
                    continue
                lines.append({
                    "product_id": int(product_id),
                    "label": (labels[index] or "").strip() or None if index < len(labels) else None,
                    "account_id": int(account_ids[index]),
                    "unit": units[index] if index < len(units) else None,
                    "quantity": quantities[index] if index < len(quantities) else 1,
                    "rate": rates[index] if index < len(rates) else 0,
                    "discount_percent": discounts[index] if index < len(discounts) else 0,
                    "sales_tax_rate_id": int(tax_ids[index]) if index < len(tax_ids) and tax_ids[index] else None,
                })
            if not lines:
                return page(error="An invoice needs at least one line.")

            try:
                delivery_date = clean_date(request.form.get("delivery_date"))
            except ValueError as error:
                return page(error=str(error))

            due_date = request.form.get("due_date") or None
            payment_terms = request.form.get("payment_terms", "").strip() or None
            if due_date is None:
                cursor.execute("SELECT payment_terms_days FROM customers "
                               "WHERE customer_id = %s AND organization_id = %s",
                               (int(request.form["customer_id"]), org_id))
                terms_row = cursor.fetchone()
                days = terms_row[0] if terms_row else None
                if days:
                    due_date = (date.fromisoformat(request.form["invoice_date"])
                                + timedelta(days=int(days))).isoformat()
                    payment_terms = payment_terms or f"{int(days)} days"

            try:
                replace_invoice(cursor, org_id, sales_invoice_id, header={
                    "customer_id": int(request.form["customer_id"]),
                    "invoice_date": request.form["invoice_date"],
                    "due_date": due_date,
                    "payment_terms": payment_terms,
                    "journal_name": request.form.get("journal_name", "Customer Invoices").strip(),
                    "delivery_date": delivery_date,
                    "retention_percent": request.form.get("retention_percent", ""),
                }, raw_lines=lines)
                conn.commit()
            except (UnbalancedEntryError, ValueError) as error:
                conn.rollback()
                return page(error=str(error))
            flash(f"{invoice_no} is corrected. Post it when you are ready.", "success")
            return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))

        # ---- the form, filled with what the invoice says today --------------
        cursor.execute("""
            SELECT customer_id, invoice_date, due_date, payment_terms, journal_name, delivery_date,
                   COALESCE(retention_percent, 0)
            FROM sales_invoices WHERE sales_invoice_id = %s
        """, (sales_invoice_id,))
        (customer_id, invoice_date, due_date, payment_terms, journal_name, delivery_date,
         retention_percent) = cursor.fetchone()
        cursor.execute("""
            SELECT product_id, label, account_id, unit, quantity, rate, discount_percent,
                   sales_tax_rate_id
            FROM sales_invoice_lines WHERE sales_invoice_id = %s ORDER BY line_order
        """, (sales_invoice_id,))
        draft_lines = [{
            "product_id": row[0], "label": row[1] or "", "account_id": row[2], "unit": row[3],
            "quantity": str(row[4]), "rate": str(row[5]), "discount_percent": str(row[6] or 0),
            "sales_tax_rate_id": row[7],
        } for row in cursor.fetchall()]
        header = {
            "customer_id": customer_id,
            "invoice_date": invoice_date.isoformat() if invoice_date else "",
            "due_date": due_date.isoformat() if due_date else "",
            "payment_terms": payment_terms or "",
            "journal_name": journal_name or "Customer Invoices",
            "delivery_date": delivery_date.isoformat() if delivery_date else "",
            "retention_percent": (f"{retention_percent:g}" if retention_percent else ""),
        }
        return page(draft_header=header, draft_lines=draft_lines)
    finally:
        cursor.close()
        conn.close()


@bp.route("/invoices/<int:sales_invoice_id>/reset-to-draft", methods=["POST"])
@require_organization
@require_permission("sales.post")
def reset_invoice_to_draft_route(sales_invoice_id):
    """Take a posted invoice back to a draft so it can be corrected.

    Its journal entry goes back to Draft with it, so the books stop carrying an
    invoice that is about to change. Refused while a receipt is matched to it.
    """
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        invoice_no = reset_invoice_to_draft(cursor, org_id, sales_invoice_id)
        from core import stock
        stock.undo_document(cursor, org_id, "SalesInvoice", sales_invoice_id)
        # and the cost of those goods is no longer an expense
        cursor.execute("SELECT journal_header_id FROM sales_invoices WHERE sales_invoice_id = %s",
                       (sales_invoice_id,))
        row = cursor.fetchone()
        if row:
            stock.remove_cogs_entry(cursor, row[0])
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "SalesInvoice", sales_invoice_id, "Reset",
                   f"{invoice_no or 'The invoice'} went back to a draft: its entry, its cost and its stock movements were undone")
        conn.commit()
    except ValueError as error:
        conn.rollback()
        flash(str(error), "error")
    else:
        flash(f"{invoice_no or 'The invoice'} is a draft again. Correct it, then post it.", "success")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))


@bp.route("/invoices/<int:sales_invoice_id>/duplicate", methods=["POST"])
@require_organization
@require_permission("sales.create")
def duplicate_sales_invoice(sales_invoice_id):
    """Copy an invoice into a new draft (the gear menu on the invoice page)."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        new_id, new_number = duplicate_invoice(cursor, org_id, sales_invoice_id)
    except ValueError as error:
        conn.rollback()
        abort(400, description=str(error))
    conn.commit()
    cursor.close()
    conn.close()
    flash(f"{new_number} is a copy of the invoice, saved as a draft. Change what you need, then post it.",
          "success")
    return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=new_id))


@bp.route("/invoices/<int:sales_invoice_id>/delete", methods=["POST"])
@require_organization
@require_permission("sales.create")
def delete_sales_invoice(sales_invoice_id):
    """Delete a DRAFT invoice. A posted one is refused with the reason."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        number = delete_draft_invoice(cursor, org_id, sales_invoice_id)
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "SalesInvoice", sales_invoice_id, "Deleted",
                   f"Draft invoice {number or ''} was deleted")
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "error")
        return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))
    conn.commit()
    cursor.close()
    conn.close()
    flash(f"{number or 'The draft invoice'} was deleted.", "success")
    return redirect(url_for("sales.sales_invoices_list"))


@bp.route("/invoices/<int:sales_invoice_id>/post", methods=["POST"])
@require_organization
@require_permission("sales.post")
def post_sales_invoice(sales_invoice_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("SELECT journal_header_id FROM sales_invoices WHERE sales_invoice_id = %s AND organization_id = %s", (sales_invoice_id, org_id))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        abort(404)
    journal_header_id = row[0]

    # Credit control. An invoice that would take the customer past the limit he
    # was given is NOT posted until someone says so on the invoice itself
    # ("save anyway"). A draft is always allowed - it changes no balance.
    override = str(request.form.get("override_credit_limit") or "").strip().lower() in ("1", "on", "true", "yes")
    cursor.execute("SELECT customer_id FROM sales_invoices WHERE sales_invoice_id = %s AND organization_id = %s",
                   (sales_invoice_id, org_id))
    customer_id = cursor.fetchone()[0]
    cursor.execute("SELECT COALESCE(SUM(total), 0) FROM sales_invoice_lines WHERE sales_invoice_id = %s",
                   (sales_invoice_id,))
    invoice_total = to_decimal(cursor.fetchone()[0] or 0)
    credit = credit_status(cursor, org_id, customer_id, extra=invoice_total)
    if credit["over"] and not override:
        cursor.close()
        conn.close()
        return redirect(url_for("sales.sales_invoice_detail",
                                sales_invoice_id=sales_invoice_id, over_limit=1))

    short = []
    try:
        # Perpetual inventory: the cost of the goods sold becomes an expense now,
        # in the invoice's own entry, against Stock on Hand. Written before the
        # entry is posted so an out-of-balance entry is still refused.
        from core import stock
        invoice_no = _invoice_label(cursor, sales_invoice_id)
        stock.write_cogs_entry(cursor, org_id, journal_header_id, sales_invoice_id, invoice_no,
                               _invoice_date(cursor, sales_invoice_id))
        post_journal_entry(cursor, journal_header_id)
        cursor.execute("UPDATE sales_invoices SET status = 'Posted' WHERE sales_invoice_id = %s", (sales_invoice_id,))
        # The goods leave stock at what they have cost us on average.
        touched = stock.goods_out_from_invoice(cursor, org_id, sales_invoice_id,
                                               reference=f"Invoice {invoice_no}",
                                               movement_date=_invoice_date(cursor, sales_invoice_id))
        audit.ensure_schema(cursor)
        audit.note(cursor, org_id, "SalesInvoice", sales_invoice_id, "Posted",
                   f"Invoice {invoice_no} posted"
                   + (" (the customer's credit limit was exceeded on purpose)" if override else ""))
        conn.commit()
        short = _short_stock(cursor, org_id, touched)
    except UnbalancedEntryError:
        conn.rollback()
    if short:
        flash("Posted, but the stock is now short: " + ", ".join(short)
              + ". Buy the goods in, or correct the invoice.", "warning")
    cursor.close()
    conn.close()
    return redirect(url_for("sales.sales_invoice_detail", sales_invoice_id=sales_invoice_id))


def _invoice_label(cursor, sales_invoice_id):
    cursor.execute("SELECT invoice_no FROM sales_invoices WHERE sales_invoice_id = %s", (sales_invoice_id,))
    row = cursor.fetchone()
    return row[0] if row and row[0] else ""


def _invoice_date(cursor, sales_invoice_id):
    cursor.execute("SELECT invoice_date FROM sales_invoices WHERE sales_invoice_id = %s",
                   (sales_invoice_id,))
    row = cursor.fetchone()
    return row[0] if row else None


def _short_stock(cursor, org_id, product_ids):
    """The products an invoice took below zero, named for the person posting it.

    Stock is allowed to go negative - a shop sells before the bill arrives -
    but not silently: the person posting is told which lines went short.
    """
    names = []
    for product_id in dict.fromkeys(product_ids or []):
        cursor.execute("SELECT name, COALESCE(on_hand, 0) FROM products WHERE product_id = %s "
                       "AND organization_id = %s", (product_id, org_id))
        row = cursor.fetchone()
        if row and to_decimal(row[1]) < 0:
            names.append(f"{row[0]} ({'{:,.2f}'.format(to_decimal(row[1]))})")
    return names

# ---------------------------------------------------------------------
# The print page of one sales invoice
#
# The same frame as the vendor bill print (templates/vendors/print/
# _print_base.html), so both kinds of document come out of the printer
# looking like the same paperwork.
# ---------------------------------------------------------------------

@bp.route("/invoices/<int:sales_invoice_id>/print")
@require_organization
@require_permission("sales.view")
def sales_invoice_print(sales_invoice_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT si.sales_invoice_id, si.invoice_no, c.name, c.address, c.city, c.ntn,
               si.invoice_date, si.due_date, si.delivery_date, si.status, si.payment_terms,
               si.lc_reference, si.journal_name
        FROM sales_invoices si
        JOIN customers c ON c.customer_id = si.customer_id
        WHERE si.sales_invoice_id = %s AND si.organization_id = %s
    """, (sales_invoice_id, org_id))
    invoice = cursor.fetchone()
    if not invoice:
        cursor.close()
        conn.close()
        abort(404)

    cursor.execute("""
        SELECT p.name, sil.label, coa.code, coa.name, sil.unit, sil.quantity, sil.rate,
               sil.discount_percent, sil.discount_amount, str.label, sil.tax_amount, sil.total
        FROM sales_invoice_lines sil
        LEFT JOIN products p ON p.product_id = sil.product_id
        LEFT JOIN chart_of_accounts coa ON coa.account_id = sil.account_id
        LEFT JOIN sales_tax_rates str ON str.sales_tax_rate_id = sil.sales_tax_rate_id
        WHERE sil.sales_invoice_id = %s
        ORDER BY sil.line_order, sil.sales_invoice_line_id
    """, (sales_invoice_id,))
    lines = cursor.fetchall()
    cursor.close()
    conn.close()

    total_gross = sum((to_decimal(line[5]) * to_decimal(line[6]) for line in lines), to_decimal(0))
    total_discount = sum((to_decimal(line[8]) for line in lines), to_decimal(0))
    total_tax = sum((to_decimal(line[10]) for line in lines), to_decimal(0))
    grand_total = sum((to_decimal(line[11]) for line in lines), to_decimal(0))

    return render_template(
        "sales/print/sales_invoice_print.html",
        invoice=invoice,
        lines=lines,
        total_gross=total_gross,
        total_discount=total_discount,
        total_tax=total_tax,
        grand_total=grand_total,
    )


# ---------------------------------------------------------------------
# Customer credit notes
#
# What vendors have had all along, on the sales side: the customer sends goods
# back, or is given an allowance, and owes that much less. The rules live in
# sales/credit_notes.py; these routes only open the screens and read the form.
# ---------------------------------------------------------------------

def _credit_note_form_context(org_id, draft=None):
    """Everything the credit-note form needs: who, what, and at what price."""
    from customers.routes import _get_customers, _get_accounts
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.product_id, p.name, COALESCE(p.unit, 'Units'), COALESCE(p.sales_price, 0),
               p.default_account_id
        FROM products p WHERE p.organization_id = %s AND p.is_active = TRUE ORDER BY p.name
    """, (org_id,))
    products = cursor.fetchall()
    cursor.execute("""
        SELECT sales_invoice_id, invoice_no, invoice_date
        FROM sales_invoices WHERE organization_id = %s AND status = 'Posted'
        ORDER BY invoice_date DESC, sales_invoice_id DESC LIMIT 200
    """, (org_id,))
    invoices = cursor.fetchall()
    cursor.execute("SELECT sales_tax_rate_id, label, rate_percent FROM sales_tax_rates "
                   "WHERE organization_id = %s AND is_active = TRUE ORDER BY rate_percent", (org_id,))
    tax_rates = cursor.fetchall()
    cursor.execute("SELECT DISTINCT unit FROM products WHERE organization_id = %s AND unit IS NOT NULL "
                   "ORDER BY unit", (org_id,))
    units = [row[0] for row in cursor.fetchall()] or ["Units"]
    cursor.close()
    conn.close()
    return {
        "customers": _get_customers(org_id),
        "accounts": _get_accounts(org_id),
        "products": products,
        "invoices": invoices,
        "tax_rates": tax_rates,
        "units": units,
        "reasons": credit_notes.REASONS,
        "draft_header": draft,
    }


@bp.route("/credit-notes")
@require_organization
@require_permission("sales.view")
def credit_notes_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT ccn.customer_credit_note_id, ccn.credit_note_no, c.name, ccn.note_date,
               ccn.status, ccn.total, ccn.reason, si.invoice_no
        FROM customer_credit_notes ccn
        JOIN customers c ON c.customer_id = ccn.customer_id
        LEFT JOIN sales_invoices si ON si.sales_invoice_id = ccn.sales_invoice_id
        WHERE ccn.organization_id = %s
        ORDER BY ccn.note_date DESC, ccn.customer_credit_note_id DESC
    """, (org_id,))
    notes = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("sales/credit_notes_list.html", notes=notes)


@bp.route("/credit-notes/new", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def new_credit_note():
    org_id = current_organization_id()
    if request.method == "POST":
        conn = get_conn()
        cursor = conn.cursor()
        try:
            customer_id = int(request.form.get("customer_id") or 0)
            cursor.execute("SELECT 1 FROM customers WHERE customer_id = %s AND organization_id = %s",
                           (customer_id, org_id))
            if not cursor.fetchone():
                raise credit_notes.CreditNoteError("Pick a customer from this company's list.")
            note_date = request.form.get("note_date") or date.today().isoformat()
            reason = (request.form.get("reason") or "Return").strip()
            if reason not in credit_notes.REASONS:
                reason = "Return"
            invoice_id = request.form.get("sales_invoice_id")
            invoice_id = int(invoice_id) if invoice_id and invoice_id.isdigit() else None
            if invoice_id:
                cursor.execute("SELECT 1 FROM sales_invoices WHERE sales_invoice_id = %s AND organization_id = %s",
                               (invoice_id, org_id))
                if not cursor.fetchone():
                    invoice_id = None
            restock = request.form.get("restock") in ("on", "1", "true")
            cursor.execute("""
                INSERT INTO customer_credit_notes
                    (organization_id, customer_id, note_date, reason, sales_invoice_id, restock,
                     journal_name, notes)
                VALUES (%s, %s, %s, %s, %s, %s, 'Customer Credit Notes', %s)
                RETURNING customer_credit_note_id
            """, (org_id, customer_id, note_date, reason, invoice_id, restock,
                  (request.form.get("notes") or "").strip() or None))
            note_id = cursor.fetchone()[0]
            credit_notes.save_lines(cursor, org_id, note_id, request.form)
            credit_notes.give_number(cursor, org_id, note_id)
            credit_notes.build_lines(cursor, org_id, note_id)
            from core import audit as _audit
            _audit.ensure_schema(cursor)
            _audit.note(cursor, org_id, "CustomerCreditNote", note_id, "Created",
                        f"Credit note for {reason.lower()}")
            conn.commit()
        except credit_notes.CreditNoteError as error:
            conn.rollback()
            conn.close()
            return render_template("sales/new_credit_note.html",
                                   **_credit_note_form_context(org_id), error=str(error))
        cursor.close()
        conn.close()
        return redirect(url_for("sales.credit_note_detail", credit_note_id=note_id))
    return render_template("sales/new_credit_note.html", **_credit_note_form_context(org_id))


@bp.route("/credit-notes/<int:credit_note_id>")
@require_organization
@require_permission("sales.view")
def credit_note_detail(credit_note_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT ccn.customer_credit_note_id, ccn.credit_note_no, c.name, ccn.note_date,
               ccn.status, ccn.subtotal, ccn.tax_total, ccn.total, ccn.reason, ccn.restock,
               ccn.journal_header_id, si.invoice_no, ccn.sales_invoice_id, ccn.notes,
               ccn.accounting_date, ccn.customer_id,
               c.ntn, c.strn, c.phone, c.email, c.address, c.city, c.province
        FROM customer_credit_notes ccn
        JOIN customers c ON c.customer_id = ccn.customer_id
        LEFT JOIN sales_invoices si ON si.sales_invoice_id = ccn.sales_invoice_id
        WHERE ccn.customer_credit_note_id = %s AND ccn.organization_id = %s
    """, (credit_note_id, org_id))
    note = cursor.fetchone()
    if not note:
        cursor.close()
        conn.close()
        abort(404)
    lines = credit_notes.read_lines(cursor, org_id, credit_note_id)
    journal_lines = []
    if note[10]:
        cursor.execute("""
            SELECT coa.code, coa.name, jl.partner_name, jl.label, jl.debit, jl.credit
            FROM journal_lines jl JOIN chart_of_accounts coa ON coa.account_id = jl.account_id
            WHERE jl.journal_header_id = %s ORDER BY jl.line_order, jl.journal_line_id
        """, (note[10],))
        journal_lines = cursor.fetchall()
    cursor.close()
    conn.close()
    from core import audit as _audit
    return render_template(
        "sales/credit_note_detail.html", note=note, lines=lines, journal_lines=journal_lines,
        customer_id=note[15],
        history=_audit.history(org_id, "CustomerCreditNote", credit_note_id))


@bp.route("/credit-notes/<int:credit_note_id>/post", methods=["POST"])
@require_organization
@require_permission("sales.post")
def post_credit_note(credit_note_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        number = credit_notes.post(cursor, org_id, credit_note_id)
        conn.commit()
        flash(f"Credit note {number} is posted: the books and the stock have both moved.", "success")
    except (credit_notes.CreditNoteError, UnbalancedEntryError) as error:
        conn.rollback()
        flash(str(error), "error")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("sales.credit_note_detail", credit_note_id=credit_note_id))


@bp.route("/credit-notes/<int:credit_note_id>/reset-to-draft", methods=["POST"])
@require_organization
@require_permission("sales.post")
def reset_credit_note(credit_note_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        number = credit_notes.reset(cursor, org_id, credit_note_id)
        conn.commit()
        flash(f"{number or 'The credit note'} is a draft again.", "success")
    except credit_notes.CreditNoteError as error:
        conn.rollback()
        flash(str(error), "error")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("sales.credit_note_detail", credit_note_id=credit_note_id))


@bp.route("/credit-notes/<int:credit_note_id>/delete", methods=["POST"])
@require_organization
@require_permission("sales.create")
def delete_credit_note(credit_note_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        number = credit_notes.delete(cursor, org_id, credit_note_id)
        conn.commit()
        flash(f"{number or 'The draft credit note'} was deleted.", "success")
        return redirect(url_for("sales.credit_notes_list"))
    except credit_notes.CreditNoteError as error:
        conn.rollback()
        flash(str(error), "error")
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for("sales.credit_note_detail", credit_note_id=credit_note_id))


@bp.route("/credit-notes/<int:credit_note_id>/print")
@require_organization
@require_permission("sales.view")
def print_credit_note(credit_note_id):
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT ccn.credit_note_no, c.name, ccn.note_date, ccn.status, ccn.subtotal,
               ccn.tax_total, ccn.total, ccn.reason, si.invoice_no, ccn.notes
        FROM customer_credit_notes ccn
        JOIN customers c ON c.customer_id = ccn.customer_id
        LEFT JOIN sales_invoices si ON si.sales_invoice_id = ccn.sales_invoice_id
        WHERE ccn.customer_credit_note_id = %s AND ccn.organization_id = %s
    """, (credit_note_id, org_id))
    note = cursor.fetchone()
    if not note:
        cursor.close()
        conn.close()
        abort(404)
    lines = credit_notes.read_lines(cursor, org_id, credit_note_id)
    cursor.execute(f"SELECT {ORG_COLUMNS} FROM organizations WHERE organization_id = %s", (org_id,))
    org = cursor.fetchone()
    cursor.close()
    conn.close()
    return render_template("sales/print/customer_credit_note_print.html",
                           note=note, lines=lines, org=org, credit_note_id=credit_note_id)


# ---------------------------------------------------------------------
# Bills of materials and assembly (Round 25, WP4)
#
# A product with a recipe can be built. The recipe says what one build makes
# and what it is made of; an assembly order is the document that consumes the
# parts and produces the goods. Both halves read the same stock ledger, so the
# "can we build it" figure on the recipe page is the shelf, not a promise.
# ---------------------------------------------------------------------

@bp.route("/boms")
@require_organization
@require_permission("sales.view")
def boms_list():
    """Every recipe, what it costs, and how many builds the shelf allows."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    rows = recipes.boms(cursor, org_id)
    cursor.execute("""
        SELECT COUNT(*) FROM products
        WHERE organization_id = %s AND is_active = TRUE AND product_id NOT IN
              (SELECT product_id FROM bom_headers WHERE organization_id = %s)
    """, (org_id, org_id))
    without_recipe = cursor.fetchone()[0]
    cursor.close()
    conn.close()
    return render_template("sales/boms_list.html", boms=rows, without_recipe=without_recipe)


@bp.route("/boms/new", methods=["GET", "POST"])
@require_organization
@require_permission("sales.create")
def new_bom():
    """Write a recipe: what it makes, how many at a time, and out of what."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()

    def draw(error=None, form=None):
        cursor.execute("""
            SELECT product_id, name, unit FROM products
            WHERE organization_id = %s AND is_active = TRUE ORDER BY name
        """, (org_id,))
        products = cursor.fetchall()
        cursor.close()
        conn.close()
        return render_template("sales/new_bom.html", products=products, error=error,
                               form=form or {})

    if request.method == "POST":
        rows = []
        for product_id, quantity in zip(request.form.getlist("component_product_id[]"),
                                        request.form.getlist("component_quantity[]")):
            rows.append((product_id, quantity))
        try:
            bom_id = recipes.save_bom(
                cursor, org_id,
                product_id=request.form.get("product_id") or None,
                output_quantity=request.form.get("output_quantity") or 0,
                components=rows,
                name=request.form.get("name", "").strip() or None,
                notes=request.form.get("notes", "").strip() or None,
            )
            conn.commit()
        except ValueError as error:
            conn.rollback()
            return draw(error=str(error), form=request.form)
        cursor.close()
        conn.close()
        flash("The recipe is saved. Its cost is worked out from what the parts have cost you.",
              "success")
        return redirect(url_for("sales.bom_detail", bom_id=bom_id))

    return draw()


@bp.route("/boms/<int:bom_id>")
@require_organization
@require_permission("sales.view")
def bom_detail(bom_id):
    """One recipe: its parts, their availability, its cost, and a build form."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        recipe = recipes.recipe_cost(cursor, org_id, bom_id)
        short = recipes.shortage(cursor, org_id, bom_id)
        can_build = recipes.buildable(cursor, org_id, bom_id)
    except ValueError:
        cursor.close()
        conn.close()
        abort(404)
    cursor.execute("""
        SELECT build.assembly_order_id, build.reference, build.quantity, build.order_date,
               build.status, build.total_cost
        FROM assembly_orders build
        WHERE build.organization_id = %s AND build.bom_id = %s
        ORDER BY build.assembly_order_id DESC
    """, (org_id, bom_id))
    orders = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("sales/bom_detail.html", recipe=recipe, short=short,
                           can_build=can_build, orders=orders,
                           today=date.today().isoformat())


@bp.route("/boms/<int:bom_id>/delete", methods=["POST"])
@require_organization
@require_permission("sales.create")
def delete_bom(bom_id):
    """Throw a recipe away. Builds already made from it stay as they are."""
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM bom_headers WHERE bom_id = %s AND organization_id = %s",
                   (bom_id, org_id))
    deleted = cursor.rowcount
    conn.commit()
    cursor.close()
    conn.close()
    if not deleted:
        abort(404)
    flash("The recipe is deleted. The builds made from it are untouched.", "success")
    return redirect(url_for("sales.boms_list"))


@bp.route("/assembly-orders")
@require_organization
@require_permission("sales.view")
def assembly_orders_list():
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT build.assembly_order_id, build.reference, product.name, product.unit,
               build.quantity, build.order_date, build.status, build.total_cost
        FROM assembly_orders build
        JOIN products product ON product.product_id = build.product_id
        WHERE build.organization_id = %s
        ORDER BY build.assembly_order_id DESC
    """, (org_id,))
    orders = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template("sales/assembly_orders_list.html", orders=orders)


@bp.route("/assembly-orders/new", methods=["POST"])
@require_organization
@require_permission("sales.create")
def new_assembly_order():
    """Plan a build of a recipe - a draft, which moves nothing yet."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        order_id = recipes.create_order(
            cursor, org_id,
            bom_id=int(request.form.get("bom_id") or 0),
            quantity=request.form.get("quantity") or 0,
            order_date=request.form.get("order_date") or date.today().isoformat(),
            notes=request.form.get("notes", "").strip() or None,
            user_id=current_user_id(),
        )
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(request.form.get("back") or url_for("sales.boms_list"))
    cursor.close()
    conn.close()
    flash("The build is saved as a draft. Nothing has left the shelf until you post it.", "success")
    return redirect(url_for("sales.assembly_order_detail", order_id=order_id))


@bp.route("/assembly-orders/<int:order_id>")
@require_organization
@require_permission("sales.view")
def assembly_order_detail(order_id):
    """One build: what it takes, what it makes, and the menu for the document."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT build.assembly_order_id, build.reference, build.quantity, build.order_date,
               build.status, build.total_cost, build.notes, build.posted_at,
               build.bom_id, product.name, product.unit, product.product_id
        FROM assembly_orders build
        JOIN products product ON product.product_id = build.product_id
        WHERE build.assembly_order_id = %s AND build.organization_id = %s
    """, (order_id, org_id))
    row = cursor.fetchone()
    if not row:
        cursor.close()
        conn.close()
        abort(404)
    keys = ("assembly_order_id", "reference", "quantity", "order_date", "status", "total_cost",
            "notes", "posted_at", "bom_id", "product_name", "unit", "product_id")
    order = dict(zip(keys, row))
    lines = recipes.order_lines(cursor, org_id, order_id)
    cursor.close()
    conn.close()
    menu = build_menu("assembly_order", order_id, status=order["status"],
                      user_id=current_user_id(), organization_id=org_id)
    return render_template("sales/assembly_order_detail.html", order=order, lines=lines,
                           menu=menu)


@bp.route("/assembly-orders/<int:order_id>/post", methods=["POST"])
@require_organization
@require_permission("sales.post")
def post_assembly_order(order_id):
    """Build it: parts out at cost, the finished good in at what they cost."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        built = recipes.post_order(cursor, org_id, order_id, user_id=current_user_id())
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("sales.assembly_order_detail", order_id=order_id))
    cursor.close()
    conn.close()
    flash(f"Built. The parts left the shelf and the finished goods came in at "
          f"{built['unit_cost']:,.2f} each - nothing was added to or taken from the stock "
          f"account's total.", "success")
    return redirect(url_for("sales.assembly_order_detail", order_id=order_id))


@bp.route("/assembly-orders/<int:order_id>/reset-to-draft", methods=["POST"])
@require_organization
@require_permission("sales.post")
def reset_assembly_order(order_id):
    """Take a build back out of stock, parts returned and goods gone."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        recipes.reset_to_draft(cursor, org_id, order_id)
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("sales.assembly_order_detail", order_id=order_id))
    cursor.close()
    conn.close()
    flash("The build is a draft again: the parts are back on the shelf and the finished goods "
          "are out of stock.", "success")
    return redirect(url_for("sales.assembly_order_detail", order_id=order_id))


@bp.route("/assembly-orders/<int:order_id>/delete", methods=["POST"])
@require_organization
@require_permission("sales.create")
def delete_assembly_order(order_id):
    """Throw a draft build away. A posted one must be reset first."""
    from sales import bom as recipes
    org_id = current_organization_id()
    conn = get_conn()
    cursor = conn.cursor()
    try:
        recipes.delete_order(cursor, org_id, order_id)
        conn.commit()
    except ValueError as error:
        conn.rollback()
        cursor.close()
        conn.close()
        flash(str(error), "warning")
        return redirect(url_for("sales.assembly_order_detail", order_id=order_id))
    cursor.close()
    conn.close()
    flash("The draft build is deleted. Nothing had moved, so nothing changed in stock.",
          "success")
    return redirect(url_for("sales.assembly_orders_list"))
