"""
core/retention.py

Retention - money that has been earned but is deliberately not paid yet.

WHY IT IS NOT A DISCOUNT
    A customer holding 10% of a 120,000 invoice has bought 120,000 of goods. The
    revenue is 120,000 and the sales tax is on 120,000; only the *cash* is split.
    So the entry at posting is:

        Dr  Trade Receivables        108,000     (collectable now)
        Dr  Retention Receivable      12,000     (held until they accept)
            Cr  Sales Revenue                    120,000
            Cr  Output Sales Tax                 (on 120,000)

    and the bill we owe a supplier is the mirror: Trade Creditors gets the net,
    Retention Payable (2150) holds the part we are keeping back until the goods
    or the work are accepted.

WHAT "RELEASE" IS
    A second, separate event with a date and a person on it - not a checkbox on
    the invoice. Releasing moves the money out of retention and into the ordinary
    receivable/payable, which is when it becomes collectable (or payable) and
    when it can be chased. That is why it writes its own journal entry: an
    auditor must be able to see who let go of the hold-back, and when.

WHAT DOES NOT HAPPEN
    Nothing here changes the sales value, the tax, or the invoice's own total.
    The total stays 120,000 on the document and in the ledger forever; only the
    split between "due now" and "held" moves.
"""
from decimal import Decimal, InvalidOperation

from core.money import money_round, to_decimal

RETENTION_RECEIVABLE_CODE = "1170"
RETENTION_RECEIVABLE_NAME = "Retention Receivable"
RETENTION_PAYABLE_CODE = "2150"
RETENTION_PAYABLE_NAME = "Retention Payable"

TRADE_RECEIVABLES_CODE = "1100"
TRADE_PAYABLES_CODES = ("2000", "2100")


class RetentionError(ValueError):
    """A retention rule the person at the screen has to fix, in their words."""


def read_percent(value):
    """A retention percentage typed on a form, refused politely when impossible."""
    text = (value or "").strip().replace("%", "").replace(",", "")
    if not text:
        return to_decimal(0)
    try:
        percent = Decimal(text)
    except (InvalidOperation, ValueError):
        raise RetentionError("Retention must be a percentage, for example 10 or 7.5.")
    if percent < 0:
        raise RetentionError("Retention cannot be less than zero.")
    if percent > 100:
        raise RetentionError("Retention cannot be more than 100% of the document.")
    return percent


def amount_for(gross, percent):
    """The money held back on a document: the gross at that percentage."""
    gross = to_decimal(gross or 0)
    percent = to_decimal(percent or 0)
    if gross <= 0 or percent <= 0:
        return to_decimal(0)
    return money_round(gross * percent / Decimal("100"))


def held_now(row_released, amount):
    """What is still being held: the amount, or nothing once it is released."""
    return to_decimal(0) if row_released else money_round(to_decimal(amount or 0))


# ---------------------------------------------------------------------------
# The two accounts a company needs before any of this can post
# ---------------------------------------------------------------------------
def ensure_account(cursor, organization_id, code, name, account_type):
    """The retention account, created on first use if the chart has none.

    Created rather than refused: a company that has never posted a retention has
    no reason to have opened the account, and stopping a bill to ask for one
    would be a worse answer than opening it.
    """
    cursor.execute("SELECT account_id FROM chart_of_accounts "
                   "WHERE organization_id = %s AND code = %s", (organization_id, code))
    found = cursor.fetchone()
    if found:
        return found[0]
    cursor.execute("""
        INSERT INTO chart_of_accounts (organization_id, code, name, account_type,
                                       allow_reconciliation, is_active)
        VALUES (%s, %s, %s, %s, FALSE, TRUE) RETURNING account_id
    """, (organization_id, code, name, account_type))
    return cursor.fetchone()[0]


def retention_receivable_id(cursor, organization_id):
    return ensure_account(cursor, organization_id, RETENTION_RECEIVABLE_CODE,
                          RETENTION_RECEIVABLE_NAME, "Asset")


def retention_payable_id(cursor, organization_id):
    return ensure_account(cursor, organization_id, RETENTION_PAYABLE_CODE,
                          RETENTION_PAYABLE_NAME, "Liability")


def trade_receivables_id(cursor, organization_id):
    cursor.execute("SELECT account_id FROM chart_of_accounts "
                   "WHERE organization_id = %s AND code = %s",
                   (organization_id, TRADE_RECEIVABLES_CODE))
    row = cursor.fetchone()
    if not row:
        raise RetentionError("This company has no 1100 Trade Receivables account, so the "
                             "release cannot be written.")
    return row[0]


def trade_payables_id(cursor, organization_id):
    for code in TRADE_PAYABLES_CODES:
        cursor.execute("SELECT account_id FROM chart_of_accounts "
                       "WHERE organization_id = %s AND code = %s", (organization_id, code))
        row = cursor.fetchone()
        if row:
            return row[0]
    raise RetentionError("This company has no Trade Creditors account (2000 or 2100), so the "
                         "release cannot be written.")


def percent_text(percent):
    """A percentage as a person writes it: 10, not 10.000 (the column has 3 dp)."""
    # normalize() drops the trailing zeros the column pads with (10.000 -> 10);
    # printing with f keeps it off scientific notation (1E+1 -> 10).
    return f"{to_decimal(percent or 0).normalize():f}"


def released_by_name(cursor, user_id):
    """Who let go of a hold-back, in words - the trail is useless as a number."""
    if not user_id:
        return None
    cursor.execute("SELECT name FROM users WHERE user_id = %s", (user_id,))
    row = cursor.fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# The customer's side: they are holding our money
# ---------------------------------------------------------------------------
def release_customer_retention(cursor, organization_id, sales_invoice_id, user_id=None):
    """Let go of the hold-back on one invoice, into the ordinary receivable.

    Two lines and one stamp: Trade Receivables up by the held amount, Retention
    Receivable down by it. The invoice's own total never changes - what changes
    is how much of it can be collected.
    """
    from accounting.services import create_journal_entry

    cursor.execute("""
        SELECT invoice_no, customer_id, status, COALESCE(retention_amount, 0),
               COALESCE(retention_held, 0), retention_released_at
        FROM sales_invoices
        WHERE sales_invoice_id = %s AND organization_id = %s FOR UPDATE
    """, (sales_invoice_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise RetentionError("That invoice is not one of this company's.")
    invoice_no, customer_id, status, amount, held, released_at = row
    if (status or "").lower() != "posted":
        raise RetentionError("Only a posted invoice has retention to release.")
    if released_at:
        raise RetentionError("This invoice's retention has already been released.")
    held = to_decimal(held or amount or 0)
    if held <= 0:
        raise RetentionError("There is no retention held on this invoice.")

    cursor.execute("SELECT name FROM customers WHERE customer_id = %s", (customer_id,))
    customer_name = cursor.fetchone()[0]
    cursor.execute("SELECT invoice_date FROM sales_invoices WHERE sales_invoice_id = %s",
                   (sales_invoice_id,))
    invoice_date = cursor.fetchone()[0]

    receivable = trade_receivables_id(cursor, organization_id)
    retention = retention_receivable_id(cursor, organization_id)
    header_id = create_journal_entry(
        cursor, organization_id=organization_id,
        reference=f"Retention released - Invoice {invoice_no}",
        accounting_date=invoice_date, journal_name="Customer Invoices",
        lines=[{"account_id": receivable, "partner_name": customer_name,
                "label": f"Retention released - Invoice {invoice_no}",
                "debit": held, "credit": to_decimal(0)},
               {"account_id": retention, "partner_name": customer_name,
                "label": f"Retention released - Invoice {invoice_no}",
                "debit": to_decimal(0), "credit": held}],
        source_type="RetentionRelease", source_id=sales_invoice_id, auto_post=True)

    cursor.execute("""
        UPDATE sales_invoices
        SET retention_held = 0, retention_released_at = CURRENT_TIMESTAMP,
            retention_released_by = %s, retention_release_header_id = %s
        WHERE sales_invoice_id = %s
    """, (user_id, header_id, sales_invoice_id))
    return {"amount": held, "header_id": header_id, "customer_name": customer_name}


# ---------------------------------------------------------------------------
# The supplier's side: we are holding their money
# ---------------------------------------------------------------------------
def release_supplier_retention(cursor, organization_id, vendor_bill_id, user_id=None):
    """Pay over the hold-back we kept from a supplier's bill.

    Retention Payable down, Trade Creditors up: from now on it is an ordinary
    debt of ours, and it can be paid by a payment like anything else.
    """
    from accounting.services import create_journal_entry

    cursor.execute("""
        SELECT bill_number, vendor_id, status, COALESCE(retention_amount, 0),
               COALESCE(retention_held, 0), retention_released_at, bill_date,
               COALESCE(amount_due, 0)
        FROM vendor_bills
        WHERE vendor_bill_id = %s AND organization_id = %s FOR UPDATE
    """, (vendor_bill_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise RetentionError("That bill is not one of this company's.")
    bill_number, vendor_id, status, amount, held, released_at, bill_date, due = row
    if (status or "").lower() not in ("posted", "paid"):
        raise RetentionError("Only a posted bill has retention to release.")
    if released_at:
        raise RetentionError("This bill's retention has already been released.")
    held = to_decimal(held or amount or 0)
    if held <= 0:
        raise RetentionError("There is no retention held on this bill.")

    cursor.execute("SELECT name FROM vendors WHERE vendor_id = %s", (vendor_id,))
    vendor_name = cursor.fetchone()[0]

    payable = trade_payables_id(cursor, organization_id)
    retention = retention_payable_id(cursor, organization_id)
    header_id = create_journal_entry(
        cursor, organization_id=organization_id,
        reference=f"Retention released - Bill {bill_number}",
        accounting_date=bill_date, journal_name="Vendor Bills",
        lines=[{"account_id": retention, "partner_name": vendor_name,
                "label": f"Retention released - Bill {bill_number}",
                "debit": held, "credit": to_decimal(0)},
               {"account_id": payable, "partner_name": vendor_name,
                "label": f"Retention released - Bill {bill_number}",
                "debit": to_decimal(0), "credit": held}],
        source_type="RetentionRelease", source_id=vendor_bill_id, auto_post=True)

    cursor.execute("""
        UPDATE vendor_bills
        SET retention_held = 0, retention_released_at = CURRENT_TIMESTAMP,
            retention_released_by = %s, retention_release_header_id = %s,
            amount_due = COALESCE(amount_due, 0) + %s
        WHERE vendor_bill_id = %s
    """, (user_id, header_id, held, vendor_bill_id))
    return {"amount": held, "header_id": header_id, "vendor_name": vendor_name}
