"""
tests/test_depreciation_runs.py

The depreciation module end to end, one company per test:

  * an asset is opened in the Chart of Accounts with its own rule, and land can
    be opened as an asset that is never written down;
  * opening an asset gives it its `<code>-AD` accumulation account;
  * a monthly run is a draft: it lists what each asset would give up and writes
    nothing until it is posted;
  * posting writes one balanced entry - each asset's charge to Depreciation
    Expense, its accumulation credited - and the asset's book value falls by
    exactly that;
  * a month cannot be run twice; a posted run cannot be deleted; resetting takes
    the month out of the books and puts every asset back where it was;
  * a reader gets 403 on post, reset and delete, and the forms are gated.

    python -m pytest tests/test_depreciation_runs.py -q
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
                       "RETURNING organization_id", ("TEST_DEPRECIATION_" + uuid.uuid4().hex[:8],))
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
        # Only the accounts an asset is not: each test opens its own asset, so
        # the rule on it is written the way a person would write it.
        for code, name, kind in (("1000", "Cash in Hand", "Asset"),
                                 ("5900", "Depreciation Expense", "Expense")):
            cursor.execute("""
                INSERT INTO chart_of_accounts (organization_id, code, name, account_type, is_active)
                VALUES (%s, %s, %s, %s, TRUE)
            """, (self.org_id, code, name, kind))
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
            "DELETE FROM depreciation_run_lines WHERE run_id IN "
            "(SELECT run_id FROM depreciation_runs WHERE organization_id = %s)",
            "DELETE FROM depreciation_runs WHERE organization_id = %s",
            "DELETE FROM journal_lines WHERE journal_header_id IN "
            "(SELECT journal_header_id FROM journal_headers WHERE organization_id = %s)",
            "DELETE FROM journal_headers WHERE organization_id = %s",
            "UPDATE chart_of_accounts SET accumulated_depreciation_account_id = NULL, "
            "depreciation_expense_account_id = NULL WHERE organization_id = %s",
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

    def open_asset(self, code, name, *, method="Straight line", life="10", rate="",
                   total_units="", residual="0", start="2026-01-01", depreciable=True,
                   account_type="Asset"):
        """Open an asset the way the Chart of Accounts does, rule and all."""
        response = self.client.post("/accounting/chart-of-accounts/new", data={
            "code": code, "name": name, "account_type": account_type,
            "is_fixed_asset": "on", "depreciable": "on" if depreciable else "",
            "depreciation_method": method if depreciable else "",
            "depreciation_life_years": life, "depreciation_rate": rate,
            "depreciation_total_units": total_units, "residual_value": residual,
            "depreciation_start_date": start,
            "depreciation_expense_account_id": "", "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:400])
        rows = self.query("SELECT account_id FROM chart_of_accounts WHERE organization_id = %s "
                          "AND code = %s", (self.org_id, code))
        return rows[0][0]

    def spend_on(self, account_id, amount, when="2026-01-01"):
        """Post a journal that puts cost on an asset account (the purchase)."""
        rows = self.query("""
            INSERT INTO journal_headers (organization_id, accounting_date, reference, journal_name,
                                         status, source_type)
            VALUES (%s, %s, %s, 'Miscellaneous Operations', 'Posted', 'Manual')
            RETURNING journal_header_id
        """, (self.org_id, when, "Purchase"))
        header_id = rows[0][0]
        self.query("INSERT INTO journal_lines (journal_header_id, account_id, debit, credit) "
                   "VALUES (%s, %s, %s, 0)", (header_id, account_id, amount))
        self.query("INSERT INTO journal_lines (journal_header_id, account_id, debit, credit) "
                   "VALUES (%s, %s, 0, %s)", (header_id, self.accounts["1000"], amount))
        return header_id

    def make_run(self, month="2026-11"):
        response = self.client.post("/accounting/depreciation/new",
                                    data={"month": month, "action": "save",
                                          "csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:600])
        rows = self.query("SELECT run_id, status, total FROM depreciation_runs "
                          "WHERE organization_id = %s ORDER BY run_id DESC", (self.org_id,))
        return rows[0]

    def run_row(self, run_id):
        rows = self.query("SELECT status, total, journal_header_id FROM depreciation_runs "
                          "WHERE run_id = %s", (run_id,))
        return rows[0]

    def entry_status(self, run_id):
        rows = self.query("""
            SELECT entry.status FROM journal_headers entry
            JOIN depreciation_runs run ON run.journal_header_id = entry.journal_header_id
            WHERE run.run_id = %s
        """, (run_id,))
        return rows[0][0] if rows else None

    def as_viewer(self):
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.viewer_id
            flask_session["user_name"] = "Read Only"

    def as_owner(self):
        with self.client.session_transaction() as flask_session:
            flask_session["user_id"] = self.user_id
            flask_session["user_name"] = "Owner"


class _OpeningAnAsset(_OneCompanyPerTest):
    def test_an_asset_keeps_its_own_rule(self):
        machinery = self.open_asset("1200", "Plant and Machinery", method="Straight line", life="10")
        rows = self.query("SELECT is_fixed_asset, depreciable, depreciation_method, "
                          "depreciation_life_years FROM chart_of_accounts WHERE account_id = %s",
                          (machinery,))
        self.assertEqual(rows[0][0], True)
        self.assertEqual(rows[0][1], True)
        self.assertEqual(rows[0][2], "Straight line")
        self.assertEqual(Decimal(str(rows[0][3])), Decimal("10"))

    def test_land_is_an_asset_that_is_never_written_down(self):
        land = self.open_asset("1210", "Land - Factory", depreciable=False, start="")
        rows = self.query("SELECT is_fixed_asset, depreciable, depreciation_method "
                          "FROM chart_of_accounts WHERE account_id = %s", (land,))
        self.assertEqual(rows[0][0], True)          # it is in the register
        self.assertEqual(rows[0][1], False)         # but it is never charged
        self.assertIsNone(rows[0][2])

    def test_opening_an_asset_opens_its_accumulation_account(self):
        machinery = self.open_asset("1200", "Plant and Machinery")
        rows = self.query("""
            SELECT accumulated.account_id, accumulated.code, accumulated.name
            FROM chart_of_accounts asset
            JOIN chart_of_accounts accumulated
              ON accumulated.account_id = asset.accumulated_depreciation_account_id
            WHERE asset.account_id = %s
        """, (machinery,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "1200-AD")
        self.assertIn("Accumulated depreciation", rows[0][2])

    def test_a_rule_that_cannot_charge_anything_is_refused(self):
        response = self.client.post("/accounting/chart-of-accounts/new", data={
            "code": "1300", "name": "Forklift", "account_type": "Asset",
            "is_fixed_asset": "on", "depreciable": "on",
            "depreciation_method": "Straight line", "depreciation_life_years": "",
            "depreciation_start_date": "2026-01-01", "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)     # the form again, with the reason
        self.assertIn("number of years", response.get_data(as_text=True))
        rows = self.query("SELECT COUNT(*) FROM chart_of_accounts WHERE organization_id = %s "
                          "AND code = '1300'", (self.org_id,))
        self.assertEqual(rows[0][0], 0)                 # and nothing was opened

    def test_a_rule_without_a_start_date_is_refused(self):
        response = self.client.post("/accounting/chart-of-accounts/new", data={
            "code": "1300", "name": "Forklift", "account_type": "Asset",
            "is_fixed_asset": "on", "depreciable": "on",
            "depreciation_method": "Straight line", "depreciation_life_years": "5",
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("date depreciation starts", response.get_data(as_text=True))

    def test_the_register_shows_cost_accumulation_and_book_value(self):
        machinery = self.open_asset("1200", "Plant and Machinery", life="10")
        self.spend_on(machinery, "120000")
        page = self.client.get("/accounting/assets").get_data(as_text=True)
        self.assertIn("Plant and Machinery", page)
        self.assertIn("120,000.00", page)       # cost and book value, nothing written down yet

    def test_the_asset_page_shows_its_rule(self):
        machinery = self.open_asset("1200", "Plant and Machinery", life="10")
        page = self.client.get(f"/accounting/assets/{machinery}").get_data(as_text=True)
        self.assertIn("Straight line over 10 years", page)


class _TheRun(_OneCompanyPerTest):
    def setUp(self):
        super().setUp()
        self.machinery = self.open_asset("1200", "Plant and Machinery", life="10", residual="0")
        self.spend_on(self.machinery, "120000")     # 120,000 over 120 months = 1,000 a month

    def test_a_draft_run_writes_nothing_in_the_books(self):
        run_id, status, total = self.make_run()
        self.assertEqual(status, "Draft")
        self.assertEqual(Decimal(str(total)), Decimal("1000.00"))
        self.assertIsNone(self.entry_status(run_id))            # no entry at all yet
        # and the asset is still worth what it cost
        page = self.client.get(f"/accounting/assets/{self.machinery}").get_data(as_text=True)
        self.assertIn("120,000.00", page)

    def test_posting_charges_the_month_and_moves_the_accumulation(self):
        run_id, _status, _total = self.make_run()
        response = self.client.post(f"/accounting/depreciation/{run_id}/post",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.run_row(run_id)[0], "Posted")
        self.assertEqual(self.entry_status(run_id), "Posted")

        lines = self.query("""
            SELECT account.code, line.debit, line.credit
            FROM journal_lines line
            JOIN journal_headers entry ON entry.journal_header_id = line.journal_header_id
            JOIN depreciation_runs run ON run.journal_header_id = entry.journal_header_id
            JOIN chart_of_accounts account ON account.account_id = line.account_id
            WHERE run.run_id = %s ORDER BY line.journal_line_id
        """, (run_id,))
        signed = {code: (Decimal(str(debit)), Decimal(str(credit))) for code, debit, credit in lines}
        self.assertEqual(signed["5900"], (Decimal("1000.00"), Decimal("0.00")))
        self.assertEqual(signed["1200-AD"], (Decimal("0.00"), Decimal("1000.00")))

        page = self.client.get(f"/accounting/assets/{self.machinery}").get_data(as_text=True)
        self.assertIn("1,000.00", page)         # accumulated
        self.assertIn("119,000.00", page)       # book value

    def test_the_month_cannot_be_run_twice(self):
        self.make_run()
        response = self.client.post("/accounting/depreciation/new",
                                    data={"month": "2026-11", "action": "save",
                                          "csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("already exists", response.get_data(as_text=True))

    def test_a_posted_run_cannot_be_deleted(self):
        run_id, _status, _total = self.make_run()
        self.client.post(f"/accounting/depreciation/{run_id}/post", data={"csrf_token": "test-csrf"})
        response = self.client.post(f"/accounting/depreciation/{run_id}/delete",
                                    data={"csrf_token": "test-csrf"}, follow_redirects=True)
        self.assertIn("Reset it to a draft", response.get_data(as_text=True))
        self.assertEqual(self.run_row(run_id)[0], "Posted")

    def test_resetting_puts_the_asset_back(self):
        run_id, _status, _total = self.make_run()
        self.client.post(f"/accounting/depreciation/{run_id}/post", data={"csrf_token": "test-csrf"})
        response = self.client.post(f"/accounting/depreciation/{run_id}/reset-to-draft",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.run_row(run_id)[0], "Draft")
        self.assertEqual(self.entry_status(run_id), "Draft")     # its entry stops counting
        page = self.client.get(f"/accounting/assets/{self.machinery}").get_data(as_text=True)
        self.assertIn("120,000.00", page)       # book value is whole again

    def test_a_draft_run_can_be_thrown_away(self):
        run_id, _status, _total = self.make_run()
        response = self.client.post(f"/accounting/depreciation/{run_id}/delete",
                                    data={"csrf_token": "test-csrf"})
        self.assertEqual(response.status_code, 302)
        rows = self.query("SELECT COUNT(*) FROM depreciation_runs WHERE organization_id = %s",
                          (self.org_id,))
        self.assertEqual(rows[0][0], 0)

    def test_a_second_month_charges_again(self):
        first, _status, _total = self.make_run("2026-11")
        self.client.post(f"/accounting/depreciation/{first}/post", data={"csrf_token": "test-csrf"})
        second, _status2, total2 = self.make_run("2026-12")
        self.assertEqual(Decimal(str(total2)), Decimal("1000.00"))
        self.client.post(f"/accounting/depreciation/{second}/post", data={"csrf_token": "test-csrf"})
        page = self.client.get(f"/accounting/assets/{self.machinery}").get_data(as_text=True)
        self.assertIn("2,000.00", page)         # two months accumulated
        self.assertIn("118,000.00", page)

    def test_the_first_month_is_pro_rated_by_days(self):
        # A machine put to use on the 16th of November is charged for 15 of 30 days.
        late = self.open_asset("1210", "Delivery Van", life="1", start="2026-11-16")
        self.spend_on(late, "120000")            # 10,000 for a full month, 5,000 for half
        run_id, _status, _total = self.make_run("2026-11")
        rows = self.query("SELECT line.charge FROM depreciation_run_lines line "
                          "WHERE line.run_id = %s AND line.account_id = %s", (run_id, late))
        self.assertEqual(Decimal(str(rows[0][0])), Decimal("5000.00"))

    def test_units_of_production_charges_by_output_not_by_month(self):
        forklift = self.open_asset("1300", "Forklift", method="Units of production",
                                   life="", total_units="10000", start="2026-01-01")
        self.spend_on(forklift, "100000")        # 10 a unit

        # 2,000 units entered on the screen: 2,000 x 10 = 20,000.
        response = self.client.post("/accounting/depreciation/new", data={
            "month": "2026-11", "action": "save", f"units_{forklift}": "2000",
            "csrf_token": "test-csrf",
        })
        self.assertEqual(response.status_code, 302)
        rows = self.query("""
            SELECT line.charge, line.units FROM depreciation_run_lines line
            JOIN depreciation_runs run ON run.run_id = line.run_id
            WHERE line.account_id = %s AND run.organization_id = %s
        """, (forklift, self.org_id))
        self.assertEqual(len(rows), 1)
        self.assertEqual(Decimal(str(rows[0][0])), Decimal("20000.00"))
        self.assertEqual(Decimal(str(rows[0][1])), Decimal("2000"))

        # A draft records no output yet: the machine has not produced it in the
        # books until the month is posted.
        used = self.query("SELECT depreciation_units_used FROM chart_of_accounts "
                          "WHERE account_id = %s", (forklift,))
        self.assertEqual(Decimal(str(used[0][0])), Decimal("0"))

        # Posting records the output with the money, so the next month starts from it...
        run_id = self.query("SELECT run_id FROM depreciation_runs WHERE organization_id = %s",
                            (self.org_id,))[0][0]
        self.client.post(f"/accounting/depreciation/{run_id}/post", data={"csrf_token": "test-csrf"})
        used = self.query("SELECT depreciation_units_used FROM chart_of_accounts "
                          "WHERE account_id = %s", (forklift,))
        self.assertEqual(Decimal(str(used[0][0])), Decimal("2000"))

        # ...and resetting takes it back with the money.
        self.client.post(f"/accounting/depreciation/{run_id}/reset-to-draft",
                         data={"csrf_token": "test-csrf"})
        used = self.query("SELECT depreciation_units_used FROM chart_of_accounts "
                          "WHERE account_id = %s", (forklift,))
        self.assertEqual(Decimal(str(used[0][0])), Decimal("0"))

    def test_an_idle_machine_costs_nothing_this_month(self):
        forklift = self.open_asset("1300", "Forklift", method="Units of production",
                                   life="", total_units="10000", start="2026-01-01")
        self.spend_on(forklift, "100000")
        page = self.client.get("/accounting/depreciation/new?month=2026-11").get_data(as_text=True)
        self.assertIn("Forklift", page)
        self.assertIn("No output was entered", page)
        # Saving still works - the machine's own month is simply zero.
        run_id, status, total = self.make_run("2026-11")
        self.assertEqual(status, "Draft")
        self.assertEqual(Decimal(str(total)), Decimal("1000.00"))   # only the machinery

    def test_a_draft_run_lists_what_each_asset_gives_up(self):
        run_id, _status, _total = self.make_run()
        rows = self.query("SELECT asset.name, line.opening_book_value, line.charge, "
                          "line.closing_book_value FROM depreciation_run_lines line "
                          "JOIN chart_of_accounts asset ON asset.account_id = line.account_id "
                          "WHERE line.run_id = %s", (run_id,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Plant and Machinery")
        self.assertEqual(Decimal(str(rows[0][1])), Decimal("120000.00"))
        self.assertEqual(Decimal(str(rows[0][2])), Decimal("1000.00"))
        self.assertEqual(Decimal(str(rows[0][3])), Decimal("119000.00"))

    def test_the_run_page_says_what_it_will_post_before_it_posts(self):
        run_id, _status, _total = self.make_run()
        page = self.client.get(f"/accounting/depreciation/{run_id}").get_data(as_text=True)
        self.assertIn("nothing in the books has moved yet", page)
        self.assertIn("Plant and Machinery", page)


class _ReadersAreRefused(_OneCompanyPerTest):
    def setUp(self):
        super().setUp()
        self.machinery = self.open_asset("1200", "Plant and Machinery", life="10")
        self.spend_on(self.machinery, "120000")
        self.run_id, _status, _total = self.make_run()

    def test_a_reader_cannot_post_a_run(self):
        self.as_viewer()
        self.assertEqual(self.client.post(f"/accounting/depreciation/{self.run_id}/post",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)
        self.assertEqual(self.run_row(self.run_id)[0], "Draft")

    def test_a_reader_cannot_reset_or_delete(self):
        self.client.post(f"/accounting/depreciation/{self.run_id}/post",
                         data={"csrf_token": "test-csrf"})
        self.as_viewer()
        self.assertEqual(self.client.post(f"/accounting/depreciation/{self.run_id}/reset-to-draft",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)
        self.assertEqual(self.client.post(f"/accounting/depreciation/{self.run_id}/delete",
                                          data={"csrf_token": "test-csrf"}).status_code, 403)

    def test_a_reader_sees_the_register_without_an_add_button(self):
        self.as_viewer()
        page = self.client.get("/accounting/assets").get_data(as_text=True)
        self.assertEqual(page.count("Add asset"), 0)
        self.assertIn("Plant and Machinery", page)

    def test_a_reader_sees_no_post_button_on_the_run(self):
        self.as_viewer()
        page = self.client.get(f"/accounting/depreciation/{self.run_id}").get_data(as_text=True)
        self.assertNotIn("Post this month", page)
        self.assertIn("draft", page.lower())


if __name__ == "__main__":
    unittest.main()
