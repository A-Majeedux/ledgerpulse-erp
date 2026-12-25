"""
tests/test_bill_of_materials.py

A recipe and a build, end to end, one company per test:

  * a recipe says what one build makes and what goes into it, and its cost comes
    from what the parts have actually cost - not from a figure typed anywhere;
  * the shelf decides: "can build now" and "short of parts" are read from stock,
    and the shortage names the part, what it needs and what is there;
  * planning a build writes a draft and moves nothing;
  * posting takes the components out at their average cost and brings the
    finished goods in at what those components were worth;
  * the stock account's total is **unchanged** by a build - value is carried from
    the parts to the goods, not created;
  * the finished good's own average cost becomes the build's unit cost, so the
    next sale prices it right;
  * resetting puts the parts back and takes the goods away; a posted build
    cannot be deleted; a reader gets 403 on planning and posting.

    python -m pytest tests/test_bill_of_materials.py -q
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
                       "RETURNING organization_id", ("TEST_BOM_" + uuid.uuid4().hex[:8],))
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
        for code, name, kind in (("4000", "Sales Revenue", "Revenue"),
                                 ("1200", "Stock on Hand", "Asset"),
                                 ("5000", "Cost of Goods Sold", "Expense")):
            cursor.execute("INSERT INTO chart_of_accounts (organization_id, code, name, "
                           "account_type, is_active) VALUES (%s, %s, %s, %s, TRUE)",
                           (self.org_id, code, name, kind))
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
            "DELETE FROM assembly_order_lines WHERE assembly_order_id IN "
            "(SELECT assembly_order_id FROM assembly_orders WHERE organization_id = %s)",
            "DELETE FROM assembly_orders WHERE organization_id = %s",
            "DELETE FROM bom_components WHERE bom_id IN "
            "(SELECT bom_id FROM bom_headers WHERE organization_id = %s)",
            "DELETE FROM bom_headers WHERE organization_id = %s",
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
    def query(self, sql, params=()):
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

    def product(self, name, on_hand="0", unit="Units", cost="0", price="0"):
        """A product with stock on it, priced at what it cost to bring in."""
        rows = self.query("""
            INSERT INTO products (organization_id, name, unit, default_account_id, sales_price,
                                  on_hand, last_landed_cost, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE) RETURNING product_id
        """, (self.org_id, name, unit, self.accounts["4000"], price, on_hand, cost))
        product_id = rows[0][0]
        # Opening stock becomes a movement at its landed cost, which is what the
        # recipe's cost figures are read from.
        from core import stock
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        stock.ensure_opening(cursor, self.org_id, product_id)
        conn.commit()
        cursor.close()
        conn.close()
        return product_id

    def make_recipe(self, product_id, output="10", components=()):
        """Write a recipe through the screen, the way a person would."""
        data = {"product_id": product_id, "output_quantity": output,
                "name": "", "notes": "", "csrf_token": "test-csrf"}
        data["component_product_id[]"] = [str(c[0]) for c in components]
        data["component_quantity[]"] = [str(c[1]) for c in components]
        response = self.client.post("/sales/boms/new", data=data)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:600])
        rows = self.query("SELECT bom_id FROM bom_headers WHERE organization_id = %s "
                          "AND product_id = %s", (self.org_id, product_id))
        return rows[0][0]

    def plan_build(self, bom_id, quantity="10", when="2026-11-14"):
        response = self.client.post("/sales/assembly-orders/new",
                                    data={"bom_id": bom_id, "quantity": quantity,
                                          "order_date": when, "csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        rows = self.query("SELECT assembly_order_id, status, total_cost FROM assembly_orders "
                          "WHERE organization_id = %s ORDER BY assembly_order_id DESC",
                          (self.org_id,))
        return rows[0]

    def post_build(self, order_id):
        return self.client.post(f"/sales/assembly-orders/{order_id}/post",
                                data={"csrf_token": "test-csrf"})

    def on_hand(self, product_id):
        rows = self.query("SELECT COALESCE(on_hand, 0) FROM products WHERE product_id = %s",
                          (product_id,))
        return Decimal(str(rows[0][0]))

    def stock_account_total(self):
        """What the books say the stock account holds, from its posted lines."""
        rows = self.query("""
            SELECT COALESCE(SUM(line.debit - line.credit), 0)
            FROM journal_lines line
            JOIN journal_headers entry ON entry.journal_header_id = line.journal_header_id
            WHERE line.account_id = %s AND entry.status = 'Posted'
        """, (self.accounts["1200"],))
        return Decimal(str(rows[0][0]))


class _TheRecipe(_OneCompanyPerTest):
    def setUp(self):
        super().setUp()
        self.board = self.product("2-ply board", on_hand="100", cost="100")     # 100 a sheet
        self.glue = self.product("Glue", on_hand="50", unit="Kg", cost="200")   # 200 a kilo
        self.bag = self.product("Bag 50-kg", price="500")

    def test_a_recipe_says_what_a_build_costs(self):
        # 5 sheets at 100 + 1 kg of glue at 200 = 700 for 10 bags.
        bom_id = self.make_recipe(self.bag, output="10",
                                  components=[(self.board, "5"), (self.glue, "1")])
        rows = self.query("SELECT output_quantity FROM bom_headers WHERE bom_id = %s", (bom_id,))
        self.assertEqual(Decimal(str(rows[0][0])), Decimal("10"))
        parts = self.query("SELECT product_id, quantity FROM bom_components WHERE bom_id = %s "
                           "ORDER BY line_order", (bom_id,))
        self.assertEqual([p[0] for p in parts], [self.board, self.glue])
        self.assertEqual(Decimal(str(parts[0][1])), Decimal("5"))

        page = self.client.get(f"/sales/boms/{bom_id}").get_data(as_text=True)
        self.assertIn("700.00", page)      # cost of one build
        self.assertIn("70.00", page)       # cost per finished unit

    def test_a_recipe_with_no_parts_is_refused(self):
        response = self.client.post("/sales/boms/new", data={
            "product_id": self.bag, "output_quantity": "10", "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("at least one component", response.get_data(as_text=True))

    def test_a_product_cannot_be_made_of_itself(self):
        response = self.client.post("/sales/boms/new", data={
            "product_id": self.bag, "output_quantity": "1",
            "component_product_id[]": [str(self.bag)], "component_quantity[]": ["1"],
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("cannot be made of itself", response.get_data(as_text=True))

    def test_the_same_part_twice_is_refused_rather_than_double_counted(self):
        response = self.client.post("/sales/boms/new", data={
            "product_id": self.bag, "output_quantity": "1",
            "component_product_id[]": [str(self.board), str(self.board)],
            "component_quantity[]": ["5", "3"], "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("named twice", response.get_data(as_text=True))

    def test_the_shelf_decides_how_many_can_be_built(self):
        # 100 sheets at 5 a build, 50 kg at 1 a build -> 20 before the sheets run out.
        bom_id = self.make_recipe(self.bag, output="10",
                                  components=[(self.board, "5"), (self.glue, "1")])
        page = self.client.get(f"/sales/boms/{bom_id}").get_data(as_text=True)
        self.assertIn("enough for <strong>20</strong> build", page)

    def test_short_of_parts_says_which_part_and_by_how_much(self):
        bom_id = self.make_recipe(self.bag, output="10", components=[(self.board, "5")])
        # 3 sheets left, 5 needed for one build of 10 bags.
        self.query("UPDATE products SET on_hand = 3 WHERE product_id = %s", (self.board,))
        page = self.client.get(f"/sales/boms/{bom_id}").get_data(as_text=True)
        self.assertIn("short for one build", page)
        self.assertIn("needs 5", page)                 # what one build wants
        self.assertIn("short of parts", page.lower())
        self.assertIn("Not enough parts", self.client.get("/sales/boms").get_data(as_text=True))

    def test_a_shortage_does_not_stop_the_build_being_planned(self):
        bom_id = self.make_recipe(self.bag, output="10", components=[(self.board, "5")])
        self.query("UPDATE products SET on_hand = 3 WHERE product_id = %s", (self.board,))
        # Back orders and corrections are real: planning is allowed, and posting
        # simply takes the shelf negative, which the stock page then shows.
        response = self.client.post("/sales/assembly-orders/new", data={
            "bom_id": bom_id, "quantity": "10", "order_date": "2026-11-14",
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302)


class _TheBuild(_OneCompanyPerTest):
    def setUp(self):
        super().setUp()
        self.board = self.product("2-ply board", on_hand="100", cost="100")
        self.glue = self.product("Glue", on_hand="50", unit="Kg", cost="200")
        self.bag = self.product("Bag 50-kg", price="500")
        self.bom_id = self.make_recipe(self.bag, output="10",
                                       components=[(self.board, "5"), (self.glue, "1")])

    def test_planning_a_build_moves_nothing(self):
        order_id, status, total = self.plan_build(self.bom_id, quantity="10")
        self.assertEqual(status, "Draft")
        self.assertEqual(self.on_hand(self.board), Decimal("100"))
        self.assertEqual(self.on_hand(self.glue), Decimal("50"))
        self.assertEqual(self.on_hand(self.bag), Decimal("0"))
        self.assertEqual(total, Decimal("0.00"))       # nothing is costed until it is posted

    def test_posting_consumes_the_parts_and_produces_the_goods(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        response = self.post_build(order_id)
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.on_hand(self.board), Decimal("95"))    # 5 sheets used
        self.assertEqual(self.on_hand(self.glue), Decimal("49"))     # 1 kg used
        self.assertEqual(self.on_hand(self.bag), Decimal("10"))      # 10 bags made

        rows = self.query("SELECT status, total_cost FROM assembly_orders "
                          "WHERE assembly_order_id = %s", (order_id,))
        self.assertEqual(rows[0][0], "Posted")
        self.assertEqual(Decimal(str(rows[0][1])), Decimal("700.00"))

    def test_the_build_leaves_the_stock_account_where_it_was(self):
        # 100 sheets at 100 and 50 kg at 200 are 20,000 of stock in the ledger.
        self.query("""
            INSERT INTO journal_headers (organization_id, accounting_date, reference, journal_name,
                                         status, source_type)
            VALUES (%s, '2026-01-01', 'Opening', 'Miscellaneous Operations', 'Posted', 'Manual')
            RETURNING journal_header_id
        """, (self.org_id,))
        header = self.query("SELECT journal_header_id FROM journal_headers "
                            "WHERE organization_id = %s", (self.org_id,))[0][0]
        self.query("INSERT INTO journal_lines (journal_header_id, account_id, debit, credit) "
                   "VALUES (%s, %s, 20000, 0)", (header, self.accounts["1200"]))
        self.query("INSERT INTO journal_lines (journal_header_id, account_id, debit, credit) "
                   "VALUES (%s, %s, 0, 20000)", (header, self.accounts["4000"]))

        before = self.stock_account_total()
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        self.assertEqual(self.stock_account_total(), before)

    def test_the_finished_good_carries_the_cost_of_its_parts(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        from core import stock
        from core.db import get_conn
        conn = get_conn()
        cursor = conn.cursor()
        unit_cost = stock.average_cost(cursor, self.org_id, self.bag)
        cursor.close()
        conn.close()
        self.assertEqual(Decimal(str(unit_cost)), Decimal("70.00"))   # 700 / 10 bags

    def test_the_components_leave_a_movement_that_names_the_build(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        rows = self.query("""
            SELECT product_id, quantity, source_type, source_id, reference
            FROM stock_movements
            WHERE organization_id = %s AND source_type = 'AssemblyOrder' AND source_id = %s
            ORDER BY stock_movement_id
        """, (self.org_id, order_id))
        self.assertEqual(len(rows), 3)                       # 2 parts out, 1 product in
        self.assertEqual(rows[0][2], "AssemblyOrder")
        self.assertIn("MO-", rows[0][4])

    def test_resetting_puts_the_parts_back(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        response = self.client.post(f"/sales/assembly-orders/{order_id}/reset-to-draft",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.on_hand(self.board), Decimal("100"))
        self.assertEqual(self.on_hand(self.glue), Decimal("50"))
        self.assertEqual(self.on_hand(self.bag), Decimal("0"))
        rows = self.query("SELECT status FROM assembly_orders WHERE assembly_order_id = %s",
                          (order_id,))
        self.assertEqual(rows[0][0], "Draft")

    def test_a_posted_build_cannot_be_deleted(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        response = self.client.post(f"/sales/assembly-orders/{order_id}/delete",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=True)
        self.assertIn("Reset it to a draft", response.get_data(as_text=True))
        rows = self.query("SELECT COUNT(*) FROM assembly_orders WHERE assembly_order_id = %s",
                          (order_id,))
        self.assertEqual(rows[0][0], 1)

    def test_a_draft_build_can_be_thrown_away(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        response = self.client.post(f"/sales/assembly-orders/{order_id}/delete",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        rows = self.query("SELECT COUNT(*) FROM assembly_orders WHERE organization_id = %s",
                          (self.org_id,))
        self.assertEqual(rows[0][0], 0)

    def test_building_twice_runs_the_shelf_down_twice(self):
        first, _s, _t = self.plan_build(self.bom_id, quantity="10")
        self.post_build(first)
        second, _s, _t = self.plan_build(self.bom_id, quantity="10")
        self.post_build(second)
        self.assertEqual(self.on_hand(self.board), Decimal("90"))
        self.assertEqual(self.on_hand(self.bag), Decimal("20"))

    def test_the_build_shows_on_the_finished_goods_stock_page(self):
        order_id, _status, _total = self.plan_build(self.bom_id, quantity="10")
        self.post_build(order_id)
        page = self.client.get(f"/sales/products/{self.bag}/stock").get_data(as_text=True)
        self.assertIn("10", page)
        self.assertIn("Assembly", page.replace("assembly", "Assembly"))


class _ReadersAndTheMenu(_OneCompanyPerTest):
    def setUp(self):
        super().setUp()
        self.board = self.product("2-ply board", on_hand="100", cost="100")
        self.bag = self.product("Bag 50-kg", price="500")
        self.bom_id = self.make_recipe(self.bag, output="10", components=[(self.board, "5")])

    def as_viewer(self):
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
            flask_session["user_name"] = "Read Only"

    def test_a_reader_may_read_a_recipe(self):
        self.as_viewer()
        self.assertEqual(self.client.get("/sales/boms").status_code, 200)
        self.assertEqual(self.client.get(f"/sales/boms/{self.bom_id}").status_code, 200)

    def test_a_reader_cannot_write_a_recipe(self):
        self.as_viewer()
        self.assertEqual(self.client.post("/sales/boms/new", data={
            "product_id": self.bag, "output_quantity": "1",
            "component_product_id[]": [str(self.board)], "component_quantity[]": ["1"],
            "csrf_token": "test-csrf",
        }).status_code, 403)

    def test_a_reader_cannot_plan_or_post_a_build(self):
        order_id, _s, _t = self.plan_build(self.bom_id, quantity="10")
        self.as_viewer()
        self.assertEqual(self.client.post("/sales/assembly-orders/new", data={
            "bom_id": self.bom_id, "quantity": "10", "order_date": "2026-11-14",
            "csrf_token": "test-csrf",
        }).status_code, 403)
        self.assertEqual(self.client.post(f"/sales/assembly-orders/{order_id}/post",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)

    def test_a_reader_is_not_shown_the_build_button(self):
        self.as_viewer()
        page = self.client.get(f"/sales/boms/{self.bom_id}").get_data(as_text=True)
        self.assertNotIn("Plan this build", page)
        self.assertIn("not build from it", page)

    def test_the_document_menu_offers_post_while_it_is_a_draft(self):
        from core.docmenu import build_menu
        with self.app.test_request_context("/"):
            draft = build_menu("assembly_order", 1, status="Draft", user_id=self.user_id,
                               organization_id=self.org_id)
            posted = build_menu("assembly_order", 1, status="Posted", user_id=self.user_id,
                                organization_id=self.org_id)
        # The menu keeps the actions that do not apply, greyed with the reason,
        # so nobody wonders where "post" went on a build that is already posted.
        state = {item["key"]: item.get("allowed") for item in draft}
        self.assertTrue(state["post"])
        self.assertFalse(state["reset"])
        self.assertTrue(state["delete"])
        state = {item["key"]: item.get("allowed") for item in posted}
        self.assertFalse(state["post"])
        self.assertTrue(state["reset"])
        self.assertFalse(state["delete"])


if __name__ == "__main__":
    unittest.main()
