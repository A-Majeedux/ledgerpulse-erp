"""
core/advances.py

Advances - money that has moved before there is anything to match it to.

A customer pays 50,000 on account before the goods are invoiced, or we pay a
supplier a deposit before the bill arrives. That money is real, it is in the
bank, and it belongs to that party's account - but there is nothing to knock it
off yet, so it must not sit in the ageing as if it were overdue debt.

THE RULE
    A receipt (money in) or a payment (money out) can be marked **an advance**:
    deliberately not matched to anything. What is still available is always
    `amount - what the matches have taken`, so the moment the money is matched
    to a later invoice or bill it stops being an advance - it cannot be counted
    twice, because the same figure is never both "available" and "applied".

WHY IT IS NOT A SEPARATE KIND OF MONEY
    An advance posts exactly like any other receipt or payment (Dr Bank /
    Cr Receivables). The flag only says what the person *meant* by it, which
    decides where the screen offers it: first, in the picker that matches money
    to a document.
"""


def _as_advance(rows):
    """Rows of (id, number, date, amount, applied, is_advance) as dicts."""
    advances = []
    for row in rows:
        receipt_id, number, when, amount, applied, flagged = row
        available = (amount or 0) - (applied or 0)
        if available <= 0:
            continue
        advances.append({
            "id": receipt_id,
            "number": number,
            "date": when,
            "amount": amount,
            "applied": applied or 0,
            "available": available,
            "is_advance": bool(flagged),
        })
    # The money somebody marked as an advance is offered first: that is what it
    # was set aside for.
    advances.sort(key=lambda row: (not row["is_advance"], row["date"] or 0, row["id"]))
    return advances


def customer_advances(cursor, organization_id, customer_id=None):
    """Receipts of this company (or one customer) that still have money left.

    A draft receipt is not money yet, so it is not offered.
    """
    sql = """
        SELECT receipt.customer_receipt_id, receipt.voucher_no, receipt.receipt_date,
               COALESCE(receipt.amount, 0),
               COALESCE((SELECT SUM(a.allocated_amount) FROM customer_receipt_allocations a
                         WHERE a.customer_receipt_id = receipt.customer_receipt_id), 0),
               COALESCE(receipt.is_advance, FALSE)
        FROM customer_receipts receipt
        WHERE receipt.organization_id = %s
          AND COALESCE(receipt.status, 'Posted') <> 'Draft'
    """
    params = [organization_id]
    if customer_id is not None:
        sql += " AND receipt.customer_id = %s"
        params.append(customer_id)
    cursor.execute(sql, tuple(params))
    return _as_advance(cursor.fetchall())


def vendor_advances(cursor, organization_id, vendor_id=None):
    """Payments of this company (or one vendor) that still have money left."""
    sql = """
        SELECT payment.vendor_payment_id, payment.voucher_number, payment.payment_date,
               COALESCE(payment.amount, 0),
               COALESCE((SELECT SUM(a.allocated_amount) FROM vendor_payment_allocations a
                         WHERE a.vendor_payment_id = payment.vendor_payment_id), 0),
               COALESCE(payment.is_advance, FALSE)
        FROM vendor_payments payment
        WHERE payment.organization_id = %s
          AND COALESCE(payment.status, 'Posted') <> 'Draft'
    """
    params = [organization_id]
    if vendor_id is not None:
        sql += " AND payment.vendor_id = %s"
        params.append(vendor_id)
    cursor.execute(sql, tuple(params))
    return _as_advance(cursor.fetchall())


def advance_available(cursor, organization_id, customer_id=None, vendor_id=None):
    """The total money waiting to be matched, and how much of it was flagged."""
    rows = (vendor_advances(cursor, organization_id, vendor_id) if vendor_id is not None
            else customer_advances(cursor, organization_id, customer_id))
    total = sum((row["available"] for row in rows), 0)
    flagged = sum((row["available"] for row in rows if row["is_advance"]), 0)
    return {"rows": rows, "total": total, "flagged": flagged}


def by_vendor(cursor, organization_id):
    """{vendor_id: available} for the payables ageing - one sum per party."""
    cursor.execute("""
        SELECT payment.vendor_id,
               COALESCE(SUM(COALESCE(payment.amount, 0) - COALESCE(matched.applied, 0)), 0)
        FROM vendor_payments payment
        LEFT JOIN (
            SELECT vendor_payment_id, SUM(allocated_amount) AS applied
            FROM vendor_payment_allocations GROUP BY vendor_payment_id
        ) matched ON matched.vendor_payment_id = payment.vendor_payment_id
        WHERE payment.organization_id = %s
          AND COALESCE(payment.status, 'Posted') <> 'Draft'
        GROUP BY payment.vendor_id
        HAVING COALESCE(SUM(COALESCE(payment.amount, 0) - COALESCE(matched.applied, 0)), 0) > 0
    """, (organization_id,))
    return {row[0]: row[1] for row in cursor.fetchall()}


def by_customer(cursor, organization_id):
    """{customer_id: available} for the ageing report - one sum per party."""
    cursor.execute("""
        SELECT receipt.customer_id,
               COALESCE(SUM(COALESCE(receipt.amount, 0) - COALESCE(matched.applied, 0)), 0)
        FROM customer_receipts receipt
        LEFT JOIN (
            SELECT customer_receipt_id, SUM(allocated_amount) AS applied
            FROM customer_receipt_allocations GROUP BY customer_receipt_id
        ) matched ON matched.customer_receipt_id = receipt.customer_receipt_id
        WHERE receipt.organization_id = %s
          AND COALESCE(receipt.status, 'Posted') <> 'Draft'
        GROUP BY receipt.customer_id
        HAVING COALESCE(SUM(COALESCE(receipt.amount, 0) - COALESCE(matched.applied, 0)), 0) > 0
    """, (organization_id,))
    return {row[0]: row[1] for row in cursor.fetchall()}
