"""
The rules the Purchases screens follow, kept out of the pages so they can be
checked on their own.
"""

import json as _json

from core.money import money_round, to_decimal



# ---------------------------------------------------------------------------
# Duplicating a vendor bill (the gear menu on the bill's page)
#
# A duplicate is a new DRAFT with the same vendor, the same lines, the same
# landed costs and the same accounts, dated today. Two things are deliberately
# NOT copied:
#
#   * the vendor's own bill number - that number belongs to the paper the vendor
#     sent, and two bills in the books cannot carry the same one;
#   * its posting - the copy is a draft, so nothing reaches the ledger until it
#     is posted on purpose.
# ---------------------------------------------------------------------------
def duplicate_vendor_bill(cursor, organization_id, vendor_bill_id, today=None):
    """Copy a bill into a new draft. Returns the new vendor_bill_id."""
    from datetime import date as _date

    from accounting.services import create_journal_entry
    today = today or _date.today()
    cursor.execute("""
        SELECT vendor_id, due_date, bill_date, payment_terms, journal_name, lc_reference,
               purchase_journal, landed_cost_basis, journal_header_id, notes,
               payment_reference, recipient_bank, COALESCE(bill_kind, 'Standard'),
               COALESCE(tax_total, 0)
        FROM vendor_bills WHERE vendor_bill_id = %s AND organization_id = %s
    """, (vendor_bill_id, organization_id))
    source = cursor.fetchone()
    if not source:
        raise ValueError("That bill is not one of this company's.")
    (vendor_id, due_date, bill_date, payment_terms, journal_name, lc_reference,
     purchase_journal, landed_cost_basis, journal_header_id, notes,
     payment_reference, recipient_bank, bill_kind, tax_total) = source

    new_due = None
    if due_date and bill_date:
        new_due = today + (due_date - bill_date)

    cursor.execute("""
        INSERT INTO vendor_bills
            (organization_id, vendor_id, bill_date, due_date, bill_number, payment_terms,
             journal_name, lc_reference, purchase_journal, landed_cost_basis, notes,
             payment_reference, recipient_bank, status, bill_kind, tax_total, amount_due)
        VALUES (%s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, 'Draft', %s, %s, %s)
        RETURNING vendor_bill_id
    """, (organization_id, vendor_id, today, new_due, payment_terms, journal_name,
          lc_reference, purchase_journal, landed_cost_basis, notes,
          payment_reference, recipient_bank, bill_kind, tax_total, tax_total))
    new_id = cursor.fetchone()[0]

    cursor.execute("""
        INSERT INTO vendor_bill_lines
            (vendor_bill_id, account_id, total, label, quantity, rate, line_order,
             discount_pct, product_id, line_kind, unit, discount_amount,
             tax_rate_id, tax_amount, asset_life_years)
        SELECT %s, account_id, total, label, quantity, rate, line_order,
               discount_pct, product_id, line_kind, unit, discount_amount,
               tax_rate_id, tax_amount, asset_life_years
        FROM vendor_bill_lines WHERE vendor_bill_id = %s ORDER BY line_order
    """, (new_id, vendor_bill_id))

    if journal_header_id:
        cursor.execute("""
            SELECT account_id, partner_name, label, debit, credit
            FROM journal_lines WHERE journal_header_id = %s ORDER BY line_order, journal_line_id
        """, (journal_header_id,))
        lines = [{"account_id": row[0], "partner_name": row[1], "label": row[2],
                  "debit": row[3], "credit": row[4]} for row in cursor.fetchall()]
        if lines:
            new_header_id = create_journal_entry(
                cursor, organization_id=organization_id,
                reference=f"Vendor Bill (copy) - {today.isoformat()}",
                accounting_date=today, journal_name=journal_name or "Purchase Bills",
                lines=lines, source_type="VendorBill", source_id=new_id, auto_post=False)
            cursor.execute("UPDATE vendor_bills SET journal_header_id = %s WHERE vendor_bill_id = %s",
                           (new_header_id, new_id))
    return new_id


def reset_vendor_bill_to_draft(cursor, organization_id, vendor_bill_id):
    """Take a posted vendor bill back to a draft so it can be corrected.

    Refused while a payment is matched to it (the money is already in the books),
    and refused when it is already a draft. The entry the bill wrote goes back to
    Draft with it, and the bill keeps its number, its lines and its landed costs.
    """
    from accounting.services import set_linked_entry_to_draft

    cursor.execute("""
        SELECT bill_number, status, journal_header_id
        FROM vendor_bills WHERE vendor_bill_id = %s AND organization_id = %s
    """, (vendor_bill_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That bill is not one of this company's.")
    bill_number, status, header_id = row
    if (status or "").lower() == "draft":
        raise ValueError(f"Bill {bill_number or ''} is already a draft - open it and edit it.")
    cursor.execute("SELECT COUNT(*), COALESCE(SUM(allocated_amount), 0) "
                   "FROM vendor_payment_allocations WHERE vendor_bill_id = %s", (vendor_bill_id,))
    matched, amount = cursor.fetchone()
    if matched:
        raise ValueError(
            "Bill %s has %s paid against it. Remove that payment match first, then reset the bill."
            % (bill_number or "", "{:,.2f}".format(to_decimal(amount or 0))))
    cursor.execute("UPDATE vendor_bills SET status = 'Draft', paid_amount = 0 "
                   "WHERE vendor_bill_id = %s", (vendor_bill_id,))
    set_linked_entry_to_draft(cursor, organization_id, header_id)
    return bill_number


def replace_vendor_bill(cursor, organization_id, vendor_bill_id, header, lines,
                        trade_payables_id, input_tax_id=None):
    """Correct a DRAFT vendor bill: same bill, same number, new contents.

    `lines` is what the form posted, already worked out by the route (quantity x
    rate, less the discount, plus the tax) - the same shape a new bill is
    written from, so a corrected bill and a fresh one cannot disagree. The bill
    keeps its vendor number (the paper the supplier sent), its kind, its
    landed-cost basis and its place in the books; the lines, the tax total and
    the draft journal entry are written again.
    """
    from accounting.services import create_journal_entry, refill_journal_entry

    cursor.execute("""
        SELECT bill_number, status FROM vendor_bills
        WHERE vendor_bill_id = %s AND organization_id = %s
    """, (vendor_bill_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That bill is not one of this company's.")
    bill_number, status = row
    if (status or "").lower() != "draft":
        raise ValueError(f"Bill {bill_number or ''} is posted. Reset it to a draft before changing it.")
    cursor.execute("SELECT COUNT(*) FROM vendor_payment_allocations WHERE vendor_bill_id = %s",
                   (vendor_bill_id,))
    if cursor.fetchone()[0]:
        raise ValueError("A payment is matched to this bill, so it cannot be changed. Remove the match first.")

    cursor.execute("SELECT name FROM vendors WHERE vendor_id = %s AND organization_id = %s",
                   (header["vendor_id"], organization_id))
    vendor_row = cursor.fetchone()
    if not vendor_row:
        raise ValueError("That vendor is not one of this company's.")
    vendor_name = vendor_row[0]

    cursor.execute("""
        UPDATE vendor_bills
        SET vendor_id = %s, bill_date = %s, due_date = %s, payment_terms = %s,
            lc_reference = %s, journal_name = %s, landed_cost_basis = %s,
            accounting_date = %s, payment_reference = %s, recipient_bank = %s
        WHERE vendor_bill_id = %s
    """, (header["vendor_id"], header["bill_date"], header.get("due_date"),
          header.get("payment_terms"), header.get("lc_reference"), header.get("journal_name"),
          header.get("landed_cost_basis"), header.get("accounting_date") or header["bill_date"],
          header.get("payment_reference"), header.get("recipient_bank"), vendor_bill_id))

    cursor.execute("DELETE FROM vendor_bill_lines WHERE vendor_bill_id = %s", (vendor_bill_id,))
    for order, line in enumerate(lines):
        insert_bill_line(cursor, vendor_bill_id, line, order)

    # The correction keeps whatever retention was agreed when the bill was first
    # written (releasing it is a separate, deliberate act), so the corrected
    # figures are recomputed from the same percentage - never silently dropped.
    from core import retention as retention_rules
    cursor.execute("SELECT COALESCE(retention_percent, 0), retention_released_at "
                   "FROM vendor_bills WHERE vendor_bill_id = %s", (vendor_bill_id,))
    percent, released_at = cursor.fetchone()
    entry_lines, bill_total, tax_total = bill_posting_lines(
        lines, vendor_name=vendor_name, bill_number=bill_number,
        trade_payables_id=trade_payables_id, input_tax_id=input_tax_id,
        retention_account_id=(retention_rules.retention_payable_id(cursor, organization_id)
                              if to_decimal(percent or 0) > 0 else None),
        retention_percent=percent or 0)
    retention_amount = retention_rules.amount_for(bill_total, percent or 0)
    retention_held = retention_rules.held_now(released_at, retention_amount)

    cursor.execute("""UPDATE vendor_bills
                      SET amount_due = %s, tax_total = %s, retention_amount = %s,
                          retention_held = %s
                      WHERE vendor_bill_id = %s""",
                   (money_round(to_decimal(bill_total) - retention_held), tax_total,
                    retention_amount, retention_held, vendor_bill_id))

    # The bill's own entry is written again - the same entry, so anything
    # pointing at it still points at it.
    cursor.execute("SELECT journal_header_id FROM vendor_bills WHERE vendor_bill_id = %s", (vendor_bill_id,))
    old_header = cursor.fetchone()[0]
    reference = f"Vendor Bill {bill_number} - {vendor_name}"
    accounting_date = header.get("accounting_date") or header["bill_date"]
    journal_name = header.get("journal_name") or "Expenses"
    if old_header:
        refill_journal_entry(cursor, organization_id, old_header, reference,
                             accounting_date, journal_name, entry_lines)
    else:
        new_header = create_journal_entry(
            cursor, organization_id=organization_id, reference=reference,
            accounting_date=accounting_date, journal_name=journal_name,
            lines=entry_lines, source_type="VendorBill", source_id=vendor_bill_id, auto_post=False)
        cursor.execute("UPDATE vendor_bills SET journal_header_id = %s WHERE vendor_bill_id = %s",
                       (new_header, vendor_bill_id))
    return bill_number


# ---------------------------------------------------------------------------
# What a bill line and a bill posting look like, shared by the new-bill
# screen and the correction screen, so a corrected bill and a fresh one
# cannot disagree about the arithmetic.
# ---------------------------------------------------------------------------
def bill_posting_lines(lines, *, vendor_name, bill_number, trade_payables_id, input_tax_id,
                       retention_account_id=None, retention_percent=0):
    """The journal entry a bill writes: each line net, the tax, and the debt.

    The tax of several lines that share a rate is one journal line, because the
    tax return only cares about the rate - and a bill with 40 lines at 18% does
    not deserve 40 more lines in the ledger.

    **Retention** (Round 25, WP5): when part of the bill is being held back
    until the goods are accepted, the supplier is credited only with what we
    will pay them now; the held part sits in Retention Payable (2150) until it
    is released. The expense is still the whole bill - we owe the full price,
    we are simply keeping our hand on part of it.
    """
    entry, tax_by_rate = [], {}
    bill_total = to_decimal(0)
    for line in lines:
        bill_total += line["total"]
        entry.append({"account_id": line["account_id"], "label": line["label"],
                      "debit": line["net"], "credit": to_decimal(0)})
        if line["tax_amount"] > 0 and line["tax_rate_id"]:
            key = (line["tax_rate_id"], line["tax_label"], line["tax_percent"])
            tax_by_rate[key] = tax_by_rate.get(key, to_decimal(0)) + line["tax_amount"]

    tax_total = sum(tax_by_rate.values(), to_decimal(0))
    if tax_total > 0:
        if not input_tax_id:
            raise ValueError(
                "This company has no account 1250 Input Sales Tax Recoverable, so the sales tax "
                "on this bill has nowhere to go. Add that account in Chart of Accounts, or take "
                "the tax rates off the lines."
            )
        for (_rate_id, label, percent), amount in tax_by_rate.items():
            entry.append({"account_id": input_tax_id,
                          "label": f"Sales tax {percent:g}% - {label}",
                          "debit": amount, "credit": to_decimal(0)})

    from core import retention as retention_rules

    retention_amount = retention_rules.amount_for(bill_total, retention_percent)
    if retention_amount > 0 and not retention_account_id:
        raise ValueError("This bill keeps back part of what the supplier is owed, but the "
                         "company has no Retention Payable account (2150) to hold it in.")
    entry.append({"account_id": trade_payables_id, "partner_name": vendor_name,
                  "label": f"Vendor Bill - {vendor_name} ({bill_number})",
                  "debit": to_decimal(0), "credit": money_round(bill_total - retention_amount)})
    if retention_amount > 0:
        entry.append({"account_id": retention_account_id, "partner_name": vendor_name,
                      "label": f"Retention {to_decimal(retention_percent):g}% held - Bill {bill_number}",
                      "debit": to_decimal(0), "credit": retention_amount})
    return entry, bill_total, tax_total


def insert_bill_line(cursor, vendor_bill_id, line, order):
    cursor.execute("""
        INSERT INTO vendor_bill_lines
            (vendor_bill_id, label, account_id, quantity, rate, total, line_order,
             product_id, line_kind, unit, discount_pct, discount_amount,
             tax_rate_id, tax_amount, asset_life_years)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (vendor_bill_id, line["label"], line["account_id"], line["quantity"], line["rate"],
          line["total"], order, line["product_id"], line["line_kind"], line["unit"],
          line["discount_percent"], line["discount_amount"], line["tax_rate_id"],
          line["tax_amount"], line["asset_life_years"]))


# ---------------------------------------------------------------------------
# A vendor payment is a draft until it is posted (Round 25, WP2)
#
# The same life a customer receipt has, mirrored: saving writes the entry as a
# draft and keeps the bills the money is meant to settle, posting settles them,
# resetting takes them back. Both halves of the bill rule live here so the
# screen that saves a draft cannot disagree with the one that posts it.
# ---------------------------------------------------------------------------
def pack_plan(wanted):
    """The bills a draft payment is meant to settle, as the text the column stores."""
    return _json.dumps([[int(bill_id), str(money_round(amount or 0))]
                        for bill_id, amount in wanted or []])


def unpack_plan(text):
    """Read a draft's intended matches back as (bill_id, amount) pairs."""
    try:
        pairs = _json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    out = []
    for pair in pairs:
        try:
            out.append((int(pair[0]), to_decimal(pair[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def payment_is_draft(status):
    return (status or "").strip().lower() == "draft"


def check_bill_allocations(cursor, organization_id, vendor_id, payment_amount, wanted):
    """Every rule a list of matches must meet, checked before anything is written.

    `wanted` is [(bill_id, amount)]. Returns the cleaned list:

      - the bill must be this company's and this vendor's, and not a draft;
      - the amount must be more than zero and not more than the bill still owes;
      - the matches together must not be more than the payment is for
        (withholding tax still settles the bill - it goes to the tax office
        instead of to the vendor, not nowhere).
    """
    payment_amount = money_round(payment_amount or 0)
    cleaned = []
    for bill_id, raw_amount in wanted or []:
        if not bill_id:
            continue
        try:
            amount = money_round(raw_amount or 0)
        except (TypeError, ValueError):
            raise ValueError("One of the amounts applied to a bill is not a number.")
        if amount <= 0:
            continue
        cleaned.append((int(bill_id), amount))

    if not cleaned:
        return []

    total = money_round(sum((amount for _, amount in cleaned), to_decimal(0)))
    if total > payment_amount:
        raise ValueError(
            f"A payment of {money_round(payment_amount)} cannot settle {money_round(total)} "
            "of bills - raise the amount first.")

    running = {}
    for bill_id, amount in cleaned:
        running[bill_id] = money_round(running.get(bill_id, to_decimal(0)) + amount)
        cursor.execute("""
            SELECT bill_number, vendor_id, status, amount_due, COALESCE(paid_amount, 0)
            FROM vendor_bills WHERE vendor_bill_id = %s AND organization_id = %s
        """, (bill_id, organization_id))
        bill = cursor.fetchone()
        if not bill:
            raise ValueError("That bill is not one of this company's.")
        bill_number, owner_id, status, amount_due, paid = bill
        if vendor_id and int(owner_id) != int(vendor_id):
            raise ValueError(f"Bill {bill_number or bill_id} belongs to another vendor.")
        if (status or "").strip().lower() == "draft":
            raise ValueError(f"Bill {bill_number or bill_id} is still a draft, so it cannot be paid yet.")
        owing = money_round(to_decimal(amount_due or 0) - to_decimal(paid or 0))
        if owing <= 0:
            raise ValueError(f"Bill {bill_number or bill_id} is already settled.")
        if running[bill_id] > owing:
            raise ValueError(
                f"Bill {bill_number or bill_id} still owes {money_round(owing)}; "
                f"a payment of {money_round(running[bill_id])} cannot be matched to it.")
    return cleaned


def apply_payment_to_bills(cursor, organization_id, vendor_payment_id, vendor_id,
                           payment_amount, wanted):
    """Settle the bills a payment settles: the rows and the bills' own figures."""
    # Only what is left of the payment can settle anything: money already
    # matched is spent, and must never be counted twice.
    cursor.execute("SELECT COALESCE(SUM(allocated_amount), 0) FROM vendor_payment_allocations "
                   "WHERE vendor_payment_id = %s", (vendor_payment_id,))
    already_matched = to_decimal(cursor.fetchone()[0] or 0)
    available = money_round(to_decimal(payment_amount or 0) - already_matched)
    if available <= 0:
        raise ValueError("This payment has no money left unapplied, so there is nothing to match.")

    cleaned = check_bill_allocations(cursor, organization_id, vendor_id, available, wanted)
    if not cleaned:
        return []
    applied = []
    for bill_id, amount in cleaned:
        cursor.execute("""
            INSERT INTO vendor_payment_allocations (vendor_payment_id, vendor_bill_id, allocated_amount)
            VALUES (%s, %s, %s)
        """, (vendor_payment_id, bill_id, amount))
        cursor.execute("""
            UPDATE vendor_bills SET paid_amount = COALESCE(paid_amount, 0) + %s,
            status = CASE WHEN COALESCE(paid_amount, 0) + %s >= amount_due THEN 'Paid' ELSE status END
            WHERE vendor_bill_id = %s
        """, (amount, amount, bill_id))
        applied.append({"bill_id": bill_id, "amount": amount})
    return applied


def release_bills_of_payment(cursor, vendor_payment_id):
    """Take a payment's matches off the bills again, and put the bills back."""
    cursor.execute("SELECT vendor_bill_id, allocated_amount FROM vendor_payment_allocations "
                   "WHERE vendor_payment_id = %s", (vendor_payment_id,))
    rows = cursor.fetchall()
    for bill_id, amount in rows:
        cursor.execute("""
            UPDATE vendor_bills SET paid_amount = GREATEST(COALESCE(paid_amount, 0) - %s, 0),
            status = CASE WHEN GREATEST(COALESCE(paid_amount, 0) - %s, 0) >= amount_due THEN 'Paid'
                          ELSE 'Posted' END
            WHERE vendor_bill_id = %s
        """, (amount, amount, bill_id))
    cursor.execute("DELETE FROM vendor_payment_allocations WHERE vendor_payment_id = %s",
                   (vendor_payment_id,))
    return rows


def post_payment(cursor, organization_id, vendor_payment_id, user_id=None):
    """Post a draft payment: its entry and the bills it settles move together."""
    from accounting.services import post_journal_entry

    cursor.execute("""
        SELECT amount, vendor_id, status, journal_header_id, voucher_number, draft_allocations
        FROM vendor_payments
        WHERE vendor_payment_id = %s AND organization_id = %s
        FOR UPDATE
    """, (vendor_payment_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That payment is not one of this company's.")
    amount, vendor_id, status, journal_header_id, voucher_number, planned = row
    if not payment_is_draft(status):
        raise ValueError(f"{voucher_number or 'That payment'} is already posted.")

    if journal_header_id:
        post_journal_entry(cursor, journal_header_id)
    applied = apply_payment_to_bills(cursor, organization_id, vendor_payment_id, vendor_id,
                                     amount, unpack_plan(planned))
    cursor.execute("""
        UPDATE vendor_payments
        SET status = 'Posted', posted_at = CURRENT_TIMESTAMP, posted_by = %s
        WHERE vendor_payment_id = %s
    """, (user_id, vendor_payment_id))
    return voucher_number, applied


def reset_payment_to_draft(cursor, organization_id, vendor_payment_id):
    """Take a posted payment back to a draft, and the bills with it."""
    from accounting.services import set_linked_entry_to_draft

    cursor.execute("""
        SELECT status, journal_header_id, voucher_number
        FROM vendor_payments
        WHERE vendor_payment_id = %s AND organization_id = %s
        FOR UPDATE
    """, (vendor_payment_id, organization_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("That payment is not one of this company's.")
    status, journal_header_id, voucher_number = row
    if payment_is_draft(status):
        raise ValueError(f"{voucher_number or 'That payment'} is already a draft.")

    free = release_bills_of_payment(cursor, vendor_payment_id)
    if journal_header_id:
        set_linked_entry_to_draft(cursor, organization_id, journal_header_id)
    cursor.execute("""
        UPDATE vendor_payments
        SET status = 'Draft', posted_at = NULL, posted_by = NULL
        WHERE vendor_payment_id = %s
    """, (vendor_payment_id,))
    return voucher_number, free


def planned_bills(cursor, organization_id, vendor_payment_id):
    """What a draft payment is meant to settle, shaped like the real matches."""
    cursor.execute("""
        SELECT draft_allocations FROM vendor_payments
        WHERE vendor_payment_id = %s AND organization_id = %s
    """, (vendor_payment_id, organization_id))
    row = cursor.fetchone()
    if not row:
        return []
    out = []
    for bill_id, amount in unpack_plan(row[0]):
        cursor.execute("""
            SELECT bill_number, bill_date FROM vendor_bills
            WHERE vendor_bill_id = %s AND organization_id = %s
        """, (bill_id, organization_id))
        bill = cursor.fetchone()
        if not bill:
            continue
        out.append({"bill_id": bill_id, "bill_number": bill[0], "bill_date": bill[1],
                    "amount": money_round(amount), "planned": True})
    return out
