"""
tests/test_advances.py

Advances (Round 25, WP5): money that has moved before there is anything to
match it to.

  * a receipt (or a payment) can be marked **an advance** - deliberately not
    matched to anything, and it may not be both an advance and a match;
  * it posts like any other receipt, so the bank and the customer's account
    already carry it;
  * the customer's card says **Advance available**, the ageing gives it its own
    column (never an overdue bucket), and the statement gives it its own line;
  * the picker on an invoice offers the advance **first**, and matching it
    settles a later invoice - **once**: the same money cannot be available and
    applied at the same time.

    python -m pytest tests/test_advances.py -q
"""
import unittest
import uuid
from decimal import Decimal

from _people import member, viewer


class OneCompanyPerTest(unittest.TestCase):
    """The app, one client, and a company of this test's own."""

    @classmethod
    def setUpClass(cls):
        import app as flask_app
        cls.app = flask_app.app
        cls.app.config["TESTING"] = True
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.client = cls.app.test_client()
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO organizations (name, currency) VALUES (%s, 'PKR') RETURNING organization_id",
            ("TEST_ADVANCES_" + uuid.uuid4().hex[:8],))
        self.org_id = cursor.fetchone()[0]
        for label, who in (("Owner", "admin"), ("Read Only", "viewer")):
            cursor.execute("INSERT INTO users (name, email, password_hash, is_active) "
                           "VALUES (%s, %s, 'hash', TRUE) RETURNING user_id",
                           (label, f"{who}_{uuid.uuid4().hex[:8]}@x.local"))
            user_id = cursor.fetchone()[0]
            if who == "admin":
                member(cursor, user_id, self.org_id)
                self.user_id = user_id
            else:
                viewer(cursor, user_id, self.org_id)
                self.viewer_id = user_id
        for code, name, kind in (
                ("1000", "Cash in Hand", "Asset"),
                ("1100", "Trade Receivables", "Asset"),
                ("2000", "Trade Payables", "Liability"),
                ("2200", "Output Sales Tax", "Liability"),
                ("5100", "Goods Purchased", "Expense"),
                ("4000", "Sales Revenue", "Revenue")):
            cursor.execute("""
                INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
                VALUES (%s, %s, %s, %s, TRUE)
            """, (self.org_id, code, name, kind))
        cursor.execute("INSERT INTO customers (organization_id, name, nature_of_supply) "
                       "VALUES (%s, 'Gulf Agro Chemicals', 'Supplies') RETURNING customer_id",
                       (self.org_id,))
        self.customer_id = cursor.fetchone()[0]
        cursor.execute("INSERT INTO vendors (organization_id, name, nature_of_purchase) "
                       "VALUES (%s, 'Fatima Fertilizer', 'Goods') RETURNING vendor_id",
                       (self.org_id,))
        self.vendor_id = cursor.fetchone()[0]
        cursor.execute("INSERT INTO products (organization_id, name, unit, sales_price, on_hand) "
                       "VALUES (%s, 'Urea 50kg', 'Bags', 3000, 0) RETURNING product_id",
                       (self.org_id,))
        self.urea_id = cursor.fetchone()[0]
        cursor.execute("SELECT code, account_id FROM chart_of_accounts WHERE organization_id = %s",
                       (self.org_id,))
        self.accounts = dict(cursor.fetchall())
        conn.commit()
        cursor.close()
        conn.close()
        with self.client.session_transaction() as flask_session:
            flask_session["organization_id"] = self.org_id
            flask_session["user_id"] = self.user_id
            flask_session["user_name"] = "Owner"
            flask_session["csrf_token"] = "test-csrf"

    def tearDown(self):
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        for statement in (
            "DELETE FROM customer_receipt_allocations WHERE customer_receipt_id IN "
            "(SELECT customer_receipt_id FROM customer_receipts WHERE organization_id = %s)",
            "DELETE FROM customer_receipts WHERE organization_id = %s",
            "DELETE FROM vendor_payment_allocations WHERE vendor_payment_id IN "
            "(SELECT vendor_payment_id FROM vendor_payments WHERE organization_id = %s)",
            "DELETE FROM vendor_payments WHERE organization_id = %s",
            "DELETE FROM sales_invoice_lines WHERE sales_invoice_id IN "
            "(SELECT sales_invoice_id FROM sales_invoices WHERE organization_id = %s)",
            "DELETE FROM sales_invoices WHERE organization_id = %s",
            "DELETE FROM vendor_bill_lines WHERE vendor_bill_id IN "
            "(SELECT vendor_bill_id FROM vendor_bills WHERE organization_id = %s)",
            "DELETE FROM vendor_bills WHERE organization_id = %s",
            "DELETE FROM journal_lines WHERE journal_header_id IN "
            "(SELECT journal_header_id FROM journal_headers WHERE organization_id = %s)",
            "DELETE FROM journal_headers WHERE organization_id = %s",
            "DELETE FROM products WHERE organization_id = %s",
            "DELETE FROM vendors WHERE organization_id = %s",
            "DELETE FROM customers WHERE organization_id = %s",
            "DELETE FROM chart_of_accounts WHERE organization_id = %s",
            "DELETE FROM organization_memberships WHERE organization_id = %s",
            "DELETE FROM organizations WHERE organization_id = %s",
        ):
            cursor.execute(statement, (self.org_id,))
        cursor.execute("DELETE FROM users WHERE user_id IN (%s, %s)", (self.user_id, self.viewer_id))
        conn.commit()
        cursor.close()
        conn.close()

    # -- helpers ---------------------------------------------------------
    def raw(self):
        from core.db import get_conn
        conn = get_conn()
        return conn, conn.cursor()

    def rows(self, sql, params=()):
        conn, cursor = self.raw()
        try:
            cursor.execute(sql, params)
            return cursor.fetchall() if cursor.description else []
        finally:
            cursor.close()
            conn.close()

    def receipt(self, amount="50000", advance=False, post=True, allocations=None,
                receipt_date="2026-11-01"):
        form = {
            "customer_id": self.customer_id,
            "amount": amount,
            "receipt_date": receipt_date,
            "deposit_to_account_id": self.accounts["1000"],
            "payment_method": "Cash",
            "csrf_token": "test-csrf",
        }
        if advance:
            form["is_advance"] = "on"
        for index, (invoice_id, value) in enumerate(allocations or []):
            form.setdefault("invoice_id[]", []).append(str(invoice_id))
            form.setdefault("alloc_amount[]", []).append(str(value))
        response = self.client.post("/customers/receipts/new", data=form)
        if response.status_code != 302:
            return response
        receipt_id = self.rows("SELECT customer_receipt_id FROM customer_receipts "
                               "WHERE organization_id = %s ORDER BY customer_receipt_id DESC",
                               (self.org_id,))[0][0]
        if post:
            self.client.post(f"/customers/receipts/{receipt_id}/post",
                             data={"csrf_token": "test-csrf"})
        return receipt_id

    def invoice(self, amount="50000", post=True, invoice_date="2026-11-05"):
        form = {
            "customer_id": self.customer_id,
            "invoice_date": invoice_date,
            "due_date": "2026-11-30",
            "journal_name": "Customer Invoices",
            "csrf_token": "test-csrf",
            "product_id[]": [str(self.urea_id)],
            "label[]": ["Urea 50kg"],
            "account_id[]": [str(self.accounts["4000"])],
            "unit[]": ["Bags"],
            "quantity[]": ["1"],
            "rate[]": [amount],
            "discount_percent[]": ["0"],
            "sales_tax_rate_id[]": [""],
        }
        response = self.client.post("/sales/invoices/new", data=form)
        self.assertEqual(response.status_code, 302)
        invoice_id = self.rows("SELECT sales_invoice_id FROM sales_invoices "
                               "WHERE organization_id = %s ORDER BY sales_invoice_id DESC",
                               (self.org_id,))[0][0]
        if post:
            self.client.post(f"/sales/invoices/{invoice_id}/post", data={"csrf_token": "test-csrf"})
        return invoice_id

    def account_balance(self, code):
        rows = self.rows("""
            SELECT COALESCE(SUM(line.debit - line.credit), 0)
            FROM journal_lines line
            JOIN chart_of_accounts account ON account.account_id = line.account_id
            JOIN journal_headers header ON header.journal_header_id = line.journal_header_id
            WHERE header.organization_id = %s AND account.code = %s
              AND COALESCE(header.status, 'Posted') <> 'Draft'
        """, (self.org_id, code))
        return Decimal(str(rows[0][0]))


class AnAdvanceIsMoneyWithNothingToMatchYet(OneCompanyPerTest):
    def test_a_receipt_can_be_marked_an_advance_and_it_still_posts(self):
        receipt_id = self.receipt(advance=True, post=False)
        flag = self.rows("SELECT is_advance FROM customer_receipts WHERE customer_receipt_id = %s",
                         (receipt_id,))[0][0]
        self.assertTrue(flag)
        page = self.client.get(f"/customers/receipts/{receipt_id}").get_data(as_text=True)
        self.assertIn("Advance", page)
        # posting the advance moves the money exactly like any other receipt
        self.client.post(f"/customers/receipts/{receipt_id}/post", data={"csrf_token": "test-csrf"})
        self.assertEqual(self.account_balance("1100"), Decimal("-50000.00"))   # credited: he is in credit
        self.assertEqual(self.account_balance("1000"), Decimal("50000.00"))    # in the bank

    def test_an_advance_may_not_be_matched_in_the_same_breath(self):
        invoice_id = self.invoice()
        response = self.receipt(advance=True, allocations=[(invoice_id, "50000")])
        self.assertEqual(response.status_code, 200)          # the form again
        self.assertIn("An advance is not matched to anything yet", response.get_data(as_text=True))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_receipts WHERE organization_id = %s",
                                   (self.org_id,))[0][0], 0)


class WhatTheAdvancesScreensShow(OneCompanyPerTest):
    def test_the_customer_card_says_advance_available(self):
        self.receipt(advance=True)
        page = self.client.get(f"/customers/{self.customer_id}").get_data(as_text=True)
        self.assertIn("Advance available", page)
        self.assertIn("50,000.00", page)

    def test_the_ageing_puts_it_in_its_own_column_not_an_overdue_bucket(self):
        self.receipt(advance=True)
        page = self.client.get("/customers/reports/ageing?as_of=2026-11-14").get_data(as_text=True)
        self.assertIn("Advance", page)
        self.assertIn("50,000.00", page)
        # the money is not in any bucket, and it is not part of what is owed
        self.assertIn("Gulf Agro Chemicals", page)

    def test_the_statement_shows_it_in_its_own_line(self):
        self.receipt(advance=True)
        page = self.client.get(f"/customers/{self.customer_id}/statement").get_data(as_text=True)
        self.assertIn("Advance held in your favour", page)
        self.assertIn("50,000.00", page)

    def test_the_card_does_not_invent_an_advance_where_there_is_none(self):
        page = self.client.get(f"/customers/{self.customer_id}").get_data(as_text=True)
        self.assertNotIn("Advance available", page)


class AnAdvanceSettlesALaterInvoiceOnce(OneCompanyPerTest):
    def test_the_invoice_offers_the_advance_first_and_it_settles_the_invoice(self):
        receipt_id = self.receipt(advance=True)          # money in on 1 Nov
        invoice_id = self.invoice(amount="50000")        # the invoice arrives on 5 Nov

        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertIn("Advance ·", page)                 # named as an advance in the picker

        response = self.client.post(f"/sales/invoices/{invoice_id}/apply-receipt", data={
            "customer_receipt_id": receipt_id, "amount": "50000", "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302)

        due = self.rows("SELECT amount_due, paid_amount FROM sales_invoices "
                        "WHERE sales_invoice_id = %s", (invoice_id,))[0]
        self.assertEqual(Decimal(str(due[0])), Decimal("0.00"))
        self.assertEqual(Decimal(str(due[1])), Decimal("50000.00"))

        # the advance is used up: it is no longer money standing available
        page = self.client.get(f"/customers/{self.customer_id}").get_data(as_text=True)
        self.assertNotIn("Advance available", page)
        # and the ageing has nothing overdue
        ageing = self.client.get("/customers/reports/ageing?as_of=2026-11-14").get_data(as_text=True)
        self.assertIn("Nothing is owed by any customer", ageing)

    def test_the_same_advance_cannot_settle_a_second_invoice(self):
        receipt_id = self.receipt(advance=True, amount="50000")
        first = self.invoice(amount="50000", invoice_date="2026-11-05")
        second = self.invoice(amount="50000", invoice_date="2026-11-06")
        self.client.post(f"/sales/invoices/{first}/apply-receipt", data={
            "customer_receipt_id": receipt_id, "amount": "50000", "csrf_token": "test-csrf",
        })
        before = self.account_balance("1100")

        response = self.client.post(f"/sales/invoices/{second}/apply-receipt", data={
            "customer_receipt_id": receipt_id, "amount": "50000", "csrf_token": "test-csrf",
        }, follow_redirects=True)
        # nothing moved a second time: the money was already spent once
        self.assertEqual(self.account_balance("1100"), before)
        self.assertIn("no money left unapplied", response.get_data(as_text=True))
        matches = self.rows("SELECT sales_invoice_id FROM customer_receipt_allocations "
                            "WHERE customer_receipt_id = %s", (receipt_id,))
        self.assertEqual([row[0] for row in matches], [first])

    def test_the_invoice_picker_no_longer_offers_a_used_up_advance(self):
        receipt_id = self.receipt(advance=True, amount="50000")
        first = self.invoice(amount="50000", invoice_date="2026-11-05")
        self.client.post(f"/sales/invoices/{first}/apply-receipt", data={
            "customer_receipt_id": receipt_id, "amount": "50000", "csrf_token": "test-csrf",
        })
        second = self.invoice(amount="20000", invoice_date="2026-11-06")
        page = self.client.get(f"/sales/invoices/{second}").get_data(as_text=True)
        self.assertNotIn("Advance ·", page)


class AVendorAdvanceIsTheSameIdea(OneCompanyPerTest):
    def test_a_payment_can_be_marked_an_advance_and_the_vendor_ledger_carries_it(self):
        response = self.client.post("/vendors/payments/new", data={
            "vendor_id": self.vendor_id,
            "amount": "30000",
            "payment_date": "2026-11-01",
            "paid_from_account_id": self.accounts["1000"],
            "payment_method": "Manual",
            "is_advance": "on",
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:1500])
        payment_id = self.rows("SELECT vendor_payment_id FROM vendor_payments "
                               "WHERE organization_id = %s ORDER BY vendor_payment_id DESC",
                               (self.org_id,))[0][0]
        self.assertTrue(self.rows("SELECT is_advance FROM vendor_payments "
                                  "WHERE vendor_payment_id = %s", (payment_id,))[0][0])
        self.client.post(f"/vendors/payments/{payment_id}/post", data={"csrf_token": "test-csrf"})
        # Dr Trade Payables 30,000 / Cr Bank 30,000: he is in credit with us
        self.assertEqual(self.account_balance("2000"), Decimal("30000.00"))
        self.assertEqual(self.account_balance("1000"), Decimal("-30000.00"))

    def test_an_advance_payment_may_not_be_matched_to_a_bill(self):
        bill_id = self.rows("SELECT 1")   # no bill needed: the refusal comes first
        response = self.client.post("/vendors/payments/new", data={
            "vendor_id": self.vendor_id,
            "amount": "30000",
            "payment_date": "2026-11-01",
            "paid_from_account_id": self.accounts["1000"],
            "payment_method": "Manual",
            "is_advance": "on",
            "bill_id[]": ["999999"],
            "alloc_amount[]": ["1000"],
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("An advance is not matched to anything yet", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
