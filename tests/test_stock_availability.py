"""
tests/test_stock_availability.py

What is on the shelf, said where it is needed:

  * the invoice line's product list carries each product's On hand, and the line
    warns when more is being sold than is there - a warning, not a stop, because
    a back order is a real thing and posting moves the stock either way;
  * a product can carry a **reorder level**, and the products screen can be
    narrowed to the ones at or below it;
  * a product nobody set a level for is never "running low" - unmanaged is not
    the same as urgent.

    python -m pytest tests/test_stock_availability.py -q
"""
import unittest
import uuid
from decimal import Decimal

from _people import member, viewer


class _OneCompanyPerTest(unittest.TestCase):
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
                       "RETURNING organization_id", ("TEST_AVAILABILITY_" + uuid.uuid4().hex[:8],))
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
        for code, name in (("4000", "Sales Revenue"), ("1200", "Stock on Hand")):
            cursor.execute("INSERT INTO chart_of_accounts (organization_id, code, name, "
                           "account_type, is_active) VALUES (%s, %s, %s, 'Asset', TRUE)",
                           (self.org_id, code, name))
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
            "DELETE FROM stock_movements WHERE organization_id = %s",
            "DELETE FROM products WHERE organization_id = %s",
            "DELETE FROM journal_lines WHERE journal_header_id IN "
            "(SELECT journal_header_id FROM journal_headers WHERE organization_id = %s)",
            "DELETE FROM journal_headers WHERE organization_id = %s",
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
    def product(self, name, on_hand="0", price="100", unit="Units", reorder=None):
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO products (organization_id, name, unit, default_account_id,
                                  sales_price, on_hand, reorder_level, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE) RETURNING product_id
        """, (self.org_id, name, unit, self.accounts["4000"], price, on_hand,
              reorder if reorder is not None else 0))
        product_id = cursor.fetchone()[0]
        conn.commit()
        cursor.close()
        conn.close()
        return product_id


class _AvailabilityOnTheInvoice(_OneCompanyPerTest):
    def test_each_product_says_what_is_on_hand_in_the_line_list(self):
        self.product("Carton 5-ply", on_hand="12")
        page = self.client.get("/sales/invoices/new").get_data(as_text=True)
        self.assertIn('data-on-hand="12', page)
        self.assertIn("Carton 5-ply — 12 Units on hand", page)

    def test_a_product_with_no_stock_says_zero_rather_than_nothing(self):
        self.product("Bag 50-kg", on_hand="0")
        page = self.client.get("/sales/invoices/new").get_data(as_text=True)
        self.assertIn('data-on-hand="0', page)
        self.assertIn("Bag 50-kg — 0 Units on hand", page)

    def test_the_line_has_somewhere_to_warn(self):
        # The warning is drawn by the form's own script from data-on-hand: the
        # template has to leave it a place to speak.
        page = self.client.get("/sales/invoices/new").get_data(as_text=True)
        self.assertIn("line-stock", page)
        self.assertIn("on hand — short by", page)


class _ReorderLevel(_OneCompanyPerTest):
    def test_a_level_is_saved_from_the_product_form(self):
        self.product("Carton 5-ply", on_hand="12")
        response = self.client.post("/sales/products/new", data={
            "name": "Tape roll", "unit": "Units", "sales_price": "250",
            "on_hand": "40", "reorder_level": "10", "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302)
        rows = self._query("SELECT COALESCE(reorder_level, 0) FROM products "
                           "WHERE organization_id = %s AND name = 'Tape roll'", (self.org_id,))
        self.assertEqual(Decimal(str(rows[0][0])), Decimal("10"))

    def test_the_products_screen_can_show_only_what_is_running_low(self):
        self.product("Plenty", on_hand="100", reorder="10")
        self.product("Nearly out", on_hand="4", reorder="10")
        self.product("Unmanaged", on_hand="1", reorder=None)     # no level: not "low"
        page = self.client.get("/sales/products?low=1").get_data(as_text=True)
        self.assertIn("Nearly out", page)
        self.assertNotIn("Plenty", page)
        self.assertNotIn("Unmanaged", page)

    def test_the_card_says_so_and_the_count_is_offered(self):
        self.product("Nearly out", on_hand="4", reorder="10")
        page = self.client.get("/sales/products").get_data(as_text=True)
        self.assertIn("Running low", page)
        self.assertIn("Running low (1)", page)
        self.assertIn("reorder at 10", page)

    def test_a_product_exactly_at_its_level_is_low(self):
        self.product("At the line", on_hand="10", reorder="10")
        page = self.client.get("/sales/products?low=1").get_data(as_text=True)
        self.assertIn("At the line", page)

    def test_the_edit_form_shows_the_level_it_has(self):
        product_id = self.product("Tape roll", on_hand="40", reorder="7")
        page = self.client.get(f"/sales/products/{product_id}/edit").get_data(as_text=True)
        self.assertIn('name="reorder_level"', page)
        self.assertIn('value="7', page)

    def test_a_reader_may_look_but_not_set_a_level(self):
        product_id = self.product("Tape roll", on_hand="40", reorder="7")
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
        self.assertEqual(self.client.get(f"/sales/products/{product_id}/edit").status_code, 403)
        self.assertEqual(self.client.get("/sales/products?low=1").status_code, 200)

    def _query(self, sql, params=()):
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute(sql, params)
            rows = cursor.fetchall() if cursor.description else []
            conn.commit()
            return rows
        finally:
            cursor.close()
            conn.close()


if __name__ == "__main__":
    unittest.main()
