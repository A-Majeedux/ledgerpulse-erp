"""
tests/test_vendor_payment_draft_and_post.py

A vendor payment is a draft until somebody posts it - the customer receipt's
life (Round 25, WP1), mirrored on the money going out:

  * saving a payment moves nothing: its entry is a draft, no bill is settled,
    the vendor's "paid" figure does not move and the print says so;
  * the bills it is meant to settle are remembered, and shown on its page as a
    plan rather than as money that has moved;
  * posting posts the entry and settles exactly the bills it named;
  * resetting puts both back, and keeps the plan;
  * a cheque number is only claimed from the books when the payment is posted,
    so a draft that is thrown away cannot hold one;
  * deleting is a draft-only action, and a reader gets 403 on post and reset.

    python -m pytest tests/test_vendor_payment_draft_and_post.py -q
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
                       "RETURNING organization_id", ("TEST_PAYMENT_DRAFT_" + uuid.uuid4().hex[:8],))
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
        for code, name, kind in (("1010", "Bank - Current", "Bank"),
                                 ("2000", "Trade Payables", "Liability"),
                                 ("2100", "WHT Payable - Supplies", "Liability"),
                                 ("2110", "WHT Payable - Services", "Liability"),
                                 ("5000", "Office Expense", "Expense")):
            cursor.execute("""
                INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
                VALUES (%s, %s, %s, %s, TRUE)
            """, (self.org_id, code, name, kind))
        cursor.execute("""
            INSERT INTO vendors (organization_id, name, nature_of_purchase)
            VALUES (%s, 'Fatima Fertilizer', 'Goods') RETURNING vendor_id
        """, (self.org_id,))
        self.vendor_id = cursor.fetchone()[0]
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
            "DELETE FROM vendor_payment_allocations WHERE vendor_payment_id IN "
            "(SELECT vendor_payment_id FROM vendor_payments WHERE organization_id = %s)",
            "DELETE FROM batch_vendor_payment_lines WHERE batch_payment_id IN "
            "(SELECT batch_payment_id FROM batch_vendor_payments WHERE organization_id = %s)",
            "DELETE FROM batch_vendor_payments WHERE organization_id = %s",
            "DELETE FROM vendor_payments WHERE organization_id = %s",
            "DELETE FROM vendor_bill_lines WHERE vendor_bill_id IN "
            "(SELECT vendor_bill_id FROM vendor_bills WHERE organization_id = %s)",
            "DELETE FROM vendor_bills WHERE organization_id = %s",
            "DELETE FROM journal_lines WHERE journal_header_id IN "
            "(SELECT journal_header_id FROM journal_headers WHERE organization_id = %s)",
            "DELETE FROM journal_headers WHERE organization_id = %s",
            "DELETE FROM vendors WHERE organization_id = %s",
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
        try:
            cursor.execute(sql, params)
            # an INSERT without RETURNING has no rows to read, and asking for
            # them raises - which would leave the transaction open and every
            # later statement waiting behind it
            rows = cursor.fetchall() if cursor.description else []
            conn.commit()
            return rows
        finally:
            cursor.close()
            conn.close()

    def make_bill(self, total="1000.00", number=None, status="Posted"):
        """A bill, written through the screen and posted, so it can be paid."""
        number = number or f"BILL/2026/{uuid.uuid4().hex[:6]}"
        rows = self.query("""
            INSERT INTO vendor_bills (organization_id, vendor_id, bill_number, bill_date, due_date,
                                      status, journal_name, amount_due, paid_amount, receipt_date,
                                      accounting_date, payment_reference, lc_reference)
            VALUES (%s, %s, %s, '2026-11-01', '2026-12-01', %s, 'Expenses', %s, 0,
                    '2026-11-01', '2026-11-01', 'REF-1', 'LC/2026/1')
            RETURNING vendor_bill_id
        """, (self.org_id, self.vendor_id, number, status, total))
        bill_id = rows[0][0]
        self.query("INSERT INTO vendor_bill_lines (vendor_bill_id, account_id, total, label, quantity, "
                   "rate, line_order, line_kind) VALUES (%s, %s, %s, 'Cartons', 1, %s, 0, 'Goods')",
                   (bill_id, self.accounts["5000"], total, total))
        return bill_id

    def payment_form(self, **changes):
        form = {
            "vendor_id": self.vendor_id,
            "paid_from_account_id": self.accounts["1010"],
            "amount": "1000.00",
            "payment_date": "2026-11-14",
            "payment_method": "Manual",
            "csrf_token": "test-csrf",
        }
        form.update(changes)
        return form

    def save_payment(self, **changes):
        """Save a draft; returns (response, payment id or None)."""
        response = self.client.post("/vendors/payments/new", data=self.payment_form(**changes))
        if response.status_code != 302:
            return response, None
        payment_id = self.query("SELECT vendor_payment_id FROM vendor_payments WHERE organization_id = %s "
                                "ORDER BY vendor_payment_id DESC", (self.org_id,))[0][0]
        return response, payment_id

    def post_payment(self, payment_id, follow=False):
        return self.client.post(f"/vendors/payments/{payment_id}/post",
                                data={"csrf_token": "test-csrf"}, follow_redirects=follow)

    def reset_payment(self, payment_id, follow=False):
        return self.client.post(f"/vendors/payments/{payment_id}/reset-to-draft",
                                data={"csrf_token": "test-csrf"}, follow_redirects=follow)

    def payment_row(self, payment_id):
        rows = self.query("SELECT status, journal_header_id, draft_allocations, voucher_number, posted_at "
                          "FROM vendor_payments WHERE vendor_payment_id = %s", (payment_id,))
        return rows[0] if rows else None

    def entry_status(self, payment_id):
        row = self.payment_row(payment_id)
        return self.query("SELECT status FROM journal_headers WHERE journal_header_id = %s",
                          (row[1],))[0][0] if row and row[1] else None

    def bill_state(self, bill_id):
        rows = self.query("SELECT status, amount_due, COALESCE(paid_amount, 0) FROM vendor_bills "
                          "WHERE vendor_bill_id = %s", (bill_id,))
        status, due, paid = rows[0]
        return status, Decimal(str(due)), Decimal(str(paid))

    def allocations(self, payment_id):
        return self.query("SELECT vendor_bill_id, allocated_amount FROM vendor_payment_allocations "
                          "WHERE vendor_payment_id = %s", (payment_id,))

    # -- the draft itself ------------------------------------------------
    def test_a_new_payment_is_a_draft_and_moves_nothing(self):
        bill_id = self.make_bill("1000.00")
        response, payment_id = self.save_payment(**{"bill_id[]": [str(bill_id)],
                                                     "alloc_amount[]": ["1000.00"]})
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.payment_row(payment_id)[0], "Draft")
        self.assertEqual(self.entry_status(payment_id), "Draft")       # written, not counted
        self.assertEqual(self.allocations(payment_id), [])             # no bill settled
        self.assertEqual(self.bill_state(bill_id), ("Posted", Decimal("1000.00"), Decimal("0.00")))

        page = self.client.get(f"/vendors/payments/{payment_id}").get_data(as_text=True)
        self.assertIn("Draft", page)
        self.assertIn("Bills this draft will settle", page)
        self.assertIn("a draft: nothing in the books has moved yet", page)

    def test_posting_settles_the_bills_and_posts_the_entry(self):
        bill_id = self.make_bill("1000.00")
        _response, payment_id = self.save_payment(**{"bill_id[]": [str(bill_id)],
                                                      "alloc_amount[]": ["1000.00"]})
        page = self.post_payment(payment_id, follow=True).get_data(as_text=True)

        self.assertIn("is posted", page)
        self.assertEqual(self.payment_row(payment_id)[0], "Posted")
        self.assertEqual(self.entry_status(payment_id), "Posted")
        self.assertIsNotNone(self.payment_row(payment_id)[4])          # posted_at
        self.assertEqual(self.allocations(payment_id), [(bill_id, Decimal("1000.00"))])
        self.assertEqual(self.bill_state(bill_id), ("Paid", Decimal("1000.00"), Decimal("1000.00")))
        self.assertIn("Bills this payment settles", page)

    def test_a_payment_cannot_be_posted_twice(self):
        _response, payment_id = self.save_payment()
        self.post_payment(payment_id)
        page = self.post_payment(payment_id, follow=True).get_data(as_text=True)
        self.assertIn("is already posted", page)

    def test_reset_puts_the_bill_back_and_keeps_the_plan(self):
        bill_id = self.make_bill("1000.00")
        _response, payment_id = self.save_payment(**{"bill_id[]": [str(bill_id)],
                                                      "alloc_amount[]": ["1000.00"]})
        self.post_payment(payment_id)
        self.assertEqual(self.bill_state(bill_id)[0], "Paid")

        page = self.reset_payment(payment_id, follow=True).get_data(as_text=True)
        self.assertIn("is a draft again", page)
        self.assertEqual(self.payment_row(payment_id)[0], "Draft")
        self.assertEqual(self.entry_status(payment_id), "Draft")
        self.assertEqual(self.allocations(payment_id), [])
        status, due, paid = self.bill_state(bill_id)
        self.assertEqual(status, "Posted")
        self.assertEqual(paid, Decimal("0.00"))
        self.assertIn(str(bill_id), self.payment_row(payment_id)[2])   # the plan survived
        self.assertIn("Bills this draft will settle", page)

        self.post_payment(payment_id)
        self.assertEqual(self.bill_state(bill_id)[0], "Paid")

    def test_a_draft_can_be_deleted_and_its_entry_goes_with_it(self):
        _response, payment_id = self.save_payment()
        journal_header_id = self.payment_row(payment_id)[1]
        self.client.post(f"/vendors/payments/{payment_id}/delete", data={"csrf_token": "test-csrf"})
        self.assertEqual(self.query("SELECT COUNT(*) FROM vendor_payments WHERE organization_id = %s",
                                    (self.org_id,))[0][0], 0)
        self.assertEqual(self.query("SELECT COUNT(*) FROM journal_headers WHERE journal_header_id = %s",
                                    (journal_header_id,))[0][0], 0)

    def test_a_posted_payment_cannot_be_deleted(self):
        _response, payment_id = self.save_payment()
        self.post_payment(payment_id)
        page = self.client.post(f"/vendors/payments/{payment_id}/delete",
                                data={"csrf_token": "test-csrf"},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("is posted. Reset it to a draft before deleting it", page)
        self.assertEqual(self.query("SELECT COUNT(*) FROM vendor_payments WHERE organization_id = %s",
                                    (self.org_id,))[0][0], 1)

    def test_a_plan_that_could_not_be_posted_is_refused_when_the_draft_is_saved(self):
        bill_id = self.make_bill("1000.00")
        response, payment_id = self.save_payment(**{"bill_id[]": [str(bill_id)],
                                                     "alloc_amount[]": ["1500.00"]})
        self.assertEqual(response.status_code, 200)                    # the form again
        self.assertIsNone(payment_id)                                  # nothing saved
        self.assertIn("raise the amount first", response.get_data(as_text=True))

    def test_a_draft_bill_cannot_be_paid(self):
        bill_id = self.make_bill("1000.00", status="Draft")
        response, payment_id = self.save_payment(**{"bill_id[]": [str(bill_id)],
                                                     "alloc_amount[]": ["1000.00"]})
        self.assertEqual(response.status_code, 200)
        self.assertIn("is still a draft", response.get_data(as_text=True))

    # -- the cheque number ----------------------------------------------
    def test_a_cheque_number_is_claimed_when_the_payment_is_posted(self):
        form = {"payment_method": "Cheque", "cheque_number": "CHQ-7001"}
        _first, first_id = self.save_payment(**form)
        # a second draft may be typed with the same number - neither holds it yet
        _second, second_id = self.save_payment(**form)
        self.assertIsNotNone(second_id)

        self.post_payment(first_id)
        page = self.post_payment(second_id, follow=True).get_data(as_text=True)
        self.assertIn("already in the books", page)
        self.assertEqual(self.payment_row(second_id)[0], "Draft")

    # -- figures that must not flatter themselves -----------------------
    def paid_to_the_vendor(self):
        """What the vendor card counts as paid: money that has moved."""
        rows = self.query("SELECT COALESCE(SUM(amount) FILTER (WHERE status <> 'Draft'), 0) "
                          "FROM vendor_payments WHERE vendor_id = %s AND organization_id = %s",
                          (self.vendor_id, self.org_id))
        return Decimal(str(rows[0][0]))

    def test_a_draft_is_not_counted_as_money_paid(self):
        _response, payment_id = self.save_payment(amount="1234.56")
        self.assertEqual(self.paid_to_the_vendor(), Decimal("0.00"))   # not paid yet
        self.post_payment(payment_id)
        self.assertEqual(self.paid_to_the_vendor(), Decimal("1234.56"))

    def test_a_draft_is_not_in_the_vendor_ledger(self):
        _response, payment_id = self.save_payment(amount="987.65")
        ledger = self.client.get(f"/vendors/reports/ledger?vendor_id={self.vendor_id}")
        self.assertNotIn("987.65", ledger.get_data(as_text=True))
        self.post_payment(payment_id)
        ledger = self.client.get(f"/vendors/reports/ledger?vendor_id={self.vendor_id}")
        self.assertIn("987.65", ledger.get_data(as_text=True))

    def test_the_voucher_of_a_draft_says_it_is_not_posted(self):
        _response, payment_id = self.save_payment()
        page = self.client.get(f"/vendors/payments/{payment_id}/print").get_data(as_text=True)
        self.assertIn("NOT A VALID VOUCHER", page)
        self.post_payment(payment_id)
        page = self.client.get(f"/vendors/payments/{payment_id}/print").get_data(as_text=True)
        self.assertNotIn("NOT A VALID VOUCHER", page)

    def test_the_register_shows_the_state_and_filters_on_it(self):
        _draft_response, _draft_id = self.save_payment(amount="111.11")
        _posted_response, posted_id = self.save_payment(amount="222.22")
        self.post_payment(posted_id)

        page = self.client.get("/vendors/payments").get_data(as_text=True)
        self.assertIn("111.11", page)
        self.assertIn("222.22", page)
        self.assertIn("lp-pill draft", page)
        self.assertIn("lp-pill posted", page)

        drafts = self.client.get("/vendors/payments?status=Draft").get_data(as_text=True)
        self.assertIn("111.11", drafts)
        self.assertNotIn("222.22", drafts)

        posted = self.client.get("/vendors/payments?status=Posted").get_data(as_text=True)
        self.assertIn("222.22", posted)
        self.assertNotIn("111.11", posted)

    def test_a_person_who_may_only_look_cannot_post_or_reset(self):
        _response, payment_id = self.save_payment()
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.post_payment(payment_id).status_code, 403)
        self.assertEqual(self.payment_row(payment_id)[0], "Draft")

        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.user_id
        self.post_payment(payment_id)
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.reset_payment(payment_id).status_code, 403)
        self.assertEqual(self.payment_row(payment_id)[0], "Posted")


if __name__ == "__main__":
    unittest.main()
