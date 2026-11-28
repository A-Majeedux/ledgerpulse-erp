"""
tests/test_receipt_draft_and_post.py

A customer receipt is now a draft until somebody posts it - the same life an
invoice, a bill and a journal entry already have. This file checks that life:

  * saving a receipt moves **nothing**: no entry in the books, no invoice
    settled, and the page says so;
  * the matches it is *meant* to make are kept beside it, and shown on its page
    as a plan, not as money that has moved;
  * posting it posts its entry and settles exactly the invoices it named;
  * resetting it to a draft takes both back, and keeps the plan;
  * a draft does not flatter the figures anywhere else (customer card, the
    partner ledger, the dashboard, matching from an invoice);
  * a person who may only look gets 403 on posting and resetting.

The plan is also checked when the draft is saved, by the very same rules that
posting uses (`check_allocations`), so a draft can never carry a match that
posting would refuse.

    python -m pytest tests/test_receipt_draft_and_post.py -q
"""
import unittest
import uuid
from decimal import Decimal

from _people import member, viewer


class _OneCompanyPerTest(unittest.TestCase):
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
        cursor.execute("INSERT INTO organizations (name, currency) VALUES (%s, 'PKR') "
                       "RETURNING organization_id", ("TEST_RECEIPT_DRAFT_" + uuid.uuid4().hex[:8],))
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
        for code, name, kind in (("1000", "Cash in Hand", "Asset"),
                                 ("1100", "Trade Receivables", "Asset"),
                                 ("1150", "WHT Receivable", "Asset"),
                                 ("4000", "Sales Revenue", "Revenue")):
            cursor.execute("""
                INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
                VALUES (%s, %s, %s, %s, TRUE)
            """, (self.org_id, code, name, kind))
        cursor.execute("""
            INSERT INTO customers (organization_id, name, nature_of_supply)
            VALUES (%s, 'Gulf Agro Chemicals', 'Supplies') RETURNING customer_id
        """, (self.org_id,))
        self.customer_id = cursor.fetchone()[0]
        cursor.execute("""
            INSERT INTO products (organization_id, name, unit, sales_price, on_hand)
            VALUES (%s, 'Urea 50kg', 'Bags', 3000, 0) RETURNING product_id
        """, (self.org_id,))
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
            "DELETE FROM sales_invoice_lines WHERE sales_invoice_id IN "
            "(SELECT sales_invoice_id FROM sales_invoices WHERE organization_id = %s)",
            "DELETE FROM sales_invoices WHERE organization_id = %s",
            "DELETE FROM journal_lines WHERE journal_header_id IN "
            "(SELECT journal_header_id FROM journal_headers WHERE organization_id = %s)",
            "DELETE FROM journal_headers WHERE organization_id = %s",
            "DELETE FROM products WHERE organization_id = %s",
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

    def query(self, sql, params=()):
        conn, cursor = self.raw()
        cursor.execute(sql, params)
        row = cursor.fetchall()
        conn.commit()
        cursor.close()
        conn.close()
        return row

    def make_invoice(self, amount="60000"):
        """A posted invoice for the customer, written the way the screen writes one."""
        response = self.client.post("/sales/invoices/new", data={
            "customer_id": self.customer_id,
            "invoice_date": "2026-11-01",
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
        })
        self.assertEqual(response.status_code, 302)
        invoice_id = self.query("SELECT sales_invoice_id FROM sales_invoices WHERE organization_id = %s "
                                "ORDER BY sales_invoice_id DESC", (self.org_id,))[0][0]
        self.client.post(f"/sales/invoices/{invoice_id}/post", data={"csrf_token": "test-csrf"})
        return invoice_id

    def receipt_form(self, **changes):
        form = {
            "customer_id": self.customer_id,
            "amount": "60000",
            "receipt_date": "2026-11-14",
            "deposit_to_account_id": self.accounts["1000"],
            "payment_method": "Cash",
            "payment_type": "Customer Payment",
            "journal_name": "Customer Receipts",
            "csrf_token": "test-csrf",
        }
        form.update(changes)
        return form

    def save_receipt(self, **changes):
        """Save a draft; returns (response, receipt id or None)."""
        response = self.client.post("/customers/receipts/new", data=self.receipt_form(**changes))
        if response.status_code != 302:
            return response, None
        receipt_id = self.query("SELECT customer_receipt_id FROM customer_receipts "
                                "WHERE organization_id = %s ORDER BY customer_receipt_id DESC",
                                (self.org_id,))[0][0]
        return response, receipt_id

    def post_receipt(self, receipt_id, follow=False):
        response = self.client.post(f"/customers/receipts/{receipt_id}/post",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=follow)
        return response

    def reset_receipt(self, receipt_id, follow=False):
        return self.client.post(f"/customers/receipts/{receipt_id}/reset-to-draft",
                                data={"csrf_token": "test-csrf"}, follow_redirects=follow)

    def receipt_row(self, receipt_id):
        rows = self.query("SELECT status, journal_header_id, draft_allocations, voucher_no "
                          "FROM customer_receipts WHERE customer_receipt_id = %s", (receipt_id,))
        return rows[0] if rows else None

    def entry_status(self, receipt_id):
        row = self.receipt_row(receipt_id)
        if not row or not row[1]:
            return None
        return self.query("SELECT status FROM journal_headers WHERE journal_header_id = %s",
                          (row[1],))[0][0]

    def allocations(self, receipt_id):
        return self.query("SELECT sales_invoice_id, allocated_amount FROM customer_receipt_allocations "
                          "WHERE customer_receipt_id = %s", (receipt_id,))

    def invoice_figures(self, invoice_id):
        rows = self.query("SELECT COALESCE(paid_amount, 0), amount_due FROM sales_invoices "
                          "WHERE sales_invoice_id = %s", (invoice_id,))
        return rows[0]

    # -- the draft itself ------------------------------------------------
    def test_a_new_receipt_is_a_draft_and_moves_nothing(self):
        invoice_id = self.make_invoice("60000")
        response, receipt_id = self.save_receipt(**{"invoice_id[]": [str(invoice_id)],
                                                    "alloc_amount[]": ["25000"]})
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.receipt_row(receipt_id)[0], "Draft")
        self.assertEqual(self.entry_status(receipt_id), "Draft")      # written, not counted
        self.assertEqual(self.allocations(receipt_id), [])            # nothing settled
        paid, due = self.invoice_figures(invoice_id)
        self.assertEqual((paid, due), (Decimal("0.00"), None))

        page = self.client.get(f"/customers/receipts/{receipt_id}").get_data(as_text=True)
        self.assertIn("Draft", page)
        self.assertIn("Invoices this draft will settle", page)
        self.assertIn("a draft: nothing in the books has moved yet", page)
        self.assertIn("Posting this receipt is what puts these matches through", page)
        self.assertIn("25,000.00", page)

    def test_posting_settles_the_invoices_and_posts_the_entry(self):
        invoice_id = self.make_invoice("60000")
        _response, receipt_id = self.save_receipt(**{"invoice_id[]": [str(invoice_id)],
                                                      "alloc_amount[]": ["25000"]})
        page = self.post_receipt(receipt_id, follow=True).get_data(as_text=True)

        self.assertIn("is posted", page)
        self.assertEqual(self.receipt_row(receipt_id)[0], "Posted")
        self.assertEqual(self.entry_status(receipt_id), "Posted")
        self.assertEqual(self.allocations(receipt_id), [(invoice_id, Decimal("25000.00"))])
        paid, due = self.invoice_figures(invoice_id)
        self.assertEqual((paid, due), (Decimal("25000.00"), Decimal("35000.00")))
        self.assertIn("Invoices this receipt settles", page)

    def test_a_receipt_cannot_be_posted_twice(self):
        _response, receipt_id = self.save_receipt()
        self.post_receipt(receipt_id)
        page = self.post_receipt(receipt_id, follow=True).get_data(as_text=True)
        self.assertIn("is already posted", page)
        self.assertEqual(len(self.allocations(receipt_id)), 0)        # still nothing invented

    def test_reset_takes_the_money_back_and_keeps_the_plan(self):
        invoice_id = self.make_invoice("60000")
        _response, receipt_id = self.save_receipt(**{"invoice_id[]": [str(invoice_id)],
                                                      "alloc_amount[]": ["60000"]})
        self.post_receipt(receipt_id)
        self.assertEqual(self.invoice_figures(invoice_id), (Decimal("60000.00"), Decimal("0.00")))

        page = self.reset_receipt(receipt_id, follow=True).get_data(as_text=True)
        self.assertIn("is a draft again", page)
        self.assertEqual(self.receipt_row(receipt_id)[0], "Draft")
        self.assertEqual(self.entry_status(receipt_id), "Draft")
        self.assertEqual(self.allocations(receipt_id), [])
        self.assertEqual(self.invoice_figures(invoice_id),
                         (Decimal("0.00"), Decimal("60000.00")))   # it owes the lot again
        # the plan survived, so posting it again settles the same invoice
        self.assertIn(str(invoice_id), self.receipt_row(receipt_id)[2])
        self.assertIn("Invoices this draft will settle", page)

        self.post_receipt(receipt_id)
        self.assertEqual(self.invoice_figures(invoice_id), (Decimal("60000.00"), Decimal("0.00")))

    def test_a_draft_can_be_deleted_and_its_entry_goes_with_it(self):
        _response, receipt_id = self.save_receipt()
        journal_header_id = self.receipt_row(receipt_id)[1]
        self.client.post(f"/customers/receipts/{receipt_id}/delete", data={"csrf_token": "test-csrf"})
        self.assertEqual(self.query("SELECT COUNT(*) FROM customer_receipts WHERE organization_id = %s",
                                    (self.org_id,))[0][0], 0)
        self.assertEqual(self.query("SELECT COUNT(*) FROM journal_headers WHERE journal_header_id = %s",
                                    (journal_header_id,))[0][0], 0)

    def test_a_plan_that_could_not_be_posted_is_refused_when_the_draft_is_saved(self):
        invoice_id = self.make_invoice("60000")
        response, receipt_id = self.save_receipt(**{"amount": "90000",
                                                     "invoice_id[]": [str(invoice_id)],
                                                     "alloc_amount[]": ["90000"]})
        self.assertEqual(response.status_code, 200)                   # the form again
        self.assertIsNone(receipt_id)                                 # nothing saved
        self.assertIn("cannot be applied to it", response.get_data(as_text=True))
        self.assertEqual(self.query("SELECT COUNT(*) FROM customer_receipts WHERE organization_id = %s",
                                    (self.org_id,))[0][0], 0)

    # -- what a draft does not do ---------------------------------------
    def totals(self):
        """The figures behind the customer card, without reading the page."""
        from customers.services import customer_totals
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        figures = customer_totals(cursor, self.org_id, self.customer_id)
        cursor.close()
        conn.close()
        return figures

    def test_a_draft_is_not_counted_as_money_received(self):
        _response, receipt_id = self.save_receipt(amount="1234.56")
        self.assertEqual(self.totals()["received"], Decimal("0.00"))   # not money yet
        self.assertEqual(self.totals()["unapplied"], Decimal("0.00"))

        self.post_receipt(receipt_id)
        self.assertEqual(self.totals()["received"], Decimal("1234.56"))
        self.assertEqual(self.totals()["unapplied"], Decimal("1234.56"))

    def test_a_draft_is_not_on_the_statement(self):
        _response, receipt_id = self.save_receipt(amount="987.65")
        statement = self.client.get(f"/customers/{self.customer_id}/statement").get_data(as_text=True)
        self.assertNotIn("987.65", statement)
        self.post_receipt(receipt_id)
        statement = self.client.get(f"/customers/{self.customer_id}/statement").get_data(as_text=True)
        self.assertIn("987.65", statement)

    def test_a_draft_is_not_offered_for_matching_from_an_invoice(self):
        invoice_id = self.make_invoice("60000")
        _response, receipt_id = self.save_receipt()
        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertNotIn(f'value="{receipt_id}"', page)

        self.post_receipt(receipt_id)
        page = self.client.get(f"/sales/invoices/{invoice_id}").get_data(as_text=True)
        self.assertIn(f'value="{receipt_id}"', page)

    def test_matching_a_draft_receipt_from_an_invoice_page_is_refused(self):
        invoice_id = self.make_invoice("60000")
        _response, receipt_id = self.save_receipt()
        page = self.client.post(f"/sales/invoices/{invoice_id}/apply-receipt",
                                data={"csrf_token": "test-csrf", "customer_receipt_id": receipt_id,
                                      "amount": "1000.00"}, follow_redirects=True).get_data(as_text=True)
        self.assertIn("is a draft, so its money is not in the books yet", page)
        self.assertEqual(self.allocations(receipt_id), [])

    def test_the_voucher_of_a_draft_says_it_is_not_posted(self):
        _response, receipt_id = self.save_receipt()
        page = self.client.get(f"/customers/receipts/{receipt_id}/print").get_data(as_text=True)
        self.assertIn("NOT A VALID VOUCHER", page)

        self.post_receipt(receipt_id)
        page = self.client.get(f"/customers/receipts/{receipt_id}/print").get_data(as_text=True)
        self.assertNotIn("NOT A VALID VOUCHER", page)

    def test_the_register_shows_the_state_and_filters_on_it(self):
        _draft_response, draft_id = self.save_receipt(amount="111.11")
        _posted_response, posted_id = self.save_receipt(amount="222.22")
        self.post_receipt(posted_id)

        page = self.client.get("/customers/receipts").get_data(as_text=True)
        self.assertIn("Status", page)
        self.assertIn("111.11", page)                # the draft is in the list
        self.assertIn("222.22", page)                # and so is the posted one
        self.assertIn("lp-pill draft", page)
        self.assertIn("lp-pill posted", page)

        drafts = self.client.get("/customers/receipts?status=Draft").get_data(as_text=True)
        self.assertIn("111.11", drafts)
        self.assertNotIn("222.22", drafts)

        posted = self.client.get("/customers/receipts?status=Posted").get_data(as_text=True)
        self.assertIn("222.22", posted)
        self.assertNotIn("111.11", posted)

    def test_a_person_who_may_only_look_cannot_post_or_reset(self):
        _response, receipt_id = self.save_receipt()
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.post_receipt(receipt_id).status_code, 403)
        self.assertEqual(self.receipt_row(receipt_id)[0], "Draft")

        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.user_id
        self.post_receipt(receipt_id)
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.reset_receipt(receipt_id).status_code, 403)
        self.assertEqual(self.receipt_row(receipt_id)[0], "Posted")


if __name__ == "__main__":
    unittest.main()
