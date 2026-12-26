"""
tests/test_retention.py

Retention - money that has been earned but is deliberately not paid yet
(Round 25, WP5).

The rule these tests hold the program to:

  * a 10% retention on a 120,000 invoice still sells 120,000 and still charges
    tax on 120,000 - what changes is that 12,000 of the money is not collectable:
    Trade Receivables gets 108,000 and Retention Receivable (1170) gets 12,000;
  * the invoice's own total never moves, and the customer's balance / the ageing
    follow only what is actually due (108,000, not 120,000);
  * **releasing** is a separate, dated act by a person: it moves the 12,000 back
    into the ordinary receivable, writes its own entry, and from then on the
    whole 120,000 ages like any other debt;
  * the supplier's side is the mirror, through Retention Payable (2150);
  * a reader may see all of it and may not release anything (403).

    python -m pytest tests/test_retention.py -q
"""
import unittest
import uuid
from decimal import Decimal

from _people import member, viewer

from core.retention import RetentionError, amount_for, read_percent


class RetentionArithmeticTests(unittest.TestCase):
    """The two sums, with no database and no web page."""

    def test_ten_per_cent_of_120000_is_12000(self):
        self.assertEqual(amount_for("120000", "10"), Decimal("12000.00"))
        self.assertEqual(amount_for("120000", "10"), Decimal("12000.00"))

    def test_a_fractional_percentage_is_rounded_to_the_paisa(self):
        self.assertEqual(amount_for("1000", "7.5"), Decimal("75.00"))
        self.assertEqual(amount_for("999.99", "3.333"), Decimal("33.33"))

    def test_nothing_is_held_when_there_is_no_percentage(self):
        for percent in ("", None, "0", 0):
            self.assertEqual(amount_for("120000", percent), Decimal("0.00"))

    def test_a_percentage_is_read_the_way_people_type_it(self):
        self.assertEqual(read_percent("10"), Decimal("10"))
        self.assertEqual(read_percent(" 7.5% "), Decimal("7.5"))
        self.assertEqual(read_percent(""), Decimal("0"))
        self.assertEqual(read_percent(None), Decimal("0"))

    def test_a_figure_that_is_not_a_percentage_is_refused_in_words(self):
        for bad in ("ten", "10% of it", "-5", "101"):
            with self.assertRaises(RetentionError):
                read_percent(bad)

    def test_the_error_is_the_kind_the_screens_already_catch(self):
        # routes catch ValueError and show the message; this has to stay true.
        self.assertTrue(issubclass(RetentionError, ValueError))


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
            ("TEST_RETENTION_" + uuid.uuid4().hex[:8],))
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
                ("5000", "Office Expense", "Expense"),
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

    def invoice(self, amount="120000", retention=None, post=True, invoice_date="2026-11-01"):
        """One invoice for 120,000 with no tax, held back at `retention`."""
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
        if retention is not None:
            form["retention_percent"] = retention
        response = self.client.post("/sales/invoices/new", data=form)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:2000])
        invoice_id = self.rows("SELECT sales_invoice_id FROM sales_invoices "
                               "WHERE organization_id = %s ORDER BY sales_invoice_id DESC",
                               (self.org_id,))[0][0]
        if post:
            self.client.post(f"/sales/invoices/{invoice_id}/post", data={"csrf_token": "test-csrf"})
        return invoice_id

    def bill(self, amount="120000", retention=None, post=True):
        form = {
            "vendor_id": self.vendor_id,
            "bill_date": "2026-11-01",
            "journal_name": "Expenses",
            "csrf_token": "test-csrf",
            "label[]": ["Goods purchased"],
            "account_id[]": [str(self.accounts["5100"])],
            "quantity[]": ["1"],
            "rate[]": [amount],
            "total[]": [amount],
            "product_id[]": [""],
            "line_kind[]": ["Goods"],
        }
        if retention is not None:
            form["retention_percent"] = retention
        response = self.client.post("/vendors/bills/new", data=form)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:2000])
        bill_id = self.rows("SELECT vendor_bill_id FROM vendor_bills WHERE organization_id = %s "
                            "ORDER BY vendor_bill_id DESC", (self.org_id,))[0][0]
        if post:
            self.client.post(f"/vendors/bills/{bill_id}/post", data={"csrf_token": "test-csrf"})
        return bill_id

    def account_balance(self, code):
        """What the ledger says one account holds (debits less credits)."""
        rows = self.rows("""
            SELECT COALESCE(SUM(line.debit - line.credit), 0)
            FROM journal_lines line
            JOIN chart_of_accounts account ON account.account_id = line.account_id
            JOIN journal_headers header ON header.journal_header_id = line.journal_header_id
            WHERE header.organization_id = %s AND account.code = %s
              AND COALESCE(header.status, 'Posted') <> 'Draft'
        """, (self.org_id, code))
        return Decimal(str(rows[0][0]))


class RetentionOnASalesInvoiceTests(OneCompanyPerTest):
    """The customer keeps 10% back: 108,000 to collect, 12,000 in 1170."""

    def test_ten_per_cent_of_120000_posts_12000_to_retention_receivable(self):
        invoice_id = self.invoice(retention="10")

        # Trade Receivables holds only what can be collected now.
        self.assertEqual(self.account_balance("1100"), Decimal("108000.00"))
        # The held part has its own account, and it is not revenue.
        self.assertEqual(self.account_balance("1170"), Decimal("12000.00"))
        # Revenue is still the whole sale - retention never reduces it.
        self.assertEqual(self.account_balance("4000"), Decimal("-120000.00"))

        row = self.rows("SELECT retention_percent, retention_amount, retention_held, status "
                        "FROM sales_invoices WHERE sales_invoice_id = %s", (invoice_id,))[0]
        self.assertEqual(Decimal(str(row[0])), Decimal("10"))
        self.assertEqual(Decimal(str(row[1])), Decimal("12000.00"))
        self.assertEqual(Decimal(str(row[2])), Decimal("12000.00"))
        self.assertEqual(row[3], "Posted")

    def test_the_customer_owes_108000_not_120000(self):
        invoice_id = self.invoice(retention="10")
        conn, cursor = self.raw()
        from customers.services import refresh_invoice_balance
        refresh_invoice_balance(cursor, invoice_id)
        conn.commit()
        cursor.close()
        conn.close()

        row = self.rows("SELECT amount_due, retention_held FROM sales_invoices "
                        "WHERE sales_invoice_id = %s", (invoice_id,))[0]
        self.assertEqual(Decimal(str(row[0])), Decimal("108000.00"))

    def test_the_invoice_still_shows_its_whole_total(self):
        invoice_id = self.invoice(retention="10")
        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertIn("120,000.00", page)          # the total, untouched
        self.assertIn("Retention held 10%", page)
        self.assertIn("12,000.00", page)           # and what is held
        self.assertIn("108,000.00", page)          # and what is due
        self.assertIn("Release retention", page)

    def test_an_invoice_with_no_retention_offers_no_release(self):
        invoice_id = self.invoice(retention="")
        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertNotIn("Release retention (", page)
        self.assertEqual(self.account_balance("1170"), Decimal("0"))

        # The menu still lists it, greyed, so the person knows why it is not there.
        response = self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=True)
        self.assertIn("no retention held", response.get_data(as_text=True).lower())

    def test_a_bad_percentage_is_refused_before_anything_is_saved(self):
        response = self.client.post("/sales/invoices/new", data={
            "customer_id": self.customer_id,
            "invoice_date": "2026-11-01",
            "journal_name": "Customer Invoices",
            "csrf_token": "test-csrf",
            "retention_percent": "ten",
            "product_id[]": [str(self.urea_id)],
            "label[]": ["Urea 50kg"],
            "account_id[]": [str(self.accounts["4000"])],
            "unit[]": ["Bags"],
            "quantity[]": ["1"],
            "rate[]": ["120000"],
            "discount_percent[]": ["0"],
            "sales_tax_rate_id[]": [""],
        })
        self.assertEqual(response.status_code, 200)      # the form again, with the message
        self.assertIn("Retention must be a percentage", response.get_data(as_text=True))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM sales_invoices WHERE organization_id = %s",
                                   (self.org_id,))[0][0], 0)

    def test_the_ageing_leaves_the_held_money_out(self):
        self.invoice(retention="10")
        page = self.client.get("/customers/reports/ageing?as_of=2026-11-14").get_data(as_text=True)
        self.assertIn("108,000.00", page)
        self.assertNotIn("120,000.00", page)     # nothing is overdue about money not yet due


class ReleasingRetentionTests(OneCompanyPerTest):
    """Releasing is a separate act, with its own entry and its own stamp."""

    def test_releasing_moves_12000_back_and_the_balance_returns_to_120000(self):
        invoice_id = self.invoice(retention="10")
        self.assertEqual(self.account_balance("1100"), Decimal("108000.00"))

        response = self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.account_balance("1100"), Decimal("120000.00"))
        self.assertEqual(self.account_balance("1170"), Decimal("0.00"))
        # Revenue has not moved: this was never a sale, only a hold-back.
        self.assertEqual(self.account_balance("4000"), Decimal("-120000.00"))

        row = self.rows("SELECT retention_amount, retention_held, retention_released_at, "
                        "retention_released_by, retention_release_header_id "
                        "FROM sales_invoices WHERE sales_invoice_id = %s", (invoice_id,))[0]
        self.assertEqual(Decimal(str(row[0])), Decimal("12000.00"))    # what was held
        self.assertEqual(Decimal(str(row[1])), Decimal("0.00"))        # what is still held
        self.assertIsNotNone(row[2])                                   # when
        self.assertEqual(row[3], self.user_id)                         # and by whom
        self.assertIsNotNone(row[4])                                   # its own entry

        # ... and the customer's balance is the whole invoice again.
        conn, cursor = self.raw()
        from customers.services import refresh_invoice_balance
        refresh_invoice_balance(cursor, invoice_id)
        conn.commit()
        cursor.close()
        conn.close()
        due = self.rows("SELECT amount_due FROM sales_invoices WHERE sales_invoice_id = %s",
                        (invoice_id,))[0][0]
        self.assertEqual(Decimal(str(due)), Decimal("120000.00"))

    def test_the_page_says_who_released_it_and_when(self):
        invoice_id = self.invoice(retention="10")
        self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                         data={"csrf_token": "test-csrf"})
        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertIn("released", page)
        self.assertIn("Owner", page)               # the person, not a number

    def test_it_cannot_be_released_twice(self):
        invoice_id = self.invoice(retention="10")
        self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                         data={"csrf_token": "test-csrf"})
        before = self.account_balance("1100")
        response = self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=True)
        self.assertIn("already been released", response.get_data(as_text=True))
        self.assertEqual(self.account_balance("1100"), before)      # nothing moved twice

    def test_a_draft_cannot_be_released(self):
        invoice_id = self.invoice(retention="10", post=False)
        response = self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=True)
        self.assertIn("Only a posted invoice", response.get_data(as_text=True))
        self.assertEqual(self.account_balance("1170"), Decimal("0"))

    def test_a_reader_may_look_at_the_retention_and_may_not_release_it(self):
        invoice_id = self.invoice(retention="10")
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        page = self.client.get(f"/sales/invoices/{invoice_id}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Release retention (", page.get_data(as_text=True))   # no button
        self.assertEqual(self.client.post(f"/sales/invoices/{invoice_id}/release-retention",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)
        self.assertEqual(self.account_balance("1170"), Decimal("12000.00"))    # still held


class RetentionOnAVendorBillTests(OneCompanyPerTest):
    """The mirror: we keep 10% of a supplier's bill until we accept the goods."""

    def test_we_owe_the_supplier_108000_and_hold_12000_in_2150(self):
        bill_id = self.bill(retention="10")
        self.assertEqual(self.account_balance("2000"), Decimal("-108000.00"))   # credited
        self.assertEqual(self.account_balance("2150"), Decimal("-12000.00"))    # held back
        self.assertEqual(self.account_balance("5100"), Decimal("120000.00"))    # the expense

        due = self.rows("SELECT amount_due, retention_held FROM vendor_bills "
                        "WHERE vendor_bill_id = %s", (bill_id,))[0]
        self.assertEqual(Decimal(str(due[0])), Decimal("108000.00"))
        self.assertEqual(Decimal(str(due[1])), Decimal("12000.00"))

    def test_the_bill_page_shows_it_and_offers_the_release(self):
        bill_id = self.bill(retention="10")
        page = self.client.get(f"/vendors/bills/{bill_id}").get_data(as_text=True)
        self.assertIn("Retention held 10%", page)
        self.assertIn("Release retention", page)
        self.assertIn("120,000.00", page)          # the bill total, whole
        self.assertIn("108,000.00", page)          # what is due now

    def test_releasing_it_gives_the_supplier_the_whole_bill_back(self):
        bill_id = self.bill(retention="10")
        response = self.client.post(f"/vendors/bills/{bill_id}/release-retention",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.account_balance("2150"), Decimal("0.00"))
        self.assertEqual(self.account_balance("2000"), Decimal("-120000.00"))
        due = self.rows("SELECT amount_due, retention_held, retention_released_by "
                        "FROM vendor_bills WHERE vendor_bill_id = %s", (bill_id,))[0]
        self.assertEqual(Decimal(str(due[0])), Decimal("120000.00"))
        self.assertEqual(Decimal(str(due[1])), Decimal("0.00"))
        self.assertEqual(due[2], self.user_id)

    def test_a_reader_cannot_release_a_suppliers_retention(self):
        bill_id = self.bill(retention="10")
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.client.post(f"/vendors/bills/{bill_id}/release-retention",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)
        self.assertEqual(self.account_balance("2150"), Decimal("-12000.00"))


if __name__ == "__main__":
    unittest.main()
